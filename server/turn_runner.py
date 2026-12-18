"""
Turn engine (sessions wire spec, gap audit §2.1 / CONTRACT-ADDENDUM sessions
addendum) — Turn-engine API v1 (FROZEN):

    class TurnBusy(Exception)
    class TurnRejected(Exception): status_code, error_code, message, extra,
                                   pre_harness, approval_unredeemed
                                   (both additive, both default False;
                                   pre_harness implies approval_unredeemed)
    start_turn(tenant_id, session_id, *, text, confirm, images, classifier_hint) -> turn_id

This module is the ONLY place that POSTs to the harness's `POST /turn`
(harness/src/ports/converse.ts, ConverseRunner / ConverseTurnInput). It owns
the whole turn lifecycle: session guard, the `active_turn_id` compare-and-swap
(session_store.try_begin_turn), durably recording the user's message as the
`turn_started` event (the durable transcript source for `{text}` /
`{text+images}` / `{confirm}` turns), relaying every NDJSON line the harness
streams back into `session_events` verbatim, materializing an `approvals` row
the moment a
`confirmation_required` event arrives, and guaranteeing the turn's
`active_turn_id` lock is ALWAYS released — on an immediate harness rejection,
on a clean `turn_complete`/`error`, on an unexpected stream failure, or (the
backstop) a `TURN_MAX_S` watchdog.

Semantics (frozen order):

    session exists (+ tenant match) guard
      -> try_begin_turn CAS                              (raise TurnBusy on loss)
      -> append_event(..., 'turn_started', {text?, images?|confirm, classifier_hint})
      -> build bounded prior-context `messages[]` from the event log
         (count-bounded AND byte-bounded — see MAX_PRIOR_CONTEXT_BYTES)
      -> POST {LEAF_CONVERSE_HARNESS_URL|LEAF_AUTHOR_HARNESS_URL}/turn,
         stream=True, timeout=(5, TURN_MAX_S)   (converse var preferred)
           immediate 401              -> TurnRejected(401, GRANT_REQUIRED, extra={grant_required:True})
           immediate 429              -> TurnRejected(429, llm_quota_exhausted|llm_rate_limited)
           immediate 409/410          -> TurnRejected(409 BAD_PARAMS | 410 CONFIRMATION_EXPIRED,
                                         approval_unredeemed=True)
           immediate connection error -> TurnRejected(502, BROKER_UNREACHABLE)
           (all of the above release the CAS via end_turn before raising)
      -> else return turn_id immediately; a detached daemon thread drains the
         NDJSON body, append_event-ing each relayed line, until a
         `turn_complete`/`error` event or the stream ends (either releases the
         CAS via end_turn); a SEPARATE `TURN_MAX_S` watchdog thread is the
         backstop — if the drain hasn't finished by then it appends a synthetic
         `turn_complete{stop_reason:'timeout'}` and releases the CAS itself.

Exactly one terminal path ever fires per turn (drain's real relay, drain's
synthetic error-on-exception, drain's plain "stream ended" cleanup, or the
watchdog's synthetic timeout) — guarded by a lock + one-shot flag so a race
between the drain thread finishing and the watchdog firing can never double-
append a terminal event or double-call end_turn (end_turn itself is also
inherently idempotent — see session_store.end_turn).

This module never emits harness-owned event types itself beyond relaying the
harness's own NDJSON lines verbatim (`text_delta`, `tool_call`, `tool_result`,
`job_linked`, `proposed_run`, `confirmation_required`, `turn_usage`,
`turn_complete`, `error`) — its own additions are exactly `turn_started` (the
user-message record) and, only as a last-resort backstop, a synthetic
`error`/`turn_complete{stop_reason:'timeout'}`.
"""
from __future__ import annotations
from copy import deepcopy
import entity_scope as entity_scope_binding
import project_execution_context as project_context_binding

import json
import base64
import math
import os
import sqlite3
import sys
import threading
import time
import uuid
from decimal import Decimal, InvalidOperation
from typing import Any, Callable, Dict, List, Optional, Union

import requests

import agent_gate
import agent_ledger
import api_cost_meter
import broker_client
import context_packet
import customization_flags
import deps
import studio_paid_turns
import drawing_access
import emf_metrics
import entitlements
import instant_execution
import request_journal
import platform_link
import session_policy
import session_store
import standard_service_contract
import telemetry_sink
from envelopes import ErrorCode

# --------------------------------------------------------------------------- #
# env knobs (read at call time, never at import time, so tests can override
# via monkeypatch/env without needing to re-import this module — same posture
# as jobs.py's job_max_s()/heartbeat_stale_s()).
# --------------------------------------------------------------------------- #
# The per-session "mount your LLM" allowlist (the Claude family the Agent SDK
# runner supports). Keep in lockstep with harness/src/ports/modelAllowlist.ts.
# A true multi-provider (OpenAI/Gemini) adapter is an explicit, separate follow-up.
ALLOWED_MODELS = frozenset({
    "claude-sonnet-5-5",
    "claude-sonnet-5",
    "claude-opus-4-8",
    "claude-haiku-5-5",
    "claude-haiku-4-5",
    "claude-fable-5",
    "claude-opus-5-5",
})
# Models only an org's own linked key may select (its stored BYOK setting). A
# client-supplied model never reaches these, so they cannot spend Leaf credit.
BYOK_ONLY_MODELS = frozenset({"claude-opus-5-5"})
# Effort levels forwarded to the SDK on a BYOK turn. Lockstep with
# platform/studio_byok.py BYOK_EFFORTS and harness/src/agent/byokEffort.ts.
BYOK_EFFORTS = frozenset({"low", "medium", "high", "xhigh", "max"})

CONTEXT_PACKET_GRANT_TIMEOUT_S = 2.0


def is_allowed_model(model: Optional[str]) -> bool:
    """True iff `model` is one of the allowed Claude-family ids."""
    return isinstance(model, str) and model in ALLOWED_MODELS


def is_client_selectable_model(model: Optional[str]) -> bool:
    """A model a client request or a stored session may name (never BYOK-only)."""
    return is_allowed_model(model) and model not in BYOK_ONLY_MODELS


# Per-turn USD budget (P4-S2). A request's budget_usd is clamped DOWN to this env
# maximum, never rejected for being high. A missing, unparsable, non-finite or
# non-positive env value falls back to the default, so a bad deploy setting can
# never widen the clamp to "unlimited".
TURN_BUDGET_MAX_USD_DEFAULT = Decimal("1.00")


def turn_budget_max_usd() -> Decimal:
    """The env clamp as an exact Decimal; bad or absent values fall back to the default."""
    raw = (os.environ.get("LEAF_TURN_BUDGET_MAX_USD") or "").strip()
    if not raw:
        return TURN_BUDGET_MAX_USD_DEFAULT
    try:
        value = Decimal(raw)
    except InvalidOperation:
        return TURN_BUDGET_MAX_USD_DEFAULT
    if not value.is_finite() or value <= 0:
        return TURN_BUDGET_MAX_USD_DEFAULT
    return value


def clamp_turn_budget(budget_usd: Any) -> Optional[Decimal]:
    """None stays None (no budget). A finite number > 0 is clamped, as an exact
    Decimal, to the env maximum. Anything else (bool, string, NaN, inf, <= 0)
    raises ValueError. Floats convert via their shortest decimal form."""
    if budget_usd is None:
        return None
    if isinstance(budget_usd, bool) or not isinstance(budget_usd, (int, float, Decimal)):
        raise ValueError("budget_usd must be a number")
    if isinstance(budget_usd, float):
        if not math.isfinite(budget_usd):
            raise ValueError("budget_usd must be a finite number greater than 0")
        dec = Decimal(str(budget_usd))
    elif isinstance(budget_usd, int):
        dec = Decimal(budget_usd)
    else:
        if not budget_usd.is_finite():
            raise ValueError("budget_usd must be a finite number greater than 0")
        dec = budget_usd
    if dec <= 0:
        raise ValueError("budget_usd must be a finite number greater than 0")
    return min(dec, turn_budget_max_usd())


def forward_turn_budget(
    payload: Dict[str, Any], budget_usd: Optional[Union[Decimal, float, int]]
) -> None:
    """Add the clamped budget to the harness /turn body as a finite JSON number.
    Absent leaves the body byte-identical to a turn without a budget."""
    clamped = clamp_turn_budget(budget_usd)
    if clamped is not None:
        payload["budget_usd"] = float(clamped)


# Keep in step with harness/src/redact.ts MIN_REDACTABLE_SECRET_LEN and with
# routers/sessions.py _MIN_CREDENTIAL_LEN.
_MIN_REDACTABLE_SECRET_LEN = 24


def _grant_secret(grant: Optional[Dict[str, Any]]) -> Optional[str]:
    """The token value carried by a validated credential grant, if it is long and
    opaque enough to strip by literal match: at least _MIN_REDACTABLE_SECRET_LEN
    characters, all PRINTABLE ASCII (0x21-0x7E). Anything shorter, or carrying a
    space, a control character, or a non-ASCII codepoint, is never eligible —
    replacing such a value would rewrite ordinary prose instead of a secret.
    Keep this rule identical to routers/sessions.py _CREDENTIAL_CHARS and
    harness/src/redact.ts PRINTABLE_ASCII; validation upstream enforces the
    same one."""
    if not isinstance(grant, dict):
        return None
    tok = grant.get("api_key") if grant.get("kind") == "api_key" else grant.get("oauth_token")
    if (isinstance(tok, str) and len(tok) >= _MIN_REDACTABLE_SECRET_LEN
            and all(0x21 <= ord(c) <= 0x7E for c in tok)):
        return tok
    return None


def _scrub_tree(node: Any, secret: str) -> Any:
    """Strip `secret` from every STRING VALUE in a nested structure.

    `classifier_hint` is an unrestricted caller-controlled dict that this module
    persists verbatim into the durable `turn_started` event, and it is NOT part
    of the harness wire — so nothing downstream can repair it. A caller can put
    the same value in `credential_grant.api_key` and `classifier_hint.rationale`
    and have the live grant land in the transcript. (sol-critic PR #123 round 7,
    blocker 1.)

    VALUES only, never keys. Rewriting keys is what made the harness-side attempt
    drop fields on collision; a credential used as a dict KEY here is not a
    realistic shape, and leaving keys alone keeps this transformation total."""
    if isinstance(node, str):
        return node.replace(secret, "[REDACTED]")
    if isinstance(node, list):
        return [_scrub_tree(v, secret) for v in node]
    if isinstance(node, dict):
        return {k: _scrub_tree(v, secret) for k, v in node.items()}
    return node


def _scrub_secret(value: Optional[str], secret: Optional[str]) -> Optional[str]:
    """Remove a bring-your-own credential the user pasted into their own prompt.

    THIS is the boundary that matters: `append_event` below writes the user's
    text into the durable transcript BEFORE the harness is ever called, so a
    harness-side scrub cannot keep the value out of app storage (sol-critic PR
    #123 round 6). Scrubbing here covers the app transcript AND the wire body,
    and because the harness's prior-turn `messages` are read back out of this
    same transcript, earlier turns stay clean too.

    Only the BYO grant is strippable here — the tenant's linked grant is resolved
    inside the harness and this process never sees it, which is why the harness
    keeps its own equivalent pass."""
    if not value or not secret:
        return value
    return value.replace(secret, "[REDACTED]")


def turn_max_s() -> float:
    return float(os.environ.get("TURN_MAX_S", "300"))


def approval_ttl_s() -> float:
    return float(os.environ.get("SESSIONS_APPROVAL_TTL_S", "600"))


def approval_event_with_deadline(tenant_id: str, data: Any) -> Any:
    """`data` plus `expires_at`: the effective decision deadline in epoch seconds.

    The harness's proposed_run / confirmation_required / plan_proposed events carry no expiry,
    so a reloaded card could not tell it had lapsed. The effective deadline is
    the EARLIER of the session approval row's and, when the gate minted the id
    for this tenant, the gate record's (the decision route answers 410 on
    either). Both reads are by primary key. Never raises and never blocks
    publication: anything unreadable returns `data` unchanged, and the input
    dict is never mutated.
    """
    if not isinstance(data, dict):
        return data
    cid = data.get("confirmation_id")
    if not isinstance(cid, str) or not cid:
        return data
    deadlines: List[float] = []
    try:
        row = session_store.get_approval(cid)
        if row and row.get("tenant_id") == tenant_id and isinstance(row.get("expires_at"), (int, float)):
            deadlines.append(float(row["expires_at"]))
    except Exception:  # noqa: BLE001 - a display deadline never blocks publication
        pass
    try:
        record = agent_gate.read_pending(cid)
        if record and record.get("tenant_id") == tenant_id:
            expires = agent_gate._parse_iso(record.get("expires_at"))
            if expires is not None:
                deadlines.append(expires.timestamp())
    except Exception:  # noqa: BLE001
        pass
    finite = [d for d in deadlines if math.isfinite(d)]
    if not finite:
        return data
    return dict(data, expires_at=min(finite))


def _harness_url() -> str:
    """§2.1 env contract (census #12 chip 2): prefer LEAF_CONVERSE_HARNESS_URL
    (scripts/start-leaf.py exports both vars to the app), fall back to
    LEAF_AUTHOR_HARNESS_URL so single-var deploys (docker-compose today) keep
    working. An empty-string value falls through to the fallback."""
    return (os.environ.get("LEAF_CONVERSE_HARNESS_URL")
            or os.environ.get("LEAF_AUTHOR_HARNESS_URL") or "").rstrip("/")


# bounded prior-context window (§2.1.2 "messages ... bounded, built by the
# turn engine") — kept simple: fold the last PRIOR_EVENTS_WINDOW raw events
# into per-turn {user, assistant} pairs, then keep only the most recent
# MAX_PRIOR_MESSAGES of those, within a BYTE budget.
#
# The count alone is not a bound. Each message's text is whatever was said, and
# an inbound message may be up to _MAX_MESSAGE_BODY_BYTES (1.5 MB), so 20 of
# them is ~30 MB of "bounded" context. That left the harness's own /turn ceiling
# with nothing to be sized against: a legitimate 1 MiB image plus ordinary
# history could exceed it, and the resulting 413 surfaced as BROKER_UNREACHABLE.
#
# TWO bounds, applied in this order: each message is clipped to
# MAX_PRIOR_MESSAGE_BYTES (tail kept, with a visible marker), then WHOLE
# messages are dropped from the oldest end until the total fits
# MAX_PRIOR_CONTEXT_BYTES. So an ordinary message — anything under the
# per-message cap, which is all of them in practice — survives verbatim or not
# at all, and only genuinely huge ones are truncated. An earlier version of this
# comment claimed at most one message is ever clipped; that was wrong, since
# four 200 KiB messages are four clipped messages.
PRIOR_EVENTS_WINDOW = 400
MAX_PRIOR_MESSAGES = 20
MAX_PRIOR_MESSAGE_BYTES = 64 * 1024
MAX_PRIOR_CONTEXT_BYTES = 256 * 1024
MAX_STANDARD_SERVICE_RECEIPTS = 8
# The ceiling the harness enforces on POST /turn (harness/src/server.ts
# MAX_TURN_BODY_BYTES). The app measures its ENCODED body against this and
# trims prior context until it fits, so the harness ceiling is an upper bound
# on what this module sends rather than a number arrived at by arithmetic over
# decoded text. Change one and change the other.
MAX_FORWARD_BYTES = 2_000_000
# The harness refuses this header above 16,384 characters, and node's own total
# header limit is the same order, so anything larger is refused before the
# handler runs. Kept strictly under both so the app never posts one.
MAX_INSTANT_ASSIGNMENT_HEADER = 8 * 1024
_TRUNCATION_MARKER = "\n[... earlier text omitted ...]"


# --------------------------------------------------------------------------- #
# exceptions (FROZEN shape — routers/agent.py, S4, catches these)
# --------------------------------------------------------------------------- #
# --------------------------------------------------------------------------- #
# in-flight turn cancellation
# --------------------------------------------------------------------------- #
# turn_id -> a callable that terminalizes THIS process's relay for that turn.
# Registered by _spawn_relay, dropped when the relay finishes. A turn whose
# relay lives in another process (or whose process restarted) is simply absent
# here, and request_cancel() falls back to terminalizing the durable row —
# so a cancel ALWAYS releases the session's CAS, never only sometimes.
_cancellers_lock = threading.Lock()
_cancellers: Dict[str, Any] = {}
_stage_authority_timers: Dict[str, Any] = {}


def is_stage_authority_hint(hint: Any) -> bool:
    """Select execution mode, never identity or permission."""
    return (isinstance(hint, dict) and hint.get("source") == "author_panel"
            and hint.get("purpose") == "stage_authority")


def read_turn_start(tenant_id: str, session_id: Optional[str],
                    turn_id: Optional[str]) -> Optional[dict]:
    """Read the tenant's app-owned turn start, if available."""
    if not session_id or not turn_id:
        return None
    try:
        return session_store.turn_started_data(session_id, turn_id, tenant_id)
    except Exception:  # noqa: BLE001 - callers retain their defaults on an unavailable record
        return None


def recorded_plan_choice(started: Optional[dict]) -> Optional[bool]:
    choice = (started or {}).get("plan_mode")
    return choice if isinstance(choice, bool) else None


def turn_plan_choice(tenant_id: str, session_id: Optional[str],
                     turn_id: Optional[str]) -> Optional[bool]:
    """Read the composer choice from the tenant's app-owned turn."""
    return recorded_plan_choice(read_turn_start(tenant_id, session_id, turn_id))


def recorded_turn_budget(started: Optional[dict]) -> Optional[Decimal]:
    """The durable per-turn USD budget on a `turn_started` payload (P4-S2c).
    Fails closed to None only when absent or unparsable: a finite value > 0
    (string, Decimal or number, never bool) is returned exactly."""
    if not isinstance(started, dict):
        return None
    raw = started.get("budget_usd")
    if raw is None or isinstance(raw, bool) or not isinstance(raw, (str, int, float, Decimal)):
        return None
    try:
        value = Decimal(str(raw))
    except (InvalidOperation, ValueError):
        return None
    if not value.is_finite() or value <= 0:
        return None
    return value


def turn_budget(tenant_id: str, session_id: Optional[str],
                turn_id: Optional[str]) -> Optional[Decimal]:
    """Read the budget recorded on the tenant's app-owned turn (multi-worker safe)."""
    return recorded_turn_budget(read_turn_start(tenant_id, session_id, turn_id))


# Ephemeral, process-local registry of the BYO credential grant of each turn
# whose harness request is in flight (P4-S2c). Never logged, never persisted:
# author sub-calls made during the turn read it so the harness can author on
# the same per-turn grant. Popped on every terminal path of the turn.
_active_turn_grants_lock = threading.Lock()
_active_turn_grants: Dict[tuple, Dict[str, Any]] = {}


def _register_turn_grant(tenant_id: str, session_id: str, turn_id: str,
                         grant: Optional[Dict[str, Any]]) -> None:
    if not isinstance(grant, dict):
        return
    with _active_turn_grants_lock:
        _active_turn_grants[(str(tenant_id), str(session_id), str(turn_id))] = dict(grant)


def _drop_turn_grant(tenant_id: str, session_id: str, turn_id: str) -> None:
    with _active_turn_grants_lock:
        _active_turn_grants.pop((str(tenant_id), str(session_id), str(turn_id)), None)
        _active_local_turns.discard((str(tenant_id), str(session_id), str(turn_id)))


# Same lifetime and posture as the grant registry above (S5d, money path): the
# turns this process dispatched on the user's local_device route. They hold no
# reservation, so the author route refuses any build bound to one.
_active_local_turns: set = set()


def _register_local_turn(tenant_id: str, session_id: str, turn_id: str) -> None:
    with _active_turn_grants_lock:
        _active_local_turns.add((str(tenant_id), str(session_id), str(turn_id)))


def active_turn_route_kind(tenant_id: str, session_id: Optional[str],
                           turn_id: Optional[str]) -> Optional[str]:
    """``local_device`` while that turn is an in-flight local turn, else None."""
    if not session_id or not turn_id:
        return None
    with _active_turn_grants_lock:
        local = (str(tenant_id), str(session_id), str(turn_id)) in _active_local_turns
    return studio_paid_turns.ROUTE_KIND_LOCAL if local else None


def active_turn_credential_grant(tenant_id: str, session_id: Optional[str],
                                 turn_id: Optional[str]) -> Optional[Dict[str, Any]]:
    """A shallow copy of the active turn's credential grant, or None."""
    if not session_id or not turn_id:
        return None
    with _active_turn_grants_lock:
        grant = _active_turn_grants.get((str(tenant_id), str(session_id), str(turn_id)))
        return dict(grant) if grant is not None else None


def finish_stage_authority(tenant_id: str, session_id: Optional[str],
                           turn_id: Optional[str], subject: Optional[str], *,
                           stop_reason: str = "stage_complete") -> bool:
    """Release only this dedicated, tenant/author-bound active turn.

    The durable server marker survives process loss. A late stage callback
    cannot release either an ordinary conversation or its replacement turn.
    """
    if not session_id or not turn_id or not subject:
        return False
    with _orphan_cancel_lock:
        started = session_store.turn_started_data(session_id, turn_id, str(tenant_id))
        if not started or started.get("stage_authority") is not True:
            return False
        active_subject = session_store.active_turn_subject(
            session_id, turn_id, str(tenant_id), None)
        if active_subject != subject:
            if active_subject is None:
                with _cancellers_lock:
                    timer = _stage_authority_timers.pop(turn_id, None)
                    _cancellers.pop(turn_id, None)
                if timer is not None:
                    timer.cancel()
            return False
        try:
            session_store.append_event(
                session_id, turn_id, "turn_complete", {"stop_reason": stop_reason})
        except Exception as exc:
            print(f"[leaf-agent] authority terminal event failed: {type(exc).__name__}",
                  file=sys.stderr, flush=True)
        finally:
            session_store.end_turn(session_id, turn_id)
            with _cancellers_lock:
                timer = _stage_authority_timers.pop(turn_id, None)
                _cancellers.pop(turn_id, None)
            if timer is not None:
                timer.cancel()
        if request_journal.enabled():
            request_journal.finish_turn(
                session_id, turn_id, state="completed", response_status=200,
                response={"turn_id": turn_id, "status": "completed",
                          "stop_reason": stop_reason})
    _kick_queued(session_id)
    return True


def _hold_stage_authority(tenant_id: str, session_id: str, turn_id: str,
                          subject: Optional[str], max_s: float) -> None:
    def finish(reason: str) -> None:
        try:
            finish_stage_authority(
                tenant_id, session_id, turn_id, subject, stop_reason=reason)
        except Exception as exc:  # keep timer/cancel failures secret-free
            print(f"[leaf-agent] authority terminal failed: {type(exc).__name__}",
                  file=sys.stderr, flush=True)

    session = session_store.get_session(session_id) or {}
    started_at = session.get("turn_started_at")
    remaining = max_s - (time.time() - float(started_at)) if started_at is not None else 0.0
    timer = threading.Timer(max(0.0, min(max_s, remaining)), lambda: finish("timeout"))
    timer.daemon = True
    with _cancellers_lock:
        previous = _stage_authority_timers.get(turn_id)
        if previous is not None:
            previous.cancel()
        _stage_authority_timers[turn_id] = timer
        _cancellers[turn_id] = lambda: finish("interrupted")
    try:
        timer.start()
    except Exception:
        finish("error")
        raise

# Serializes the ORPHAN cancel path's check-then-act. Two cancels arriving at
# once would otherwise both read `active_turn_id == turn_id` and both append a
# terminal event. Held across the re-read + append + release so the pair is
# atomic within this process.
#
# Within THIS process is the whole story by design: the app is single-writer
# (docker-compose.yml SESSIONS_DB: "SINGLE-WRITER: SQLite+WAL+threading.Lock
# assumes ONE app process — keep one replica/one uvicorn worker", and
# deploy/Dockerfile.app runs uvicorn with no --workers). The relay's own state
# — terminal_flag, proposals, turn_usage — is already per-process for the same
# reason, so a second app process would break far more than cancellation.
_orphan_cancel_lock = threading.Lock()

# A non-turn holder of the active-turn slot. routers/checkpoints.py reserves the
# slot for a restore so a turn cannot start mid-commit; it is NOT a turn, so the
# cancel route must refuse it (cancelling one would append a FALSE turn_complete,
# release the reservation, and let a real turn run while the restore is still
# writing — PR #310 review round 2, blocker 1).
RESERVATION_PREFIX = "restore-"


def is_reservation(turn_id: str) -> bool:
    return str(turn_id).startswith(RESERVATION_PREFIX)


def _register_canceller(turn_id: str, fn: Any) -> None:
    with _cancellers_lock:
        _cancellers[turn_id] = fn


def _drop_canceller(turn_id: str) -> None:
    with _cancellers_lock:
        _cancellers.pop(turn_id, None)


# --------------------------------------------------------------------------- #
# busy-turn queue (cap 1)
# --------------------------------------------------------------------------- #
# session_id -> the ONE pending prompt (text turns only — a confirm's approval
# lifecycle and a credential grant's never-persist rule both forbid queueing).
# In-process by the same single-writer argument as `_cancellers` above: the app
# runs one process, and the relay machinery this queue rides on is per-process
# already. The durable record is the `turn_queued` transcript event appended at
# enqueue time; the START is in-process best-effort, exactly like the relay it
# hands the prompt to. A process restart drops the start (the transcript still
# shows `turn_queued`), which matches how a restart orphans active relays.
#
# The slot has TWO states, and that is load-bearing (review round 1, findings
# 1 and 3): `payload["starting"]` is False while parked and True while a kicker
# is attempting the start. The slot is NOT emptied during that attempt — a
# concurrent enqueue still sees the key and answers "full" — so a second
# prompt can never be accepted into the gap where the first one's start might
# fail (which is how a 202'd prompt could otherwise be stranded on a free
# session, or an accepted prompt silently superseded). The slot empties only
# on a stable outcome: started, rejected (transcript closed), or dropped.
_queued_lock = threading.Lock()
_queued: Dict[str, Dict[str, Any]] = {}

# Startup recovery may find a queued successor still fenced by a crashed
# process's unexpired lease. One daemon timer re-runs recovery at the earliest
# such lease edge. The database remains the authority, so duplicate app
# processes or timer races cannot claim the same row twice.
_durable_recovery_lock = threading.Lock()
_durable_recovery_timer: Optional[threading.Timer] = None

# The kicker's TurnBusy-retry bound. Each retry requires a DISTINCT foreign
# turn to have acquired AND terminalized the session's CAS inside the window
# between one pop-check and one start attempt, with that turn's own terminal
# kick ALSO having lost the interleaving — each extra lap is another full
# foreign turn lifecycle squeezed into microseconds. Exhausting this bound is
# not a realistic schedule; if it ever happens the prompt stays parked and a
# LOUD stderr line says so (the next enqueue-time kick is the backstop).
_KICK_MAX_ATTEMPTS = 64

# Capabilities eligible for policy auto-approval. EXACT membership against the
# vocabulary the HARNESS actually mints - `Capability = "drawing.read" |
# "drawing.write"` (harness/src/ports/index.ts). `drawing.write` and a MISSING
# capability are ineligible: fail closed, unknown means confirm.
#
# The first cut of this set said `run_read`, which is an ENTITLEMENT key
# (entitlements.py: run_read/run_write/build), NOT a proposal capability - so
# it matched nothing in production while its tests fabricated the value and
# passed (review round 1, blocker 1). Widening this set is a money-safety
# decision, never a convenience edit, and any new member must be quoted from
# the harness Capability union.
READONLY_AUTO_CAPABILITIES = frozenset({"drawing.read"})

# The decided_by stamp for a policy decision. It is also the RESUME KEY: a
# decision carrying this actor and still unconsumed is one THIS policy made and
# may finish, which is what makes a lost CAS retryable instead of a permanent
# strand (review round 1, finding 3).
POLICY_DECIDER = "policy:auto_approve_reads"

# session_id -> confirmation_id of a policy decision that was recorded but
# whose confirm turn could not start (a lost CAS). Every terminal retries it.
#
# Without this the "resumable decision" was unreachable code: each relay owns a
# FRESH `proposals` map populated only by its own turn's events, so a later
# terminal had no way to rediscover the stranded id and the row stayed decided
# -by-policy forever - a human could not re-decide it, and under live auth
# could not consume it either (review round 2, finding 1).
#
# In-process, by the same single-writer argument as `_cancellers` and
# `_queued`. A process restart drops the retry, exactly as it drops active
# relays and queued prompts; the durable row remains and an operator can see it.
_pending_policy_lock = threading.Lock()
_pending_policy: Dict[str, List[str]] = {}
# Per session. A LIST, not one slot: terminals overlap (the CAS is released
# before auto-confirm runs), so two of them can each park a different id, and a
# single slot let the second overwrite the first — the displaced row stayed
# policy-decided and unconsumed with nothing able to rediscover it (review
# round 3).
#
# The cap is enforced BEFORE a row is decided, never by evicting one after:
# an eviction would strand whichever end it dropped. At the cap the policy
# simply stops deciding and the chips stay manual.
MAX_PENDING_POLICY = 16


class TurnBusy(Exception):
    """try_begin_turn lost the CAS — a turn is already active for this session."""


class TurnRejected(Exception):
    """The harness (or this engine, pre-flight) rejected the turn before it
    could stream. `extra` is merged top-level into the router's error body
    (e.g. {'grant_required': True}).

    `pre_harness` says the turn was rejected PROVABLY BEFORE the harness could
    have seen it, so nothing downstream can have redeemed a confirm's approval
    and the router may safely give that approval back (routers/sessions.py's
    APPROVAL GIVE-BACK note). It DEFAULTS TO FALSE — the fail-safe answer — so
    any leg that does not opt in is treated as "the harness may have acted",
    and an approval whose tool call might already be running is never
    un-spent. Only set it True where the request demonstrably never left this
    process: no POST was attempted, or the TCP connection was never
    established (ConnectTimeout).

    A plain ``requests.ConnectionError`` does NOT qualify: requests folds
    urllib3's ProtocolError into it, so it covers "the server accepted the
    request then dropped the connection before responding" as well as
    "connection refused", and those are indistinguishable here. Ambiguous
    means no rollback. (sol-critic round 2, blocker 1.)"""

    # The turn_id whose `turn_started` event was ALREADY appended when this
    # rejection was raised, else None (additive, same posture as pre_harness).
    # The queue's kicker uses it to close the failed turn's transcript with a
    # terminal `error` event — a queued start has no HTTP caller to answer, so
    # without this the prompt's turn_started would dangle forever.
    turn_id: Optional[str] = None

    def __init__(self, status_code: int, error_code: str, message: str,
                 extra: Optional[Dict[str, Any]] = None,
                 pre_harness: bool = False,
                 approval_unredeemed: bool = False,
                 retryable: Optional[bool] = None) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.error_code = error_code
        self.message = message
        self.extra = extra or {}
        self.pre_harness = pre_harness
        self._approval_unredeemed = approval_unredeemed
        # Additive: an explicit retry answer (free AI grant refusals). None
        # keeps the router's per-code default.
        self.retryable = retryable

    @property
    def approval_unredeemed(self) -> bool:
        """True when the harness PROVABLY did not redeem a confirmation, so the
        router may hand the approval back.

        Wider than `pre_harness`, which means the request never left this
        process at all. A request can reach the harness and still be refused
        before anything touches the confirmation:

          401  either the harness auth gate (before the body is even parsed) or
               GrantRequiredError, and SpineTurnAdapter.runTurn resolves the
               grant FIRST, before the session mirror and before ConverseLoop
          413  readJsonBody, before validation or runner entry
          429  GrantPoolUnavailableError, raised from that same acquisition

        Each of those consumed an approval the app had already spent, so the
        proposal was burned with no way to retry. `pre_harness` implies this,
        never the reverse. It still DEFAULTS TO FALSE, so any leg that has not
        been reasoned about is treated as "the harness may have acted"."""
        return self.pre_harness or self._approval_unredeemed


# --------------------------------------------------------------------------- #
# session guard
# --------------------------------------------------------------------------- #
def _require_session(tenant_id: str, session_id: str) -> Dict[str, Any]:
    """404-not-403 posture (matches routers/jobs.py's cross-tenant pattern):
    an unknown id and a real-but-foreign-tenant id look identical to the caller."""
    sess = session_store.get_session(session_id)
    if sess is None or str(sess.get("tenant_id")) != str(tenant_id):
        raise TurnRejected(404, ErrorCode.SESSION_NOT_FOUND,
                           f"unknown session_id {session_id!r}")
    return sess


# --------------------------------------------------------------------------- #
# bounded prior-context messages[]
# --------------------------------------------------------------------------- #
def _prior_messages(session_id: str, exclude_turn_id: str) -> List[Dict[str, str]]:
    """Fold the recent event log into `[{role, text}, ...]`: a `user` message
    per prior turn's `turn_started.data.text` (confirm-only turns contribute no
    user text) and an `assistant` message per prior turn's concatenated
    `text_delta.data.text`, but ONLY for turns that actually completed
    (`turn_complete`/`error` seen) — an in-flight turn never contributes a
    partial assistant message. Validated standard-service receipts are folded
    independently because their terminal event may have aged out of the raw
    window. Receipt IDs are deduplicated and count-bounded. `exclude_turn_id`
    keeps the CURRENT turn out of its own prior context."""
    events = session_store.recent_events(session_id, PRIOR_EVENTS_WINDOW)
    # A private lookup can influence every later word in the turn. Keep the
    # original transcript for the user, but never replay it to another model.
    private_turns = {ev.get("turn_id") for ev in events
                     if ev.get("type") == "tool_call"
                     and isinstance(ev.get("data"), dict)
                     and ev["data"].get("private_library_lookup") is True}
    order: List[str] = []
    by_turn: Dict[str, Dict[str, Any]] = {}
    receipts: Dict[str, str] = {}
    approval_statuses: Dict[str, str] = {}
    for ev in events:
        tid = ev.get("turn_id")
        if not tid or tid == exclude_turn_id or tid in private_turns:
            continue
        slot = by_turn.get(tid)
        if slot is None:
            slot = {"user": None, "parts": [], "terminal": False}
            by_turn[tid] = slot
            order.append(tid)
        etype = ev.get("type")
        data = ev.get("data") or {}
        if etype == "turn_started":
            slot["started"] = True
            text = data.get("text")
            if isinstance(text, str) and text:
                slot["user"] = text
        elif etype == "text_delta":
            piece = data.get("text")
            if isinstance(piece, str):
                slot["parts"].append(piece)
        elif etype == "standard_service_approval_receipt":
            receipt_id = data.get("receipt_id")
            artifact_ids = data.get("artifact_ids", [])
            valid_receipt = (
                data.get("status") == "completed"
                and isinstance(receipt_id, str)
                and len(receipt_id) == 64
                and all(char in "0123456789abcdef" for char in receipt_id)
            )
            valid_artifacts = standard_service_contract.valid_artifact_ids(
                artifact_ids
            )
            if valid_receipt and valid_artifacts:
                suffix = (
                    f" Artifacts: {', '.join(artifact_ids)}."
                    if artifact_ids else ""
                )
                receipts[receipt_id] = (
                    f"Standard service approval completed. Receipt: {receipt_id}.{suffix}"
                )
                while len(receipts) > MAX_STANDARD_SERVICE_RECEIPTS:
                    del receipts[next(iter(receipts))]
        elif etype == "standard_service_approval_status":
            approval_id = data.get("approval_id")
            valid_approval_id = (
                data.get("status") == "uncertain"
                and isinstance(approval_id, str)
                and 8 <= len(approval_id) <= 256
                and all(
                    char in "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-"
                    for char in approval_id
                )
            )
            if valid_approval_id:
                approval_statuses[approval_id] = (
                    "Standard service approval outcome is uncertain and will not be "
                    f"retried. Approval: {approval_id}."
                )
                while len(approval_statuses) > MAX_STANDARD_SERVICE_RECEIPTS:
                    del approval_statuses[next(iter(approval_statuses))]
        elif etype in ("turn_complete", "error"):
            slot["terminal"] = True
            # The session records the attempted prompt before provider admission.
            # Keep the event for audit, but do not present the rejected prompt to
            # the next model as prior instructions, even if the retry was edited.
            if etype == "error" and isinstance(data, dict):
                error = data.get("error")
                if isinstance(error, dict) and error.get("error_code") == ErrorCode.GRANT_REQUIRED:
                    slot["grant_rejected"] = True

    messages: List[Dict[str, str]] = []
    for tid in order:
        slot = by_turn[tid]
        if slot.get("grant_rejected") and not slot["parts"]:
            continue
        if slot["user"]:
            messages.append({"role": "user", "text": slot["user"]})
        # If the start aged out, a private lookup marker could have aged out
        # too. Never reconstruct an assistant reply from that partial window.
        if slot.get("started") and slot["terminal"] and slot["parts"]:
            messages.append({"role": "assistant", "text": "".join(slot["parts"])})
    standard_service_events = [*receipts.values(), *approval_statuses.values()]
    if standard_service_events:
        messages.append({"role": "assistant", "text": "\n".join(standard_service_events)})
    return _fit_prior_context(messages[-MAX_PRIOR_MESSAGES:])


def _encode_turn_body(payload: Dict[str, Any]) -> bytes:
    """Serialise the forwarded turn, dropping OLDEST prior messages until the
    encoded bytes fit MAX_FORWARD_BYTES.

    Measured, not calculated. A byte budget over decoded text is not a bound on
    what goes on the wire: JSON escapes `"` to two bytes and a control character
    to six, so 262,144 bytes of quotes serialise to 524,288 — and the arithmetic
    that sized the harness ceiling also assumed a fixed allowance for a
    confirmation proposal whose `params` have no size limit at all. Both holes
    close the same way: encode, look at the length, and trim until it fits.

    Encoded with ensure_ascii=False (see the caller) so non-ASCII text costs its
    UTF-8 length rather than six bytes per character."""
    def encode(body: Dict[str, Any]) -> bytes:
        return json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")

    raw = encode(payload)
    messages = payload.get("messages")
    if not isinstance(messages, list):
        return raw
    # Oldest first: the newest context is the context worth keeping, and this is
    # the same direction _fit_prior_context already spends its budget.
    while len(raw) > MAX_FORWARD_BYTES and messages:
        messages.pop(0)
        raw = encode(payload)
    return raw


def _clip(text: str) -> str:
    """Keep the TAIL of an over-long message: the end of a turn carries the
    conclusion, and for a user message it is where the actual ask usually is."""
    raw = text.encode("utf-8")
    if len(raw) <= MAX_PRIOR_MESSAGE_BYTES:
        return text
    marker = _TRUNCATION_MARKER.encode("utf-8")
    keep = raw[-(MAX_PRIOR_MESSAGE_BYTES - len(marker)):]
    # The cut can land mid-codepoint; drop the partial leading character.
    return marker.decode("utf-8") + keep.decode("utf-8", "ignore")


def _fit_prior_context(messages: List[Dict[str, str]]) -> List[Dict[str, str]]:
    """Clip each message to MAX_PRIOR_MESSAGE_BYTES, then drop whole messages
    from the OLDEST end until the total fits MAX_PRIOR_CONTEXT_BYTES. Newest
    context is the context worth keeping, so the budget is spent from the end.

    Note that clipping applies to EVERY message that is individually over the
    per-message cap, not just the newest one: several huge messages produce
    several clipped survivors."""
    kept: List[Dict[str, str]] = []
    total = 0
    for msg in reversed(messages):
        text = _clip(msg["text"])
        size = len(text.encode("utf-8"))
        if kept and total + size > MAX_PRIOR_CONTEXT_BYTES:
            break
        kept.append({"role": msg["role"], "text": text})
        total += size
    kept.reverse()
    return kept


def _safe_json(resp: "requests.Response") -> Optional[Dict[str, Any]]:
    try:
        body = resp.json()
        return body if isinstance(body, dict) else None
    except ValueError:
        return None


PROVIDER_UNAVAILABLE = studio_paid_turns.PROVIDER_UNAVAILABLE


def _reports_no_spend(body: Any) -> bool:
    """True unless a harness refusal body reports model spend. The one rule
    lives in :func:`studio_paid_turns.reports_no_spend` (fails toward the full
    hold)."""
    return studio_paid_turns.reports_no_spend(body)


def _terminal_error_code(data: Any) -> Optional[str]:
    """The error code of a terminal event, from either wire shape, else None."""
    if not isinstance(data, dict):
        return None
    error = data.get("error")
    candidates = [data.get("errorCode"), data.get("error_code")]
    if isinstance(error, dict):
        candidates = [error.get("error_code"), error.get("errorCode"), error.get("code")] + candidates
    for code in candidates:
        if isinstance(code, str) and code:
            return code
    return None


def _safe_retry_after_s(raw: Any) -> Optional[float]:
    """Fail-closed extraction of the harness 429 body's `retry_after_s`.

    This repo is public: the only thing allowed to cross from the harness's
    429 body into the app's error envelope is this one non-negative, finite
    number — never the harness's message text, a token, a mount/tenant id, or
    any other unrecognized field. `bool` is a `int` subclass in Python, so it
    is excluded explicitly rather than let `True`/`False` masquerade as 1/0.
    Anything that is not cleanly numeric, or is negative/NaN/inf, is omitted
    rather than passed through — the field is ABSENT, never null or garbage."""
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    value = float(raw)
    if not math.isfinite(value) or value < 0:
        return None
    return value


# --------------------------------------------------------------------------- #
# start_turn
# --------------------------------------------------------------------------- #
def validate_answers(value: Any) -> None:
    if not isinstance(value, dict) or set(value) != {"question_id", "answers"}:
        raise ValueError("answers must identify a question card and its answers")
    if not isinstance(value["question_id"], str) or not value["question_id"]:
        raise ValueError("answers require a question_id")
    answers = value["answers"]
    if not isinstance(answers, dict) or not 1 <= len(answers) <= 4:
        raise ValueError("a card takes 1 to 4 answers")
    for key, answer in answers.items():
        if key not in ("q1", "q2", "q3", "q4") or not isinstance(answer, dict):
            raise ValueError("invalid answer key or value")
        if set(answer) == {"other"}:
            if not isinstance(answer["other"], str) or not 1 <= len(answer["other"]) <= 500:
                raise ValueError("other must be 1 to 500 characters")
        elif set(answer) == {"labels"}:
            labels = answer["labels"]
            if (not isinstance(labels, list) or not 1 <= len(labels) <= 4
                    or any(not isinstance(label, str) or not 1 <= len(label) <= 60 for label in labels)):
                raise ValueError("select 1 to 4 labels of 1 to 60 characters")
        else:
            raise ValueError("an answer must contain either labels or other")


def start_turn(tenant_id: str, session_id: str, *, text: Optional[str] = None,
               plan_mode: Optional[bool] = None,
               confirm: Optional[Dict[str, Any]] = None,
               classifier_hint: Optional[Dict[str, Any]] = None,
               model: Optional[str] = None,
               credential_grant: Optional[Dict[str, Any]] = None,
               dispatch_source: Optional[str] = None,
               effort: Optional[str] = None,
               images: Optional[List[Dict[str, str]]] = None,
               answers: Optional[Dict[str, Any]] = None,
               budget_usd: Optional[Union[Decimal, float, int]] = None,
               tier: Optional[str] = None,
               subject: Optional[str] = None,
               queued_id: Optional[str] = None,
               entitlement_tier: Optional[str] = None,
               entitlement_roles: Optional[tuple] = None,
               entitlement_elevated: Optional[bool] = None,
               request_id: Optional[str] = None,
               turn_id: Optional[str] = None,
               journal_claimed: bool = False,
               entity_scope: Optional[Dict[str, Any]] = None,
               project_execution_context: Optional[Dict[str, Any]] = None,
               integration_capture=None,
               on_terminal: Optional[Callable[[str, Dict[str, Any], str], None]] = None) -> str:
    # `on_terminal(turn_id, usage, stop_reason)` (P4-S3a, additive): called once
    # from the relay's _finalize_terminal with the raw turn_usage dict. Only the
    # streamed path calls it; a synchronous raise from here is the caller's to
    # settle. It must never raise; any exception is swallowed there.
    if queued_id is not None or journal_claimed:
        integration_capture = None
    if budget_usd is not None:
        # Validate (and clamp) before anything is recorded or sent to the harness.
        try:
            budget_usd = clamp_turn_budget(budget_usd)
        except ValueError as exc:
            raise TurnRejected(422, ErrorCode.BAD_PARAMS, str(exc), pre_harness=True) from exc
    if answers is not None:
        try:
            validate_answers(answers)
        except ValueError as exc:
            raise TurnRejected(400, ErrorCode.BAD_PARAMS, str(exc), pre_harness=True) from exc
        if text is not None or images is not None or confirm is not None or queued_id is not None:
            raise TurnRejected(400, ErrorCode.BAD_PARAMS, "answers must be the only input on an unqueued turn",
                               pre_harness=True)
    project_principal = tenant_id
    entity_scope = deepcopy(entity_scope)
    # In live auth this is a deps.TenantContext, a str subclass carrying the
    # verified claim. Snapshot the claim before normalizing to the frozen
    # string tenant_id used on the harness wire. Off-auth callers are plain
    # strings and retain the existing broker/demo fallback. An explicit `tier`
    # (additive keyword) wins: the queue's kicker holds only the plain string
    # tenant_id, so it passes the tier it snapshotted at enqueue time.
    if tier is None:
        tier = getattr(tenant_id, "tier", None)
    # The verified subject that opened this turn, snapshotted with the tier.
    # The harness back-edge authenticates as a tenant and cannot assert a user,
    # so protected authoring resolves the author from this record instead.
    if subject is None:
        subject = getattr(tenant_id, "subject", None)
    # For the terminal-time policy auto-confirm (same posture as the queue
    # kicker's enqueue-time snapshot): resolve while the principal object is
    # still in hand, before it is flattened to a plain string. An explicit
    # snapshot (additive keywords) wins, exactly like `tier` above — the queue
    # kicker holds only the flattened string, whose live resolution would
    # erase a role-only principal's authority mid-promotion (sol-critic
    # round 1, finding 4). The TIER half of that snapshot must ride too:
    # resolving the flattened string falls OPEN to the "demo" tier, so a
    # promoted restricted-tier turn's terminal auto-confirm would consult
    # demo-tier entitlements instead of the principal's own.
    if entitlement_tier is None:
        entitlement_tier = entitlements.resolve_studio_tier(tenant_id)
    if entitlement_roles is None:
        entitlement_roles, entitlement_elevated = entitlements.resolve_roles(tenant_id)
    else:
        import roles as _roles_mod  # noqa: PLC0415 — same lazy seam as entitlements
        entitlement_roles = _roles_mod.normalize_role_names(entitlement_roles)
        entitlement_elevated = entitlement_elevated is True
    tenant_id = str(tenant_id)
    sess = _require_session(tenant_id, session_id)
    if (sess.get("org_id") is None and sess.get("project_id") is None
            and not session_store.is_standalone_revit_exemption(sess)
            and not drawing_access.standalone_drawing_readable(
                sess["tenant_id"], sess.get("drawing_id"),
            )):
        raise TurnRejected(404, ErrorCode.SESSION_NOT_FOUND,
                           f"unknown session_id {session_id!r}", pre_harness=True)
    if project_execution_context is not None:
        try:
            project_execution_context = project_context_binding.validate_binding(project_execution_context)
            if (str(sess.get("project_id")) != project_execution_context["project_id"]
                    or str(sess.get("org_id")) != project_execution_context["organization_id"]):
                raise project_context_binding.ContextError("project_context_session_mismatch")
        except project_context_binding.ContextError as exc:
            raise TurnRejected(exc.status_code, ErrorCode.BAD_PARAMS, str(exc), pre_harness=True) from exc

    # The approval resume continues the author action on a new app turn.
    if confirm is not None:
        confirmation_id = confirm.get("confirmation_id")
        approval = None
        if isinstance(confirmation_id, str):
            try:
                approval = session_store.get_approval(confirmation_id)
            except Exception:  # noqa: BLE001 - unreadable choice retains the rollout default
                approval = None
        is_plan_confirm = (
            confirm.get("kind") == "propose_build_plan"
            or (approval is not None
                and approval.get("kind") == "propose_build_plan"
                and approval.get("tenant_id") == tenant_id
                and approval.get("session_id") == session_id)
        )
        if is_plan_confirm and customization_flags.plan_mode_enabled(tenant_id):
            # Approving or declining a build plan must remain in plan mode even
            # if the caller toggled plan_mode=False after the card appeared.
            plan_mode = True
        elif (plan_mode is None and confirm.get("approved") is True
              and approval is not None and approval.get("kind") == "author_tool"
              and approval.get("tenant_id") == tenant_id
              and approval.get("session_id") == session_id
              and turn_plan_choice(tenant_id, session_id, approval.get("turn_id")) is False):
            plan_mode = False

    authority_only = is_stage_authority_hint(classifier_hint)
    if authority_only and (not subject or confirm is not None or images or answers is not None
                           or credential_grant is not None or queued_id is not None):
        raise TurnRejected(400, ErrorCode.BAD_PARAMS,
                           "stage authority requires an authenticated plain-text turn",
                           pre_harness=True)

    turn_id = turn_id or str(uuid.uuid4())
    max_s = turn_max_s()
    fused_journal_turn = request_id is not None and request_journal.enabled()
    if fused_journal_turn and not journal_claimed:
        if not request_journal.begin_request_and_turn(
            request_id, turn_id, lease_seconds=max_s, session_id=session_id,
            stale_after_s=max_s, tier=tier, subject=subject,
        ):
            raise TurnBusy(f"request {request_id!r} is already active")
    if not fused_journal_turn and not session_store.try_begin_turn(
        session_id, turn_id, max_s, tier=tier, subject=subject,
    ):
        raise TurnBusy(f"session {session_id!r} already has an active turn")

    # The durable transcript source: whatever drove this turn (a fresh user
    # message OR the resume of a halted turn), plus the optional dispatcher
    # hint. classifier_hint stays off the top-level wire body and rides only
    # inside the optional app-built context_packet.
    # Strip a pasted BYO credential BEFORE the transcript append below, so it is
    # never durable here and never rides the wire. See _scrub_secret.
    _secret = _grant_secret(credential_grant)
    if _secret:
        text = _scrub_secret(text, _secret)
        if answers is not None:
            answers = _scrub_tree(answers, _secret)
        if confirm is not None and isinstance(confirm.get("feedback"), str):
            confirm = {**confirm, "feedback": _scrub_secret(confirm["feedback"], _secret)}
        # Scrub before both the durable log and context packet (see _scrub_tree).
        if classifier_hint is not None:
            classifier_hint = _scrub_tree(classifier_hint, _secret)
        # Image base64 is deliberately NOT scrubbed. Literal secret scanning is
        # O(n) for each secret and binary image data is not a realistic secret
        # sink. Images are bounded and validated at the HTTP boundary.
        # `confirm` is deliberately NOT scrubbed. Its proposal is built
        # server-side from the STORED approval row (routers/sessions.py builds
        # {tool, params, capability} from `approval`, never from the client), so
        # a caller cannot inject a credential into it. When the SAME grant was
        # mounted on the propose turn, its params are clean already: this scrub
        # ran on that turn's prompt before the model ever saw it.
        #
        # That invariant is NOT absolute, and deliberately so. A proposal made
        # with NO grant, with a DIFFERENT grant, or before this code existed can
        # contain a value later mounted as the confirm turn's grant. Scrubbing it
        # here still would not help: that value was already user content, already
        # seen by the model, and already persisted in the propose turn's
        # transcript — so the approval row is a second copy of an existing leak,
        # not a new one. Proposal-time scrubbing cannot help either, since it
        # cannot know a future, different grant.
        #
        # Scrubbing it anyway is actively harmful: the app gate binds an approval
        # to the EXACT argument hash, so rewriting the approved args makes
        # redemption fail as `args_mismatch` on the documented store-loss
        # recovery path, where spineTurnAdapter rebuilds its confirmation mirror
        # from this proposal. That is the same self-inflicted break that the
        # sink-scrubbing attempt caused in rounds 3-5.
        # (sol-critic PR #123 round 8, blocker 1.)

    user_data: Dict[str, Any] = {}
    if plan_mode is not None:
        user_data["plan_mode"] = plan_mode
    if entity_scope is not None:
        user_data["entity_scope"] = deepcopy(entity_scope)
    if project_execution_context is not None:
        user_data[project_context_binding.KEY] = deepcopy(project_execution_context)
    if text is not None:
        user_data["text"] = text
    if answers is not None:
        user_data["answers"] = answers
    if images:
        # The harness receives full bytes on this turn's wire request. The
        # durable event intentionally keeps only replay-safe metadata, so every
        # later transcript fetch and prior-context build cannot multiply image
        # payloads. The client renders an honest placeholder after reload.
        user_data["images"] = [
            {"media_type": image["media_type"], "bytes": len(base64.b64decode(image["data"]))}
            for image in images
        ]
    if queued_id is not None:
        # The promoted-from-queue identity, TRANSCRIPT-ONLY (additive event
        # field; the frozen harness wire payload below never carries it). The
        # client's queued-note reconciliation keys on this id — text matching
        # was race-prone when two prompts shared identical text (PR #305
        # review round 2).
        user_data["queued_id"] = queued_id
    if confirm is not None:
        user_data["confirm"] = confirm
    if classifier_hint is not None:
        user_data["classifier_hint"] = classifier_hint
    if authority_only:
        user_data["stage_authority"] = True
    if budget_usd is not None:
        # Durable per-turn cap (P4-S2c): author sub-calls on ANY worker read it
        # from this same store so an omitted or larger request budget never widens.
        user_data["budget_usd"] = str(budget_usd)
    existing_authority =(session_store.turn_started_data(session_id, turn_id, tenant_id)
                          if authority_only else None)
    if existing_authority is None:
        session_store.append_event(session_id, turn_id, "turn_started", user_data)
    elif existing_authority.get("stage_authority") is not True:
        raise TurnRejected(409, ErrorCode.BAD_PARAMS,
                           "turn is not dedicated stage authority", pre_harness=True)

    if authority_only:
        # This is an app-owned authority lifetime, not a model conversation.
        # Recovery enters this same branch with the journal's saved hint.
        integration_capture = None
        _hold_stage_authority(tenant_id, session_id, turn_id, subject, max_s)
        return turn_id

    paid = None

    def _release_cas(no_model: bool = False, local_error: Optional[str] = None) -> None:
        # `no_model`: the harness provably never called a model (a pre-harness
        # or approval-unredeemed refusal), so a free-grant hold settles at 0;
        # every other synchronous failure settles a grant hold in full.
        if isinstance(paid, studio_paid_turns.GrantTurn):
            paid.finish({}, no_model=no_model)
        elif isinstance(paid, studio_paid_turns.LocalTurn):
            # A refused local turn is a failed turn: its one $0 row (or none
            # for local_turn_busy).
            paid.finish({}, local_error or "turn_rejected")
        elif paid is not None:
            paid.finish({})
        # Synchronous rejections release the CAS HERE, not through the relay's
        # _finalize_terminal — so without this kick, a DIRECT turn that wins
        # the CAS while a kicker has the queue claimed and then rejects
        # synchronously leaves the parked prompt stranded on a free session
        # (review round 2, finding 1: the kicker saw "genuinely busy" and
        # trusted a terminal kick that never comes on this path). Re-entrancy
        # is safe: when THIS start_turn was itself invoked by a kicker, the
        # slot's `starting` claim is still held, so the nested kick returns
        # immediately.
        _drop_turn_grant(tenant_id, session_id, turn_id)
        session_store.end_turn(session_id, turn_id)
        # BOTH follow-ups, like every other slot releaser (review round 9: the
        # queue kick alone left a policy decision parked against this exact
        # release with nothing to retry it). tier/entitlement_tier are the
        # snapshots this start_turn already took. Re-entrancy is bounded the
        # same way as the kick: a nested attempt on a cid that is mid-flight
        # sees its transient consumed/claimed state and stands down.
        _auto_confirm_reads(tenant_id, session_id, {}, tier, entitlement_tier,
                            entitlement_roles, entitlement_elevated, subject)
        _kick_queued(session_id)

    def _rejected(*args: Any, **kwargs: Any) -> TurnRejected:
        # Every rejection BELOW this point happens after `turn_started` was
        # appended — tag the turn_id so a queued start's kicker can close the
        # transcript it opened (see TurnRejected.turn_id).
        exc = TurnRejected(*args, **kwargs)
        exc.turn_id = turn_id
        return exc

    harness_url = _harness_url()
    if not harness_url:
        _release_cas()
        # pre_harness: there is no URL, so no POST is even attempted — the
        # harness cannot have redeemed a confirm's approval.
        raise _rejected(502, ErrorCode.BROKER_UNREACHABLE,
                        "neither LEAF_CONVERSE_HARNESS_URL nor "
                        "LEAF_AUTHOR_HARNESS_URL is configured",
                        pre_harness=True)

    payload: Dict[str, Any] = {
        "tenant_id": tenant_id,
        "session_id": session_id,
        "turn_id": turn_id,
        "drawing_id": (project_execution_context["drawing_id"]
                       if project_execution_context is not None else sess["drawing_id"]),
        "messages": _prior_messages(session_id, exclude_turn_id=turn_id),
    }
    if text is not None:
        payload["text"] = text
    if answers is not None:
        payload["answers"] = answers
    if confirm is not None:
        payload["confirm"] = confirm
    # The current harness validator accepts and ignores unknown fields. Forward
    # this additive field now so its image-content-block lane can consume it
    # without another server release.
    if images:
        payload["images"] = images

    # "Mount your LLM" (additive wire fields, only present when in play):
    #   - model: the per-turn override wins, else the session's stored model; an
    #     unknown id is dropped so the harness applies its env default rather than
    #     erroring (the app router already 400s unknown ids at the entry).
    #   - credential_grant: forwarded verbatim, NEVER logged, NEVER persisted.
    effective_model = model if model is not None else sess.get("model")
    # effort rides only a turn that runs on the org's own key (credential_grant is
    # the stored BYOK grant). A BYOK-only model needs the same proof.
    byok_turn = credential_grant is not None and effort in BYOK_EFFORTS
    if byok_turn:
        payload["effort"] = effort
    if is_allowed_model(effective_model) and (byok_turn or effective_model not in BYOK_ONLY_MODELS):
        payload["model"] = effective_model
    if credential_grant is not None:
        payload["credential_grant"] = credential_grant
    #   - budget_usd: per-turn USD cap, clamped to LEAF_TURN_BUDGET_MAX_USD.
    forward_turn_budget(payload, budget_usd)
    instant_assignment = None
    if entity_scope is None:
        if project_execution_context is not None:
            instant_assignment = instant_execution.project_assignment(
                project_principal, session_id, project_execution_context)
        elif not sess.get("project_id") and not sess.get("org_id"):
            instant_assignment = instant_execution.assignment_for_session(tenant_id, session_id)
    harness_headers = broker_client.harness_headers()
    if project_execution_context is not None:
        # Constant marker only. The execution back-edge resolves durable turn custody.
        harness_headers["x-leaf-project-execution"] = "canonical-read"
    # Plan-first rides the SIDECAR, not the frozen turn body (the
    # instant-assignment precedent): consumed by the harness before the runner
    # starts, never in the transcript. Reading the policy can never sink a
    # turn — an unreadable policy simply omits the header, which the harness
    # treats as confirm_all: the SAFE direction (nothing widens).
    current_policy = None
    try:
        current_policy = session_policy.get_policy(session_id, tenant_id)
        if current_policy == "plan_first":
            harness_headers["x-leaf-approval-policy"] = "plan_first"
    except Exception:  # noqa: BLE001
        pass
    if instant_assignment is not None:
        # Keep the frozen turn body exact. This authenticated sidecar header is
        # consumed before the runner starts and never enters the transcript.
        encoded = json.dumps(instant_assignment, separators=(",", ":")).encode("utf-8")
        header = base64.urlsafe_b64encode(encoded).decode("ascii")
        # BOUNDED HERE, not only at the harness. Assignment validation keeps
        # extra fields and has no serialised-size limit, so this header could
        # outgrow both the harness's own 16,384 check and node's total header
        # limit — and a request refused by node's PARSER never reaches the
        # handler, so it comes back as 431 rather than anything this module
        # classifies. Refusing locally keeps that off the wire entirely, which
        # also means a confirm turn cannot be spent on it.
        if len(header) > MAX_INSTANT_ASSIGNMENT_HEADER:
            _release_cas()
            raise _rejected(413, ErrorCode.BAD_PARAMS,
                            "instant assignment header is too large",
                            pre_harness=True)
        harness_headers["x-leaf-instant-assignment"] = header

    try:
        packet_plan_mode = False if current_policy == "studio_direct" else plan_mode
        revit_context = session_store.get_session_revit_context(session_id, tenant_id, sess=sess)
        # Project turns ground on their bound drawing or explicitly have no drawing.
        payload["context_packet"] = context_packet.build_packet(
            tenant_id, payload["drawing_id"], classifier_hint=classifier_hint,
            viewer_subject=subject,
            **({"plan_mode": packet_plan_mode} if packet_plan_mode is not None else {}),
            project_bound=project_execution_context is not None,
            project_without_drawing=(project_execution_context is None and entity_scope is None
                                     and bool(sess.get("project_id"))),
            studio_direct=(current_policy == "studio_direct"),
            entitlements_override=entitlements.entitlements_for(
                entitlement_tier, entitlement_roles, entitlement_elevated),
            grant_timeout_s=CONTEXT_PACKET_GRANT_TIMEOUT_S,
            project_principal=project_principal, session_id=session_id,
            turn_id=turn_id, turn_max_age_s=max_s,
            **({"revit_context": revit_context} if revit_context is not None else {}),
        )
    except Exception as exc:  # noqa: BLE001 - advisory grounding must not fail a turn
        print(f"[leaf-agent] context packet omitted: {type(exc).__name__}", file=sys.stderr)

    # Encoded HERE rather than via `json=`, because requests' default encoder
    # sets ensure_ascii=True and escapes every non-ASCII character to \uXXXX.
    # That turns one emoji into 12 bytes and one CJK character into 6, so a
    # 1,499,999-byte browser body could arrive at the harness as ~4.5 MB and
    # blow a ceiling sized against the byte count the app actually accepted.
    # UTF-8 is valid JSON, is what the browser sent, and makes the forwarded
    # size track the inbound size instead of a 6x worst case.
    try:
        # LocalLink (S5): the local/hosted decision, made ONCE per turn from the
        # harness's route record. An unreadable route is hosted: a normal
        # reservation, so a read failure can never yield an unheld turn.
        try:
            turn_route = studio_paid_turns.resolve_turn_route(harness_url, project_principal, subject)
        except Exception:  # noqa: BLE001 - fail closed for money
            turn_route = studio_paid_turns.HOSTED_ROUTE
        paid = studio_paid_turns.reserve_turn(
            project_principal, subject, sess, turn_id,
            clamp_turn_budget(budget_usd) or turn_budget_max_usd(), credential_grant,
            route=turn_route,
        )
        import trial_actor  # noqa: PLC0415 - same lazy seam as studio_paid_turns
        if (isinstance(subject, str) and subject.strip()
                and not trial_actor.is_guest_subject(subject)):
            # Every non-guest turn carries the verified subject (never a client
            # value) its local_device route is keyed on, so the harness refuses
            # a contradiction either way: a local-marked turn off the relay, and
            # a hosted-marked turn for a user whose route is local (route_mismatch).
            harness_headers["x-leaf-subject"] = subject
        if isinstance(paid, studio_paid_turns.LocalTurn):
            # No hold, no budget rewrite: the terminal writes the one $0 usage row.
            # A local turn spends nothing, so it carries no budget ceiling.
            payload.pop("budget_usd", None)
            local_terminal = on_terminal
            local_turn = paid

            def finish_local(completed_id, usage, reason, error_code=None):
                local_turn.finish(usage, error_code, stop_reason=reason)
                if local_terminal is not None:
                    local_terminal(completed_id, usage, reason)

            finish_local.accepts_error_code = True  # type: ignore[attr-defined]
            on_terminal = finish_local
        elif isinstance(paid, studio_paid_turns.GrantTurn):
            # R1: the hold is the harness ceiling, so spend stops at the hold.
            payload["budget_usd"] = float(paid.budget)
            grant_terminal = on_terminal
            grant_turn = paid

            def finish_grant(completed_id, usage, reason, error_code=None):
                # A capped turn ends turn_complete{cap_hit}; its terminal carries no error code.
                grant_turn.finish(usage, error_code or ("cap_hit" if reason == "cap_hit" else None))
                if grant_terminal is not None:
                    grant_terminal(completed_id, usage, reason)

            finish_grant.accepts_error_code = True  # type: ignore[attr-defined]
            on_terminal = finish_grant
        elif paid is not None:
            payload["budget_usd"] = float(paid.budget)
            previous_terminal = on_terminal

            def finish_paid(completed_id, usage, reason):
                paid.finish(usage)
                if previous_terminal is not None:
                    previous_terminal(completed_id, usage, reason)

            on_terminal = finish_paid
        # The same decision rides the dispatch; the harness refuses a contradiction.
        payload.update(turn_route.dispatch_fields())
        body = _encode_turn_body(payload)
    except studio_paid_turns.GrantRefused as exc:
        _release_cas(no_model=True)
        raise _rejected(exc.status_code, exc.error_code, exc.message, extra=exc.extra,
                        pre_harness=True, retryable=exc.retryable) from None
    except studio_paid_turns.PaymentRequired as exc:
        _release_cas()
        raise _rejected(402, ErrorCode.LLM_QUOTA_EXHAUSTED, str(exc),
                        pre_harness=True) from None
    except Exception:
        _release_cas(no_model=True)
        raise _rejected(503, ErrorCode.INTERNAL, "Studio could not verify the run budget. Try again.",
                        pre_harness=True) from None
    grant_hold = paid if isinstance(paid, studio_paid_turns.GrantTurn) else None
    harness_headers["content-type"] = "application/json"
    if len(body) > MAX_FORWARD_BYTES:
        # Nothing left to trim: the user's own message does not fit. Answer here
        # rather than posting a body the harness will refuse — same status and
        # code the harness would have produced, minus a pointless round trip,
        # and provably before anything could redeem a confirmation.
        _release_cas(no_model=True)
        raise _rejected(413, ErrorCode.BAD_PARAMS,
                        "the turn payload exceeded the harness body ceiling",
                        pre_harness=True)
    if grant_hold is not None:
        # Pin the server-owned free-grant model for this org before the turn.
        # The platform key rides this PUT only because the hold is active.
        try:
            studio_paid_turns.ensure_grant_route(harness_url, tenant_id, grant_hold)
        except studio_paid_turns.GrantRefused as exc:
            _release_cas(no_model=True)
            raise _rejected(exc.status_code, exc.error_code, exc.message, extra=exc.extra,
                            pre_harness=True, retryable=exc.retryable) from None
    try:
        if integration_capture is not None:
            integration_capture(session_id, turn_id, max_s)
    except Exception:
        pass  # No credential or provider exception enters diagnostics.
    finally:
        integration_capture = None
    # Ephemeral, for author sub-calls during THIS turn only; every exit below
    # drops it (_release_cas, or the relay's _finalize_terminal).
    _register_turn_grant(tenant_id, session_id, turn_id, credential_grant)
    if isinstance(paid, studio_paid_turns.LocalTurn):
        # Dropped with the grant on every exit; the author route refuses builds bound to it.
        _register_local_turn(tenant_id, session_id, turn_id)
    byok_openrouter = False
    if grant_hold is not None:
        # Leaf's platform key, ONLY while this turn holds its free-grant hold
        # (a grant turn has no BYOK key: reserve_turn checked precedence).
        harness_headers.update(grant_hold.gateway_headers())
    else:
        openrouter_headers = broker_client.openrouter_gateway_headers(sess.get("org_id") or tenant_id)
        harness_headers.update(openrouter_headers)
        byok_openrouter = studio_paid_turns.has_usable_gateway_key(openrouter_headers)
    turn_receipt = studio_paid_turns.turn_receipt(
        paid, dispatch_source=dispatch_source, byok_openrouter=byok_openrouter)
    try:
        resp = requests.post(f"{harness_url}/turn", data=body,
                             headers=harness_headers,
                             stream=True, timeout=(5, max_s))
        if resp.status_code == 503 and (_safe_json(resp) or {}).get("errorCode") == "harness_draining":
            # A draining harness task refused before reading the body or entering the runner, so
            # nothing ran. One retry on a fresh connection reaches a healthy task.
            resp.close()
            time.sleep(1)
            resp = requests.post(f"{harness_url}/turn", data=body,
                                 headers=harness_headers,
                                 stream=True, timeout=(5, max_s))
    except requests.exceptions.ConnectTimeout as exc:
        # The ONLY pre_harness leg here. A connect-phase timeout means the TCP
        # connection was never established, so no byte of this request reached
        # the harness.
        #
        # ConnectTimeout subclasses BOTH ConnectionError and Timeout, and
        # Python takes the FIRST matching handler — so this clause must stay
        # ABOVE both clauses below. Order is load-bearing.
        _release_cas(no_model=True)
        raise _rejected(502, ErrorCode.BROKER_UNREACHABLE,
                        f"harness at {harness_url} unreachable: {exc}",
                        pre_harness=True) from exc
    except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as exc:
        # Deliberately NOT pre_harness — BOTH of these are ambiguous.
        #
        # ReadTimeout: the POST was sent and the harness may be acting on it.
        #
        # Plain ConnectionError: requests folds urllib3's ProtocolError into
        # this class, which covers "the server accepted the request then
        # dropped the connection before responding" (RemoteDisconnected) just
        # as much as "connection refused". We CANNOT tell those apart here, so
        # the fail-safe answer is to treat the harness as possibly-having-acted
        # and leave the approval spent. Un-spending an approval whose tool call
        # might already be running is exactly the double-execution consume-once
        # exists to prevent. (sol-critic round 2, blocker 1.)
        _release_cas()
        raise _rejected(502, ErrorCode.BROKER_UNREACHABLE,
                        f"harness at {harness_url} unreachable: {exc}") from exc
    except requests.exceptions.RequestException as exc:  # noqa: BLE001
        _release_cas()
        raise _rejected(502, ErrorCode.BROKER_UNREACHABLE,
                        f"harness request failed: {exc}") from exc
    except BaseException:
        # Never strand the ephemeral grant on an unexpected failure.
        _drop_turn_grant(tenant_id, session_id, turn_id)
        if grant_hold is not None:
            grant_hold.finish({})  # outcome unknown: the full hold, key gone
        elif isinstance(paid, studio_paid_turns.LocalTurn):
            paid.finish({}, "turn_rejected")  # outcome unknown: a failed $0 row
        raise

    if resp.status_code == 401:
        _release_cas(no_model=True)
        body = _safe_json(resp) or {}
        msg = (body.get("message") or (body.get("error") or {}).get("message")
              or f"tenant {tenant_id!r} has no linked Claude grant")
        resp.close()
        raise _rejected(401, ErrorCode.GRANT_REQUIRED, msg, extra={"grant_required": True},
                        approval_unredeemed=True)

    if resp.status_code == 429:
        body = _safe_json(resp) or {}
        code = body.get("errorCode") or body.get("error_code")
        _release_cas(no_model=_reports_no_spend(body),
                     local_error=code if code == "local_turn_busy" else None)
        if code not in (ErrorCode.LLM_QUOTA_EXHAUSTED, ErrorCode.LLM_RATE_LIMITED):
            code = ErrorCode.LLM_RATE_LIMITED
        msg = "Workspace usage limit reached. Try again later."
        # Cooldown horizon only (oauthGrantProvider.ts's GrantPoolUnavailableError
        # -> server.ts's 429 body). Decisive for telling "this mount just
        # cooled" apart from "the pool has been walled for an hour" — but this
        # repo is public, so only the validated number rides through `extra`
        # (merged top-level by sessions.py's _turn_rejected_response, same as
        # 401's grant_required); never the harness's message/tokens/ids.
        extra: Dict[str, Any] = {}
        retry_after_s = _safe_retry_after_s(body.get("retry_after_s"))
        if retry_after_s is not None:
            extra["retry_after_s"] = retry_after_s
        resp.close()
        raise _rejected(429, code, msg, extra=extra, approval_unredeemed=True)

    if resp.status_code == 413:
        # The payload was too big for the harness, which is a caller-visible
        # BAD_PARAMS at 413 — the same answer the app's own body-cap middleware
        # gives on this route. Folding it into the >= 400 branch below reported
        # "broker unreachable" for a broker that answered perfectly well, and
        # sent the caller looking for an outage instead of a smaller payload.
        rejected = _safe_json(resp) or {}
        _release_cas(no_model=_reports_no_spend(rejected))
        msg = (rejected.get("message") or (rejected.get("error") or {}).get("message")
               or "the turn payload exceeded the harness body ceiling")
        resp.close()
        # NOT pre_harness — this request did reach the harness. It was refused
        # in the body reader, before validation or runner entry, so ConverseLoop
        # never ran and no confirmation was redeemed. Without that the router
        # keeps the approval spent and an oversized confirm turn burns the
        # proposal permanently, with no way to retry.
        raise _rejected(413, ErrorCode.BAD_PARAMS, msg, approval_unredeemed=True)

    if resp.status_code in (400, 431):
        # Refused before the runner was entered, so no confirmation was
        # redeemed: 400 is the harness's own body/header validation and 431 is
        # node's PARSER rejecting oversized headers before the handler runs at
        # all. The app bounds the one header it sends, so neither should be
        # reachable — but "should not be reachable" is not a reason to leave a
        # confirm turn burnable if it is.
        body = _safe_json(resp) or {}
        _release_cas(no_model=_reports_no_spend(body))
        msg = body.get("message") or (body.get("error") or {}).get("message") \
            or f"harness rejected the request (HTTP {resp.status_code})"
        resp.close()
        raise _rejected(400, ErrorCode.BAD_PARAMS, msg, approval_unredeemed=True)

    if resp.status_code in (409, 410):
        # ConverseLoop refused the confirm before acting on it (unknown,
        # already decided, or expired: harness server.ts ConfirmationInvalidError).
        # The harness decided nothing, so the approval is given back. 410 is the
        # expired case; 409 keeps the (409, BAD_PARAMS) shape converse.js reads as
        # 'approval_stale', instead of folding into "broker unreachable".
        body = _safe_json(resp) or {}
        _release_cas(no_model=_reports_no_spend(body))
        msg = body.get("message") or (body.get("error") or {}).get("message")             or f"harness refused the confirmation (HTTP {resp.status_code})"
        status = resp.status_code
        resp.close()
        if body.get("errorCode") in ("provider_credential_grant_conflict", "provider_model_tools_required",
                                     "provider_auth_unavailable", "provider_cost_unknown", "provider_spend_cap_unconfigured",
                                     "provider_model_author_unsupported", "provider_context_exceeded",
                                     "invalid_gateway_preset"):
            raise _rejected(409, body["errorCode"], msg, approval_unredeemed=True)
        if status == 410:
            raise _rejected(410, ErrorCode.CONFIRMATION_EXPIRED, msg, approval_unredeemed=True)
        raise _rejected(409, ErrorCode.BAD_PARAMS, msg, approval_unredeemed=True)

    if resp.status_code >= 400:
        # Everything left is AMBIGUOUS and must stay that way. A 500 can be
        # raised after ConverseLoop has already resolved a confirmation and
        # started acting on it, so un-spending the approval here is exactly the
        # double execution consume-once exists to prevent.
        body = _safe_json(resp) or {}
        if (resp.status_code == 503 and (grant_hold is not None or dispatch_source == "trial")
                and (body.get("errorCode") or body.get("error_code")) == PROVIDER_UNAVAILABLE
                and _reports_no_spend(body)):
            # The 503 fold, for a turn holding a free-grant or guest-trial hold
            # only: the provider refused before any model call, so the hold
            # settles at 0 and the caller may retry. Every other caller keeps
            # the generic 502 below.
            _release_cas(no_model=True)
            resp.close()
            raise _rejected(503, ErrorCode.INTERNAL,
                            "The AI model is temporarily unavailable. Try again.",
                            approval_unredeemed=(dispatch_source == "trial"), retryable=True)
        _release_cas()
        msg = body.get("message") or f"harness returned HTTP {resp.status_code}"
        resp.close()
        raise _rejected(502, ErrorCode.BROKER_UNREACHABLE, msg)

    _spawn_relay(tenant_id, session_id, turn_id, resp, max_s,
                 tier=tier, entitlement_tier=entitlement_tier,
                 entitlement_roles=entitlement_roles,
                 entitlement_elevated=entitlement_elevated,
                 subject=subject,
                 request_id=request_id,
                 **({"dispatch_source": dispatch_source} if dispatch_source else {}),
                 **({"dispatch_kind": credential_grant.get("kind")} if dispatch_source and credential_grant else {}),
                 **({"on_terminal": on_terminal} if on_terminal is not None else {}),
                 **({"turn_receipt": turn_receipt} if turn_receipt is not None else {}),
                 **({"entity_scope": deepcopy(entity_scope)} if entity_scope is not None else {}),
                 **({"project_execution_context": deepcopy(project_execution_context)} if project_execution_context is not None else {}))
    return turn_id


# --------------------------------------------------------------------------- #
# streaming relay (daemon thread) + watchdog (daemon thread)
# --------------------------------------------------------------------------- #
def _drain_terminal(deadline: float, exc: BaseException) -> tuple:
    """The terminal event for a drain-side stream failure, decided by the
    turn's own deadline rather than by which thread noticed first.

    The drain thread and the watchdog race for the same condition. The drain
    thread is started FIRST and its socket read timeout is also TURN_MAX_S, and
    urllib3 restarts that timeout on every chunk received — so when the harness
    goes silent (the canonical hang) BOTH deadlines land at the same instant
    and the winner is whichever thread the scheduler happens to run. Measured
    on an IDLE host, the drain won 11 of 12 zero-chunk hangs, and the caller
    saw `error{INTERNAL}` where this module documents
    `turn_complete{stop_reason:'timeout'}`.

    Widening one side's budget cannot fix that: any fixed margin is only a
    scheduling allowance, and the loser can still win under enough delay. So
    the two paths are not raced — they are made to AGREE. Past the turn's own
    deadline, a stream failure IS turn expiry, and both paths report expiry
    identically. Which thread got there first stops being observable.

    Note the deliberate consequence: a genuine transport fault that happens to
    land after the deadline is reported as a timeout. That is correct — the
    turn had already outlived TURN_MAX_S, so the watchdog was entitled to
    terminalize it as a timeout in the very next instant regardless.
    """
    if time.monotonic() >= deadline:
        return "turn_complete", {"stop_reason": "timeout"}
    return "error", {"error": {"error_code": ErrorCode.INTERNAL,
                               "message": f"{type(exc).__name__}: {exc}"}}


def _eof_terminal(deadline: float) -> tuple:
    """The terminal event for a stream that simply ENDED without one.

    Same arbitration as _drain_terminal: past the turn's deadline a stream
    that stopped producing is turn expiry, and must read exactly like the
    watchdog's terminal event. Before the deadline the historical behavior is
    preserved — release the CAS, append nothing — because that case is an
    unexpectedly short stream rather than an expired turn.
    """
    if time.monotonic() >= deadline:
        return "turn_complete", {"stop_reason": "timeout"}
    return None, None


def request_cancel(tenant_id: Any, session_id: str, turn_id: str) -> str:
    """Interrupt an in-flight turn. Returns "cancelled" or "not_active".

    Two paths, and the fallback is the point:

    * The relay is in THIS process -> its registered canceller terminalizes the
      turn as `turn_complete{stop_reason:"interrupted"}` and closes the harness
      response, which unblocks the drain thread at once.
    * No canceller is registered (the relay's process restarted, or the row
      outlived its thread) -> terminalize the durable row directly, so the
      session's CAS is released either way. Without this branch a cancel would
      silently no-op on an orphaned turn and the session would stay wedged
      until the stale-turn window expired.

    Ownership is enforced by `_require_session` (404-not-403, same posture as
    start_turn). Cancelling anything other than the session's CURRENT active
    turn is refused rather than silently accepted, so a stale client cannot
    terminalize the turn that replaced the one it was looking at.
    """
    # Snapshot BEFORE flattening (the router passes the live principal): the
    # orphan branch below runs the terminal follow-ups, and the policy retry's
    # entitlement check must see the caller's real tier — a flattened string
    # resolves to the demo tier, which under live auth would run the retry
    # with entitlements the tenant may not hold.
    tier = getattr(tenant_id, "tier", None)
    subject = getattr(tenant_id, "subject", None)
    entitlement_tier = entitlements.resolve_studio_tier(tenant_id)
    entitlement_roles, entitlement_elevated = entitlements.resolve_roles(tenant_id)
    tenant_id = str(tenant_id)
    sess = _require_session(tenant_id, session_id)

    if str(sess.get("active_turn_id") or "") != str(turn_id):
        return "not_active"

    if is_reservation(turn_id):
        # Not a turn: a restore owns the slot and releases it itself.
        return "not_cancellable"

    try:
        import customization_stage_grants
        if customization_stage_grants.ttl_s() is not None:
            customization_stage_grants.revoke_for_turn(
                tenant_id, session_id, turn_id, reason="cancelled",
            )
    except Exception as exc:
        print(f"[leaf-agent] stage grant cancel failed: {type(exc).__name__}",
              file=sys.stderr)

    with _cancellers_lock:
        canceller = _cancellers.get(turn_id)

    if canceller is not None:
        canceller()  # idempotent: _end_once is one-shot across every thread
        return "cancelled"

    # Orphaned row: no relay here to terminalize it, so do it directly — under
    # the orphan lock, with the active-turn check RE-READ inside it. The check
    # above happened outside any lock, so two simultaneous cancels could both
    # have passed it; re-reading here makes check-then-act atomic and keeps the
    # transcript to exactly one terminal event.
    with _orphan_cancel_lock:
        sess = session_store.get_session(session_id)
        if sess is None or str(sess.get("active_turn_id") or "") != str(turn_id):
            return "not_active"  # someone else terminalized it while we waited
        try:
            session_store.append_event(
                session_id, turn_id, "turn_complete", {"stop_reason": "interrupted"})
        except Exception:  # noqa: BLE001  best-effort; releasing the CAS is what matters
            pass
        session_store.end_turn(session_id, turn_id)
        with _cancellers_lock:
            authority_timer = _stage_authority_timers.pop(turn_id, None)
        if authority_timer is not None:
            authority_timer.cancel()
        if request_journal.enabled():
            try:
                request_journal.finish_turn(
                    session_id, turn_id, state="completed", response_status=200,
                    response={"turn_id": turn_id, "status": "completed",
                              "stop_reason": "interrupted"},
                )
            except Exception:  # noqa: BLE001
                pass
    # This path has no relay, so no _finalize_terminal will run for the turn —
    # BOTH follow-ups run here or a parked policy decision / queued prompt
    # waits forever (review rounds 3 and 9).
    _auto_confirm_reads(tenant_id, session_id, {}, tier, entitlement_tier,
                        entitlement_roles, entitlement_elevated, subject)
    _kick_queued(session_id)
    return "cancelled"


# --------------------------------------------------------------------------- #
# busy-turn queue (cap 1): enqueue + the terminal-time kicker
# --------------------------------------------------------------------------- #
def queued_prompt(session_id: str) -> Optional[Dict[str, Any]]:
    """The session's pending prompt (a copy), or None. Read-only, for tests
    and status surfaces."""
    if request_journal.enabled():
        row = request_journal.queued_for_session(session_id)
        if row is None:
            return None
        payload = dict(row.get("recoverable_json") or {})
        payload["queued_id"] = row["request_id"]
        payload["created_at"] = row["created_at"]
        payload.pop("subject", None)
        return payload
    with _queued_lock:
        payload = _queued.get(session_id)
        if not payload:
            return None
        safe = dict(payload)
        safe.pop("subject", None)
        return safe


def try_enqueue_turn(tenant_id: str, session_id: str, *, text: str,
                     plan_mode: Optional[bool] = None,
                     classifier_hint: Optional[Dict[str, Any]] = None,
                     model: Optional[str] = None,
                     request_id: Optional[str] = None,
                     project_execution_context: Optional[Dict[str, Any]] = None) -> tuple:
    """Queue ONE text prompt to start when the active turn ends.

    Returns ("queued", queued_id) or ("full", None). Only plain text turns are
    eligible — the ROUTER enforces that (a confirm's approval lifecycle and a
    credential grant's never-persist rule both forbid queueing); this function
    trusts its caller on that and takes no confirm/grant parameters at all, so
    the ineligible shapes cannot even be expressed here.

    The durable record is a `turn_queued` transcript event (unknown event types
    are ignored by _prior_messages and by the SSE client, so it is additive).
    Ownership was checked by the router; the session vanishing between that
    check and the append here surfaces as TurnRejected(404).
    """
    project_principal = tenant_id
    tier = getattr(tenant_id, "tier", None)
    subject = getattr(tenant_id, "subject", None)
    # The entitlement tier is snapshotted too, so the KICKER can re-run the
    # router's converse-entitlement check at start time (review round 1,
    # finding 4): a revocation landing during the wait must gate the queued
    # start exactly as it would gate a direct request. Roles/elevation (§11.5)
    # ride the same snapshot: the IDENTITY is pinned at enqueue, the POLICY
    # (entitlements.json + roles.json) is re-read at kick time, so a roles.json
    # revocation during the wait gates the start too.
    entitlement_tier = entitlements.resolve_studio_tier(tenant_id)
    entitlement_roles, entitlement_elevated = entitlements.resolve_roles(tenant_id)
    tenant_id = str(tenant_id)
    if request_journal.enabled():
        if request_id is None:
            raise TurnRejected(
                500, ErrorCode.INTERNAL,
                "durable queue request identity is unavailable",
            )
        recoverable = {
            "text": text,
            "classifier_hint": classifier_hint,
            "model": model,
        }
        if plan_mode is not None:
            recoverable["plan_mode"] = plan_mode
        if project_execution_context is not None:
            recoverable[project_context_binding.KEY] = project_context_binding.validate_binding(project_execution_context)
        try:
            queued = request_journal.queue_request(request_id, recoverable)
        except request_journal.CredentialMaterial as exc:
            raise TurnRejected(
                400, ErrorCode.BAD_PARAMS,
                "queue payload contains credential material",
            ) from exc
        if not queued:
            return ("full", None)
        try:
            session_store.append_event(
                session_id, None, "turn_queued",
                {"queued_id": request_id, "text": text},
            )
        except Exception as exc:  # noqa: BLE001
            request_journal.fail_queued(
                request_id,
                response_status=404,
                response={"status": "failed", "error": {
                    "error_code": ErrorCode.SESSION_NOT_FOUND,
                    "message": f"unknown session_id {session_id!r}",
                }},
            )
            raise TurnRejected(
                404, ErrorCode.SESSION_NOT_FOUND,
                f"unknown session_id {session_id!r}",
            ) from exc
        _kick_queued(session_id)
        return ("queued", request_id)
    queued_id = str(uuid.uuid4())
    payload = {
        "queued_id": queued_id,
        "tenant_id": project_principal,
        "tier": tier,
        "subject": subject,
        "entitlement_tier": entitlement_tier,
        "entitlement_roles": list(entitlement_roles),
        "entitlement_elevated": entitlement_elevated,
        "text": text,
        "classifier_hint": classifier_hint,
        "model": model,
        "created_at": time.time(),
        "starting": False,
    }
    if plan_mode is not None:
        payload["plan_mode"] = plan_mode
    if project_execution_context is not None:
        payload[project_context_binding.KEY] = project_context_binding.validate_binding(project_execution_context)
    with _queued_lock:
        if session_id in _queued:
            return ("full", None)
        _queued[session_id] = payload
    try:
        session_store.append_event(session_id, None, "turn_queued",
                                   {"queued_id": queued_id, "text": text})
    except Exception as exc:  # noqa: BLE001  (KeyError: session deleted)
        with _queued_lock:
            if (_queued.get(session_id) or {}).get("queued_id") == queued_id:
                del _queued[session_id]
        raise TurnRejected(404, ErrorCode.SESSION_NOT_FOUND,
                           f"unknown session_id {session_id!r}") from exc
    # Close the enqueue/terminal handoff race: the active turn this prompt
    # queued BEHIND may have terminalized between the caller's CAS loss and the
    # registration above — in which case no future terminal event will kick.
    # One explicit check makes the pair airtight: either the terminal kicker
    # saw our registration, or we see its released CAS here.
    sess = session_store.get_session(session_id)
    if sess is not None and sess.get("active_turn_id") is None:
        _kick_queued(session_id)
    return ("queued", queued_id)


def drain_session_followups(tenant_id: Any, session_id: str) -> None:
    """The terminal-time follow-ups, for a slot released OUTSIDE a relay.

    A relay's _finalize_terminal runs the policy park drain/retry and then the
    queue kick. A NON-turn releaser — the checkpoint restore's reservation —
    used to call only _kick_queued, so a policy decision parked while the
    reservation held the slot had nothing to retry it until an unrelated later
    terminal or expiry (PR #311 round 8: the round-2 unreachable-resume,
    recreated by new main content). Every slot releaser runs BOTH follow-ups,
    in the relay's order. Accepts the live principal so tier and entitlement
    resolve exactly as start_turn would.
    """
    tier = getattr(tenant_id, "tier", None)
    subject = getattr(tenant_id, "subject", None)
    entitlement_tier = entitlements.resolve_studio_tier(tenant_id)
    entitlement_roles, entitlement_elevated = entitlements.resolve_roles(tenant_id)
    _auto_confirm_reads(str(tenant_id), session_id, {}, tier, entitlement_tier,
                        entitlement_roles, entitlement_elevated, subject)
    _kick_queued(session_id)


def _kick_durable_queued(session_id: Optional[str] = None) -> int:
    """Claim and start durable queue rows without ever replaying execution.

    A claimed row owns both its journal execution fence and the exact session
    turn in one commit. Every later start failure releases that exact session
    turn before terminalizing the request.
    """
    attempts = 0
    processed = 0
    while attempts < _KICK_MAX_ATTEMPTS:
        attempts += 1
        row = request_journal.claim_next_queued_and_turn(
            lease_seconds=turn_max_s(), stale_after_s=turn_max_s(),
            session_id=session_id,
        )
        if row is None:
            return processed
        payload = row.get("recoverable_json") or {}
        request_id = row["request_id"]
        turn_id = row["turn_id"]
        subject = row.get("principal_key") or None
        live_tenant: Any = row["tenant_id"]
        current_tier: Any = None
        current_roles: tuple[Any, ...] = ()
        current_elevated = False
        try:
            project_bound = (
                row.get("org_id") is not None or row.get("project_id") is not None
            )
            if subject is not None and project_bound:
                current_tenant, current_tier = (
                    deps.resolve_active_platform_tenant_authority(subject)
                )
                if current_tenant != row["tenant_id"]:
                    raise PermissionError("project tenant authority changed")
                live_tenant = deps.TenantContext(
                    current_tenant, org_id=current_tenant, tier=current_tier,
                    subject=subject, authority_resolved=True,
                )
                session = session_store.get_session(row["session_id"])
                if platform_link.require_project_session_access(
                    session, live_tenant, write=True,
                ) is None:
                    raise PermissionError("project session is unavailable")
                current_roles, current_elevated = entitlements.resolve_roles(live_tenant)
                current_tier = entitlements.resolve_studio_tier(live_tenant)
            elif payload.get("entitlement_tier") is not None:
                # Rolling-upgrade compatibility for queue rows admitted before
                # identity moved from recoverable JSON to immutable columns.
                # New rows never persist these snapshots.
                subject = payload.get("subject")
                current_tier = payload.get("entitlement_tier")
                current_roles = tuple(payload.get("entitlement_roles") or ())
                current_elevated = payload.get("entitlement_elevated") is True
            elif subject is not None:
                current_tenant, current_tier = (
                    deps.resolve_active_platform_tenant_authority(subject)
                )
                if current_tenant != row["tenant_id"]:
                    raise PermissionError("session tenant authority changed")
                live_tenant = deps.TenantContext(
                    current_tenant, org_id=current_tenant, tier=current_tier,
                    subject=subject, authority_resolved=True,
                )
                current_roles, current_elevated = entitlements.resolve_roles(live_tenant)
                current_tier = entitlements.resolve_studio_tier(live_tenant)
            else:
                raise PermissionError("queued principal authority is unavailable")
            allowed = entitlements.entitlements_for(
                current_tier, current_roles, current_elevated,
            ).get("converse", False)
        except Exception:  # noqa: BLE001
            allowed = False
        if not allowed:
            processed += 1
            session_store.end_turn(row["session_id"], turn_id)
            request_journal.finish_request(
                request_id, turn_id, state="failed", response_status=403,
                response={"request_id": request_id, "status": "failed",
                          "error": {"error_code": "ENTITLEMENT_REQUIRED",
                                    "message": "current project or converse authority is unavailable"}},
            )
            try:
                session_store.append_event(
                    row["session_id"], None, "turn_queue_dropped",
                    {"queued_id": request_id, "reason": "entitlement_denied"},
                )
            except Exception:  # noqa: BLE001
                pass
            continue
        try:
            start_turn(
                live_tenant, row["session_id"],
                text=payload["text"],
                classifier_hint=payload.get("classifier_hint"),
                model=payload.get("model"),
                **({"plan_mode": payload["plan_mode"]} if "plan_mode" in payload else {}),
                **({"project_execution_context": payload[project_context_binding.KEY]}
                   if project_context_binding.KEY in payload else {}),
                tier=(payload.get("tier")
                      if payload.get("entitlement_tier") is not None
                      else getattr(live_tenant, "tier", None)),
                subject=subject,
                queued_id=request_id,
                entitlement_tier=current_tier,
                entitlement_roles=current_roles,
                entitlement_elevated=current_elevated,
                request_id=request_id,
                turn_id=turn_id,
                journal_claimed=True,
            )
            processed += 1
            if session_id is not None:
                return processed
            continue
        except TurnBusy:
            # Defensive only: a fused claim already owns the session turn.
            return processed
        except TurnRejected as exc:
            processed += 1
            session_store.end_turn(row["session_id"], turn_id)
            request_journal.finish_request(
                request_id, turn_id, state="failed",
                response_status=exc.status_code,
                response={"request_id": request_id, "status": "failed",
                          "error": {"error_code": exc.error_code,
                                    "message": exc.message}},
            )
            if exc.turn_id is not None:
                try:
                    session_store.append_event(
                        row["session_id"], exc.turn_id, "error",
                        {"error": {"error_code": exc.error_code,
                                   "message": exc.message},
                         "stop_reason": "error"},
                    )
                except Exception:  # noqa: BLE001
                    pass
            continue
        except Exception as exc:  # noqa: BLE001
            processed += 1
            session_store.end_turn(row["session_id"], turn_id)
            request_journal.finish_request(
                request_id, turn_id, state="failed", response_status=503,
                response={"request_id": request_id, "status": "failed",
                          "error": {"error_code": ErrorCode.INTERNAL,
                                    "message": "queued request could not start"}},
            )
            print(
                f"[leaf-agent] durable queue start crashed ({type(exc).__name__})",
                file=sys.stderr, flush=True,
            )
            continue
    return processed


def _run_scheduled_durable_recovery() -> None:
    global _durable_recovery_timer
    with _durable_recovery_lock:
        _durable_recovery_timer = None
    try:
        recover_queued_turns()
    except Exception as exc:  # noqa: BLE001
        print(
            f"[leaf-agent] durable queue recovery failed: {type(exc).__name__}",
            file=sys.stderr, flush=True,
        )


def _schedule_durable_recovery(delay: float) -> None:
    global _durable_recovery_timer
    with _durable_recovery_lock:
        current = _durable_recovery_timer
        if current is not None and current.is_alive():
            return
        timer = threading.Timer(max(0.05, delay), _run_scheduled_durable_recovery)
        timer.daemon = True
        _durable_recovery_timer = timer
        timer.start()


def recover_queued_turns() -> None:
    """Startup recovery: settle ambiguous execution, then resume queued work."""
    if not request_journal.enabled():
        return
    request_journal.settle_abandoned()
    recovered = 0
    while recovered < 100:
        count = _kick_durable_queued()
        recovered += count
        if count == 0:
            break
    delay = request_journal.next_queued_recovery_delay()
    if delay is not None:
        _schedule_durable_recovery(delay)


def _kick_queued(session_id: str) -> None:
    """Start the session's queued prompt, if any. Runs at every terminal site
    (relay finalization, orphan cancel) and at enqueue time when the session
    turned out to be free. NEVER raises — it runs on relay threads whose
    cleanup must complete.

    CLAIM, don't pop: the slot is marked `starting` and stays registered for
    the whole attempt, so a concurrent enqueue answers "full" and no second
    prompt can be accepted while this one's outcome is undecided (review
    round 1, findings 1 and 3 — popping opened a gap where a newly-202'd
    prompt could be stranded on a free session, and where an accepted prompt
    could be silently superseded). A concurrent kick that sees `starting`
    stands down; the claim-holder owns the outcome.

    Exit states, exhaustively: STARTED (slot emptied) · REJECTED (transcript
    closed with a terminal error for the turn_started it opened, slot
    emptied, then one more lap in case a prompt arrived mid-attempt — it
    cannot have, see above, but the lap is free) · ENTITLEMENT-DENIED (slot
    emptied, durable turn_queue_dropped) · BUSY (slot reverted to parked;
    the foreign turn's own terminal kick starts it — unless that turn ended
    inside our window, which the free-session re-check catches by retrying)
    · CRASH (slot emptied, loud stderr).
    """
    if request_journal.enabled():
        _kick_durable_queued(session_id)
        return
    attempts = 0
    while attempts < _KICK_MAX_ATTEMPTS:
        attempts += 1
        with _queued_lock:
            payload = _queued.get(session_id)
            if payload is None or payload["starting"]:
                return  # nothing to do, or another kicker owns the attempt
            payload["starting"] = True

        def _release(*, keep: bool) -> None:
            """Drop the claim: keep=True reverts to parked, else empties."""
            with _queued_lock:
                current = _queued.get(session_id)
                if current is not None and current["queued_id"] == payload["queued_id"]:
                    if keep:
                        current["starting"] = False
                    else:
                        del _queued[session_id]

        # OUTER exception boundary: _kick_queued runs on relay threads and
        # promises never-raises / never-leaks-the-claim. The inner handlers
        # cover start_turn; this covers everything else after the claim
        # (the entitlement drop branch, the release bookkeeping, even a
        # failing stderr print) — an escape here previously left `starting`
        # True forever (review round 2, finding 2).
        try:
            # The router's entitlement gate, re-run at START time: a revocation
            # during the wait must not be laundered through the queue. Deny AND
            # policy-unavailable both fail closed — a paid turn never starts
            # without a current policy yes — with a durable drop record. The catch
            # is Exception, not just EntitlementsError: _kick_queued's contract is
            # never-raises and never-leaks-the-claim, and an unexpected evaluator
            # crash here previously escaped with `starting` still True (review
            # round 2, finding 2). An unevaluable policy is a NO either way.
            try:
                allowed = entitlements.entitlements_for(
                    payload["entitlement_tier"],
                    tuple(payload.get("entitlement_roles") or ()),
                    payload.get("entitlement_elevated") is True,
                ).get("converse", False)
            except Exception:  # noqa: BLE001
                allowed = False
            if not allowed:
                _release(keep=False)
                try:
                    session_store.append_event(
                        session_id, None, "turn_queue_dropped",
                        {"queued_id": payload["queued_id"],
                         "reason": "entitlement_denied"})
                except Exception:  # noqa: BLE001
                    pass
                print(f"[leaf-agent] queued prompt {payload['queued_id']!r} dropped: "
                      f"converse entitlement no longer granted "
                      f"(session {session_id!r})", file=sys.stderr, flush=True)
                return

            try:
                start_turn(payload["tenant_id"], session_id,
                           text=payload["text"],
                           classifier_hint=payload["classifier_hint"],
                           model=payload["model"],
                           **({"plan_mode": payload["plan_mode"]} if "plan_mode" in payload else {}),
                           **({"project_execution_context": payload[project_context_binding.KEY]}
                              if project_context_binding.KEY in payload else {}),
                           tier=payload["tier"],
                           subject=payload["subject"],
                           queued_id=payload["queued_id"],
                           entitlement_tier=payload.get("entitlement_tier"),
                           entitlement_roles=tuple(
                               payload.get("entitlement_roles") or ()),
                           entitlement_elevated=payload.get(
                               "entitlement_elevated") is True)
                _release(keep=False)
                return
            except TurnBusy:
                _release(keep=True)
                sess = session_store.get_session(session_id)
                if sess is None or sess.get("active_turn_id"):
                    return  # genuinely busy — that turn's terminal will kick
                continue  # the busy turn ended inside the window; try again
            except TurnRejected as exc:
                # No HTTP caller to answer: close the transcript the failed start
                # opened (turn_started with no terminal would dangle forever), and
                # say so on stderr. The prompt is consumed — retrying a start the
                # harness just rejected would loop against a down harness.
                _release(keep=False)
                if exc.turn_id is not None:
                    try:
                        session_store.append_event(
                            session_id, exc.turn_id, "error",
                            {"error": {"error_code": exc.error_code,
                                       "message": exc.message},
                             "stop_reason": "error"})
                    except Exception:  # noqa: BLE001
                        pass
                print(f"[leaf-agent] queued turn start FAILED "
                      f"({exc.error_code}) session={session_id!r}: {exc.message}",
                      file=sys.stderr, flush=True)
                # One more lap: the claim held the slot for the whole attempt, so
                # nothing can have been accepted meanwhile — but the check is one
                # dict read, and belt-and-braces beats reasoning alone here.
                continue
            except Exception as exc:  # noqa: BLE001
                _release(keep=False)
                print(f"[leaf-agent] queued turn start CRASHED "
                      f"({type(exc).__name__}) session={session_id!r}",
                      file=sys.stderr, flush=True)
                return
        except Exception as exc:  # noqa: BLE001
            _release(keep=False)
            try:
                print(f"[leaf-agent] queue kick internals CRASHED "
                      f"({type(exc).__name__}) session={session_id!r}",
                      file=sys.stderr, flush=True)
            except Exception:  # noqa: BLE001
                pass
            return
    print(f"[leaf-agent] QUEUE KICK EXHAUSTED after {_KICK_MAX_ATTEMPTS} "
          f"busy-races on session {session_id!r} — the prompt stays parked; "
          f"the next enqueue-time kick is the backstop. This schedule should "
          f"be impossible; investigate if it appears.",
          file=sys.stderr, flush=True)


def _auto_confirm_reads(tenant_id: str, session_id: str,
                        proposals: Dict[str, Dict[str, Any]],
                        tier: Optional[str],
                        entitlement_tier: Optional[str],
                        entitlement_roles: tuple = (),
                        entitlement_elevated: bool = False,
                        subject: Optional[str] = None) -> None:
    """Policy auto-approval: under `auto_approve_reads`, decide and confirm the
    turn's FIRST `drawing.read` proposal at its terminal. NEVER raises - it
    runs on relay threads whose cleanup must complete.

    GATE-FIRST, exactly like the human path (routers/agent.py): the section 18
    gate record is the AUTHORITY the resume turn consults, and the session row
    is the mirror. Deciding only the mirror leaves the gate pending, so the
    resumed tool never dispatches (review round 1, blocker 2). So this grants
    the gate first, then the session row - same order, same failure posture: a
    gate that will not grant means no confirm turn and no session decision.

    RESUMABLE, so a lost race cannot strand the user's approval: a row already
    decided by THIS policy and not yet consumed is finished on a later
    terminal. Without that, a TurnBusy left the row decided-by-policy forever -
    a human could not re-decide it (already decided) and under live auth could
    not consume it either (consume binds decided_by to the acting subject).

    Every other gate the human path enforces is re-enforced from the STORED
    row, never the relay's in-memory copy: session+tenant match, unexpired,
    unconsumed, eligible capability, stored dwg binding.
    """
    try:
        # A decision parked by an earlier lost CAS outranks this turn's own
        # proposals: it is already decided and the user is waiting on it.
        with _pending_policy_lock:
            parked = list(_pending_policy.get(session_id) or ())

        try:
            allowed = (
                session_policy.get_policy(session_id, tenant_id) == "auto_approve_reads"
                and entitlements.entitlements_for(
                    entitlement_tier, entitlement_roles,
                    entitlement_elevated).get("converse", False))
        except Exception:  # noqa: BLE001
            allowed = False
        if not allowed:
            # Policy off (or entitlement lost) means STOP AUTO-RUNNING —
            # including decisions parked while it was on. The entries are
            # DROPPED, not finished (finishing one is still an auto-run), and
            # the rows themselves are time-bounded: an approval carries
            # expires_at (SESSIONS_APPROVAL_TTL_S), so a policy-decided row
            # nobody can consume simply expires. Without this drain a parked
            # entry was never inspected again while the new policy was active
            # (review round 6, finding 2).
            if parked:
                with _pending_policy_lock:
                    _pending_policy.pop(session_id, None)
                print(f"[leaf-agent] policy auto-confirm: policy off for "
                      f"{session_id!r}; dropping {len(parked)} parked "
                      f"decision(s) {parked!r} — the rows expire by TTL",
                      file=sys.stderr, flush=True)
            return

        candidates = parked + [
            cid for cid, data in proposals.items()
            if data.get("capability") in READONLY_AUTO_CAPABILITIES
            and cid not in parked]
        if not candidates:
            return

        for cid in candidates:
            if _try_one_policy_confirm(
                    tenant_id, session_id, cid, tier, subject=subject):
                return  # one turn started; the rest keep for a later terminal
    except Exception as exc:  # noqa: BLE001
        try:
            print(f"[leaf-agent] policy auto-confirm CRASHED "
                  f"({type(exc).__name__}) session={session_id!r}",
                  file=sys.stderr, flush=True)
        except Exception:  # noqa: BLE001
            pass


def _return_policy_consume(cid: str, session_id: str, tenant_id: str) -> bool:
    """Give a policy-consumed approval back — with ONE attempt, never a retry.

    Round 12: the previous version retried three times blindly, and a blind
    retry can break single-redeem. Under dual-write a release can SUCCEED in
    one store and raise in the other, so an attempt that reports failure may
    have actually freed the row; another caller can then legitimately consume
    it, and a later blind retry flips THAT consume back off while its turn is
    running. The store has no consume generation to CAS against (`consumed` is
    a bare 0/1 in both backends), so the only provably safe number of attempts
    is one: at the moment of the first call the consumed row is still OURS —
    nobody else can consume a consumed=1 row, and nothing else gives this cid
    back — and no earlier partial release can have opened the window.

    A failed single attempt is the documented, safe direction: the row stays
    consumed-by-policy until its TTL expires, visibly (the alarmable metric
    plus stderr — review round 6). A consume-generation token that would make
    retries safe belongs to the approval-lifecycle redesign PR, alongside the
    explicit redemption ack.

    Returns True iff the row was flipped back this call."""
    try:
        if bool(session_store.unconsume_approval(cid, session_id, tenant_id)):
            return True
    except Exception:  # noqa: BLE001
        pass
    try:
        emf_metrics.emit_approval_give_back_failed(
            "policy_auto_confirm", confirmation_id=cid, session_id=session_id)
    except Exception:  # noqa: BLE001
        pass
    print(f"[leaf-agent] policy auto-confirm give-back FAILED for {cid!r} on "
          f"session {session_id!r} — the row stays consumed until its TTL "
          f"expires", file=sys.stderr, flush=True)
    return False


def _ensure_policy_resolution_event(approval: Dict[str, Any], cid: str) -> None:
    """Project one policy decision onto its origin proposal turn.

    The decision row and transcript are separate durable writes, as on the
    human route. A failed append leaves the decided row parked; a later policy
    drain repairs the projection before it may consume or start the resumed
    turn. The exact event lookup keeps that recovery idempotent.
    """
    session_id = str(approval["session_id"])
    turn_id = str(approval["turn_id"])
    session_store.append_confirmation_resolved_once(
        session_id, turn_id, cid, True, POLICY_DECIDER,
    )


def _try_one_policy_confirm(tenant_id: str, session_id: str, cid: str,
                            tier: Optional[str], *,
                            subject: Optional[str] = None) -> bool:
    """One candidate. True iff a confirm turn STARTED (the caller then stops:
    at most one auto-started turn per terminal). False means "not this one" —
    ineligible, raced, or the CAS was lost — and the caller tries the next, so
    a fresh proposal can never starve an already-decided strand and a strand
    can never displace one either (review round 3)."""
    try:

        def _forget_parked() -> None:
            with _pending_policy_lock:
                rest = [c for c in (_pending_policy.get(session_id) or ()) if c != cid]
                if rest:
                    _pending_policy[session_id] = rest
                else:
                    _pending_policy.pop(session_id, None)

        approval = session_store.get_approval(cid)
        if (approval is None
                or str(approval.get("session_id")) != str(session_id)
                or str(approval.get("tenant_id")) != str(tenant_id)
                or approval.get("expired")
                or approval.get("capability") not in READONLY_AUTO_CAPABILITIES):
            # Expired / vanished / foreign: a parked retry for it is dead.
            _forget_parked()
            return False
        # Once auth is live, policy confirmation must retain the exact
        # authenticated subject that opened the proposal turn. Refuse before
        # deciding or projecting anything when that snapshot is missing.
        if agent_gate._subject_bound_grants_required(subject):
            return False
        if approval.get("consumed"):
            # CONSUMED IS TRANSIENT, not terminal: a winner sits between its
            # consume and its own outcome handling (success forgets the slot;
            # TurnBusy unconsumes and keeps it). A loser that released here
            # freed capacity while the row was decided — the round-6 leak: a
            # third row decided beyond the cap, and the winner's entry
            # orphaned. Only a row consumed under a HUMAN's decision is
            # terminally out of the policy's hands.
            if approval.get("decided_by") != POLICY_DECIDER:
                _forget_parked()
            return False
        if approval.get("decided") and approval.get("decided_by") != POLICY_DECIDER:
            # Only OUR OWN unfinished decision may be resumed; a human's
            # decision is theirs to redeem.
            return False
        if approval.get("decided") and subject:
            gate_record, gate_status = agent_gate.read_pending_strict(cid)
            if (gate_status != "ok" or gate_record is None
                    or gate_record.get("decided_by") != str(subject)):
                return False
        # RESERVE THE SLOT before doing anything that can end in a park, and
        # for EVERY candidate — decided (a resume) or not. Two lock
        # acquisitions (read the length, append later) let N concurrent
        # terminals all observe room and all park, and a resume path that took
        # no slot at all appended unconditionally on TurnBusy; both blew the
        # cap (review round 5). Taking the slot in the SAME acquisition as the
        # check is what makes the bound real. Released on every exit that does
        # not leave work pending.
        with _pending_policy_lock:
            tracked = _pending_policy.setdefault(session_id, [])
            if cid not in tracked:
                if len(tracked) >= MAX_PENDING_POLICY:
                    if not tracked:
                        _pending_policy.pop(session_id, None)
                    print(f"[leaf-agent] policy auto-confirm: {session_id!r} "
                          f"already has {len(tracked)} unfinished policy "
                          f"decisions; leaving {cid!r} for a human",
                          file=sys.stderr, flush=True)
                    return False
                tracked.append(cid)

        stored_payload = approval.get("payload")
        stored_dwg = (stored_payload.get("dwg")
                      if isinstance(stored_payload, dict) else None)
        if not (isinstance(stored_dwg, str) and stored_dwg):
            _forget_parked()
            return False  # the router's rule: no dwg binding, no confirm

        if not approval.get("decided"):
            # CAPACITY FIRST, so an eviction can never strand a decision.
            # Deciding a row we have no room to track would recreate the exact
            # defect the park exists to fix: dropping the oldest loses a
            # decided-unconsumed row, and dropping the newest loses the one we
            # just decided (review round 4). An undecided row left alone is
            # simply a normal manual chip — the fail-closed outcome.
            # GATE FIRST (routers/agent.py's load-bearing ordering). A gate
            # record that is corrupt/unreadable, or that refuses the grant,
            # means this chip stays manual - never decide the mirror against a
            # gate we could not grant.
            _gate_rec, gate_status = agent_gate.read_pending_strict(cid)
            if gate_status == "ok":
                gate_actor = str(subject) if subject else POLICY_DECIDER
                try:
                    granted, _rec, reason = agent_gate.grant_approval(
                        cid, by=gate_actor)
                except Exception as exc:  # noqa: BLE001
                    _forget_parked()  # nothing decided: release the reservation
                    print(f"[leaf-agent] policy auto-confirm: gate write failed "
                          f"({type(exc).__name__}) session={session_id!r}",
                          file=sys.stderr, flush=True)
                    return False
                if not granted:
                    _forget_parked()
                    print(f"[leaf-agent] policy auto-confirm: gate refused "
                          f"({reason}) session={session_id!r}",
                          file=sys.stderr, flush=True)
                    return False
            elif gate_status != "absent":
                # corrupt / io_error: fail closed, leave it to a human.
                _forget_parked()
                print(f"[leaf-agent] policy auto-confirm: gate unreadable "
                      f"({gate_status}) session={session_id!r}",
                      file=sys.stderr, flush=True)
                return False
            # `absent` = the legacy pair flow with no gate record; the session
            # row is the whole story there, as on the human path.

            try:
                outcome = session_store.decide_approval(cid, True, by=POLICY_DECIDER)
            except Exception as exc:  # noqa: BLE001
                # The gate is granted and the mirror is not. This window is
                # IDENTICAL to the human path's (routers/agent.py grants the
                # gate, then writes the session row) - it is inherent to two
                # stores with no shared transaction, not new here. It is
                # RECOVERABLE in the safe direction: a human approving later
                # re-grants an already-granted gate (a no-op) and writes the
                # mirror. It is NOT recoverable by a human DENIAL, which cannot
                # ungrant the gate - so it is reported loudly rather than
                # swallowed.
                print(f"[leaf-agent] policy auto-confirm: GATE GRANTED BUT "
                      f"SESSION ROW NOT DECIDED ({type(exc).__name__}) "
                      f"confirmation_id={cid!r} session={session_id!r} - a "
                      f"human approval repairs this; a denial cannot",
                      file=sys.stderr, flush=True)
                # The GATE is granted, so this row is not "untouched" — keep the
                # reservation so a later terminal retries the mirror write.
                return False
            if outcome != "recorded":
                # A racer got here first — stand down. WHO owns the slot now
                # decides whether to release it: the slot belongs to the CID,
                # not to this thread. If the winner was OUR OWN policy (another
                # terminal racing the same cid), that winner is mid-flight and
                # still needs the reservation — a loser that released it here
                # freed capacity while the row was decided, letting a THIRD row
                # be decided beyond the cap (round 5's decided>tracked). Only a
                # row now owned by a HUMAN (or vanished) releases.
                current = session_store.get_approval(cid)
                if current is None or current.get("decided_by") != POLICY_DECIDER:
                    _forget_parked()
                return False
        # Match the human approval route's public contract. The policy decision
        # belongs to the proposal turn, while the distinct resumed turn is bound
        # later by turn_started.data.confirm.confirmation_id. Project only after
        # the server-owned decision records, and before consuming or starting.
        _ensure_policy_resolution_event(approval, cid)

        try:
            consumed = session_store.consume_approval(cid, session_id, tenant_id)
        except session_store.ApprovalConsumeError:
            # The slot belongs to the cid: a consume race means a WINNER (our
            # own policy on another thread, or a human confirm) holds the row
            # mid-flight — leave the reservation to the winner's handlers.
            return False
        confirm_payload = {
            "confirmation_id": cid,
            "approved": bool(consumed.get("approved")),
            "proposal": {
                "tool": consumed.get("tool"),
                "params": consumed.get("params"),
                "capability": consumed.get("capability"),
                "dwg": stored_dwg,
            },
        }
        try:
            try:
                binding = entity_scope_binding.stored_binding(consumed.get("payload"))
            except entity_scope_binding.ScopeError as exc:
                raise TurnRejected(409, ErrorCode.BAD_PARAMS, str(exc), pre_harness=True) from exc
            project_binding = project_context_binding.stored_binding(consumed.get("payload"))
            if (project_binding is None and (session_store.get_session(session_id) or {}).get("project_id") is not None
                    and consumed.get("capability") in ("drawing.read", "drawing.write")):
                raise TurnRejected(409, ErrorCode.BAD_PARAMS, "project_execution_context_required", pre_harness=True)
            start_turn(tenant_id, session_id, confirm=confirm_payload,
                       tier=tier, subject=subject,
                       **({"project_execution_context": project_binding}
                          if project_binding is not None else {}),
                       **({"entity_scope": binding} if binding is not None else {}))
            _forget_parked()
            return True
        except TurnBusy:
            # Provably unredeemed (the CAS is start_turn's first act): return
            # the consume so a LATER terminal can finish this same decision
            # (see RESUMABLE above). The decision itself stands - it is ours,
            # and re-granting an already-granted gate would be the divergence
            # the gate-first ordering exists to prevent.
            _return_policy_consume(cid, session_id, tenant_id)
            # PARK it, so a later terminal actually retries (see
            # _pending_policy). Returning the consume alone left the decision
            # with nothing to rediscover it.
            # NOTHING to add: the slot was RESERVED above and is still held —
            # a lost CAS simply means we do not release it. The old
            # unconditional append here could re-add an id whose reservation
            # had already been released on another path, pushing the list past
            # its cap (review round 5); the bound only holds if the reservation
            # is the ONE place the list grows.
            print(f"[leaf-agent] policy auto-confirm lost the CAS on "
                  f"session {session_id!r}; approval {cid!r} parked for the "
                  f"next terminal", file=sys.stderr, flush=True)
        except TurnRejected as exc:
            # `approval_unredeemed`, NOT `pre_harness` (round 11): the router
            # was widened to refund 400/401/413/429/431 but this third consume
            # site kept the narrower test, so a policy auto-confirm hitting a
            # missing grant (401) or an oversized forward (413) burned the
            # approval permanently.
            if exc.approval_unredeemed:
                _return_policy_consume(cid, session_id, tenant_id)
            if exc.turn_id is not None:
                # No HTTP caller to answer: close the transcript the failed
                # start opened, the queue kicker's rule.
                try:
                    session_store.append_event(
                        session_id, exc.turn_id, "error",
                        {"error": {"error_code": exc.error_code,
                                   "message": exc.message},
                         "stop_reason": "error"})
                except Exception:  # noqa: BLE001
                    pass
            _forget_parked()  # a harness rejection is not retried in a loop
            print(f"[leaf-agent] policy auto-confirm start FAILED "
                  f"({exc.error_code}) session={session_id!r}",
                  file=sys.stderr, flush=True)
        return False
    except Exception as exc:  # noqa: BLE001
        try:
            print(f"[leaf-agent] policy auto-confirm candidate CRASHED "
                  f"({type(exc).__name__}) session={session_id!r}",
                  file=sys.stderr, flush=True)
        except Exception:  # noqa: BLE001
            pass
        return False


def _spawn_relay(tenant_id: str, session_id: str, turn_id: str,
                 resp: "requests.Response", max_s: float,
                 tier: Optional[str] = None,
                 entitlement_tier: Optional[str] = None,
                 entitlement_roles: tuple = (),
                 entitlement_elevated: bool = False,
                 subject: Optional[str] = None,
                 request_id: Optional[str] = None,
                 entity_scope: Optional[Dict[str, Any]] = None,
                 project_execution_context: Optional[Dict[str, Any]] = None,
                 on_terminal: Optional[Callable[[str, Dict[str, Any], str], None]] = None,
                 *, dispatch_source: Optional[str] = None, dispatch_kind: Optional[str] = None,
                 turn_receipt: Optional[Any] = None) -> None:
    entity_scope = deepcopy(entity_scope)
    project_execution_context = deepcopy(project_execution_context)
    # ONE deadline, shared by both terminal paths (see _drain_terminal). The
    # watchdog's own wait is anchored here too, so neither path can drift from
    # the other.
    deadline = time.monotonic() + max_s
    terminal_lock = threading.Lock()
    terminal_flag = threading.Event()
    finished = threading.Event()
    proposals: Dict[str, Dict[str, Any]] = {}
    turn_usage: Dict[str, Any] = {}
    tools_called: List[str] = []

    def _end_once(event_type: Optional[str] = None, data: Optional[Dict[str, Any]] = None,
                  *, resolve: Optional[Any] = None) -> None:
        """Append (at most once, across BOTH threads) the terminal event — if
        one is given AND nobody has already terminalized this turn — then
        release the CAS. Idempotent: a second call is a harmless no-op.

        `resolve`, when given, is a zero-arg callable evaluated INSIDE the
        one-shot critical section, supplying (event_type, data). Every
        deadline-sensitive caller must use it rather than deciding first and
        calling second: between an outside-the-lock decision and the claim,
        the deciding thread can be descheduled, the other thread can win, and
        the terminal event the caller observes goes back to depending on the
        scheduler — the exact property this arbitration exists to remove."""
        with terminal_lock:
            if terminal_flag.is_set():
                return
            if resolve is not None:
                event_type, data = resolve()
            terminal_flag.set()
        _finalize_terminal(event_type, data)

    def _finalize_terminal(event_type: Optional[str],
                           data: Optional[Dict[str, Any]]) -> None:
        """Post-claim work: append the terminal event (when the caller has not
        already published it), meter, release the CAS.

        Split out of `_end_once` so a caller that must claim the terminal
        ATOMICALLY WITH ITS OWN APPEND can do both under one acquisition of
        `terminal_lock` and then run this. `_drain` needs exactly that: it
        publishes the harness's own `turn_complete`/`error`, and if the claim
        happened afterwards a cancel could slip a SECOND terminal event into
        the gap. Pass `event_type=None` to skip the append.
        """
        terminal_data = data or {}
        # The turn is over: its ephemeral credential grant is gone first.
        _drop_turn_grant(tenant_id, session_id, turn_id)
        if event_type is not None:
            try:
                session_store.append_event(
                    session_id, turn_id, event_type, terminal_data)
            except Exception:  # noqa: BLE001  best-effort; CAS release below matters
                pass
        stop_reason = terminal_data.get("stop_reason")
        if not isinstance(stop_reason, str) or not stop_reason:
            stop_reason = "error"
        usage = dict(turn_usage)
        record: Dict[str, Any] = {
            "tenant_id": tenant_id,
            "session_id": session_id,
            "turn_id": turn_id,
            "tools_called": list(tools_called),
            "stop_reason": stop_reason,
        }
        # Best-effort by the existing agent_ledger contract. PostgreSQL mode
        # logs failures, never falls back to JSONL, and deduplicates this stable
        # tenant/session/turn identity.
        try:
            try:
                record.update(api_cost_meter.usage_record_fields(
                    usage, dispatch_source=dispatch_source, dispatch_kind=dispatch_kind))
            except Exception as exc:  # noqa: BLE001  never drop the paid turn's row
                print(f"[leaf-agent] cost fields unavailable: {type(exc).__name__}",
                      file=sys.stderr, flush=True)
            agent_ledger.append(record)
        except Exception as exc:  # noqa: BLE001
            # Defense in depth for injected/custom ledger implementations.
            # Never strand the active-turn CAS because metering failed.
            print(
                f"[leaf-agent] terminal metering failed: {type(exc).__name__}",
                file=sys.stderr, flush=True,
            )
        if on_terminal is not None:
            # Before end_turn, so a caller's settlement lands before the session
            # accepts its next turn. Never raises into the CAS release below.
            try:
                if getattr(on_terminal, "accepts_error_code", False) is True:
                    # A free-grant settler also needs the terminal error code.
                    on_terminal(turn_id, dict(usage), stop_reason,
                                _terminal_error_code(terminal_data))
                else:
                    on_terminal(turn_id, dict(usage), stop_reason)
            except Exception as exc:  # noqa: BLE001
                print(
                    f"[leaf-agent] terminal callback failed: {type(exc).__name__}",
                    file=sys.stderr, flush=True,
                )
        try:
            session_store.end_turn(session_id, turn_id)
        except Exception:  # noqa: BLE001
            pass
        if request_id is not None and request_journal.enabled():
            journal_state = (
                "failed"
                if event_type == "error" or "error" in terminal_data
                or stop_reason == "error"
                else "completed"
            )
            journal_status = 200 if journal_state == "completed" else 503
            try:
                request_journal.finish_request(
                    request_id, turn_id, state=journal_state,
                    response_status=journal_status,
                    response={
                        "request_id": request_id,
                        "turn_id": turn_id,
                        "status": journal_state,
                        "stop_reason": stop_reason,
                    },
                )
            except Exception as exc:  # noqa: BLE001
                print(
                    f"[leaf-agent] request journal terminal write failed: "
                    f"{type(exc).__name__}",
                    file=sys.stderr, flush=True,
                )
        # P2 product event: one enqueue of the record the ledger already
        # holds (identity-attached chat engagement/cost/stop-reason mix).
        # Deliberately AFTER end_turn so a slow first sink self-check can
        # never extend the busy window. Deep per-turn forensics stay in
        # session_events; this never raises (telemetry_sink contract).
        # `model`: the usage wire may supply `model` or `models` (plural);
        # optional fields not supplied are dropped by the sink, additively.
        try:
            model = record.get("model") or usage.get("models")
            telemetry_sink.emit(
                "agent.turn_completed",
                tenant_id=str(tenant_id),
                tenant_kind="guest" if str(tenant_id).startswith("guest-") else "account",
                session_id=str(session_id),
                labels={
                    "turn_id": turn_id,
                    "stop_reason": stop_reason,
                    "model": model,
                    "grant_kind": record.get("grant_kind"),
                    "degraded": record.get("degraded_mode"),
                    "tools_called_n": len(tools_called),
                    "usd_est": record.get("usd_est"),
                    "tokens_in": record.get("tokens_in"),
                    "tokens_out": record.get("tokens_out"),
                },
            )
        except Exception:  # noqa: BLE001 - belt over the sink's own suspenders
            pass
        # Policy auto-confirm runs FIRST (it continues the interaction the
        # user is already in); if it starts a confirm turn, the queue kicker
        # below sees busy and parks correctly. Both never raise.
        _auto_confirm_reads(tenant_id, session_id, proposals,
                            tier, entitlement_tier,
                            entitlement_roles, entitlement_elevated, subject)
        # The session is free — hand it to the queued prompt, if one is
        # waiting. Runs on the terminalizing thread (drain, watchdog, or a
        # cancel); _kick_queued never raises, and start_turn's blocking span
        # here is only the connect + response headers (the new relay streams
        # on its own threads).
        _kick_queued(session_id)

    def _cancel() -> None:
        """Terminalize this turn as user-interrupted, then unblock the drain.

        Same two moves the watchdog makes on timeout: `_end_once` appends the
        terminal event and releases the CAS (idempotent across threads), and
        closing the response unblocks `iter_lines()` immediately instead of
        leaving the thread parked on the socket for up to another TURN_MAX_S.
        Closing also drops the HTTP connection to the harness, which is the
        signal that the client is gone.
        """
        _end_once("turn_complete", {"stop_reason": "interrupted"})
        try:
            resp.close()
        except Exception:  # noqa: BLE001
            pass

    _register_canceller(turn_id, _cancel)

    def _drain() -> None:
        # S2b-2: the harness ends a capped turn turn_usage -> error{cap_hit} ->
        # turn_complete{cap_hit}. The cap_hit error is published but does NOT claim
        # the terminal; the turn_complete that follows does, so the durable record,
        # the ledger and the journal all read stop_reason="cap_hit".
        pending_cap_hit = False

        def _cap_hit_terminal() -> tuple:
            return "turn_complete", {"stop_reason": "cap_hit"}

        try:
            for raw_line in resp.iter_lines(decode_unicode=True):
                if terminal_flag.is_set():
                    break
                if not raw_line:
                    continue
                try:
                    ev = json.loads(raw_line)
                except (ValueError, TypeError):
                    continue  # malformed line — skip, don't kill the whole relay
                ev_type = ev.get("type") if isinstance(ev, dict) else None
                data = (ev.get("data") if isinstance(ev, dict) else None) or {}
                if not ev_type:
                    continue
                if ev_type == "standard_service_approval_required":
                    from routers.mcp_gateway import chat_approval_event
                    data = chat_approval_event(data, str(tenant_id), subject, session_id, turn_id)
                    if data is None:
                        continue
                if ev_type == "confirmation_resolved":
                    # The harness mirrors its private confirmation record on the
                    # resumed turn. Public decision truth is server-owned and is
                    # projected once onto the origin proposal turn above. Never
                    # relay the private mirror or treat its turn as resumed identity.
                    continue
                if ev_type == "turn_usage" and isinstance(data, dict):
                    turn_usage.clear()
                    turn_usage.update(data)
                    if api_cost_meter.cost_meter_enabled():
                        try:
                            data = api_cost_meter.enrich_turn_usage(data, dispatch_source=dispatch_source)
                        except Exception as exc:
                            # Optional display metadata must never end a paid turn.
                            print(f"[leaf-agent] pricing unavailable: {type(exc).__name__}", file=sys.stderr)
                    # Fail closed: strip any untrusted upstream payer/charge_usd before stamping,
                    # so a stamping failure or absent receipt can never pass spoofed billing fields.
                    data = {k: v for k, v in data.items() if k not in ("payer", "charge_usd")}
                    if turn_receipt is not None:
                        try:
                            data = turn_receipt.stamp_usage(data)
                        except Exception as exc:
                            print(f"[leaf-agent] turn receipt unavailable: {type(exc).__name__}", file=sys.stderr)
                elif ev_type == "tool_call":
                    tool = data.get("tool") if isinstance(data, dict) else None
                    if isinstance(tool, str) and tool and tool not in tools_called:
                        tools_called.append(tool)

                # Approval rows are created BEFORE the event that renders their
                # chip is published (`append_event` below IS publication — the
                # SSE relay serves straight from the store), so a visible chip
                # STRUCTURALLY implies a decidable row, not probabilistically
                # (review round 2 finding). A duplicate insert is the benign
                # pair/replay case; any OTHER store failure propagates to the
                # outer handler, which terminalizes the turn with an in-band
                # error instead of publishing an undecidable chip. Spine turns
                # (census #12 chip 1) emit proposed_run alone, so its branch
                # creates the row with proposal metadata; the legacy pair's
                # confirmation_required keeps kind/payload on the transcript
                # EVENT, its duplicate insert a no-op.
                if ev_type == "proposed_run":
                    cid = data.get("confirmation_id")
                    if cid:
                        proposals[cid] = data
                        try:
                            session_store.create_approval(
                                confirmation_id=cid, session_id=session_id,
                                tenant_id=tenant_id, turn_id=turn_id,
                                tool=data.get("tool"), params=data.get("params"),
                                capability=data.get("capability"),
                                rationale=data.get("rationale"),
                                # Reuse payload_json for the additive drawing
                                # binding. This avoids a schema migration while
                                # keeping the server-authored confirmation wire
                                # argument-exact with the app gate.
                                kind="run_capability",
                                payload=project_context_binding.approval_payload(entity_scope_binding.approval_payload((
                                    {"dwg": data.get("dwg")}
                                    if isinstance(data.get("dwg"), str)
                                    else None
                                ), entity_scope), project_execution_context),
                                ttl_s=agent_gate.session_card_ttl_s(tenant_id, cid, approval_ttl_s()),
                            )
                        except sqlite3.IntegrityError:
                            pass  # row already exists (duplicate line / replay)
                elif ev_type == "plan_proposed":
                    # Plan mode emits plan_proposed ALONE for a propose_build_plan
                    # confirmation, so the plan card's Approve needs its row here
                    # too, created before the card is published.
                    cid = data.get("confirmation_id") if isinstance(data, dict) else None
                    if isinstance(cid, str) and cid:
                        try:
                            session_store.create_approval(
                                confirmation_id=cid, session_id=session_id, tenant_id=tenant_id,
                                turn_id=turn_id, tool=None, params=None,
                                capability=None, rationale=None, kind="propose_build_plan",
                                # Same server-owned bindings as run_capability. The
                                # approve turn rebuilds project context ONLY from this
                                # payload; without it the harness resolves a different
                                # session and refuses the confirmation (R2-F). Both
                                # helpers return None when there is no binding.
                                payload=project_context_binding.approval_payload(
                                    entity_scope_binding.approval_payload(None, entity_scope),
                                    project_execution_context),
                                ttl_s=agent_gate.session_card_ttl_s(tenant_id, cid, approval_ttl_s()),
                            )
                        except sqlite3.IntegrityError:
                            pass  # row already exists (duplicate line / replay)
                elif ev_type == "confirmation_required":
                    cid = data.get("confirmation_id")
                    if cid:
                        proposal = proposals.get(cid, {})
                        try:
                            session_store.create_approval(
                                confirmation_id=cid, session_id=session_id, tenant_id=tenant_id,
                                turn_id=turn_id, tool=proposal.get("tool"),
                                params=proposal.get("params"), capability=proposal.get("capability"),
                                rationale=proposal.get("rationale"), kind=data.get("kind"),
                                payload=project_context_binding.approval_payload(entity_scope_binding.approval_payload(
                                    data.get("payload"), entity_scope), project_execution_context),
                                ttl_s=agent_gate.session_card_ttl_s(tenant_id, cid, approval_ttl_s()),
                            )
                        except sqlite3.IntegrityError:
                            pass  # row created at proposed_run (pair flow)

                # relay the harness's own event verbatim — the ONLY place besides
                # `turn_started` that this module appends to the transcript.
                #
                # Under `terminal_lock`, and re-checking the flag: publishing a
                # relayed event and CLAIMING the terminal must be mutually
                # exclusive, or an event lands AFTER the terminal one. The
                # loop-top check is not enough — another thread can terminalize
                # between that check and this append, which is exactly what an
                # arbitrary-moment cancel does (the watchdog shares the race,
                # it just needs the deadline to land in the same gap). The
                # client stops at `turn_complete`, so a later event would be
                # invisible in the UI but present in the durable transcript.
                # `_end_once` appends OUTSIDE this lock, so there is no nesting
                # and no deadlock; it only ever sets the flag while holding it.
                #
                # A harness terminal event is CLAIMED in the same acquisition
                # that publishes it. Publishing first and claiming after left a
                # gap in which a cancel (or the watchdog) could claim and append
                # a SECOND terminal event, so the transcript ended twice.
                # The decision card's effective deadline rides on its event, so
                # a reload after it lapsed renders Expired, not Approve/Deny.
                if ev_type in ("proposed_run", "confirmation_required", "plan_proposed"):
                    data = approval_event_with_deadline(tenant_id, data)
                cap_hit_error = (
                    ev_type == "error" and isinstance(data, dict)
                    and isinstance(data.get("error"), dict)
                    and data["error"].get("error_code") == "cap_hit"
                )
                terminal_data: Optional[Dict[str, Any]] = None
                with terminal_lock:
                    if terminal_flag.is_set():
                        break
                    session_store.append_event(session_id, turn_id, ev_type, data)
                    if cap_hit_error:
                        pending_cap_hit = True  # published; turn_complete claims below
                    elif ev_type in ("turn_complete", "error"):
                        terminal_data = (
                            dict(data, stop_reason="cap_hit")
                            if ev_type == "turn_complete" and pending_cap_hit
                            else data if ev_type == "turn_complete"
                            else dict(data, stop_reason="error")
                        )
                        terminal_flag.set()  # claimed atomically with the append above

                if terminal_data is not None:
                    # event_type=None: already published inside the lock.
                    _finalize_terminal(None, terminal_data)
                    break
        except Exception as exc:  # noqa: BLE001  network drop / decode failure mid-stream
            # Past the shared deadline this is turn EXPIRY, not a transport
            # fault, and must read identically to the watchdog's own terminal
            # event — otherwise which one the caller sees is a coin flip.
            # Decided INSIDE the one-shot lock (see `resolve`), never before it.
            # A stream that dies after a published cap_hit error still closes as
            # the cap (S2b-2), never as a generic internal error.
            _end_once(resolve=(
                _cap_hit_terminal if pending_cap_hit
                else (lambda exc=exc: _drain_terminal(deadline, exc))))
        finally:
            # A stream that simply ENDED without a terminal event gets the same
            # treatment: past the deadline it is expiry and must read like the
            # watchdog's, or a clean EOF landing just after the deadline would
            # terminalize the turn with NO event at all when the drain wins and
            # `turn_complete{timeout}` when the watchdog wins — leaving the CAS
            # released but the client still showing the turn in flight.
            # EOF right after error{cap_hit} (no turn_complete line) closes as cap_hit.
            _end_once(resolve=(
                _cap_hit_terminal if pending_cap_hit
                else (lambda: _eof_terminal(deadline))))
            _drop_canceller(turn_id)
            try:
                resp.close()
            except Exception:  # noqa: BLE001
                pass
            finished.set()

    def _watchdog() -> None:
        # Wait to the SHARED deadline, not `max_s` from whenever this thread
        # happened to be scheduled — the drain thread is started first, so
        # anchoring here would let watchdog expiry drift later under load by
        # exactly the thread-start delay.
        if finished.wait(timeout=max(0.0, deadline - time.monotonic())):
            return  # the drain thread already terminalized this turn
        _end_once("turn_complete", {"stop_reason": "timeout"})
        # The drain thread is very likely still blocked inside
        # `resp.iter_lines()` waiting on the socket (the harness never sent a
        # terminal event, which is exactly why we're here) — its own
        # read-timeout wouldn't fire for up to another TURN_MAX_S, leaking a
        # thread + connection for that whole extra window even though the
        # turn has already been terminalized above. Closing the response here
        # unblocks `iter_lines()` immediately (it raises inside `_drain`,
        # which is swallowed by its own `except Exception` and is a no-op
        # against `_end_once` since `terminal_flag` is already set).
        try:
            resp.close()
        except Exception:  # noqa: BLE001
            pass

    # If thread creation itself fails (RuntimeError: can't start new thread —
    # thread exhaustion), `_drain`'s `finally` never runs, so the canceller and
    # the CAS would both leak and the session would wedge until the stale-turn
    # window. Terminalize here instead: the turn genuinely cannot proceed.
    try:
        threading.Thread(target=_drain, daemon=True, name=f"turn-drain-{turn_id[:8]}").start()
        threading.Thread(target=_watchdog, daemon=True, name=f"turn-watchdog-{turn_id[:8]}").start()
    except Exception as exc:  # noqa: BLE001
        _drop_canceller(turn_id)
        _end_once("error", {"error": {"error_code": ErrorCode.INTERNAL,
                                      "message": f"relay start failed: {type(exc).__name__}"}})
        try:
            resp.close()
        except Exception:  # noqa: BLE001
            pass
        raise

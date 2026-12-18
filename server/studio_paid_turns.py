"""Reserve workspace credit at dispatch. Only SDK-reported cost is billable.

Money path. Precedence in :func:`reserve_turn` (operator 2026-12-14):

1. An Anthropic BYOK credential grant: no Leaf money (``None``).
2. A Stripe ``studio_usage`` or ``studio_byok`` account: the existing paid
   path, unchanged.
3. ``plan == "none"`` with the Studio Lite free AI grant disabled: ``None``,
   exactly as before the grant existed.
4. ``plan == "none"`` with ``LEAF_STUDIO_FREE_GRANT_ENABLED=1``: an org with
   an own key (:func:`_own_key_connected`; on plan none that is only a
   connected OpenRouter BYOK key) keeps it (``None``); otherwise a
   signed-in member of this org draws on its one $1 lifetime grant through a
   :class:`GrantTurn`, whose hold is the only thing that ever sends Leaf's
   platform OpenRouter key to the harness.

The platform key is loaded from Secrets Manager per call (``load_secret``
caches it at most 300 s), kept in memory only, never logged, returned or
persisted. A key, config or ledger failure refuses the turn uncharged with a
retryable 503; only a ledger ``insufficient_credit`` refusal answers 402
``ai_free_credit_used``.

Daily cap (S4): a new account admitted past the global daily cap is
waitlisted (402 ``ai_free_grant_waitlisted`` with its ``waitlist`` object, no
platform key loaded); a started account refused ``daily_cap`` answers 503
``ai_free_grant_paused`` with ``resumes_at``. :func:`admit_waitlisted_tick`
is the app sweep that admits the queue when the cap refreshes or grows.

Local-model turns (LocalLink ``local_device``, DESIGN 3.8 and A1): the caller
decides local or hosted ONCE per turn with :func:`resolve_turn_route` (the
harness's per-user route record is the one source of truth) and passes that
:class:`TurnRoute` to :func:`reserve_turn`. A local route returns a
:class:`LocalTurn` before any precedence, plan, grant, hold or daily-cap
check, so it is never refused for credit and never charged; its ``finish``
writes the turn's one $0 usage row. The caller sends ``dispatch_fields()``
(``route_kind``) with the turn and the harness refuses a turn whose route
disagrees. The offline "use credit model for this turn" fallback is a NEW turn
on :data:`HOSTED_ROUTE` with a normal reservation. Without a route,
:func:`reserve_turn` behaves exactly as before.
"""
import json
import logging
import math
import os
import re
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_CEILING, ROUND_DOWN
from typing import Any, Dict, Optional, Tuple

import deps
import platform_link
from envelopes import ErrorCode

log = logging.getLogger(__name__)
MICRO = Decimal("0.000001")
CENT = Decimal("0.01")

FREE_GRANT_ENABLED_ENV = "LEAF_STUDIO_FREE_GRANT_ENABLED"
FREE_GRANT_DAILY_ENV = "LEAF_STUDIO_FREE_GRANT_DAILY_USD"
FREE_GRANT_MODEL_ENV = "LEAF_STUDIO_FREE_GRANT_MODEL"
FREE_GRANT_SECRET_ENV = "LEAF_STUDIO_FREE_GRANT_OPENROUTER_SECRET_ID"
PROVIDER_MAX_ENV = "LEAF_STUDIO_PROVIDER_MAX_USD"
DEFAULT_FREE_GRANT_MODEL = "deepseek/deepseek-v4.1-flash"
# R4: budget_summary calls a grant exhausted below 0.05, so every reserve cap
# must be at least that much or the two would disagree on exhaustion.
MIN_GRANT_CAP_USD = Decimal("0.05")
MAX_CONFIG_USD = Decimal("100000")
# Matches platform/studio_credits.py MAX_USD (NUMERIC(12, 6)).
MAX_CHARGE_USD = Decimal("999999.999999")
GATEWAY_KEY_HEADER = "X-Leaf-Gateway-Key"
UNAVAILABLE_GATEWAY_KEY = "sk-or-unavailable"
PAYER_FREE_CREDIT = "free_credit"
PAYER_BYOK_OPENROUTER = "byok_openrouter"
PAYER_LOCAL_DEVICE = "local_device"
PAYER_PAID_WORKSPACE = "paid_workspace"
GRANT_TURN_REF_PREFIX = "free_grant:"
PROVIDER_UNAVAILABLE = "provider_temporarily_unavailable"
ROUTE_PUT_TIMEOUT_S = 10.0
_GATEWAY_MODEL_RE = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}/[a-z0-9][a-z0-9._:-]{0,63}")
_PLATFORM_KEY_RE = re.compile(r"sk-or-[\x21-\x7e]{14,506}")
# No route cache: every grant turn PUTs its route. This empty dict is never read
# or written here; it remains only because test_studio_byok_redaction.py still
# clears it. Delete both together.
_route_ok_until: Dict[Tuple[str, str], float] = {}

FREE_CREDIT_USED_MESSAGE = (
    "Your free AI credit is used up. Connect your own AI in Account to keep building.")
FREE_GRANT_UNAVAILABLE_MESSAGE = "The free AI credit is unavailable right now. Try again."
FREE_GRANT_WAITLISTED_MESSAGE = (
    "Free AI credit has reached today's limit. You're on the waitlist and get your credit "
    "when the limit resets. Connect your own AI in Account to build now.")
FREE_GRANT_PAUSED_MESSAGE = (
    "Free AI credit has reached today's limit. It resumes when the limit resets. Connect "
    "your own AI in Account to keep building now.")


class PaymentRequired(Exception):
    pass


class GrantRefused(Exception):
    """A free-grant refusal that maps to one HTTP answer. Nothing was charged.

    ``extra`` is merged top-level into the error body; the 402 carries
    ``granted_usd`` and ``connect_ai_required: true``."""

    def __init__(self, status_code: int, error_code: str, message: str, *,
                 retryable: bool, extra: Optional[Dict[str, Any]] = None) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.error_code = error_code
        self.message = message
        self.retryable = retryable
        self.extra = dict(extra or {})


def _unavailable() -> GrantRefused:
    return GrantRefused(503, ErrorCode.INTERNAL, FREE_GRANT_UNAVAILABLE_MESSAGE, retryable=True)


def free_credit_used(granted_usd: Any) -> GrantRefused:
    """The 402 ``ai_free_credit_used`` refusal: never retryable, never a 429."""
    return GrantRefused(402, ErrorCode.AI_FREE_CREDIT_USED, FREE_CREDIT_USED_MESSAGE,
                        retryable=False,
                        extra={"granted_usd": _usd_number(granted_usd),
                               "connect_ai_required": True})


def iso_utc(value: Any) -> Optional[str]:
    """A datetime as ISO-8601 UTC with a ``Z`` suffix (seconds), else None."""
    if not isinstance(value, datetime):
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def waitlist_object(position: Any, queued_at: Any, admits_at: Any) -> Dict[str, Any]:
    """The frozen web ``waitlist`` object: ``{position, queued_at, admits_at}``."""
    return {"position": int(position), "queued_at": iso_utc(queued_at),
            "admits_at": iso_utc(admits_at)}


def free_grant_waitlisted(waitlist: Dict[str, Any]) -> GrantRefused:
    """The 402 ``ai_free_grant_waitlisted`` refusal: never retryable."""
    return GrantRefused(402, ErrorCode.AI_FREE_GRANT_WAITLISTED, FREE_GRANT_WAITLISTED_MESSAGE,
                        retryable=False,
                        extra={"connect_ai_required": True, "waitlist": dict(waitlist)})


def free_grant_paused(resets_at: Any) -> GrantRefused:
    """The 503 ``ai_free_grant_paused`` refusal for a started account on a spent day."""
    return GrantRefused(503, ErrorCode.AI_FREE_GRANT_PAUSED, FREE_GRANT_PAUSED_MESSAGE,
                        retryable=True, extra={"resumes_at": iso_utc(resets_at)})


def _cap_notice(notice: Any) -> None:
    """Alarm the day's first cap-reached notice (one per UTC day per database)."""
    if isinstance(notice, dict):
        _alarm("free_grant_daily_cap_reached", day=notice.get("day"),
               spent_usd=notice.get("spent_usd"), waitlist_count=notice.get("waitlist_count"))


def free_credit_used_response(refusal: GrantRefused):
    """The refusal as a section-10 JSON response (extra fields top-level)."""
    from fastapi.responses import JSONResponse  # noqa: PLC0415
    from envelopes import error_obj, with_envelope_fields  # noqa: PLC0415

    body = with_envelope_fields({
        **refusal.extra,
        "error": error_obj(refusal.error_code, refusal.message, retryable=refusal.retryable),
    })
    return JSONResponse(status_code=refusal.status_code, content=body)


def _alarm(event: str, **fields: Any) -> None:
    """One structured line. Callers pass ids and types only, never secrets."""
    log.error(json.dumps({"event": event, **fields}, sort_keys=True, default=str))


def _grant_skipped(org: Any, reason: str) -> None:
    """One INFO line: the grant is on but this turn did not use it (walk G1).
    The org id (or raw tenant, bounded) and the reason only, never the
    subject, session contents, keys or tokens."""
    log.info(json.dumps({"event": "free_grant_skipped", "org": str(org)[:128],
                         "reason": reason}, sort_keys=True))


def _usd_number(value: Any) -> float:
    """A USD amount as a JSON number with two places, rounded down; 0 on junk."""
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return 0.0
    if not amount.is_finite() or amount <= 0:
        return 0.0
    return float(amount.quantize(CENT, rounding=ROUND_DOWN))


def measured_cost(usage):
    # total_cost_usd may include budget estimates, even for successful runs.
    value = usage.get("reported_cost_usd")
    if type(value) not in (int, float) or value < 0 or not math.isfinite(value):
        return None
    return Decimal(str(value)).quantize(MICRO, rounding=ROUND_DOWN)


@dataclass(frozen=True)
class PaidTurn:
    org: uuid.UUID
    hold_id: uuid.UUID
    budget: Decimal

    def finish(self, usage):
        try:
            db = platform_link.platform_db()
            from leaf_platform import studio_credits, studio_stripe
            with db.connection() as conn:
                studio_credits.settle(conn, self.hold_id, usage_usd=measured_cost(usage))
                summary = studio_stripe.account_summary(conn, self.org)
                if Decimal(summary["unbilled_usd"]) >= studio_stripe.USAGE_THRESHOLD_USD:
                    studio_stripe.maybe_invoice_unbilled_usage(conn, self.org)
        except Exception as exc:
            # Never strand the session or replay a dispatch after a billing error.
            log.error("Studio settlement needs review for hold %s (%s)",
                      self.hold_id, type(exc).__name__)


# --------------------------------------------------------------------------- #
# Free AI grant configuration (read per call; disabled unless explicitly on)
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class FreeGrantConfig:
    daily_usd: Decimal
    provider_max_usd: Decimal
    model: str
    secret_id: str


def _config_usd(name: str, *, minimum: Decimal) -> Decimal:
    raw = (os.environ.get(name) or "").strip()
    try:
        value = Decimal(raw)
    except InvalidOperation:
        raise _unavailable() from None
    if (not value.is_finite() or value < minimum or value > MAX_CONFIG_USD
            or value.quantize(MICRO) != value):
        raise _unavailable()
    return value.quantize(MICRO)


def free_grant_enabled() -> bool:
    return (os.environ.get(FREE_GRANT_ENABLED_ENV) or "").strip() == "1"


def free_grant_config() -> Optional[FreeGrantConfig]:
    """``None`` when the grant is disabled (the default). Enabled but
    misconfigured raises a retryable 503 :class:`GrantRefused`; R4: a provider
    ceiling below 0.05 refuses to enable the grant."""
    if not free_grant_enabled():
        return None
    model = (os.environ.get(FREE_GRANT_MODEL_ENV) or "").strip() or DEFAULT_FREE_GRANT_MODEL
    if len(model) > 128 or not _GATEWAY_MODEL_RE.fullmatch(model):
        raise _unavailable()
    secret_id = (os.environ.get(FREE_GRANT_SECRET_ENV) or "").strip()
    if not secret_id or len(secret_id) > 512 or any(c.isspace() for c in secret_id):
        raise _unavailable()
    return FreeGrantConfig(
        daily_usd=_config_usd(FREE_GRANT_DAILY_ENV, minimum=MIN_GRANT_CAP_USD),
        provider_max_usd=_config_usd(PROVIDER_MAX_ENV, minimum=MIN_GRANT_CAP_USD),
        model=model, secret_id=secret_id)


def platform_gateway_key(cfg: FreeGrantConfig) -> str:
    """Leaf's OpenRouter key, in memory only. Fails closed (retryable 503)."""
    try:
        from leaf_platform import studio_stripe  # noqa: PLC0415
        key = studio_stripe.load_secret(cfg.secret_id)
    except Exception as exc:  # noqa: BLE001 - class name only, never the value
        log.warning("free grant key unavailable: %s", type(exc).__name__)
        raise _unavailable() from None
    if not isinstance(key, str) or not _PLATFORM_KEY_RE.fullmatch(key):
        raise _unavailable()
    return key


# --------------------------------------------------------------------------- #
# Grant turn: one hold, settled exactly once, the only carrier of the key
# --------------------------------------------------------------------------- #
def grant_turn_ref(org: Any, turn_id: Any) -> str:
    return f"{GRANT_TURN_REF_PREFIX}{org}:{turn_id}"


def _finite_cost(value: Any) -> bool:
    return (type(value) in (int, float) and math.isfinite(value) and value >= 0) or (
        isinstance(value, Decimal) and value.is_finite() and value >= 0)


SPEND_FIELDS = ("total_cost_usd", "author_cost_usd", "reported_cost_usd")


def reports_no_spend(body: Any) -> bool:
    """True unless ``body`` reports model spend: any present cost field that is
    not a finite int/float equal to 0, or ``author_spend_unknown`` True. The
    single rule for settling a grant hold at 0 (fails toward the full hold)."""
    if not isinstance(body, dict):
        return True
    if body.get("author_spend_unknown") is True:
        return False
    for key in SPEND_FIELDS:
        value = body.get(key)
        if value is None:
            continue
        if type(value) not in (int, float) or not math.isfinite(value) or value != 0:
            return False
    return True


def _no_tokens(usage: Dict[str, Any]) -> bool:
    """True only when the usage reports exactly zero input and output tokens."""
    return all(type(usage.get(k)) is int and usage.get(k) == 0 for k in ("input_tokens", "output_tokens"))


# The harness refuses these before any model call (spineTurnAdapter route checks,
# converseLoop's hosted-build refusal). Such a refusal streams only an error event,
# so its usage is usually empty; with no reported tokens and no reported spend it
# settles at $0 exactly like ``cap_hit``. Any reported token or spend keeps the
# conservative full-hold path.
NO_MODEL_REFUSAL_CODES = frozenset({
    "route_mismatch", "local_turn_busy", "local_device_forbidden",
    "local_turn_no_hosted_build",
})


def _no_reported_tokens(usage: Dict[str, Any]) -> bool:
    """True when every reported ``*_tokens`` count is exactly int 0 (absent counts
    report nothing). Any other value, including a non-int, counts as tokens."""
    return all(type(value) is int and value == 0
               for key, value in usage.items() if isinstance(key, str) and key.endswith("_tokens"))


def grant_outcome(usage: Any, error_code: Optional[str] = None, *,
                  no_model: bool = False) -> Tuple[str, Any]:
    """``(outcome, cost_usd)`` for one grant turn.

    ``no_model``: the turn failed before any model call (pre-harness
    rejection, TurnBusy, the harness's pre-model refusals, or a terminal
    ``provider_temporarily_unavailable`` whose total is exactly 0 and that
    reports no other spend, per :func:`reports_no_spend`). ``metered``:
    a finite ``total_cost_usd`` >= 0, ``usage_incomplete`` not True and
    ``cost_source`` "provider" or "estimated", and never a 0 total beside
    another reported spend (a contradiction). Anything else is ``unknown``
    with ``cost_usd=None`` (the ledger charges the full hold), never 0."""
    if no_model:
        return "no_model", 0
    usage = usage if isinstance(usage, dict) else {}
    cost = usage.get("total_cost_usd")
    zero_total = _finite_cost(cost) and cost == 0
    if zero_total and not reports_no_spend(usage):
        return "unknown", None  # author or reported spend the total omits
    if error_code == PROVIDER_UNAVAILABLE and zero_total:
        return "no_model", 0
    if error_code == "cap_hit" and _no_tokens(usage) and reports_no_spend(usage):
        # The harness refused the turn's first reservation: no provider request was sent.
        return "no_model", 0
    if (error_code in NO_MODEL_REFUSAL_CODES and _no_reported_tokens(usage)
            and reports_no_spend(usage) and usage.get("usage_incomplete") is not True):
        # A route or local-device refusal before any provider request was sent.
        return "no_model", 0
    if (_finite_cost(cost) and usage.get("usage_incomplete") is not True
            and usage.get("author_spend_unknown") is not True
            and usage.get("cost_source") in ("provider", "estimated")):
        return "metered", cost
    return "unknown", None


class GrantTurn:
    """A turn holding a free AI grant hold (sibling of :class:`PaidTurn`).

    While active it is the ONLY source of Leaf's platform key header. The key
    never appears in ``repr`` and the header is gone the moment ``finish``
    starts. ``finish`` never raises: a ledger failure is logged and the open
    hold is left to the stale-hold sweeper, which charges grant holds in full."""

    __slots__ = ("org", "hold_id", "budget", "model", "_key", "_lock", "_active")

    def __init__(self, org: uuid.UUID, hold_id: uuid.UUID, budget: Decimal,
                 gateway_key: str, model: str) -> None:
        self.org = org
        self.hold_id = hold_id
        self.budget = budget
        self.model = model
        self._key = gateway_key
        self._lock = threading.Lock()
        self._active = True

    def __repr__(self) -> str:
        return f"GrantTurn(org={self.org}, hold_id={self.hold_id}, budget={self.budget})"

    @property
    def active(self) -> bool:
        with self._lock:
            return self._active

    def gateway_headers(self) -> Dict[str, str]:
        with self._lock:
            return {GATEWAY_KEY_HEADER: self._key} if self._active else {}

    def finish(self, usage: Any, error_code: Optional[str] = None, *,
               no_model: bool = False) -> None:
        with self._lock:
            if not self._active:
                return
            self._active = False
            self._key = ""
        try:
            outcome, cost = grant_outcome(usage, error_code, no_model=no_model)
        except Exception:  # noqa: BLE001 - an unreadable usage is unknown
            outcome, cost = "unknown", None
        try:
            db = platform_link.platform_db()
            from leaf_platform import studio_free_grants  # noqa: PLC0415
            with db.connection() as conn:
                settlement = studio_free_grants.settle_grant_turn(
                    conn, self.hold_id, outcome=outcome, cost_usd=cost)
        except Exception as exc:  # noqa: BLE001 - the sweeper charges the hold
            log.error("Studio free grant settlement needs review for hold %s (%s)",
                      self.hold_id, type(exc).__name__)
            return
        if outcome == "unknown":
            _alarm("free_grant_usage_unknown", hold_id=self.hold_id)
        try:
            if (outcome == "metered" and getattr(settlement, "replayed", False)
                    and Decimal(str(cost)) > Decimal(str(settlement.charged_usd))):
                # R1: the sweeper charged the hold first; the overshoot is lost.
                _alarm("free_grant_settle_replayed", hold_id=self.hold_id)
        except Exception:  # noqa: BLE001 - the alarm never fails the settle
            pass


def ensure_grant_route(harness_url: str, org: Any, turn: GrantTurn) -> None:
    """PUT the server-owned OpenRouter gateway preset for this org, carrying
    the platform key only while ``turn`` holds its grant. Never cached: a grant
    turn always runs on the route it just pinned, never one the owner switched
    since. A failure raises a retryable 503 refusal (the caller settles the
    turn at 0, because no model was called)."""
    import requests  # noqa: PLC0415
    import urllib.parse  # noqa: PLC0415
    import broker_client  # noqa: PLC0415

    headers ={**broker_client.harness_headers(), **turn.gateway_headers()}
    if GATEWAY_KEY_HEADER not in headers:
        raise _unavailable()
    url = f"{harness_url.rstrip('/')}/model-route/{urllib.parse.quote(str(org), safe='')}"
    try:
        response = requests.put(
            url, json={"choice": "gateway", "preset": "openrouter", "model": turn.model},
            headers=headers, timeout=ROUTE_PUT_TIMEOUT_S)
        ok = response.status_code == 200 and response.json().get("choice") == "gateway"
    except Exception:  # noqa: BLE001 - never echo a transport message
        ok = False
    if not ok:
        raise _unavailable()


# --------------------------------------------------------------------------- #
# Precedence and reserve
# --------------------------------------------------------------------------- #
def _bound_member(subject: Any, org: uuid.UUID) -> bool:
    """The verified subject is an Auth0 identity whose ACTIVE binding is this org."""
    import trial_actor  # noqa: PLC0415

    if not isinstance(subject, str) or not subject.strip() or trial_actor.is_guest_subject(subject):
        return False
    try:
        bound_org, _ = deps.resolve_active_platform_tenant_authority(subject)
    except Exception as exc:  # noqa: BLE001
        if getattr(exc, "status_code", None) == 403:
            return False  # no active binding: not a member, no Leaf money
        raise _unavailable() from None
    return bound_org == str(org)


_userinfo_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="trial-userinfo")
_userinfo_lock = threading.Lock()
_userinfo_until: Dict[uuid.UUID, float] = {}


def _userinfo_email(issuer: str, bearer_value: str, subject: str) -> Optional[str]:
    import requests

    response = requests.get(issuer.rstrip("/") + "/userinfo",
                            headers={"Authorization": bearer_value},
                            timeout=3, allow_redirects=False)
    if response.status_code != 200:
        return None
    profile = response.json()
    address = profile.get("email")
    if (profile.get("email_verified") is True and profile.get("sub") == subject
            and isinstance(address, str) and re.fullmatch(r"[^@\s,<>]+@[^@\s,<>]+", address)):
        return address
    return None


def _capture_waitlist_email(conn: Any, org: uuid.UUID, subject: Any) -> None:
    """Best effort only. Never log bearer, profile, or exception details."""
    try:
        import auth
        import investor_demo
        import trial_actor
        from leaf_platform import studio_free_grants as grants

        if (not isinstance(subject, str) or not subject or trial_actor.is_guest_subject(subject)
                or subject.startswith((investor_demo.SUBJECT_PREFIX, auth.SUBJECT_PREFIX))
                or subject.endswith("@clients")):
            return
        # RequestContextMiddleware wraps all requests. require_tenant stamps
        # this state only on the verified bearer path, never a dispatch or guest.
        scope = investor_demo._SCOPE.get() or {}
        verified = scope.get("state", {}).get("_integration_verified_expiry")
        if (not isinstance(verified, deps._VerifiedPlatformExpiry)
                or verified.subject != subject or verified.expires_at <= time.time()):
            return
        headers = [v for k, v in scope.get("headers", ()) if k.lower() == b"authorization"]
        if len(headers) != 1:
            return
        bearer_value = headers[0].decode("ascii")
        issuer = auth.issuer()
        if not issuer.startswith("https://") or not bearer_value.lower().startswith("bearer "):
            return
        if not grants.needs_waitlist_email(conn, org, subject):
            return
        with _userinfo_lock:
            now = time.monotonic()
            # Equal TTLs keep insertion order identical to expiry order.
            while _userinfo_until:
                oldest = next(iter(_userinfo_until))
                if _userinfo_until[oldest] > now:
                    break
                del _userinfo_until[oldest]
            if org in _userinfo_until:
                return
            _userinfo_until[org] = now + 600
        # Bound total waiting even if a peer trickles bytes past the read timeout.
        lookup = _userinfo_pool.submit(_userinfo_email, issuer, bearer_value, subject)
        try:
            email = lookup.result(timeout=3)
        finally:
            lookup.cancel()
        if email:
            grants.record_waitlist_email(conn, org, email, subject=subject)
    except Exception:  # noqa: BLE001 - optional notification must never affect admission
        return


def _openrouter_byok_connected(conn: Any, org: uuid.UUID) -> bool:
    from leaf_platform import studio_openrouter_byok  # noqa: PLC0415

    if not studio_openrouter_byok.byok_enabled():
        return False
    return studio_openrouter_byok.get_key_status(conn, org).get("configured") is True


def _anthropic_byok_connected(conn: Any, org: uuid.UUID) -> bool:
    from leaf_platform import studio_byok  # noqa: PLC0415

    return studio_byok.get_key_status(conn, org).get("configured") is True


def _own_key_connected(conn: Any, org: uuid.UUID, *,
                       account: Optional[Dict[str, Any]] = None) -> bool:
    """The ONE "own key" rule for turns, author calls and ``ai_budget``.

    True when the org's OpenRouter BYOK key is connected, or its stored
    Anthropic key would actually be mounted on a turn: plan ``studio_byok`` with
    status ``active`` (the gate ``studio_byok.decrypt_for_turn`` applies). A
    stored Anthropic key on any other plan is NOT an own key, so that org's AI
    comes from the free grant. ``account`` is the caller's
    ``studio_stripe.account_summary`` row when it already holds one. Raises on
    an unreadable vault or account; callers decide fail-closed behaviour."""
    if _openrouter_byok_connected(conn, org):
        return True
    if account is None:
        from leaf_platform import studio_stripe  # noqa: PLC0415
        account = studio_stripe.account_summary(conn, org)
    if account.get("plan") != "studio_byok" or account.get("status") != "active":
        return False
    return _anthropic_byok_connected(conn, org)


def _reserve_free_grant(conn: Any, cfg: FreeGrantConfig, org: uuid.UUID, subject: Any,
                        session: Dict[str, Any], turn_id: Any, budget: Decimal,
                        account: Optional[Dict[str, Any]] = None):
    from leaf_platform import studio_credits, studio_free_grants  # noqa: PLC0415

    if str(session.get("org_id") or org) != str(org):
        _grant_skipped(org, "session_org_mismatch")
        return None
    if not _bound_member(subject, org):
        _grant_skipped(org, "not_bound_member")
        return None
    try:
        if _own_key_connected(conn, org, account=account):
            _grant_skipped(org, "own_openrouter_key")
            return None  # its own key rides the existing header path
    except Exception as exc:  # noqa: BLE001 - unknown precedence: refuse uncharged
        log.warning("free grant precedence unreadable: %s", type(exc).__name__)
        raise _unavailable() from None
    cap = min(Decimal(budget), cfg.provider_max_usd).quantize(MICRO, rounding=ROUND_DOWN)
    if cap < MIN_GRANT_CAP_USD:
        raise GrantRefused(422, ErrorCode.BAD_PARAMS,
                           "budget_usd must be at least 0.05 for a free AI credit turn",
                           retryable=False)
    try:
        # S4 admission: a new account past the daily cap is queued, never granted.
        admission = studio_free_grants.admit_or_queue(conn, org, subject,
                                                      daily_cap_usd=cfg.daily_usd)
    except Exception as exc:  # noqa: BLE001 - R2: contention is a 503, never a 402
        log.warning("free grant admission unavailable: %s", type(exc).__name__)
        raise _unavailable() from None
    _cap_notice(getattr(admission, "notice", None))
    if admission.state == "waitlisted":
        _capture_waitlist_email(conn, org, subject)
        # Before the key load: a waitlisted turn never touches the platform key.
        raise free_grant_waitlisted(waitlist_object(
            admission.position, admission.queued_at, admission.admits_at))
    if admission.state != "granted":
        raise _unavailable()
    granted = admission.granted_usd
    key = platform_gateway_key(cfg)  # before the hold: a key failure is uncharged
    turn_ref = grant_turn_ref(org, turn_id)
    try:
        hold = studio_free_grants.reserve_grant_turn(
            conn, org, turn_ref=turn_ref, cap_usd=cap, daily_cap_usd=cfg.daily_usd)
    except Exception as exc:  # noqa: BLE001 - R2: contention is a 503, never a 402
        log.warning("free grant reserve unavailable: %s", type(exc).__name__)
        raise _unavailable() from None
    if isinstance(hold, studio_credits.Refusal):
        reason = getattr(hold, "reason", None)
        if reason == "insufficient_credit":
            raise free_credit_used(granted)
        if reason == "daily_cap":
            try:
                _cap_notice(studio_free_grants.note_daily_cap_reached(conn))
            except Exception as exc:  # noqa: BLE001 - the notice never changes the answer
                log.warning("free grant cap notice unavailable: %s", type(exc).__name__)
            raise free_grant_paused(admission.resets_at)
        if reason == "turn_in_progress":
            raise GrantRefused(409, ErrorCode.TURN_IN_PROGRESS,
                               "Wait for the current workspace run to finish and try again.",
                               retryable=True)
        if reason == "turn_ref_used":
            raise GrantRefused(409, ErrorCode.BAD_PARAMS,
                               "This run was already settled. Send a new message.",
                               retryable=False)
        raise _unavailable()  # anything unexpected: retry later
    return GrantTurn(org, hold.hold_id, hold.amount_usd, key, cfg.model)


# --------------------------------------------------------------------------- #
# Local-model turns: one route decision per turn, $0 credit, one usage row
# --------------------------------------------------------------------------- #
ROUTE_KIND_LOCAL = "local_device"
ROUTE_KIND_HOSTED = "hosted"
LOCAL_TURN_REF_PREFIX = "local:"
# Terminal stop reasons that end a local turn as failed, not completed.
LOCAL_FAILED_STOP_REASONS = frozenset({"cancelled", "interrupted", "error", "timeout"})


@dataclass(frozen=True)
class TurnRoute:
    """The single local/hosted decision for one turn."""

    kind: str
    device_id: Optional[str] = None
    model: Optional[str] = None

    def __post_init__(self) -> None:
        local = self.kind == ROUTE_KIND_LOCAL
        if self.kind not in (ROUTE_KIND_LOCAL, ROUTE_KIND_HOSTED):
            raise ValueError("route kind must be local_device or hosted")
        if local != (isinstance(self.device_id, str) and isinstance(self.model, str)):
            raise ValueError("a local route names its device and model; a hosted route neither")

    def dispatch_fields(self) -> Dict[str, str]:
        """Sent with the turn; the harness refuses a turn its route contradicts."""
        return {"route_kind": self.kind}


HOSTED_ROUTE = TurnRoute(ROUTE_KIND_HOSTED)


def fallback_route(route: TurnRoute) -> TurnRoute:
    """The offline "use credit model for this turn" choice: always a NEW hosted
    turn (new turn id, normal reservation), never the local zero-cost path."""
    del route
    return HOSTED_ROUTE


def local_turn_ref(tenant: Any, turn_id: Any) -> str:
    return f"{LOCAL_TURN_REF_PREFIX}{tenant}:{turn_id}"


def resolve_turn_route(harness_url: str, tenant: Any, subject: Any) -> TurnRoute:
    """Read the user's model route from the harness once, before dispatch.

    Guests and unnamed subjects are always hosted. An unreadable route raises a
    retryable 503 (uncharged): the turn is never guessed onto either path."""
    import requests  # noqa: PLC0415
    import urllib.parse  # noqa: PLC0415
    import broker_client  # noqa: PLC0415
    import trial_actor  # noqa: PLC0415

    if not isinstance(subject, str) or not subject.strip() or trial_actor.is_guest_subject(subject):
        return HOSTED_ROUTE
    url = f"{harness_url.rstrip('/')}/model-route/{urllib.parse.quote(str(tenant), safe='')}"
    try:
        response = requests.get(url, headers={**broker_client.harness_headers(),
                                              "x-leaf-subject": subject},
                                timeout=ROUTE_PUT_TIMEOUT_S)
        body = response.json() if response.status_code == 200 else None
    except Exception:  # noqa: BLE001 - never echo a transport message
        body = None
    if not isinstance(body, dict):
        raise _unavailable()
    if body.get("choice") != ROUTE_KIND_LOCAL:
        return HOSTED_ROUTE
    record = body.get("local_device")
    try:
        return TurnRoute(ROUTE_KIND_LOCAL, record["device_id"], record["model"])
    except (TypeError, KeyError, ValueError):
        raise _unavailable() from None


def _reported_tokens(usage: Dict[str, Any], key: str) -> Optional[int]:
    """The model-reported count, else None. Never estimated."""
    value = usage.get(key)
    return value if type(value) is int and value >= 0 else None


class LocalTurn:
    """A turn on the user's own device: no hold, no credit, no daily cap.

    ``budget`` is the caller's requested ceiling, unchanged; nothing is
    reserved against it. ``finish`` writes the turn's one $0 usage row (none
    for ``local_turn_busy``), runs at most once and never raises."""

    __slots__ = ("org", "turn_ref", "route", "budget", "_started", "_lock", "_done")
    route_kind = ROUTE_KIND_LOCAL

    def __init__(self, org: str, turn_ref: str, route: TurnRoute, budget: Decimal) -> None:
        if route.kind != ROUTE_KIND_LOCAL:
            raise ValueError("a local turn needs a local route")
        self.org = org
        self.turn_ref = turn_ref
        self.route = route
        self.budget = budget
        self._started = time.monotonic()
        self._lock = threading.Lock()
        self._done = False

    def __repr__(self) -> str:
        return f"LocalTurn(org={self.org})"

    def dispatch_fields(self) -> Dict[str, str]:
        return self.route.dispatch_fields()

    def finish(self, usage: Any, error_code: Optional[str] = None, *,
               no_model: bool = False, stop_reason: Optional[str] = None) -> None:
        del no_model  # a local turn that never reached the device is still a failed turn
        with self._lock:
            if self._done:
                return
            self._done = True
        duration_ms = max(0, int((time.monotonic() - self._started) * 1000))
        usage = usage if isinstance(usage, dict) else {}
        try:
            db = platform_link.platform_db()
            from leaf_platform import studio_credits  # noqa: PLC0415
            outcome = studio_credits.local_turn_outcome(error_code)
            if outcome is None:
                return
            if outcome == "completed" and stop_reason in LOCAL_FAILED_STOP_REASONS:
                # A cancelled, timed-out or errored turn carries no error code on
                # its turn_complete terminal; its stop reason still makes it failed.
                outcome = "failed"
            with db.connection() as conn:
                studio_credits.record_local_usage(
                    conn, studio_credits.Principal("org", self.org), turn_ref=self.turn_ref,
                    device_id=self.route.device_id, model=self.route.model,
                    prompt_tokens=_reported_tokens(usage, "input_tokens"),
                    completion_tokens=_reported_tokens(usage, "output_tokens"),
                    duration_ms=duration_ms, outcome=outcome)
        except Exception as exc:  # noqa: BLE001 - a meter failure never strands the turn
            _alarm("local_usage_write_failed", error_type=type(exc).__name__)


def reserve_turn(tenant, subject, session, turn_id, budget, grant, *,
                 route: Optional[TurnRoute] = None):
    if route is not None:
        if not isinstance(route, TurnRoute):
            raise ValueError("route must be a TurnRoute")
        if route.kind == ROUTE_KIND_LOCAL:
            # Before every money check: a local turn is free on every plan.
            return LocalTurn(str(tenant), local_turn_ref(tenant, turn_id), route, Decimal(budget))
    # Same checks, same order and short-circuit as before; only the reason is named.
    skip = ("credential_grant" if grant is not None
            else "auth_off" if not deps.auth_live()
            else "demo_session" if getattr(tenant, "verified_demo", False)
            else "trial_guest" if getattr(tenant, "verified_trial", False)
            else None)
    if skip is not None:
        if free_grant_enabled():
            _grant_skipped(tenant, skip)
        return None
    try:
        org = uuid.UUID(str(tenant))
    except ValueError:
        if free_grant_enabled():
            _grant_skipped(tenant, "non_uuid_tenant")
        return None  # Standalone demo namespaces have no platform billing account.
    db = platform_link.platform_db()
    from leaf_platform import studio_credits, studio_stripe
    with db.connection() as conn:
        account = studio_stripe.account_summary(conn, org)
        if account["plan"] == "none":
            cfg = free_grant_config()
            if cfg is None:
                return None
            return _reserve_free_grant(conn, cfg, org, subject, session, turn_id, budget,
                                       account=account)
        bound_org, _ = deps.resolve_active_platform_tenant_authority(subject)
        if bound_org != str(org) or str(session.get("org_id") or org) != str(org):
            raise PaymentRequired("Reopen this project in its billing workspace.")
        if account["plan"] == "studio_byok":
            raise PaymentRequired("Check your Studio plan and connect your Anthropic key in Account.")
        gate = studio_stripe.sync_usage_grant(conn, org)
        if not gate.allowed or account["subscription_paid_count"] < 1:
            raise PaymentRequired("Check your subscription and monthly usage limit in Account.")
        cap = min(gate.headroom_usd, budget).quantize(MICRO, rounding=ROUND_DOWN)
        if cap <= 0:
            raise PaymentRequired("No Studio usage budget remains for this run.")
        hold = studio_credits.reserve(
            conn, studio_credits.Principal("org", str(org)),
            turn_ref=f"studio:{org}:{turn_id}", payer="leaf_usage",
            max_hold_usd=cap, min_usd=min(cap, studio_credits.DEFAULT_MIN_USD),
        )
        if isinstance(hold, studio_credits.Refusal):
            if hold.reason == "turn_in_progress":
                raise PaymentRequired("Wait for the current workspace run to finish and try again.")
            raise PaymentRequired("Check the remaining Studio usage budget in Account.")
        return PaidTurn(org, hold.hold_id, hold.amount_usd)


# --------------------------------------------------------------------------- #
# Turn usage receipt: server-truthful model, payer and charge_usd on SSE events
# --------------------------------------------------------------------------- #
def has_usable_gateway_key(headers: Any) -> bool:
    """True iff ``headers`` carries a syntactically valid, non-sentinel
    OpenRouter gateway key (matches harness/src/server.ts and BYOK format)."""
    if not isinstance(headers, dict):
        return False
    value = headers.get(GATEWAY_KEY_HEADER)
    if not isinstance(value, str):
        return False
    stripped = value.strip()
    if (not stripped.startswith("sk-or-") or len(stripped) <= len("sk-or-")
            or len(stripped) > 512 or stripped.lower() == UNAVAILABLE_GATEWAY_KEY):
        return False
    return all(0x21 <= ord(c) <= 0x7E for c in stripped)


def _charge_usd_float(value: Any, *, rounding: str = ROUND_CEILING) -> Optional[float]:
    """Exact microdollar charge as a finite non-negative float <= MAX_CHARGE_USD, else None."""
    if not _finite_cost(value):
        return None
    try:
        amount = value if isinstance(value, Decimal) else Decimal(str(value))
        if not amount.is_finite() or amount < 0 or amount > MAX_CHARGE_USD:
            return None
        quantized = abs(amount.quantize(MICRO, rounding=rounding))
    except (InvalidOperation, ValueError, TypeError):
        return None
    if quantized > MAX_CHARGE_USD:
        return None
    return float(quantized)


def _reported_cost_decimal(usage: Dict[str, Any]) -> Optional[Decimal]:
    """Bounded equivalent of :func:`measured_cost` (returns None above MAX_CHARGE_USD
    or on non-quantizable huge floats instead of raising InvalidOperation)."""
    value = usage.get("reported_cost_usd")
    if type(value) not in (int, float) or value < 0 or not math.isfinite(value):
        return None
    try:
        amount = Decimal(str(value))
        if not amount.is_finite() or amount < 0 or amount > MAX_CHARGE_USD:
            return None
        return amount.quantize(MICRO, rounding=ROUND_DOWN)
    except InvalidOperation:
        return None


def _verified_metered_total(usage: Dict[str, Any]) -> Optional[float]:
    """Verified metered ``total_cost_usd`` (provider/estimated, complete, no
    unknown author spend, no zero-vs-spend contradiction, <= MAX_CHARGE_USD)."""
    if (usage.get("usage_incomplete") is True
            or usage.get("author_spend_unknown") is True
            or usage.get("cost_source") not in ("provider", "estimated")):
        return None
    cost = usage.get("total_cost_usd")
    if _finite_cost(cost) and cost == 0 and not reports_no_spend(usage):
        return None
    return _charge_usd_float(cost, rounding=ROUND_CEILING)


def _executed_model(usage: Dict[str, Any], fallback_model: Optional[str] = None) -> Optional[str]:
    """Server-executed model id from ``usage``, else the pinned turn model."""
    raw = usage.get("model")
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    models = usage.get("models")
    if isinstance(models, list):
        for entry in models:
            if isinstance(entry, str) and entry.strip():
                return entry.strip()
    if isinstance(fallback_model, str) and fallback_model.strip():
        return fallback_model.strip()
    return None


@dataclass(frozen=True)
class TurnReceipt:
    """Secret-free server billing provenance resolved once at dispatch."""

    kind: str  # "local" | "grant" | "paid" | "byok_openrouter" | "trial" | "other"
    model: Optional[str] = None
    byok_openrouter: bool = False

    def resolve_payer(self, usage: Dict[str, Any]) -> Optional[str]:
        if self.kind == "local":
            return PAYER_LOCAL_DEVICE
        if self.kind == "grant":
            return PAYER_FREE_CREDIT
        provider = usage.get("provider")
        if self.byok_openrouter and provider == "gateway":
            # A PaidTurn carrying measured reported_cost_usd > 0 is settled against
            # the paid workspace ledger by PaidTurn.finish; stay reconciled with it.
            if self.kind == "paid" and (_reported_cost_decimal(usage) or Decimal("0")) > 0:
                return PAYER_PAID_WORKSPACE
            return PAYER_BYOK_OPENROUTER
        if self.kind == "paid":
            return PAYER_PAID_WORKSPACE
        if self.kind == "trial":
            return PAYER_FREE_CREDIT
        return None

    def resolve_charge_usd(self, usage: Dict[str, Any], payer: Optional[str]) -> Optional[float]:
        if payer == PAYER_LOCAL_DEVICE:
            return 0.0
        if payer == PAYER_FREE_CREDIT:
            if self.kind == "grant":
                outcome, cost = grant_outcome(usage)
                if outcome == "no_model":
                    return 0.0
                if outcome == "metered":
                    return _charge_usd_float(cost, rounding=ROUND_CEILING)
                return None
            # Guest trial credit (reconciled with studio_trial.terminal_settler:
            # settles total_cost_usd only, never prefers reported_cost_usd).
            return _verified_metered_total(usage)
        if payer == PAYER_BYOK_OPENROUTER:
            return _verified_metered_total(usage)
        if payer == PAYER_PAID_WORKSPACE:
            # Reconciled with PaidTurn.finish: only measured_cost(reported_cost_usd)
            # is deducted from the workspace ledger; never fall back to total_cost_usd.
            if usage.get("usage_incomplete") is True or usage.get("author_spend_unknown") is True:
                return None
            reported = _reported_cost_decimal(usage)
            if reported is None:
                return None
            if reported == 0 and not reports_no_spend(usage):
                return None
            return float(abs(reported))
        return None

    def stamp_usage(self, usage: Any) -> Dict[str, Any]:
        """Return a copy of ``usage`` with server-authoritative ``model``,
        ``payer``, and ``charge_usd``. Any untrusted incoming ``payer`` or
        ``charge_usd`` is stripped before stamping."""
        out: Dict[str, Any] = dict(usage) if isinstance(usage, dict) else {}
        out.pop("payer", None)
        out.pop("charge_usd", None)
        model = _executed_model(out, self.model)
        if model is not None:
            out["model"] = model
        payer = self.resolve_payer(out)
        if payer is not None:
            out["payer"] = payer
            charge = self.resolve_charge_usd(out, payer)
            if charge is not None:
                out["charge_usd"] = charge
        return out


def turn_receipt(paid: Any, *, dispatch_source: Optional[str] = None,
                 byok_openrouter: bool = False) -> TurnReceipt:
    """Resolve one secret-free billing receipt at dispatch time."""
    if isinstance(paid, LocalTurn):
        return TurnReceipt("local", model=paid.route.model)
    if isinstance(paid, GrantTurn):
        return TurnReceipt("grant", model=paid.model)
    if isinstance(paid, PaidTurn):
        return TurnReceipt("paid", byok_openrouter=bool(byok_openrouter))
    if byok_openrouter and dispatch_source is None:
        return TurnReceipt("byok_openrouter", byok_openrouter=True)
    if dispatch_source == "trial":
        return TurnReceipt("trial", byok_openrouter=bool(byok_openrouter))
    return TurnReceipt("other")


def stamp_turn_usage(usage: Any, *, paid: Any = None,
                     dispatch_source: Optional[str] = None,
                     byok_openrouter: bool = False) -> Dict[str, Any]:
    """Stamp ``model``, ``payer``, and ``charge_usd`` onto a ``turn_usage`` event."""
    return turn_receipt(
        paid, dispatch_source=dispatch_source, byok_openrouter=byok_openrouter,
    ).stamp_usage(usage)


# --------------------------------------------------------------------------- #
# Author calls: Leaf money only through the authority turn's grant hold
# --------------------------------------------------------------------------- #
def _row_value(row: Any, key: str, index: int = 0) -> Any:
    if row is None:
        return None
    return row[key] if isinstance(row, dict) else row[index]


def _open_grant_hold(conn: Any, org: uuid.UUID, turn_id: str) -> Optional[Decimal]:
    """The open grant hold amount of the org's authority turn, else None.
    Read from the ledger so any app worker answers the same."""
    from leaf_platform import studio_free_grants  # noqa: PLC0415

    grant = studio_free_grants.principal(org)
    with conn.transaction():
        row = conn.execute(
            "SELECT amount_usd FROM studio_credit_holds WHERE principal_kind = %s "
            "AND principal_id = %s AND turn_ref = %s AND settled_at IS NULL",
            (grant.kind, grant.id, grant_turn_ref(org, turn_id))).fetchone()
    amount = _row_value(row, "amount_usd")
    return None if amount is None else Decimal(str(amount))


def _any_open_grant_hold(conn: Any, org: uuid.UUID) -> bool:
    from leaf_platform import studio_free_grants  # noqa: PLC0415

    grant = studio_free_grants.principal(org)
    with conn.transaction():
        row = conn.execute(
            "SELECT 1 AS open FROM studio_credit_holds WHERE principal_kind = %s "
            "AND principal_id = %s AND settled_at IS NULL LIMIT 1",
            (grant.kind, grant.id)).fetchone()
    return row is not None


def _free_grant_org(conn: Any, org: uuid.UUID) -> bool:
    """True when the org's AI would come from the free grant: plan none and
    no own key under :func:`_own_key_connected`."""
    from leaf_platform import studio_stripe  # noqa: PLC0415

    account = studio_stripe.account_summary(conn, org)
    if account["plan"] != "none":
        return False
    return not _own_key_connected(conn, org, account=account)


@dataclass(frozen=True)
class AuthorGrant:
    """An author call inside a turn that holds an open grant hold."""

    org: uuid.UUID
    hold_usd: Decimal


def author_grant(tenant: Any, session_id: Optional[str],
                 turn_id: Optional[str]) -> Optional[AuthorGrant]:
    """Gate one ``/api/author`` or ``/api/author/stage`` call.

    ``None``: not a free-grant org, or no authority turn hold (the call runs
    exactly as before and never receives the platform key). An
    :class:`AuthorGrant` when the authority turn holds an open grant hold (the
    author spend is part of that turn). Raises 402 ``ai_free_credit_used``
    when a free-grant org with no open hold has used its grant, 402
    ``ai_free_grant_waitlisted`` when it is still on the daily-cap waitlist,
    and a retryable 503 when the ledger cannot be read."""
    cfg_enabled = free_grant_enabled()
    if (not cfg_enabled or not deps.auth_live() or getattr(tenant, "verified_demo", False)
            or getattr(tenant, "verified_trial", False)):
        return None
    try:
        org = uuid.UUID(str(tenant).strip())
    except ValueError:
        return None
    try:
        db = platform_link.platform_db()
        with db.connection() as conn:
            if not _free_grant_org(conn, org):
                return None
            if session_id and turn_id:
                held = _open_grant_hold(conn, org, turn_id)
                if held is not None:
                    return AuthorGrant(org, held)
            from leaf_platform import studio_free_grants  # noqa: PLC0415
            summary = studio_free_grants.budget_summary(conn, org)
            if summary["exhausted"] and not _any_open_grant_hold(conn, org):
                waiting = summary.get("waitlist")
                if waiting:  # S4: a queued new account, not a used-up grant
                    _capture_waitlist_email(conn, org, getattr(tenant, "subject", None))
                    raise free_grant_waitlisted(waitlist_object(
                        waiting["position"], waiting["queued_at"], waiting["admits_at"]))
                raise free_credit_used(summary["granted_usd"])
    except GrantRefused:
        raise
    except Exception as exc:  # noqa: BLE001
        log.warning("free grant author gate unreadable: %s", type(exc).__name__)
        raise _unavailable() from None
    return None


def author_gateway_headers(tenant_id: Any, session_id: Optional[str],
                           turn_id: Optional[str]) -> Dict[str, str]:
    """Gateway header for an author stage harness call: the platform key ONLY
    while the authority turn holds an open grant hold, else the org's own
    OpenRouter BYOK header exactly as before."""
    import broker_client  # noqa: PLC0415

    if free_grant_enabled() and session_id and turn_id:
        try:
            held = author_grant(tenant_id, session_id, turn_id)
        except GrantRefused:
            held = None
        if held is not None:
            cfg = free_grant_config()
            if cfg is not None:
                return {GATEWAY_KEY_HEADER: platform_gateway_key(cfg)}
    return broker_client.openrouter_gateway_headers(tenant_id)


# --------------------------------------------------------------------------- #
# GET /api/session/identity ai_budget
# --------------------------------------------------------------------------- #
def _budget(source: str, granted: Any = 0, remaining: Any = 0, exhausted: bool = False,
            **extra: Any) -> Dict[str, Any]:
    return {"source": source, "granted_usd": _usd_number(granted),
            "remaining_usd": _usd_number(remaining), "exhausted": bool(exhausted), **extra}


def ai_budget(tenant: Any) -> Dict[str, Any]:
    """``{source, granted_usd, remaining_usd, exhausted}`` for the caller.

    ``own_key`` (:func:`_own_key_connected`: an OpenRouter key, or an Anthropic
    key on an active ``studio_byok`` plan; the grant is ignored), ``paid`` (Stripe usage plan), ``free_grant`` (the grant account
    exists or was just admitted for this verified subject; ``paused_until`` is
    added on a spent day), ``waitlisted`` (a new account queued past the daily
    cap, with its ``waitlist`` object), else ``none``
    (grant disabled, or not a signed-in member of this org). Never raises; an
    unreadable ledger answers ``none`` with ``unavailable: true``. Exhaustion
    is never reported while a grant hold is open."""
    none = _budget("none")
    if not free_grant_enabled() or not deps.auth_live() or not isinstance(tenant, deps.TenantContext):
        return none
    if (getattr(tenant, "verified_demo", False) or getattr(tenant, "backedge", False)
            or getattr(tenant, "verified_trial", False)):
        return none
    subject, org_id = tenant.subject, tenant.org_id
    try:
        org = uuid.UUID(str(org_id))
    except (ValueError, TypeError):
        return none
    try:
        cfg = free_grant_config()
    except GrantRefused:
        return none  # misconfigured reads as disabled; turns answer 503
    if cfg is None:
        return none
    try:
        if not _bound_member(subject, org):
            return none
        db = platform_link.platform_db()
        from leaf_platform import studio_free_grants, studio_stripe  # noqa: PLC0415
        with db.connection() as conn:
            account = studio_stripe.account_summary(conn, org)
            if _own_key_connected(conn, org, account=account):
                return _budget("own_key")
            plan = account["plan"]
            if plan == "studio_usage":
                return _budget("paid")
            if plan != "none":
                return none
            admission = studio_free_grants.admit_or_queue(conn, org, subject,
                                                          daily_cap_usd=cfg.daily_usd)
            _cap_notice(getattr(admission, "notice", None))
            _capture_waitlist_email(conn, org, subject)
            if admission.state == "waitlisted":
                return _budget("waitlisted", waitlist=waitlist_object(
                    admission.position, admission.queued_at, admission.admits_at))
            summary = studio_free_grants.budget_summary(conn, org)
            exhausted = bool(summary["exhausted"]) and not _any_open_grant_hold(conn, org)
            extra: Dict[str, Any] = {}
            if not exhausted and admission.headroom_usd < MIN_GRANT_CAP_USD:
                # A started account on a spent day: no turn can reserve the minimum
                # hold against the daily cap until the next 00:00 UTC reset.
                extra["paused_until"] = iso_utc(admission.resets_at)
            return _budget("free_grant", summary["granted_usd"], summary["remaining_usd"],
                           exhausted, **extra)
    except Exception as exc:  # noqa: BLE001 - identity must never fail on the budget
        log.warning("free grant budget unreadable: %s", type(exc).__name__)
        return _budget("none", unavailable=True)


# --------------------------------------------------------------------------- #
# Waitlist admission sweep (server/app.py runs it beside the trial sweep)
# --------------------------------------------------------------------------- #
def admit_waitlisted_tick() -> int:
    """Admit queued accounts while today's daily cap has headroom; 0 when the
    grant is disabled. Raises on a misconfigured grant or a ledger failure;
    the sweep loop logs it and retries next tick."""
    cfg = free_grant_config()
    if cfg is None:
        return 0
    db = platform_link.platform_db()
    from leaf_platform import studio_free_grants  # noqa: PLC0415
    with db.connection() as conn:
        return studio_free_grants.admit_waitlisted(conn, daily_cap_usd=cfg.daily_usd)

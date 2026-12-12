"""
Conversation metering ledger for the agent spine — append-only JSONL, one line
per TURN. Deliberately a NEW file (`LEAF_AGENT_LEDGER`, default
`data/agent_ledger.jsonl`): the broker attribution ledger's one-line-per-run
invariant (server/broker.py `_ledger_append`) is sacred and conversation turns
must never pollute it. Join key back to broker runs = `job_id` in the audit
records, not here.

Turn record (plan-policy schema; everything self-metered — there is NO balance
API, so `usd_est` is always an estimate):

    {kind:"turn", ts, tenant_id, session_id, turn_id, turn, grant_kind, model,
     tokens_in, tokens_out, cache_creation_tokens, cache_read_tokens,
     cost_tokens, usd_est, wall_seconds, tools_called:[names],
     stop_reason: end_turn|awaiting_approval|cap_hit|llm_quota_exhausted|error,
     degraded_mode}

Write discipline: append-only, NEVER raises (metering must not fail a turn the
tenant already paid for). Reads tolerate missing files + malformed lines.
"""
from __future__ import annotations

import json
import os
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

SERVER_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = SERVER_DIR.parent

_write_lock = threading.Lock()


def _using_postgres() -> bool:
    mode = os.environ.get("LEAF_AGENT_STORE", "legacy").strip().lower()
    if mode not in {"legacy", "postgres"}:
        raise RuntimeError("LEAF_AGENT_STORE must be 'legacy' or 'postgres'")
    return mode == "postgres"


def _pg_store():
    import agent_pg_store
    return agent_pg_store


def ledger_path() -> Path:
    """Resolved at call time so subprocess/test env overrides apply."""
    override = os.environ.get("LEAF_AGENT_LEDGER")
    return Path(override) if override else (PROJECT_ROOT / "data" / "agent_ledger.jsonl")


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def append(record: Dict[str, Any], *, path: Optional[Path] = None) -> bool:
    """Return whether one ledger line was written. Fills `kind`/`ts` defaults. Never raises — a
    metering write failure is logged to stderr, not surfaced to the tenant."""
    if path is None and _using_postgres():
        try:
            _pg_store().append_usage(record)
        except Exception as exc:  # noqa: BLE001 - preserve best-effort metering
            print(f"[leaf-agent] ledger append failed: {exc}", file=sys.stderr, flush=True)
            return False
        return True
    target = path or ledger_path()
    entry = sanitize_usage(record)
    entry.setdefault("kind", "turn")
    entry.setdefault("ts", _now_iso())
    try:
        line = json.dumps(entry, separators=(",", ":"), sort_keys=True, default=str)
        target.parent.mkdir(parents=True, exist_ok=True)
        with _write_lock:
            with target.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        return True
    except Exception as exc:  # noqa: BLE001 - metering is best-effort by contract
        print(f"[leaf-agent] ledger append failed: {exc}", file=sys.stderr, flush=True)
        return False


def _read_lines(target: Path, *, raise_on_read_error: bool) -> List[str]:
    """Ledger lines, preserving the split every reader of this file depends on.

    A MISSING ledger is a real zero: no turn was ever recorded. A ledger that
    is PRESENT but unreadable (permissions, truncation, a store that is down)
    is UNKNOWN. Collapsing the second into the first reports a confident zero
    over a failed read, which is the one reading that makes the most expensive
    profile look idle. Strict callers opt in and map the OSError onto their own
    unknown; the default stays lenient because a metering read must never fail
    a request the tenant already paid for.
    """
    if not target.exists():
        return []
    try:
        return target.read_text(encoding="utf-8").splitlines()
    except OSError:
        if raise_on_read_error:
            raise
        return []


def _bucket() -> Dict[str, Any]:
    return {"turns": 0, "cost_tokens": 0, "usd_est": 0.0}


def _accumulate(bucket: Dict[str, Any], entry: Dict[str, Any]) -> None:
    bucket["turns"] += 1
    try:
        bucket["cost_tokens"] += int(entry.get("cost_tokens") or 0)
    except (TypeError, ValueError):
        pass
    try:
        bucket["usd_est"] = round(bucket["usd_est"] + float(entry.get("usd_est") or 0.0), 6)
    except (TypeError, ValueError):
        pass


def aggregate(
    tenant_id: str, *, path: Optional[Path] = None,
    raise_on_read_error: bool = False,
) -> Dict[str, Any]:
    """The /api/usage `agent` block for a tenant: today (UTC date) + cycle
    (current UTC calendar month) turn counts, cost-tokens, and USD estimate.
    Missing/empty ledger -> zeros, never an error. `estimate_basis` is always
    "self_metered" — there is no balance API to reconcile against.

    A ledger that is present but UNREADABLE is not the same zero. Callers that
    render the number to a human pass ``raise_on_read_error`` and map the
    OSError to their own unknown, exactly as ``tenants_seen`` does; see
    ``_read_lines`` for why the two must not collapse."""
    if path is None and _using_postgres():
        return _pg_store().aggregate_usage(str(tenant_id))
    target = path or ledger_path()
    now = datetime.now(timezone.utc)
    today_prefix = now.strftime("%Y-%m-%d")
    cycle_prefix = now.strftime("%Y-%m")
    today = _bucket()
    cycle = _bucket()
    for line in _read_lines(target, raise_on_read_error=raise_on_read_error):
        line = line.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        if entry.get("kind") != "turn" or entry.get("tenant_id") != str(tenant_id):
            continue
        ts = str(entry.get("ts") or "")
        if ts.startswith(cycle_prefix):
            _accumulate(cycle, entry)
        if ts.startswith(today_prefix):
            _accumulate(today, entry)
    return {"today": today, "cycle": cycle, "estimate_basis": "self_metered"}


def tenants_seen(
    *, path: Optional[Path] = None, raise_on_read_error: bool = False,
) -> Dict[str, Dict[str, Any]]:
    """Every tenant with at least one turn line -> lifetime {turns, cost_tokens,
    usd_est}. Malformed lines and a missing ledger remain safe. Callers that
    must distinguish an unreadable store from an empty one can request the
    original OSError with ``raise_on_read_error``."""
    if path is None and _using_postgres():
        return _pg_store().usage_tenants()
    target = path or ledger_path()
    out: Dict[str, Dict[str, Any]] = {}
    for line in _read_lines(target, raise_on_read_error=raise_on_read_error):
        line = line.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        if entry.get("kind") != "turn":
            continue
        tid = entry.get("tenant_id")
        if not tid:
            continue
        bucket = out.setdefault(str(tid), _bucket())
        _accumulate(bucket, entry)
    return out


USAGE_FIELDS = frozenset({
    "kind", "ts", "tenant_id", "session_id", "turn_id", "turn", "grant_kind",
    "model", "tokens_in", "tokens_out", "cache_creation_tokens",
    "cache_read_tokens", "cost_tokens", "usd_est", "wall_seconds",
    "tools_called", "stop_reason", "degraded_mode", "usage_schema", "provider",
    "credential", "models", "sdk_total_cost_usd", "unmetered", "usage_flags",
})


def sanitize_usage(record):
    from api_prices import normalize_usage

    entry = {k: v for k, v in record.items() if k in USAGE_FIELDS
             and type(v) in (str, int, float, bool, type(None))}
    if "tools_called" in record and isinstance(record["tools_called"], list):
        entry["tools_called"] = [t for t in record["tools_called"] if isinstance(t, str)]
    if entry.get("grant_kind") not in ("oauth", "api_key", "leaf"):
        entry.pop("grant_kind", None)
    if "credential" in entry and entry["credential"] not in ("own_key", "byok", "trial", "workspace_provider"):
        entry["credential"] = None
    if entry.get("usage_schema") == 2 or "models" in record:
        for key in ("tokens_in", "tokens_out", "cache_creation_tokens", "cache_read_tokens",
                    "sdk_total_cost_usd", "provider", "model"):
            entry.pop(key, None)
        entry.update(normalize_usage(record))
    return entry


def _tail_lines(stream, remaining=16 * 1024 * 1024):
    position = stream.seek(0, os.SEEK_END)
    carry = b""
    while position and remaining:
        size = min(position, remaining, 65536)
        position -= size
        remaining -= size
        stream.seek(position)
        parts = (stream.read(size) + carry).split(b"\n")
        carry = parts[0]
        yield from reversed(parts[1:])
        if len(carry) > 1024 * 1024:
            raise ValueError("Oversized usage row")
    if position:
        yield None
    elif carry:
        yield carry


def cost_usage_rows(tenant_id, *, start, end, limit, path=None):
    """Read one authority. A physical scan limit cannot prove earlier coverage."""
    from api_cost_meter import timestamp

    if _using_postgres():
        return _pg_store().cost_usage_rows(tenant_id, start=start, end=end, limit=limit)
    try:
        stream = (path or ledger_path()).open("rb")
    except FileNotFoundError:
        return [], False
    seen = {}
    truncated = False
    with stream:
        for index, line in enumerate(_tail_lines(stream)):
            if line is None or index >= 30001:
                truncated = True
                break
            if not line.strip():
                continue
            row = json.loads(line)
            if row.get("kind", "turn") != "turn" or (tenant_id is not None and row["tenant_id"] != tenant_id):
                continue
            ts = timestamp(row["ts"])
            if ts >= end or (start and ts < start):
                continue
            identity = (row["tenant_id"], row.get("session_id"), row.get("turn_id"))
            if not all(identity):
                identity = (index,)
            row = sanitize_usage(row)
            if identity in seen:
                if seen[identity] != row:
                    truncated = True
                continue
            seen[identity] = row
    rows = sorted(seen.values(), key=lambda r: timestamp(r["ts"]), reverse=True)
    cap = min(limit, 10000)
    return rows[:cap], truncated or len(rows) > cap

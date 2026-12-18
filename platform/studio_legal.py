"""Studio Terms of Service / Privacy Policy acceptance record (new Studio P6-S1a).

Auth, money and data-integrity path. Contract:

* Current policy versions come from ``LEAF_STUDIO_TERMS_VERSION`` and
  ``LEAF_STUDIO_PRIVACY_VERSION`` (default ``2026-12-launch``), read per call.
  A set but malformed value fails closed with :class:`LegalConfigError` (503)
  rather than recording consent to an unnamed policy.
* A caller-supplied version that is not the current one is a
  :class:`TermsRequiredError` (HTTP 409, ``code: "terms_required"``): consent
  to an outdated policy is no consent.
* Every acceptance is one immutable ``studio_terms_acceptances`` row (0130).
  A ``checkout`` row always carries ``auto_renew_accepted = TRUE``; the module
  refuses otherwise and the database CHECK refuses it again.
* Client IPs are stored only as an HMAC-SHA256 hex digest, never raw, never
  logged (the same key and IP rule as ``server/studio_trial.py``).
"""
from __future__ import annotations

import hashlib
import hmac
import os
import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, Optional, Tuple

TERMS_VERSION_ENV = "LEAF_STUDIO_TERMS_VERSION"
PRIVACY_VERSION_ENV = "LEAF_STUDIO_PRIVACY_VERSION"
DEFAULT_TERMS_VERSION = "2026-12-launch"
DEFAULT_PRIVACY_VERSION = "2026-12-launch"
MAX_VERSION_CHARS = 64
MAX_PRINCIPAL_ID_CHARS = 128

CONTEXTS = ("trial_start", "signup", "checkout")
PRINCIPAL_KINDS = ("guest", "org")
TERMS_REQUIRED_CODE = "terms_required"
TERMS_REQUIRED_MESSAGE = "Please review and accept the current Terms of Service and Privacy Policy."
AUTO_RENEW_REQUIRED_MESSAGE = (
    "You must agree to the monthly auto-renewal terms before subscribing.")

# Printable, non-whitespace ASCII only.
_VERSION_RE = re.compile(r"[\x21-\x7e]{1,64}")
_IP_HASH_RE = re.compile(r"[0-9a-f]{64}")
_STRIPE_ID_RE = re.compile(r"[A-Za-z0-9_]{1,255}")

_COLUMNS = ("acceptance_id", "principal_kind", "principal_id", "terms_version",
            "privacy_version", "context", "auto_renew_accepted",
            "stripe_checkout_session_id", "accepted_at")


class LegalConfigError(RuntimeError):
    """Legal versions or the IP HMAC key are misconfigured; the route answers 503."""


class TermsRequiredError(ValueError):
    """Required acceptance is absent, false or for an outdated policy; HTTP 409."""

    code = TERMS_REQUIRED_CODE

    def __init__(self, detail: str = TERMS_REQUIRED_MESSAGE) -> None:
        super().__init__(detail)
        self.detail = detail

    def body(self) -> Dict[str, str]:
        return {"code": self.code, "detail": self.detail}


# --------------------------------------------------------------------------- #
# Versions (read per call; fail closed on a malformed setting)
# --------------------------------------------------------------------------- #
def _env_version(name: str, default: str) -> str:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    if not _VERSION_RE.fullmatch(raw):
        # Names the setting, never its value.
        raise LegalConfigError(f"{name} must be 1 to 64 printable non-space ASCII characters")
    return raw


def current_versions() -> Tuple[str, str]:
    """``(terms_version, privacy_version)`` in force now, or LegalConfigError."""
    return (_env_version(TERMS_VERSION_ENV, DEFAULT_TERMS_VERSION),
            _env_version(PRIVACY_VERSION_ENV, DEFAULT_PRIVACY_VERSION))


def validate_versions(terms_version: Optional[str],
                      privacy_version: Optional[str]) -> Tuple[str, str]:
    """Return the current versions; a supplied version that differs is a 409."""
    current_terms, current_privacy = current_versions()
    if terms_version is not None and terms_version != current_terms:
        raise TermsRequiredError(TERMS_REQUIRED_MESSAGE)
    if privacy_version is not None and privacy_version != current_privacy:
        raise TermsRequiredError(TERMS_REQUIRED_MESSAGE)
    return current_terms, current_privacy


# --------------------------------------------------------------------------- #
# Client IP HMAC (the raw IP is never stored or logged)
# --------------------------------------------------------------------------- #
def _client_ip(request: Any) -> str:
    """Rightmost X-Forwarded-For behind the trusted proxy, else the socket peer
    (exactly ``server/studio_trial.py:client_ip``)."""
    if os.environ.get("LEAF_TRUST_FORWARDED_FOR") == "1":
        forwarded = request.headers.get("x-forwarded-for", "")
        if forwarded.strip():
            return forwarded.split(",")[-1].strip()
    client = getattr(request, "client", None)
    return client.host if client else "unknown"


def _hmac_secret() -> Optional[str]:
    for name in ("LEAF_GUEST_CAP_HMAC_SECRET", "LEAF_TRIAL_COOKIE_SECRET"):
        value = (os.environ.get(name) or "").strip()
        if value:
            return value
    return None


def client_ip_hash(request: Any) -> Optional[str]:
    """64-hex HMAC-SHA256 of the client IP. Without a key: LegalConfigError
    under live auth (fail closed), None on the auth-off dev seam."""
    secret = _hmac_secret()
    if secret is None:
        from .deps import auth_live  # noqa: PLC0415 - keeps this module light

        if auth_live():
            raise LegalConfigError(
                "LEAF_GUEST_CAP_HMAC_SECRET or LEAF_TRIAL_COOKIE_SECRET is not set")
        return None
    ip = _client_ip(request)
    return hmac.new(secret.encode("utf-8"), str(ip or "unknown").encode("utf-8"),
                    hashlib.sha256).hexdigest()


# --------------------------------------------------------------------------- #
# Persistence
# --------------------------------------------------------------------------- #
def _fetch_one(target: Any, sql: str, params: Tuple[Any, ...]) -> Any:
    """Run one statement and return its first row as a dict-or-tuple.

    ``target`` is a caller cursor (runs inside the caller's transaction), a
    connection already inside a transaction (same), or an IDLE connection
    (one committed transaction of its own)."""
    if hasattr(target, "transaction") and hasattr(target, "cursor"):
        from psycopg import pq  # noqa: PLC0415
        from psycopg.rows import dict_row  # noqa: PLC0415

        status = target.info.transaction_status
        if status == pq.TransactionStatus.IDLE:
            with target.transaction():
                with target.cursor(row_factory=dict_row) as cur:
                    return cur.execute(sql, params).fetchone()
        if status == pq.TransactionStatus.INTRANS:
            with target.cursor(row_factory=dict_row) as cur:
                return cur.execute(sql, params).fetchone()
        raise RuntimeError("studio legal needs an idle connection or an open transaction")
    return target.execute(sql, params).fetchone()


def _pick(row: Any, key: str, index: int) -> Any:
    return row[key] if isinstance(row, dict) else row[index]


def _principal(principal_kind: Any, principal_id: Any) -> Tuple[str, str]:
    if principal_kind not in PRINCIPAL_KINDS:
        raise ValueError("principal_kind must be guest or org")
    if (not isinstance(principal_id, str)
            or not 1 <= len(principal_id) <= MAX_PRINCIPAL_ID_CHARS):
        raise ValueError("principal_id must be 1 to 128 characters")
    return principal_kind, principal_id


@dataclass(frozen=True)
class DisclaimerSignature:
    version: str
    signed_name: str
    signed_at: datetime


def _receipt(record: Dict[str, Any]) -> Dict[str, str]:
    return {"terms_version": record["terms_version"],
            "disclaimer_version": record["disclaimer_version"],
            "signed_name": record["signed_name"],
            "accepted_at": _utc_iso(record["accepted_at"]),
            "receipt_id": str(record["acceptance_id"])}


def record_acceptance(conn: Any, *, principal_kind: str, principal_id: str, context: str,
                      terms_version: Optional[str] = None,
                      privacy_version: Optional[str] = None,
                      auto_renew_accepted: bool = False, ip_hash: Optional[str] = None,
                      actor_binding_id: Any = None,
                      disclaimer: Optional[DisclaimerSignature] = None,
                      stripe_checkout_session_id: Optional[str] = None) -> Dict[str, Any]:
    """Insert one immutable acceptance row for the CURRENT versions.

    Refuses (TermsRequiredError) a stale version and a checkout without the
    separate auto-renewal consent; refuses (ValueError) malformed fields before
    any SQL runs."""
    kind, pid = _principal(principal_kind, principal_id)
    if context not in CONTEXTS:
        raise ValueError("context must be trial_start, signup or checkout")
    if not isinstance(auto_renew_accepted, bool):
        raise ValueError("auto_renew_accepted must be a bool")
    if context == "checkout" and auto_renew_accepted is not True:
        raise TermsRequiredError(AUTO_RENEW_REQUIRED_MESSAGE)
    terms, privacy = validate_versions(terms_version, privacy_version)
    if ip_hash is not None and (not isinstance(ip_hash, str) or not _IP_HASH_RE.fullmatch(ip_hash)):
        raise ValueError("ip_hash must be a 64-hex HMAC digest")
    binding = None if actor_binding_id is None else uuid.UUID(str(actor_binding_id))
    if stripe_checkout_session_id is not None and (
            not isinstance(stripe_checkout_session_id, str)
            or not _STRIPE_ID_RE.fullmatch(stripe_checkout_session_id)):
        raise ValueError("stripe_checkout_session_id is not a Stripe id")
    columns = _COLUMNS
    params = (kind, pid, binding, terms, privacy, context, auto_renew_accepted,
              stripe_checkout_session_id, ip_hash)
    extra_columns = conflict = ""
    if disclaimer is not None:
        if kind != "org" or context != "signup" or binding is None:
            raise ValueError("a disclaimer requires a bound org signer at signup")
        columns += ("disclaimer_version", "signed_name")
        extra_columns = ", disclaimer_version, signed_name, signed_at"
        params += (disclaimer.version, disclaimer.signed_name, disclaimer.signed_at)
        conflict = ("ON CONFLICT (principal_kind, principal_id, actor_binding_id, terms_version, "
                    "privacy_version, disclaimer_version) WHERE disclaimer_version IS NOT NULL "
                    "DO NOTHING ")
    sql = (
        "INSERT INTO studio_terms_acceptances (principal_kind, principal_id, "
        "actor_binding_id, terms_version, privacy_version, context, auto_renew_accepted, "
        f"stripe_checkout_session_id, ip_hash{extra_columns}) "
        f"VALUES ({', '.join(['%s'] * len(params))}) {conflict}RETURNING {', '.join(columns)}")
    row = _fetch_one(conn, sql, params)
    if row is None and disclaimer is not None:
        # A separate statement sees a concurrent winner after ON CONFLICT waits.
        row = _fetch_one(
            conn, f"SELECT {', '.join(columns)} FROM studio_terms_acceptances "
            "WHERE principal_kind = %s AND principal_id = %s AND actor_binding_id = %s "
            "AND terms_version = %s AND privacy_version = %s AND disclaimer_version = %s",
            (kind, pid, binding, terms, privacy, disclaimer.version))
    if row is None:
        raise RuntimeError("studio terms acceptance insert returned no row")
    record = {name: _pick(row, name, index) for index, name in enumerate(columns)}
    if disclaimer is not None:
        record["receipt"] = _receipt(record)
        del record["signed_name"], record["disclaimer_version"]
    record["acceptance_id"] = str(record["acceptance_id"])
    accepted_at = record["accepted_at"]
    record["accepted_at"] = (accepted_at.isoformat() if hasattr(accepted_at, "isoformat")
                             else str(accepted_at))
    return record


def _utc_iso(value: Any) -> str:
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc).isoformat()
    return str(value)


def latest_receipt(conn: Any, *, org_id: Any, actor_binding_id: Any) -> Optional[Dict[str, str]]:
    """Later checkout or Terms-only rows cannot hide the signer's current receipt."""
    terms, privacy = current_versions()
    columns = ("acceptance_id", "terms_version", "disclaimer_version", "signed_name", "accepted_at")
    row = _fetch_one(
        conn, f"SELECT {', '.join(columns)} FROM studio_terms_acceptances "
        "WHERE principal_kind = 'org' AND principal_id = %s AND actor_binding_id = %s "
        "AND terms_version = %s AND privacy_version = %s AND disclaimer_version IS NOT NULL "
        "ORDER BY accepted_at DESC, acceptance_id DESC LIMIT 1",
        (str(uuid.UUID(str(org_id))), uuid.UUID(str(actor_binding_id)), terms, privacy))
    if row is None:
        return None
    return _receipt({name: _pick(row, name, index) for index, name in enumerate(columns)})


def latest_acceptance(conn: Any, *, principal_kind: str, principal_id: str,
                      actor_binding_id: Any) -> Optional[Dict[str, str]]:
    """The newest acceptance by THIS binding for this principal, or None.

    One parameterised, LIMIT 1 read on the (principal_kind, principal_id,
    accepted_at DESC) index. Another binding's acceptance in the same org never
    answers for this one. Refuses (ValueError) malformed input before any SQL
    and never logs a value. ``accepted_at`` is an ISO-8601 UTC string."""
    kind, pid = _principal(principal_kind, principal_id)
    if actor_binding_id is None:
        raise ValueError("actor_binding_id is required")
    binding = uuid.UUID(str(actor_binding_id))
    row = _fetch_one(
        conn,
        "SELECT terms_version, privacy_version, accepted_at FROM studio_terms_acceptances "
        "WHERE principal_kind = %s AND principal_id = %s AND actor_binding_id = %s "
        "ORDER BY accepted_at DESC, acceptance_id DESC LIMIT 1",
        (kind, pid, binding))
    if row is None:
        return None
    return {"terms_version": str(_pick(row, "terms_version", 0)),
            "privacy_version": str(_pick(row, "privacy_version", 1)),
            "accepted_at": _utc_iso(_pick(row, "accepted_at", 2))}


def has_current_acceptance(conn: Any, *, principal_kind: str, principal_id: str) -> bool:
    """True when the principal accepted the CURRENT terms and privacy versions."""
    kind, pid = _principal(principal_kind, principal_id)
    terms, privacy = current_versions()
    row = _fetch_one(
        conn,
        "SELECT EXISTS (SELECT 1 FROM studio_terms_acceptances WHERE principal_kind = %s "
        "AND principal_id = %s AND terms_version = %s AND privacy_version = %s) AS accepted",
        (kind, pid, terms, privacy))
    return row is not None and bool(_pick(row, "accepted", 0))

"""New Studio guest trial (P4-S3a): money path and tenancy wall.

A signed-out visitor gets one $0.25 Leaf-paid credit, one Trial Service Org
project bound to the sample drawing, and one ``studio_direct`` conversation.
Everything here fails closed:

- Identity is the signed HttpOnly ``leaf_trial`` cookie
  (``<guest_id>.<exp_epoch>.<hmac_hex>``, HMAC-SHA256 over the domain-separated
  payload ``studio_trial:<guest_id>.<exp>``). A ``guest_uploads`` session token
  never verifies here and a trial cookie never verifies there.
- Tenancy is the single ``studio_guest_projects`` row the cookie maps to.
  Callers never pass a project, session, drawing, model, budget or credential.
- Money goes through ``platform/studio_credits.py`` only: one hold per turn,
  settled exactly once from the turn's measured ``total_cost_usd``, at zero
  when the turn provably never reached the harness, and at the full hold when
  the outcome is unknown. ``sweep_stale_holds`` is the crash backstop.
- The trial Anthropic key is read from the environment per turn, rides in
  memory to ``turn_runner.start_turn`` only, and is never logged, stored or
  returned. Raw client IPs are never stored or logged, only their HMAC.

Misconfiguration (a missing secret, org, key or a model outside
``TRIAL_MODELS``) raises
``TrialError`` with status 503 rather than serving a weaker trial.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import math
import os
import re
import secrets
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Callable, ContextManager, Dict, List, Optional, Tuple

import requests

from text_match import text_matches

LOG = logging.getLogger("leaf.studio_trial")

COOKIE_NAME = "leaf_trial"
COOKIE_TTL_S = 604800  # 7 days
COOKIE_SIGNING_DOMAIN = "studio_trial"
MAX_COOKIE_CHARS = 256
GUEST_ID_RE = re.compile(r"guest-[0-9a-f]{16}")
_SIG_RE = re.compile(r"[0-9a-f]{64}")
_EXP_RE = re.compile(r"[0-9]{1,12}")
_DRAWING_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
REQUEST_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")

TURNSTILE_URL = "https://challenges.cloudflare.com/turnstile/v0/siteverify"
TURNSTILE_TIMEOUT_S = 5.0
MAX_TURNSTILE_TOKEN_CHARS = 2048

START_COUNTER_TABLE = "studio_credit_counters"
START_NAMESPACE = "studio_trial_starts_ip"
PAYER = "leaf_trial"
PRINCIPAL_KIND = "guest"
TRIAL_PROJECT_NAME = "Free trial project"
TRIAL_POLICY = "studio_direct"
# Guests run on Sonnet- or Haiku-class models only (D7, D15: "keep it all
# haiku"); anything else fails closed. Every id is in turn_runner.ALLOWED_MODELS.
TRIAL_MODELS = frozenset({"claude-sonnet-5-5", "claude-sonnet-5",
                          "claude-haiku-5-5", "claude-haiku-4-5"})
USD_PLACES = Decimal("0.000001")
MAX_ENV_USD = Decimal("1000")

EXHAUSTED_MESSAGE = "Your free building is used up. Create an account to keep this project."
TURN_IN_PROGRESS_MESSAGE = "Wait for the current turn to finish before sending another message."
CAP_REACHED_MESSAGE = (
    "Free trial capacity is full for today. Try again tomorrow or create an account.")
# Without a real sandbox, guest turns run under a tier that cannot build or
# run authored tools. With e2b (or an explicit local opt-in) they get the free
# hosted tier, which can build but never deploy or solve.
GUEST_TIER_NO_AUTHORING = "restricted"
GUEST_TIER_AUTHORING = "hosted_free"


class TrialError(Exception):
    """An HTTP-mappable refusal. ``extra`` is merged into the response body."""

    def __init__(self, status_code: int, code: str, message: str, *,
                 retryable: bool = False, extra: Optional[Dict[str, Any]] = None) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.retryable = retryable
        self.extra = extra or {}

    def body(self) -> Dict[str, Any]:
        return {"code": self.code, "message": self.message,
                "retryable": self.retryable, **self.extra}


def _unavailable(reason: str) -> TrialError:
    # The reason names the missing setting, never its value.
    return TrialError(503, "trial_unavailable", f"free trial is unavailable: {reason}")


# --------------------------------------------------------------------------- #
# Configuration (read per call so tests and deploys can change it)
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class TrialConfig:
    credit_usd: Decimal
    min_turn_usd: Decimal
    global_daily_usd: Decimal
    ip_daily_usd: Decimal
    starts_per_ip_day: int
    model: str
    org_id: str
    sample_drawing_id: str


def _env_usd(name: str, default: str) -> Decimal:
    raw = (os.environ.get(name) or "").strip() or default
    try:
        value = Decimal(raw)
    except InvalidOperation:
        raise _unavailable(f"{name} is not a number") from None
    if (not value.is_finite() or value <= 0 or value > MAX_ENV_USD
            or value.quantize(USD_PLACES) != value):
        raise _unavailable(f"{name} must be a positive USD amount with at most six places")
    return value.quantize(USD_PLACES)


def load_config() -> TrialConfig:
    """The operator-approved D7 constants, env-overridable, validated or 503."""
    raw_org = (os.environ.get("LEAF_TRIAL_ORG_ID") or "").strip()
    if not raw_org:
        raise _unavailable("LEAF_TRIAL_ORG_ID is not set")
    try:
        org_id = str(uuid.UUID(raw_org))
    except ValueError:
        raise _unavailable("LEAF_TRIAL_ORG_ID is not a UUID") from None
    model = (os.environ.get("LEAF_TRIAL_MODEL") or "").strip() or "claude-sonnet-5-5"
    import turn_runner  # noqa: PLC0415 - lazy, keeps this module light to import

    if model not in TRIAL_MODELS or not turn_runner.is_allowed_model(model):
        raise _unavailable("LEAF_TRIAL_MODEL must be an allowlisted Sonnet or Haiku model")
    raw_starts = (os.environ.get("LEAF_TRIAL_STARTS_PER_IP_DAY") or "").strip() or "3"
    if not raw_starts.isdigit() or not 1 <= int(raw_starts) <= 1000:
        raise _unavailable("LEAF_TRIAL_STARTS_PER_IP_DAY must be an integer from 1 to 1000")
    drawing = (os.environ.get("LEAF_TRIAL_SAMPLE_DRAWING_ID") or "").strip() or "rooftop_demo"
    if not _DRAWING_ID_RE.fullmatch(drawing):
        raise _unavailable("LEAF_TRIAL_SAMPLE_DRAWING_ID is not a drawing id")
    return TrialConfig(
        credit_usd=_env_usd("LEAF_TRIAL_CREDIT_USD", "0.25"),
        min_turn_usd=_env_usd("LEAF_TRIAL_MIN_TURN_USD", "0.05"),
        global_daily_usd=_env_usd("LEAF_TRIAL_GLOBAL_DAILY_USD", "20.00"),
        ip_daily_usd=_env_usd("LEAF_TRIAL_IP_DAILY_USD", "0.50"),
        starts_per_ip_day=int(raw_starts),
        model=model,
        org_id=org_id,
        sample_drawing_id=drawing,
    )


def _required_secret(*names: str) -> str:
    for name in names:
        value = (os.environ.get(name) or "").strip()
        if value:
            return value
    raise _unavailable(f"{' or '.join(names)} is not set")


LOCAL_MINI = "local_mini"
GATEWAY = "gateway"
LOCAL_TURN_USD_DEFAULT = Decimal("0.05")
ROUTE_PUT_TIMEOUT_S = 10.0
_ROUTE_OK_TTL_S = 60.0
_route_ok_until: Dict[str, float] = {}
_gateway_route_ok_until: Dict[Tuple[str, str], float] = {}
_route_lock = threading.Lock()
_GATEWAY_MODEL_RE = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}/[a-z0-9][a-z0-9._:-]{0,63}")
_GATEWAY_MODEL_MAX_CHARS = 128


def trial_provider() -> str:
    """LEAF_TRIAL_PROVIDER: "" (Leaf-paid Claude key, default), "local_mini"
    (the Mac mini model through the harness model route) or "gateway" (Claude
    through the harness's OpenRouter gateway preset, metered per turn).
    Anything else is a 503, never a silent fallback to the paid key."""
    raw = (os.environ.get("LEAF_TRIAL_PROVIDER") or "").strip().lower()
    if raw in ("", "claude"):
        return ""
    if raw == LOCAL_MINI:
        return LOCAL_MINI
    if raw == GATEWAY:
        return GATEWAY
    raise _unavailable("LEAF_TRIAL_PROVIDER must be empty, local_mini or gateway")


def trial_gateway_model() -> str:
    """LEAF_TRIAL_GATEWAY_MODEL: the server-owned OpenRouter model id for the
    gateway provider (the client never supplies it). Fails closed (503) when
    unset or not shaped like an OpenRouter id."""
    model = (os.environ.get("LEAF_TRIAL_GATEWAY_MODEL") or "").strip()
    if not model:
        raise _unavailable("LEAF_TRIAL_GATEWAY_MODEL is not set")
    if len(model) > _GATEWAY_MODEL_MAX_CHARS or not _GATEWAY_MODEL_RE.fullmatch(model):
        raise _unavailable("LEAF_TRIAL_GATEWAY_MODEL is not an OpenRouter model id")
    return model


def local_turn_usd() -> Decimal:
    """Flat charge per completed local-model turn (the local model reports no cost)."""
    return _env_usd("LEAF_TRIAL_LOCAL_TURN_USD", str(LOCAL_TURN_USD_DEFAULT))


def ensure_local_route(org_id: str) -> None:
    """PUT the fixed local_mini preset for the Trial Service Org on the harness
    (server-owned preset; the client never supplies a URL, model or key). Cached
    briefly per org. 503, uncharged, when the harness cannot honour it."""
    now = time.monotonic()
    with _route_lock:
        if _route_ok_until.get(org_id, 0.0) > now:
            return
    base = (os.environ.get("LEAF_AUTHOR_HARNESS_URL") or "").rstrip("/")
    if not base:
        raise _unavailable("LEAF_AUTHOR_HARNESS_URL is not set")
    import broker_client  # noqa: PLC0415
    import urllib.parse  # noqa: PLC0415

    url = f"{base}/model-route/{urllib.parse.quote(str(org_id), safe='')}"
    try:
        r = requests.put(url, json={"choice": LOCAL_MINI},
                         headers=broker_client.harness_headers(), timeout=ROUTE_PUT_TIMEOUT_S)
        ok = r.status_code == 200 and r.json().get("choice") == LOCAL_MINI
    except (requests.RequestException, ValueError, AttributeError):
        ok = False
    if not ok:
        raise TrialError(503, "trial_unavailable",
                         "the free trial model is unavailable; try again", retryable=True)
    with _route_lock:
        _route_ok_until[org_id] = now + _ROUTE_OK_TTL_S


def ensure_gateway_route(org_id: str, model: str) -> None:
    """PUT the fixed OpenRouter gateway preset with the server-owned model for the
    Trial Service Org on the harness (the client never supplies a URL, model or
    key; the per-tenant OpenRouter key lives in the harness). Cached briefly per
    (org, model). 503, uncharged, when the harness cannot honour it."""
    cache_key = (org_id, model)
    now = time.monotonic()
    with _route_lock:
        if _gateway_route_ok_until.get(cache_key, 0.0) > now:
            return
    base = (os.environ.get("LEAF_AUTHOR_HARNESS_URL") or "").rstrip("/")
    if not base:
        raise _unavailable("LEAF_AUTHOR_HARNESS_URL is not set")
    import broker_client  # noqa: PLC0415
    import urllib.parse  # noqa: PLC0415

    url = f"{base}/model-route/{urllib.parse.quote(str(org_id), safe='')}"
    try:
        # The harness reads a flat body: ``choice`` must be a string (server.ts).
        r = requests.put(url, json={"choice": GATEWAY, "preset": "openrouter", "model": model},
                         headers=broker_client.harness_headers(), timeout=ROUTE_PUT_TIMEOUT_S)
        ok = r.status_code == 200 and r.json().get("choice") == GATEWAY
    except (requests.RequestException, ValueError, AttributeError):
        ok = False
    if not ok:
        raise TrialError(503, "trial_unavailable",
                         "the free trial model is unavailable; try again", retryable=True)
    with _route_lock:
        _gateway_route_ok_until[cache_key] = now + _ROUTE_OK_TTL_S


def trial_api_key() -> str:
    """The Leaf-paid trial key. In memory only; never logged or returned."""
    return _required_secret("LEAF_TRIAL_ANTHROPIC_API_KEY")


def guest_authoring_allowed() -> bool:
    """Authored execution stays blocked for guests without a real sandbox.

    Tools run in the harness and broker, not in this app container, so the app
    may attest the harness sandbox with LEAF_TRIAL_AUTHORING_SANDBOX=e2b.
    Off on the gateway provider: its author policy does not cover the trial model,
    so a guest build would fail mid-turn."""
    try:
        if trial_provider() == GATEWAY:
            return False
    except TrialError:
        return False   # a misconfigured provider never widens the tier
    for name in ("LEAF_TOOL_SANDBOX_PROVIDER", "LEAF_TRIAL_AUTHORING_SANDBOX"):
        if (os.environ.get(name) or "").strip().lower() == "e2b":
            return True
    return (os.environ.get("LEAF_TRIAL_ALLOW_LOCAL_AUTHORING") or "").strip() == "1"


# --------------------------------------------------------------------------- #
# Signed guest cookie (guest_uploads HMAC pattern, domain-separated)
# --------------------------------------------------------------------------- #
def _cookie_secret() -> str:
    return _required_secret("LEAF_TRIAL_COOKIE_SECRET", "LEAF_GUEST_SECRET")


def _cookie_sig(guest_id: str, exp: int, secret: str) -> str:
    payload = f"{COOKIE_SIGNING_DOMAIN}:{guest_id}.{exp}"
    return hmac.new(secret.encode("utf-8"), payload.encode("utf-8"),
                    hashlib.sha256).hexdigest()


def new_guest_id() -> str:
    return "guest-" + secrets.token_hex(8)


def sign_cookie(guest_id: str, expires_epoch: int) -> str:
    """``<guest_id>.<exp_epoch>.<hmac_hex>``; 503 when no secret is set."""
    if not GUEST_ID_RE.fullmatch(guest_id):
        raise ValueError("guest_id must match guest-<16 hex>")
    exp = int(expires_epoch)
    return f"{guest_id}.{exp}.{_cookie_sig(guest_id, exp, _cookie_secret())}"


def verify_cookie(token: Any, *, now: Optional[float] = None) -> Optional[str]:
    """Constant-time verify -> guest_id, or None on any defect (malformed,
    expired, tampered, non-guest id). Raises 503 only when no secret is set."""
    secret = _cookie_secret()
    if not isinstance(token, str) or not 1 <= len(token) <= MAX_COOKIE_CHARS:
        return None
    parts = token.rsplit(".", 2)
    if len(parts) != 3:
        return None
    guest_id, exp_raw, sig = parts
    if (not GUEST_ID_RE.fullmatch(guest_id) or not _EXP_RE.fullmatch(exp_raw)
            or not _SIG_RE.fullmatch(sig)):
        return None
    exp = int(exp_raw)
    if not text_matches(sig, _cookie_sig(guest_id, exp, secret)):
        return None
    if (time.time() if now is None else now) >= exp:
        return None
    return guest_id


def cookie_header(token: str, *, secure: bool) -> str:
    """The exact Set-Cookie value (Starlette would lower-case SameSite)."""
    value = (f"{COOKIE_NAME}={token}; Max-Age={COOKIE_TTL_S}; Path=/; "
             f"HttpOnly; SameSite=Lax")
    return value + "; Secure" if secure else value


# --------------------------------------------------------------------------- #
# Client IP (never stored) and its HMAC (stored)
# --------------------------------------------------------------------------- #
def client_ip(request: Any) -> str:
    """Cap key; mirrors routers/demand.py:_client_ip exactly. Behind the
    trusted proxy (LEAF_TRUST_FORWARDED_FOR=1) take the RIGHTMOST
    X-Forwarded-For entry: the ALB APPENDS the address it observed, so the
    last entry is proxy-attested while earlier entries are client-supplied
    and forgeable (rotating them must not dodge the per-IP caps). Without the
    flag, the socket peer is the truth. Never routers/uploads.py's rule,
    which trusts the forgeable FIRST entry."""
    if os.environ.get("LEAF_TRUST_FORWARDED_FOR") == "1":
        forwarded = request.headers.get("x-forwarded-for", "")
        if forwarded.strip():
            return forwarded.split(",")[-1].strip()
    return request.client.host if request.client else "unknown"


def ip_hash(ip: str) -> str:
    """HMAC-SHA256 hex of the client IP (64 chars); 503 when no key is set."""
    secret = _required_secret("LEAF_GUEST_CAP_HMAC_SECRET", "LEAF_TRIAL_COOKIE_SECRET")
    return hmac.new(secret.encode("utf-8"), str(ip or "unknown").encode("utf-8"),
                    hashlib.sha256).hexdigest()


# --------------------------------------------------------------------------- #
# Turnstile
# --------------------------------------------------------------------------- #
def verify_turnstile(token: str, remote_ip: Optional[str]) -> bool:
    """Cloudflare siteverify. 503 without a secret or on a transport failure;
    False unless the answer is exactly ``success: true``."""
    secret = _required_secret("LEAF_TURNSTILE_SECRET_KEY")
    data = {"secret": secret, "response": token}
    if remote_ip:
        data["remoteip"] = remote_ip
    try:
        response = requests.post(TURNSTILE_URL, data=data, timeout=TURNSTILE_TIMEOUT_S)
        body = response.json()
    except (requests.RequestException, ValueError):
        raise TrialError(503, "turnstile_unavailable",
                         "could not verify the challenge; try again", retryable=True) from None
    return isinstance(body, dict) and body.get("success") is True


# --------------------------------------------------------------------------- #
# Ledger (PostgreSQL, through studio_credits) and workspace records
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class Binding:
    """The one workspace a trial cookie can reach."""

    guest_id: str
    project_id: str
    drawing_id: str
    session_id: str


@dataclass(frozen=True)
class Workspace:
    project_id: str
    name: str
    drawing_id: str
    session_id: str


@dataclass(frozen=True)
class CreditState:
    granted_usd: Decimal
    settled_usd: Decimal
    open_hold_usd: Decimal
    min_turn_usd: Decimal

    @property
    def remaining_usd(self) -> Decimal:
        value = self.granted_usd - self.settled_usd - self.open_hold_usd
        return value if value > 0 else Decimal("0")

    @property
    def exhausted(self) -> bool:
        return self.granted_usd - self.settled_usd < self.min_turn_usd

    def to_dict(self) -> Dict[str, Any]:
        return {
            "granted_usd": usd(self.granted_usd),
            "settled_usd": usd(self.settled_usd),
            "remaining_usd": usd(self.remaining_usd),
            "open_hold_usd": usd(self.open_hold_usd),
            "exhausted": self.exhausted,
        }


def usd(value: Decimal) -> str:
    """Fixed six-place USD string, e.g. ``"0.250000"``; never a float."""
    return f"{Decimal(value).quantize(USD_PLACES):f}"


def _credits():
    import platform_link  # noqa: PLC0415 - collision-safe package alias

    platform_link.platform_db()
    from leaf_platform import studio_credits  # noqa: PLC0415

    return studio_credits


def _legal():
    import platform_link  # noqa: PLC0415 - collision-safe package alias

    platform_link.platform_db()
    from leaf_platform import studio_legal  # noqa: PLC0415

    return studio_legal


TERMS_REQUIRED_MESSAGE = (
    "You must accept the Terms of Service and Privacy Policy to start a trial.")


def _terms_required() -> TrialError:
    return TrialError(409, "terms_required", TERMS_REQUIRED_MESSAGE,
                      extra={"detail": TERMS_REQUIRED_MESSAGE})


@dataclass(frozen=True)
class TermsAcceptance:
    """The validated CURRENT policy versions a new guest accepted."""

    terms_version: str
    privacy_version: str


def require_trial_terms(terms_accepted: Any, terms_version: Optional[str],
                        privacy_version: Optional[str]) -> TermsAcceptance:
    """Fail closed (409 terms_required) unless ``terms_accepted is True`` and
    every supplied version is current; a malformed version setting is 503."""
    legal = _legal()
    if terms_accepted is not True:
        raise _terms_required()
    try:
        terms, privacy = legal.validate_versions(terms_version, privacy_version)
    except legal.TermsRequiredError:
        raise _terms_required() from None
    except legal.LegalConfigError:
        raise _unavailable("the Terms of Service version is misconfigured") from None
    return TermsAcceptance(terms, privacy)


def _utc_day() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


class PostgresTrialLedger:
    """Guest rows, the start cap and credit through ``studio_credits``.

    ``connect`` returns a context manager yielding an IDLE psycopg connection
    (``studio_credits`` owns its transactions). Default: the platform pool.
    """

    def __init__(self, connect: Optional[Callable[[], ContextManager[Any]]] = None) -> None:
        self._connect = connect

    def _conn(self) -> ContextManager[Any]:
        if self._connect is not None:
            return self._connect()
        import platform_link  # noqa: PLC0415

        return platform_link.platform_db().get_pool().connection()

    def consume_start(self, ip_digest: str, limit: int) -> Optional[str]:
        """Charge one start to today's per-IP counter -> its key, or None at the cap."""
        _credits()  # registers the leaf_platform package alias first
        from leaf_platform.counters import SharedCounterStore  # noqa: PLC0415

        key = f"{_utc_day()}:{ip_digest}"
        with self._conn() as conn:
            with conn.transaction():
                result = SharedCounterStore(START_COUNTER_TABLE).consume_in_transaction(
                    conn, namespace=START_NAMESPACE, key=key, amount=1, limit=limit)
        return key if result.accepted else None

    def refund_start(self, key: str) -> None:
        with self._conn() as conn:
            with conn.transaction():
                conn.execute(
                    f"UPDATE {START_COUNTER_TABLE} SET value = value - 1, updated_at = NOW() "
                    "WHERE namespace = %s AND counter_key = %s AND value >= 1",
                    (START_NAMESPACE, key))

    def create_guest(self, guest_id: str, ip_digest: str, ttl_s: int,
                     granted_usd: Decimal, *,
                     terms: Optional["TermsAcceptance"] = None) -> None:
        """Insert the guest and, in the SAME transaction, its ``trial_start``
        terms acceptance (``start_trial`` always passes ``terms``), then grant
        the credit account."""
        credits = _credits()
        legal = _legal() if terms is not None else None
        with self._conn() as conn:
            with conn.transaction():
                conn.execute(
                    "INSERT INTO studio_guests (guest_id, ip_hash, expires_at) "
                    "VALUES (%s, %s, now() + make_interval(secs => %s::double precision))",
                    (guest_id, ip_digest, ttl_s))
                if legal is not None and terms is not None:
                    legal.record_acceptance(
                        conn, principal_kind=PRINCIPAL_KIND, principal_id=guest_id,
                        context="trial_start", terms_version=terms.terms_version,
                        privacy_version=terms.privacy_version, auto_renew_accepted=False,
                        ip_hash=ip_digest)
            credits.ensure_account(conn, credits.Principal(PRINCIPAL_KIND, guest_id),
                                   granted_usd=granted_usd)

    def bind_workspace(self, guest_id: str, workspace: Workspace) -> None:
        with self._conn() as conn:
            with conn.transaction():
                conn.execute(
                    "INSERT INTO studio_guest_projects "
                    "(guest_id, project_id, drawing_id, session_id) VALUES (%s, %s, %s, %s)",
                    (guest_id, workspace.project_id, workspace.drawing_id,
                     workspace.session_id))

    def lookup(self, guest_id: str) -> Optional[Binding]:
        """The active, unclaimed, unexpired guest's workspace, else None."""
        with self._conn() as conn:
            with conn.transaction():
                row = conn.execute(
                    "SELECT p.guest_id, p.project_id, p.drawing_id, p.session_id "
                    "FROM studio_guests g JOIN studio_guest_projects p ON p.guest_id = g.guest_id "
                    "WHERE g.guest_id = %s AND g.claimed_by_org_id IS NULL "
                    "AND g.claimed_at IS NULL AND g.expires_at > now()",
                    (guest_id,)).fetchone()
        if row is None:
            return None
        get = (lambda k, i: row[k]) if isinstance(row, dict) else (lambda k, i: row[i])
        return Binding(str(get("guest_id", 0)), str(get("project_id", 1)),
                       str(get("drawing_id", 2)), str(get("session_id", 3)))

    def credit(self, guest_id: str, min_turn_usd: Decimal) -> CreditState:
        with self._conn() as conn:
            with conn.transaction():
                account = conn.execute(
                    "SELECT granted_usd, settled_usd FROM studio_credit_accounts "
                    "WHERE principal_kind = %s AND principal_id = %s",
                    (PRINCIPAL_KIND, guest_id)).fetchone()
                held = conn.execute(
                    "SELECT COALESCE(SUM(amount_usd), 0) AS held FROM studio_credit_holds "
                    "WHERE principal_kind = %s AND principal_id = %s AND settled_at IS NULL",
                    (PRINCIPAL_KIND, guest_id)).fetchone()
        if account is None:
            zero = Decimal("0")
            return CreditState(zero, zero, zero, min_turn_usd)
        pick = (lambda r, k, i: r[k]) if isinstance(account, dict) else (lambda r, k, i: r[i])
        return CreditState(Decimal(pick(account, "granted_usd", 0)),
                           Decimal(pick(account, "settled_usd", 1)),
                           Decimal(pick(held, "held", 0)), min_turn_usd)

    def reserve(self, guest_id: str, *, turn_ref: str,
                daily_caps: List[Tuple[str, Decimal]], min_usd: Decimal) -> Any:
        credits = _credits()
        with self._conn() as conn:
            return credits.reserve(conn, credits.Principal(PRINCIPAL_KIND, guest_id),
                                   turn_ref=turn_ref, daily_caps=daily_caps,
                                   min_usd=min_usd, payer=PAYER)

    def settle(self, hold_id: Any, usage_usd: Optional[Decimal]) -> Any:
        credits = _credits()
        with self._conn() as conn:
            return credits.settle(conn, hold_id, usage_usd=usage_usd)

    def sweep(self, older_than_s: int) -> List[Any]:
        credits = _credits()
        with self._conn() as conn:
            return credits.sweep(conn, older_than_s)

    def claim(self, cfg: TrialConfig, guest_id: str, *, org_id: str,
              binding_id: Optional[str], project_name: Optional[str]) -> "ClaimResult":
        """One transaction: lock the guest, then either replay its recorded
        claim (same org), refuse it (another org), or copy its workspace into
        ``org_id`` and mark it claimed. Raises ``TrialError``."""
        from psycopg.rows import dict_row  # noqa: PLC0415

        with self._conn() as conn:
            with conn.transaction():
                with conn.cursor(row_factory=dict_row) as cur:
                    guest = cur.execute(
                        "SELECT guest_id, expires_at, claimed_by_org_id, claimed_at, "
                        "claimed_project_id, claimed_versions_copied, "
                        "(expires_at <= now()) AS expired "
                        "FROM studio_guests WHERE guest_id = %s FOR UPDATE",
                        (guest_id,)).fetchone()
                    if guest is None:
                        raise _session_required()
                    row = cur.execute(
                        "SELECT guest_id, project_id, drawing_id, session_id "
                        "FROM studio_guest_projects WHERE guest_id = %s FOR UPDATE",
                        (guest_id,)).fetchone()
                    if row is None:
                        raise _session_required()
                    binding = Binding(str(row["guest_id"]), str(row["project_id"]),
                                      str(row["drawing_id"]), str(row["session_id"]))
                    if (guest["claimed_by_org_id"] is not None
                            or guest["claimed_at"] is not None):
                        if str(guest["claimed_by_org_id"]) != str(org_id):
                            raise _already_claimed()
                        claimed_project = guest["claimed_project_id"]
                        name = TRIAL_PROJECT_NAME
                        if claimed_project is not None:
                            found = cur.execute(
                                "SELECT name FROM projects WHERE org_id = %s "
                                "AND project_id = %s AND deleted_at IS NULL",
                                (org_id, claimed_project)).fetchone()
                            if found is not None:
                                name = str(found["name"])
                        return ClaimResult(
                            guest_id, True,
                            str(claimed_project) if claimed_project is not None else None,
                            name,
                            claimed_drawing_id(claimed_project, guest_id)
                            if claimed_project is not None else binding.drawing_id,
                            int(guest["claimed_versions_copied"] or 0))
                    if guest["expired"]:
                        raise _session_required()
                    project_id, name, copied, drawing_id = copy_trial_workspace_to_org(
                        cur, cfg, binding, org_id=org_id, binding_id=binding_id,
                        project_name=project_name)
                    cur.execute(
                        "UPDATE studio_guests SET claimed_by_org_id = %s, claimed_at = now(), "
                        "claimed_project_id = %s, claimed_versions_copied = %s "
                        "WHERE guest_id = %s AND claimed_at IS NULL",
                        (org_id, project_id, copied, guest_id))
                    if cur.rowcount != 1:
                        raise TrialError(409, "trial_claim_conflict",
                                         "the trial changed during the claim; try again",
                                         retryable=True)
        return ClaimResult(guest_id, False, project_id, name, drawing_id, copied)

    def close_open_hold(self, guest_id: str) -> int:
        """Settle every open guest hold at the full hold through
        ``studio_credits.settle`` (idempotent with ``on_terminal``). -> count."""
        credits = _credits()
        with self._conn() as conn:
            with conn.transaction():
                rows = conn.execute(
                    "SELECT hold_id FROM studio_credit_holds WHERE principal_kind = %s "
                    "AND principal_id = %s AND settled_at IS NULL ORDER BY hold_id",
                    (PRINCIPAL_KIND, guest_id)).fetchall()
            hold_ids = [row["hold_id"] if isinstance(row, dict) else row[0] for row in rows]
            for hold_id in hold_ids:
                credits.settle(conn, hold_id, usage_usd=None)
        return len(hold_ids)


# --------------------------------------------------------------------------- #
# Claim on sign-up (P4-S4a): the trial workspace moves into the user's org
# --------------------------------------------------------------------------- #
CLAIM_CREATED_BY = "trial_claim"
CLAIM_DRAWING_NAME = "Primary drawing"
CHANGE_SET_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,128}")
MAX_CLAIM_TOOLS = 500  # bound on the plugin versions one claim copies
ALREADY_CLAIMED_MESSAGE = "This trial project has already been claimed by another account."
# Columns cloned verbatim into the user's tenant. Authority (session/turn),
# approver, plan confirmation and lease/stage-runtime columns are never copied.
_CLONED_CHANGE_SET_COLUMNS = (
    "state", "version", "base_commit", "staged_commit", "catalog_digest",
    "desired_platform_release", "workspace_contract_digest",
    "change_kind", "target_tool_name", "tool_target", "compile_summary_json",
    "request_description",
)


def _session_required() -> TrialError:
    return TrialError(401, "trial_session_required", "start a free trial first")


def _already_claimed() -> TrialError:
    # Never names the owning org or project.
    return TrialError(409, "trial_already_claimed", ALREADY_CLAIMED_MESSAGE)


@dataclass(frozen=True)
class ClaimResult:
    guest_id: str
    already_claimed: bool
    project_id: Optional[str]
    name: str
    drawing_id: str
    versions_copied: int

    def to_dict(self) -> Dict[str, Any]:
        return {
            "guest_id": self.guest_id,
            "claimed": True,
            "already_claimed": self.already_claimed,
            "project": {"project_id": self.project_id, "name": self.name,
                        "drawing_id": self.drawing_id},
            "versions_copied": self.versions_copied,
        }


def claim_change_set_id(guest_id: str, old_change_set_id: str) -> str:
    """Deterministic fresh id for a cloned change set (fits ^[A-Za-z0-9_-]{1,128}$)."""
    digest = hashlib.sha256(old_change_set_id.encode("utf-8")).hexdigest()[:16]
    return f"claim-{guest_id}-{digest}"


def _json_obj(value: Any) -> Dict[str, Any]:
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except ValueError:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def _claim_project_names(base: str, guest_id: str) -> List[str]:
    suffix = guest_id.split("-", 1)[-1]
    return [base, f"{base} ({guest_id[-4:]})", f"{base} ({suffix})"]


def copy_trial_workspace_to_org(cur: Any, cfg: TrialConfig, binding: Binding, *,
                                org_id: str, binding_id: Optional[str],
                                project_name: Optional[str]) -> Tuple[str, str, int, str]:
    """Inside the caller's claim transaction (dict-row cursor): create the
    user's project with its own published copy of the sample drawing and copy
    the trial project's live plugin versions and the change sets they reference. Never reads or copies
    the conversation (``app_sessions`` / ``app_session_events``) and never
    mutates a Trial Service Org row. -> (project_id, name, versions_copied, drawing_id)."""
    import platform_link  # noqa: PLC0415
    from psycopg.types.json import Jsonb  # noqa: PLC0415

    store = platform_link.platform_store()
    trial_org = str(uuid.UUID(cfg.org_id))
    target_org = uuid.UUID(str(org_id))
    base = (project_name or "").strip() or TRIAL_PROJECT_NAME

    new_project_id = uuid.uuid4()
    name: Optional[str] = None
    for candidate in _claim_project_names(base, binding.guest_id):
        inserted = cur.execute(
            "INSERT INTO projects (project_id, org_id, name) VALUES (%s, %s, %s) "
            "ON CONFLICT (org_id, (lower(btrim(name)))) "
            "WHERE status = 'active' AND deleted_at IS NULL DO NOTHING RETURNING project_id",
            (new_project_id, target_org, candidate)).fetchone()
        if inserted is not None:
            name = candidate
            break
    if name is None:
        raise TrialError(409, "trial_project_name_taken",
                         "choose a different project name and try again")
    cur.execute(
        "INSERT INTO project_authority_modes (org_id, project_id, authority_mode, selected_by) "
        "VALUES (%s, %s, 'postgres_canonical', 'server')",
        (target_org, new_project_id))
    if binding_id is not None:
        try:
            store._grant_creator_project_membership(
                cur, target_org, new_project_id, uuid.UUID(str(binding_id)))
        except PermissionError:
            raise TrialError(403, "trial_claim_forbidden",
                             "your account cannot create projects in this workspace") from None

    drawing_id = publish_claimed_drawing(cur, binding, org_id=target_org,
                                         project_id=new_project_id, binding_id=binding_id)

    trial_project = uuid.UUID(binding.project_id)
    tools = cur.execute(
        "SELECT tool_id, name, version, manifest, source_ref, provenance FROM built_tools "
        "WHERE org_id = %s AND project_id = %s AND deleted_at IS NULL "
        "ORDER BY created_at ASC, tool_id ASC LIMIT %s",
        (trial_org, trial_project, MAX_CLAIM_TOOLS + 1)).fetchall()
    if len(tools) > MAX_CLAIM_TOOLS:
        raise TrialError(409, "trial_claim_too_large",
                         "this trial project has too many plugin versions to keep")
    active = cur.execute(
        "SELECT active_built_tool_id FROM projects WHERE org_id = %s AND project_id = %s",
        (trial_org, trial_project)).fetchone()
    active_tool = active["active_built_tool_id"] if active is not None else None

    referenced: List[str] = []
    for tool in tools:
        for candidate in (tool["source_ref"], _json_obj(tool["manifest"]).get("change_set_id")):
            if (isinstance(candidate, str) and CHANGE_SET_ID_RE.fullmatch(candidate)
                    and candidate not in referenced):
                referenced.append(candidate)
    remap: Dict[str, str] = {}
    columns = ", ".join(_CLONED_CHANGE_SET_COLUMNS)
    for old_csid in referenced:
        source = cur.execute(
            f"SELECT {columns} FROM customization_change_sets "
            "WHERE tenant_id = %s AND change_set_id = %s",
            (trial_org, old_csid)).fetchone()
        if source is None:
            continue
        new_csid = claim_change_set_id(binding.guest_id, old_csid)
        placeholders = ", ".join(["%s"] * len(_CLONED_CHANGE_SET_COLUMNS))
        cur.execute(
            "INSERT INTO customization_change_sets "
            f"(change_set_id, tenant_id, idempotency_key, author_subject, approver_subject, "
            f"authority_session_id, authority_turn_id, {columns}) "
            f"VALUES (%s, %s, %s, %s, NULL, NULL, NULL, {placeholders})",
            (new_csid, str(target_org), f"trial_claim:{binding.guest_id}:{old_csid}",
             f"trial_claim:{binding.guest_id}",
             *[source[column] for column in _CLONED_CHANGE_SET_COLUMNS]))
        remap[old_csid] = new_csid

    new_active = None
    for tool in tools:
        manifest = dict(_json_obj(tool["manifest"]))
        if isinstance(manifest.get("change_set_id"), str) and manifest["change_set_id"] in remap:
            manifest["change_set_id"] = remap[manifest["change_set_id"]]
        source_ref = tool["source_ref"]
        if isinstance(source_ref, str) and source_ref in remap:
            source_ref = remap[source_ref]
        old_prov = _json_obj(tool["provenance"])
        # Scrubbed: never the trial session_id or turn_id.
        provenance = {"claimed_from_trial": True,
                      "published": bool(old_prov.get("published", False))}
        new_tool_id = uuid.uuid4()
        cur.execute(
            "INSERT INTO built_tools "
            "(tool_id, project_id, org_id, name, version, manifest, source_ref, provenance) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
            (new_tool_id, new_project_id, target_org, tool["name"], tool["version"],
             Jsonb(manifest), source_ref, Jsonb(provenance)))
        if active_tool is not None and str(tool["tool_id"]) == str(active_tool):
            new_active = new_tool_id
    if new_active is not None:
        cur.execute(
            "UPDATE projects SET active_built_tool_id = %s, updated_at = NOW() "
            "WHERE org_id = %s AND project_id = %s",
            (new_active, target_org, new_project_id))
    return str(new_project_id), name, len(tools), drawing_id


def claimed_drawing_id(project_id: Any, guest_id: str) -> str:
    """Deterministic drawing artifact UUID of a claimed project (a replay
    recomputes it from the recorded project id)."""
    return str(uuid.uuid5(uuid.UUID(str(project_id)), "trial-claim-drawing:" + guest_id))


_SAMPLE_BLOBS_LOCK = threading.Lock()
_SAMPLE_BLOBS: Optional[Tuple[bytes, bytes]] = None  # (source, canonical intake); read once


def _sample_blobs(sample_drawing_id: str) -> Tuple[bytes, bytes]:
    """The curated sample's source bytes and canonical intake JSON: the same
    files the guest's sample drawing is served from. Fails closed on any
    other sample id (only the curated demo has bundled bytes)."""
    import drawing_identity  # noqa: PLC0415
    import write_loop  # noqa: PLC0415

    global _SAMPLE_BLOBS
    if drawing_identity.curated_identity(sample_drawing_id) is None:
        raise ValueError("trial sample drawing has no bundled source")
    with _SAMPLE_BLOBS_LOCK:
        if _SAMPLE_BLOBS is None:
            source = write_loop.DEMO_DWG_PATH.read_bytes()
            intake = json.loads(write_loop.CACHED_INTAKE_PATH.read_text(encoding="utf-8"))
            if not source or not isinstance(intake, dict):
                raise ValueError("trial sample drawing bytes are invalid")
            _SAMPLE_BLOBS = (source, json.dumps(intake, sort_keys=True, separators=(",", ":"),
                                                allow_nan=False).encode("utf-8"))
        return _SAMPLE_BLOBS


def claim_blob_backend(org_id: str) -> Any:
    """Seam: the tenant's credential-free upload backend (tests replace it)."""
    import write_loop  # noqa: PLC0415

    return write_loop.upload_backend_for_tenant(str(org_id))


def publish_claimed_drawing(cur: Any, binding: Binding, *, org_id: uuid.UUID,
                            project_id: uuid.UUID, binding_id: Optional[str]) -> str:
    """Inside the claim transaction: publish the user's first project drawing
    through the canonical initial-publication rail (the same proof shape as
    ``project_graph_store.publish_initial_version``): the sample's source and
    intake are stored content-addressed under the new project BEFORE the
    artifact and version rows exist, and the version carries ``oss_object``
    and ``intake_ref``, so UUID project drawing routes can read it. -> the new
    drawing artifact UUID."""
    actor = (uuid.UUID(str(binding_id)) if binding_id is not None
             else uuid.uuid5(org_id, "trial-claim-actor:" + binding.guest_id))
    drawing_id, _version_id = publish_sample_drawing(
        cur, sample_drawing_id=binding.drawing_id, org_id=org_id, project_id=project_id,
        actor_binding_id=actor,
        drawing_id=uuid.UUID(claimed_drawing_id(project_id, binding.guest_id)),
        request_id=uuid.uuid5(project_id, "trial-claim-request:" + binding.guest_id),
        created_by=CLAIM_CREATED_BY,
        extra_proof={"claimed_from": {"kind": "trial_sample", "drawing_id": binding.drawing_id}})
    return drawing_id


def publish_sample_drawing(cur: Any, *, sample_drawing_id: str, org_id: uuid.UUID,
                           project_id: uuid.UUID, actor_binding_id: uuid.UUID,
                           drawing_id: uuid.UUID, request_id: uuid.UUID, created_by: str,
                           extra_proof: Optional[Dict[str, Any]] = None) -> Tuple[str, str]:
    """Inside the caller's transaction: store the curated sample's source and
    intake content-addressed under ``project_id`` (before any row exists), then
    insert its drawing artifact and seq=1 version with the canonical
    initial-publication proof. -> (drawing artifact UUID, version UUID)."""
    from leaf_platform import project_graph_store as graph  # noqa: PLC0415
    from psycopg.types.json import Jsonb  # noqa: PLC0415

    source, intake = _sample_blobs(sample_drawing_id)
    source_sha = hashlib.sha256(source).hexdigest()
    intake_sha = hashlib.sha256(intake).hexdigest()
    parameters = json.dumps({"kind": "trial_sample", "sample_drawing_id": sample_drawing_id},
                            sort_keys=True, separators=(",", ":")).encode("utf-8")
    source_key = graph.publication_source_key(org_id, project_id, drawing_id, source_sha)
    intake_key = graph.publication_intake_key(org_id, project_id, drawing_id, intake_sha)
    backend = claim_blob_backend(str(org_id))
    backend.put_if_absent_or_verify(source_key, source)
    backend.put_if_absent_or_verify(intake_key, intake)
    proof = {"schema": graph.INITIAL_PUBLICATION_SCHEMA, "organization_id": str(org_id),
             "project_id": str(project_id), "drawing_id": str(drawing_id),
             "parent_version_id": None, "request_id": str(request_id),
             "actor_binding_id": str(actor_binding_id),
             "parameters_sha256": hashlib.sha256(parameters).hexdigest(),
             "source": {"ref": source_key, "sha256": source_sha},
             "intake": {"ref": intake_key, "sha256": intake_sha}, "base_object_ref": source_key,
             **(extra_proof or {})}
    version_id = uuid.uuid4()
    cur.execute(
        "INSERT INTO drawing_artifacts (drawing_id, project_id, org_id, name) "
        "VALUES (%s, %s, %s, %s)",
        (drawing_id, project_id, org_id, CLAIM_DRAWING_NAME))
    cur.execute(
        "INSERT INTO drawing_versions (version_id, drawing_id, project_id, org_id, seq, "
        "oss_object, intake_ref, created_by, provenance, idempotency_key, import_fingerprint) "
        "VALUES (%s, %s, %s, %s, 1, %s, %s, %s, %s, %s, %s)",
        (version_id, drawing_id, project_id, org_id, source_key, intake_key,
         created_by, Jsonb(proof), "sip-r2:" + str(request_id),
         graph._publication_fingerprint(proof)))
    return str(drawing_id), str(version_id)


def ensure_claimed_drawing(org_id: str, drawing_id: str) -> None:
    """Best effort after commit: bootstrap the curated sample drawing in the
    user's tenant so the project's drawing routes work immediately."""
    import deps  # noqa: PLC0415
    import drawing_identity  # noqa: PLC0415
    import write_loop  # noqa: PLC0415

    if drawing_identity.curated_identity(drawing_id) is None:
        return
    write_loop.ensure_demo_drawing(
        write_loop.backend_for_tenant(str(org_id), aps_live=deps.APS_LIVE),
        str(org_id), drawing_id)


def claim_trial(cfg: TrialConfig, token: Optional[str], *, org_id: str,
                binding_id: Optional[str], project_name: Optional[str]) -> ClaimResult:
    """Claim the ONE guest the signed cookie names into ``org_id``.

    Fails closed: claiming into the Trial Service Org is 403, any cookie defect
    is 401, another org's claim is 409 without disclosing it. A 200 never
    returns while the guest still has an open hold (503, retryable: a retry
    takes the idempotent path and finishes closing it).
    """
    if str(uuid.UUID(str(org_id))) == cfg.org_id:
        raise TrialError(403, "trial_org_forbidden",
                         "a trial cannot be claimed into the trial service workspace")
    if not token:
        raise _session_required()
    guest_id = verify_cookie(token)
    if guest_id is None:
        raise _session_required()
    svc = services()
    try:
        result = svc.ledger.claim(cfg, guest_id, org_id=str(org_id),
                                  binding_id=None if binding_id is None else str(binding_id),
                                  project_name=project_name)
    except TrialError:
        raise
    except Exception as exc:  # noqa: BLE001 - the transaction rolled back
        _alarm("trial_claim_failed", guest_id=guest_id, error_type=type(exc).__name__)
        raise TrialError(503, "trial_claim_retry", "could not keep the trial project; try again",
                         retryable=True) from None
    try:
        svc.ledger.close_open_hold(guest_id)
    except Exception as exc:  # noqa: BLE001
        _alarm("trial_claim_hold_close_failed", guest_id=guest_id,
               error_type=type(exc).__name__)
        raise TrialError(503, "trial_claim_retry", "could not finish keeping the trial project; "
                         "try again", retryable=True) from None
    if not result.already_claimed:
        try:
            # The project's own drawing was published in the claim; this only
            # bootstraps the legacy sample alias in the user's tenant store.
            svc.ensure_drawing(str(org_id), cfg.sample_drawing_id)
        except Exception as exc:  # noqa: BLE001 - routes bootstrap lazily too
            _alarm("trial_claim_drawing_bootstrap_failed", guest_id=guest_id,
                   error_type=type(exc).__name__)
    return result


# --------------------------------------------------------------------------- #
# Default workspace provisioning and reads (Trial Service Org only)
# --------------------------------------------------------------------------- #
TRIAL_PROVISION_CREATED_BY = "trial_provision"


def trial_drawing_id(project_id: Any, guest_id: str) -> str:
    """Deterministic drawing artifact UUID of a guest's own trial project."""
    return str(uuid.uuid5(uuid.UUID(str(project_id)), "trial-project-drawing:" + guest_id))


def _trial_project_rows(cur: Any, cfg: TrialConfig, guest_id: str,
                        project_id: uuid.UUID) -> Tuple[str, str]:
    """Inside the caller's transaction (dict-row cursor), idempotently make the
    guest's trial project canonical: ``postgres_canonical`` authority, one
    active ``leaf-trial`` identity binding in the Trial Service Org, an editor
    membership on THIS project only, and the published sample drawing.
    -> (drawing artifact UUID, head version UUID). Fails closed on any
    binding that belongs anywhere else."""
    import platform_link  # noqa: PLC0415
    import trial_actor  # noqa: PLC0415

    if not GUEST_ID_RE.fullmatch(guest_id):
        raise ValueError("guest_id must match guest-<16 hex>")
    org = uuid.UUID(cfg.org_id)
    project = cur.execute(
        "SELECT project_id FROM projects WHERE org_id = %s AND project_id = %s "
        "AND deleted_at IS NULL FOR UPDATE", (org, project_id)).fetchone()
    if project is None:
        raise LookupError("trial project is missing")
    cur.execute(
        "INSERT INTO project_authority_modes (org_id, project_id, authority_mode, selected_by) "
        "VALUES (%s, %s, 'postgres_canonical', 'server') ON CONFLICT (org_id, project_id) "
        "DO NOTHING", (org, project_id))
    bindings = cur.execute(
        "SELECT binding_id, platform_tenant_id FROM identity_bindings "
        "WHERE external_authority = %s AND external_subject = %s AND status = 'active'",
        (trial_actor.TRIAL_AUTHORITY, guest_id)).fetchall()
    if len(bindings) > 1 or any(str(row["platform_tenant_id"]) != str(org) for row in bindings):
        raise PermissionError("trial identity binding is not unique to the trial org")
    if bindings:
        binding_id = uuid.UUID(str(bindings[0]["binding_id"]))
    else:
        binding_id = uuid.uuid4()
        cur.execute(
            "INSERT INTO identity_bindings (binding_id, external_authority, external_subject, "
            "platform_tenant_id, platform_user_id, role) VALUES (%s, %s, %s, %s, %s, %s)",
            (binding_id, trial_actor.TRIAL_AUTHORITY, guest_id, org,
             uuid.uuid5(org, "trial-user:" + guest_id), trial_actor.TRIAL_ROLE))
    others = cur.execute(
        "SELECT 1 FROM project_member_bindings WHERE org_id = %s AND binding_id = %s "
        "AND project_id <> %s LIMIT 1", (org, binding_id, project_id)).fetchone()
    if others is not None:
        raise PermissionError("trial identity binding reaches another project")
    platform_link.platform_store()._grant_creator_project_membership(
        cur, org, project_id, binding_id)
    head = cur.execute(
        "SELECT drawing_id, version_id FROM drawing_versions WHERE org_id = %s "
        "AND project_id = %s ORDER BY seq DESC LIMIT 1", (org, project_id)).fetchone()
    if head is not None:
        return str(head["drawing_id"]), str(head["version_id"])
    return publish_sample_drawing(
        cur, sample_drawing_id=cfg.sample_drawing_id, org_id=org, project_id=project_id,
        actor_binding_id=binding_id,
        drawing_id=uuid.UUID(trial_drawing_id(project_id, guest_id)),
        request_id=uuid.uuid5(project_id, "trial-provision-request:" + guest_id),
        created_by=TRIAL_PROVISION_CREATED_BY,
        extra_proof={"trial_sample": {"drawing_id": cfg.sample_drawing_id}})


def _platform_transaction(operation: Callable[[Any], Any]) -> Any:
    import platform_link  # noqa: PLC0415
    from psycopg.rows import dict_row  # noqa: PLC0415

    def run(conn: Any) -> Any:
        with conn.cursor(row_factory=dict_row) as cur:
            return operation(cur)

    return platform_link.platform_db().run_transaction(run)


def provision_trial_project(cfg: TrialConfig, guest_id: str) -> Tuple[str, str, str]:
    """One transaction: the guest's uniquely named Trial Service Org project
    plus its canonical rows (``_trial_project_rows``).
    -> (project_id, drawing_id, version_id)."""
    def operation(cur: Any) -> Tuple[str, str, str]:
        project_id = uuid.uuid4()
        cur.execute(
            "INSERT INTO projects (project_id, org_id, name) VALUES (%s, %s, %s)",
            # Unique per guest in the shared org (0041 name uniqueness).
            (project_id, uuid.UUID(cfg.org_id), f"{TRIAL_PROJECT_NAME} {guest_id}"))
        drawing_id, version_id = _trial_project_rows(cur, cfg, guest_id, project_id)
        return str(project_id), drawing_id, version_id

    return _platform_transaction(operation)


def ensure_trial_project_drawing(cfg: TrialConfig, binding: Binding) -> Tuple[str, str]:
    """Idempotent heal for trials provisioned before the project drawing
    existed. -> (drawing_id, head version_id)."""
    return _platform_transaction(lambda cur: _trial_project_rows(
        cur, cfg, binding.guest_id, uuid.UUID(binding.project_id)))


def trial_turn_context(cfg: TrialConfig, binding: Binding,
                       tier: Optional[str]) -> Tuple[Any, Dict[str, Any]]:
    """The fail-closed trial principal and the frozen ``project_execution_context``
    for the guest's own project head. Raises on any refusal."""
    import project_execution_context  # noqa: PLC0415
    import session_store  # noqa: PLC0415
    import trial_actor  # noqa: PLC0415

    _drawing_id, version_id = ensure_trial_project_drawing(cfg, binding)
    principal = trial_actor.trial_context(cfg.org_id, binding.guest_id, tier=tier)
    session = session_store.get_session(binding.session_id)
    frozen = project_execution_context.freeze(
        principal, session,
        {"project_id": binding.project_id, "input_version_id": version_id}, author=principal)
    if frozen is None:
        raise project_execution_context.ContextError("project_execution_context_required")
    return principal, frozen


def provision_workspace(cfg: TrialConfig, guest_id: str) -> Workspace:
    """One project in the Trial Service Org with its own published sample
    drawing and fail-closed trial actor, plus one project-scoped
    ``studio_direct`` conversation."""
    import session_policy  # noqa: PLC0415
    import session_store  # noqa: PLC0415

    project_id, _drawing_id, _version_id = provision_trial_project(cfg, guest_id)
    session = session_store.get_or_create_session(
        cfg.org_id, cfg.sample_drawing_id, cfg.model,
        org_id=cfg.org_id, project_id=project_id,
        scope_kind="project", scope_handle=project_id)
    session_policy.set_policy(session["session_id"], cfg.org_id, TRIAL_POLICY)
    return Workspace(project_id, TRIAL_PROJECT_NAME, cfg.sample_drawing_id,
                     str(session["session_id"]))


def read_versions(cfg: TrialConfig, binding: Binding) -> Dict[str, Any]:
    import platform_link  # noqa: PLC0415

    store = platform_link.platform_store()
    org, project = uuid.UUID(cfg.org_id), uuid.UUID(binding.project_id)
    active = store.get_active_built_tool_id(org, project)
    return {
        "active_tool_id": str(active) if active is not None else None,
        "built_tools": [tool.to_dict() for tool in store.list_built_tools(org, project)],
    }


def read_drawing(cfg: TrialConfig, binding: Binding) -> Any:
    import platform_link  # noqa: PLC0415
    import solar_project_context  # noqa: PLC0415
    import trial_actor  # noqa: PLC0415

    if platform_link._db_configured():
        principal = trial_actor.trial_context(cfg.org_id, binding.guest_id)
        trial_actor.resolve_trial_actor(principal)
        drawing_id, version_id = ensure_trial_project_drawing(cfg, binding)
        context = solar_project_context.resolve_context(
            principal, uuid.UUID(binding.project_id), uuid.UUID(version_id),
            drawing_id=uuid.UUID(drawing_id), write=False,
        )
        seq = getattr(getattr(context.binding, "version", None), "seq", None)
        return {"drawing_id": drawing_id, "version_id": version_id,
                **({"seq": seq} if type(seq) is int and seq >= 1 else {}),
                "intake": context.intake}
    from routers import session as session_routes  # noqa: PLC0415 - legacy fallback
    return session_routes.session(dwg=binding.drawing_id, tenant=cfg.org_id)


def _default_start_turn(*args: Any, **kwargs: Any) -> str:
    import turn_runner  # noqa: PLC0415

    return turn_runner.start_turn(*args, **kwargs)


@dataclass
class TrialServices:
    """Injectable seams: tests replace the ledger, harness and provider calls."""

    ledger: Any
    provision_workspace: Callable[[TrialConfig, str], Workspace]
    verify_turnstile: Callable[[str, Optional[str]], bool]
    start_turn: Callable[..., str]
    read_versions: Callable[[TrialConfig, Binding], Dict[str, Any]]
    read_drawing: Callable[[TrialConfig, Binding], Any]
    # (org_id, drawing_id): best-effort sample bootstrap after a claim commits.
    ensure_drawing: Callable[[str, str], None] = lambda org_id, drawing_id: (
        ensure_claimed_drawing(org_id, drawing_id))
    # (cfg, binding, tier) -> (trial principal, frozen project_execution_context).
    turn_context: Callable[[TrialConfig, Binding, Optional[str]], Tuple[Any, Dict[str, Any]]] = (
        lambda cfg, binding, tier: trial_turn_context(cfg, binding, tier))


_SERVICES: Optional[TrialServices] = None
_SERVICES_LOCK = threading.Lock()


def services() -> TrialServices:
    global _SERVICES
    with _SERVICES_LOCK:
        if _SERVICES is None:
            _SERVICES = TrialServices(
                ledger=PostgresTrialLedger(),
                provision_workspace=provision_workspace,
                verify_turnstile=verify_turnstile,
                start_turn=_default_start_turn,
                read_versions=read_versions,
                read_drawing=read_drawing,
                ensure_drawing=ensure_claimed_drawing,
            )
        return _SERVICES


def set_services(value: Optional[TrialServices]) -> None:
    """Install (or with None, reset to the defaults) the service seams."""
    global _SERVICES
    with _SERVICES_LOCK:
        _SERVICES = value


def _alarm(event: str, **fields: Any) -> None:
    """One structured line. Callers pass ids and types only, never secrets."""
    LOG.error(json.dumps({"event": event, **fields}, sort_keys=True, default=str))


# --------------------------------------------------------------------------- #
# Start
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class StartResult:
    created: bool
    guest_id: str
    workspace: Workspace
    credit: CreditState
    cookie: Optional[str]


def existing_start(cfg: TrialConfig, token: Optional[str]) -> Optional[StartResult]:
    """An already-valid cookie returns its workspace without consuming a start."""
    if not token:
        return None
    guest_id = verify_cookie(token)
    if guest_id is None:
        return None
    svc = services()
    binding = svc.ledger.lookup(guest_id)
    if binding is None:
        return None
    return StartResult(False, guest_id, _workspace_of(binding),
                       svc.ledger.credit(guest_id, cfg.min_turn_usd), None)


def start_trial(cfg: TrialConfig, *, turnstile_token: Any, remote_ip: str,
                terms_accepted: Any = None, terms_version: Optional[str] = None,
                privacy_version: Optional[str] = None) -> StartResult:
    """Terms acceptance, Turnstile, the per-IP start cap, then guest (with its
    acceptance row in the same transaction) + credit + workspace."""
    # Before Turnstile and before a start slot is consumed: no acceptance, no trial.
    terms = require_trial_terms(terms_accepted, terms_version, privacy_version)
    if (not isinstance(turnstile_token, str) or not turnstile_token.strip()
            or len(turnstile_token) > MAX_TURNSTILE_TOKEN_CHARS):
        raise TrialError(403, "turnstile_failed", "the challenge was not completed")
    _cookie_secret()  # fail closed before any write when the cookie cannot be signed
    provider = trial_provider()
    # A trial that cannot run a turn must not take a start.
    if provider == GATEWAY:
        trial_gateway_model()
    elif provider != LOCAL_MINI:
        trial_api_key()
    digest = ip_hash(remote_ip)
    svc = services()
    if svc.verify_turnstile(turnstile_token, remote_ip) is not True:
        raise TrialError(403, "turnstile_failed", "the challenge was not completed")
    try:
        start_key = svc.ledger.consume_start(digest, cfg.starts_per_ip_day)
    except Exception as exc:  # noqa: BLE001
        _alarm("trial_start_cap_unavailable", error_type=type(exc).__name__)
        raise TrialError(503, "trial_unavailable", "free trial is unavailable; try again",
                         retryable=True) from None
    if start_key is None:
        raise TrialError(429, "trial_start_limit",
                         "Too many free trials from this network today. Try again tomorrow "
                         "or create an account.")
    guest_id = new_guest_id()
    try:
        svc.ledger.create_guest(guest_id, digest, COOKIE_TTL_S, cfg.credit_usd, terms=terms)
        workspace = svc.provision_workspace(cfg, guest_id)
        svc.ledger.bind_workspace(guest_id, workspace)
        credit = svc.ledger.credit(guest_id, cfg.min_turn_usd)
    except Exception as exc:  # noqa: BLE001
        _alarm("trial_start_provision_failed", error_type=type(exc).__name__)
        try:
            svc.ledger.refund_start(start_key)
        except Exception as refund_exc:  # noqa: BLE001
            _alarm("trial_start_refund_failed", error_type=type(refund_exc).__name__)
        raise TrialError(503, "trial_unavailable", "free trial is unavailable; try again",
                         retryable=True) from None
    cookie = sign_cookie(guest_id, int(time.time()) + COOKIE_TTL_S)
    return StartResult(True, guest_id, workspace, credit, cookie)


def _workspace_of(binding: Binding) -> Workspace:
    return Workspace(binding.project_id, TRIAL_PROJECT_NAME, binding.drawing_id,
                     binding.session_id)


def workspace_body(guest_id: str, workspace: Workspace, credit: CreditState) -> Dict[str, Any]:
    return {
        "guest_id": guest_id,
        "project": {"project_id": workspace.project_id, "name": workspace.name,
                    "drawing_id": workspace.drawing_id},
        "session_id": workspace.session_id,
        "credit": credit.to_dict(),
    }


# --------------------------------------------------------------------------- #
# Authentication (every route after /start)
# --------------------------------------------------------------------------- #
def authenticate(token: Optional[str]) -> Tuple[TrialConfig, Binding]:
    """Signed cookie -> the one bound workspace, or 401. Config first so a
    misconfigured trial answers 503 rather than leaking which cookies exist."""
    cfg = load_config()
    if not token:
        raise TrialError(401, "trial_session_required", "start a free trial first")
    guest_id = verify_cookie(token)
    if guest_id is None:
        raise TrialError(401, "trial_session_required", "start a free trial first")
    binding = services().ledger.lookup(guest_id)
    if binding is None or binding.guest_id != guest_id:
        raise TrialError(401, "trial_session_required", "start a free trial first")
    return cfg, binding


# --------------------------------------------------------------------------- #
# Metered turn
# --------------------------------------------------------------------------- #
def parse_usage_usd(raw: Any) -> Optional[Decimal]:
    """A finite non-negative number, Decimal or numeric string -> Decimal; else None."""
    if isinstance(raw, bool):
        return None
    if isinstance(raw, float):
        if not math.isfinite(raw) or raw < 0:
            return None
        return Decimal(str(raw))
    if isinstance(raw, (int, Decimal)):
        value = Decimal(str(raw))
    elif isinstance(raw, str) and 0 < len(raw) <= 64:
        try:
            value = Decimal(raw.strip())
        except InvalidOperation:
            return None
    else:
        return None
    if not value.is_finite() or value < 0:
        return None
    return value


def terminal_settler(ledger: Any, hold_id: Any, *,
                     flat_usd: Optional[Decimal] = None,
                     metered_strict: bool = False) -> Callable[[str, Dict[str, Any], str], None]:
    """The ``on_terminal`` callback: settle once from ``total_cost_usd``.

    Reads the usage dict directly (never the ledger record's ``usd_est``, which
    defaults to 0.0). Missing or malformed usage settles the full hold and
    alarms. With ``metered_strict`` (gateway turns) a partial meter, reported as
    ``usage_incomplete`` or ``cost_source == "unknown"``, also settles the full
    hold, so lost step usage never under-charges. Never raises: the session CAS
    release must always follow.
    """
    lock = threading.Lock()
    fired = [False]

    def on_terminal(turn_id: str, usage: Dict[str, Any], stop_reason: str) -> None:
        try:
            with lock:
                if fired[0]:
                    return
                fired[0] = True
            raw = usage.get("total_cost_usd") if isinstance(usage, dict) else None
            usage_usd = parse_usage_usd(raw)
            if flat_usd is not None:
                # Local model: no provider cost. A turn that ended in error is free.
                usage_usd = Decimal("0") if stop_reason == "error" else flat_usd
            elif metered_strict and isinstance(usage, dict) and (
                    usage.get("usage_incomplete") is True or usage.get("cost_source") == "unknown"):
                _alarm("trial_turn_usage_incomplete", turn_id=turn_id, hold_id=hold_id,
                       stop_reason=stop_reason)
                usage_usd = None
            elif usage_usd is None:
                _alarm("trial_turn_missing_usage", turn_id=turn_id, hold_id=hold_id,
                       stop_reason=stop_reason)
            try:
                ledger.settle(hold_id, usage_usd)
            except ValueError:
                # Out of NUMERIC range: charge the full hold rather than nothing.
                _alarm("trial_turn_usage_out_of_range", turn_id=turn_id, hold_id=hold_id)
                ledger.settle(hold_id, None)
        except Exception as exc:  # noqa: BLE001 - the sweeper settles it later
            _alarm("trial_turn_settle_failed", turn_id=turn_id, hold_id=hold_id,
                   error_type=type(exc).__name__)

    return on_terminal


@dataclass(frozen=True)
class TurnStarted:
    turn_id: str
    session_id: str
    hold_usd: Decimal


def _settle_sync(ledger: Any, hold_id: Any, usage_usd: Optional[Decimal]) -> None:
    try:
        ledger.settle(hold_id, usage_usd)
    except Exception as exc:  # noqa: BLE001 - the sweeper settles it later
        _alarm("trial_turn_settle_failed", hold_id=hold_id, error_type=type(exc).__name__)


TRIAL_BUILD_TARGETS = frozenset(("branch", "archicad", "revit", "studio"))
TRIAL_BUILD_SCAN_EVENTS = 500
_CHANGE_SET_RE = re.compile(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")


def trial_build_principal(cfg: TrialConfig, binding: Binding, change_set_id: Any) -> Any:
    """The guest's trial principal for one of ITS OWN staged builds, else 404.

    Fails closed: the change set must be an ``author_tool`` result in the guest's
    own bound conversation (bounded scan), and the stage service still requires
    the guest to be the change set's author. Never another guest's build, never a
    publish: callers only read the manifest or run the staged build in the
    emulator."""
    import session_store  # noqa: PLC0415
    import trial_actor  # noqa: PLC0415

    not_found = TrialError(404, "trial_build_not_found", "that build is not in this free trial")
    if not isinstance(change_set_id, str) or not _CHANGE_SET_RE.fullmatch(change_set_id):
        raise not_found
    events = session_store.recent_events(binding.session_id, TRIAL_BUILD_SCAN_EVENTS)
    for event in events if isinstance(events, list) else []:
        data = event.get("data") if isinstance(event, dict) else None
        result = data.get("result") if isinstance(data, dict) else None
        if (event.get("type") == "tool_result" and data.get("tool") == "author_tool"
                and data.get("ok") is not False and isinstance(result, dict)
                and result.get("change_set_id") == change_set_id):
            return trial_actor.trial_context(cfg.org_id, binding.guest_id,
                                             tier=trial_actor.guest_tier())
    raise not_found


def start_trial_turn(cfg: TrialConfig, binding: Binding, *, text: str,
                     request_id: Optional[str], ip_digest: str,
                     target: Optional[str] = None) -> TurnStarted:
    """Reserve the guest's credit, dispatch with the server's key and model,
    and settle on every path. Raises ``TrialError`` on refusal."""
    import turn_runner  # noqa: PLC0415

    provider = trial_provider()
    local = provider == LOCAL_MINI
    gateway = provider == GATEWAY
    # Gateway turns carry no key: the harness holds the org's OpenRouter key.
    key = None if (local or gateway) else trial_api_key()
    flat_usd = local_turn_usd() if local else None
    if local:
        ensure_local_route(cfg.org_id)   # before any hold: a refusal is uncharged
    elif gateway:
        # Before any hold: a refusal is uncharged. Metered like the Claude path.
        ensure_gateway_route(cfg.org_id, trial_gateway_model())
    svc = services()
    ledger = svc.ledger
    tier = GUEST_TIER_AUTHORING if guest_authoring_allowed() else GUEST_TIER_NO_AUTHORING
    # Bind the turn to the guest's own project head BEFORE any credit is held:
    # a project turn without custody would tell the model there is no drawing
    # and fail every drawing tool, so refuse (uncharged) instead.
    try:
        principal, project_context = svc.turn_context(cfg, binding, tier)
    except Exception as exc:  # noqa: BLE001 - nothing was held
        _alarm("trial_turn_context_unavailable", guest_id=binding.guest_id,
               error_type=type(exc).__name__)
        raise TrialError(503, "trial_busy", "the free trial is busy; try again",
                         retryable=True) from None
    # A server nonce is always part of the reference, so a replayed request_id
    # can never re-attach to an open hold: if it could, the replay's TurnBusy
    # would settle the RUNNING turn's hold at zero and make that turn free.
    nonce = uuid.uuid4().hex
    turn_ref = (f"trial:{binding.guest_id}:{request_id}:{nonce}" if request_id
                else f"trial:{binding.guest_id}:{nonce}")
    try:
        result = ledger.reserve(
            binding.guest_id, turn_ref=turn_ref,
            daily_caps=[("trial_day", cfg.global_daily_usd),
                        (f"trial_ip:{ip_digest}", cfg.ip_daily_usd)],
            min_usd=cfg.min_turn_usd)
    except Exception as exc:  # noqa: BLE001 - nothing was held
        _alarm("trial_turn_reserve_unavailable", error_type=type(exc).__name__)
        raise TrialError(503, "trial_busy", "the free trial is busy; try again",
                         retryable=True) from None
    reason = getattr(result, "reason", None)
    if reason is not None:
        if reason == "insufficient_credit":
            credit = ledger.credit(binding.guest_id, cfg.min_turn_usd)
            raise TrialError(402, "trial_exhausted", EXHAUSTED_MESSAGE,
                             extra={"credit": credit.to_dict()})
        if reason == "daily_cap":
            raise TrialError(429, "trial_cap_reached", CAP_REACHED_MESSAGE)
        raise TrialError(409, "turn_in_progress", TURN_IN_PROGRESS_MESSAGE)
    hold = result
    try:
        turn_id = svc.start_turn(
            principal, binding.session_id,
            text=text, model=cfg.model,
            # The grant's ``model`` pins tool authoring to the trial model: the
            # app forwards this per-turn grant on every author_tool sub-call
            # (routers/author.py _server_credential_grant), and the stage
            # request names it as the author model.
            dispatch_source="trial",
            credential_grant=(None if (local or gateway)
                              else {"kind": "api_key", "api_key": key, "model": cfg.model}),
            # A local model reports no real cost: the SDK would meter it at Claude list prices and
            # cap a turn after a few steps, so no USD budget (the flat per-turn charge is the meter).
            budget_usd=(None if local else hold.amount_usd), plan_mode=False,
            tier=tier, subject=binding.guest_id,
            entitlement_tier=tier, entitlement_roles=(), entitlement_elevated=False,
            project_execution_context=project_context,
            # The composer's selected CAD target, same hint a signed-in turn sends.
            **({"classifier_hint": {"target": target}} if target in TRIAL_BUILD_TARGETS else {}),
            on_terminal=terminal_settler(ledger, hold.hold_id, flat_usd=flat_usd,
                                         metered_strict=gateway))
    except turn_runner.TurnBusy:
        _settle_sync(ledger, hold.hold_id, Decimal("0"))
        raise TrialError(409, "turn_in_progress", TURN_IN_PROGRESS_MESSAGE) from None
    except turn_runner.TurnRejected as exc:
        # The harness rejections that turn_runner marks approval_unredeemed
        # occur before the model starts, even when the request reached it.
        if exc.pre_harness or exc.approval_unredeemed:
            _settle_sync(ledger, hold.hold_id, Decimal("0"))
            raw_status = int(exc.status_code)
            if not exc.pre_harness and raw_status == 401:
                # A harness 401 is an internal grant or config error. Return
                # 503 so the browser keeps the guest's trial session for a retry.
                _alarm("trial_turn_rejected_pre_model", hold_id=hold.hold_id,
                       status_code=raw_status, error_code=exc.error_code)
                raise TrialError(503, "trial_turn_rejected",
                                 "the turn could not start; your credit was not charged",
                                 retryable=True) from None
            status = raw_status if 400 <= raw_status <= 599 else 502
            raise TrialError(status, "trial_turn_rejected",
                             "the turn could not start; your credit was not charged",
                             retryable=(status >= 500 or status == 429)) from None
        _settle_sync(ledger, hold.hold_id, None)
        _alarm("trial_turn_dispatch_unknown", hold_id=hold.hold_id,
               status_code=exc.status_code)
        raise TrialError(502, "trial_turn_failed", "the turn failed to start",
                         retryable=True) from None
    except Exception as exc:  # noqa: BLE001 - outcome unknown: charge the hold
        _settle_sync(ledger, hold.hold_id, None)
        _alarm("trial_turn_dispatch_unknown", hold_id=hold.hold_id,
               error_type=type(exc).__name__)
        raise TrialError(503, "trial_turn_failed", "the turn failed to start",
                         retryable=True) from None
    return TurnStarted(str(turn_id), binding.session_id, hold.amount_usd)


# --------------------------------------------------------------------------- #
# Stale-hold sweeper
# --------------------------------------------------------------------------- #
def sweep_stale_holds(older_than_s: int = 600) -> int:
    """Settle open holds older than ``older_than_s`` at the full hold."""
    return len(services().ledger.sweep(older_than_s))


DEFAULT_SWEEP_INTERVAL_S = 120
STALE_HOLD_S = 600


def sweep_interval_s() -> int:
    """LEAF_TRIAL_SWEEP_INTERVAL_S; on by default (120 s) so abandoned holds
    always settle. Only an explicit "0" turns it off; an unparseable or
    out-of-range value falls back to the default (fails toward settling)."""
    raw = (os.environ.get("LEAF_TRIAL_SWEEP_INTERVAL_S") or "").strip()
    if raw.isdigit() and int(raw) <= 86400:
        return int(raw)
    return DEFAULT_SWEEP_INTERVAL_S


def start_sweeper(stop: threading.Event) -> Optional[threading.Thread]:
    """A daemon that every LEAF_TRIAL_SWEEP_INTERVAL_S seconds (default 120,
    explicit 0: off) settles holds older than STALE_HOLD_S at the full hold."""
    interval = sweep_interval_s()
    if interval <= 0:
        return None

    def loop() -> None:
        while not stop.wait(interval):
            try:
                sweep_stale_holds(STALE_HOLD_S)
            except Exception as exc:  # noqa: BLE001 - next tick retries
                _alarm("trial_sweep_failed", error_type=type(exc).__name__)

    thread = threading.Thread(target=loop, name="studio-trial-sweeper", daemon=True)
    thread.start()
    return thread

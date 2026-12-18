"""Studio Stripe billing: subscriptions, signed webhook, metered usage invoices.

Money path (new Studio P4-S5, decisions D7 and D9). Contract:

* Secrets are referenced BY NAME only. The Stripe API key loads lazily from
  Secrets Manager id ``leaf-studio/stripe-test-secret-key`` (override with
  ``LEAF_STUDIO_STRIPE_SECRET_ID``) and the webhook signing secret from
  ``leaf-studio/stripe-test-webhook-secret`` (``LEAF_STUDIO_STRIPE_WEBHOOK_SECRET_ID``),
  through the platform/billing.py pattern: lock-serialized fetches, bounded
  AWS timeouts, values cached 300 s, failures cached 30 s, logs carry only the
  exception class and the secret id. Unit tests inject values through call
  arguments; there is no hardcoded or env-value fallback.
* Live keys (``sk_live_``/``rk_live_``) are refused unless
  ``LEAF_STUDIO_STRIPE_ALLOW_LIVE=1``.
* Every amount is a ``Decimal``; cents round ROUND_HALF_UP. No Stripe HTTP call
  ever runs inside a PostgreSQL transaction: each function owns its
  transactions on the caller's IDLE connection, commits the claim first, then
  calls Stripe with deterministic ``Idempotency-Key`` values, then records the
  result in a second transaction.
* The webhook verifies ``Stripe-Signature`` over the exact raw bytes before
  JSON decoding, records each event id once with the payload sha256 (exact
  replay is a no-op, a different payload under the same id is 409), and fails
  closed (503) when its secret is unavailable.

Uses ``requests`` through an injectable ``http`` seam (same call shape as
``requests.request``); the ``stripe`` package is deliberately not used.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import re
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Callable, Dict, Iterator, List, Mapping, Optional, Sequence, Tuple
from urllib.parse import urlsplit

from psycopg import pq
from psycopg.rows import dict_row

from . import studio_legal

_logger = logging.getLogger(__name__)

STRIPE_API_BASE = "https://api.stripe.com"
DEFAULT_STRIPE_SECRET_ID = "leaf-studio/stripe-test-secret-key"
DEFAULT_WEBHOOK_SECRET_ID = "leaf-studio/stripe-test-webhook-secret"
STRIPE_SECRET_ID_ENV = "LEAF_STUDIO_STRIPE_SECRET_ID"
WEBHOOK_SECRET_ID_ENV = "LEAF_STUDIO_STRIPE_WEBHOOK_SECRET_ID"
ALLOW_LIVE_ENV = "LEAF_STUDIO_STRIPE_ALLOW_LIVE"
ALLOWED_ORIGINS_ENV = "LEAF_STUDIO_CHECKOUT_ALLOWED_ORIGINS"
# Optional Stripe Customer Portal configuration id (bpc_...); unset uses the
# account's default portal configuration.
PORTAL_CONFIG_ENV = "LEAF_STUDIO_STRIPE_PORTAL_CONFIGURATION"
PRICE_ENV = {
    "studio_byok": "LEAF_STUDIO_STRIPE_PRICE_BYOK",
    "studio_usage": "LEAF_STUDIO_STRIPE_PRICE_USAGE",
}
PLANS = ("studio_byok", "studio_usage")
# Sent as subscription_data[description] so Stripe's own invoices and billing
# records carry the recurring plan terms (Cal. Bus. & Prof. Code 17602(a)(3)).
_SUBSCRIPTION_DESCRIPTIONS = {
    "studio_byok": "Leaf Automation Studio BYOK ($9.99/month, renews monthly until canceled)",
    "studio_usage": ("Leaf Automation Studio Usage ($9.99/month + metered API usage at cost, "
                     "renews monthly until canceled)"),
}
LIVE_KEY_PREFIXES = ("sk_live_", "rk_live_")

SECRET_TTL_S = 300
SECRET_ERROR_TTL_S = 30
MAX_CACHED_SECRET_IDS = 8
HTTP_TIMEOUT_S = (3.05, 10.0)
WEBHOOK_TOLERANCE_S = 300
MAX_WEBHOOK_BYTES = 1_048_576
MAX_SIGNATURE_HEADER = 4096
MAX_URL = 2048
MAX_EVENT_TEXT = 255
MAX_INVOICE_LINES = 100
# A renewal invoice's full lines are read in at most MAX_INVOICE_LINE_PAGES
# pages of INVOICE_LINES_PAGE_LIMIT (bounded allocation); past the bound the
# event answers 503 and is redelivered, never settled on a partial list.
INVOICE_LINES_PAGE_LIMIT = 100
MAX_INVOICE_LINE_PAGES = 10
MAX_RENEWAL_INVOICE_LINES = INVOICE_LINES_PAGE_LIMIT * MAX_INVOICE_LINE_PAGES
# One total deadline for every Stripe read a webhook makes before its
# transaction (liveness, invoice status, renewal lines: at most 12 GETs). Past
# it the event answers 503 and is redelivered, never applied on a partial
# read; each read's timeouts shrink to the time left.
PRE_TX_READ_DEADLINE_S = 15.0
# Adopt-by-metadata lookups (a resumed threshold window, a replayed renewal
# attach) list a customer's invoices or invoice items created since the window
# row, at most STRIPE_LIST_PAGES pages of STRIPE_LIST_PAGE_LIMIT under one
# PRE_TX_READ_DEADLINE_S deadline. Absence is concluded only from a complete
# listing: past the bound the lookup fails closed and nothing is created.
STRIPE_LIST_PAGE_LIMIT = 100
STRIPE_LIST_PAGES = 10
# The created[gte] filter starts this far before the window row's created_at,
# so clock skew between PostgreSQL and Stripe never hides an object.
LOOKUP_CLOCK_SKEW_S = 3600

USAGE_THRESHOLD_USD = Decimal("20.00")
MIN_TURN_HEADROOM_USD = Decimal("0.05")
MONTH_ONE_CEILING_USD = Decimal("50.00")
STANDARD_CEILING_USD = Decimal("200.00")
STRIPE_MIN_CHARGE_CENTS = 50
# Bound on usage rows one invoice window claims (bounded allocation); a full
# batch is invoiced even below the threshold so the scan always drains.
MAX_INVOICE_EVENTS = 5000
# A pending usage window older than this is a crashed attempt and resumes with
# the same idempotency keys; a younger one belongs to a caller still in flight.
RESUME_PENDING_AFTER_S = 300
# A failed threshold window of a past_due account whose recorded invoice
# Stripe still holds draft or open is retried (_recover_failed_window) on a
# maybe_invoice_unbilled_usage pass with nothing new to bill, after a
# subscription, customer or payment method webhook commits, and by
# recover_locked_accounts: at most this many oldest failed windows are read
# per pass, under one PRE_TX_READ_DEADLINE_S, and every one payable is paid.
RECOVERY_SCAN_LIMIT = 10
_RECOVERABLE_INVOICE_STATUSES = frozenset({"draft", "open"})
# A checkout reservation lives 35 minutes; Stripe needs expires_at at least 30
# minutes after the session is created. An expired reservation with no session
# in the provider history is released only after this extra clock-skew margin.
CHECKOUT_TTL_S = 2100
CHECKOUT_SKEW_S = 300
USAGE_DESCRIPTION = "Leaf Automation Studio API usage"
CENT = Decimal("0.01")

ACCOUNT_PAST_DUE = "ACCOUNT_PAST_DUE"
SUBSCRIPTION_INACTIVE = "SUBSCRIPTION_INACTIVE"
MONTHLY_CEILING_REACHED = "MONTHLY_CEILING_REACHED"
CHECKOUT_TERMS_REQUIRED_MESSAGE = (
    "You must accept the current Terms of Service and Privacy Policy before subscribing.")

_STRIPE_ID = re.compile(r"[A-Za-z0-9_]{1,255}")
_API_KEY = re.compile(r"[A-Za-z0-9_]{8,255}")
_SIGNING_SECRET = re.compile(r"[\x21-\x7e]{8,512}")
_SIG_TIMESTAMP = re.compile(r"[0-9]{1,12}")
_SIG_V1 = re.compile(r"[0-9a-f]{64}")

_SUBSCRIPTION_STATUS = {
    "active": "active",
    "trialing": "active",
    "past_due": "past_due",
    "unpaid": "past_due",
    "canceled": "canceled",
    "incomplete_expired": "canceled",
    "incomplete": "inactive",
    "paused": "inactive",
}

# Stripe subscription statuses an account may be activated on. Anything else
# (canceled, incomplete_expired, unpaid, past_due, incomplete, paused) never
# activates, whatever a checkout or invoice event says about payment. A live
# status alone is not enough: activation also needs its latest invoice paid
# (_subscription_state), because Stripe reports ACH active while the first
# payment processes and after a past_due invoice is marked uncollectible.
_LIVE_SUBSCRIPTION_STATUSES = frozenset({"active", "trialing"})

_ACCOUNT_COLUMNS = (
    "org_id, plan, status, stripe_customer, stripe_subscription_id, period_end, "
    "subscription_paid_count, next_invoice_window_seq"
)

# Only these invoice.paid billing reasons are full subscription payments; they
# alone advance subscription_paid_count (the ceiling tier) and may set the
# account active. A paid "subscription_update" (plan-change proration) only
# refreshes period_end: counting it would let a mid-month plan switch raise the
# month-one ceiling early.
_SUBSCRIPTION_BILLING_REASONS = frozenset({"subscription_create", "subscription_cycle"})
_PRORATION_BILLING_REASON = "subscription_update"

# Pay-response statuses that are an explicit payment failure. Anything else that
# is not "paid" (for example "open": payment still processing) leaves the usage
# window pending for the invoice.paid / invoice.payment_failed webhook to settle.
_FAILED_INVOICE_STATUSES = frozenset({"uncollectible", "void"})


class StripeUnavailable(RuntimeError):
    """Stripe or its configuration is unavailable; the route answers 503."""


class StripeRequestError(RuntimeError):
    """Stripe refused a request with a non-retryable 4xx status."""

    def __init__(self, status: int):
        super().__init__(f"stripe refused the request with HTTP {status}")
        self.status = status


class StripeCardDeclined(StripeRequestError):
    """HTTP 402: the customer's payment method was declined."""


class StripePaymentMethodMissing(StripeRequestError):
    """HTTP 402 with type invalid_request_error AND code "missing" (both, never
    either alone): Stripe found no usable payment method and attempted no
    charge. Usage billing raises /pay only after it resolved a card, so a
    caller treats this as a collection failure (the window fails, the account
    goes past_due, recovery retries it): no webhook ever settles an invoice
    Stripe never tried to charge. Not a StripeCardDeclined so logs tell the
    two apart."""


class CheckoutValidationError(StripeRequestError):
    """HTTP 400 invalid_request_error: Stripe rejected the checkout parameters."""


class CheckoutRefused(ValueError):
    """The checkout request is invalid (plan or redirect origin); 422."""


class SubscriptionConflict(ValueError):
    """The workspace already has billing to manage, not a new plan to buy."""


class NoBillingCustomer(ValueError):
    """The org has no Stripe customer yet; the portal route answers 409."""


class SignatureError(ValueError):
    """The Stripe-Signature header is missing, malformed, stale or wrong."""


class LedgerInconsistent(RuntimeError):
    """Stored billing rows disagree; the transaction was rolled back."""


@dataclass(frozen=True)
class UsageGateResult:
    allowed: bool
    reason: Optional[str]
    headroom_usd: Decimal
    ceiling_usd: Decimal
    used_usd: Decimal


# --------------------------------------------------------------------------- #
# Secrets (by name only; fail closed)
# --------------------------------------------------------------------------- #
_secret_lock = threading.Lock()
_secret_cache: Dict[str, Tuple[str, float]] = {}


def _secrets_client_factory():
    import boto3
    from botocore.config import Config

    return boto3.client(
        "secretsmanager",
        config=Config(connect_timeout=2, read_timeout=3,
                      retries={"max_attempts": 2, "mode": "standard"}),
    )


def _valid_secret_id(secret_id: Any) -> bool:
    return (isinstance(secret_id, str) and 1 <= len(secret_id) <= 512
            and not any(char.isspace() or ord(char) < 32 or 127 <= ord(char) <= 159
                        for char in secret_id))


def load_secret(secret_id: str) -> str:
    """Return the SecretString for ``secret_id`` or '' (caller fails closed).

    Fetches are serialized; a value is cached 300 monotonic seconds and a
    failure 30. Logs carry only the exception class and the id.
    """
    if not _valid_secret_id(secret_id):
        return ""
    with _secret_lock:
        now = time.monotonic()
        cached = _secret_cache.get(secret_id)
        if cached is not None and now < cached[1]:
            return cached[0]
        if len(_secret_cache) >= MAX_CACHED_SECRET_IDS:
            _secret_cache.clear()
        try:
            response = _secrets_client_factory().get_secret_value(SecretId=secret_id)
            value = response.get("SecretString")
            if not isinstance(value, str) or not value.strip():
                raise ValueError
            value = value.strip()
        except Exception as exc:  # noqa: BLE001 - any failure fails closed
            _logger.warning("studio stripe secret unavailable: %s %s",
                            type(exc).__name__, secret_id)
            _secret_cache[secret_id] = ("", time.monotonic() + SECRET_ERROR_TTL_S)
            return ""
        _secret_cache[secret_id] = (value, time.monotonic() + SECRET_TTL_S)
        return value


def stripe_secret_id() -> str:
    return os.environ.get(STRIPE_SECRET_ID_ENV, "").strip() or DEFAULT_STRIPE_SECRET_ID


def webhook_secret_id() -> str:
    return os.environ.get(WEBHOOK_SECRET_ID_ENV, "").strip() or DEFAULT_WEBHOOK_SECRET_ID


def resolve_api_key(api_key: Optional[str] = None) -> str:
    """The Stripe API key, or StripeUnavailable. Live keys need the explicit flag."""
    key = load_secret(stripe_secret_id()) if api_key is None else api_key
    if not isinstance(key, str) or not _API_KEY.fullmatch(key):
        raise StripeUnavailable("stripe api key unavailable")
    if key.startswith(LIVE_KEY_PREFIXES) and os.environ.get(ALLOW_LIVE_ENV, "0") != "1":
        raise StripeUnavailable("live stripe key refused")
    return key


def resolve_webhook_secret(webhook_secret: Optional[str] = None) -> str:
    """The webhook signing secret, or '' (the webhook answers 503)."""
    secret = load_secret(webhook_secret_id()) if webhook_secret is None else webhook_secret
    if not isinstance(secret, str) or not _SIGNING_SECRET.fullmatch(secret):
        return ""
    return secret


def price_id(plan: str) -> str:
    if plan not in PLANS:
        raise CheckoutRefused("plan must be studio_byok or studio_usage")
    value = os.environ.get(PRICE_ENV[plan], "").strip()
    if not _STRIPE_ID.fullmatch(value):
        raise StripeUnavailable("stripe price is not configured")
    return value


# --------------------------------------------------------------------------- #
# Validation helpers
# --------------------------------------------------------------------------- #
def _org_uuid(value: Any) -> uuid.UUID:
    if isinstance(value, uuid.UUID):
        return value
    if isinstance(value, str):
        try:
            return uuid.UUID(value)
        except ValueError:
            pass
    raise ValueError("org_id must be a UUID")


def _uuid_or_none(value: Any) -> Optional[uuid.UUID]:
    try:
        return _org_uuid(value)
    except ValueError:
        return None


def _stripe_id(value: Any) -> Optional[str]:
    if isinstance(value, dict):
        value = value.get("id")
    return value if isinstance(value, str) and _STRIPE_ID.fullmatch(value) else None


def _event_text(value: Any) -> Optional[str]:
    if (isinstance(value, str) and 1 <= len(value) <= MAX_EVENT_TEXT
            and all(32 < ord(char) < 127 for char in value)):
        return value
    return None


def to_cents(amount_usd: Decimal) -> int:
    """USD Decimal to integer cents, ROUND_HALF_UP. Floats are refused."""
    if not isinstance(amount_usd, Decimal) or not amount_usd.is_finite() or amount_usd < 0:
        raise ValueError("amount_usd must be a finite non-negative Decimal")
    return int((amount_usd / CENT).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def _positive_usd(value: Any, field: str) -> Decimal:
    if not isinstance(value, Decimal) or not value.is_finite() or value <= 0:
        raise ValueError(f"{field} must be a positive finite Decimal")
    return value


def usage_ceiling_usd(subscription_paid_count: int) -> Decimal:
    """$50 in month one (only the first $9.99 paid), $200 from the second paid
    subscription invoice. Usage-window invoices never count toward this."""
    if (isinstance(subscription_paid_count, bool)
            or not isinstance(subscription_paid_count, int) or subscription_paid_count < 0):
        raise ValueError("subscription_paid_count must be a non-negative integer")
    return MONTH_ONE_CEILING_USD if subscription_paid_count <= 1 else STANDARD_CEILING_USD


def _origin_of(url: Any) -> Optional[str]:
    if not isinstance(url, str) or not 1 <= len(url) <= MAX_URL or "\\" in url:
        return None
    if any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in url):
        return None
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return None
    host = (parts.hostname or "").lower()
    if parts.scheme not in ("https", "http") or not host:
        return None
    if parts.username is not None or parts.password is not None:
        return None
    if parts.scheme == "http" and host not in ("localhost", "127.0.0.1"):
        return None
    default_port = 443 if parts.scheme == "https" else 80
    netloc = host if port in (None, default_port) else f"{host}:{port}"
    return f"{parts.scheme}://{netloc}"


def allowed_checkout_origins() -> frozenset:
    origins = set()
    for part in os.environ.get(ALLOWED_ORIGINS_ENV, "").split(","):
        origin = _origin_of(part.strip())
        if origin is not None:
            origins.add(origin)
    return frozenset(origins)


def validate_redirect_url(url: Any, field: str) -> str:
    """Fail closed: the URL's origin must be in LEAF_STUDIO_CHECKOUT_ALLOWED_ORIGINS."""
    origin = _origin_of(url)
    if origin is None or origin not in allowed_checkout_origins():
        raise CheckoutRefused(f"{field} origin is not allowed")
    return url


def checkout_preflight(plan: Any, success_url: Any, cancel_url: Any, *,
                       api_key: Optional[str] = None) -> Tuple[str, str]:
    """Validate a checkout request before any database or Stripe access.

    Returns ``(price_id, api_key)``. CheckoutRefused is a 422, StripeUnavailable
    a 503.
    """
    if plan not in PLANS:
        raise CheckoutRefused("plan must be studio_byok or studio_usage")
    validate_redirect_url(success_url, "success_url")
    validate_redirect_url(cancel_url, "cancel_url")
    return price_id(plan), resolve_api_key(api_key)


# --------------------------------------------------------------------------- #
# Stripe REST seam (never called inside a database transaction)
# --------------------------------------------------------------------------- #
def _default_http(method: str, url: str, **kwargs: Any):
    import requests

    return requests.request(method, url, **kwargs)


def _stripe_post(path: str, params: Sequence[Tuple[str, str]], *, api_key: str,
                 idempotency_key: Optional[str] = None,
                 http: Optional[Callable[..., Any]] = None) -> Dict[str, Any]:
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/x-www-form-urlencoded",
    }
    if idempotency_key is not None:
        headers["Idempotency-Key"] = idempotency_key
    caller = http or _default_http
    try:
        response = caller("POST", STRIPE_API_BASE + path, headers=headers,
                          data=list(params), timeout=HTTP_TIMEOUT_S)
        status = int(response.status_code)
    except Exception as exc:  # noqa: BLE001 - transport failure fails closed
        _logger.warning("studio stripe request failed: %s %s", type(exc).__name__, path)
        raise StripeUnavailable("stripe request failed") from None
    if status == 402:
        # Fails closed: every 402 is a payment failure (StripeCardDeclined),
        # a card_error and every other invalid_request_error code included
        # (invoice_payment_intent_requires_action, billing_invalid_mandate,
        # ...), and so is an unreadable body. Only type invalid_request_error
        # with code "missing" (no payment method on the Customer or the
        # Invoice; no charge attempted) is StripePaymentMethodMissing.
        try:
            error = response.json().get("error")
        except Exception:  # noqa: BLE001 - an unreadable body stays a decline
            error = None
        if (isinstance(error, dict) and error.get("type") == "invalid_request_error"
                and error.get("code") == "missing"):
            raise StripePaymentMethodMissing(status)
        raise StripeCardDeclined(status)
    if status >= 500 or status in (409, 429):
        # Retryable: an in-flight idempotent twin, rate limiting or an outage.
        raise StripeUnavailable(f"stripe answered HTTP {status}")
    if not 200 <= status < 300:
        if status == 400 and path == "/v1/checkout/sessions":
            try:
                error = response.json().get("error")
            except Exception:  # noqa: BLE001 - an unreadable body stays a plain refusal
                error = None
            if isinstance(error, dict) and error.get("type") == "invalid_request_error":
                raise CheckoutValidationError(status)
        raise StripeRequestError(status)
    try:
        body = response.json()
    except Exception:  # noqa: BLE001
        raise StripeUnavailable("stripe response unreadable") from None
    if not isinstance(body, dict):
        raise StripeUnavailable("stripe response unreadable")
    return body


# Clock for read deadlines (a seam: tests replace it).
_monotonic = time.monotonic


def _read_timeout(deadline: Optional[float]) -> Tuple[float, float]:
    """HTTP_TIMEOUT_S capped by the time left before ``deadline`` (a
    _monotonic() instant). Fails closed: no time left raises
    StripeUnavailable before any request is made."""
    if deadline is None:
        return HTTP_TIMEOUT_S
    left = deadline - _monotonic()
    if left <= 0:
        _logger.warning("studio stripe read deadline exceeded")
        raise StripeUnavailable("stripe read deadline exceeded")
    return (min(HTTP_TIMEOUT_S[0], left), min(HTTP_TIMEOUT_S[1], left))


def _stripe_get(path: str, *, api_key: str, params: Optional[Mapping[str, Any]] = None,
                http: Optional[Callable[..., Any]] = None,
                deadline: Optional[float] = None) -> Dict[str, Any]:
    """Read-only GET; any transport, status or body failure, or no time left
    before ``deadline`` (_read_timeout), is StripeUnavailable."""
    timeout = _read_timeout(deadline)
    try:
        response = (http or _default_http)(
            "GET", STRIPE_API_BASE + path, params=dict(params or {}),
            headers={"Authorization": f"Bearer {api_key}"}, timeout=timeout,
            allow_redirects=False)
        body = response.json() if int(response.status_code) == 200 else None
    except Exception as exc:  # noqa: BLE001 - transport failure fails closed
        _logger.warning("studio stripe read failed: %s %s", type(exc).__name__, path)
        raise StripeUnavailable("stripe read failed") from None
    if not isinstance(body, dict):
        raise StripeUnavailable("stripe read unavailable")
    return body


def _window_objects(path: str, params: Mapping[str, Any], window_id: str, *, api_key: str,
                    http: Optional[Callable[..., Any]], deadline: float) -> List[Dict[str, Any]]:
    """Every object listed at ``path`` (filtered by ``params``) whose own
    metadata invoice_window_id is ``window_id``: the adopt-by-metadata lookup
    that keeps an expired idempotency key (Stripe prunes them after 24 h) from
    ever creating a second invoice or invoice item for one window.

    Follows has_more with starting_after, at most STRIPE_LIST_PAGES pages of
    STRIPE_LIST_PAGE_LIMIT, each read bounded by ``deadline``. Never called
    while a database transaction is open. Fails closed: any read failure, a
    malformed page, a missing cursor or a list past the bound raises
    StripeUnavailable, so absence is concluded only from a complete listing."""
    found: List[Dict[str, Any]] = []
    after: Optional[str] = None
    for _page in range(STRIPE_LIST_PAGES):
        query: Dict[str, Any] = dict(params, limit=STRIPE_LIST_PAGE_LIMIT)
        if after is not None:
            query["starting_after"] = after
        page = _stripe_get(path, api_key=api_key, params=query, http=http, deadline=deadline)
        data, more = page.get("data"), page.get("has_more")
        if (page.get("object") != "list" or not isinstance(data, list)
                or not isinstance(more, bool) or len(data) > STRIPE_LIST_PAGE_LIMIT):
            raise StripeUnavailable("stripe list unreadable")
        found.extend(obj for obj in data
                     if isinstance(obj, dict) and _own_meta(obj, "invoice_window_id") == window_id)
        if not more:
            return found
        last = data[-1] if data else None
        after = _stripe_id(last.get("id")) if isinstance(last, dict) else None
        if after is None:
            raise StripeUnavailable("stripe list cursor unreadable")
    raise StripeUnavailable("stripe list exceeds the read bound")


def _lookup_since(created_epoch: Any) -> int:
    """created[gte] for an adopt lookup: the window row's creation less the
    clock-skew margin. A missing or malformed value fails closed."""
    if isinstance(created_epoch, bool) or not isinstance(created_epoch, (int, Decimal)):
        raise StripeUnavailable("window creation time unreadable")
    return max(0, int(created_epoch) - LOOKUP_CLOCK_SKEW_S)


def _adoptable_item(item: Mapping[str, Any], cents: int) -> Optional[str]:
    """The id of an existing invoice item that carries exactly this window's
    charge (integer ``amount`` and usd), else None (needs review)."""
    amount = item.get("amount")
    if type(amount) is not int or amount != cents or item.get("currency") != "usd":
        return None
    return _stripe_id(item.get("id"))


def _stripe_delete(path: str, *, api_key: str, idempotency_key: Optional[str] = None,
                   http: Optional[Callable[..., Any]] = None) -> Dict[str, Any]:
    """DELETE with _stripe_post's error mapping; a 404 is already deleted."""
    headers = {"Authorization": f"Bearer {api_key}"}
    if idempotency_key is not None:
        headers["Idempotency-Key"] = idempotency_key
    caller = http or _default_http
    try:
        response = caller("DELETE", STRIPE_API_BASE + path, headers=headers,
                          timeout=HTTP_TIMEOUT_S)
        status = int(response.status_code)
    except Exception as exc:  # noqa: BLE001 - transport failure fails closed
        _logger.warning("studio stripe request failed: %s %s", type(exc).__name__, path)
        raise StripeUnavailable("stripe request failed") from None
    if status == 404:
        return {"already_deleted": True}
    if status >= 500 or status in (409, 429):
        raise StripeUnavailable(f"stripe answered HTTP {status}")
    if not 200 <= status < 300:
        raise StripeRequestError(status)
    try:
        body = response.json()
    except Exception:  # noqa: BLE001
        raise StripeUnavailable("stripe response unreadable") from None
    if not isinstance(body, dict):
        raise StripeUnavailable("stripe response unreadable")
    return body



# --------------------------------------------------------------------------- #
# Transactions (this module owns the boundary; no HTTP inside)
# --------------------------------------------------------------------------- #
def _require_idle(conn: Any) -> None:
    if conn.info.transaction_status != pq.TransactionStatus.IDLE:
        raise RuntimeError("studio stripe needs an idle connection; it owns the transaction")


class _Tx:
    """``with _Tx(conn) as cur``: one committed transaction with a dict cursor."""

    def __init__(self, conn: Any):
        _require_idle(conn)
        self._conn = conn
        self._tx = conn.transaction()
        self._cur = None

    def __enter__(self):
        self._tx.__enter__()
        self._cur = self._conn.cursor(row_factory=dict_row)
        return self._cur

    def __exit__(self, *exc):
        self._cur.close()
        return self._tx.__exit__(*exc)


# --------------------------------------------------------------------------- #
# Checkout
# --------------------------------------------------------------------------- #
def checkout_terms_gate(*, auto_renew_accepted: Any, terms_version: Optional[str],
                        privacy_version: Optional[str]) -> Tuple[str, str]:
    """The legal gates that need no database: current versions, then the
    separate auto-renewal consent. -> (terms_version, privacy_version) in force.
    Raises ``studio_legal.TermsRequiredError`` (409) before any Stripe call."""
    versions = studio_legal.validate_versions(terms_version, privacy_version)
    if auto_renew_accepted is not True:
        raise studio_legal.TermsRequiredError(studio_legal.AUTO_RENEW_REQUIRED_MESSAGE)
    return versions


_CHECKOUT_COLUMNS = (
    "stripe_customer, status, plan, stripe_subscription_id, checkout_attempt, checkout_digest, "
    "checkout_expires, checkout_session, checkout_subscription"
)


def _checkout_account(cur: Any, org: Any, *, lock: bool = False) -> Dict[str, Any]:
    suffix = " FOR UPDATE" if lock else ""
    row = cur.execute(f"SELECT {_CHECKOUT_COLUMNS} FROM studio_accounts WHERE org_id = %s{suffix}",
                      (org,)).fetchone()
    if row is None:
        raise LedgerInconsistent("studio account missing at checkout")
    # Read after the row lock: a deletion committed while this waited is seen.
    if cur.execute("SELECT 1 FROM studio_account_deletions WHERE org_id = %s AND purge_org "
                   "AND status IN ('scheduled', 'purging') LIMIT 1", (org,)).fetchone():
        raise SubscriptionConflict("This workspace is scheduled for deletion. "
                                   "Cancel the deletion in Account before subscribing.")
    # Match Account's subscription eligibility, even for a stale browser tab.
    if row["status"] not in ("inactive", "canceled"):
        raise SubscriptionConflict("This workspace already has a subscription. "
                                   "Reopen Account and select Manage billing to review it.")
    return row


def _checkout_generation(cur: Any, org: Any) -> int:
    # Use a transaction lock, never a session lock on a pooled connection.
    # The immutable checkout count also catches a winner that committed
    # while this request was provisioning its Stripe customer.
    locked = cur.execute(
        "SELECT pg_try_advisory_xact_lock(hashtextextended(%s, 0)) AS acquired",
        (f"studio-checkout:{org}",)).fetchone()
    if not locked["acquired"]:
        raise SubscriptionConflict("Checkout is already starting for this workspace. "
                                   "Check your other tabs or try again shortly.")
    return cur.execute(
        "SELECT count(*) AS sessions FROM studio_terms_acceptances "
        "WHERE principal_kind = 'org' AND principal_id = %s AND context = 'checkout'",
        (str(org),)).fetchone()["sessions"]


_ABSENT = ""  # history proved no session exists for the attempt


def _recover_session_id(row: Mapping[str, Any], org: uuid.UUID, key: str,
                        http: Optional[Callable[..., Any]]) -> Optional[str]:
    """Find a lost response's session on one complete, customer-scoped page.
    -> session id, _ABSENT when the page holds none for the attempt, or None
    when the history is ambiguous (never a release)."""
    customer = row["stripe_customer"]
    page = _stripe_get("/v1/checkout/sessions", api_key=key, http=http, params={
        "customer": customer, "limit": 100,
        "created[gte]": max(0, row["checkout_expires"] - CHECKOUT_TTL_S - CHECKOUT_SKEW_S)})
    data = page.get("data")
    if page.get("object") != "list" or page.get("has_more") is not False or not isinstance(data, list):
        raise StripeUnavailable("checkout history incomplete")
    matches = []
    for item in data:
        if (not isinstance(item, dict) or item.get("object") != "checkout.session"
                or item.get("customer") != customer):
            raise StripeUnavailable("checkout history inconsistent")
        if _own_meta(item, "checkout_attempt") == row["checkout_attempt"]:
            matches.append(item)
    if not matches:
        return _ABSENT
    if len(matches) != 1 or _own_meta(matches[0], "org_id") != str(org):
        return None
    return _stripe_id(matches[0].get("id"))


_ENDED_SUBSCRIPTION_STATUSES = frozenset({"canceled", "incomplete_expired"})

_Reservation = Tuple[str, Optional[str], Optional[str]]


def _confirmed_expiry(row: Mapping[str, Any], org: uuid.UUID, key: str,
                      http: Optional[Callable[..., Any]]) -> Optional[_Reservation]:
    """-> (attempt, stored session, stored subscription) once Stripe confirms the
    reserved checkout can never fund a live subscription, else None. An expired
    unpaid session qualifies; a complete one only when Stripe reports its
    subscription ended, never on payment alone. Runs outside every transaction."""
    attempt, session, bound = (row["checkout_attempt"], row["checkout_session"],
                               row["checkout_subscription"])
    customer, now = row["stripe_customer"], int(time.time())
    if not attempt or not customer or now < row["checkout_expires"]:
        return None
    confirmed = (attempt, session, bound)
    if session is None:
        found = _recover_session_id(row, org, key, http)
        if found == _ABSENT:
            # No session was ever created, and none can be: expires_at is past.
            settled = bound is None and now >= row["checkout_expires"] + CHECKOUT_SKEW_S
            return confirmed if settled else None
        if not found:
            return None
        session = found
    if not re.fullmatch(r"cs_[A-Za-z0-9_]+", session):
        raise StripeUnavailable("invalid stored checkout reference")
    obj = _stripe_get("/v1/checkout/sessions/" + session, api_key=key, http=http)
    if (obj.get("id") != session or obj.get("object") != "checkout.session"
            or obj.get("mode") != "subscription" or obj.get("customer") != customer
            or _own_meta(obj, "org_id") != str(org) or _own_meta(obj, "checkout_attempt") != attempt):
        return None
    if (obj.get("status") == "expired" and obj.get("payment_status") == "unpaid"
            and obj.get("subscription", False) is None and bound is None):
        return confirmed
    subscription = _stripe_id(obj.get("subscription"))
    if (obj.get("status") != "complete" or subscription is None
            or not subscription.startswith("sub_") or bound not in (None, subscription)):
        return None
    sub = _stripe_get("/v1/subscriptions/" + subscription, api_key=key, http=http)
    if (sub.get("id") == subscription and sub.get("object") == "subscription"
            and _stripe_id(sub.get("customer")) == customer
            and sub.get("status") in _ENDED_SUBSCRIPTION_STATUSES):
        return confirmed
    return None


def _reserve_checkout(cur: Any, org: uuid.UUID, current: Mapping[str, Any], digest: str,
                      expired: Optional[_Reservation]) -> Tuple[str, int]:
    """Commit one durable attempt per workspace before any session request.
    A retry with the same digest reuses its Idempotency-Key and expires_at."""
    now = int(time.time())
    attempt, expires = current["checkout_attempt"], current["checkout_expires"]
    # Replace only the exact state Stripe confirmed; any webhook since then wins.
    if attempt and expired == (attempt, current["checkout_session"],
                               current["checkout_subscription"]):
        attempt = None
    if attempt:
        if current["checkout_digest"] != digest or now >= expires:
            raise SubscriptionConflict("A checkout is already pending for this workspace. "
                                       "Finish it, or try again after it expires.")
    else:
        attempt, expires = uuid.uuid4().hex, now + CHECKOUT_TTL_S
        cur.execute("UPDATE studio_accounts SET checkout_attempt = %s, checkout_digest = %s, "
                    "checkout_expires = %s, checkout_session = NULL, "
                    "checkout_subscription = NULL, checkout_unresolved = 0 WHERE org_id = %s",
                    (attempt, digest, expires, org))
    # Count before sending: a timeout or crash may hide a payable session.
    cur.execute("UPDATE studio_accounts SET checkout_unresolved = checkout_unresolved + 1 "
                "WHERE org_id = %s AND checkout_session IS NULL", (org,))
    return attempt, expires


def _release_rejected_checkout(conn: Any, org: uuid.UUID, attempt: str) -> None:
    """Stripe rejected this request outright. Release the reservation only when
    no other request for the attempt can still have opened a session."""
    with _Tx(conn) as cur:
        left = cur.execute(
            "UPDATE studio_accounts SET checkout_unresolved = checkout_unresolved - 1 "
            "WHERE org_id = %s AND checkout_attempt = %s AND checkout_session IS NULL "
            "AND checkout_subscription IS NULL AND checkout_unresolved > 0 "
            "RETURNING checkout_unresolved", (org, attempt)).fetchone()
        if left is not None and left["checkout_unresolved"] == 0:
            cur.execute("UPDATE studio_accounts SET checkout_attempt = NULL, checkout_digest = NULL, "
                        "checkout_expires = NULL WHERE org_id = %s AND checkout_attempt = %s",
                        (org, attempt))


def create_checkout_session(conn: Any, org_id: Any, plan: str, *, success_url: str,
                            cancel_url: str, terms_accepted: Any, auto_renew_accepted: Any,
                            terms_version: Optional[str] = None,
                            privacy_version: Optional[str] = None,
                            ip_hash: Optional[str] = None, actor_binding_id: Any = None,
                            http: Optional[Callable[..., Any]] = None,
                            api_key: Optional[str] = None) -> Dict[str, str]:
    """Create a Stripe subscription Checkout Session for one $9.99/mo plan.

    Money/legal invariant: no Stripe call runs unless the current versions,
    ``auto_renew_accepted is True`` and either ``terms_accepted is True`` or a
    stored current acceptance hold, and no checkout URL is returned unless the
    ``context='checkout'`` acceptance row naming the session is committed.
    One reservation per workspace: a second, different checkout is refused
    until the pending one is paid, expires, or Stripe rejects it."""
    org = _org_uuid(org_id)
    terms, privacy = checkout_terms_gate(auto_renew_accepted=auto_renew_accepted,
                                         terms_version=terms_version,
                                         privacy_version=privacy_version)
    price, key = checkout_preflight(plan, success_url, cancel_url, api_key=api_key)
    if terms_accepted is not True and not studio_legal.has_current_acceptance(
            conn, principal_kind="org", principal_id=str(org)):
        raise studio_legal.TermsRequiredError(CHECKOUT_TERMS_REQUIRED_MESSAGE)
    with _Tx(conn) as cur:
        generation = _checkout_generation(cur, org)
        cur.execute("INSERT INTO studio_accounts (org_id) VALUES (%s) "
                    "ON CONFLICT (org_id) DO NOTHING", (org,))
        row = _checkout_account(cur, org)
    customer = row["stripe_customer"]
    if customer is None:
        created = _stripe_post("/v1/customers", [("metadata[org_id]", str(org))],
                               api_key=key, idempotency_key=f"cust:{org}", http=http)
        customer = _stripe_id(created.get("id"))
        if customer is None:
            raise StripeUnavailable("stripe customer response has no id")
        with _Tx(conn) as cur:
            cur.execute("UPDATE studio_accounts SET stripe_customer = %s, updated_at = now() "
                        "WHERE org_id = %s AND stripe_customer IS NULL", (customer, org))
            row = _checkout_account(cur, org)
        customer = row["stripe_customer"]
        if customer is None:
            raise LedgerInconsistent("studio account lost its stripe customer")
    fields = [
        ("mode", "subscription"),
        ("customer", customer),
        ("line_items[0][price]", price),
        ("line_items[0][quantity]", "1"),
        ("success_url", success_url),
        ("cancel_url", cancel_url),
        ("metadata[org_id]", str(org)),
        ("metadata[plan]", plan),
        ("subscription_data[metadata][org_id]", str(org)),
        ("subscription_data[metadata][plan]", plan),
        ("metadata[terms_version]", terms),
        ("metadata[privacy_version]", privacy),
        ("metadata[auto_renew_accepted]", "true"),
        ("subscription_data[metadata][terms_version]", terms),
        ("subscription_data[metadata][privacy_version]", privacy),
        ("subscription_data[metadata][auto_renew_accepted]", "true"),
        ("subscription_data[description]", _SUBSCRIPTION_DESCRIPTIONS[plan]),
    ]
    expired = _confirmed_expiry(row, org, key, http)
    with _Tx(conn) as cur:
        if _checkout_generation(cur, org) != generation:
            raise SubscriptionConflict("Another checkout just opened for this workspace. "
                                       "Check your other tabs before trying again.")
        reserved = _checkout_account(cur, org, lock=True)
        if reserved["stripe_customer"] != customer:
            raise LedgerInconsistent("studio account changed its stripe customer")
        identity = [reserved["stripe_subscription_id"], reserved["plan"], reserved["status"],
                    str(actor_binding_id), fields]
        digest = hashlib.sha256(json.dumps(identity, separators=(",", ":")).encode()).hexdigest()
        attempt, expires = _reserve_checkout(cur, org, reserved, digest, expired)
    fields += [("metadata[checkout_attempt]", attempt), ("expires_at", str(expires))]
    try:
        with _Tx(conn) as cur:
            if _checkout_generation(cur, org) != generation:
                raise SubscriptionConflict("Another checkout just opened for this workspace. "
                                           "Check your other tabs before trying again.")
            if _checkout_account(cur, org)["stripe_customer"] != customer:
                raise LedgerInconsistent("studio account changed its stripe customer")
            session = _stripe_post("/v1/checkout/sessions", fields, api_key=key,
                                   idempotency_key=f"studio-checkout:{attempt}", http=http)
            url = session.get("url")
            session_id = _stripe_id(session.get("id"))
            if not isinstance(url, str) or not url.startswith("https://") or session_id is None:
                raise StripeUnavailable("stripe checkout response is incomplete")
            # A webhook may have changed access while Stripe was responding.
            current = _checkout_account(cur, org, lock=True)
            if (current["checkout_attempt"] != attempt or int(time.time()) >= expires
                    or any(current[k] != reserved[k] for k in (
                        "stripe_customer", "stripe_subscription_id", "plan", "status"))):
                raise SubscriptionConflict("Billing changed while checkout was starting. "
                                           "Refresh billing before trying again.")
            cur.execute("UPDATE studio_accounts SET checkout_session = %s, checkout_unresolved = 0 "
                        "WHERE org_id = %s AND (checkout_session IS NULL OR checkout_session = %s)",
                        (session_id, org, session_id))
            if cur.rowcount != 1:
                raise SubscriptionConflict("Checkout changed. Refresh billing before trying again.")
            studio_legal.record_acceptance(
                cur, principal_kind="org", principal_id=str(org), context="checkout",
                terms_version=terms, privacy_version=privacy, auto_renew_accepted=True,
                ip_hash=ip_hash, actor_binding_id=actor_binding_id,
                stripe_checkout_session_id=session_id)
    except CheckoutValidationError:
        _release_rejected_checkout(conn, org, attempt)
        raise
    return {"checkout_url": url, "session_id": session_id}


# --------------------------------------------------------------------------- #
# Customer Portal (manage payment methods, invoices, online cancellation)
# --------------------------------------------------------------------------- #
def portal_preflight(return_url: Any, *,
                     api_key: Optional[str] = None) -> Tuple[str, Optional[str]]:
    """Validate a portal request before any database or Stripe access.

    Returns ``(api_key, portal_configuration_id or None)``. A return URL whose
    origin is not allow-listed is CheckoutRefused (422); a missing or refused
    live key, or a malformed configuration id, is StripeUnavailable (503).
    """
    validate_redirect_url(return_url, "return_url")
    key = resolve_api_key(api_key)
    configuration = os.environ.get(PORTAL_CONFIG_ENV, "").strip()
    if not configuration:
        return key, None
    if not _STRIPE_ID.fullmatch(configuration):
        raise StripeUnavailable("stripe portal configuration is invalid")
    return key, configuration


def create_portal_session(conn: Any, org_id: Any, *, return_url: str,
                          http: Optional[Callable[..., Any]] = None,
                          api_key: Optional[str] = None) -> Dict[str, str]:
    """Create a Stripe Customer Portal session for the org's stored customer.

    Money invariant: the customer is read only from ``studio_accounts`` (never
    from the caller) and is never created here; an org without one raises
    NoBillingCustomer before any Stripe call. The read transaction commits
    before the Stripe request.
    """
    org = _org_uuid(org_id)
    key, configuration = portal_preflight(return_url, api_key=api_key)
    with _Tx(conn) as cur:
        row = cur.execute("SELECT stripe_customer FROM studio_accounts WHERE org_id = %s",
                          (org,)).fetchone()
    customer = row["stripe_customer"] if row else None
    if customer is None:
        raise NoBillingCustomer("no billing customer for this organization")
    params = [("customer", customer), ("return_url", return_url)]
    if configuration is not None:
        params.append(("configuration", configuration))
    session = _stripe_post("/v1/billing_portal/sessions", params, api_key=key, http=http)
    url = session.get("url")
    session_id = _stripe_id(session.get("id"))
    if (not isinstance(url, str) or not url.startswith("https://") or len(url) > MAX_URL
            or session_id is None):
        raise StripeUnavailable("stripe portal response is incomplete")
    return {"portal_url": url, "session_id": session_id}


# --------------------------------------------------------------------------- #
# Offboarding
# --------------------------------------------------------------------------- #
def cancel_subscription_for_offboard(conn: Any, org_id: Any, *,
                                     http: Optional[Callable[..., Any]] = None,
                                     api_key: Optional[str] = None) -> Dict[str, Any]:
    """Cancel the org's subscription now, best effort. -> one offboarding step.

    A Stripe failure is reported in the step and never raised: an outage must
    not block an erasure the customer asked for.
    """
    org = _org_uuid(org_id)
    step = "stripe_subscription_cancel"
    account = None
    with _Tx(conn) as cur:
        present = cur.execute("SELECT to_regclass('studio_accounts') IS NOT NULL AS present"
                              ).fetchone()["present"]
        if present:
            account = cur.execute("SELECT stripe_subscription_id, status FROM studio_accounts "
                                  "WHERE org_id = %s", (org,)).fetchone()
    if (account is None or account["stripe_subscription_id"] is None
            or account["status"] == "canceled"):
        return {"step": step, "status": "not_applicable", "count": 0,
                "detail": "no active subscription"}
    sub_id = account["stripe_subscription_id"]
    try:
        if not _STRIPE_ID.fullmatch(sub_id):
            raise StripeRequestError(400)  # never build a URL from a malformed id
        key = resolve_api_key(api_key)
        _stripe_delete(f"/v1/subscriptions/{sub_id}", api_key=key,
                       idempotency_key=f"offboard-cancel:{org}:{sub_id}", http=http)
    except (StripeUnavailable, StripeRequestError) as exc:
        _logger.warning("studio stripe offboard cancel failed: %s", type(exc).__name__)
        return {"step": step, "status": "failed", "count": 0,
                "detail": f"stripe_cancel_failed:{type(exc).__name__}"}
    with _Tx(conn) as cur:
        cur.execute("UPDATE studio_accounts SET status = 'canceled', updated_at = now() "
                    "WHERE org_id = %s", (org,))
    return {"step": step, "status": "completed", "count": 1, "detail": sub_id}


# --------------------------------------------------------------------------- #
# Webhook signature
# --------------------------------------------------------------------------- #
def verify_webhook_signature(raw_body: bytes, sig_header: str, secret: str, *,
                             now: Optional[int] = None,
                             tolerance_s: int = WEBHOOK_TOLERANCE_S) -> None:
    """Raise SignatureError unless one ``v1`` HMAC-SHA256 matches within tolerance."""
    if not isinstance(raw_body, (bytes, bytearray)):
        raise SignatureError("body must be bytes")
    if not isinstance(secret, str) or not secret:
        raise SignatureError("signing secret missing")
    if (not isinstance(sig_header, str) or not sig_header
            or len(sig_header) > MAX_SIGNATURE_HEADER):
        raise SignatureError("signature header missing")
    timestamp: Optional[int] = None
    candidates: List[str] = []
    for item in sig_header.split(","):
        name, sep, value = item.strip().partition("=")
        if not sep:
            raise SignatureError("signature header malformed")
        if name == "t":
            if timestamp is not None or not _SIG_TIMESTAMP.fullmatch(value):
                raise SignatureError("signature header malformed")
            timestamp = int(value)
        elif name == "v1" and _SIG_V1.fullmatch(value):
            candidates.append(value)
    if timestamp is None or not candidates:
        raise SignatureError("signature header malformed")
    current = int(time.time()) if now is None else int(now)
    if abs(current - timestamp) > tolerance_s:
        raise SignatureError("signature timestamp outside tolerance")
    expected = hmac.new(secret.encode("utf-8"), f"{timestamp}.".encode("ascii") + bytes(raw_body),
                        hashlib.sha256).hexdigest()
    if not any(hmac.compare_digest(expected, candidate) for candidate in candidates):
        raise SignatureError("signature mismatch")


# --------------------------------------------------------------------------- #
# Webhook event parsing
# --------------------------------------------------------------------------- #
def _event_object(event: Mapping[str, Any]) -> Dict[str, Any]:
    data = event.get("data")
    obj = data.get("object") if isinstance(data, dict) else None
    return obj if isinstance(obj, dict) else {}


def _metadata_maps(obj: Mapping[str, Any]) -> Iterator[Mapping[str, Any]]:
    meta = obj.get("metadata")
    if isinstance(meta, dict):
        yield meta
    parent = obj.get("parent")
    holders = (obj.get("subscription_details"),
               parent.get("subscription_details") if isinstance(parent, dict) else None)
    for holder in holders:
        if isinstance(holder, dict) and isinstance(holder.get("metadata"), dict):
            yield holder["metadata"]


def _meta(obj: Mapping[str, Any], key: str) -> Optional[str]:
    for meta in _metadata_maps(obj):
        value = meta.get(key)
        if isinstance(value, str) and value:
            return value
    return None


def _own_meta(obj: Mapping[str, Any], key: str) -> Optional[str]:
    meta = obj.get("metadata")
    value = meta.get(key) if isinstance(meta, dict) else None
    return value if isinstance(value, str) and value else None


def _subscription_ref(obj: Mapping[str, Any]) -> Optional[str]:
    found = _stripe_id(obj.get("subscription"))
    if found is None and isinstance(obj.get("parent"), dict):
        details = obj["parent"].get("subscription_details")
        if isinstance(details, dict):
            found = _stripe_id(details.get("subscription"))
    return found


def _timestamp(value: Any) -> Optional[datetime]:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 < value < 32503680000:
        return None
    return datetime.fromtimestamp(value, timezone.utc)


def _invoice_period_end(obj: Mapping[str, Any]) -> Optional[datetime]:
    ends: List[int] = []
    lines = obj.get("lines")
    data = lines.get("data") if isinstance(lines, dict) else None
    if isinstance(data, list):
        for line in data[:MAX_INVOICE_LINES]:
            period = line.get("period") if isinstance(line, dict) else None
            end = period.get("end") if isinstance(period, dict) else None
            if _timestamp(end) is not None:
                ends.append(end)
    return _timestamp(max(ends)) if ends else None


def _subscription_items(obj: Mapping[str, Any]) -> List[Mapping[str, Any]]:
    items = obj.get("items")
    data = items.get("data") if isinstance(items, dict) else None
    return [item for item in data[:MAX_INVOICE_LINES] if isinstance(item, dict)] \
        if isinstance(data, list) else []


def _subscription_plan(obj: Mapping[str, Any]) -> Optional[str]:
    by_price = {os.environ.get(env, "").strip(): plan for plan, env in PRICE_ENV.items()}
    by_price.pop("", None)
    for item in _subscription_items(obj):
        price = _stripe_id(item.get("price"))
        if price is not None and price in by_price:
            return by_price[price]
    plan = _meta(obj, "plan")
    return plan if plan in PLANS else None


def _subscription_period_end(obj: Mapping[str, Any]) -> Optional[datetime]:
    found = _timestamp(obj.get("current_period_end"))
    if found is not None:
        return found
    ends = [item.get("current_period_end") for item in _subscription_items(obj)
            if _timestamp(item.get("current_period_end")) is not None]
    return _timestamp(max(ends)) if ends else None


def _renewal_ref(obj: Mapping[str, Any], subscription: str) -> Optional[str]:
    """A deterministic key for an upcoming renewal invoice (preview ids may be absent)."""
    invoice_id = _stripe_id(obj.get("id"))
    if invoice_id is not None:
        return invoice_id
    for field in ("period_end", "next_payment_attempt"):
        stamp = obj.get(field)
        if _timestamp(stamp) is not None:
            return f"{subscription}_{stamp}"
    return None


# --------------------------------------------------------------------------- #
# Webhook state transitions (inside the event's transaction; no HTTP)
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class _Attach:
    window_id: str
    customer: str
    subscription: str
    amount_usd: Decimal
    # A replayed attach (window row created at this epoch) first adopts an
    # item Stripe already holds for the window; a first attach has none.
    replay_since: Optional[int] = None


@dataclass(frozen=True)
class _Outcome:
    body: Dict[str, Any]
    attach: Optional[_Attach] = None
    # A past_due org with failed threshold windows: handle_webhook_event runs
    # recovery (_recover_after_commit) once this event's transaction commits.
    recover: Optional[uuid.UUID] = None


def _ignored(reason: str) -> _Outcome:
    return _Outcome({"received": True, "ignored": True, "reason": reason})


def _find_account(cur: Any, obj: Mapping[str, Any], *, lock: bool = True,
                  create_from_metadata: bool = False) -> Optional[Dict[str, Any]]:
    suffix = " FOR UPDATE" if lock else ""
    # A tombstoned org (offboard.py) never gets an account or Stripe ids back.
    live = (" AND NOT EXISTS (SELECT 1 FROM orgs o WHERE o.org_id = studio_accounts.org_id "
            "AND o.status = 'deleted')")
    customer = _stripe_id(obj.get("customer"))
    if customer is not None:
        row = cur.execute(f"SELECT {_ACCOUNT_COLUMNS} FROM studio_accounts "
                          f"WHERE stripe_customer = %s{live}{suffix}", (customer,)).fetchone()
        if row is not None:
            return row
    org = _uuid_or_none(_meta(obj, "org_id"))
    if org is None:
        return None
    if create_from_metadata:
        cur.execute("INSERT INTO studio_accounts (org_id) SELECT org_id FROM orgs "
                    "WHERE org_id = %s AND status <> 'deleted' "
                    "ON CONFLICT (org_id) DO NOTHING", (org,))
    row = cur.execute(f"SELECT {_ACCOUNT_COLUMNS} FROM studio_accounts "
                      f"WHERE org_id = %s{live}{suffix}", (org,)).fetchone()
    if row is not None and customer is not None and row["stripe_customer"] not in (None, customer):
        # Metadata names an account bound to another customer: never cross-wire.
        return None
    return row


def _has_failed_usage_invoice(cur: Any, org: uuid.UUID) -> bool:
    """True while a usage window of ``org`` is failed. Only 'failed' blocks:
    'pending', 'paid' and 'forgiven' (voided in Stripe, _on_invoice_released)
    never hold the account past_due."""
    return cur.execute("SELECT 1 FROM studio_usage_invoices WHERE org_id = %s "
                       "AND status = 'failed' LIMIT 1", (org,)).fetchone() is not None


def _invoice_line_refs(invoice: Mapping[str, Any]) -> Tuple[List[str], List[str]]:
    """-> (invoice item ids, invoice_window_id metadata) on ``invoice``'s own
    lines, bounded by MAX_RENEWAL_INVOICE_LINES. Reads both Stripe line shapes
    (``invoice_item`` and ``parent.invoice_item_details.invoice_item``).
    Fails closed: a missing list, a malformed entry or a malformed field
    contributes nothing, so it binds no window and never widens a settle.
    Webhook delivery always passes the invoice's complete lines
    (_with_renewal_lines reads them before the event's transaction)."""
    items: List[str] = []
    windows: List[str] = []
    lines = invoice.get("lines")
    data = lines.get("data") if isinstance(lines, dict) else None
    if not isinstance(data, list):
        return items, windows
    for line in data[:MAX_RENEWAL_INVOICE_LINES]:
        if not isinstance(line, dict):
            continue
        parent = line.get("parent")
        details = parent.get("invoice_item_details") if isinstance(parent, dict) else None
        for ref in (line.get("invoice_item"),
                    details.get("invoice_item") if isinstance(details, dict) else None):
            found = _stripe_id(ref)
            if found is not None:
                items.append(found)
        window = _own_meta(line, "invoice_window_id")
        if window is not None:
            windows.append(window)
    return items, windows


def _set_renewal_windows(cur: Any, org: uuid.UUID, status: str,
                         invoice: Mapping[str, Any]) -> None:
    """Settle or fail this org's renewal windows that sit on a subscription
    cycle ``invoice``'s own lines (matched by invoice item id or
    invoice_window_id line metadata), and no other window.

    Payment moves those windows, pending or failed, to paid: a declined
    renewal Stripe later collects clears its window, so the failed-usage check
    stops forcing past_due. Failure moves those windows, pending only, to
    failed. A window whose item sits on another invoice is never touched by
    this one, so its usage is collected (or fails) on its own invoice and a
    paying customer is never left past_due by a window no invoice settles.
    ``invoice`` carries its complete lines (_with_renewal_lines), so a decline
    is never passed silently. A paid or forgiven window is never billed
    again: _pending_renewal_attach and _claim_unbilled take only pending
    windows and unstamped usage. Neither move ever touches a forgiven window.
    """
    if status not in ("paid", "failed"):
        raise ValueError("renewal window status must be paid or failed")
    items, windows = _invoice_line_refs(invoice)
    if status == "failed":
        cur.execute(
            "UPDATE studio_usage_invoices SET status = 'failed' "
            "WHERE org_id = %s AND status = 'pending' "
            "AND strpos(invoice_window_id, ':renewal:') > 0 "
            "AND (stripe_invoice_item_id = ANY(%s::text[]) "
            "OR invoice_window_id = ANY(%s::text[]))",
            (org, items, windows))
        return
    cur.execute(
        "UPDATE studio_usage_invoices SET status = 'paid', paid_at = now() "
        "WHERE org_id = %s AND strpos(invoice_window_id, ':renewal:') > 0 "
        "AND status IN ('pending', 'failed') AND (stripe_invoice_item_id = ANY(%s::text[]) "
        "OR invoice_window_id = ANY(%s::text[]))",
        (org, items, windows))


_CLEAR_CHECKOUT = ("checkout_attempt = NULL, checkout_digest = NULL, checkout_expires = NULL, "
                   "checkout_session = NULL, checkout_subscription = NULL")


def _on_checkout_expired(cur: Any, obj: Mapping[str, Any]) -> _Outcome:
    """Release the workspace reservation once Stripe expires its unpaid session."""
    if (obj.get("mode") != "subscription" or obj.get("status") != "expired"
            or obj.get("payment_status") != "unpaid" or obj.get("subscription")):
        return _ignored("not an expired unpaid subscription checkout")
    org = _uuid_or_none(_own_meta(obj, "org_id"))
    attempt = _own_meta(obj, "checkout_attempt")
    customer = _stripe_id(obj.get("customer"))
    session = _stripe_id(obj.get("id"))
    if org is None or not attempt or customer is None or session is None:
        return _ignored("missing checkout identity")
    cur.execute(f"UPDATE studio_accounts SET {_CLEAR_CHECKOUT} WHERE org_id = %s "
                "AND stripe_customer = %s AND checkout_attempt = %s "
                "AND (checkout_session IS NULL OR checkout_session = %s) "
                "AND checkout_subscription IS NULL AND status IN ('inactive', 'canceled')",
                (org, customer, attempt, session))
    return _Outcome({"received": True, "released": cur.rowcount == 1})


def _on_async_checkout_paid(cur: Any, obj: Mapping[str, Any], *,
                            live: frozenset = frozenset(),
                            ended: frozenset = frozenset()) -> _Outcome:
    """A delayed payment method settled; only a reserved attempt may activate,
    and only on a subscription Stripe reports live (``live``, as in
    _on_checkout_completed). Same attempt, mismatch and liveness checks."""
    if not _own_meta(obj, "checkout_attempt") or obj.get("payment_status") != "paid":
        return _ignored("unmatched asynchronous payment")
    return _on_checkout_completed(cur, obj, live=live, ended=ended)


def _checkout_mismatch(cur: Any, account: Mapping[str, Any], obj: Mapping[str, Any],
                       settled: frozenset) -> Optional[str]:
    """Bind a completion to the workspace reservation. -> an ignore reason, or
    None after settling or binding the reserved attempt. A paid completion
    settles only when its subscription is in ``settled`` (Stripe reported it
    live or ended); a paid one still past_due, unpaid, incomplete or paused
    binds like an unpaid one, so the reservation outlives it."""
    attempt = _own_meta(obj, "checkout_attempt")
    ref = _subscription_ref(obj)
    org = account["org_id"]
    if account["status"] == "canceled" and ref and account["stripe_subscription_id"] == ref:
        # The subscription this attempt created already ended: release its
        # reservation, but never reactivate the account.
        cur.execute(f"UPDATE studio_accounts SET {_CLEAR_CHECKOUT} WHERE org_id = %s "
                    "AND checkout_attempt = %s AND (checkout_session IS NULL OR checkout_session = %s) "
                    "AND (checkout_subscription IS NULL OR checkout_subscription = %s)",
                    (org, attempt, _stripe_id(obj.get("id")), ref))
        return "checkout subscription already canceled"
    pending = cur.execute("SELECT checkout_attempt, checkout_session, checkout_subscription "
                          "FROM studio_accounts WHERE org_id = %s", (org,)).fetchone()
    if pending["checkout_session"] and pending["checkout_session"] != _stripe_id(obj.get("id")):
        return "different checkout session"
    if pending["checkout_subscription"] and pending["checkout_subscription"] != ref:
        return "different pending subscription"
    same_owner = (_own_meta(obj, "org_id") == str(org) and bool(account["stripe_customer"])
                  and _stripe_id(obj.get("customer")) == account["stripe_customer"])
    if not pending["checkout_attempt"] and not attempt:
        # A session opened before reservations existed. On an inactive account
        # it binds its subscription (the completion records it), so a later
        # deletion of that subscription is never ignored as stale.
        if (account["stripe_subscription_id"] and account["stripe_subscription_id"] != ref
                and account["status"] != "canceled"
                and not (account["status"] == "inactive" and ref and same_owner)):
            return "obsolete checkout"
        return None
    if pending["checkout_attempt"] != attempt or not same_owner or not ref:
        return "checkout does not match pending attempt"
    if obj.get("payment_status") == "paid" and ref in settled:
        cur.execute(f"UPDATE studio_accounts SET {_CLEAR_CHECKOUT} "
                    "WHERE org_id = %s AND checkout_attempt = %s", (org, attempt))
    else:
        cur.execute("UPDATE studio_accounts SET checkout_subscription = %s "
                    "WHERE org_id = %s AND checkout_attempt = %s", (ref, org, attempt))
    return None


def _on_checkout_completed(cur: Any, obj: Mapping[str, Any], *,
                           live: frozenset = frozenset(),
                           ended: frozenset = frozenset()) -> _Outcome:
    """``live``: subscription ids confirmed active or trialing with a paid
    latest invoice before this transaction (handle_webhook_event); the default
    (empty) fails closed and never activates.
    ``ended``: ids Stripe reported canceled or incomplete_expired."""
    if obj.get("mode") != "subscription":
        return _ignored("not a subscription checkout")
    # A reserved attempt names an account checkout already created; never create one.
    account = _find_account(cur, obj,
                            create_from_metadata=not _own_meta(obj, "checkout_attempt"))
    if account is None:
        return _ignored("unknown account")
    mismatch = _checkout_mismatch(cur, account, obj, live | ended)
    if mismatch is not None:
        return _ignored(mismatch)
    plan = _meta(obj, "plan")
    plan = plan if plan in PLANS else account["plan"]
    paid = obj.get("payment_status") == "paid"
    current = account["status"]
    subscription = _subscription_ref(obj)
    if current == "past_due":
        # A checkout never clears a failed renewal or a failed usage invoice;
        # only the payment that settles the debt (invoice.paid) or Stripe's own
        # subscription status may move the account off past_due.
        status = "past_due"
    elif (current == "canceled" and subscription is not None
          and subscription == account["stripe_subscription_id"]):
        # This very subscription was already recorded as ended (its deletion
        # arrived first): a late completion never revives it.
        status = "canceled"
    elif paid and _has_failed_usage_invoice(cur, account["org_id"]):
        status = "past_due"
    elif paid and subscription in live:
        # Activation is only from inactive; a canceled account resets to
        # inactive first, so a paid re-subscription activates it. Only a
        # subscription Stripe reports active or trialing may activate.
        status = "active"
    elif current == "canceled":
        status = "inactive"
    else:
        status = current
    cur.execute(
        "UPDATE studio_accounts SET stripe_customer = COALESCE(%s, stripe_customer), "
        "stripe_subscription_id = COALESCE(%s, stripe_subscription_id), plan = %s, "
        "status = %s, updated_at = now() WHERE org_id = %s",
        (_stripe_id(obj.get("customer")), _subscription_ref(obj), plan, status,
         account["org_id"]))
    return _Outcome({"received": True, "status": status})


def _on_invoice_paid(cur: Any, obj: Mapping[str, Any], *,
                     live: frozenset = frozenset()) -> _Outcome:
    account = _find_account(cur, obj)
    if account is None:
        return _ignored("unknown account")
    org = account["org_id"]
    window = _own_meta(obj, "invoice_window_id")
    if window is not None:
        # One of our usage invoices: mark its window paid once, whichever path
        # lands first. It never counts toward the subscription tier. A forgiven
        # window (voided in Stripe) is terminal and stays forgiven. Moving a
        # FAILED window to paid (an asynchronous settle after a recovery /pay
        # answered open, or Stripe collecting it later) runs the liveness gate
        # a forgiving void runs (_promote_if_clear, ``live`` read before this
        # transaction by handle_webhook_event): a past_due account returns to
        # active only when its subscription is live with its latest invoice
        # settled and no failed window remains, so it never clears a failed
        # renewal's past_due.
        prior = cur.execute(
            "SELECT status FROM studio_usage_invoices WHERE invoice_window_id = %s "
            "AND org_id = %s FOR UPDATE", (window, org)).fetchone()
        row = cur.execute(
            "UPDATE studio_usage_invoices SET status = 'paid', "
            "stripe_invoice_id = COALESCE(stripe_invoice_id, %s), paid_at = now() "
            "WHERE invoice_window_id = %s AND org_id = %s "
            "AND status IN ('pending', 'failed') "
            "RETURNING invoice_window_id",
            (_stripe_id(obj.get("id")), window, org)).fetchone()
        status = account["status"]
        if row is not None and prior is not None and prior["status"] == "failed":
            status = _promote_if_clear(cur, account, live)
        return _Outcome({"received": True, "status": status, "counted": False,
                         "window_paid": row is not None})
    reason = obj.get("billing_reason")
    if reason == _PRORATION_BILLING_REASON:
        # Plan-change proration: refresh period_end only. Never counts toward the
        # ceiling tier and never changes status (the plan follows
        # customer.subscription.updated).
        cur.execute("UPDATE studio_accounts SET period_end = COALESCE(%s, period_end), "
                    "updated_at = now() WHERE org_id = %s", (_invoice_period_end(obj), org))
        return _Outcome({"received": True, "status": account["status"], "counted": False})
    if reason not in _SUBSCRIPTION_BILLING_REASONS:
        return _Outcome({"received": True, "status": account["status"], "counted": False})
    period_end = _invoice_period_end(obj)
    if reason == "subscription_cycle":
        _set_renewal_windows(cur, org, "paid", obj)
    subscription, recorded = _subscription_ref(obj), account["stripe_subscription_id"]
    # A subscription the account does not track yet: record it when the account
    # tracks none, or when the recorded one ended (canceled) and this one is
    # live, so its later deletion is never ignored as stale.
    fresh = subscription is not None and subscription != recorded and (
        recorded is None or (account["status"] == "canceled" and subscription in live))
    if account["status"] == "canceled" and not fresh:
        status = "canceled"
    elif _has_failed_usage_invoice(cur, org):
        status = "past_due"
    elif subscription not in live or (recorded not in (None, subscription) and not fresh):
        # Paid, but Stripe does not report the subscription active or trialing
        # (canceled, incomplete_expired, unpaid, ...), or it is not the one this
        # account tracks: never promote. The account keeps its status until its
        # completion or customer.subscription.updated says so.
        status = account["status"]
    else:
        status = "active"
    cur.execute(
        "UPDATE studio_accounts SET subscription_paid_count = subscription_paid_count + 1, "
        "period_end = COALESCE(%s, period_end), status = %s, "
        "stripe_subscription_id = COALESCE(%s, stripe_subscription_id), updated_at = now() "
        "WHERE org_id = %s",
        (period_end, status, subscription if fresh else None, org))
    return _Outcome({"received": True, "status": status, "counted": True})


def _on_invoice_payment_failed(cur: Any, obj: Mapping[str, Any], *,
                               fail_windows: bool = True) -> _Outcome:
    """A decline sets past_due (canceled stays canceled). ``fail_windows``
    False (a decline Stripe reports on an invoice it has since marked
    uncollectible, handle_webhook_event) applies the status only and moves no
    window to failed: invoice.marked_uncollectible already released the
    window, and failing it again would restore a past_due no later paid
    renewal clears. Only a pending window is ever moved to failed, so a
    forgiven window (voided in Stripe) stays forgiven even when a decline
    arrives late and Stripe's status read is stale."""
    account = _find_account(cur, obj)
    if account is None:
        return _ignored("unknown account")
    org = account["org_id"]
    window = _own_meta(obj, "invoice_window_id")
    if fail_windows and window is not None:
        cur.execute(
            "UPDATE studio_usage_invoices SET status = 'failed', "
            "stripe_invoice_id = COALESCE(stripe_invoice_id, %s) "
            "WHERE invoice_window_id = %s AND org_id = %s AND status = 'pending'",
            (_stripe_id(obj.get("id")), window, org))
    elif fail_windows and obj.get("billing_reason") == "subscription_cycle":
        _set_renewal_windows(cur, org, "failed", obj)
    status = "canceled" if account["status"] == "canceled" else "past_due"
    cur.execute("UPDATE studio_accounts SET status = %s, updated_at = now() WHERE org_id = %s",
                (status, org))
    return _Outcome({"received": True, "status": status})


_RELEASE_RENEWAL_MATCH = (
    "WHERE org_id = %s AND strpos(invoice_window_id, ':renewal:') > 0 AND status IN {} "
    "AND (stripe_invoice_item_id = ANY(%s::text[]) OR invoice_window_id = ANY(%s::text[])) "
    "RETURNING invoice_window_id")
# The only statuses a void forgives. 'paid' is settled and 'forgiven' is
# terminal: no path moves a forgiven window to any other status.
_FORGIVABLE_STATUSES = "('pending', 'failed')"


def _on_invoice_released(cur: Any, obj: Mapping[str, Any], *, voided: bool,
                         live: frozenset = frozenset()) -> _Outcome:
    """invoice.voided (``voided``) or invoice.marked_uncollectible.

    Operator decision 2026-12-16: a manual void in Stripe FORGIVES the usage
    on that invoice, and that usage is never billed again.

    * voided, threshold usage invoice (its own invoice_window_id metadata):
      this org's window with that id (matched by window id and org, as
      invoice.paid matches it, never by the recorded invoice id, so a void of
      a revision forgives the window its original billed), pending or failed,
      moves to 'forgiven' (migration 0150).
    * voided, subscription_cycle renewal invoice: the renewal windows on its
      own complete lines (_with_renewal_lines), pending or failed, move to
      'forgiven'.

    A forgiven window keeps its usage stamped (_claim_unbilled never claims
    it again) and keeps its Stripe item and invoice ids. No resume, re-send or
    attach path selects it (maybe_invoice_unbilled_usage and
    _pending_renewal_attach take only pending windows), and no path moves it
    to another status: every status UPDATE names the statuses it moves from,
    and none names 'forgiven'.

    Account status: forgiving removes that window's failed-window block
    (_has_failed_usage_invoice counts failed only). A void that forgave at
    least one window returns a past_due account to active only through the
    liveness gate customer.subscription.updated uses: the account's recorded
    subscription is in ``live`` (read before this transaction: active or
    trialing with its latest invoice settled, and a void latest invoice
    counts as settled), the account has paid a subscription invoice
    (subscription_paid_count >= 1), no checkout is still bound unpaid to that
    subscription, and no failed window remains. Without that the status is
    unchanged: an inactive (never paid) or canceled account is never
    activated by a void.

    A void of an invoice that has been revised (latest_revision set) is an
    edit, not a forgive, and changes nothing: Stripe voids the original
    itself when a revision is finalized, the revision copies its lines and
    metadata, and the revision's own payment settles the window. A revision
    with no later revision (from_invoice set, latest_revision null) is the
    live end of its chain: voiding it is the operator forgiving the usage. A
    re-sent invoice never carries from_invoice.

    * marked_uncollectible (written off; Stripe may still collect it) is not
      a void. A threshold window is unchanged, so a written-off threshold
      window keeps blocking until the operator voids its invoice (which
      forgives it). A renewal window it failed returns to pending with its
      item kept and its usage still stamped, so it is never billed twice and
      a later invoice.paid on this invoice settles it to paid.

    No studio_usage_invoices row is ever deleted: windows are retained
    financial records (offboard.py). Every write is scoped to this account's
    org.
    """
    window = _own_meta(obj, "invoice_window_id")
    if window is None and obj.get("billing_reason") != "subscription_cycle":
        return _ignored("not a usage or renewal invoice")
    if window is not None and not voided:
        return _ignored("usage invoice window unchanged")
    if voided and obj.get("latest_revision"):
        return _ignored("invoice revised")
    account = _find_account(cur, obj)
    if account is None:
        return _ignored("unknown account")
    org = account["org_id"]
    if window is not None:
        if _stripe_id(obj.get("id")) is None:
            return _ignored("usage invoice has no id")
        forgiven = cur.execute(
            "UPDATE studio_usage_invoices SET status = 'forgiven' "
            "WHERE org_id = %s AND invoice_window_id = %s "
            "AND strpos(invoice_window_id, ':renewal:') = 0 "
            f"AND status IN {_FORGIVABLE_STATUSES} RETURNING invoice_window_id",
            (org, window)).fetchall()
        return _after_forgive(cur, account, len(forgiven), live)
    items, windows = _invoice_line_refs(obj)
    if voided:
        forgiven = cur.execute(
            "UPDATE studio_usage_invoices SET status = 'forgiven' "
            + _RELEASE_RENEWAL_MATCH.format(_FORGIVABLE_STATUSES),
            (org, items, windows)).fetchall()
        return _after_forgive(cur, account, len(forgiven), live)
    released = cur.execute(
        "UPDATE studio_usage_invoices SET status = 'pending' "
        + _RELEASE_RENEWAL_MATCH.format("('failed')"),
        (org, items, windows)).fetchall()
    return _Outcome({"received": True, "status": account["status"], "released": len(released)})


def _after_forgive(cur: Any, account: Mapping[str, Any], forgiven: int,
                   live: frozenset) -> _Outcome:
    """The outcome of a void that forgave ``forgiven`` windows of ``account``.
    Promotes past_due to active only when the void forgave at least one window
    and the liveness gate of customer.subscription.updated holds: the recorded
    subscription is in ``live`` (handle_webhook_event reads it before this
    transaction; empty fails closed), subscription_paid_count >= 1, no checkout
    is bound unpaid to it, and no failed window remains. Any other status,
    inactive (never paid) and canceled included, is never changed here."""
    status = _promote_if_clear(cur, account, live) if forgiven > 0 else account["status"]
    return _Outcome({"received": True, "status": status, "forgiven": forgiven})


def _promote_if_clear(cur: Any, account: Mapping[str, Any], live: frozenset) -> str:
    """The liveness gate that returns a past_due ``account`` (read FOR UPDATE
    in this transaction) to active once a usage window it failed was settled
    (forgiven by a void, paid by a recovery retry, or paid by invoice.paid
    after an asynchronous settle): the recorded
    subscription is in ``live`` (read before this transaction; empty fails
    closed), subscription_paid_count >= 1, no checkout is bound unpaid to it,
    and no failed window remains. -> the account's status afterwards. Any
    other status, inactive (never paid) and canceled included, is unchanged."""
    org, status = account["org_id"], account["status"]
    subscription = account["stripe_subscription_id"]
    if (status == "past_due" and subscription is not None
            and subscription in live and account["subscription_paid_count"] >= 1):
        pending = cur.execute("SELECT checkout_subscription FROM studio_accounts "
                              "WHERE org_id = %s", (org,)).fetchone()
        if (pending["checkout_subscription"] != subscription
                and not _has_failed_usage_invoice(cur, org)):
            cur.execute("UPDATE studio_accounts SET status = 'active', updated_at = now() "
                        "WHERE org_id = %s AND status = 'past_due'", (org,))
            status = "active"
    return status


def _on_subscription_changed(cur: Any, obj: Mapping[str, Any], *, deleted: bool,
                             live: frozenset = frozenset()) -> _Outcome:
    """``live``: as in _on_checkout_completed; an update to active needs it."""
    account = _find_account(cur, obj)
    if account is None:
        return _ignored("unknown account")
    subscription = _stripe_id(obj.get("id"))
    current = account["stripe_subscription_id"]
    org = account["org_id"]
    pending = cur.execute("SELECT checkout_attempt, checkout_expires, checkout_subscription "
                          "FROM studio_accounts WHERE org_id = %s", (org,)).fetchone()
    if current is not None and subscription != current:
        ended = deleted or _SUBSCRIPTION_STATUS.get(obj.get("status")) == "canceled"
        # Inactive counts only while a reserved checkout's completion is still
        # outstanding (an unpaid completion binds checkout_subscription, and its
        # payment-pending subscription is never displaced) and the reservation
        # has not expired (with the same skew as _confirmed_expiry, so a
        # completion made just before expiry may still arrive late).
        expires = pending["checkout_expires"]
        awaiting = (account["status"] == "inactive" and pending["checkout_attempt"]
                    and pending["checkout_subscription"] is None
                    and (expires is None or int(time.time()) < expires + CHECKOUT_SKEW_S))
        if (not ended or subscription is None
                or not (account["status"] == "canceled" or awaiting)):
            return _ignored("not the current subscription")
        # The account's recorded subscription is not live, so this ended one
        # belongs to a newer checkout whose completion has not landed yet.
        # Bind it as canceled so that completion (or its invoice.paid) can
        # never activate it. A live or payment-pending account is never
        # touched, so a stale event for an older subscription cancels nothing.
        cur.execute("UPDATE studio_accounts SET stripe_subscription_id = %s, status = 'canceled', "
                    "updated_at = now() WHERE org_id = %s AND status IN ('canceled', 'inactive')",
                    (subscription, org))
        return _Outcome({"received": True, "status": "canceled"})
    if deleted:
        status = "canceled"
        plan = account["plan"]
        period_end = None
    else:
        mapped = _SUBSCRIPTION_STATUS.get(obj.get("status"))
        status = mapped or account["status"]
        if account["status"] == "canceled" and current is not None:
            # canceled and incomplete_expired are terminal in Stripe: a stale
            # or replayed update for the recorded subscription never revives it.
            status = "canceled"
        elif status == "active" and (subscription not in live
                                     or account["subscription_paid_count"] < 1
                                     or pending["checkout_subscription"] == subscription):
            # Never promote unless Stripe confirms the subscription live (active
            # or trialing with its latest invoice paid), the account has paid a
            # subscription invoice, and no checkout is still bound unpaid to it.
            # This holds from past_due too: a failed first ACH debit moves an
            # inactive account to past_due, and Stripe reports the subscription
            # active while that payment processes. First activation comes only
            # from a paid completion, async_payment_succeeded or invoice.paid.
            # Past this guard an update also returns past_due to active: the
            # subscription is live with its latest invoice settled, the account
            # has paid before, and it is not a checkout still bound unpaid
            # (unless a failed usage window remains, checked below).
            status = account["status"]
        if status == "active" and _has_failed_usage_invoice(cur, org):
            status = "past_due"
        plan = _subscription_plan(obj) or account["plan"]
        period_end = _subscription_period_end(obj)
    cur.execute(
        "UPDATE studio_accounts SET status = %s, plan = %s, "
        "period_end = COALESCE(%s, period_end), "
        "stripe_subscription_id = COALESCE(stripe_subscription_id, %s), updated_at = now() "
        "WHERE org_id = %s",
        (status, plan, period_end, subscription, org))
    if subscription and status == "canceled":
        # An unpaid checkout's subscription ended: release its reservation.
        cur.execute(f"UPDATE studio_accounts SET {_CLEAR_CHECKOUT} "
                    "WHERE org_id = %s AND checkout_subscription = %s", (org, subscription))
    # A subscription update is how a new card reaches the subscription (the
    # Customer Portal): a past_due account with failed threshold windows
    # retries them once this event commits.
    recover = org if not deleted and _needs_recovery(cur, org, status) else None
    return _Outcome({"received": True, "status": status}, recover=recover)


def _failed_threshold_windows(cur: Any, org: uuid.UUID) -> List[Dict[str, Any]]:
    """This org's oldest failed threshold windows with a recorded invoice, at
    most RECOVERY_SCAN_LIMIT (bounded): what _recover_failed_window retries."""
    return cur.execute(
        "SELECT invoice_window_id, amount_usd, stripe_invoice_id "
        "FROM studio_usage_invoices WHERE org_id = %s AND status = 'failed' "
        "AND stripe_invoice_id IS NOT NULL "
        "AND strpos(invoice_window_id, ':renewal:') = 0 "
        "ORDER BY created_at, invoice_window_id LIMIT %s",
        (org, RECOVERY_SCAN_LIMIT)).fetchall()


def _needs_recovery(cur: Any, org: uuid.UUID, status: str) -> bool:
    """True only for a past_due account holding a failed threshold window with
    a recorded invoice. Recovery never runs for an active, inactive or
    canceled account."""
    return status == "past_due" and cur.execute(
        "SELECT 1 FROM studio_usage_invoices WHERE org_id = %s AND status = 'failed' "
        "AND stripe_invoice_id IS NOT NULL AND strpos(invoice_window_id, ':renewal:') = 0 "
        "LIMIT 1", (org,)).fetchone() is not None


def _on_payment_method_changed(cur: Any, obj: Mapping[str, Any], *,
                               customer_field: str) -> _Outcome:
    """customer.updated (``customer_field`` "id": a new invoice default) or
    payment_method.attached ("customer": a card added). Handled only as far
    as recovery needs: a past_due account with failed threshold windows
    retries them once the event commits; anything else is ignored."""
    customer = _stripe_id(obj.get(customer_field))
    if customer is None:
        return _ignored("no customer")
    account = cur.execute("SELECT org_id, status FROM studio_accounts WHERE stripe_customer = %s",
                          (customer,)).fetchone()
    if account is None:
        return _ignored("unknown account")
    if not _needs_recovery(cur, account["org_id"], account["status"]):
        return _ignored("nothing to recover")
    return _Outcome({"received": True, "status": account["status"], "recovery": True},
                    recover=account["org_id"])


def _claim_unbilled(cur: Any, org: uuid.UUID, window_id: str,
                    accept: Callable[[Decimal, int], bool], *,
                    skip_existing: bool) -> Optional[Decimal]:
    """Lock this org's measured, unbilled Leaf usage and stamp a pending window.

    Returns the window amount, or None when ``accept(total, rows)`` declines or
    (``skip_existing``) the window already exists. Runs inside the caller's
    transaction after the studio_accounts row lock.
    """
    rows = cur.execute(
        "SELECT event_id, usd FROM studio_usage_events WHERE principal_kind = 'org' "
        "AND principal_id = %s AND payer = 'leaf_usage' AND source = 'turn_usage' "
        "AND invoiced_window_id IS NULL "
        "ORDER BY created_at, event_id LIMIT %s FOR UPDATE",
        (str(org), MAX_INVOICE_EVENTS)).fetchall()
    total = sum((row["usd"] for row in rows), Decimal("0"))
    if not rows or total <= 0 or not accept(total, len(rows)):
        return None
    conflict = " ON CONFLICT (invoice_window_id) DO NOTHING" if skip_existing else ""
    inserted = cur.execute(
        "INSERT INTO studio_usage_invoices (invoice_window_id, org_id, amount_usd, status) "
        f"VALUES (%s, %s, %s, 'pending'){conflict} RETURNING invoice_window_id",
        (window_id, org, total)).fetchone()
    if inserted is None:
        return None
    ids = [row["event_id"] for row in rows]
    stamped = cur.execute(
        "UPDATE studio_usage_events SET invoiced_window_id = %s "
        "WHERE event_id = ANY(%s) AND invoiced_window_id IS NULL", (window_id, ids))
    if stamped.rowcount != len(ids):
        raise LedgerInconsistent("unbilled usage rows changed while locked")
    return total


def _renewal_window(org: uuid.UUID, obj: Mapping[str, Any],
                    account: Mapping[str, Any]) -> Optional[Tuple[str, str]]:
    subscription = _subscription_ref(obj) or account["stripe_subscription_id"]
    if subscription is None:
        return None
    ref = _renewal_ref(obj, subscription)
    return None if ref is None else (f"{org}:renewal:{ref}", subscription)


def _on_invoice_upcoming(cur: Any, obj: Mapping[str, Any]) -> _Outcome:
    account = _find_account(cur, obj)
    if account is None:
        return _ignored("unknown account")
    if account["plan"] != "studio_usage" or account["stripe_customer"] is None:
        return _Outcome({"received": True, "attached": False})
    org = account["org_id"]
    window = _renewal_window(org, obj, account)
    if window is None:
        return _Outcome({"received": True, "attached": False})
    window_id, subscription = window
    amount = _claim_unbilled(cur, org, window_id, lambda total, _rows: to_cents(total) >= 1,
                             skip_existing=True)
    if amount is None:
        return _Outcome({"received": True, "attached": False})
    return _Outcome({"received": True},
                    _Attach(window_id, account["stripe_customer"], subscription, amount))


def _verified_window(cur: Any, org: uuid.UUID, window_id: str, amount: Decimal) -> bool:
    """Retry only when measured costs support the original Stripe amount."""
    verified = cur.execute(
        "SELECT COALESCE(SUM(usd), 0) AS total FROM studio_usage_events "
        "WHERE principal_kind = 'org' AND principal_id = %s AND payer = 'leaf_usage' "
        "AND source = 'turn_usage' AND invoiced_window_id = %s",
        (str(org), window_id)).fetchone()["total"]
    if verified != amount:
        # A previous release could stamp an estimate. Preserve the window for
        # review. Changing the amount would also change an idempotent request.
        _logger.error("Studio usage invoice needs review: measured costs differ from window")
        return False
    return True


def _pending_renewal_attach(conn: Any, obj: Mapping[str, Any]) -> Optional[_Attach]:
    """On a replayed invoice.upcoming, the window whose Stripe attach never landed."""
    with _Tx(conn) as cur:
        account = _find_account(cur, obj, lock=False)
        if account is None or account["stripe_customer"] is None:
            return None
        window = _renewal_window(account["org_id"], obj, account)
        if window is None:
            return None
        row = cur.execute(
            "SELECT amount_usd, extract(epoch FROM created_at)::bigint AS created_epoch "
            "FROM studio_usage_invoices WHERE invoice_window_id = %s "
            "AND org_id = %s AND status = 'pending' AND stripe_invoice_item_id IS NULL",
            (window[0], account["org_id"])).fetchone()
        if row is None or not _verified_window(cur, account["org_id"], window[0], row["amount_usd"]):
            return None
    return _Attach(window[0], account["stripe_customer"], window[1], row["amount_usd"],
                   replay_since=row["created_epoch"])


def _attach_renewal(conn: Any, attach: _Attach, *, http: Optional[Callable[..., Any]],
                    api_key: Optional[str]) -> Tuple[int, Dict[str, Any]]:
    """Attach the renewal window's invoice item, then stamp its id. A replay
    (``attach.replay_since``) first lists the customer's invoice items created
    since the window and adopts the one whose metadata names the window,
    whatever the age of the idempotency key, so a late replay never creates a
    second item. No database transaction is open during any Stripe call."""
    cents = to_cents(attach.amount_usd)
    try:
        key = resolve_api_key(api_key)
        item: Optional[Dict[str, Any]] = None
        if attach.replay_since is not None:
            found = _window_objects(
                "/v1/invoiceitems",
                {"customer": attach.customer, "created[gte]": _lookup_since(attach.replay_since)},
                attach.window_id, api_key=key, http=http,
                deadline=_monotonic() + PRE_TX_READ_DEADLINE_S)
            if len(found) > 1 or (found and _adoptable_item(found[0], cents) is None):
                # Two items, or one with another charge: never stamp or add one.
                _logger.error("Studio renewal usage window needs review: Stripe holds %d "
                              "invoice items for it", len(found))
                return 200, {"received": True, "attached": False}
            item = found[0] if found else None
        if item is None:
            item = _stripe_post("/v1/invoiceitems", [
                ("customer", attach.customer),
                ("subscription", attach.subscription),
                ("amount", str(cents)),
                ("currency", "usd"),
                ("description", USAGE_DESCRIPTION),
                ("metadata[invoice_window_id]", attach.window_id),
            ], api_key=key, idempotency_key=attach.window_id, http=http)
    except (StripeUnavailable, StripeRequestError):
        # Non-2xx makes Stripe redeliver; the replay path looks the item up
        # again, then retries this attach with the same idempotency key.
        return 503, {"detail": "stripe unavailable; retry"}
    item_id = _stripe_id(item.get("id"))
    if item_id is None:
        return 503, {"detail": "stripe unavailable; retry"}
    with _Tx(conn) as cur:
        cur.execute("UPDATE studio_usage_invoices SET stripe_invoice_item_id = %s "
                    "WHERE invoice_window_id = %s AND stripe_invoice_item_id IS NULL",
                    (item_id, attach.window_id))
    return 200, {"received": True, "attached": attach.window_id}


def _threshold_invoice_outcome(invoice: Mapping[str, Any]) -> Optional[str]:
    """The window status Stripe's view of its recorded threshold invoice
    implies: 'paid' when paid, 'forgiven' when voided (operator decision
    2026-12-16: a manual void forgives, never re-billed), else None (draft,
    open or processing, uncollectible, a void in a revision chain, anything
    unknown): the window stays pending and its webhooks decide it."""
    status = invoice.get("status")
    if status == "paid":
        return "paid"
    if status == "void" and not (invoice.get("latest_revision") or invoice.get("from_invoice")):
        return "forgiven"
    return None


def _settle_threshold_window(conn: Any, org: uuid.UUID, window_id: str, amount: Decimal,
                             invoice: Mapping[str, Any], *, record: bool) -> Optional[Dict[str, Any]]:
    """Apply Stripe's status of ``invoice`` (already read, no Stripe call here)
    to the pending threshold window: record its id when ``record`` (an adopted
    invoice), then paid or forgiven per _threshold_invoice_outcome. One short
    transaction, compare-and-set on status 'pending' and on the recorded id, so
    a webhook or a concurrent caller that moved the window first wins. Account
    status is never changed (a paid usage window touches neither status nor
    subscription_paid_count; a void alone never activates)."""
    invoice_id = _stripe_id(invoice.get("id"))
    outcome = _threshold_invoice_outcome(invoice)
    if invoice_id is None or (outcome is None and not record):
        return None
    with _Tx(conn) as cur:
        cur.execute("SELECT org_id FROM studio_accounts WHERE org_id = %s FOR UPDATE", (org,))
        match = ("WHERE invoice_window_id = %s AND org_id = %s AND status = 'pending' "
                 "AND (stripe_invoice_id IS NULL OR stripe_invoice_id = %s) "
                 "RETURNING status")
        if outcome == "paid":
            row = cur.execute(
                "UPDATE studio_usage_invoices SET status = 'paid', "
                "stripe_invoice_id = COALESCE(stripe_invoice_id, %s), "
                "paid_at = COALESCE(paid_at, now()) " + match,
                (invoice_id, window_id, org, invoice_id)).fetchone()
        elif outcome == "forgiven":
            row = cur.execute(
                "UPDATE studio_usage_invoices SET status = 'forgiven', "
                "stripe_invoice_id = COALESCE(stripe_invoice_id, %s) " + match,
                (invoice_id, window_id, org, invoice_id)).fetchone()
        else:
            row = cur.execute(
                "UPDATE studio_usage_invoices SET "
                "stripe_invoice_id = COALESCE(stripe_invoice_id, %s) " + match,
                (invoice_id, window_id, org, invoice_id)).fetchone()
    if row is None:
        return None
    return {
        "invoice_window_id": window_id,
        "status": row["status"],
        "amount_usd": _usd_text(amount),
        "amount_cents": to_cents(amount),
        "stripe_invoice_id": invoice_id,
    }


def _reconcile_recorded_window(conn: Any, org: uuid.UUID, window_id: str, amount: Decimal,
                               invoice_id: str, *, api_key: str,
                               http: Optional[Callable[..., Any]]) -> Optional[Dict[str, Any]]:
    """A stale pending threshold window whose Stripe invoice id is recorded
    NEVER creates or pays anything: one bounded GET of that invoice (outside
    any transaction, under PRE_TX_READ_DEADLINE_S), then paid -> paid, void ->
    forgiven, anything else (open, processing ACH, uncollectible) -> nothing.
    A read failure, or a body that is not this window's invoice, changes
    nothing this round."""
    try:
        invoice = _stripe_get(f"/v1/invoices/{invoice_id}", api_key=api_key, http=http,
                              deadline=_monotonic() + PRE_TX_READ_DEADLINE_S)
    except StripeUnavailable:
        _logger.warning("studio usage window reconcile read failed; retrying next round")
        return None
    if (_stripe_id(invoice.get("id")) != invoice_id
            or _own_meta(invoice, "invoice_window_id") != window_id):
        _logger.error("Studio usage invoice needs review: Stripe invoice does not match its window")
        return None
    return _settle_threshold_window(conn, org, window_id, amount, invoice, record=False)


# Recovery: the scope that retries failed threshold windows. The invoice
# metadata key below lists the cards recovery already tried on that invoice
# (comma separated, at most _TRIED_METHODS_MAX characters, oldest dropped).
_TRIED_METHODS_META = "recovery_tried_payment_methods"
_TRIED_METHODS_MAX = 500  # Stripe's metadata value limit
# recover_locked_accounts processes at most this many orgs per call.
MAX_RECOVER_ACCOUNTS = 500


def _tried_methods(invoice: Mapping[str, Any]) -> List[str]:
    value = _own_meta(invoice, _TRIED_METHODS_META)
    return [m for m in value.split(",") if m] if value else []


def _record_tried_method(invoice_id: str, invoice: Mapping[str, Any], method: str, *,
                         api_key: str, http: Optional[Callable[..., Any]]) -> None:
    """Add ``method`` to the invoice's tried-card metadata after a recovery
    /pay with it did not pay the invoice at once (declined, no usable card,
    or processing), so recovery never tries that card on that invoice again,
    whatever the age of the per-card idempotency key. Best effort: a failure
    is logged, and the per-card key still replays the first result for 24 h.
    No database transaction is open."""
    tried = [m for m in _tried_methods(invoice) if m != method] + [method]
    while len(",".join(tried)) > _TRIED_METHODS_MAX and len(tried) > 1:
        tried.pop(0)
    try:
        _stripe_post(f"/v1/invoices/{invoice_id}",
                     [(f"metadata[{_TRIED_METHODS_META}]", ",".join(tried))],
                     api_key=api_key, http=http)
    except (StripeUnavailable, StripeRequestError) as exc:
        _logger.warning("studio usage recovery could not record a tried card: %s %s",
                        type(exc).__name__, invoice_id)


def _recover_failed_window(conn: Any, org: uuid.UUID, customer: str, subscription: Optional[str],
                           failed: Sequence[Mapping[str, Any]], *, api_key: str,
                           http: Optional[Callable[..., Any]]) -> Optional[Dict[str, Any]]:
    """Retry every failed threshold window in ``failed`` whose recorded
    invoice is still unpaid, in one pass. Callers pass only a past_due
    account (_needs_recovery): recovery never runs for an active, inactive or
    canceled one.

    Resolves the card (_usage_payment_method: the subscription's card, else
    the customer's invoice default) and the subscription's liveness, then
    reads the recorded invoices of ``failed`` (this org's oldest failed
    windows, at most RECOVERY_SCAN_LIMIT), all under one
    PRE_TX_READ_DEADLINE_S deadline, outside any transaction; a read failure
    stops the reads and only the invoices already read are acted on. A body
    that is not this window's invoice for this customer is skipped (logged
    for review). Then each window, oldest first:

    * paid in Stripe (a missed webhook): the window is settled paid.
    * draft or open, with a card resolved that recovery has not tried on this
      invoice (_tried_methods): paid once with payment_method set to it under
      idempotency key ``<window>:pay:<card>``. A card that did not pay at
      once (a decline, a 402 "missing", or processing) is recorded on the
      invoice (_record_tried_method) and never tried there again; a new card
      retries at once. After a decline or "missing" the card is not charged
      again this pass: it is recorded on every later unpaid invoice instead,
      so the same bad card never retries until the card changes. A
      processing payment is settled by its invoice.paid (_on_invoice_paid
      promotes) or invoice.payment_failed webhook.
    * no card resolved: nothing is charged (logged for review).

    Each paid window commits in its own short transaction and returns a
    past_due account to active only through _promote_if_clear (the gate a
    forgiving void uses), so the account unlocks when its last failed window
    settles and never while one remains. Any other invoice status (void: its
    invoice.voided forgives; uncollectible) is skipped. An outage on /pay
    stops the pass. -> None when no window moved, else the last window acted
    on with ``windows`` ({window id: "paid" | "failed"}); its status is
    "failed" exactly when this pass saw a decline."""
    deadline = _monotonic() + PRE_TX_READ_DEADLINE_S
    try:
        method, live = _usage_payment_method(customer, subscription, api_key=api_key, http=http,
                                             deadline=deadline)
    except StripeUnavailable:
        _logger.warning("studio usage window recovery read failed; retrying next round")
        return None
    read: List[Tuple[Mapping[str, Any], Dict[str, Any]]] = []
    for row in failed:
        try:
            invoice = _stripe_get(f"/v1/invoices/{row['stripe_invoice_id']}", api_key=api_key,
                                  http=http, deadline=deadline)
        except StripeUnavailable:
            _logger.warning("studio usage window recovery read failed; the rest retry next round")
            break
        if (_stripe_id(invoice.get("id")) != row["stripe_invoice_id"]
                or _own_meta(invoice, "invoice_window_id") != row["invoice_window_id"]
                or _stripe_id(invoice.get("customer")) != customer):
            _logger.error("Studio usage invoice needs review: Stripe invoice %s does not "
                          "match failed window %s", row["stripe_invoice_id"],
                          row["invoice_window_id"])
            continue
        read.append((row, invoice))
    results: List[Dict[str, Any]] = []
    no_card = declined = False
    for row, invoice in read:
        window_id, invoice_id = row["invoice_window_id"], row["stripe_invoice_id"]
        result = {
            "invoice_window_id": window_id,
            "status": "failed",
            "amount_usd": _usd_text(row["amount_usd"]),
            "amount_cents": to_cents(row["amount_usd"]),
            "stripe_invoice_id": invoice_id,
        }
        if invoice.get("status") != "paid":
            if invoice.get("status") not in _RECOVERABLE_INVOICE_STATUSES:
                continue
            if method is None:
                no_card = True
                continue
            if method in _tried_methods(invoice):
                _logger.warning("studio usage recovery skips window %s: card already tried",
                                window_id)
                continue
            if declined:
                # This card was just declined on an older window: never charged
                # again this pass, and recorded so no later trigger retries it.
                _record_tried_method(invoice_id, invoice, method, api_key=api_key, http=http)
                continue
            try:
                paid = _stripe_post(f"/v1/invoices/{invoice_id}/pay", [("payment_method", method)],
                                    api_key=api_key, idempotency_key=f"{window_id}:pay:{method}",
                                    http=http)
            except (StripeCardDeclined, StripePaymentMethodMissing) as exc:
                # A card was resolved, so "missing" is a collection failure too.
                _logger.warning("studio usage window recovery not collected (%s): window %s "
                                "stays failed", type(exc).__name__, window_id)
                _record_tried_method(invoice_id, invoice, method, api_key=api_key, http=http)
                declined = True
                results.append(result)
                continue
            except StripeUnavailable:
                _logger.warning("studio usage window recovery not settled: StripeUnavailable %s",
                                window_id)
                break
            except StripeRequestError as exc:
                _logger.warning("studio usage window recovery not settled: %s %s",
                                type(exc).__name__, window_id)
                continue
            if paid.get("status") != "paid":
                # Processing: the invoice.paid or invoice.payment_failed webhook decides it.
                _record_tried_method(invoice_id, invoice, method, api_key=api_key, http=http)
                continue
        with _Tx(conn) as cur:
            account = cur.execute(f"SELECT {_ACCOUNT_COLUMNS} FROM studio_accounts "
                                  "WHERE org_id = %s FOR UPDATE", (org,)).fetchone()
            cur.execute("UPDATE studio_usage_invoices SET status = 'paid', "
                        "paid_at = COALESCE(paid_at, now()) WHERE invoice_window_id = %s "
                        "AND org_id = %s AND status = 'failed' AND stripe_invoice_id = %s",
                        (window_id, org, invoice_id))
            # Stripe confirmed payment: even when the webhook settled the window
            # first, the account is unblocked once nothing else holds it.
            if account is not None:
                _promote_if_clear(cur, account, live)
        results.append(dict(result, status="paid"))
    if no_card:
        _logger.error("Studio usage invoice needs review: no payment method on subscription "
                      "%s or customer %s; failed windows of org %s not retried",
                      subscription, customer, org)
    if not results:
        return None
    head = next((r for r in results if r["status"] == "failed"), results[-1])
    return dict(head, windows={r["invoice_window_id"]: r["status"] for r in results})


def _recover_account(conn: Any, org: uuid.UUID, *, api_key: str,
                     http: Optional[Callable[..., Any]]) -> Optional[Dict[str, Any]]:
    """Recovery for one org: reads the account and its failed threshold
    windows in a short read transaction, then _recover_failed_window. Does
    nothing unless the account is past_due (never active, inactive or
    canceled) with a customer and a failed window to retry."""
    with _Tx(conn) as cur:
        account = cur.execute("SELECT status, stripe_customer, stripe_subscription_id "
                              "FROM studio_accounts WHERE org_id = %s", (org,)).fetchone()
        if (account is None or account["stripe_customer"] is None
                or account["status"] != "past_due"):
            return None
        failed = _failed_threshold_windows(cur, org)
    if not failed:
        return None
    return _recover_failed_window(conn, org, account["stripe_customer"],
                                  account["stripe_subscription_id"], failed,
                                  api_key=api_key, http=http)


def _recover_after_commit(conn: Any, org: uuid.UUID, *, http: Optional[Callable[..., Any]],
                          api_key: Optional[str]) -> None:
    """Best effort, after a webhook event committed (no transaction open):
    recovery for ``org`` (_recover_account). Never fails the webhook: any
    error is logged with its class and the org only, and the event stays
    applied (200)."""
    try:
        _recover_account(conn, org, api_key=resolve_api_key(api_key), http=http)
    except Exception as exc:  # noqa: BLE001 - best effort; the webhook already applied
        _logger.warning("studio usage recovery after webhook failed: %s %s",
                        type(exc).__name__, org)


def recover_locked_accounts(conn: Any, limit: int, *, org_ids: Optional[Sequence[Any]] = None,
                            http: Optional[Callable[..., Any]] = None,
                            api_key: Optional[str] = None) -> List[Dict[str, Any]]:
    """One-off ops backfill (never scheduled here): run recovery
    (_recover_account) for at most ``limit`` past_due orgs holding a failed
    threshold window with a recorded invoice, oldest org id first, optionally
    only among ``org_ids``. Active, inactive and canceled orgs are never
    selected or touched. Each org runs on its own; one org's failure is
    logged and the run continues. -> one {"org_id", "status"} per org
    processed (status "paid", "failed", or None when nothing moved).
    Raises ValueError on a bad limit or org id, StripeUnavailable when the
    key is unavailable (before anything runs)."""
    if (isinstance(limit, bool) or not isinstance(limit, int)
            or not 1 <= limit <= MAX_RECOVER_ACCOUNTS):
        raise ValueError(f"limit must be an integer from 1 to {MAX_RECOVER_ACCOUNTS}")
    only = None if org_ids is None else [_org_uuid(org) for org in org_ids]
    key = resolve_api_key(api_key)
    with _Tx(conn) as cur:
        orgs = [row["org_id"] for row in cur.execute(
            "SELECT a.org_id FROM studio_accounts a WHERE a.status = 'past_due' "
            "AND a.stripe_customer IS NOT NULL "
            "AND (%s::uuid[] IS NULL OR a.org_id = ANY(%s::uuid[])) "
            "AND EXISTS (SELECT 1 FROM studio_usage_invoices w WHERE w.org_id = a.org_id "
            "AND w.status = 'failed' AND w.stripe_invoice_id IS NOT NULL "
            "AND strpos(w.invoice_window_id, ':renewal:') = 0) "
            "ORDER BY a.org_id LIMIT %s", (only, only, limit)).fetchall()]
    results: List[Dict[str, Any]] = []
    for org in orgs:
        try:
            outcome = _recover_account(conn, org, api_key=key, http=http)
        except Exception as exc:  # noqa: BLE001 - one org never stops the backfill
            _logger.warning("studio usage recovery backfill failed: %s %s",
                            type(exc).__name__, org)
            outcome = None
        results.append({"org_id": str(org), "status": outcome["status"] if outcome else None})
    return results


def _adopt_threshold_invoice(customer: str, window_id: str, cents: int, since: int, *,
                             api_key: str, http: Optional[Callable[..., Any]]
                             ) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """-> (the invoice Stripe already holds for ``window_id``, or None; for a
    draft one, the id of its existing item, or None). Lists the customer's
    invoices created since ``since`` and a draft's items, under one
    PRE_TX_READ_DEADLINE_S deadline, outside any transaction. Raises
    StripeUnavailable on any read failure, and (logged as needing review) on
    two invoices or two items for the window or an item with another charge:
    the caller then creates nothing."""
    deadline = _monotonic() + PRE_TX_READ_DEADLINE_S
    invoices = _window_objects("/v1/invoices", {"customer": customer, "created[gte]": since},
                               window_id, api_key=api_key, http=http, deadline=deadline)
    if not invoices:
        return None, None
    invoice = invoices[0]
    invoice_id = _stripe_id(invoice.get("id"))
    if len(invoices) > 1 or invoice_id is None or not isinstance(invoice.get("status"), str):
        _logger.error("Studio usage invoice needs review: Stripe holds %d invoices for one window",
                      len(invoices))
        raise StripeUnavailable("usage window needs review")
    if invoice["status"] != "draft":
        return invoice, None
    items = _window_objects("/v1/invoiceitems", {"invoice": invoice_id}, window_id,
                            api_key=api_key, http=http, deadline=deadline)
    if not items:
        return invoice, None
    item_id = _adoptable_item(items[0], cents)
    if len(items) > 1 or item_id is None:
        _logger.error("Studio usage invoice needs review: Stripe holds %d invoice items for one "
                      "window", len(items))
        raise StripeUnavailable("usage window needs review")
    return invoice, item_id


_HANDLERS: Dict[str, Callable[[Any, Mapping[str, Any]], _Outcome]] = {
    "checkout.session.expired": _on_checkout_expired,
    "checkout.session.completed": _on_checkout_completed,
    "checkout.session.async_payment_succeeded": _on_async_checkout_paid,
    "invoice.paid": _on_invoice_paid,
    "invoice.payment_failed": _on_invoice_payment_failed,
    "customer.subscription.updated":
        lambda cur, obj, live=frozenset(): _on_subscription_changed(cur, obj, deleted=False,
                                                                    live=live),
    "customer.subscription.deleted":
        lambda cur, obj: _on_subscription_changed(cur, obj, deleted=True),
    "invoice.upcoming": _on_invoice_upcoming,
    "invoice.voided":
        lambda cur, obj, live=frozenset(): _on_invoice_released(cur, obj, voided=True,
                                                                live=live),
    "invoice.marked_uncollectible":
        lambda cur, obj: _on_invoice_released(cur, obj, voided=False),
    # Handled only as recovery triggers (_on_payment_method_changed).
    "customer.updated":
        lambda cur, obj: _on_payment_method_changed(cur, obj, customer_field="id"),
    "payment_method.attached":
        lambda cur, obj: _on_payment_method_changed(cur, obj, customer_field="customer"),
}


_CHECKOUT_PAID_EVENTS = frozenset({"checkout.session.completed",
                                   "checkout.session.async_payment_succeeded"})
_ACTIVATING_EVENTS = _CHECKOUT_PAID_EVENTS | {"invoice.paid", "customer.subscription.updated",
                                              "invoice.voided"}


def _activation_subscription(event_type: str, obj: Mapping[str, Any]) -> Optional[str]:
    """The subscription whose liveness gates an activation by this event, or
    None when the event can never activate the account."""
    if event_type in ("checkout.session.completed",
                      "checkout.session.async_payment_succeeded"):
        if obj.get("mode") != "subscription" or obj.get("payment_status") != "paid":
            return None
    elif event_type == "invoice.paid":
        if (_own_meta(obj, "invoice_window_id") is not None
                or obj.get("billing_reason") not in _SUBSCRIPTION_BILLING_REASONS):
            return None
    elif event_type == "customer.subscription.updated":
        if _SUBSCRIPTION_STATUS.get(obj.get("status")) != "active":
            return None
        return _stripe_id(obj.get("id"))
    else:
        return None
    return _subscription_ref(obj)


# Latest-invoice statuses that settle a subscription for activation. A void
# invoice is forgiven (operator decision 2026-12-16) and is never collected,
# so it owes nothing. An account that never paid still cannot activate: every
# promotion also needs subscription_paid_count >= 1 or a paid completion.
# 'uncollectible' is a write-off Stripe may still collect: never settled.
_SETTLED_INVOICE_STATUSES = frozenset({"paid", "void"})


def _settle_liveness_subscription(cur: Any, event_type: str,
                                  obj: Mapping[str, Any]) -> Optional[str]:
    """For an event that may settle a failed usage window, an invoice.voided
    that may forgive usage (_on_invoice_released) or an invoice.paid of a
    threshold usage invoice (_on_invoice_paid): the recorded subscription of
    a past_due account that has paid a subscription invoice, whose liveness
    handle_webhook_event reads before the event transaction (a read failure
    answers 503) so the settle can return the account to active.
    Else None (no Stripe read). Read-only, no row lock: the event transaction
    re-checks every condition on the locked row, and a status that changed in
    between only ever leaves the account unpromoted."""
    if event_type == "invoice.voided":
        if obj.get("latest_revision") or (_own_meta(obj, "invoice_window_id") is None
                                          and obj.get("billing_reason") != "subscription_cycle"):
            return None
    elif event_type != "invoice.paid" or _own_meta(obj, "invoice_window_id") is None:
        return None
    account = _find_account(cur, obj, lock=False)
    if (account is None or account["status"] != "past_due"
            or account["subscription_paid_count"] < 1):
        return None
    return account["stripe_subscription_id"]


def _invoice_settled(invoice: Any) -> bool:
    """True only for an expanded invoice Stripe reports paid or void, or one
    with nothing to pay (integer amount_due of 0). An unexpanded id, a missing
    invoice or a malformed field fails closed."""
    if not isinstance(invoice, dict):
        return False
    due = invoice.get("amount_due")
    return (invoice.get("status") in _SETTLED_INVOICE_STATUSES
            or (type(due) is int and due == 0))


def _subscription_state(subscription: str, *,
                        http: Optional[Callable[..., Any]],
                        api_key: Optional[str],
                        deadline: Optional[float] = None) -> Tuple[str, bool, Dict[str, Any]]:
    """-> (Stripe's current status for ``subscription``, "" when not a string;
    whether its latest invoice is settled; the subscription body, for
    _subscription_payment_method). Callers compare the status with
    _LIVE_SUBSCRIPTION_STATUSES and _ENDED_SUBSCRIPTION_STATUSES only, and
    treat a live status as live for activation only when the invoice is
    settled: Stripe reports a subscription active while its first ACH debit
    processes and after a past_due invoice is marked uncollectible.

    Always one bounded GET of the current state with latest_invoice expanded
    (webhook payloads never expand the subscription, and an event's own status
    may be stale). Never called while a database transaction is open. Any
    failure, including a 404 (Stripe keeps canceled subscriptions retrievable,
    so a 404 means a key or mode mismatch), raises StripeUnavailable: the
    webhook answers 503 and Stripe redelivers.
    """
    body = _stripe_get(f"/v1/subscriptions/{subscription}",
                       api_key=resolve_api_key(api_key),
                       params={"expand[]": "latest_invoice"}, http=http, deadline=deadline)
    if _stripe_id(body.get("id")) != subscription:
        raise StripeUnavailable("stripe subscription response is incomplete")
    status = body.get("status")
    return (status if isinstance(status, str) else "",
            _invoice_settled(body.get("latest_invoice")), body)


def _subscription_payment_method(subscription: Mapping[str, Any],
                                 customer: Optional[str]) -> Optional[str]:
    """The id of ``subscription``'s default_payment_method (an id string or an
    expanded object), only when Stripe reports the subscription owned by
    ``customer``; else None. A subscription of another customer (another
    org) never lends its payment method."""
    if customer is None or _stripe_id(subscription.get("customer")) != customer:
        return None
    return _stripe_id(subscription.get("default_payment_method"))


def _usage_payment_method(customer: str, subscription: Optional[str], *, api_key: str,
                          http: Optional[Callable[..., Any]],
                          deadline: float) -> Tuple[Optional[str], frozenset]:
    """-> (the payment method a usage invoice is charged to, or None; the
    subscriptions Stripe reports live, as handle_webhook_event computes them).

    Stripe Checkout in subscription mode stores the card only as the
    SUBSCRIPTION's default_payment_method; customer.invoice_settings stays
    empty, and /pay on a one-off invoice without a payment method answers 402
    code "missing" (Stripe TEST-mode probe 2026-12-16). So: the account's
    recorded subscription's default_payment_method (only if that subscription
    belongs to ``customer``), else the customer's
    invoice_settings.default_payment_method, else None. Read-only GETs under
    ``deadline``, never inside a database transaction; any read failure or a
    body that is not the object asked for raises StripeUnavailable."""
    live: frozenset = frozenset()
    if subscription is not None:
        state, settled, body = _subscription_state(subscription, http=http, api_key=api_key,
                                                   deadline=deadline)
        method = _subscription_payment_method(body, customer)
        if _stripe_id(body.get("customer")) != customer:
            _logger.error("Studio usage billing needs review: subscription %s does not belong "
                          "to customer %s; its payment method is never used",
                          subscription, customer)
        elif state in _LIVE_SUBSCRIPTION_STATUSES and settled:
            live = frozenset({subscription})
        if method is not None:
            return method, live
    found = _stripe_get(f"/v1/customers/{customer}", api_key=api_key, http=http,
                        deadline=deadline)
    if _stripe_id(found.get("id")) != customer:
        raise StripeUnavailable("stripe customer response is incomplete")
    settings = found.get("invoice_settings")
    method = _stripe_id(settings.get("default_payment_method")) \
        if isinstance(settings, dict) and found.get("deleted") is not True else None
    return method, live


_RENEWAL_LINE_EVENTS = frozenset({"invoice.paid", "invoice.payment_failed", "invoice.voided",
                                  "invoice.marked_uncollectible"})
# Invoice statuses that make a delivered decline moot: Stripe already
# collected the invoice, or voided it (final, never collectible).
_DECLINE_MOOT_STATUSES = frozenset({"paid", "void"})
# A decline on an invoice Stripe has since written off still sets past_due
# but moves no window (_on_invoice_payment_failed, fail_windows False).
_DECLINE_WRITTEN_OFF_STATUS = "uncollectible"


def _declined_invoice_status(event_type: str, obj: Mapping[str, Any], *,
                             http: Optional[Callable[..., Any]], api_key: Optional[str],
                             deadline: Optional[float]) -> Optional[str]:
    """For invoice.payment_failed: Stripe's current status of the declined
    invoice (a decline can be delivered after the invoice was collected,
    voided or marked uncollectible), else None. One bounded GET of the
    invoice, never inside a database transaction. Any read failure or an
    incomplete body raises StripeUnavailable (503, redelivered). A payload
    with no invoice id cannot be read and applies as a decline (None)."""
    if event_type != "invoice.payment_failed":
        return None
    invoice = _stripe_id(obj.get("id"))
    if invoice is None:
        return None
    body = _stripe_get(f"/v1/invoices/{invoice}", api_key=resolve_api_key(api_key), http=http,
                       deadline=deadline)
    status = body.get("status")
    if _stripe_id(body.get("id")) != invoice or not isinstance(status, str):
        raise StripeUnavailable("stripe invoice response is incomplete")
    return status


def _embedded_lines_complete(invoice: Mapping[str, Any]) -> bool:
    """True when the payload carries every line of ``invoice``: a readable
    list that Stripe does not mark ``has_more``, within MAX_INVOICE_LINES."""
    lines = invoice.get("lines")
    data = lines.get("data") if isinstance(lines, dict) else None
    return (isinstance(data, list) and lines.get("has_more") is not True
            and len(data) <= MAX_INVOICE_LINES)


def _invoice_lines(invoice: str, *, http: Optional[Callable[..., Any]],
                   api_key: Optional[str], deadline: Optional[float] = None) -> List[Any]:
    """Every line of ``invoice``: GET /v1/invoices/{id}/lines, following
    has_more with starting_after, at most MAX_INVOICE_LINE_PAGES pages of
    INVOICE_LINES_PAGE_LIMIT. Never called while a database transaction is
    open. Fails closed: any read failure, a malformed page, a missing cursor or
    a list past the bound raises StripeUnavailable, never a partial list."""
    key = resolve_api_key(api_key)
    lines: List[Any] = []
    after: Optional[str] = None
    for _page in range(MAX_INVOICE_LINE_PAGES):
        params: Dict[str, Any] = {"limit": INVOICE_LINES_PAGE_LIMIT}
        if after is not None:
            params["starting_after"] = after
        page = _stripe_get(f"/v1/invoices/{invoice}/lines", api_key=key, params=params,
                           http=http, deadline=deadline)
        data, more = page.get("data"), page.get("has_more")
        if (page.get("object") != "list" or not isinstance(data, list)
                or not isinstance(more, bool) or len(data) > INVOICE_LINES_PAGE_LIMIT):
            raise StripeUnavailable("stripe invoice lines unreadable")
        lines.extend(data)
        if not more:
            return lines
        after = _stripe_id(data[-1]) if data else None
        if after is None:
            raise StripeUnavailable("stripe invoice lines cursor unreadable")
    raise StripeUnavailable("stripe invoice lines exceed the read bound")


def _with_renewal_lines(event_type: str, obj: Mapping[str, Any], *,
                        http: Optional[Callable[..., Any]],
                        api_key: Optional[str],
                        deadline: Optional[float] = None) -> Mapping[str, Any]:
    """``obj`` with its complete lines when it is a subscription_cycle
    _RENEWAL_LINE_EVENTS invoice whose payload lines are unreadable,
    marked has_more or past MAX_INVOICE_LINES; otherwise ``obj`` unchanged.
    Never called while a database transaction is open. A missing invoice id
    or any read failure raises StripeUnavailable: the webhook answers 503 and
    Stripe redelivers, so renewal windows never move on a partial list."""
    if (event_type not in _RENEWAL_LINE_EVENTS
            or obj.get("billing_reason") != "subscription_cycle"
            or _own_meta(obj, "invoice_window_id") is not None
            or _embedded_lines_complete(obj)):
        return obj
    invoice = _stripe_id(obj.get("id"))
    if invoice is None:
        raise StripeUnavailable("renewal invoice has no id")
    _logger.warning("studio stripe invoice lines incomplete: invoice %s; reading all lines",
                    invoice)
    return dict(obj, lines={"object": "list", "has_more": False,
                            "data": _invoice_lines(invoice, http=http, api_key=api_key,
                                                   deadline=deadline)})


def handle_webhook_event(conn: Any, raw_body: bytes, sig_header: Optional[str], *,
                         webhook_secret: Optional[str] = None,
                         http: Optional[Callable[..., Any]] = None,
                         api_key: Optional[str] = None,
                         now: Optional[int] = None) -> Tuple[int, Dict[str, Any]]:
    """Verify, deduplicate and apply one Stripe event. Returns ``(status, body)``."""
    if not isinstance(raw_body, (bytes, bytearray)):
        return 400, {"detail": "invalid stripe signature"}
    raw = bytes(raw_body)
    if len(raw) > MAX_WEBHOOK_BYTES:
        return 413, {"detail": "stripe event too large"}
    secret = resolve_webhook_secret(webhook_secret)
    if not secret:
        return 503, {"detail": "stripe webhook secret unavailable"}
    try:
        verify_webhook_signature(raw, sig_header, secret, now=now)
    except SignatureError:
        return 400, {"detail": "invalid stripe signature"}
    try:
        event = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return 400, {"detail": "stripe event is not JSON"}
    if not isinstance(event, dict):
        return 400, {"detail": "stripe event is not an object"}
    event_id = _event_text(event.get("id"))
    event_type = _event_text(event.get("type"))
    if event_id is None or event_type is None:
        return 400, {"detail": "stripe event id or type is invalid"}
    digest = hashlib.sha256(raw).hexdigest()
    obj = _event_object(event)

    # An already recorded event is answered before any Stripe read, from a
    # read-only transaction committed first: a redelivery costs no Stripe
    # call. The insert below still decides a concurrent first delivery.
    with _Tx(conn) as cur:
        stored = cur.execute("SELECT payload_sha256 FROM stripe_events WHERE event_id = %s",
                             (event_id,)).fetchone()
        settle_candidate = (_settle_liveness_subscription(cur, event_type, obj)
                            if stored is None else None)
    if stored is not None:
        return _recorded_reply(conn, event_type, obj,
                               hmac.compare_digest(stored["payload_sha256"], digest),
                               http=http, api_key=api_key)

    # Every Stripe read runs BEFORE the event transaction (no Stripe call
    # while a row lock is held) under one total deadline. A failure or an
    # exceeded deadline records nothing (503), so Stripe's retry is clean.
    # The caller's connection is already checked out of the pool here (the
    # route opens it); the deadline bounds how long it is held idle.
    deadline = _monotonic() + PRE_TX_READ_DEADLINE_S
    live: frozenset = frozenset()
    ended: frozenset = frozenset()
    # A paid subscription checkout's card, to copy to the customer's
    # invoice_settings once the event commits (_sync_customer_payment_method).
    checkout_method: Optional[str] = None
    try:
        candidate = _activation_subscription(event_type, obj) or settle_candidate
        if candidate is not None:
            state, invoice_paid, body = _subscription_state(candidate, http=http,
                                                            api_key=api_key, deadline=deadline)
            if state in _LIVE_SUBSCRIPTION_STATUSES and invoice_paid:
                live = frozenset({candidate})
            elif state in _ENDED_SUBSCRIPTION_STATUSES:
                ended = frozenset({candidate})
            if event_type in _CHECKOUT_PAID_EVENTS:
                checkout_method = _subscription_payment_method(body,
                                                               _stripe_id(obj.get("customer")))
        # A decline Stripe has since collected or voided is moot (recorded as
        # ignored); one it has since marked uncollectible sets past_due but
        # moves no window; otherwise a renewal invoice's windows move only by
        # its complete lines.
        declined = _declined_invoice_status(event_type, obj, http=http, api_key=api_key,
                                            deadline=deadline)
        moot = f"invoice already {declined}" if declined in _DECLINE_MOOT_STATUSES else None
        written_off = declined == _DECLINE_WRITTEN_OFF_STATUS
        if moot is None and not written_off:
            obj = _with_renewal_lines(event_type, obj, http=http, api_key=api_key,
                                      deadline=deadline)
    except (StripeUnavailable, StripeRequestError):
        return 503, {"detail": "stripe unavailable; retry"}

    outcome: Optional[_Outcome] = None
    with _Tx(conn) as cur:
        inserted = cur.execute(
            "INSERT INTO stripe_events (event_id, event_type, payload_sha256) "
            "VALUES (%s, %s, %s) ON CONFLICT (event_id) DO NOTHING RETURNING event_id",
            (event_id, event_type, digest)).fetchone()
        if inserted is None:
            stored = cur.execute("SELECT payload_sha256 FROM stripe_events WHERE event_id = %s",
                                 (event_id,)).fetchone()
            same = stored is not None and hmac.compare_digest(stored["payload_sha256"], digest)
        else:
            handler = _HANDLERS.get(event_type)
            if handler is None:
                outcome = _ignored("unhandled type")
            elif moot is not None:
                outcome = _ignored(moot)
            elif written_off:
                outcome = _on_invoice_payment_failed(cur, obj, fail_windows=False)
            elif event_type in _CHECKOUT_PAID_EVENTS:
                outcome = handler(cur, obj, live=live, ended=ended)
            elif event_type in _ACTIVATING_EVENTS:
                outcome = handler(cur, obj, live=live)
            else:
                outcome = handler(cur, obj)

    if outcome is None:
        return _recorded_reply(conn, event_type, obj, same, http=http, api_key=api_key)
    if outcome.attach is not None:
        return _attach_renewal(conn, outcome.attach, http=http, api_key=api_key)
    if checkout_method is not None and not outcome.body.get("ignored"):
        _sync_customer_payment_method(_stripe_id(obj.get("customer")), checkout_method,
                                      http=http, api_key=api_key)
    if outcome.recover is not None:
        _recover_after_commit(conn, outcome.recover, http=http, api_key=api_key)
    return 200, outcome.body


def _sync_customer_payment_method(customer: Optional[str], method: str, *,
                                  http: Optional[Callable[..., Any]],
                                  api_key: Optional[str]) -> None:
    """Best effort, after the checkout event committed (no transaction open):
    set the customer's invoice_settings.default_payment_method to the
    subscription's card, so the Customer Portal and one-off invoices see the
    card Checkout stored only on the subscription, ONLY when the customer has
    no invoice default yet (one bounded read first): a default the customer
    chose is never overwritten. Idempotent (deterministic key per customer
    and method). Never fails the webhook: any failure is logged with ids
    only, and usage invoices resolve the subscription's card themselves
    (_usage_payment_method)."""
    if customer is None:
        return
    try:
        key = resolve_api_key(api_key)
        found = _stripe_get(f"/v1/customers/{customer}", api_key=key, http=http,
                            deadline=_monotonic() + PRE_TX_READ_DEADLINE_S)
        settings = found.get("invoice_settings")
        if (_stripe_id(found.get("id")) != customer or not isinstance(settings, dict)
                or found.get("deleted") is True):
            _logger.warning("studio stripe customer unreadable; default payment method not "
                            "set: %s", customer)
            return
        if settings.get("default_payment_method") is not None:
            return
        _stripe_post(f"/v1/customers/{customer}",
                     [("invoice_settings[default_payment_method]", method)],
                     api_key=key,
                     idempotency_key=f"{customer}:invoice-default-pm:{method}", http=http)
    except Exception as exc:  # noqa: BLE001 - best effort; the webhook already applied
        _logger.warning("studio stripe customer default payment method not set: %s %s",
                        type(exc).__name__, customer)


def _recorded_reply(conn: Any, event_type: str, obj: Mapping[str, Any], same: bool, *,
                    http: Optional[Callable[..., Any]],
                    api_key: Optional[str]) -> Tuple[int, Dict[str, Any]]:
    """The answer for an event id already recorded: 409 for another payload
    under the same id, else a duplicate (a replayed invoice.upcoming retries
    its window's unfinished Stripe attach)."""
    if not same:
        return 409, {"detail": "event payload mismatch"}
    if event_type == "invoice.upcoming":
        pending = _pending_renewal_attach(conn, obj)
        if pending is not None:
            return _attach_renewal(conn, pending, http=http, api_key=api_key)
    return 200, {"duplicate": True}


# --------------------------------------------------------------------------- #
# Usage gate and summary
# --------------------------------------------------------------------------- #
_MONTH_START = "date_trunc('month', now() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC'"


def _month_settled(cur: Any, org: uuid.UUID) -> Decimal:
    row = cur.execute(
        "SELECT COALESCE(SUM(usd), 0) AS total FROM studio_usage_events "
        "WHERE principal_kind = 'org' AND principal_id = %s AND payer = 'leaf_usage' "
        f"AND source = 'turn_usage' AND created_at >= {_MONTH_START}", (str(org),)).fetchone()
    return row["total"]


def check_usage_turn_allowed(conn: Any, org_id: Any) -> UsageGateResult:
    """Read the monthly balance. Headroom is not a cumulative credit grant."""
    return _usage_gate(conn, _org_uuid(org_id), sync_grant=False)


def sync_usage_grant(conn: Any, org_id: Any) -> UsageGateResult:
    """Recheck the plan and rebase the cumulative grant before credits.reserve.

    The account spans months. Offset the lifetime ledger by this month's
    allowance less measured spend. Reserve subtracts lifetime settlement
    and open holds once, so prior months and legacy estimates cancel out.
    """
    return _usage_gate(conn, _org_uuid(org_id), sync_grant=True)


def _usage_gate(conn: Any, org: uuid.UUID, *, sync_grant: bool) -> UsageGateResult:
    zero = Decimal("0")
    with _Tx(conn) as cur:
        lock = " FOR UPDATE" if sync_grant else ""
        account = cur.execute("SELECT plan, status, subscription_paid_count "
                              "FROM studio_accounts WHERE org_id = %s" + lock, (org,)).fetchone()
        if account is None:
            return UsageGateResult(False, SUBSCRIPTION_INACTIVE, zero, usage_ceiling_usd(0), zero)
        ceiling = usage_ceiling_usd(account["subscription_paid_count"])
        if account["status"] == "past_due":
            return UsageGateResult(False, ACCOUNT_PAST_DUE, zero, ceiling, zero)
        if (account["plan"] != "studio_usage" or account["status"] != "active"
                or account["subscription_paid_count"] < 1):
            return UsageGateResult(False, SUBSCRIPTION_INACTIVE, zero, ceiling, zero)
        if sync_grant:
            # Serialize grant refreshes on the subscription above. Existing
            # accounts also serialize with reserve and settle before we read
            # either open holds or measured events.
            credit = cur.execute(
                "SELECT settled_usd FROM studio_credit_accounts "
                "WHERE principal_kind = 'org' AND principal_id = %s FOR UPDATE",
                (str(org),)).fetchone()
        held = cur.execute(
            "SELECT COALESCE(SUM(amount_usd), 0) AS total FROM studio_credit_holds "
            "WHERE principal_kind = 'org' AND principal_id = %s AND payer = 'leaf_usage' "
            "AND settled_at IS NULL", (str(org),)).fetchone()["total"]
        spent = _month_settled(cur, org)
        used = spent + held
        headroom = ceiling - used
        if headroom < MIN_TURN_HEADROOM_USD:
            return UsageGateResult(False, MONTHLY_CEILING_REACHED, max(headroom, zero), ceiling, used)
        if sync_grant:
            if credit is None:
                cur.execute(
                    "INSERT INTO studio_credit_accounts (principal_kind, principal_id, granted_usd) "
                    "VALUES ('org', %s, %s)", (str(org), ceiling - spent))
            else:
                cur.execute(
                    "UPDATE studio_credit_accounts SET granted_usd = %s "
                    "WHERE principal_kind = 'org' AND principal_id = %s",
                    (credit["settled_usd"] + ceiling - spent, str(org)))
    return UsageGateResult(True, None, headroom, ceiling, used)


def _usd_text(value: Decimal) -> str:
    return format(value, "f")


def account_summary(conn: Any, org_id: Any) -> Dict[str, Any]:
    """The GET /api/studio/billing/account body (decimal strings)."""
    org = _org_uuid(org_id)
    with _Tx(conn) as cur:
        account = cur.execute("SELECT plan, status, period_end, subscription_paid_count "
                              "FROM studio_accounts WHERE org_id = %s", (org,)).fetchone()
        spent = _month_settled(cur, org)
        unbilled = cur.execute(
            "SELECT COALESCE(SUM(usd), 0) AS total FROM studio_usage_events "
            "WHERE principal_kind = 'org' AND principal_id = %s AND payer = 'leaf_usage' "
            "AND source = 'turn_usage' AND invoiced_window_id IS NULL",
            (str(org),)).fetchone()["total"]
    account = account or {"plan": "none", "status": "inactive", "period_end": None,
                          "subscription_paid_count": 0}
    period_end = account["period_end"]
    return {
        "plan": account["plan"],
        "status": account["status"],
        "period_end": period_end.isoformat() if period_end is not None else None,
        "subscription_paid_count": account["subscription_paid_count"],
        "ceiling_usd": _usd_text(usage_ceiling_usd(account["subscription_paid_count"])),
        "month_spent_usd": _usd_text(spent),
        "unbilled_usd": _usd_text(unbilled),
    }


# --------------------------------------------------------------------------- #
# Threshold usage invoicing
# --------------------------------------------------------------------------- #
def maybe_invoice_unbilled_usage(conn: Any, org_id: Any, *,
                                 threshold_usd: Decimal = USAGE_THRESHOLD_USD,
                                 http: Optional[Callable[..., Any]] = None,
                                 api_key: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Invoice and charge unbilled leaf_usage once it reaches ``threshold_usd``.

    Claim (commit) -> Stripe invoice, invoice item, pay (deterministic keys from
    the window id) -> record. A concurrent caller sees the fresh pending window
    and returns None. A pending window older than RESUME_PENDING_AFTER_S never
    relies on the idempotency keys alone (Stripe prunes them after 24 h, and an
    ACH payment can process for days):

    * its Stripe invoice id is recorded: it NEVER creates or pays again. One
      bounded read of that invoice reconciles it (_reconcile_recorded_window):
      paid -> paid, void -> forgiven, anything else or a read failure ->
      nothing this round.
    * no invoice id is recorded (a crash before the record): the customer's
      invoices are listed first (_adopt_threshold_invoice). One found for the
      window is adopted: a draft resumes with its existing item and is paid,
      any other status is recorded and reconciled as above. Only a complete
      listing with none found creates the invoice; a read failure or an
      ambiguous listing creates nothing this round.

    The invoice is created with default_payment_method set to the account's own
    subscription card, else the customer's invoice default
    (_usage_payment_method): Checkout stores the card only on the subscription,
    and a /pay with no payment method answers 402 code "missing". With no card
    found nothing is created or charged and the window stays pending (a later
    pass resumes it once a card resolves).

    A pass with nothing new to claim, on a past_due account only, retries
    every failed threshold window (up to RECOVERY_SCAN_LIMIT) whose recorded
    invoice is still unpaid (_recover_failed_window). A locked account cannot run turns, so its
    recovery is driven by webhooks: customer.subscription.updated,
    customer.updated and payment_method.attached run it after they commit
    (_recover_after_commit); recover_locked_accounts is the ops backfill.

    No database lock is held across any Stripe call: state is read and
    committed, Stripe is called, then one short transaction compares and sets.
    Transport errors propagate and leave the window pending; an explicit payment
    failure (any HTTP 402, a 402 "missing" after a card was resolved included,
    or status uncollectible/void) marks it failed and the account past_due at
    once; only "no card resolvable" leaves the window pending, with nothing
    created. Any other unpaid status (for example "open",
    payment processing) leaves the window pending and the account untouched, so
    the invoice.paid or invoice.payment_failed webhook decides it. A forgiven
    window (its invoice voided in Stripe) is never resumed or re-sent: only a
    pending window resumes, and its usage stays stamped so no claim takes it.
    """
    org = _org_uuid(org_id)
    threshold = _positive_usd(threshold_usd, "threshold_usd")
    key = resolve_api_key(api_key)
    with _Tx(conn) as cur:
        account = cur.execute(f"SELECT {_ACCOUNT_COLUMNS} FROM studio_accounts "
                              "WHERE org_id = %s FOR UPDATE", (org,)).fetchone()
        if account is None or account["stripe_customer"] is None:
            return None
        pending = cur.execute(
            "SELECT invoice_window_id, amount_usd, stripe_invoice_id, "
            "extract(epoch FROM created_at)::bigint AS created_epoch, "
            "created_at < now() - make_interval(secs => %s::double precision) AS stale "
            "FROM studio_usage_invoices WHERE org_id = %s AND status = 'pending' "
            "AND strpos(invoice_window_id, ':renewal:') = 0 ORDER BY created_at LIMIT 1",
            (RESUME_PENDING_AFTER_S, org)).fetchone()
        recorded: Optional[str] = None
        resumed_since: Optional[int] = None
        failed: List[Dict[str, Any]] = []
        if pending is not None:
            if not pending["stale"]:
                return None
            window_id, amount = pending["invoice_window_id"], pending["amount_usd"]
            recorded = pending["stripe_invoice_id"]
            if recorded is None:
                if not _verified_window(cur, org, window_id, amount):
                    return None
                resumed_since = pending["created_epoch"]
        else:
            window_id = f"{org}:{account['next_invoice_window_seq']}"
            amount = _claim_unbilled(
                cur, org, window_id,
                lambda total, rows: total >= threshold or (
                    rows >= MAX_INVOICE_EVENTS and to_cents(total) >= STRIPE_MIN_CHARGE_CENTS),
                skip_existing=False)
            if amount is None:
                # Nothing new to bill: a past_due account (never an active,
                # inactive or canceled one) retries the oldest failed
                # threshold windows whose invoice is recorded
                # (_recover_failed_window).
                if account["status"] != "past_due":
                    return None
                failed = _failed_threshold_windows(cur, org)
                if not failed:
                    return None
            else:
                cur.execute("UPDATE studio_accounts SET next_invoice_window_seq = "
                            "next_invoice_window_seq + 1, updated_at = now() WHERE org_id = %s",
                            (org,))
        customer = account["stripe_customer"]
        subscription = account["stripe_subscription_id"]

    if failed:
        return _recover_failed_window(conn, org, customer, subscription, failed,
                                      api_key=key, http=http)
    if recorded is not None:
        return _reconcile_recorded_window(conn, org, window_id, amount, recorded,
                                          api_key=key, http=http)
    cents = to_cents(amount)
    invoice_id: Optional[str] = None
    item_id: Optional[str] = None
    adopted: Optional[Dict[str, Any]] = None
    if resumed_since is not None:
        try:
            adopted, item_id = _adopt_threshold_invoice(
                customer, window_id, cents, _lookup_since(resumed_since), api_key=key, http=http)
        except StripeUnavailable:
            _logger.warning("studio usage window adopt lookup failed; nothing created this round")
            return None
        if adopted is not None:
            if adopted["status"] != "draft":
                # Finalized already (paid, open or processing, void, ...):
                # record it and reconcile; never pay it again.
                return _settle_threshold_window(conn, org, window_id, amount, adopted,
                                                record=True)
            invoice_id = _stripe_id(adopted.get("id"))
    # The card to charge: an adopted draft that already names one keeps it;
    # anything else resolves the account's own subscription card (Checkout
    # stores it only there), then the customer's invoice default. None found
    # is a misconfiguration, not a decline: nothing is created or charged,
    # the window stays pending (it resumes later) and the account untouched.
    method: Optional[str] = None
    if invoice_id is None or _stripe_id(adopted.get("default_payment_method")) is None:
        method, _live = _usage_payment_method(customer, subscription, api_key=key, http=http,
                                              deadline=_monotonic() + PRE_TX_READ_DEADLINE_S)
        if method is None:
            _logger.error("Studio usage invoice needs review: no payment method on subscription "
                          "%s or customer %s; window %s stays pending",
                          subscription, customer, window_id)
            return None
    pay_method = method if invoice_id is not None else None
    if invoice_id is None:
        invoice = _stripe_post("/v1/invoices", [
            ("customer", customer),
            ("collection_method", "charge_automatically"),
            ("auto_advance", "false"),
            ("default_payment_method", method),
            # The item below is attached by id, so pending renewal items stay on
            # the subscription's own invoice.
            ("pending_invoice_items_behavior", "exclude"),
            ("metadata[invoice_window_id]", window_id),
            ("metadata[org_id]", str(org)),
        ], api_key=key, idempotency_key=f"{window_id}:invoice", http=http)
        invoice_id = _stripe_id(invoice.get("id"))
        if invoice_id is None:
            raise StripeUnavailable("stripe invoice response has no id")
    if item_id is None:
        item = _stripe_post("/v1/invoiceitems", [
            ("customer", customer),
            ("invoice", invoice_id),
            ("amount", str(cents)),
            ("currency", "usd"),
            ("description", USAGE_DESCRIPTION),
            ("metadata[invoice_window_id]", window_id),
        ], api_key=key, idempotency_key=f"{window_id}:item", http=http)
        item_id = _stripe_id(item.get("id"))
        if item_id is None:
            raise StripeUnavailable("stripe invoice item response has no id")
    # An invoice created here carries the card (default_payment_method) and is
    # paid with no parameters under the original key; an adopted draft created
    # without one is paid with payment_method under a key bound to that card.
    pay_params = [] if pay_method is None else [("payment_method", pay_method)]
    pay_key = f"{window_id}:pay" if pay_method is None else f"{window_id}:pay:{pay_method}"
    try:
        paid = _stripe_post(f"/v1/invoices/{invoice_id}/pay", pay_params, api_key=key,
                            idempotency_key=pay_key, http=http)
        pay_status = paid.get("status")
        if pay_status == "paid":
            outcome = "paid"
        elif pay_status in _FAILED_INVOICE_STATUSES:
            outcome = "failed"
        else:
            outcome = "pending"
    except StripePaymentMethodMissing:
        # A card was resolved (above, or named on the adopted draft), yet
        # Stripe found none usable and attempted no charge. A collection
        # failure, never a pending window: no webhook would ever settle an
        # invoice Stripe never tried to charge, and a pending window stops
        # every later claim. The window fails, the account goes past_due, and
        # recovery retries it once a usable card is resolved.
        _logger.error("Studio usage invoice needs review: Stripe found no usable payment method "
                      "for invoice %s (window %s, customer %s); window failed",
                      invoice_id, window_id, customer)
        outcome = "failed"
    except StripeCardDeclined:
        outcome = "failed"

    if outcome == "pending":
        # Payment not settled yet: record the Stripe ids, keep the window pending
        # and leave the account status alone; the webhook settles it.
        with _Tx(conn) as cur:
            cur.execute(
                "UPDATE studio_usage_invoices SET "
                "stripe_invoice_id = COALESCE(stripe_invoice_id, %s), "
                "stripe_invoice_item_id = COALESCE(stripe_invoice_item_id, %s) "
                "WHERE invoice_window_id = %s AND status = 'pending'",
                (invoice_id, item_id, window_id))
        return {
            "invoice_window_id": window_id,
            "status": "pending",
            "amount_usd": _usd_text(amount),
            "amount_cents": cents,
            "stripe_invoice_id": invoice_id,
        }
    succeeded = outcome == "paid"

    with _Tx(conn) as cur:
        cur.execute("SELECT org_id FROM studio_accounts WHERE org_id = %s FOR UPDATE", (org,))
        if succeeded:
            # A paid usage window touches neither subscription_paid_count nor
            # status. A window forgiven meanwhile (voided in Stripe) stays forgiven.
            cur.execute(
                "UPDATE studio_usage_invoices SET status = 'paid', "
                "stripe_invoice_id = COALESCE(stripe_invoice_id, %s), "
                "stripe_invoice_item_id = COALESCE(stripe_invoice_item_id, %s), "
                "paid_at = COALESCE(paid_at, now()) "
                "WHERE invoice_window_id = %s AND status IN ('pending', 'failed')",
                (invoice_id, item_id, window_id))
        else:
            cur.execute(
                "UPDATE studio_usage_invoices SET status = 'failed', "
                "stripe_invoice_id = COALESCE(stripe_invoice_id, %s), "
                "stripe_invoice_item_id = COALESCE(stripe_invoice_item_id, %s) "
                "WHERE invoice_window_id = %s AND status = 'pending'",
                (invoice_id, item_id, window_id))
            cur.execute("UPDATE studio_accounts SET status = CASE WHEN status = 'canceled' "
                        "THEN status ELSE 'past_due' END, updated_at = now() WHERE org_id = %s",
                        (org,))
    return {
        "invoice_window_id": window_id,
        "status": "paid" if succeeded else "failed",
        "amount_usd": _usd_text(amount),
        "amount_cents": cents,
        "stripe_invoice_id": invoice_id,
    }

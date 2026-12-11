"""New Studio bring-your-own Anthropic API key vault (P4-S6b). SECRET PATH.

One envelope-encrypted key per org in ``studio_byok_keys`` (migration 0128):

* KMS ``GenerateDataKey(KeySpec="AES_256")`` mints a data key bound to the
  encryption context ``{"purpose": "leaf-studio-byok", "org_id": <org>}``.
* AES-256-GCM seals the API key under that data key with a fresh 12-byte nonce
  and AAD ``leaf-studio-byok:v1:<org>``, so a row copied to another org fails
  authentication twice: KMS refuses the context and GCM refuses the AAD.
* Only the KMS ``CiphertextBlob`` is stored. The plaintext data key lives in a
  ``bytearray`` that is zeroed in ``finally`` (best effort: CPython and the
  crypto backend may hold transient copies) and is never logged or stored.

Contract, enforced in code rather than by convention:

* No plaintext key leaves this module except :func:`decrypt_for_turn`, which no
  HTTP vault route calls; the turn path forwards it in memory only.
* Every exception raised here carries a fixed message. No exception message,
  log line or return value contains the API key, the data key or any upstream
  response body. Upstream exceptions are dropped (``from None``), never chained.
* No crypto, KMS or network I/O runs inside a database transaction. Every
  function that takes ``conn`` needs an idle connection and owns its own short
  transaction around the SQL alone.
* Validation spends no tokens: one ``GET /v1/models?limit=1`` with a bounded
  timeout and no redirects. Anything but 200/401/403 fails closed.
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import os
import threading
import time
import uuid
from typing import Any, Dict, Mapping, Optional

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from psycopg import pq

KMS_KEY_ID_ENV = "LEAF_STUDIO_BYOK_KMS_KEY_ID"
DEFAULT_KMS_KEY_ID = "alias/leaf-studio-byok"
HMAC_SECRET_ID_ENV = "LEAF_STUDIO_BYOK_HMAC_SECRET_ID"
DEFAULT_HMAC_SECRET_ID = "leaf-studio/byok-fingerprint-hmac-key"

ENCRYPTION_PURPOSE = "leaf-studio-byok"
AAD_PREFIX = "leaf-studio-byok:v1:"
KEY_PREFIX = "sk-ant-"
MIN_KEY_LEN = 20
MAX_KEY_LEN = 512
NONCE_LEN = 12
DATA_KEY_LEN = 32
MIN_HMAC_KEY_BYTES = 32
MAX_KMS_KEY_ID_LEN = 2048

ANTHROPIC_MODELS_URL = "https://api.anthropic.com/v1/models?limit=1"
ANTHROPIC_VERSION = "2023-06-01"
VALIDATION_TIMEOUT = (2, 5)

# Seconds a fetched HMAC key (or a failed fetch) stays cached in process.
HMAC_CACHE_S = 300.0
HMAC_FAILURE_CACHE_S = 30.0

_logger = logging.getLogger(__name__)

# Per-org model and effort for turns that run on the org's own key. These are
# the ONLY values the app will ever forward to the SDK; keep in lockstep with
# the CHECKs in migration 0132 and harness/src/agent/byokEffort.ts.
BYOK_MODELS = ("claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5")
BYOK_EFFORTS = ("low", "medium", "high", "xhigh", "max")
DEFAULT_CHAT_EFFORT = "medium"
DEFAULT_BUILD_EFFORT = "high"

EMPTY_STATUS: Dict[str, Any] = {
    "configured": False, "last4": None, "fingerprint_hmac": None, "updated_at": None,
}


# --------------------------------------------------------------------------- #
# Errors: fixed messages only, never the key or an upstream body.
# --------------------------------------------------------------------------- #
class ByokError(Exception):
    """Base class. ``status_code`` and ``public_message`` are safe to return."""

    status_code = 500
    public_message = "API key vault error"

    def __init__(self) -> None:
        super().__init__(self.public_message)


class ByokFormatError(ByokError):
    status_code = 422
    public_message = "API key format is invalid"


class ByokInvalidKeyError(ByokError):
    status_code = 422
    public_message = "API key was rejected by Anthropic"


class ByokValidationUnavailableError(ByokError):
    status_code = 502
    public_message = "Could not validate the API key with Anthropic"


class ByokUnavailableError(ByokError):
    """KMS, the fingerprint key or the vault storage is unavailable."""

    status_code = 503
    public_message = "API key vault is unavailable"


class ByokSettingsFormatError(ByokError):
    status_code = 422
    public_message = "model or effort is not an allowed value"


class ByokNoKeyError(ByokError):
    status_code = 409
    public_message = "link an API key before choosing a model"


class ByokDecryptError(ByokError):
    """A stored key could not be opened (tampered, swapped, or KMS refused)."""

    status_code = 503
    public_message = "Stored API key could not be used"


# --------------------------------------------------------------------------- #
# Configuration and clients
# --------------------------------------------------------------------------- #
def kms_key_id() -> str:
    value = os.environ.get(KMS_KEY_ID_ENV, "").strip() or DEFAULT_KMS_KEY_ID
    if len(value) > MAX_KMS_KEY_ID_LEN or any(c.isspace() for c in value):
        raise ByokUnavailableError()
    return value


def encryption_context(org_id: Any) -> Dict[str, str]:
    return {"purpose": ENCRYPTION_PURPOSE, "org_id": str(_org(org_id))}


def aad_for(org_id: Any) -> bytes:
    return f"{AAD_PREFIX}{_org(org_id)}".encode("utf-8")


def _org(org_id: Any) -> uuid.UUID:
    try:
        value = org_id if isinstance(org_id, uuid.UUID) else uuid.UUID(str(org_id))
    except (ValueError, TypeError, AttributeError):
        raise ValueError("org_id must be a UUID") from None
    return value


def _boto_config():
    from botocore.config import Config

    return Config(connect_timeout=2, read_timeout=3,
                  retries={"max_attempts": 2, "mode": "standard"})


_kms_client = None
_kms_lock = threading.Lock()


def _default_kms():
    """One lazily built KMS client per process; bounded timeouts."""
    global _kms_client
    if _kms_client is None:
        with _kms_lock:
            if _kms_client is None:
                import boto3

                _kms_client = boto3.client("kms", config=_boto_config())
    return _kms_client


def _secrets_client_factory():
    import boto3

    return boto3.client("secretsmanager", config=_boto_config())


def _default_http():
    import requests

    return requests


_hmac_cache: Optional[tuple] = None
_hmac_lock = threading.Lock()


def fingerprint_hmac_key() -> bytes:
    """Return the fingerprint HMAC key from Secrets Manager, failing closed.

    Mirrors ``billing.sync_secret``: the id is read at call time and must be at
    most 512 characters without whitespace or control characters; fetches are
    serialized; a value is cached for at most 300 monotonic seconds and a
    failure for at most 30. A missing, short (< 32 bytes) or unreadable secret
    raises :class:`ByokUnavailableError`. Logs carry the exception class and
    the secret id only, never the value or the exception message.
    """
    global _hmac_cache
    secret_id = os.environ.get(HMAC_SECRET_ID_ENV, "").strip() or DEFAULT_HMAC_SECRET_ID
    if len(secret_id) > 512 or any(
        c.isspace() or ord(c) < 32 or 127 <= ord(c) <= 159 for c in secret_id
    ):
        raise ByokUnavailableError()
    with _hmac_lock:
        now = time.monotonic()
        if _hmac_cache is not None:
            cached_id, value, expires_at = _hmac_cache
            if cached_id == secret_id and now < expires_at:
                if not value:
                    raise ByokUnavailableError()
                return value
        try:
            response = _secrets_client_factory().get_secret_value(SecretId=secret_id)
            raw = response.get("SecretString")
            if not isinstance(raw, str):
                raise ValueError
            value = raw.encode("utf-8")
            if len(value) < MIN_HMAC_KEY_BYTES:
                raise ValueError
        except Exception as exc:  # noqa: BLE001 - every failure fails closed
            _logger.warning("studio byok hmac key unavailable: %s %s",
                            type(exc).__name__, secret_id)
            _hmac_cache = (secret_id, b"", time.monotonic() + HMAC_FAILURE_CACHE_S)
            raise ByokUnavailableError() from None
        _hmac_cache = (secret_id, value, time.monotonic() + HMAC_CACHE_S)
        return value


# --------------------------------------------------------------------------- #
# Validation
# --------------------------------------------------------------------------- #
def check_key_format(api_key: Any) -> str:
    """Refuse anything but a printable-ASCII ``sk-ant-`` key of 20..512 chars.

    Raises :class:`ByokFormatError` with a fixed message; the input is never
    echoed.
    """
    if not isinstance(api_key, str):
        raise ByokFormatError()
    if not MIN_KEY_LEN <= len(api_key) <= MAX_KEY_LEN:
        raise ByokFormatError()
    if not all(0x21 <= ord(c) <= 0x7E for c in api_key):
        raise ByokFormatError()
    if not api_key.startswith(KEY_PREFIX):
        raise ByokFormatError()
    return api_key


def validate_anthropic_key(api_key: Any, *, http: Any = None) -> None:
    """Check the key with ONE zero-token request to Anthropic.

    ``GET /v1/models?limit=1``: 200 is valid, 401/403 raise
    :class:`ByokInvalidKeyError`, and any other status or transport error raises
    :class:`ByokValidationUnavailableError` (fail closed). The response body is
    never read.
    """
    key = check_key_format(api_key)
    client = http if http is not None else _default_http()
    try:
        response = client.get(
            ANTHROPIC_MODELS_URL,
            headers={"x-api-key": key, "anthropic-version": ANTHROPIC_VERSION},
            timeout=VALIDATION_TIMEOUT,
            allow_redirects=False,
        )
        status = int(getattr(response, "status_code", 0))
    except Exception:  # noqa: BLE001 - transport errors fail closed, never chained
        raise ByokValidationUnavailableError() from None
    if status == 200:
        return
    if status in (401, 403):
        raise ByokInvalidKeyError()
    raise ByokValidationUnavailableError()


# --------------------------------------------------------------------------- #
# Envelope helpers
# --------------------------------------------------------------------------- #
def _zero(buffer: Optional[bytearray]) -> None:
    if buffer is not None:
        buffer[:] = bytes(len(buffer))


def _bytes(value: Any) -> bytes:
    if isinstance(value, memoryview):
        return value.tobytes()
    if isinstance(value, (bytes, bytearray)):
        return bytes(value)
    raise TypeError("expected bytes")


def _seal(org_id: uuid.UUID, api_key: str, kms: Any) -> Dict[str, Any]:
    """Mint a data key, seal ``api_key``, and drop the plaintext data key."""
    plaintext_dk: Optional[bytearray] = None
    try:
        try:
            response = kms.generate_data_key(
                KeyId=kms_key_id(), KeySpec="AES_256",
                EncryptionContext=encryption_context(org_id),
            )
            plaintext_dk = bytearray(_bytes(response["Plaintext"]))
            blob = _bytes(response["CiphertextBlob"])
            key_id = response.get("KeyId") or kms_key_id()
        except ByokError:
            raise
        except Exception:  # noqa: BLE001 - KMS failure fails closed, never chained
            raise ByokUnavailableError() from None
        if (len(plaintext_dk) != DATA_KEY_LEN or not blob or not isinstance(key_id, str)
                or not 1 <= len(key_id) <= MAX_KMS_KEY_ID_LEN):
            raise ByokUnavailableError()
        nonce = os.urandom(NONCE_LEN)
        ciphertext = AESGCM(plaintext_dk).encrypt(nonce, api_key.encode("utf-8"), aad_for(org_id))
        return {"ciphertext": ciphertext, "nonce": nonce,
                "encrypted_data_key": blob, "kms_key_id": key_id}
    finally:
        _zero(plaintext_dk)
        plaintext_dk = None


def _open(org_id: uuid.UUID, row: Mapping[str, Any], kms: Any) -> str:
    """Unwrap the data key under the org's context and open the ciphertext."""
    plaintext_dk: Optional[bytearray] = None
    try:
        try:
            response = kms.decrypt(
                CiphertextBlob=_bytes(row["encrypted_data_key"]),
                KeyId=row["kms_key_id"],
                EncryptionContext=encryption_context(org_id),
            )
            plaintext_dk = bytearray(_bytes(response["Plaintext"]))
        except Exception:  # noqa: BLE001 - KMS refusal or outage, never chained
            raise ByokDecryptError() from None
        if len(plaintext_dk) != DATA_KEY_LEN:
            raise ByokDecryptError()
        nonce = _bytes(row["nonce"])
        if len(nonce) != NONCE_LEN:
            raise ByokDecryptError()
        try:
            plaintext = AESGCM(plaintext_dk).decrypt(
                nonce, _bytes(row["ciphertext"]), aad_for(org_id))
        except (InvalidTag, ValueError, TypeError):
            raise ByokDecryptError() from None
        try:
            return check_key_format(plaintext.decode("utf-8"))
        except (UnicodeDecodeError, ByokFormatError):
            raise ByokDecryptError() from None
    finally:
        _zero(plaintext_dk)
        plaintext_dk = None


def _require_idle(conn: Any) -> None:
    if conn.info.transaction_status != pq.TransactionStatus.IDLE:
        raise RuntimeError("studio byok needs an idle connection; it owns the transaction")


def _row(cur_result: Any) -> Optional[Mapping[str, Any]]:
    return cur_result.fetchone()


def _iso(value: Any) -> Optional[str]:
    if value is None:
        return None
    return value.isoformat() if hasattr(value, "isoformat") else str(value)


def _status_from(row: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
    if row is None:
        return dict(EMPTY_STATUS)
    return {
        "configured": True,
        "last4": row["last4"],
        "fingerprint_hmac": row["fingerprint_hmac"],
        "updated_at": _iso(row["updated_at"]),
    }


# --------------------------------------------------------------------------- #
# Vault operations
# --------------------------------------------------------------------------- #
def save_key(conn: Any, org_id: Any, api_key: Any, *, kms: Any = None, http: Any = None,
             hmac_key: Optional[bytes] = None) -> Dict[str, Any]:
    """Validate, seal and upsert the org's key. Returns metadata only.

    Order: format, Anthropic validation, fingerprint key, KMS and GCM, then one
    short upsert transaction. A rejected or unvalidated key never reaches KMS
    or the database. Saving again rotates the data key, nonce and ciphertext.
    """
    org = _org(org_id)
    _require_idle(conn)
    validate_anthropic_key(api_key, http=http)
    key = check_key_format(api_key)
    secret = hmac_key if hmac_key is not None else fingerprint_hmac_key()
    if not isinstance(secret, (bytes, bytearray)) or len(secret) < MIN_HMAC_KEY_BYTES:
        raise ByokUnavailableError()
    fingerprint = hmac.new(bytes(secret), key.encode("utf-8"), hashlib.sha256).hexdigest()
    last4 = key[-4:]
    sealed = _seal(org, key, kms if kms is not None else _default_kms())
    with conn.transaction():
        row = _row(conn.execute(
            "INSERT INTO studio_byok_keys "
            "(org_id, ciphertext, nonce, encrypted_data_key, kms_key_id, "
            " fingerprint_hmac, last4) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s) "
            "ON CONFLICT (org_id) DO UPDATE SET "
            " ciphertext = EXCLUDED.ciphertext, nonce = EXCLUDED.nonce, "
            " encrypted_data_key = EXCLUDED.encrypted_data_key, "
            " kms_key_id = EXCLUDED.kms_key_id, "
            " fingerprint_hmac = EXCLUDED.fingerprint_hmac, "
            " last4 = EXCLUDED.last4, updated_at = now() "
            "RETURNING last4, fingerprint_hmac, updated_at",
            (org, sealed["ciphertext"], sealed["nonce"], sealed["encrypted_data_key"],
             sealed["kms_key_id"], fingerprint, last4),
        ))
    return _status_from(row)


def get_key_status(conn: Any, org_id: Any) -> Dict[str, Any]:
    """Metadata only. Never selects ciphertext columns and never calls KMS."""
    org = _org(org_id)
    _require_idle(conn)
    with conn.transaction():
        row = _row(conn.execute(
            "SELECT last4, fingerprint_hmac, updated_at FROM studio_byok_keys "
            "WHERE org_id = %s",
            (org,),
        ))
    return _status_from(row)


def delete_key(conn: Any, org_id: Any) -> Dict[str, Any]:
    """Physically delete the org's row. Idempotent; no tombstone."""
    org = _org(org_id)
    _require_idle(conn)
    with conn.transaction():
        conn.execute("DELETE FROM studio_byok_keys WHERE org_id = %s", (org,))
    return dict(EMPTY_STATUS)


def _turn_row(conn: Any, org: uuid.UUID, require_active_plan: bool) -> Optional[Mapping[str, Any]]:
    """Read the sealed row, honoring ``studio_accounts`` once that table exists.

    Returns None when the vault table is absent, the org has no row, or (with
    ``require_active_plan``) ``studio_accounts`` exists and the org is not on an
    active ``studio_byok`` plan.
    """
    with conn.transaction():
        present = _row(conn.execute(
            "SELECT to_regclass('studio_byok_keys') IS NOT NULL AS vault, "
            "       to_regclass('studio_accounts') IS NOT NULL AS accounts"
        ))
        if present is None or not present["vault"]:
            return None
        if require_active_plan and present["accounts"]:
            account = _row(conn.execute(
                "SELECT plan, status FROM studio_accounts WHERE org_id = %s", (org,),
            ))
            if account is None or account["plan"] != "studio_byok" \
                    or account["status"] != "active":
                return None
        return _row(conn.execute(
            "SELECT ciphertext, nonce, encrypted_data_key, kms_key_id "
            "FROM studio_byok_keys WHERE org_id = %s",
            (org,),
        ))


def decrypt_for_turn(conn: Any, org_id: Any, *, kms: Any = None,
                     require_active_plan: bool = True) -> Optional[str]:
    """INTERNAL turn path only: return the org's plaintext key, or None.

    No HTTP vault route calls this. The SQL read commits before KMS is called;
    the plaintext data key is zeroed in ``finally``. A tampered row, a row
    copied from another org, or a KMS refusal raises :class:`ByokDecryptError`.
    The caller keeps the returned key in memory and never persists or logs it.
    """
    org = _org(org_id)
    _require_idle(conn)
    row = _turn_row(conn, org, require_active_plan)
    if row is None:
        return None
    return _open(org, row, kms if kms is not None else _default_kms())


# --------------------------------------------------------------------------- #
# Per-org model and effort (migration 0132). BYOK-only: the row cascades with
# the key row and is never read for a turn that did not decrypt the org's key.
# --------------------------------------------------------------------------- #
def settings_options() -> Dict[str, Any]:
    return {
        "models": list(BYOK_MODELS),
        "efforts": list(BYOK_EFFORTS),
        "default_effort": {"chat": DEFAULT_CHAT_EFFORT, "building": DEFAULT_BUILD_EFFORT},
    }


def _settings_status(row: Optional[Mapping[str, Any]], configured: bool) -> Dict[str, Any]:
    return {
        "configured": configured,
        "model": row["model"] if row is not None else None,
        "effort": row["effort"] if row is not None else None,
        **settings_options(),
    }


def _settings_row(conn: Any, org: uuid.UUID) -> Optional[Mapping[str, Any]]:
    """The org's settings row, or None when absent or the table is not migrated yet."""
    present = _row(conn.execute("SELECT to_regclass('studio_byok_settings') IS NOT NULL AS ok"))
    if present is None or not present["ok"]:
        return None
    return _row(conn.execute(
        "SELECT model, effort FROM studio_byok_settings WHERE org_id = %s", (org,)))


def get_settings(conn: Any, org_id: Any) -> Dict[str, Any]:
    """Metadata only; never selects ciphertext and never calls KMS."""
    org = _org(org_id)
    _require_idle(conn)
    with conn.transaction():
        keyed = _row(conn.execute(
            "SELECT to_regclass('studio_byok_keys') IS NOT NULL AS ok"))
        configured = False
        if keyed is not None and keyed["ok"]:
            configured = _row(conn.execute(
                "SELECT 1 AS one FROM studio_byok_keys WHERE org_id = %s", (org,))) is not None
        row = _settings_row(conn, org) if configured else None
    return _settings_status(row, configured)


def check_settings_value(field: str, value: Any) -> Optional[str]:
    """None clears; otherwise the value must be on the allowlist (exact, case-sensitive)."""
    if value is None:
        return None
    allowed = BYOK_MODELS if field == "model" else BYOK_EFFORTS
    if not isinstance(value, str) or value not in allowed:
        raise ByokSettingsFormatError()
    return value


def save_settings(conn: Any, org_id: Any, changes: Mapping[str, Any]) -> Dict[str, Any]:
    """Merge ``changes`` (keys among model, effort; None clears) into the org's row.

    Refuses with :class:`ByokNoKeyError` unless a key is linked. Allowlist is
    enforced here before any SQL; the migration CHECKs are the backstop.
    """
    org = _org(org_id)
    _require_idle(conn)
    if not changes or set(changes) - {"model", "effort"}:
        raise ByokSettingsFormatError()
    checked = {field: check_settings_value(field, value) for field, value in changes.items()}
    with conn.transaction():
        present = _row(conn.execute(
            "SELECT to_regclass('studio_byok_settings') IS NOT NULL AS ok"))
        if present is None or not present["ok"]:
            raise ByokUnavailableError()
        if _row(conn.execute(
                "SELECT 1 AS one FROM studio_byok_keys WHERE org_id = %s", (org,))) is None:
            raise ByokNoKeyError()
        current = _settings_row(conn, org)
        model = checked["model"] if "model" in checked else (current["model"] if current else None)
        effort = checked["effort"] if "effort" in checked else (current["effort"] if current else None)
        conn.execute(
            "INSERT INTO studio_byok_settings (org_id, model, effort) VALUES (%s, %s, %s) "
            "ON CONFLICT (org_id) DO UPDATE SET model = EXCLUDED.model, "
            " effort = EXCLUDED.effort, updated_at = now()",
            (org, model, effort),
        )
    return _settings_status({"model": model, "effort": effort}, True)


def turn_settings(conn: Any, org_id: Any) -> Dict[str, Optional[str]]:
    """INTERNAL turn path: the org's stored model and effort, allowlist re-checked.

    Called only after :func:`decrypt_for_turn` returned a key. Any stored value
    outside the allowlist, a missing table or a read failure reads as "unset".
    """
    org = _org(org_id)
    _require_idle(conn)
    out: Dict[str, Optional[str]] = {"model": None, "effort": None}
    try:
        with conn.transaction():
            row = _settings_row(conn, org)
    except Exception as exc:  # noqa: BLE001 - a settings fault must never block the turn
        _logger.warning("studio byok settings unavailable: %s", type(exc).__name__)
        return out
    if row is not None:
        if row["model"] in BYOK_MODELS:
            out["model"] = row["model"]
        if row["effort"] in BYOK_EFFORTS:
            out["effort"] = row["effort"]
    return out

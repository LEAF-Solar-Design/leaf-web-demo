"""Studio Lite self-serve OpenRouter OAuth PKCE key vault. SECRET PATH.

Exchanges a browser-initiated OpenRouter OAuth PKCE authorization code directly
from the backend (``POST https://openrouter.ai/api/v1/auth/keys``) so the
resulting user-owned ``sk-or-v1-...`` API key never enters the browser, then
seals it in ``studio_openrouter_keys`` (migration 0140) with the same KMS
envelope encryption contract as ``studio_byok.py``:

* KMS ``GenerateDataKey(KeySpec="AES_256")`` bound to
  ``{"purpose": "leaf-studio-openrouter", "org_id": <org>}``.
* AES-256-GCM with fresh 12-byte nonce and AAD
  ``leaf-studio-openrouter:v1:<org>``.
* Fixed error messages only; no exception, log line, or HTTP reply carries the
  authorization code, PKCE verifier, API key, data key, or upstream body.
* No HTTP route calls :func:`decrypt_for_turn`.
"""
from __future__ import annotations

import hashlib
import hmac
import os
import re
import uuid
from typing import Any, Dict, Mapping, Optional

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from . import studio_byok

ENCRYPTION_PURPOSE = "leaf-studio-openrouter"
AAD_PREFIX = "leaf-studio-openrouter:v1:"
KEY_PREFIX = "sk-or-v1-"
MIN_KEY_LEN = 20
MAX_KEY_LEN = 512

OPENROUTER_EXCHANGE_URL = "https://openrouter.ai/api/v1/auth/keys"
EXCHANGE_TIMEOUT = (3, 10)

# RFC 7636 PKCE verifier: 43..128 unreserved URL characters.
_VERIFIER_RE = re.compile(r"^[A-Za-z0-9._~-]{43,128}$")
_CODE_MAX_LEN = 512


class OpenRouterExchangeFormatError(studio_byok.ByokError):
    status_code = 422
    public_message = "OpenRouter authorization payload is invalid"


class OpenRouterExchangeRejectedError(studio_byok.ByokError):
    status_code = 422
    public_message = "OpenRouter authorization code was rejected"


class OpenRouterExchangeUnavailableError(studio_byok.ByokError):
    status_code = 502
    public_message = "Could not complete OpenRouter sign-in"


def encryption_context(org_id: uuid.UUID) -> Dict[str, str]:
    return {"purpose": ENCRYPTION_PURPOSE, "org_id": str(org_id)}


def aad_for(org_id: uuid.UUID) -> bytes:
    return f"{AAD_PREFIX}{org_id}".encode("ascii")


def byok_enabled(env: Optional[Mapping[str, str]] = None) -> bool:
    """OpenRouter BYOK is default off outside staging."""
    env = os.environ if env is None else env
    value = env.get("LEAF_STUDIO_OPENROUTER_BYOK")
    if value is None:
        return env.get("LEAF_RUNTIME_ENV", "").strip().lower() == "staging"
    return value.strip().lower() in {"1", "true", "yes", "on"}


def check_openrouter_key_format(api_key: Any) -> str:
    if not isinstance(api_key, str):
        raise studio_byok.ByokFormatError()
    if not MIN_KEY_LEN <= len(api_key) <= MAX_KEY_LEN:
        raise studio_byok.ByokFormatError()
    if not all(0x21 <= ord(c) <= 0x7E for c in api_key):
        raise studio_byok.ByokFormatError()
    if not api_key.startswith(KEY_PREFIX):
        raise studio_byok.ByokFormatError()
    return api_key


def check_pkce_inputs(code: Any, code_verifier: Any) -> tuple[str, str]:
    if (
        not isinstance(code, str)
        or not 1 <= len(code) <= _CODE_MAX_LEN
        or not all(0x21 <= ord(c) <= 0x7E for c in code)
    ):
        raise OpenRouterExchangeFormatError()
    if not isinstance(code_verifier, str) or not _VERIFIER_RE.fullmatch(code_verifier):
        raise OpenRouterExchangeFormatError()
    return code, code_verifier


def exchange_pkce_code(code: Any, code_verifier: Any, *, http: Any = None) -> str:
    """Exchange an OpenRouter OAuth PKCE code for a user-owned ``sk-or-v1-...`` key."""
    clean_code, clean_verifier = check_pkce_inputs(code, code_verifier)
    client = http if http is not None else studio_byok._default_http()
    try:
        response = client.post(
            OPENROUTER_EXCHANGE_URL,
            json={
                "code": clean_code,
                "code_verifier": clean_verifier,
                "code_challenge_method": "S256",
            },
            headers={"Accept": "application/json"},
            timeout=EXCHANGE_TIMEOUT,
            allow_redirects=False,
        )
        status = int(getattr(response, "status_code", 0))
    except Exception:  # noqa: BLE001 - fail closed, never chain transport details
        raise OpenRouterExchangeUnavailableError() from None

    if status in (400, 401, 403):
        raise OpenRouterExchangeRejectedError()
    if status != 200:
        raise OpenRouterExchangeUnavailableError()

    try:
        payload = response.json()
    except Exception:  # noqa: BLE001 - never echo upstream body
        raise OpenRouterExchangeUnavailableError() from None

    if not isinstance(payload, dict):
        raise OpenRouterExchangeUnavailableError()
    try:
        return check_openrouter_key_format(payload.get("key"))
    except studio_byok.ByokFormatError:
        raise OpenRouterExchangeUnavailableError() from None


def _seal(org_id: uuid.UUID, api_key: str, kms: Any) -> Dict[str, Any]:
    plaintext_dk: Optional[bytearray] = None
    try:
        try:
            response = kms.generate_data_key(
                KeyId=studio_byok.kms_key_id(),
                KeySpec="AES_256",
                EncryptionContext=encryption_context(org_id),
            )
            plaintext_dk = bytearray(studio_byok._bytes(response["Plaintext"]))
            blob = studio_byok._bytes(response["CiphertextBlob"])
            key_id = response.get("KeyId") or studio_byok.kms_key_id()
        except studio_byok.ByokError:
            raise
        except Exception:  # noqa: BLE001 - KMS failure fails closed, never chained
            raise studio_byok.ByokUnavailableError() from None
        if (
            len(plaintext_dk) != studio_byok.DATA_KEY_LEN
            or not blob
            or not isinstance(key_id, str)
            or not 1 <= len(key_id) <= studio_byok.MAX_KMS_KEY_ID_LEN
        ):
            raise studio_byok.ByokUnavailableError()
        nonce = os.urandom(studio_byok.NONCE_LEN)
        ciphertext = AESGCM(plaintext_dk).encrypt(nonce, api_key.encode("utf-8"), aad_for(org_id))
        return {
            "ciphertext": ciphertext,
            "nonce": nonce,
            "encrypted_data_key": blob,
            "kms_key_id": key_id,
        }
    finally:
        studio_byok._zero(plaintext_dk)
        plaintext_dk = None


def _open(org_id: uuid.UUID, row: Mapping[str, Any], kms: Any) -> str:
    plaintext_dk: Optional[bytearray] = None
    try:
        try:
            response = kms.decrypt(
                CiphertextBlob=studio_byok._bytes(row["encrypted_data_key"]),
                KeyId=row["kms_key_id"],
                EncryptionContext=encryption_context(org_id),
            )
            plaintext_dk = bytearray(studio_byok._bytes(response["Plaintext"]))
        except Exception:  # noqa: BLE001 - KMS refusal or outage, never chained
            raise studio_byok.ByokDecryptError() from None
        if len(plaintext_dk) != studio_byok.DATA_KEY_LEN:
            raise studio_byok.ByokDecryptError()
        nonce = studio_byok._bytes(row["nonce"])
        if len(nonce) != studio_byok.NONCE_LEN:
            raise studio_byok.ByokDecryptError()
        try:
            plaintext = AESGCM(plaintext_dk).decrypt(
                nonce, studio_byok._bytes(row["ciphertext"]), aad_for(org_id)
            )
        except (InvalidTag, ValueError, TypeError):
            raise studio_byok.ByokDecryptError() from None
        try:
            return check_openrouter_key_format(plaintext.decode("utf-8"))
        except (UnicodeDecodeError, studio_byok.ByokFormatError):
            raise studio_byok.ByokDecryptError() from None
    finally:
        studio_byok._zero(plaintext_dk)
        plaintext_dk = None


def connect_pkce(
    conn: Any,
    org_id: uuid.UUID,
    code: Any,
    code_verifier: Any,
    *,
    kms: Any = None,
    hmac_key: Optional[bytes] = None,
    http: Any = None,
) -> Dict[str, Any]:
    """Exchange PKCE code, seal the user-owned OpenRouter key, and store it for ``org_id``."""
    studio_byok._require_idle(conn)
    api_key = exchange_pkce_code(code, code_verifier, http=http)
    kms_client = kms if kms is not None else studio_byok._default_kms()
    key_bytes = hmac_key if hmac_key is not None else studio_byok.fingerprint_hmac_key()
    fp = hmac.new(key_bytes, api_key.encode("utf-8"), hashlib.sha256).hexdigest()
    sealed = _seal(org_id, api_key, kms_client)
    last4 = api_key[-4:]
    with conn.transaction():
        row = studio_byok._row(
            conn.execute(
                """
                INSERT INTO studio_openrouter_keys (
                    org_id, ciphertext, nonce, encrypted_data_key,
                    kms_key_id, fingerprint_hmac, last4, created_at, updated_at
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, now(), now())
                ON CONFLICT (org_id) DO UPDATE SET
                    ciphertext = EXCLUDED.ciphertext,
                    nonce = EXCLUDED.nonce,
                    encrypted_data_key = EXCLUDED.encrypted_data_key,
                    kms_key_id = EXCLUDED.kms_key_id,
                    fingerprint_hmac = EXCLUDED.fingerprint_hmac,
                    last4 = EXCLUDED.last4,
                    updated_at = now()
                RETURNING last4, fingerprint_hmac, updated_at
                """,
                (
                    org_id,
                    sealed["ciphertext"],
                    sealed["nonce"],
                    sealed["encrypted_data_key"],
                    sealed["kms_key_id"],
                    fp,
                    last4,
                ),
            )
        )
    return studio_byok._status_from(row)


def get_key_status(conn: Any, org_id: uuid.UUID) -> Dict[str, Any]:
    """Metadata only. Never calls KMS and never reads ciphertext."""
    studio_byok._require_idle(conn)
    with conn.transaction():
        row = studio_byok._row(
            conn.execute(
                """
                SELECT last4, fingerprint_hmac, updated_at
                  FROM studio_openrouter_keys
                 WHERE org_id = %s
                """,
                (org_id,),
            )
        )
    return studio_byok._status_from(row)


def delete_key(conn: Any, org_id: uuid.UUID) -> Dict[str, Any]:
    """Physical delete of the org's connected OpenRouter key."""
    studio_byok._require_idle(conn)
    with conn.transaction():
        conn.execute(
            "DELETE FROM studio_openrouter_keys WHERE org_id = %s",
            (org_id,),
        )
    return dict(studio_byok.EMPTY_STATUS)


def decrypt_for_turn(conn: Any, org_id: uuid.UUID, *, kms: Any = None) -> Optional[str]:
    """Internal turn/catalog path only. Never called by an HTTP vault route."""
    studio_byok._require_idle(conn)
    with conn.transaction():
        row = studio_byok._row(
            conn.execute(
                """
                SELECT ciphertext, nonce, encrypted_data_key, kms_key_id
                  FROM studio_openrouter_keys
                 WHERE org_id = %s
                """,
                (org_id,),
            )
        )
    if row is None:
        return None
    kms_client = kms if kms is not None else studio_byok._default_kms()
    return _open(org_id, row, kms_client)

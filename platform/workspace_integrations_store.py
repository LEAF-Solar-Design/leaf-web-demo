"""Workspace vault. Each operation owns its transactions. Only open_credential returns secrets."""
import json
import os
import re
from datetime import datetime, timezone
from functools import wraps
from uuid import UUID, uuid4

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .studio_byok import _default_kms, _require_idle, _zero, kms_key_id

META = ("org_id,id,slug,label,kind,auth_type,host,config_json,credential_last4,state,"
        "error_code,require_approval_for_reads,created_by,created_at,updated_at,last_used_at")
FIELDS = ("ciphertext", "nonce", "encrypted_data_key", "kms_key_id")
LIMIT = 25


class VaultError(Exception):
    code = "credential_unavailable"

    def __init__(self):
        super().__init__(self.code)


class CapacityError(VaultError):
    code = "integration_limit"


class Conflict(VaultError):
    code = "integration_conflict"


class Missing(VaultError):
    code = "unknown_integration"


class Invalid(VaultError):
    code = "invalid_arguments"


def _operation(fn):
    @wraps(fn)
    def run(conn, *args, **kwargs):
        try:
            _require_idle(conn)
            return fn(conn, *args, **kwargs)
        except VaultError:
            raise
        except Exception:
            raise VaultError() from None
    return run


def _context_for(org, integration):
    return dict(purpose="leaf-studio-integration", org_id=str(org), integration_id=str(integration))


def _aad_for(org, integration):
    return f"leaf-studio-integration:v1:{org}:{integration}".encode()


def _validate(kind, value):
    if kind == "pending":
        if isinstance(value, dict) and all(isinstance(value.get(k), str) and value[k]
                                           for k in ("state", "subject", "code_verifier", "redirect_uri")):
            return
    elif kind in ("api_key", "bearer", "oauth2"):
        token = value.get("access_token") if kind == "oauth2" and isinstance(value, dict) else value
        if (isinstance(token, str) and re.fullmatch(r"[!-~]{1,8192}", token)
                and (kind != "oauth2" or isinstance(value, dict))):
            return
    raise Invalid()


def _envelope(values):
    cipher, nonce, blob, kid = values
    if not (all(isinstance(v, bytes) for v in (cipher, nonce, blob))
            and 16 < len(cipher) <= 65552 and len(nonce) == 12 and 0 < len(blob) <= 6144
            and isinstance(kid, str) and 0 < len(kid) <= 2048):
        raise VaultError()
    return values


def _seal(org, integration, kind, value, kms):
    _validate(kind, value)
    key = plain = None
    try:
        plain = bytearray(json.dumps([kind, value], allow_nan=False), "utf8")
        if len(plain) > 65536:
            raise Invalid()
        result = (kms or _default_kms()).generate_data_key(
            KeyId=kms_key_id(), KeySpec="AES_256", EncryptionContext=_context_for(org, integration))
        key = bytearray(result.pop("Plaintext"))
        if len(key) != 32:
            raise VaultError()
        nonce = os.urandom(12)
        cipher = AESGCM(bytes(key)).encrypt(nonce, bytes(plain), _aad_for(org, integration))
        return _envelope((cipher, nonce, result["CiphertextBlob"], result.get("KeyId") or kms_key_id()))
    except Exception:
        raise VaultError() from None
    finally:
        _zero(key)
        _zero(plain)


def _open(org, integration, kind, row, kms):
    key = plain = None
    try:
        prefix = "payload_" if kind == "pending" else "credential_"
        cipher, nonce, blob, kid = _envelope(tuple(row[prefix + k] for k in FIELDS))
        result = (kms or _default_kms()).decrypt(
            KeyId=kid, CiphertextBlob=blob, EncryptionContext=_context_for(org, integration))
        key = bytearray(result.pop("Plaintext"))
        if len(key) != 32:
            raise VaultError()
        plain = bytearray(AESGCM(bytes(key)).decrypt(nonce, cipher, _aad_for(org, integration)))
        tag, value = json.loads(plain)
        if tag != kind:
            raise VaultError()
        _validate(kind, value)
        return value
    except Exception:
        raise VaultError() from None
    finally:
        _zero(key)
        _zero(plain)


def _config(config):
    if not isinstance(config, dict):
        raise Invalid()
    data = json.dumps(config, allow_nan=False)
    if len(data) > 65536:
        raise Invalid()
    return data


def _credential(org, integration, auth, secret, kms):
    if secret is None and auth in ("none", "oauth2"):
        return (None,) * 5
    last4 = secret[-4:] if isinstance(secret, str) and len(secret) > 4 else None
    return (*_seal(org, integration, auth, secret, kms), last4)


def _pending(org, integration, flow, kms):
    state, payload = flow
    if not re.fullmatch(r"[\w-]{32,128}", state, re.ASCII):
        raise Invalid()
    return (state, org, integration, *_seal(org, integration, "pending", dict(payload, state=state), kms))


def _insert_pending(conn, values):
    conn.execute("DELETE FROM workspace_integration_oauth_pending WHERE expires_at <= now() "
                 "OR (org_id=%s AND integration_id=%s)", values[1:3])
    conn.execute("INSERT INTO workspace_integration_oauth_pending "
                 "(state,org_id,integration_id,payload_ciphertext,payload_nonce,"
                 "payload_encrypted_data_key,payload_kms_key_id) VALUES (%s,%s,%s,%s,%s,%s,%s)", values)


@_operation
def create_integration(conn, org_id, *, slug, label, kind, auth_type, host, config_json,
                       created_by, secret=None, kms=None, integration_id=None, pending=None):
    org, iid = UUID(str(org_id)), UUID(str(integration_id)) if integration_id else uuid4()
    config = _config(config_json)
    state = "pending" if auth_type == "oauth2" and secret is None else "connected"
    sealed = _credential(org, iid, auth_type, secret, kms)
    flow = _pending(org, iid, pending, kms) if pending else None
    with conn.transaction():
        if not conn.execute("SELECT org_id FROM orgs WHERE org_id=%s FOR UPDATE", (org,)).fetchone():
            raise Missing()
        if conn.execute("SELECT count(*) AS n FROM workspace_integrations WHERE org_id=%s",
                        (org,)).fetchone()["n"] >= LIMIT:
            raise CapacityError()
        row = conn.execute(
            "INSERT INTO workspace_integrations (org_id,id,slug,label,kind,auth_type,host,config_json,"
            "created_by,state,credential_ciphertext,credential_nonce,credential_encrypted_data_key,"
            "credential_kms_key_id,credential_last4) VALUES (%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s,%s,%s,%s,%s,%s,%s) "
            "ON CONFLICT (org_id,slug) DO NOTHING RETURNING " + META,
            (org, iid, slug, label, kind, auth_type, host, config, created_by, state, *sealed)).fetchone()
        if not row:
            raise Conflict()
        if flow:
            _insert_pending(conn, flow)
        return row


@_operation
def list_integrations(conn, org_id):
    with conn.transaction():
        return conn.execute("SELECT " + META + " FROM workspace_integrations WHERE org_id=%s "
                            "ORDER BY slug LIMIT 25", (org_id,)).fetchall()


@_operation
def get_integration(conn, org_id, integration_id):
    with conn.transaction():
        row = conn.execute("SELECT " + META + " FROM workspace_integrations WHERE org_id=%s AND id=%s",
                           (org_id, integration_id)).fetchone()
        if not row:
            raise Missing()
        return row


_ANY_REVISION = object()


@_operation
def open_credential(conn, org_id, integration_id, kms=None, *, expected=_ANY_REVISION):
    """For execution, read only the connected revision that authorized the call."""
    org, iid = UUID(str(org_id)), UUID(str(integration_id))
    sql = ("SELECT auth_type,credential_ciphertext,credential_nonce,"
           "credential_encrypted_data_key,credential_kms_key_id FROM workspace_integrations "
           "WHERE org_id=%s AND id=%s ")
    if expected is _ANY_REVISION:
        sql += "AND state IN ('connected','error')"
        params = (org, iid)
    else:
        sql += "AND updated_at=%s AND state='connected' FOR SHARE"
        params = (org, iid, expected)
    with conn.transaction():
        row = conn.execute(sql, params).fetchone()
    if not row:
        raise Missing()
    return None if row["auth_type"] == "none" else _open(org, iid, row["auth_type"], row, kms)


@_operation
def update_integration(conn, org_id, integration_id, *, expected, secret=None, kms=None, **changes):
    if changes.keys() - {"label", "require_approval_for_reads", "config_json", "state", "error_code"}:
        raise Invalid()
    if "config_json" in changes:
        changes["config_json"] = _config(changes["config_json"])
    if secret is not None:
        row = get_integration(conn, org_id, integration_id)
        values = _credential(row["org_id"], row["id"], row["auth_type"], secret, kms)
        changes.update(zip(("credential_" + k for k in (*FIELDS, "last4")), values))
        changes.update(state="connected", error_code=None)
    assignments = [k + ("=%s::jsonb" if k == "config_json" else "=%s") for k in changes]
    assignments.append("updated_at=clock_timestamp()")
    with conn.transaction():
        row = conn.execute("UPDATE workspace_integrations SET " + ",".join(assignments) +
                           " WHERE org_id=%s AND id=%s AND updated_at=%s RETURNING " + META,
                           (*changes.values(), org_id, integration_id, expected)).fetchone()
        if not row:
            raise Conflict()
        if secret is not None:
            conn.execute("DELETE FROM workspace_integration_oauth_pending WHERE org_id=%s AND integration_id=%s",
                         (org_id, integration_id))
        return row


def rotate_credential(conn, org_id, integration_id, secret, *, expected, kms=None):
    if secret is None:
        raise Invalid()
    return update_integration(conn, org_id, integration_id, expected=expected, secret=secret, kms=kms)


@_operation
def delete_integration(conn, org_id, integration_id):
    with conn.transaction():
        if not conn.execute("DELETE FROM workspace_integrations WHERE org_id=%s AND id=%s RETURNING id",
                            (org_id, integration_id)).fetchone():
            raise Missing()


@_operation
def save_pending(conn, org_id, integration_id, state, payload, *, expected, kms=None):
    values = _pending(org_id, integration_id, (state, payload), kms)
    with conn.transaction():
        if not conn.execute("UPDATE workspace_integrations SET updated_at=clock_timestamp() "
                            "WHERE org_id=%s AND id=%s AND auth_type='oauth2' AND updated_at=%s RETURNING id",
                            (org_id, integration_id, expected)).fetchone():
            raise Conflict()
        _insert_pending(conn, values)


@_operation
def pop_pending(conn, state, kms=None):
    with conn.transaction():
        row = conn.execute(
            "DELETE FROM workspace_integration_oauth_pending p USING workspace_integrations i "
            "WHERE p.state=%s AND p.expires_at>now() AND p.org_id=i.org_id AND p.integration_id=i.id "
            "RETURNING p.org_id,p.integration_id,p.payload_ciphertext,p.payload_nonce,"
            "p.payload_encrypted_data_key,p.payload_kms_key_id,i.updated_at", (state,)).fetchone()
    if not row:
        raise Missing()
    payload = _open(row["org_id"], row["integration_id"], "pending", row, kms)
    if payload.pop("state") != state:
        raise VaultError()
    return row["org_id"], row["integration_id"], row["updated_at"], payload


@_operation
def consume_jti(conn, jti, expires_at):
    if not isinstance(jti, str) or not re.fullmatch(r"[!-~]{1,256}", jti):
        return False
    if type(expires_at) in (int, float):
        expires_at = datetime.fromtimestamp(expires_at, timezone.utc)
    if not isinstance(expires_at, datetime) or not expires_at.tzinfo:
        return False
    with conn.transaction():
        conn.execute("DELETE FROM workspace_integration_jti WHERE expires_at<=now()")
        return bool(conn.execute("INSERT INTO workspace_integration_jti (jti,expires_at) "
                                 "SELECT %s,%s WHERE %s>now() ON CONFLICT DO NOTHING RETURNING jti",
                                 (jti, expires_at, expires_at)).fetchone())

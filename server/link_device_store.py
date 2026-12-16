"""Per-user LocalLink device registry (leaf.link.v1), owner-bound.

Separate from the device-bridge v1 registry (device_store.py) but signed with
the same LEAF-DEVICE-V1 scheme. A device is owned by exactly one
(tenant_id, owner_subject) pair; every user-facing read is scoped by both.
Storage mode follows device_store.store_mode(): sqlite for tests and local,
postgres when deployed (platform/migrations/0144_link_devices.sql).
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import sqlite3
import uuid

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

import platform_link
from device_auth import _decode
from device_store import store_mode
from lab_artifacts import StoreUnavailable, _SQL

MAX_DEVICES = 10
MAX_MODULES = 4
MAX_ENDPOINTS = 8
MAX_MODELS = 200
NONCE_WINDOW_S = 120
ONLINE_S = 90
EXPIRY = timedelta(days=30)

_SQLITE_SCHEMA = """
CREATE TABLE IF NOT EXISTS link_devices (
 device_id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, owner_subject TEXT NOT NULL,
 public_key TEXT NOT NULL UNIQUE, label TEXT NOT NULL, platform TEXT NOT NULL,
 link_version TEXT NOT NULL, link_api TEXT NOT NULL,
 modules TEXT NOT NULL DEFAULT '[]', endpoints TEXT NOT NULL DEFAULT '[]',
 tool_call_probe TEXT, detect_requested INTEGER NOT NULL DEFAULT 0,
 created_at TEXT NOT NULL, last_seen TEXT NOT NULL, revoked_at TEXT
);
CREATE INDEX IF NOT EXISTS link_devices_owner_idx ON link_devices (tenant_id, owner_subject);
CREATE TABLE IF NOT EXISTS link_device_nonces (
 device_id TEXT NOT NULL, nonce TEXT NOT NULL, seen_at TEXT NOT NULL,
 PRIMARY KEY (device_id, nonce)
);
"""


class DeviceLimit(ValueError):
    pass


class DeviceKeyInUse(ValueError):
    pass


def _now():
    return datetime.now(timezone.utc)


def _date(value):
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if not isinstance(value, datetime) or value.tzinfo is None:
        raise ValueError("invalid_link_device_time")
    return value.astimezone(timezone.utc)


def _text(value, maximum=200, minimum=1):
    if not isinstance(value, str) or not minimum <= len(value) <= maximum or not value.strip():
        raise ValueError("invalid_link_device_field")
    return value


def _uuid(value):
    if not isinstance(value, str):
        return None
    try:
        parsed = uuid.UUID(value)
    except ValueError:
        return None
    return str(parsed) if str(parsed) == value.lower() else None


def load_public_key(value):
    """The stored key path: a 43-char base64url string of 32 raw bytes."""
    if not isinstance(value, str) or len(value) != 43:
        raise ValueError("invalid_link_device_public_key")
    return Ed25519PublicKey.from_public_bytes(_decode(value, 32))


def _bounded_json(value, limit):
    encoded = json.dumps(value, allow_nan=False, separators=(",", ":"))
    if len(encoded.encode("utf-8")) > limit:
        raise ValueError("invalid_link_device_payload")
    return encoded


def validate_modules(modules):
    if not isinstance(modules, list) or len(modules) > MAX_MODULES:
        raise ValueError("invalid_link_device_payload")
    ids = set()
    for module in modules:
        if not isinstance(module, dict) or not isinstance(module.get("id"), str) \
                or not 1 <= len(module["id"]) <= 64:
            raise ValueError("invalid_link_device_payload")
        for key in ("version", "state"):
            if key in module and (not isinstance(module[key], str) or len(module[key]) > 64):
                raise ValueError("invalid_link_device_payload")
        ids.add(module["id"])
    if len(ids) != len(modules):
        raise ValueError("invalid_link_device_payload")
    return _bounded_json(modules, 16_384)


def validate_endpoints(endpoints):
    if not isinstance(endpoints, list) or len(endpoints) > MAX_ENDPOINTS:
        raise ValueError("invalid_link_device_payload")
    for endpoint in endpoints:
        if not isinstance(endpoint, dict):
            raise ValueError("invalid_link_device_payload")
        models = endpoint.get("models", [])
        if not isinstance(models, list) or len(models) > MAX_MODELS or any(
                not isinstance(model, str) or not 1 <= len(model) <= 256 for model in models):
            raise ValueError("invalid_link_device_payload")
    return _bounded_json(endpoints, 524_288)


def validate_probe(probe):
    if probe is None:
        return None
    if not isinstance(probe, dict):
        raise ValueError("invalid_link_device_payload")
    return _bounded_json(probe, 16_384)


def _lock(sql, key):
    if sql.postgres:
        sql.execute("SELECT pg_advisory_xact_lock(hashtextextended(?, 0))", ("link-device:" + key,))


def _run(key, operation, *, write=False):
    if store_mode() == "postgres":
        def transaction(conn):
            sql = _SQL(conn, True)
            if write:
                _lock(sql, key)
            return operation(sql)

        return platform_link.platform_db().run_transaction(transaction)
    db_path = os.environ.get("LEAF_LINK_DEVICE_DB") or os.environ.get("LEAF_DEVICE_DB")
    if not db_path or not db_path.strip():
        raise StoreUnavailable("link_device_db_unset")
    path = Path(db_path).resolve()
    state_root = Path("/data/state").resolve()
    if path == state_root or state_root in path.parents:
        raise StoreUnavailable("link_device_sqlite_path_forbidden")
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.executescript(_SQLITE_SCHEMA)
        conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
        result = operation(_SQL(conn, False))
        conn.commit()
        return result
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.close()


def _row(row):
    if row is None:
        return None
    result = dict(row)
    for key, value in result.items():
        if isinstance(value, datetime):
            result[key] = value.astimezone(timezone.utc).isoformat()
        elif isinstance(value, uuid.UUID):
            result[key] = str(value)
        elif key in {"modules", "endpoints", "tool_call_probe"} and isinstance(value, str):
            result[key] = json.loads(value)
    result["detect_requested"] = bool(result.get("detect_requested"))
    return result


def _json(sql):
    return "?::jsonb" if sql.postgres else "?"


def _device(sql, device_id):
    return _row(sql.execute("SELECT * FROM link_devices WHERE device_id=?", (device_id,)).fetchone())


def is_revoked(row, now=None):
    """Revoked, or silent for 30 days (expired devices read as revoked)."""
    if row["revoked_at"] is not None:
        return True
    return (now or _now()) - _date(row["last_seen"]) > EXPIRY


def is_online(row, now=None):
    return not is_revoked(row, now) and ((now or _now()) - _date(row["last_seen"])).total_seconds() < ONLINE_S


def owns(row, tenant_id, owner_subject):
    return (row is not None and isinstance(tenant_id, str) and isinstance(owner_subject, str)
            and row["tenant_id"] == tenant_id and row["owner_subject"] == owner_subject)


def register_device(tenant_id, owner_subject, public_key, label, platform, link_version, link_api):
    _text(tenant_id)
    _text(owner_subject, 512)
    _text(label, 64)
    _text(platform, 64)
    _text(link_version, 64)
    _text(link_api, 64)
    load_public_key(public_key)
    owner_key = "owner:" + tenant_id + "\n" + owner_subject

    def operation(sql):
        now = _now()
        rows = sql.execute("SELECT revoked_at,last_seen FROM link_devices WHERE tenant_id=? AND owner_subject=?"
                           " AND revoked_at IS NULL", (tenant_id, owner_subject)).fetchall()
        if sum(1 for row in rows if not is_revoked(_row(row), now)) >= MAX_DEVICES:
            raise DeviceLimit("device_limit")
        # Serialize the global key claim as well as enforcing its UNIQUE key.
        _lock(sql, "key:" + public_key)
        if sql.execute("SELECT device_id FROM link_devices WHERE public_key=?", (public_key,)).fetchone():
            raise DeviceKeyInUse("device_key_in_use")
        device_id = str(uuid.uuid4())
        sql.execute("INSERT INTO link_devices (device_id,tenant_id,owner_subject,public_key,label,platform,"
                    "link_version,link_api,created_at,last_seen) VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (device_id, tenant_id, owner_subject, public_key, label, platform, link_version,
                     link_api, now.isoformat(), now.isoformat()))
        return _device(sql, device_id)

    return _run(owner_key, operation, write=True)


def get_device(device_id):
    device_id = _uuid(device_id)
    if device_id is None:
        return None
    return _run("id:" + device_id, lambda sql: _device(sql, device_id))


def get_owned_device(tenant_id, owner_subject, device_id):
    """The row only when owned by (tenant_id, owner_subject); revoked rows included."""
    row = get_device(device_id)
    return row if owns(row, tenant_id, owner_subject) else None


def list_devices(tenant_id, owner_subject):
    _text(tenant_id)
    _text(owner_subject, 512)
    return _run("owner:" + tenant_id, lambda sql: [_row(row) for row in sql.execute(
        "SELECT * FROM link_devices WHERE tenant_id=? AND owner_subject=? ORDER BY created_at,device_id",
        (tenant_id, owner_subject)).fetchall()])


def remember_nonce(device_id, nonce, now):
    """True once per (device, nonce) inside the replay window; None when revoked."""
    device_id = _uuid(device_id)
    if device_id is None or not isinstance(nonce, str) or re.fullmatch(r"[A-Za-z0-9_-]{21}[AQgw]", nonce) is None:
        raise ValueError("invalid_link_device_nonce")
    now = _date(now)

    def operation(sql):
        row = _device(sql, device_id)
        if row is None or is_revoked(row, now):
            return None
        sql.execute("DELETE FROM link_device_nonces WHERE device_id=? AND seen_at<=?",
                    (device_id, (now - timedelta(seconds=NONCE_WINDOW_S)).isoformat()))
        return sql.execute("INSERT INTO link_device_nonces (device_id,nonce,seen_at) VALUES (?,?,?)"
                           " ON CONFLICT (device_id,nonce) DO NOTHING",
                           (device_id, nonce, now.isoformat())).rowcount == 1

    return _run("id:" + device_id, operation, write=True)


def heartbeat(tenant_id, owner_subject, device_id, link_version, link_api, modules,
              endpoints=None, tool_call_probe=None):
    """Record a heartbeat; returns the prior detect flag (and clears it), or None."""
    _text(link_version, 64)
    _text(link_api, 64)
    modules_json = validate_modules(modules)
    endpoints_json = validate_endpoints(endpoints) if endpoints is not None else None
    probe_json = validate_probe(tool_call_probe)
    device_id = _uuid(device_id)
    if device_id is None:
        return None

    def operation(sql):
        now = _now()
        row = _device(sql, device_id)
        if not owns(row, tenant_id, owner_subject) or is_revoked(row, now):
            return None
        sets = ["link_version=?", "link_api=?", "modules=" + _json(sql), "last_seen=?",
                "detect_requested=" + ("FALSE" if sql.postgres else "0")]
        params = [link_version, link_api, modules_json, now.isoformat()]
        if endpoints_json is not None:
            sets.append("endpoints=" + _json(sql))
            params.append(endpoints_json)
        if tool_call_probe is not None:
            sets.append("tool_call_probe=" + _json(sql))
            params.append(probe_json)
        sql.execute("UPDATE link_devices SET " + ",".join(sets) + " WHERE device_id=? AND revoked_at IS NULL",
                    tuple(params) + (device_id,))
        return row["detect_requested"]

    return _run("id:" + device_id, operation, write=True)


def request_detect(tenant_id, owner_subject, device_id):
    device_id = _uuid(device_id)
    if device_id is None:
        return False

    def operation(sql):
        row = _device(sql, device_id)
        if not owns(row, tenant_id, owner_subject) or is_revoked(row):
            return False
        sql.execute("UPDATE link_devices SET detect_requested=" + ("TRUE" if sql.postgres else "1") +
                    " WHERE device_id=?", (device_id,))
        return True

    return _run("id:" + device_id, operation, write=True)


def revoke_device(tenant_id, owner_subject, device_id):
    device_id = _uuid(device_id)
    if device_id is None:
        return False

    def operation(sql):
        row = _device(sql, device_id)
        if not owns(row, tenant_id, owner_subject) or is_revoked(row):
            return False
        sql.execute("UPDATE link_devices SET revoked_at=COALESCE(revoked_at,?) WHERE device_id=?",
                    (_now().isoformat(), device_id))
        return True

    return _run("id:" + device_id, operation, write=True)

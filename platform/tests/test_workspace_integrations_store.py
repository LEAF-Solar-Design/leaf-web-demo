"""Exercise vault invariants without a network or PostgreSQL."""
import time
import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from psycopg import pq

from leaf_platform import db, workspace_integrations_store as vault


class FakeKms:
    def __init__(self, conn=None):
        self.conn = conn
        self.keys = {}

    def idle(self):
        if self.conn:
            assert self.conn.info.transaction_status == pq.TransactionStatus.IDLE

    def generate_data_key(self, **kwargs):
        self.idle()
        key, blob = os.urandom(32), os.urandom(40)
        self.keys[blob] = (key, kwargs["EncryptionContext"])
        return dict(Plaintext=key, CiphertextBlob=blob)

    def decrypt(self, CiphertextBlob, **kwargs):
        self.idle()
        # Deliberately ignore context to test the independent GCM binding.
        return dict(Plaintext=self.keys[CiphertextBlob][0])


class FakeConn:
    """SQLite executes the real filters and mutations. Translate PostgreSQL syntax only."""
    def __init__(self):
        self.info = SimpleNamespace(transaction_status=pq.TransactionStatus.IDLE)
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.db.create_function("clock_timestamp", 0, lambda: str(uuid4()))
        self.now = datetime.now(timezone.utc)
        self.db.create_function("now", 0, lambda: str(self.now))
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.executescript("""
            CREATE TABLE orgs(org_id PRIMARY KEY);
            CREATE TABLE workspace_integrations(
                id PRIMARY KEY,org_id,slug,label,kind,auth_type,host,config_json,created_by,
                credential_ciphertext,credential_nonce,credential_encrypted_data_key,credential_kms_key_id,
                credential_last4,state,error_code,created_at,updated_at DEFAULT (clock_timestamp()),
                last_used_at,require_approval_for_reads DEFAULT 0, UNIQUE(org_id,slug));
            CREATE TABLE workspace_integration_oauth_pending(
                state PRIMARY KEY,org_id,integration_id REFERENCES workspace_integrations(id) ON DELETE CASCADE,
                payload_ciphertext,payload_nonce,payload_encrypted_data_key,payload_kms_key_id,
                expires_at DEFAULT '9999');
            CREATE TABLE workspace_integration_jti(jti PRIMARY KEY,expires_at);
        """)

    @contextmanager
    def transaction(self):
        self.info.transaction_status = pq.TransactionStatus.INTRANS
        try:
            with self.db:
                yield
        finally:
            self.info.transaction_status = pq.TransactionStatus.IDLE

    def execute(self, sql, params=()):
        sql = sql.replace("%s", "?").replace(" FOR UPDATE", "").replace(" FOR SHARE", "").replace("::jsonb", "")
        if " USING workspace_integrations i " in sql:
            sql = ("DELETE FROM workspace_integration_oauth_pending WHERE state=? AND expires_at>now() "
                   "RETURNING *, (SELECT updated_at FROM workspace_integrations WHERE id=integration_id) AS updated_at")
        if "ORDER BY slug" in sql:
            self.list_columns = sql.split(" FROM ")[0]
        return self.db.execute(sql, tuple(str(v) if isinstance(v, (datetime, UUID)) else v for v in params))


@pytest.fixture
def setup():
    conn = FakeConn()
    org = uuid4()
    conn.db.execute("INSERT INTO orgs VALUES (?)", (str(org),))
    yield conn, org, FakeKms(conn)
    conn.db.close()


SECRET = "vault-test-secret"


def create(conn, org, kms, slug="erp", oauth=False):
    return vault.create_integration(conn, org, slug=slug, label="ERP", kind="mcp_remote",
                                    auth_type="oauth2" if oauth else "bearer", host="erp.example",
                                    config_json={}, created_by="user", kms=kms,
                                    secret=None if oauth else SECRET)


def test_list_rotation_and_physical_removal(setup):
    conn, org, kms = setup
    row = create(*setup)
    iid = row["id"]
    assert next(iter(kms.keys.values()))[1] == dict(
        purpose="leaf-studio-integration", org_id=str(org), integration_id=iid)
    assert vault.open_credential(conn, org, iid, kms) == SECRET
    assert SECRET not in repr([dict(r) for r in vault.list_integrations(conn, org)])
    assert all("credential_" + k not in conn.list_columns for k in vault.FIELDS)
    with pytest.raises(vault.Missing):
        vault.delete_integration(conn, uuid4(), iid)
    vault.rotate_credential(conn, org, iid, "changed-token", expected=row["updated_at"], kms=kms)
    assert vault.open_credential(conn, org, iid, kms) == "changed-token"
    with pytest.raises(vault.Conflict):
        vault.update_integration(conn, org, iid, expected=row["updated_at"], state="error")
    vault.delete_integration(conn, org, iid)
    assert not conn.db.execute("SELECT 1 FROM workspace_integrations").fetchone()


@pytest.mark.parametrize("tamper", ["org_id", "id", "credential_ciphertext", "credential_nonce"])
def test_cross_binding_and_tamper(setup, tamper):
    conn, org, kms = setup
    iid = create(*setup)["id"]
    value = str(uuid4()) if tamper in ("org_id", "id") else b"x" * 32
    conn.db.execute(f"UPDATE workspace_integrations SET {tamper}=?", (value,))
    with pytest.raises(vault.VaultError) as err:
        vault.open_credential(conn, value if tamper == "org_id" else org,
                              value if tamper == "id" else iid, kms)
    assert SECRET not in str(err.value) and err.value.__cause__ is None


def test_locked_capacity_and_duplicate(setup):
    create(*setup)
    with pytest.raises(vault.Conflict):
        create(*setup)
    for i in range(24):
        create(*setup, str(i))
    with pytest.raises(vault.CapacityError):
        create(*setup, "overflow")


FLOW = dict(subject="user", code_verifier="private-verifier", redirect_uri="https://app.example/cb")


def test_pending_consumed_once_expires_and_cascades(setup):
    conn, org, kms = setup
    iid = create(*setup, oauth=True)["id"]

    def save(state):
        version = vault.get_integration(conn, org, iid)["updated_at"]
        vault.save_pending(conn, org, iid, state, FLOW, expected=version, kms=kms)
    state = "s" * 43
    save(state)
    assert "private-verifier" not in repr(tuple(conn.db.execute(
        "SELECT * FROM workspace_integration_oauth_pending").fetchone()))
    assert vault.pop_pending(conn, state, kms)[-1] == FLOW
    with pytest.raises(vault.Missing):
        vault.pop_pending(conn, state, kms)
    save(state)
    conn.db.execute("UPDATE workspace_integration_oauth_pending SET expires_at='2000'")
    with pytest.raises(vault.Missing):
        vault.pop_pending(conn, state, kms)
    save("t" * 43)
    vault.delete_integration(conn, org, iid)
    assert not conn.db.execute("SELECT 1 FROM workspace_integration_oauth_pending").fetchone()


def test_replay_pruning(setup):
    conn, _, _ = setup
    exp = conn.now + timedelta(seconds=30)
    assert vault.consume_jti(conn, "one", exp)
    assert not vault.consume_jti(conn, "one", exp)
    conn.now = exp
    assert not vault.consume_jti(conn, "two", exp)
    assert not conn.db.execute("SELECT 1 FROM workspace_integration_jti").fetchone()


def test_rotation_cancels_inflight_oauth(setup):
    conn, org, kms = setup
    row = create(*setup, oauth=True)
    state = uuid4().hex
    vault.save_pending(conn, org, row["id"], state, FLOW, expected=row["updated_at"], kms=kms)
    current = vault.get_integration(conn, org, row["id"])
    vault.rotate_credential(conn, org, row["id"], {"access_token": SECRET},
                            expected=current["updated_at"], kms=kms)
    with pytest.raises(vault.Missing):
        vault.pop_pending(conn, state, kms)


def test_postgres_concurrent_admission_and_consumption(make_org):
    org, kms = make_org().org_id, FakeKms()
    state, jti = uuid4().hex, uuid4().hex
    with db.connection() as conn:
        row = create(conn, org, kms, oauth=True)
        vault.save_pending(conn, org, row["id"], state, FLOW, expected=row["updated_at"], kms=kms)
        for i in range(23):
            create(conn, org, kms, str(i))

    def race(index):
        with db.connection() as conn:
            try:
                create(conn, org, kms, f"r{index}")
                admitted = True
            except vault.CapacityError:
                admitted = False
            try:
                vault.pop_pending(conn, state, kms)
                popped = True
            except vault.Missing:
                popped = False
            return admitted, popped, vault.consume_jti(conn, jti, time.time()+30)

    with ThreadPoolExecutor(2) as pool:
        assert [sum(x) for x in zip(*pool.map(race, range(2)))] == [1, 1, 1]
    with db.connection() as conn:
        row = vault.get_integration(conn, org, row["id"])
        vault.save_pending(conn, org, row["id"], state, FLOW, expected=row["updated_at"], kms=kms)
        vault.delete_integration(conn, org, row["id"])
        with pytest.raises(vault.Missing):
            vault.pop_pending(conn, state, kms)


def test_executor_read_requires_current_connected_revision(setup):
    conn, org, kms = setup
    row = create(*setup)
    iid, version = row["id"], row["updated_at"]
    assert vault.open_credential(conn, org, iid, kms, expected=version) == SECRET
    for wrong in (None, "stale"):
        with pytest.raises(vault.Missing):
            vault.open_credential(conn, org, iid, kms, expected=wrong)
    with pytest.raises(vault.Missing):
        vault.open_credential(conn, uuid4(), iid, kms, expected=version)
    changed = vault.update_integration(conn, org, iid, expected=version, state="error")
    with pytest.raises(vault.Missing):
        vault.open_credential(conn, org, iid, kms, expected=changed["updated_at"])
    assert vault.open_credential(conn, org, iid, kms) == SECRET


def test_public_connector_still_checks_revision_without_decrypting(setup):
    conn, org, kms = setup
    row = vault.create_integration(conn, org, slug="docs", label="Docs", kind="mcp_remote",
                                   auth_type="none", host="learn.microsoft.com",
                                   config_json={}, created_by="user", kms=kms)
    assert vault.open_credential(conn, org, row["id"], kms, expected=row["updated_at"]) is None
    assert not kms.keys
    with pytest.raises(vault.Missing):
        vault.open_credential(conn, org, row["id"], kms, expected="stale")

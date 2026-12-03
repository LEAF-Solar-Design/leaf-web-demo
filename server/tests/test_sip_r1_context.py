"""Exact canonical byte binding and project capability acceptance cases."""
from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import UUID
import hashlib

import pytest

import checkout_capability as caps
import deps
import platform_link
import solar_project_context as service

O1, O2, P1, P2, D1, D2, V1, V2, A, B = [UUID(int=n) for n in range(1, 11)]
DIGEST = "44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a"
NOW = datetime(2030, 1, 1, tzinfo=timezone.utc)


class Memory:
    """Injected canonical records, blobs and rollback-capable transactions."""

    INITIAL_PUBLICATION_SCHEMA = service.graph_store().INITIAL_PUBLICATION_SCHEMA

    def __init__(self):
        self.tenant = deps.TenantContext(str(O1), org_id=str(O1), subject="synthetic-editor")
        self.binding = SimpleNamespace(platform_tenant_id=O1, binding_id=A)
        self.role = "editor"
        self.project_status = "active"
        self.project_deleted_at = None
        self.artifact_status = "active"
        self.authority = "postgres_canonical"
        self.org_status = "active"
        self.blobs = {}
        self.reads = []
        self.accesses = []
        self.mutations = []
        self.checkout = None
        self.last_fence = 0
        self.now = NOW
        self.versions = {}
        self.drain = None
        for version_id, seq in ((V1, 1), (V2, 2)):
            key = f"tenants/{O1}/drawings/{D1}/v/{seq:08d}.intake.json"
            object_key = f"tenants/{O1}/drawings/{D1}/v/{seq:08d}.dwg"
            self.versions[version_id] = SimpleNamespace(
                version_id=version_id, drawing_id=D1, org_id=O1, project_id=P1, seq=seq,
                deleted_at=None, intake_ref=key, oss_object=object_key,
                provenance={"schema": "leaf.drawing-import.v1", "source": {
                    "kind": "account_upload", "tenant_id": str(O1), "drawing_id": str(D1),
                    "version": seq, "intake": {"ref": key, "sha256": DIGEST},
                    "stored_object": {"ref": object_key}}})
            self.blobs[key] = b"{}"

    def require_access(self, tenant, project_id, *, write, binding=None):
        self.accesses.append(write)
        if str(tenant) != str(O1) or project_id != P1 or self.project_status == "deleted" or self.project_deleted_at:
            raise LookupError()
        if self.role is None or (write and self.role not in {"owner", "editor"}):
            raise platform_link.ProjectSessionForbidden()
        return str(O1)

    def resolve_authority(self, org_id, project_id):
        if org_id != O1 or project_id != P1:
            raise platform_link.ProjectAuthorityNotFound()
        if self.authority != "postgres_canonical":
            raise platform_link.ProjectAuthorityRequired()
        return {"org_id": org_id, "project_id": project_id, "authority_mode": self.authority}

    def resolve_version_binding(self, org_id, project_id, version_id, *, drawing_id=None, conn=None):
        version = self.versions.get(version_id)
        if (org_id != O1 or project_id != P1 or version is None or version.deleted_at
                or self.artifact_status != "active" or (drawing_id is not None and drawing_id != D1)):
            service.refuse("CONTEXT_NOT_FOUND")
        head = max((v for v in self.versions.values() if not v.deleted_at), key=lambda v: v.seq)
        return service.VersionBinding(org_id, project_id, D1, version_id, head.version_id,
                                      version_id == head.version_id, version)

    def get(self, key):
        self.reads.append(key)
        return self.blobs[key]

    def get_checkout(self, org_id, project_id, drawing_id, *, conn=None, for_update=False):
        if org_id != O1 or project_id != P1 or drawing_id != D1:
            service.refuse("CONTEXT_NOT_FOUND")
        return service.CheckoutState(org_id, project_id, drawing_id, self.checkout, self.last_fence, self.now)

    def validate_checkout_params(self, holder, ttl_s):
        return self.original_store.validate_checkout_params(holder, ttl_s)

    def acquire_checkout(self, org_id, project_id, drawing_id, *, actor_binding_id,
                         holder, ttl_s, expected_fence, conn, takeover=False):
        if type(takeover) is not bool:
            service.refuse("CHECKOUT_PARAMS_INVALID")
        prior = self.checkout
        if expected_fence is not None and (prior is None or prior.fence != expected_fence):
            service.refuse("CHECKOUT_STALE")
        if prior and prior.expires_at > self.now:
            if actor_binding_id != prior.holder_binding_id:
                service.refuse("CHECKOUT_CONFLICT", checkout=prior)
            if expected_fence is None and not takeover:
                service.refuse("CHECKOUT_CONFLICT", checkout=prior)
        self.last_fence += 1
        self.checkout = service.CheckoutLease(org_id, project_id, drawing_id, holder,
            actor_binding_id, self.now, self.now + timedelta(seconds=ttl_s), self.last_fence)
        self.mutations.append((holder, ttl_s))
        return self.checkout

    def release_checkout(self, org_id, project_id, drawing_id, *, actor_binding_id, expected_fence, conn):
        lease = self.checkout
        if lease and lease.expires_at > self.now:
            if actor_binding_id != lease.holder_binding_id or expected_fence != lease.fence:
                service.refuse("CHECKOUT_DENIED")
        self.checkout = None
        self.mutations.append("release")
        return lease is not None

    def verify_checkout(self, org_id, project_id, drawing_id, *, actor_binding_id, expected_fence, conn=None):
        if self.checkout is None:
            service.refuse("CHECKOUT_REQUIRED")
        if self.checkout.expires_at <= self.now:
            service.refuse("CHECKOUT_EXPIRED")
        if self.checkout.fence != expected_fence:
            service.refuse("CHECKOUT_STALE")
        if self.checkout.holder_binding_id != actor_binding_id:
            service.refuse("CHECKOUT_DENIED")
        return self.checkout

    def run_transaction(self, operation):
        saved = self.checkout, self.last_fence, list(self.mutations)
        try:
            return operation(object())
        except Exception:
            self.checkout, self.last_fence, self.mutations = saved
            raise

    @contextmanager
    def guard(self):
        yield self.drain

    def set_bytes(self, raw):
        version = self.versions[V2]
        self.blobs[version.intake_ref] = raw
        version.provenance["source"]["intake"]["sha256"] = hashlib.sha256(raw).hexdigest()


@pytest.fixture
def memory(monkeypatch):
    records = Memory()
    original = service.graph_store()
    records.original_store = original
    monkeypatch.setattr(service, "graph_store", lambda: records)
    canonical = SimpleNamespace(get_org=lambda oid: SimpleNamespace(status=records.org_status) if oid == O1 else None,
                                is_account_upload_source_id=original.store.is_account_upload_source_id)
    monkeypatch.setattr(platform_link, "platform_store", lambda: canonical)
    monkeypatch.setattr(platform_link, "platform_db", lambda: records)
    monkeypatch.setattr(platform_link, "resolve_caller_binding", lambda tenant: records.binding)
    monkeypatch.setattr(platform_link, "require_project_access", records.require_access)
    monkeypatch.setattr(platform_link, "resolve_project_authority", records.resolve_authority)
    monkeypatch.setattr(service.write_loop, "upload_backend_for_tenant", lambda tenant: records)
    monkeypatch.setattr(service.write_loop, "drawing_mutation_refusal_guard", records.guard)
    monkeypatch.setattr(caps, "_secret", lambda: "synthetic-fixture-key-for-capability-tests")
    return records


def resolve(memory, version=V2, **kwargs):
    return service.resolve_context(memory.tenant, P1, version, **kwargs)


def assert_reason(reason, operation):
    with pytest.raises(service.ProjectContextError) as exc:
        operation()
    assert exc.value.reason_code == "SIP_R1_" + reason
    assert str(exc.value) == exc.value.reason_code


def test_sip_r1_exact_version_intake(memory):
    context = resolve(memory)
    assert context.binding.drawing_id == D1
    assert context.binding.input_version_id == context.binding.head_version_id == V2
    assert context.intake_bytes == b"{}" and context.intake == {}
    assert context.intake_sha256 == DIGEST
    context.intake["independent"] = True
    assert resolve(memory).intake == {}


def test_sip_r1_historical_read(memory):
    context = resolve(memory, V1)
    assert context.binding.input_version_id == V1 and context.binding.head_version_id == V2
    assert context.binding.is_head is False
    assert memory.reads == [memory.versions[V1].intake_ref]


def test_sip_r1_derive_and_compare_artifact(memory):
    assert resolve(memory).binding.drawing_id == D1
    assert_reason("CONTEXT_NOT_FOUND", lambda: resolve(memory, drawing_id=D2))


def test_sip_r1_foreign_scope_is_unavailable(memory):
    foreign = deps.TenantContext(str(O2), subject="synthetic-foreign")
    for call in (lambda: service.resolve_context(foreign, P1, V2),
                 lambda: service.resolve_context(memory.tenant, P2, V2),
                 lambda: resolve(memory, UUID(int=99))):
        assert_reason("CONTEXT_NOT_FOUND", call)
    assert memory.reads == []


def test_sip_r1_deleted_scope_is_unavailable(memory):
    for field, value in (("project_status", "deleted"), ("project_deleted_at", NOW),
                         ("artifact_status", "inactive")):
        old = getattr(memory, field)
        setattr(memory, field, value)
        assert_reason("CONTEXT_NOT_FOUND", lambda: resolve(memory))
        setattr(memory, field, old)
    memory.versions[V2].deleted_at = NOW
    assert_reason("CONTEXT_NOT_FOUND", lambda: resolve(memory))
    assert memory.reads == []


def test_sip_r1_noncanonical_scope(memory):
    memory.authority = "legacy_sqlite"
    assert_reason("CANONICAL_AUTHORITY_REQUIRED", lambda: resolve(memory))
    assert memory.reads == []


def test_sip_r1_reader_and_editor_access(memory):
    memory.role = "read_only"
    assert resolve(memory).binding.is_head
    assert_reason("PROJECT_FORBIDDEN", lambda: resolve(memory, write=True))
    memory.role = "editor"
    assert resolve(memory, write=True).binding.is_head


def test_sip_r1_revoked_access(memory):
    resolve(memory)
    memory.reads.clear()
    memory.role = None
    assert_reason("PROJECT_FORBIDDEN", lambda: resolve(memory))
    assert memory.reads == []


def test_sip_r1_missing_intake_proof(memory):
    version = memory.versions[V2]
    saved = deepcopy(version)
    for change in (lambda: setattr(version, "intake_ref", None),
                   lambda: version.provenance["source"]["intake"].pop("sha256"),
                   lambda: version.provenance.update(schema="unsupported")):
        version.__dict__.update(deepcopy(saved.__dict__))
        change()
        assert_reason("INTAKE_PROOF_REQUIRED", lambda: resolve(memory))
    assert memory.reads == []


def test_sip_r1_reference_binding(memory):
    version = memory.versions[V2]
    saved = deepcopy(version)
    for change in (lambda: version.provenance["source"]["intake"].update(ref="foreign"),
                   lambda: version.provenance["source"].update(tenant_id=str(O2)),
                   lambda: setattr(version, "oss_object", "foreign"),
                   lambda: version.provenance["source"].update(drawing_id="../foreign")):
        version.__dict__.update(deepcopy(saved.__dict__))
        change()
        assert_reason("INTAKE_REFERENCE_INVALID", lambda: resolve(memory))
    assert memory.reads == []


def test_sip_r1_exact_byte_digest(memory):
    memory.blobs[memory.versions[V2].intake_ref] = b"{} "
    assert_reason("INTAKE_DIGEST_MISMATCH", lambda: resolve(memory))


def test_sip_r1_invalid_intake_json(memory):
    for raw in (b"\xff", b"[]", b'{"a":1,"a":2}', b'{"a":NaN}', b'{"a":Infinity}', b'{"a":1e999}'):
        memory.set_bytes(raw)
        assert_reason("INTAKE_INVALID", lambda: resolve(memory))


def test_sip_r1_missing_intake_bytes(memory, monkeypatch, caplog):
    sleeps = []
    monkeypatch.setattr(service, "_sleep", sleeps.append)
    memory.blobs.clear()
    assert_reason("INTAKE_UNAVAILABLE", lambda: resolve(memory))
    assert memory.reads == [memory.versions[V2].intake_ref] * 6
    assert sleeps == [0.05, 0.1, 0.2, 0.4, 0.8]
    assert sum(sleeps) < 2
    lines = [record.getMessage() for record in caplog.records
             if "solar_project_intake_unavailable" in record.getMessage()]
    assert len(lines) == 1
    assert "exception_type=KeyError" in lines[0] and "attempts=6" in lines[0]


def test_sip_r1_intake_retries_stale_lookup(memory, monkeypatch, caplog):
    sleeps = []
    monkeypatch.setattr(service, "_sleep", sleeps.append)
    original_get = memory.get

    def get(key):
        if len(memory.reads) < 2:
            memory.reads.append(key)
            raise KeyError(key)
        return original_get(key)

    monkeypatch.setattr(memory, "get", get)
    context = resolve(memory)
    assert context.intake_bytes == b"{}" and context.intake == {}
    assert memory.reads == [memory.versions[V2].intake_ref] * 3
    assert sleeps == [0.05, 0.1]
    assert not caplog.records


@pytest.mark.parametrize("missing_directory", [False, True])
@pytest.mark.parametrize("create_fails", [False, True])
def test_sip_r1_intake_retry_revalidates_directory(
        memory, monkeypatch, tmp_path, missing_directory, create_fails):
    events = []
    key = memory.versions[V2].intake_ref
    root = tmp_path / "store"
    parent = root / key
    parent = parent.parent
    existing_parent = root / "tenants" if missing_directory else parent
    existing_parent.mkdir(parents=True)
    ancestors = [root]
    for part in existing_parent.relative_to(root).parts:
        ancestors.append(ancestors[-1] / part)
    monkeypatch.setattr(service, "_sleep", lambda delay: events.append(("sleep", delay)))
    original_get = memory.get

    def get(key):
        events.append(("get", key))
        if not memory.reads:
            memory.reads.append(key)
            raise KeyError(key)
        return original_get(key)

    original_mkstemp = service.tempfile.mkstemp
    original_unlink = service.os.unlink
    created = []

    def mkstemp(*, prefix, dir):
        events.append(("create", dir))
        assert prefix == ".leaf-revalidate-"
        if create_fails and dir == str(root):
            raise OSError("synthetic directory failure")
        fd, path = original_mkstemp(prefix=prefix, dir=dir)
        created.append(path)
        return fd, path

    def unlink(path):
        events.append(("unlink", service.os.path.dirname(path)))
        assert service.os.path.getsize(path) == 0
        original_unlink(path)

    backend = SimpleNamespace(root=root, _path=lambda key: root / key, get=get)
    monkeypatch.setattr(service.write_loop, "upload_backend_for_tenant", lambda tenant: backend)
    monkeypatch.setattr(service.tempfile, "mkstemp", mkstemp)
    monkeypatch.setattr(service.os, "unlink", unlink)
    assert resolve(memory).intake == {}
    expected = [("get", key), ("sleep", 0.05)]
    for ancestor in ancestors:
        expected.append(("create", str(ancestor)))
        if not (create_fails and ancestor == root):
            expected.append(("unlink", str(ancestor)))
    assert events == expected + [("get", key)]
    assert memory.reads == [key] * 2
    assert len(created) == len(set(created))
    assert not list(root.rglob(".leaf-revalidate-*"))


@pytest.mark.parametrize("attribute", [None, "root", "_path"])
def test_sip_r1_intake_retry_without_filesystem_attributes(memory, monkeypatch, tmp_path, attribute):
    sleeps = []
    monkeypatch.setattr(service, "_sleep", sleeps.append)
    original_get = memory.get

    def get(key):
        if not memory.reads:
            memory.reads.append(key)
            raise KeyError(key)
        return original_get(key)

    backend = SimpleNamespace(get=get)
    if attribute == "root":
        backend.root = tmp_path
    elif attribute == "_path":
        backend._path = lambda key: tmp_path / key

    def unexpected_create(**kwargs):
        pytest.fail("backend without root/_path must skip revalidation")

    monkeypatch.setattr(service.write_loop, "upload_backend_for_tenant", lambda tenant: backend)
    monkeypatch.setattr(service.tempfile, "mkstemp", unexpected_create)
    assert resolve(memory).intake == {}
    assert memory.reads == [memory.versions[V2].intake_ref] * 2
    assert sleeps == [0.05]


def test_sip_r1_intake_other_failure_is_not_retried(memory, monkeypatch, caplog):
    sleeps = []
    monkeypatch.setattr(service, "_sleep", sleeps.append)

    def get(key):
        memory.reads.append(key)
        raise OSError("private storage failure")

    monkeypatch.setattr(memory, "get", get)
    assert_reason("INTAKE_UNAVAILABLE", lambda: resolve(memory))
    assert memory.reads == [memory.versions[V2].intake_ref]
    assert sleeps == []
    assert "exception_type=OSError" in caplog.text
    assert "private storage failure" not in caplog.text
    assert "attempts=" not in caplog.text


def test_sip_r1_backend_failure_preserves_intake_log(memory, monkeypatch, caplog):
    def failed_backend(_tenant):
        raise OSError("private backend failure")

    monkeypatch.setattr(service.write_loop, "upload_backend_for_tenant", failed_backend)
    assert_reason("INTAKE_UNAVAILABLE", lambda: resolve(memory))
    assert memory.reads == []
    lines = [record.getMessage() for record in caplog.records
             if "solar_project_intake_unavailable" in record.getMessage()]
    key = memory.versions[V2].intake_ref
    assert lines == [
        "solar_project_intake_unavailable exception_type=OSError http_status=None "
        "intake_key_sha256=" + hashlib.sha256(key.encode("utf-8")).hexdigest()]


@pytest.mark.parametrize("site", ["access", "resolve_context", "checkout_status",
                                  "mutation", "verify_at_admission"])
def test_sip_r1_store_failure_logs_class_only(memory, monkeypatch, caplog, site):
    def fail(*args, **kwargs):
        raise RuntimeError("private storage failure")

    if site == "access":
        monkeypatch.setattr(platform_link, "resolve_caller_binding", fail)
        operation = lambda: resolve(memory)
    elif site == "resolve_context":
        monkeypatch.setattr(memory, "resolve_version_binding", fail)
        operation = lambda: resolve(memory)
    elif site == "checkout_status":
        monkeypatch.setattr(memory, "get_checkout", fail)
        operation = lambda: service.checkout_status(memory.tenant, P1, D1)
    elif site == "mutation":
        monkeypatch.setattr(memory, "run_transaction", fail)
        operation = lambda: service._mutation(lambda conn: None)
    else:
        monkeypatch.setattr(memory, "get_checkout", fail)
        operation = lambda: service.verify_at_admission(
            memory.tenant, P1, D1, V2, checkout_capability=None)
    assert_reason("STORE_UNAVAILABLE", operation)
    lines = [record.getMessage() for record in caplog.records]
    assert lines == [f"solar_project_store_unavailable site={site} exception_type=RuntimeError"]
    assert "private storage failure" not in caplog.text


def test_sip_r1_no_standalone_head_lookup(memory, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("standalone head lookup reached")
    import store as standalone
    for module in (standalone, service.write_loop):
        for name in ("read_intake", "intake_view", "load_manifest"):
            monkeypatch.setattr(module, name, forbidden, raising=False)
    assert resolve(memory).intake == {}


def test_sip_r1_capability_scope_separation(memory):
    scope = service.checkout_scope(P1, D1)
    token = caps.mint(memory.tenant, scope, 7)
    checkout = {"holder": "Editor", "fence": 7}
    assert caps.verify(token, memory.tenant, scope, checkout) == ("Editor", 7)
    other = deps.TenantContext(str(O1), subject="synthetic-other")
    for tenant, target in ((memory.tenant, service.checkout_scope(P2, D1)),
                           (memory.tenant, service.checkout_scope(P1, D2)),
                           (other, scope), (memory.tenant, str(D1))):
        with pytest.raises(caps.CapabilityRejected):
            caps.verify(token, tenant, target, checkout)


def test_sip_r1_admission_requires_current_verified_context(memory):
    lease, token = service.acquire_project_checkout(memory.tenant, P1, D1)
    admit = lambda version=V2: service.verify_at_admission(memory.tenant, P1, D1, version,
                                                         checkout_capability=token)
    assert admit().checkout == lease
    assert_reason("STALE_VERSION", lambda: admit(V1))
    assert_reason("CHECKOUT_DENIED", lambda: service.verify_at_admission(
        memory.tenant, P1, D1, V2, checkout_capability=None))
    memory.now = lease.expires_at
    assert_reason("CHECKOUT_EXPIRED", admit)
    memory.checkout = None
    assert_reason("CHECKOUT_REQUIRED", admit)


class VerificationCursor:
    """Exact SELECT dispatch for the real checkout verifier; no DML accepted."""

    def __init__(self, lease, *, identity_active, role):
        scope = {"org_id": O1, "project_id": P1, "drawing_id": D1}
        actor_scope = dict(scope, actor=A)
        self.expected = [
            ("SELECT project_id FROM live_projects WHERE org_id = %(org_id)s "
             "AND project_id = %(project_id)s FOR SHARE", scope, {"project_id": P1}),
            ("SELECT org_id FROM orgs WHERE org_id = %(org_id)s AND status = 'active' FOR SHARE",
             scope, {"org_id": O1}),
            ("SELECT authority_mode FROM live_project_authority_modes "
             "WHERE org_id = %(org_id)s AND project_id = %(project_id)s FOR SHARE",
             scope, {"authority_mode": "postgres_canonical"}),
            ("SELECT drawing_id FROM drawing_artifacts WHERE org_id = %(org_id)s "
             "AND project_id = %(project_id)s AND drawing_id = %(drawing_id)s "
             "AND status = 'active' FOR UPDATE", scope, {"drawing_id": D1}),
            ("SELECT binding_id FROM identity_bindings WHERE platform_tenant_id = %(org_id)s "
             "AND binding_id = %(actor)s AND status = 'active' FOR SHARE",
             actor_scope, {"binding_id": A} if identity_active else None),
        ]
        if identity_active:
            self.expected.append(
                ("SELECT role FROM project_member_bindings WHERE org_id = %(org_id)s "
                 "AND project_id = %(project_id)s AND binding_id = %(actor)s "
                 "AND status = 'active' FOR SHARE",
                 actor_scope, {"role": role} if role is not None else None))
        if identity_active and role in {"owner", "editor"}:
            self.expected.extend([
                ("SELECT * FROM project_drawing_checkouts WHERE org_id = %(org_id)s "
                 "AND project_id = %(project_id)s AND drawing_id = %(drawing_id)s FOR UPDATE",
                 scope, {"holder": lease.holder, "holder_binding_id": A,
                         "acquired_at": lease.acquired_at, "expires_at": lease.expires_at,
                         "fence": lease.fence}),
                ("SELECT clock_timestamp() AS observed_at", None, {"observed_at": NOW}),
            ])
        self.statements = []
        self.result = None
        self.exited = False

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.exited = True

    def execute(self, sql, params=None):
        assert len(self.statements) < len(self.expected), "unexpected SQL"
        expected_sql, expected_params, result = self.expected[len(self.statements)]
        assert sql == expected_sql
        assert params == expected_params
        self.statements.append((sql, dict(params) if params is not None else None))
        self.result = result

    def fetchone(self):
        return self.result


class VerificationConnection:
    def __init__(self, cursor):
        self.controlled_cursor = cursor
        self.cursor_calls = 0

    def cursor(self):
        self.cursor_calls += 1
        assert self.cursor_calls == 1
        return self.controlled_cursor

    def commit(self):
        pytest.fail("caller-owned connection was committed")

    def rollback(self):
        pytest.fail("caller-owned connection was rolled back")

    def close(self):
        pytest.fail("caller-owned connection was closed")


def _verify_real_holder(memory, monkeypatch, *, identity_active, role):
    lease = memory.checkout
    before = lease, memory.last_fence, list(memory.mutations)
    for implicit in (False, True):
        cursor = VerificationCursor(lease, identity_active=identity_active, role=role)
        connection = VerificationConnection(cursor)
        transactions = []

        def transaction(operation):
            transactions.append(connection)
            return operation(connection)

        with monkeypatch.context() as patch:
            patch.setattr(memory.original_store.db, "run_transaction", transaction)
            call = lambda: memory.original_store.verify_checkout(
                O1, P1, D1, actor_binding_id=A, expected_fence=1,
                conn=None if implicit else connection)
            if identity_active and role in {"owner", "editor"}:
                assert call() == lease
            else:
                assert_reason("PROJECT_FORBIDDEN", call)
        assert transactions == ([connection] if implicit else [])
        assert connection.cursor_calls == 1 and cursor.exited
        assert len(cursor.statements) == len(cursor.expected)
        assert (memory.checkout, memory.last_fence, memory.mutations) == before


def test_sip_r1_verify_revoked_holder(memory, monkeypatch):
    lease, _token = service.acquire_project_checkout(memory.tenant, P1, D1)
    assert lease.fence == 1 and lease.expires_at > NOW
    _verify_real_holder(memory, monkeypatch, identity_active=True, role=None)
    _verify_real_holder(memory, monkeypatch, identity_active=False, role="editor")


def test_sip_r1_verify_demoted_holder(memory, monkeypatch):
    lease, _token = service.acquire_project_checkout(memory.tenant, P1, D1)
    assert lease.fence == 1 and lease.expires_at > NOW
    _verify_real_holder(memory, monkeypatch, identity_active=True, role="read_only")


def test_sip_r1_verify_live_member(memory, monkeypatch):
    lease, _token = service.acquire_project_checkout(memory.tenant, P1, D1)
    assert lease.fence == 1 and lease.expires_at > NOW
    for role in ("editor", "owner"):
        _verify_real_holder(memory, monkeypatch, identity_active=True, role=role)


def test_sip_r1_capability_exact_grammar(memory):
    token = caps.mint(memory.tenant, service.checkout_scope(P1, D1), 1)
    assert service._well_formed_capability(token)
    for malformed in ("lco1." + "a" * 63 + "\u00e9", token + " ", token + "\n",
                      "lco1." + "A" * 64, token[:-1], token + "a",
                      "lco2." + "a" * 64, None, 1, True, b"lco1." + b"a" * 64):
        assert not service._well_formed_capability(malformed)


def test_sip_r1_admission_nonascii_proof(memory):
    lease, _token = service.acquire_project_checkout(memory.tenant, P1, D1)
    before = lease, memory.last_fence, list(memory.mutations)
    assert lease.fence == 1
    assert_reason("CHECKOUT_DENIED", lambda: service.verify_at_admission(
        memory.tenant, P1, D1, V2, checkout_capability="lco1." + "a" * 63 + "\u00e9"))
    assert (memory.checkout, memory.last_fence, memory.mutations) == before


@pytest.fixture
def checkout_http(memory):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    import envelopes
    from routers import project_drawings as routes
    app = FastAPI()
    envelopes.install_error_handlers(app)
    app.include_router(routes.router)
    app.dependency_overrides[deps.require_active_tenant] = lambda: memory.tenant
    with TestClient(app) as client:
        yield client


CHECKOUT_PATH = f"/api/projects/{P1}/drawings/{D1}/checkout"


def _take(client, body=None, capability=None):
    headers = {} if capability is None else {"X-Checkout-Capability": capability}
    return client.post(CHECKOUT_PATH, json=body, headers=headers)


def test_sip_r1_same_user_takeover_replaces_lost_capability(memory, checkout_http):
    first = _take(checkout_http)
    assert first.status_code == 200
    old_token, old_fence = first.json()["checkout_capability"], int(first.json()["checkout"]["fence"])
    taken = _take(checkout_http, {"takeover": True})
    assert taken.status_code == 200, taken.text
    new_fence = int(taken.json()["checkout"]["fence"])
    assert new_fence > old_fence
    assert taken.json()["checkout_capability"] != old_token
    assert memory.checkout.holder_binding_id == A and memory.checkout.fence == new_fence
    assert_reason("CHECKOUT_DENIED", lambda: service.verify_at_admission(
        memory.tenant, P1, D1, V2, checkout_capability=old_token))
    assert service.verify_at_admission(memory.tenant, P1, D1, V2,
        checkout_capability=taken.json()["checkout_capability"]).checkout.fence == new_fence


def test_sip_r1_same_user_without_takeover_still_conflicts(memory, checkout_http):
    assert _take(checkout_http).status_code == 200
    before = memory.checkout, memory.last_fence
    refused = _take(checkout_http, {"ttl_s": 3600})
    assert refused.status_code == 409
    assert refused.json()["error"]["reason_code"] == "SIP_R1_CHECKOUT_CONFLICT"
    assert (memory.checkout, memory.last_fence) == before


def test_sip_r1_other_user_takeover_conflicts(memory, checkout_http):
    assert _take(checkout_http).status_code == 200
    before = memory.checkout, memory.last_fence
    memory.binding = SimpleNamespace(platform_tenant_id=O1, binding_id=B)
    refused = _take(checkout_http, {"takeover": True})
    assert refused.status_code == 409
    assert refused.json()["error"]["reason_code"] == "SIP_R1_CHECKOUT_CONFLICT"
    assert (memory.checkout, memory.last_fence) == before
    assert memory.checkout.holder_binding_id == A


def test_sip_r1_takeover_must_be_boolean(memory, checkout_http):
    for value in ("yes", 1, None):
        response = _take(checkout_http, {"takeover": value})
        assert response.status_code == 422, value
    assert memory.checkout is None and memory.mutations == []
    assert_reason("CHECKOUT_PARAMS_INVALID", lambda: service.acquire_project_checkout(
        memory.tenant, P1, D1, takeover="yes"))
    assert_reason("CHECKOUT_PARAMS_INVALID", lambda: memory.original_store.acquire_checkout(
        O1, P1, D1, actor_binding_id=A, holder="Editor", ttl_s=60, expected_fence=None,
        conn=None, takeover="yes"))


def test_sip_r1_admission_wrong_ascii_proof(memory):
    lease, token = service.acquire_project_checkout(memory.tenant, P1, D1)
    before = lease, memory.last_fence, list(memory.mutations)
    assert lease.fence == 1
    wrong = token[:-1] + ("0" if token[-1] != "0" else "1")
    assert service._well_formed_capability(wrong)
    assert_reason("CHECKOUT_DENIED", lambda: service.verify_at_admission(
        memory.tenant, P1, D1, V2, checkout_capability=wrong))
    assert (memory.checkout, memory.last_fence, memory.mutations) == before

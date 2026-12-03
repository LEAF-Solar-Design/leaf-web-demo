"""W4h S1 provider import and member source discovery HTTP contracts."""
from types import SimpleNamespace
import base64
import copy
import hashlib
import json
import subprocess
from datetime import datetime, timedelta, timezone

import pytest

from fastapi import FastAPI
from fastapi.testclient import TestClient

import deps
import ios_source_handoff as handoff
from routers import ios_ship as router
from routers import ios_ship_provider as provider_router


ORG = "8f964070-76e9-485f-b960-009a9f318872"
PROJECT = "b8c20a0e-21d5-4082-9ecb-b76852662e52"
BASE = f"/api/projects/{PROJECT}/ios"
ENTRY = {"catalog_key": "bakery-stock", "repository": "LEAF-Solar-Design/bakery-inventory",
         "source_revision": "source-1", "source_sha256": "a" * 64,
         "bundle_identifier": "ai.leafautomation.bakerystock", "marketing_version": "1.0",
         "build_number": "1", "producer_receipt_digest": "b" * 64}
APPROVAL = {"revision": "r1", **{key: ENTRY[key] for key in (
    "source_revision", "source_sha256", "bundle_identifier", "marketing_version", "build_number")}}


class StoreError(ValueError):
    def __init__(self, code, message="refused", setup_action=None):
        super().__init__(message)
        self.code = code
        self.setup_action = setup_action


class CatalogConflict(StoreError):
    def __init__(self):
        super().__init__("catalog_conflict")


class ProjectUnavailable(StoreError):
    def __init__(self):
        super().__init__("project_unavailable")


class LaunchConflict(StoreError):
    pass


class FakeStore:
    def __init__(self):
        self.approvals = []
        self.registrations = []
        self.error = None
        self.latest = {"execution_id": "execution-1", "revision": "r2", "status": "running"}

    def project_accessible(self, org, project, subject):
        return org == ORG and project == PROJECT and subject in {"owner", "editor"}

    def project_org(self, project):
        return ORG if project == PROJECT else None

    def resolve_ship_owner(self, org, project, subject):
        assert org == ORG and project == PROJECT
        return "owner-binding" if subject == "owner" else None

    def register_source_catalog_entry(self, org, project, entry):
        self.registrations.append((org, project, entry))
        if self.error:
            raise self.error
        return {"catalog_id": "catalog-1", **entry}

    def list_source_catalog(self, org, project):
        assert (org, project) == (ORG, PROJECT)
        return [ENTRY]

    def list_revision_approvals(self, org, project):
        assert (org, project) == (ORG, PROJECT)
        return [{"approval_id": "approval-1", **APPROVAL}]

    def approve_catalog_revision(self, org, project, **fields):
        assert (org, project) == (ORG, PROJECT)
        self.approvals.append(fields)
        if self.error:
            raise self.error
        return {"approval_id": "approval-1", "approved": True, **fields}

    def latest_execution_for_project(self, org, tenant, project):
        assert (org, tenant, project) == (ORG, "tenant-1", PROJECT)
        return self.latest


def _client(subject="owner"):
    app = FastAPI()
    app.include_router(router.router)
    tenant = SimpleNamespace(tenant_id="tenant-1", org_id=ORG if subject else None, subject=subject)
    app.dependency_overrides[deps.require_tenant] = lambda: tenant
    return TestClient(app, raise_server_exceptions=False)


def _code(response):
    return response.json()["error"]["error_code"]


# S1 row8
def test_provider_catalog_requires_auth_and_exact_body(monkeypatch):
    store = FakeStore()
    monkeypatch.setattr(router, "_store", lambda: store)
    monkeypatch.setattr(provider_router, "_CONFIG", SimpleNamespace(
        provider_id="provider-1", read_token=lambda: "test-provider-bearer"))
    client = _client()
    url = "/internal/v1/ios-ship/source-catalog"
    body = {"org_id": ORG, "project_id": PROJECT, **ENTRY}
    headers = {"Authorization": "Bearer test-provider-bearer", "X-Leaf-Ios-Ship-Provider": "provider-1"}
    assert client.post(url, json=body).status_code == 401
    assert client.post(url, json=body, headers={"Authorization": headers["Authorization"]}).status_code == 401
    assert client.post(url, json=body, headers={
        **headers, "X-Leaf-Ios-Ship-Provider": "wrong-provider"}).status_code == 401
    assert store.registrations == []
    registration_count = len(store.registrations)
    response = client.post(url, json=body, headers={
        **headers, "Authorization": "Bearer wrong-provider-bearer"})
    assert response.status_code == 401
    assert response.json() == {"ok": False, "error": {
        "error_code": "provider_unauthorized", "message": "provider authentication failed",
        "retryable": False}}
    assert len(store.registrations) == registration_count
    response = client.post(url, json=body, headers=headers)
    assert response.status_code == 200
    assert response.json() == {"ok": True, "entry": {"catalog_id": "catalog-1", **ENTRY}}
    assert store.registrations == [(ORG, PROJECT, ENTRY)]
    assert client.post(url, json={**body, "extra": "no"}, headers=headers).status_code == 400
    assert client.post(url, json=ENTRY, headers=headers).status_code == 400
    for error, status in ((CatalogConflict(), 409), (ProjectUnavailable(), 404)):
        store.error = error
        response = client.post(url, json=body, headers=headers)
        assert response.status_code == status and _code(response) == error.code
    monkeypatch.setattr(provider_router, "_CONFIG", None)
    assert client.post(url, json=body, headers=headers).status_code == 503


# S1 row9
def test_sources_allow_members_and_auth_off_but_hide_foreign_projects(monkeypatch):
    store = FakeStore()
    monkeypatch.setattr(router, "_store", lambda: store)
    router.set_provider_catalog(None)
    for subject in ("owner", "editor", None):
        response = _client(subject).get(BASE + "/sources")
        assert response.status_code == 200
        assert response.json() == {"ok": True, "sources": [ENTRY],
                                   "approvals": [{"approval_id": "approval-1", **APPROVAL}],
                                   "sync": {"status": "provider_unavailable" if subject else "auth_off",
                                            "registered": 0, "conflicts": [], "unpinned": [], "refused": []},
                                   "can_approve": subject == "owner", "imports": []}
    response = _client("outsider").get(BASE + "/sources", headers={"X-Org-Id": ORG})
    assert response.status_code == 404 and _code(response) == "project_unavailable"


# S1 row10
def test_only_owner_can_approve_and_secret_body_never_reaches_store(monkeypatch):
    store = FakeStore()
    events = []
    monkeypatch.setattr(router, "_store", lambda: store)
    monkeypatch.setattr(router, "_ship_event", lambda *args: events.append(args))
    response = _client().post(BASE + "/approvals", json=APPROVAL)
    assert response.status_code == 200
    assert response.json()["approval"]["approved_by"] == "owner-binding"
    assert store.approvals == [{**APPROVAL, "approved_by": "owner-binding"}]
    for subject, status, code in (("editor", 403, "approval_forbidden"),
                                  ("outsider", 404, "project_unavailable"),
                                  (None, 403, "approval_forbidden")):
        response = _client(subject).post(BASE + "/approvals", json=APPROVAL)
        assert response.status_code == status and _code(response) == code
    assert _client().post(BASE + "/approvals", json={**APPROVAL, "extra": "no"}).status_code in {400, 422}
    for code in ("catalog_entry_missing", "approval_tuple_mismatch"):
        store.error = StoreError(code, "source_sha256", "import-ios-source" if code == "catalog_entry_missing" else None)
        response = _client().post(BASE + "/approvals", json=APPROVAL)
        assert response.status_code == 409 and _code(response) == code
        if code == "catalog_entry_missing":
            assert response.json()["error"]["setup_action"] == "import-ios-source"
        else:
            assert response.json()["error"]["message"] == "source_sha256"
    store.approvals.clear()

    def untouched():
        raise AssertionError("secret body must be refused before store lookup")

    monkeypatch.setattr(router, "_store", untouched)
    response = _client().post(BASE + "/approvals", json={**APPROVAL, "source_revision": "-----BEGIN material"})
    assert response.status_code == 400 and _code(response) == "secret_shaped_field"
    assert store.approvals == []
    assert any(event[2] == "approval.recorded" for event in events)
    assert any(event[2] == "approval.refused" for event in events)


# S1 row11
def test_latest_execution_returns_row_or_null_for_member(monkeypatch):
    store = FakeStore()
    monkeypatch.setattr(router, "_store", lambda: store)
    response = _client("editor").get(BASE + "/executions/latest")
    assert response.status_code == 200
    assert response.json() == {"ok": True, "execution": store.latest}
    store.latest = None
    response = _client().get(BASE + "/executions/latest")
    assert response.status_code == 200 and response.json() == {"ok": True, "execution": None}
    response = _client("outsider").get(BASE + "/executions/latest")
    assert response.status_code == 404 and _code(response) == "project_unavailable"


# S1 row14
def test_consumed_approval_returns_conflict_and_refused_event(monkeypatch):
    store = FakeStore()
    store.error = LaunchConflict(
        "approval_consumed",
        "that revision's approval was consumed by a launch; approve a new revision",
        setup_action="approve-new-revision")
    events = []
    monkeypatch.setattr(router, "_store", lambda: store)
    monkeypatch.setattr(router, "_ship_event", lambda *args: events.append(args))
    response = _client().post(BASE + "/approvals", json=APPROVAL)
    assert response.status_code == 409 and _code(response) == "approval_consumed"
    assert response.json()["error"]["setup_action"] == "approve-new-revision"
    assert events == [("tenant-1", "account", "approval.refused", "approval", "approval_consumed")]


def _b4a_projection():
    return {"schema": "leaf.ios-ship-source-catalog.v1", "project_id": PROJECT,
            "catalog_key": "exzachly", "status": "ok", "sources": [{
                "source_revision": "c76380846278cdfa4ffcb71b031dce33c7f139f0",
                "source_sha256": "41f1cd4e5bee84238973ea785c23e49888edd5154f385254c7781813bc6065c6",
                "producer_receipt_digest": "ce8186d075b4ca8877560442dba99777558e1385f5b5ae52256f8102fed193b3",
                "bundle_identifier": "com.exzachly.app", "marketing_version": "0.2.0",
                "build_number": "12", "repository": "https://github.com/Evan-Haug/ExZachly.git"}],
            "unpinned": [], "refused": []}


class B4aStore(FakeStore):
    def __init__(self):
        super().__init__()
        self.rows = []
        self.errors = {}

    def register_source_catalog_entry(self, org, project, entry):
        self.registrations.append((org, project, entry))
        error = self.errors.get(entry["source_revision"])
        if error:
            raise error
        for row in self.rows:
            if row["source_revision"] == entry["source_revision"]:
                if row != entry:
                    raise CatalogConflict()
                return row
        self.rows.append(dict(entry))
        return entry

    def list_source_catalog(self, org, project):
        assert (org, project) == (ORG, PROJECT)
        return list(self.rows)


def _b4a_setup(monkeypatch):
    project = "c6dbda41-f9bf-4f0f-984c-45f3199f4ca1"
    monkeypatch.setitem(globals(), "PROJECT", project)
    monkeypatch.setitem(globals(), "BASE", f"/api/projects/{project}/ios")
    store = B4aStore()
    projection = _b4a_projection()
    calls, events = [], []

    def catalog(project):
        calls.append(project)
        return projection

    monkeypatch.setattr(router, "_store", lambda: store)
    monkeypatch.setattr(router, "_PROVIDER_CATALOG", catalog)
    monkeypatch.setattr(router, "_ship_event", lambda *args: events.append(args))
    return store, projection, calls, events


def test_b4a_member_reconciles_exact_tuple(monkeypatch):
    store, projection, calls, events = _b4a_setup(monkeypatch)
    response = _client().get(BASE + "/sources")
    entry = {"catalog_key": projection["catalog_key"], **projection["sources"][0]}
    assert response.status_code == 200
    assert store.registrations == [(ORG, PROJECT, entry)]
    assert calls == [PROJECT]
    assert response.json()["sources"] == [entry]
    assert response.json()["sync"] == {"status": "ok", "registered": 1, "conflicts": [],
                                       "unpinned": [], "refused": []}
    assert response.json()["can_approve"] is True
    assert events == [("tenant-1", "account", "catalog.reconciled", "ok", None)]
    assert _client("editor").get(BASE + "/sources").json()["can_approve"] is False


def test_b4a_exact_replay_counts_without_duplicate(monkeypatch):
    store, projection, calls, events = _b4a_setup(monkeypatch)
    client = _client()
    client.get(BASE + "/sources")
    body = client.get(BASE + "/sources").json()
    assert len(store.registrations) == 2
    assert len(body["sources"]) == 1
    assert body["sync"]["registered"] == 1 and body["sync"]["conflicts"] == []


def test_b4a_tuple_conflict_preserves_stored_row(monkeypatch):
    store, projection, calls, events = _b4a_setup(monkeypatch)
    client = _client()
    client.get(BASE + "/sources")
    projection["sources"][0]["build_number"] = "13"
    body = client.get(BASE + "/sources").json()
    assert body["sync"]["registered"] == 0
    assert body["sync"]["conflicts"] == [projection["sources"][0]["source_revision"]]
    assert body["sources"][0]["build_number"] == "12"


def test_b4a_foreign_member_never_contacts_provider(monkeypatch):
    store, projection, calls, events = _b4a_setup(monkeypatch)
    response = _client("outsider").get(BASE + "/sources")
    assert response.status_code == 404 and _code(response) == "project_unavailable"
    assert calls == [] and store.registrations == []


def test_b4a_scope_mismatch_preserves_stored_sources(monkeypatch):
    store, projection, calls, events = _b4a_setup(monkeypatch)
    store.rows = [ENTRY]
    projection["project_id"] = "5ec5345a-0d85-4c3f-80e2-8ab99ae25c32"
    response = _client().get(BASE + "/sources")
    assert response.status_code == 200
    assert response.json()["sync"]["status"] == "unavailable"
    assert response.json()["sources"] == [ENTRY]
    assert store.registrations == [] and events == []


def test_b4a_provider_failure_keeps_stored_sources(monkeypatch):
    store, projection, calls, events = _b4a_setup(monkeypatch)
    store.rows = [ENTRY]

    def unavailable(project):
        raise RuntimeError("private provider failure")

    monkeypatch.setattr(router, "_PROVIDER_CATALOG", unavailable)
    response = _client().get(BASE + "/sources")
    assert response.status_code == 200
    assert response.json()["sync"]["status"] == "unavailable"
    assert response.json()["sources"] == [ENTRY]
    assert store.registrations == []
    assert "private" not in response.text


def test_b4a_missing_provider_keeps_stored_sources(monkeypatch):
    store, projection, calls, events = _b4a_setup(monkeypatch)
    store.rows = [ENTRY]
    router.set_provider_catalog(None)
    response = _client().get(BASE + "/sources")
    assert response.status_code == 200
    assert response.json()["sync"] == {"status": "provider_unavailable", "registered": 0,
                                       "conflicts": [], "unpinned": [], "refused": []}
    assert response.json()["sources"] == [ENTRY]
    assert calls == [] and store.registrations == []


def test_b4a_auth_off_never_contacts_provider(monkeypatch):
    store, projection, calls, events = _b4a_setup(monkeypatch)
    body = _client(None).get(BASE + "/sources").json()
    assert body["sync"]["status"] == "auth_off"
    assert body["can_approve"] is False
    assert calls == [] and store.registrations == []


def test_b4a_registration_project_loss_returns_404(monkeypatch):
    store, projection, calls, events = _b4a_setup(monkeypatch)
    store.errors[projection["sources"][0]["source_revision"]] = ProjectUnavailable()
    response = _client().get(BASE + "/sources")
    assert response.status_code == 404 and _code(response) == "project_unavailable"


def test_b4a_conflict_continues_other_revisions(monkeypatch):
    store, projection, calls, events = _b4a_setup(monkeypatch)
    revision = projection["sources"][0]["source_revision"]
    store.errors[revision] = CatalogConflict()
    projection["sources"].append({**projection["sources"][0], "source_revision": "a" * 40})
    projection["unpinned"] = ["b" * 40]
    projection["refused"] = [{"source_revision": "c" * 40, "reason": "invalid_metadata"}]
    body = _client().get(BASE + "/sources").json()
    assert len(store.registrations) == 2
    assert body["sync"] == {"status": "ok", "registered": 1, "conflicts": [revision],
                            "unpinned": projection["unpinned"], "refused": projection["refused"]}


def test_b4a_store_outage_stops_without_conflict(monkeypatch):
    store, projection, calls, events = _b4a_setup(monkeypatch)
    store.errors[projection["sources"][0]["source_revision"]] = RuntimeError("store offline")
    projection["sources"].append({**projection["sources"][0], "source_revision": "a" * 40})
    response = _client().get(BASE + "/sources")
    assert response.status_code == 200
    assert len(store.registrations) == 1
    assert response.json()["sync"]["status"] == "unavailable"
    assert response.json()["sync"]["conflicts"] == []


REVISION = "c" * 40
REQUEST_ID = "11111111-1111-4111-8111-111111111111"
PUBLISHED = {"state": "published", "project_id": PROJECT, "source_request_id": REQUEST_ID,
             "source_commit": REVISION, "source_tree": "d" * 40,
             "version": 4, "receipt_digest": "stored-digest"}
FIELDS = {"bundle_identifier": "private.leaf.project.p" + PROJECT.replace("-", ""),
          "marketing_version": "1.0", "build_number": "1"}


class HandoffStore(FakeStore):
    def __init__(self):
        super().__init__()
        self.handoffs = {}
        self.transitions = []
        self.clock = datetime(2026, 11, 30, tzinfo=timezone.utc)

    def create_source_handoff(self, org, project, request, revision):
        key = (org, project, revision)
        if key not in self.handoffs:
            self.handoffs[key] = dict(org_id=org, project_id=project,
                source_request_id=request, source_revision=revision, state="exporting", reason=None,
                attempts=0, last_error_code=None, bundle_sha256=None, receipt_digest=None,
                next_attempt_at=None, created_at=self.clock, updated_at=self.clock)
        return copy.deepcopy(self.handoffs[key])

    def get_source_handoff(self, org, project, revision):
        return copy.deepcopy(self.handoffs.get((org, project, revision)))

    def transition_source_handoff(self, org, project, revision, *, expected_state,
                                  expected_updated_at, **changes):
        row = self.handoffs.get((org, project, revision))
        if row is None or row["state"] != expected_state or row["updated_at"] != expected_updated_at:
            return None
        self.clock += timedelta(microseconds=1)
        row.update(changes, updated_at=self.clock)
        self.transitions.append(copy.deepcopy(row))
        return copy.deepcopy(row)

    def list_source_handoffs(self, org, project):
        return sorted([copy.deepcopy(row) for key, row in self.handoffs.items() if key[:2] == (org, project)],
                      key=lambda row: (row["created_at"], row["source_revision"]), reverse=True)[:20]

    def list_due_source_handoffs(self, org, project):
        return [row for row in self.list_source_handoffs(org, project)
                if row["state"] in {"exporting", "uploaded"} and
                (row["next_attempt_at"] is None or row["next_attempt_at"] <= handoff._now())][:5]

    def list_reconcilable_source_handoffs(self, org, project):
        return [row for row in self.list_source_handoffs(org, project)
                if row["state"] in {"importing", "stalled"}][:5]


class PreconditionFailed(Exception):
    response = {"ResponseMetadata": {"HTTPStatusCode": 412}}


class FakeS3:
    def __init__(self):
        self.objects = {}
        self.puts = []
        self.fail = False

    def put_object(self, **kw):
        assert kw["IfNoneMatch"] == "*" and kw["ChecksumAlgorithm"] == "SHA256"
        assert not any(key.startswith("SSE") or key == "ServerSideEncryption" for key in kw)
        self.puts.append(kw["Key"])
        if self.fail:
            raise RuntimeError("private AWS body")
        if kw["Key"] in self.objects:
            raise PreconditionFailed()
        self.objects[kw["Key"]] = kw["Body"]

    def head_object(self, **kw):
        assert kw["ChecksumMode"] == "ENABLED"
        body = self.objects[kw["Key"]]
        return {"ContentLength": len(body),
                "ChecksumSHA256": base64.b64encode(hashlib.sha256(body).digest()).decode()}


class FakeSQS:
    def __init__(self):
        self.messages = []
        self.fail = False

    def send_message(self, **kw):
        if self.fail:
            raise RuntimeError("private queue URL and AWS body")
        self.messages.append(json.loads(kw["MessageBody"]))


@pytest.fixture
def handoff_lane(monkeypatch):
    store, s3, sqs = HandoffStore(), FakeS3(), FakeSQS()
    monkeypatch.setenv("LEAF_IOS_STUDIO_IMPORT_BUCKET", "private-bucket")
    monkeypatch.setenv("LEAF_IOS_STUDIO_IMPORT_QUEUE_URL", "private-queue")
    monkeypatch.setattr(router, "_store", lambda: store)
    monkeypatch.setattr(handoff, "_store", lambda: store)
    monkeypatch.setattr(handoff, "_client", lambda service: s3 if service == "s3" else sqs)
    monkeypatch.setattr(handoff, "_now", lambda: store.clock)
    monkeypatch.setattr(handoff, "_published", lambda org, project, row: dict(PUBLISHED))
    monkeypatch.setattr(handoff.source, "export_project_source_bundle", lambda *args: {
        "bundle": b"bundle", "source_commit": REVISION, "source_tree": PUBLISHED["source_tree"],
        "bundle_sha256": hashlib.sha256(b"bundle").hexdigest()})
    monkeypatch.setattr(handoff, "bundle_metadata", lambda *args: ("e" * 64, dict(FIELDS)))
    monkeypatch.setattr(router, "_PROVIDER_CATALOG", None)
    return SimpleNamespace(store=store, s3=s3, sqs=sqs,
                           read=lambda: store.get_source_handoff(ORG, PROJECT, REVISION))


def test_handoff_receipt_v2_golden_bytes_and_digest(handoff_lane):
    expected = (
        b'{"build_number":"1","bundle_identifier":"private.leaf.project.pb8c20a0e21d540829ecbb76852662e52",'
        b'"bundle_sha256":"bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",'
        b'"marketing_version":"1.0","org_id":"8f964070-76e9-485f-b960-009a9f318872",'
        b'"project_id":"b8c20a0e-21d5-4082-9ecb-b76852662e52",'
        b'"repository":"leaf-studio://8f964070-76e9-485f-b960-009a9f318872/b8c20a0e-21d5-4082-9ecb-b76852662e52",'
        b'"schema":"leaf.ios-ship-producer-receipt.v2","source_sha":"cccccccccccccccccccccccccccccccccccccccc",'
        b'"source_tree_sha256":"eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee",'
        b'"studio_receipt_digest":"stored-digest","studio_source_request_id":"11111111-1111-4111-8111-111111111111",'
        b'"studio_version":4,"tenant_id":"8f964070-76e9-485f-b960-009a9f318872"}')
    assert handoff.receipt_bytes(ORG, ORG, PROJECT, PUBLISHED, "b" * 64, "e" * 64, FIELDS) == expected
    handoff.start(None, ORG, PROJECT, PUBLISHED)
    receipt = next(body for key, body in handoff_lane.s3.objects.items() if key.endswith(".json"))
    assert handoff_lane.read()["receipt_digest"] == "sha256:" + hashlib.sha256(receipt).hexdigest()


def test_handoff_tree_digest_real_bundle(tmp_path):
    def git(*args):
        return subprocess.run(["git", *args], cwd=tmp_path, check=True, timeout=30,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE).stdout
    git("init")
    (tmp_path / "project.yml").write_text(
        'settings:\n  PRODUCT_BUNDLE_IDENTIFIER: "com.example.app"\n'
        '  MARKETING_VERSION: "1.0"\n  CURRENT_PROJECT_VERSION: "7"\n', encoding="utf-8")
    (tmp_path / "file with space.txt").write_bytes(b"source\n")
    git("add", ".")
    git("-c", "user.name=Test", "-c", "user.email=test@example.test", "-c", "commit.gpgsign=false",
        "commit", "-m", "test")
    revision = git("rev-parse", "HEAD").decode().strip()
    expected = hashlib.sha256(git("ls-tree", "-r", "--full-tree", "-z", revision)).hexdigest()
    git("bundle", "create", str(tmp_path / "source.bundle"), "HEAD")
    digest, fields = handoff.bundle_metadata((tmp_path / "source.bundle").read_bytes(), revision)
    assert digest == expected
    assert fields == {"bundle_identifier": "com.example.app", "marketing_version": "1.0", "build_number": "7"}
    with (tmp_path / "project.yml").open("a", encoding="utf-8") as stream:
        stream.write("  CURRENT_PROJECT_VERSION: 8\n")
    git("add", "project.yml")
    git("-c", "user.name=Test", "-c", "user.email=test@example.test", "-c", "commit.gpgsign=false",
        "commit", "-m", "duplicate")
    revision = git("rev-parse", "HEAD").decode().strip()
    git("bundle", "create", str(tmp_path / "duplicate.bundle"), "HEAD")
    with pytest.raises(handoff._Refused) as refused:
        handoff.bundle_metadata((tmp_path / "duplicate.bundle").read_bytes(), revision)
    assert refused.value.reason == "bundle_identity_mismatch"


def test_handoff_create_only_put_checks_length_and_checksum():
    s3 = FakeS3()
    handoff._put_create_only(s3, "bucket", "key", b"same")
    handoff._put_create_only(s3, "bucket", "key", b"same")
    for wrong in (b"diff", b"different length"):
        s3.objects["key"] = wrong
        with pytest.raises(handoff._Refused) as refused:
            handoff._put_create_only(s3, "bucket", "key", b"same")
        assert refused.value.reason == "catalog_conflict"


def test_handoff_exports_uploads_then_sends_one_pointer(handoff_lane):
    lane = handoff_lane
    handoff.start(None, ORG, PROJECT, PUBLISHED)
    assert lane.read()["state"] == "importing"
    states = [row["state"] for row in lane.store.transitions]
    assert states == ["exporting", "uploaded", "importing"]
    prefix = f"sources/studio/{ORG}/{PROJECT}/{REVISION}/"
    assert lane.s3.puts == [prefix + "source.bundle", prefix + "producer-receipt.json"]
    assert lane.sqs.messages == [{"receipt_key": prefix + "producer-receipt.json",
                                  "receipt_digest": lane.read()["receipt_digest"]}]
    handoff.start(None, ORG, PROJECT, PUBLISHED)
    assert len(lane.sqs.messages) == 1


def test_handoff_conflicting_object_refuses_without_send(handoff_lane):
    lane = handoff_lane
    key = f"sources/studio/{ORG}/{PROJECT}/{REVISION}/source.bundle"
    lane.s3.objects[key] = b"wrong!"
    handoff.start(None, ORG, PROJECT, PUBLISHED)
    assert lane.read()["state"] == "refused" and lane.read()["reason"] == "catalog_conflict"
    assert lane.read()["last_error_code"] == "object_conflict" and lane.sqs.messages == []


def test_handoff_partial_upload_retries_matching_bundle_then_receipt(handoff_lane, monkeypatch):
    lane = handoff_lane
    put = lane.s3.put_object
    fail_receipt = [True]

    def interrupted(**kw):
        if kw["Key"].endswith(".json") and fail_receipt[0]:
            fail_receipt[0] = False
            raise RuntimeError("private AWS body")
        return put(**kw)

    monkeypatch.setattr(lane.s3, "put_object", interrupted)
    handoff.start(None, ORG, PROJECT, PUBLISHED)
    assert lane.read()["state"] == "exporting" and lane.sqs.messages == []
    lane.store.clock = lane.read()["next_attempt_at"]
    handoff.advance_due(None, ORG, PROJECT)
    assert lane.read()["state"] == "importing" and len(lane.sqs.messages) == 1
    assert len(lane.s3.objects) == 2


def test_handoff_stalled_before_upload_retries_export(handoff_lane):
    lane = handoff_lane
    lane.s3.fail = True
    handoff.start(None, ORG, PROJECT, PUBLISHED)
    lane.store.handoffs[(ORG, PROJECT, REVISION)].update(state="stalled", attempts=8)
    lane.s3.fail = False
    response = _client().post(BASE + f"/sources/{REVISION}/retry-import")
    assert response.status_code == 200 and response.json()["import"]["state"] == "importing"
    assert lane.read()["attempts"] == 0 and len(lane.sqs.messages) == 1


def test_handoff_lease_cas_loser_does_no_external_work(handoff_lane, monkeypatch):
    lane = handoff_lane
    lane.store.create_source_handoff(ORG, PROJECT, REQUEST_ID, REVISION)
    monkeypatch.setattr(lane.store, "transition_source_handoff", lambda *args, **kw: None)
    handoff.advance(None, ORG, PROJECT, REVISION)
    assert lane.s3.puts == [] and lane.sqs.messages == []


@pytest.mark.parametrize("failure, code, state", [("send", "send_failed", "uploaded"),
                                                 ("put", "put_failed", "exporting"),
                                                 ("export", "export_unavailable", "exporting")])
def test_handoff_backoff_and_eight_failure_limit(handoff_lane, monkeypatch, failure, code, state):
    lane = handoff_lane
    if failure == "send":
        lane.sqs.fail = True
    elif failure == "put":
        lane.s3.fail = True
    else:
        monkeypatch.setattr(handoff, "_published", lambda *args: (_ for _ in ()).throw(RuntimeError("private")))
    handoff.start(None, ORG, PROJECT, PUBLISHED)
    row = lane.read()
    assert row["state"] == state and row["attempts"] == 1 and row["last_error_code"] == code
    assert timedelta(seconds=29) < row["next_attempt_at"] - lane.store.clock <= timedelta(seconds=30)
    # Reads before the backoff expires do no external work and do not count.
    handoff.advance_due(None, ORG, PROJECT)
    assert lane.read()["attempts"] == 1
    for attempts in range(2, 9):
        lane.store.clock = lane.read()["next_attempt_at"]
        handoff.advance_due(None, ORG, PROJECT)
        assert lane.read()["attempts"] == attempts
    assert lane.read()["state"] == "stalled" and lane.read()["next_attempt_at"] is None


@pytest.mark.parametrize("outcome, reason", [("imported", None), ("refused", "tree_digest_mismatch"),
                                            ("stalled", "transient")])
def test_handoff_reconcile_provider_state_and_timeout(handoff_lane, outcome, reason):
    lane = handoff_lane
    handoff.start(None, ORG, PROJECT, PUBLISHED)
    sync = {"sources": [], "refused": []}
    if outcome == "imported":
        sync["sources"] = [{"source_revision": REVISION}]
    elif outcome == "refused":
        sync["refused"] = [{"source_revision": REVISION, "reason": reason}]
    else:
        handoff.reconcile(ORG, PROJECT, sync)
        assert lane.read()["state"] == "importing"
        lane.store.clock += timedelta(minutes=10)
    handoff.reconcile(ORG, PROJECT, sync)
    assert (lane.read()["state"], lane.read()["reason"]) == (outcome, reason)


@pytest.mark.parametrize("state, reason", [("refused", "transient"), ("refused", "bundle_unavailable"),
                                          ("stalled", "transient"), ("importing", None)])
def test_handoff_retry_transient_and_stalled(handoff_lane, state, reason):
    lane = handoff_lane
    handoff.start(None, ORG, PROJECT, PUBLISHED)
    lane.store.handoffs[(ORG, PROJECT, REVISION)].update(state=state, reason=reason, attempts=8)
    response = _client().post(BASE + f"/sources/{REVISION}/retry-import")
    assert response.status_code == 200
    assert response.json() == {"ok": True, "import": {"source_revision": REVISION,
                                                       "state": "importing", "reason": None}}
    assert lane.read()["attempts"] == 0 and len(lane.sqs.messages) == 2
    assert len(lane.s3.puts) == 2


def test_handoff_retry_integrity_unknown_and_foreign_org(handoff_lane):
    lane = handoff_lane
    handoff.start(None, ORG, PROJECT, PUBLISHED)
    lane.store.handoffs[(ORG, PROJECT, REVISION)].update(state="refused", reason="catalog_conflict")
    response = _client().post(BASE + f"/sources/{REVISION}/retry-import")
    assert response.status_code == 409 and _code(response) == "retry_not_allowed"
    response = _client().post(BASE + f"/sources/{'f' * 40}/retry-import")
    assert response.status_code == 404 and _code(response) == "import_unavailable"
    app = FastAPI()
    app.include_router(router.router)
    other_org = "22222222-2222-4222-8222-222222222222"
    app.dependency_overrides[deps.require_tenant] = lambda: SimpleNamespace(
        tenant_id=other_org, org_id=other_org, subject="owner")
    with TestClient(app) as client:
        for response in (client.get(BASE + "/sources"),
                         client.post(BASE + f"/sources/{REVISION}/retry-import")):
            assert response.status_code == 404 and _code(response) == "project_unavailable"
            assert REVISION not in response.text
    assert handoff.imports(other_org, PROJECT) == []


@pytest.mark.parametrize("state", ["importing", "stalled"])
def test_handoff_get_reconciles_existing_provider_fetch(handoff_lane, monkeypatch, state):
    lane = handoff_lane
    handoff.start(None, ORG, PROJECT, PUBLISHED)
    if state == "stalled":
        lane.store.handoffs[(ORG, PROJECT, REVISION)].update(state=state, reason="transient")
    projection = _b4a_projection()
    projection["sources"][0]["source_revision"] = REVISION
    calls = []
    monkeypatch.setattr(router, "_PROVIDER_CATALOG", lambda project: (calls.append(project) or projection))
    response = _client().get(BASE + "/sources")
    assert response.status_code == 200
    assert response.json()["imports"] == [{"source_revision": REVISION, "state": "imported", "reason": None}]
    assert calls == [PROJECT]
    assert all(private not in response.text for private in ("private-bucket", "private-queue", "sources/studio/"))


@pytest.mark.parametrize("provider", ["missing", "unavailable", "invalid", "auth_off"])
def test_handoff_unreadable_provider_keeps_old_importing_row(handoff_lane, monkeypatch, provider):
    lane = handoff_lane
    handoff.start(None, ORG, PROJECT, PUBLISHED)
    before = lane.read()
    lane.store.clock += timedelta(minutes=11)

    def unavailable(project):
        raise RuntimeError("private provider body")

    if provider == "unavailable":
        monkeypatch.setattr(router, "_PROVIDER_CATALOG", unavailable)
    elif provider == "invalid":
        monkeypatch.setattr(router, "_PROVIDER_CATALOG", lambda project: {})
    elif provider == "auth_off":
        monkeypatch.setattr(router, "_PROVIDER_CATALOG", unavailable)
    response = _client(None if provider == "auth_off" else "owner").get(BASE + "/sources")
    assert response.status_code == 200
    assert lane.read() == before
    assert response.json()["imports"] == [{"source_revision": REVISION, "state": "importing", "reason": None}]


@pytest.mark.parametrize("reason", [None, "tree_digest_mismatch"])
def test_handoff_stalled_row_reconciles_refusal_without_restalling(handoff_lane, reason):
    lane = handoff_lane
    handoff.start(None, ORG, PROJECT, PUBLISHED)
    lane.store.handoffs[(ORG, PROJECT, REVISION)].update(state="stalled", reason="bundle_unavailable")
    before = lane.read()
    lane.store.clock += timedelta(minutes=11)
    sync = {"sources": [], "refused": []}
    if reason:
        sync["refused"] = [{"source_revision": REVISION, "reason": reason}]
    handoff.reconcile(ORG, PROJECT, sync)
    if reason:
        assert (lane.read()["state"], lane.read()["reason"]) == ("refused", reason)
    else:
        assert lane.read() == before


def test_handoff_list_bounds_order_and_due_work(handoff_lane, monkeypatch):
    lane = handoff_lane
    for number in range(25):
        lane.store.clock += timedelta(seconds=1)
        lane.store.create_source_handoff(ORG, PROJECT, REQUEST_ID, f"{number:040x}")
    body = _client().get(BASE + "/sources").json()
    assert len(body["imports"]) == 20
    assert body["imports"][0]["source_revision"] == f"{24:040x}"
    # Source failures were recorded only for the five due rows selected.
    assert sum(row["attempts"] for row in lane.store.handoffs.values()) == 5


def test_handoff_unconfigured_entry_points_do_not_write(handoff_lane, monkeypatch):
    lane = handoff_lane
    for name in ("LEAF_IOS_STUDIO_IMPORT_BUCKET", "LEAF_IOS_STUDIO_IMPORT_QUEUE_URL"):
        monkeypatch.delenv(name, raising=False)
        assert not handoff.configured()
        handoff.start(None, ORG, PROJECT, PUBLISHED)
        handoff.advance(None, ORG, PROJECT, REVISION)
        handoff.advance_due(None, ORG, PROJECT)
        handoff.reconcile(ORG, PROJECT, {})
        handoff.retry(ORG, PROJECT, REVISION)
        assert _client().get(BASE + "/sources").json()["imports"] == []
        assert lane.store.handoffs == {} and lane.s3.puts == [] and lane.sqs.messages == []
        monkeypatch.setenv(name, "configured")
    monkeypatch.setenv("LEAF_IOS_STUDIO_IMPORT_QUEUE_URL", "  ")
    assert not handoff.configured()


def test_handoff_confirm_response_bytes_and_background_failure(monkeypatch):
    from routers import native_project as native
    from starlette.requests import Request

    tenant = SimpleNamespace(tenant_id=ORG, org_id=ORG, subject="owner")
    current = (ORG, PROJECT, REQUEST_ID)
    monkeypatch.setattr(native.flow, "scope", lambda *args, **kw: current)
    monkeypatch.setattr(native.flow.inspection, "authority", lambda *args: (*current, "owner"))
    monkeypatch.setattr(native.flow, "parse_request", lambda *args: {})
    monkeypatch.setattr(native.flow, "mutate", lambda *args: dict(PUBLISHED))
    monkeypatch.setattr(native.flow, "read", lambda *args: dict(PUBLISHED))
    app = FastAPI()
    app.include_router(native.router)
    app.dependency_overrides[deps.require_active_tenant] = lambda: tenant
    url = f"/api/projects/{PROJECT}/native/source/requests/{REQUEST_ID}/confirm"
    monkeypatch.delenv("LEAF_IOS_STUDIO_IMPORT_BUCKET", raising=False)
    monkeypatch.delenv("LEAF_IOS_STUDIO_IMPORT_QUEUE_URL", raising=False)
    writes = []
    monkeypatch.setattr(handoff, "_store", lambda: writes.append(True))
    with TestClient(app) as client:
        baseline = client.post(url, json={})
    assert baseline.status_code == 200 and writes == []
    monkeypatch.setenv("LEAF_IOS_STUDIO_IMPORT_BUCKET", "private-bucket")
    monkeypatch.setenv("LEAF_IOS_STUDIO_IMPORT_QUEUE_URL", "private-queue")
    called = []

    def broken(*args):
        called.append(args)
        raise RuntimeError("private AWS body")

    monkeypatch.setattr(handoff, "start", broken)
    with TestClient(app) as client:
        response = client.post(url, json={})
    assert response.status_code == baseline.status_code == 200
    assert response.content == baseline.content and len(called) == 1
    assert called[0][1:] == (ORG, PROJECT, PUBLISHED)
    # Inspect ASGI event order: the callback starts after the body is sent.
    import asyncio
    events = []

    async def receive():
        return {"type": "http.request", "body": b"{}"}

    async def send(message):
        events.append(message["type"])

    monkeypatch.setattr(handoff, "start", lambda *args: events.append("handoff"))

    async def dispatch():
        scope = {"type": "http", "method": "POST", "path": url,
                 "headers": [(b"content-type", b"application/json")]}
        request = Request(scope, receive)
        result = await native._post(PROJECT, request, tenant, "confirm", REQUEST_ID)
        await result(scope, receive, send)

    asyncio.run(dispatch())
    assert events == ["http.response.start", "http.response.body", "handoff"]

"""Fixture backfills may advance a build base without advancing catalog authority."""
from __future__ import annotations

import json
import subprocess
from types import SimpleNamespace

import pytest

import customization_service as service_module
from customization_models import ChangeSetConflictError, ChangeSetNotFoundError, ChangeState
from customization_service import (
    CustomizationService, CustomizationServiceError, _base_descends_by_fixture_backfill,
)
from customization_store import SQLiteCustomizationStore


SUBJECT = "fixture backfill: add missing tenant fixture files"
TOOL = "tools/count-by-layer/tool.py"
CONTENT = "print('fixture tool')\n"


class Repository:
    def __init__(self, tmp_path):
        self.work = tmp_path / "work"
        self.work.mkdir()
        self.bare = tmp_path / "tenant.git"
        self.fixture = tmp_path / "fixture"
        self.fixture.mkdir()
        self.git("init", "-b", "main")
        self.git("config", "user.name", "Test Author")
        self.git("config", "user.email", "test@example.com")
        self.git("init", "--bare", str(self.bare))
        self.catalog = self.commit({"registry.json": '{"tools": []}\n'}, "catalog")

    def git(self, *args):
        return subprocess.run(
            ["git", *args], cwd=self.work, check=True, text=True,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        ).stdout.strip()

    def fixture_file(self, path=TOOL, content=CONTENT):
        target = self.fixture / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")

    def commit(self, files, subject=SUBJECT):
        for path, content in files.items():
            target = self.work / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
        self.git("add", "--all")
        self.git("commit", "--allow-empty", "-m", subject)
        self.git("push", str(self.bare), "HEAD:refs/heads/main")
        return self.git("rev-parse", "HEAD")

    def backfill(self):
        self.fixture_file()
        return self.commit({TOOL: CONTENT})

    def accepts(self, base):
        return _base_descends_by_fixture_backfill(self.bare, self.catalog, base)


@pytest.fixture
def repo(tmp_path, monkeypatch):
    result = Repository(tmp_path)
    monkeypatch.setenv("LEAF_TENANT_FIXTURE", str(result.fixture))
    monkeypatch.setattr(service_module, "_bare_repo", lambda _tenant: result.bare)
    monkeypatch.setattr(service_module, "_ensure_bare_repo", lambda _tenant: result.bare)
    return result


def publish_service(repo):
    return CustomizationService(SimpleNamespace(
        get_effective_catalog=lambda **_kwargs: SimpleNamespace(catalog_commit=repo.catalog),
    ))


def test_catalog_base_is_accepted_without_fixture(repo, monkeypatch):
    monkeypatch.delenv("LEAF_TENANT_FIXTURE")
    assert repo.accepts(repo.catalog)
    publish_service(repo)._refuse_stale_addition_base(SimpleNamespace(
        tenant_id="tenant-a", change_kind="create", base_commit=repo.catalog,
    ))


def test_genuine_backfill_is_accepted_by_publish(repo):
    base = repo.backfill()
    assert repo.accepts(base)
    publish_service(repo)._refuse_stale_addition_base(SimpleNamespace(
        tenant_id="tenant-a", change_kind="create", base_commit=base,
    ))


@pytest.mark.parametrize("subject", ["ordinary addition", SUBJECT + " extra"])
def test_wrong_subject_is_stale(repo, subject):
    repo.fixture_file()
    base = repo.commit({TOOL: CONTENT}, subject)
    assert not repo.accepts(base)
    with pytest.raises(CustomizationServiceError) as error:
        publish_service(repo)._refuse_stale_addition_base(SimpleNamespace(
            tenant_id="tenant-a", change_kind="create", base_commit=base,
        ))
    assert (error.value.code, error.value.status_code) == ("stale_base", 409)


def test_modified_file_is_rejected_even_when_fixture_matches(repo):
    repo.fixture_file("registry.json", "changed\n")
    assert not repo.accepts(repo.commit({"registry.json": "changed\n"}))


def test_added_file_must_match_fixture(repo):
    repo.fixture_file(content="different\n")
    assert not repo.accepts(repo.commit({TOOL: CONTENT}))


def test_every_added_file_must_match(repo):
    repo.fixture_file()
    repo.fixture_file("extra.py", "expected\n")
    assert not repo.accepts(repo.commit({TOOL: CONTENT, "extra.py": "unexpected\n"}))


def test_merge_commit_is_rejected(repo):
    repo.git("checkout", "-b", "side")
    side = repo.commit({"side.py": "side\n"})
    repo.git("checkout", "main")
    repo.git("reset", "--hard", repo.catalog)
    # The side commit already advanced the bare main; reset it for this fork.
    repo.git("push", "--force", str(repo.bare), "HEAD:refs/heads/main")
    repo.commit({"main.py": "main\n"})
    repo.git("merge", "--no-ff", side, "-m", SUBJECT)
    repo.git("push", str(repo.bare), "HEAD:refs/heads/main")
    repo.fixture_file("side.py", "side\n")
    repo.fixture_file("main.py", "main\n")
    assert not repo.accepts(repo.git("rev-parse", "HEAD"))


def test_catalog_must_be_an_ancestor(repo):
    root = repo.git("commit-tree", "HEAD^{tree}", "-m", SUBJECT)
    repo.git("push", str(repo.bare), f"{root}:refs/heads/unrelated")
    assert not repo.accepts(root)


def test_at_most_eight_backfill_commits(repo):
    for index in range(9):
        path = f"tool-{index}.py"
        repo.fixture_file(path)
        base = repo.commit({path: CONTENT})
        if index == 7:
            assert repo.accepts(base)
    assert not repo.accepts(base)


@pytest.mark.parametrize("missing", ["unset", "directory", "file"])
def test_fixture_must_be_explicit_and_present(repo, monkeypatch, missing):
    base = repo.backfill()
    if missing == "unset":
        monkeypatch.delenv("LEAF_TENANT_FIXTURE")
    elif missing == "directory":
        monkeypatch.setenv("LEAF_TENANT_FIXTURE", str(repo.fixture / "absent"))
    else:
        (repo.fixture / TOOL).unlink()
    assert not repo.accepts(base)


def test_backfill_followed_by_normal_commit_is_rejected(repo):
    repo.backfill()
    repo.fixture_file("later.py")
    assert not repo.accepts(repo.commit({"later.py": CONTENT}, "normal commit"))


def test_empty_backfill_is_rejected(repo):
    assert not repo.accepts(repo.commit({}))


def test_git_errors_fail_closed(repo):
    assert not repo.accepts("f" * 40)
    assert not _base_descends_by_fixture_backfill(
        repo.bare / "missing", repo.catalog, repo.backfill(),
    )


def predecessor_service(repo, monkeypatch):
    predecessor = SimpleNamespace(
        tenant_id="tenant-a", change_set_id="predecessor", staged_commit=repo.catalog,
        request_graph_input="selection", base_catalog_change_set_id=None,
        catalog_record_fields_json=None, state=ChangeState.PUBLISHED,
        catalog_digest="c" * 64, desired_platform_release="release-a",
        workspace_contract_digest="d" * 64,
    )
    pin = SimpleNamespace(
        tenant_id="tenant-a", change_set_id=predecessor.change_set_id,
        catalog_commit=repo.catalog, catalog_digest=predecessor.catalog_digest,
        effective_platform_release=predecessor.desired_platform_release,
        workspace_contract_digest=predecessor.workspace_contract_digest,
    )

    def no_prior(**_kwargs):
        raise ChangeSetNotFoundError("new request")

    service = CustomizationService(SimpleNamespace(
        get_change_set_by_idempotency=no_prior,
        get_effective_catalog=lambda **_kwargs: pin,
        get_change_set=lambda **_kwargs: predecessor,
    ))
    monkeypatch.setattr(service, "_verified_record_fields", lambda *_args: json.dumps({
        "schema": "leaf.customization-record-fields.v1", "tools": {},
    }))
    release = SimpleNamespace(
        release_id="release-a", workspace_contract_sha256="d" * 64,
    )
    return service, predecessor, pin, release


def test_admission_accepts_backfill_and_preserves_predecessor_identity(repo, monkeypatch):
    base = repo.backfill()
    service, predecessor, _pin, release = predecessor_service(repo, monkeypatch)
    assert service._stage_admission_base("tenant-a", "new", None, release) == (
        base, predecessor.change_set_id,
    )
    predecessor.staged_commit = base
    with pytest.raises(CustomizationServiceError) as error:
        service._stage_admission_base("tenant-a", "new", None, release)
    assert error.value.code == "record_fields_predecessor_mismatch"


def test_admission_still_rejects_normal_main_advance(repo, monkeypatch):
    repo.fixture_file()
    repo.commit({TOOL: CONTENT}, "ordinary addition")
    service, _predecessor, _pin, release = predecessor_service(repo, monkeypatch)
    with pytest.raises(CustomizationServiceError) as error:
        service._stage_admission_base("tenant-a", "new", None, release)
    assert error.value.code == "record_fields_predecessor_mismatch"


def test_inherited_record_fields_accept_only_verified_backfill(repo, monkeypatch):
    base = repo.backfill()
    service, predecessor, _pin, _release = predecessor_service(repo, monkeypatch)
    change = SimpleNamespace(
        tenant_id="tenant-a", base_catalog_change_set_id=predecessor.change_set_id,
        base_commit=base, desired_platform_release=predecessor.desired_platform_release,
        workspace_contract_digest=predecessor.workspace_contract_digest,
    )
    assert service._inherited_record_fields(change, set()) == {}
    predecessor.staged_commit = "f" * 40
    with pytest.raises(CustomizationServiceError) as error:
        service._inherited_record_fields(change, set())
    assert error.value.code == "record_fields_predecessor_mismatch"


@pytest.fixture
def reserved_predecessor(repo, tmp_path, monkeypatch):
    store = SQLiteCustomizationStore(tmp_path / "customization.db")
    store.initialize()
    predecessor = store.create_change_set(
        tenant_id="tenant-a", idempotency_key="predecessor", base_commit=repo.catalog,
        desired_platform_release="release-a", workspace_contract_digest="d" * 64,
        author_subject="author",
    )
    snapshot = json.dumps({"schema": "leaf.customization-record-fields.v1", "tools": {}})
    with store._transaction() as conn:
        conn.execute(
            "UPDATE customization_change_sets SET state = ?, staged_commit = ?, "
            "catalog_digest = ?, catalog_record_fields_json = ? WHERE change_set_id = ?",
            (ChangeState.PUBLISHED.value, repo.catalog, "c" * 64, snapshot,
             predecessor.change_set_id),
        )
        conn.execute(
            "INSERT INTO effective_catalogs (tenant_id, change_set_id, catalog_commit, "
            "catalog_digest, effective_platform_release, workspace_contract_digest) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            ("tenant-a", predecessor.change_set_id, repo.catalog, "c" * 64,
             "release-a", "d" * 64),
        )
    service = CustomizationService(store)
    monkeypatch.setattr(service, "_verified_record_fields", lambda *_args: snapshot)
    release = SimpleNamespace(release_id="release-a", workspace_contract_sha256="d" * 64)
    return service, predecessor.change_set_id, release


def reserve_request(base, predecessor_id, *, tenant_id="tenant-a"):
    return dict(
        tenant_id=tenant_id, idempotency_key="new", base_commit=base,
        desired_platform_release="release-a", workspace_contract_digest="d" * 64,
        author_subject="author", request_description="build a tool",
        request_fingerprint="e" * 64, base_catalog_change_set_id=predecessor_id,
    )


@pytest.mark.parametrize("state", [ChangeState.PUBLISHED, ChangeState.ROLLED_BACK])
def test_admission_then_reserve_accepts_verified_backfill(repo, reserved_predecessor, state):
    base = repo.backfill()
    service, predecessor_id, release = reserved_predecessor
    with service.store._transaction() as conn:
        conn.execute(
            "UPDATE customization_change_sets SET state = ? WHERE change_set_id = ?",
            (state.value, predecessor_id),
        )
    admitted_base, admitted_predecessor = service._stage_admission_base(
        "tenant-a", "new", None, release,
    )
    assert (admitted_base, admitted_predecessor) == (base, predecessor_id)
    change = service._reserve_stage(**reserve_request(admitted_base, admitted_predecessor))
    assert change.base_commit == base
    assert change.base_catalog_change_set_id == predecessor_id
    assert change.state is ChangeState.CREATED
    assert service.store.get_change_set(
        tenant_id="tenant-a", change_set_id=change.change_set_id,
    ) == change


@pytest.mark.parametrize("verification", [{}, {"predecessor_base_verified": False}])
def test_reserve_rejects_unverified_mismatched_base(repo, reserved_predecessor, verification):
    service, predecessor_id, _release = reserved_predecessor
    with pytest.raises(ChangeSetConflictError, match="predecessor does not match"):
        service.store.reserve_stage(
            **reserve_request(repo.backfill(), predecessor_id), **verification,
        )


def test_verified_base_does_not_allow_unpublished_predecessor(repo, reserved_predecessor):
    service, predecessor_id, _release = reserved_predecessor
    with service.store._transaction() as conn:
        conn.execute(
            "UPDATE customization_change_sets SET state = ? WHERE change_set_id = ?",
            (ChangeState.STAGED.value, predecessor_id),
        )
    with pytest.raises(ChangeSetConflictError, match="predecessor does not match"):
        service.store.reserve_stage(
            **reserve_request(repo.backfill(), predecessor_id), predecessor_base_verified=True,
        )


def test_verified_base_does_not_cross_tenants(repo, reserved_predecessor):
    service, predecessor_id, _release = reserved_predecessor
    with pytest.raises(ChangeSetNotFoundError):
        service.store.reserve_stage(
            **reserve_request(repo.backfill(), predecessor_id, tenant_id="tenant-b"),
            predecessor_base_verified=True,
        )


def test_exact_match_predecessor_reserve_is_unchanged(repo, reserved_predecessor, monkeypatch):
    service, predecessor_id, _release = reserved_predecessor
    request = reserve_request(repo.catalog, predecessor_id)
    change, created = service.store.reserve_stage(**request)
    assert created
    assert change.base_commit == repo.catalog
    assert change.base_catalog_change_set_id == predecessor_id

    def unexpected_backfill_check(*_args):
        pytest.fail("exact-match reserve should not need fixture-backfill verification")

    monkeypatch.setattr(service_module, "_base_descends_by_fixture_backfill", unexpected_backfill_check)
    assert service._reserve_stage(**request) == change


def test_service_reserve_does_not_verify_normal_main_advance(repo, reserved_predecessor):
    service, predecessor_id, _release = reserved_predecessor
    repo.fixture_file()
    base = repo.commit({TOOL: CONTENT}, "ordinary addition")
    with pytest.raises(CustomizationServiceError) as error:
        service._reserve_stage(**reserve_request(base, predecessor_id))
    assert error.value.code == "record_fields_predecessor_mismatch"

"""
The fabrication-trap guards (§19): an uploaded/guest drawing id must NEVER
fall through to write_loop.ensure_demo_drawing's cached rooftop_demo
bootstrap. Real extraction or an honest 404 — nothing else. Also regression-
proves ordinary tenants retain curated demo bytes while unlisted IDs fail.

Run:  cd server && python -m pytest tests/test_guest_fail_closed.py -q
"""
from __future__ import annotations

import hashlib
import io
import json
import logging
import os
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import app as app_module
import broker_client
import dxf_extract_child
import guest_uploads
import write_loop

SERVER_DIR = Path(__file__).resolve().parent.parent
ROOFTOP = json.loads((SERVER_DIR.parent / "data" / "rooftop_demo.intake.json")
                     .read_text(encoding="utf-8"))


def _live_remove_fixture():
    return {"dwg": "source.dwg", "layers": ["Panels"], "polylines": [{
        "handle": "A", "layer": "Panels", "closed": True,
        "pts": [[0, 0, 0], [1, 0, 0], [1, 1, 0]], "xdata": None,
    }]}


def _live_remove_planner(*_args, **_kwargs):
    return {"ok": True, "result": {"mutations": {"removed": ["A"]}}}


def test_upload_extract_event_key_is_attempt_bound():
    first = broker_client.extract_event_key(
        "tenant-a", "drawing-a", upload=True, attempt="attempt-1")
    replay = broker_client.extract_event_key(
        "tenant-a", "drawing-a", upload=True, attempt="attempt-1")
    replacement = broker_client.extract_event_key(
        "tenant-a", "drawing-a", upload=True, attempt="attempt-2")

    assert first == replay
    assert first != replacement
    with pytest.raises(ValueError, match="require an attempt"):
        broker_client.extract_event_key("tenant-a", "drawing-a", upload=True)


def test_non_upload_extract_event_key_keeps_legacy_digest():
    assert broker_client.extract_event_key("tenant-a", "drawing-a") == (
        "extract:cb0acff9bdde9af6b2a44562d8f8f12e1e679add31c0ce5afe69d6f50899a725"
    )


@pytest.mark.parametrize(
    "contents, expected",
    [
        ("1\n", True),
        ("1", True),
        ("0\n", False),
        ("", False),
        ("banana", False),
        ("2", False),
        ("true", False),
    ],
)
def test_fence_file_contents_decide_the_drain(monkeypatch, tmp_path, contents, expected):
    """Only a literal "1" keeps mutations open; anything else fails CLOSED.

    Deliberately tests `drawing_mutations_enabled` DIRECTLY rather than through
    `drawing_mutation_commit_guard`. The guard needs fcntl, so on a Windows unit
    host it yields False for EVERY configured fence — which makes the
    commit-path fence tests below pass without ever reading the fence. This one
    is the platform-independent check that the fence contents are actually what
    decides, and it fails on any host if that parsing regresses.
    """
    fence = tmp_path / "drawing-mutations"
    fence.write_text(contents, encoding="utf-8")
    monkeypatch.setenv("LEAF_DRAWING_MUTATIONS_ENABLED", "1")
    monkeypatch.setenv("LEAF_DRAWING_MUTATIONS_FENCE_FILE", str(fence))

    assert write_loop.drawing_mutations_enabled() is expected


def test_missing_fence_file_fails_closed(monkeypatch, tmp_path):
    monkeypatch.setenv("LEAF_DRAWING_MUTATIONS_ENABLED", "1")
    monkeypatch.setenv(
        "LEAF_DRAWING_MUTATIONS_FENCE_FILE", str(tmp_path / "never-written"))

    assert write_loop.drawing_mutations_enabled() is False


def test_unconfigured_fence_leaves_the_env_default_in_charge(monkeypatch):
    """No fence configured is the pre-cutover shape: the env flag alone decides."""
    monkeypatch.delenv("LEAF_DRAWING_MUTATIONS_FENCE_FILE", raising=False)
    monkeypatch.setenv("LEAF_DRAWING_MUTATIONS_ENABLED", "1")
    assert write_loop.drawing_mutations_enabled() is True
    monkeypatch.setenv("LEAF_DRAWING_MUTATIONS_ENABLED", "0")
    assert write_loop.drawing_mutations_enabled() is False


@pytest.mark.parametrize(
    "env, contents, expected",
    [
        # The staging case that cost a four-log-group investigation: the env
        # flag was the refusing precondition and the 503 blamed a cutover.
        ("0", "1\n", write_loop.MUTATION_REFUSED_ENV_DISABLED),
        ("0", "0\n", write_loop.MUTATION_REFUSED_ENV_DISABLED),
        ("1", "0\n", write_loop.MUTATION_REFUSED_FENCE_CLOSED),
        ("1", "banana", write_loop.MUTATION_REFUSED_FENCE_CLOSED),
        ("1", "", write_loop.MUTATION_REFUSED_FENCE_CLOSED),
        ("1", "1\n", None),
    ],
)
def test_refusal_names_the_precondition_that_actually_refused(
    monkeypatch, tmp_path, env, contents, expected,
):
    """The env flag and the fence are distinguishable, and the env flag wins the
    attribution when both are shut -- it is checked first, so a deployment drain
    is never reported as a storage cutover."""
    fence = tmp_path / "drawing-mutations"
    fence.write_text(contents, encoding="utf-8")
    monkeypatch.setenv("LEAF_DRAWING_MUTATIONS_ENABLED", env)
    monkeypatch.setenv("LEAF_DRAWING_MUTATIONS_FENCE_FILE", str(fence))

    assert write_loop.drawing_mutations_refusal() == expected
    # The boolean gate is a PROJECTION of the typed one, so the two can never
    # disagree about admission -- only about how much they can say.
    assert write_loop.drawing_mutations_enabled() is (expected is None)


def test_an_unreadable_fence_is_distinguishable_from_a_drained_one(
    monkeypatch, tmp_path,
):
    """Both fail CLOSED, but "the file says 0" and "I could not read the file"
    are different operator actions, so they get different reason codes."""
    monkeypatch.setenv("LEAF_DRAWING_MUTATIONS_ENABLED", "1")
    monkeypatch.setenv(
        "LEAF_DRAWING_MUTATIONS_FENCE_FILE", str(tmp_path / "never-written"))

    assert (write_loop.fence_refusal()
            == write_loop.MUTATION_REFUSED_FENCE_UNREADABLE)
    assert write_loop.fence_open() is False
    assert write_loop.drawing_mutations_enabled() is False


def test_unconfigured_fence_refuses_nothing_on_its_own(monkeypatch):
    monkeypatch.delenv("LEAF_DRAWING_MUTATIONS_FENCE_FILE", raising=False)
    monkeypatch.setenv("LEAF_DRAWING_MUTATIONS_ENABLED", "1")
    assert write_loop.fence_refusal() is None
    assert write_loop.drawing_mutations_refusal() is None


def test_every_reason_code_has_a_public_message():
    """A missing message must never turn an observability path into a 500, so
    the lookup is total and an unknown code degrades to the generic refusal."""
    for reason, message in write_loop.MUTATION_REFUSAL_MESSAGES.items():
        assert write_loop.mutation_refusal_message(reason) == message
        assert message  # no empty refusal ever reaches a caller
    generic = write_loop.MUTATION_REFUSAL_MESSAGES[
        write_loop.MUTATION_REFUSED_UNATTRIBUTED]
    assert write_loop.mutation_refusal_message(None) == generic
    assert write_loop.mutation_refusal_message("not-a-reason-code") == generic


def test_reason_codes_carry_no_identifier_or_path(monkeypatch, tmp_path):
    """The codes and their messages are the part that reaches a log line, so
    they name CONFIGURATION only -- never a tenant, drawing, or fence path."""
    fence = tmp_path / "secret-tenant-path" / "drawing-mutations"
    fence.parent.mkdir(parents=True)
    fence.write_text("0\n", encoding="utf-8")
    monkeypatch.setenv("LEAF_DRAWING_MUTATIONS_ENABLED", "1")
    monkeypatch.setenv("LEAF_DRAWING_MUTATIONS_FENCE_FILE", str(fence))

    reason = write_loop.drawing_mutations_refusal()
    assert reason == write_loop.MUTATION_REFUSED_FENCE_CLOSED
    assert "secret-tenant-path" not in reason
    assert "secret-tenant-path" not in write_loop.mutation_refusal_message(reason)


def test_env_drain_beats_an_open_fence(monkeypatch, tmp_path):
    """The two gates are AND, not OR: an open fence cannot re-enable a drained
    deployment flag."""
    fence = tmp_path / "drawing-mutations"
    fence.write_text("1\n", encoding="utf-8")
    monkeypatch.setenv("LEAF_DRAWING_MUTATIONS_ENABLED", "0")
    monkeypatch.setenv("LEAF_DRAWING_MUTATIONS_FENCE_FILE", str(fence))

    assert write_loop.drawing_mutations_enabled() is False


def test_upload_guard_ignores_the_authored_lane_drain(monkeypatch):
    """The two lanes share the fence FILE but NOT their env flags.

    With no fence configured neither guard needs fcntl, so this runs anywhere.
    An authored drain must close the authored guard and leave the upload guard
    open; the upload lane's own gate is upload_import_mutations_enabled.
    """
    monkeypatch.delenv("LEAF_DRAWING_MUTATIONS_FENCE_FILE", raising=False)
    monkeypatch.setenv("LEAF_DRAWING_MUTATIONS_ENABLED", "0")

    with write_loop.drawing_mutation_commit_guard() as authored:
        assert authored is False
    with write_loop.upload_mutation_commit_guard() as upload:
        assert upload is True


def test_both_guards_close_on_a_drained_fence(monkeypatch, tmp_path):
    """The fence FILE is shared: a real storage cutover drains BOTH lanes."""
    fence = tmp_path / "drawing-mutations"
    fence.write_text("0\n", encoding="utf-8")
    monkeypatch.setenv("LEAF_DRAWING_MUTATIONS_ENABLED", "1")
    monkeypatch.setenv("LEAF_DRAWING_MUTATIONS_FENCE_FILE", str(fence))

    assert write_loop.fence_open() is False
    assert write_loop.drawing_mutations_enabled() is False


def _refusal_lines(caplog):
    """Every app-side fence refusal shares one log event name."""
    return [record.getMessage() for record in caplog.records
            if record.getMessage().startswith("drawing_mutation_refused")]


def _one_version_backend(tenant, drawing):
    import store

    backend = store.InMemoryBackend()
    payload = json.dumps({"layers": [], "polylines": []}).encode()
    backend.put(store.drawing_version_key(tenant, drawing, 1), payload)
    backend.put(
        store.manifest_key(tenant, drawing),
        json.dumps({
            "schema": 1, "tenant_id": tenant, "drawing_id": drawing,
            "head": 1, "latest": 1,
            "versions": [{
                "v": 1, "parent": None, "created": "now",
                "bytes": len(payload), "sha256": "source",
                "workitem_id": None, "tool": None, "note": None,
            }],
            "checkout": None,
        }).encode(),
    )
    return backend


def test_upload_typed_guard_never_reports_the_authored_env_flag(
    monkeypatch, tmp_path,
):
    """Lane scoping, typed. An authored drain refuses the authored guard BY
    NAME and leaves the upload guard open; a shut fence refuses the upload
    lane as the fence, never as LEAF_DRAWING_MUTATIONS_ENABLED."""
    monkeypatch.delenv("LEAF_DRAWING_MUTATIONS_FENCE_FILE", raising=False)
    monkeypatch.setenv("LEAF_DRAWING_MUTATIONS_ENABLED", "0")

    with write_loop.drawing_mutation_refusal_guard() as authored:
        assert authored == write_loop.MUTATION_REFUSED_ENV_DISABLED
    with write_loop.upload_mutation_refusal_guard() as upload:
        assert upload is None

    fence = tmp_path / "drawing-mutations"
    fence.write_text("0\n", encoding="utf-8")
    monkeypatch.setenv("LEAF_DRAWING_MUTATIONS_FENCE_FILE", str(fence))
    assert write_loop.fence_refusal() == write_loop.MUTATION_REFUSED_FENCE_CLOSED


@pytest.mark.parametrize(
    "env, fence_reason",
    [
        ("1", None),
        ("0", None),
        ("1", write_loop.MUTATION_REFUSED_FENCE_CLOSED),
        ("0", write_loop.MUTATION_REFUSED_FENCE_UNREADABLE),
    ],
)
def test_boolean_guards_are_projections_of_the_typed_guards(
    monkeypatch, env, fence_reason,
):
    """Admission is decided once, by the typed guard, so the boolean guard can
    never admit what the typed guard refused, or refuse what it admitted."""
    monkeypatch.delenv("LEAF_DRAWING_MUTATIONS_FENCE_FILE", raising=False)
    monkeypatch.setenv("LEAF_DRAWING_MUTATIONS_ENABLED", env)
    monkeypatch.setattr(write_loop, "fence_refusal", lambda: fence_reason)

    for typed, boolean in (
        (write_loop.drawing_mutation_refusal_guard,
         write_loop.drawing_mutation_commit_guard),
        (write_loop.upload_mutation_refusal_guard,
         write_loop.upload_mutation_commit_guard),
    ):
        with typed() as refusal:
            pass
        with boolean() as admitted:
            pass
        assert admitted is (refusal is None)


@pytest.mark.parametrize(
    "typed_name, boolean_name",
    [
        ("drawing_mutation_refusal_guard", "drawing_mutation_commit_guard"),
        ("upload_mutation_refusal_guard", "upload_mutation_commit_guard"),
    ],
)
def test_a_missing_flock_is_named_and_still_fails_closed(
    monkeypatch, tmp_path, typed_name, boolean_name,
):
    """No fcntl refuses on both lanes' guards, and the typed guard says so
    instead of looking like a drained fence. Simulated, so it runs anywhere."""
    fence = tmp_path / "drawing-mutations"
    fence.write_text("1\n", encoding="utf-8")
    monkeypatch.setenv("LEAF_DRAWING_MUTATIONS_ENABLED", "1")
    monkeypatch.setenv("LEAF_DRAWING_MUTATIONS_FENCE_FILE", str(fence))
    monkeypatch.setitem(sys.modules, "fcntl", None)  # `import fcntl` raises

    with getattr(write_loop, typed_name)() as refusal:
        assert refusal == write_loop.MUTATION_REFUSED_LOCK_UNAVAILABLE
    with getattr(write_loop, boolean_name)() as admitted:
        assert admitted is False


def test_undo_refusal_raises_the_named_precondition_and_logs_it(
    monkeypatch, caplog,
):
    import store

    tenant, drawing = "tenant-secret-a", "drawing-secret-a"
    backend = _one_version_backend(tenant, drawing)
    monkeypatch.delenv("LEAF_DRAWING_MUTATIONS_FENCE_FILE", raising=False)
    monkeypatch.setenv("LEAF_DRAWING_MUTATIONS_ENABLED", "0")

    with caplog.at_level(logging.WARNING, logger=write_loop.LOGGER.name):
        with pytest.raises(ValueError) as refused:
            write_loop.undo_view(tenant, drawing, backend=backend)

    reason = write_loop.MUTATION_REFUSED_ENV_DISABLED
    assert str(refused.value) == write_loop.mutation_refusal_message(reason)
    assert "storage cutover" not in str(refused.value)
    lines = _refusal_lines(caplog)
    assert lines == [
        f"drawing_mutation_refused reason={reason} surface=write_loop.undo"]
    assert tenant not in lines[0] and drawing not in lines[0]
    assert store.load_manifest(backend, tenant, drawing)["head"] == 1


def test_mock_write_commit_refusal_carries_its_reason(monkeypatch, caplog):
    tenant, drawing = "tenant-a", "drawing-a"
    backend = _one_version_backend(tenant, drawing)
    monkeypatch.delenv("LEAF_DRAWING_MUTATIONS_FENCE_FILE", raising=False)
    monkeypatch.setenv("LEAF_DRAWING_MUTATIONS_ENABLED", "1")
    reason = write_loop.MUTATION_REFUSED_FENCE_UNREADABLE
    monkeypatch.setattr(write_loop, "fence_refusal", lambda: reason)

    with caplog.at_level(logging.WARNING, logger=write_loop.LOGGER.name):
        env, status = write_loop.run_write_mock(
            {"name": "writer", "version": "1.0.0"},
            {"drawing_id": drawing},
            tenant,
            backend=backend,
            t0=0.0,
            run_tool_dynamic_fn=lambda *_args, **_kwargs: {
                "ok": True,
                "result": {"mutations": {"added": [], "removed": []}},
            },
        )

    assert status == 503
    assert env["error"]["error_code"] == "APS_UNAVAILABLE"
    assert env["error"]["retryable"] is True
    assert env["error"]["reason_code"] == reason
    assert env["error"]["message"] == write_loop.mutation_refusal_message(reason)
    assert _refusal_lines(caplog) == [
        f"drawing_mutation_refused reason={reason} "
        "surface=write_loop.mock_write_commit"]


def test_extraction_start_refusal_names_the_fence_and_no_identifier(
    monkeypatch, caplog,
):
    # The authored drain is ON and must not be what this lane reports.
    monkeypatch.setenv("LEAF_DRAWING_MUTATIONS_ENABLED", "0")
    reason = write_loop.MUTATION_REFUSED_FENCE_UNREADABLE
    monkeypatch.setattr(
        write_loop, "upload_backend_for_tenant", lambda _tenant: object())
    monkeypatch.setattr(write_loop, "fence_refusal", lambda: reason)
    monkeypatch.setattr(
        guest_uploads, "upload_store_mode",
        lambda: pytest.fail("extraction ran past a refused fence"))

    with caplog.at_level(logging.WARNING, logger=guest_uploads.LOGGER.name):
        assert guest_uploads._run_extraction(
            "tenant-secret-a", "drawing-secret-a", ".dxf") is None

    lines = _refusal_lines(caplog)
    assert lines == [
        f"drawing_mutation_refused reason={reason} "
        "surface=guest_uploads.extraction_start"]
    assert "tenant-secret-a" not in lines[0]
    assert "drawing-secret-a" not in lines[0]


def _platform_fence_module():
    """platform/mutation_fence.py loaded by path: it has no package-relative
    imports, so this needs neither the leaf_platform alias nor a database."""
    import importlib.util

    path = Path(__file__).resolve().parents[2] / "platform" / "mutation_fence.py"
    spec = importlib.util.spec_from_file_location(
        "_platform_mutation_fence_under_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_platform_fence_speaks_the_server_reason_codes():
    """The platform keeps its own fence copy. Its codes and messages are the
    server's strings, so one grep finds a refusal in either service."""
    fence = _platform_fence_module()
    pairs = {
        fence.FENCE_REFUSED_CLOSED: write_loop.MUTATION_REFUSED_FENCE_CLOSED,
        fence.FENCE_REFUSED_UNREADABLE: write_loop.MUTATION_REFUSED_FENCE_UNREADABLE,
        fence.FENCE_REFUSED_LOCK_UNAVAILABLE:
            write_loop.MUTATION_REFUSED_LOCK_UNAVAILABLE,
        fence.FENCE_REFUSED_UNATTRIBUTED: write_loop.MUTATION_REFUSED_UNATTRIBUTED,
    }
    for platform_code, server_code in pairs.items():
        assert platform_code == server_code
        assert (fence.fence_refusal_message(platform_code)
                == write_loop.mutation_refusal_message(server_code))
    assert set(fence.FENCE_REFUSAL_MESSAGES) == set(pairs)
    assert (fence.fence_refusal_message("not-a-reason-code")
            == write_loop.mutation_refusal_message(None))


@pytest.mark.parametrize(
    "contents, expected",
    [
        ("1\n", None),
        ("0\n", write_loop.MUTATION_REFUSED_FENCE_CLOSED),
        ("banana", write_loop.MUTATION_REFUSED_FENCE_CLOSED),
        (None, write_loop.MUTATION_REFUSED_FENCE_UNREADABLE),
    ],
)
def test_platform_fence_classifies_like_the_server(
    monkeypatch, tmp_path, contents, expected,
):
    fence = _platform_fence_module()
    path = tmp_path / "drawing-mutations"
    if contents is not None:
        path.write_text(contents, encoding="utf-8")
    monkeypatch.setenv("LEAF_DRAWING_MUTATIONS_FENCE_FILE", str(path))
    # The import lane never reads the authored lane's flag.
    monkeypatch.setenv("LEAF_DRAWING_MUTATIONS_ENABLED", "0")

    assert fence._fence_refusal() == expected
    assert fence._fence_refusal() == write_loop.fence_refusal()
    assert fence._fence_open() is (expected is None)


def test_platform_guard_names_a_missing_flock_and_ignores_the_env_drain(
    monkeypatch, tmp_path,
):
    fence = _platform_fence_module()
    monkeypatch.setenv("LEAF_DRAWING_MUTATIONS_ENABLED", "0")
    monkeypatch.delenv("LEAF_DRAWING_MUTATIONS_FENCE_FILE", raising=False)
    with fence.drawing_mutation_refusal_guard() as refusal:
        assert refusal is None
    with fence.drawing_mutation_commit_guard() as admitted:
        assert admitted is True

    path = tmp_path / "drawing-mutations"
    path.write_text("1\n", encoding="utf-8")
    monkeypatch.setenv("LEAF_DRAWING_MUTATIONS_FENCE_FILE", str(path))
    monkeypatch.setitem(sys.modules, "fcntl", None)
    with fence.drawing_mutation_refusal_guard() as refusal:
        assert refusal == fence.FENCE_REFUSED_LOCK_UNAVAILABLE
    with fence.drawing_mutation_commit_guard() as admitted:
        assert admitted is False


def test_shared_fence_blocks_mock_write_at_commit(monkeypatch, tmp_path):
    import store

    backend = store.InMemoryBackend()
    tenant, drawing = "tenant-a", "drawing-a"
    payload = json.dumps({"layers": [], "polylines": []}).encode()
    backend.put(store.drawing_version_key(tenant, drawing, 1), payload)
    backend.put(
        store.manifest_key(tenant, drawing),
        json.dumps({
            "schema": 1,
            "tenant_id": tenant,
            "drawing_id": drawing,
            "head": 1,
            "latest": 1,
            "versions": [{
                "v": 1, "parent": None, "created": "now",
                "bytes": len(payload), "sha256": "source",
                "workitem_id": None, "tool": None, "note": None,
            }],
            "checkout": None,
        }).encode(),
    )
    fence = tmp_path / "drawing-mutations"
    fence.write_text("0\n", encoding="utf-8")
    monkeypatch.setenv("LEAF_DRAWING_MUTATIONS_ENABLED", "1")
    monkeypatch.setenv("LEAF_DRAWING_MUTATIONS_FENCE_FILE", str(fence))

    env, status = write_loop.run_write_mock(
        {"name": "writer", "version": "1.0.0"},
        {"drawing_id": drawing},
        tenant,
        backend=backend,
        t0=0.0,
        run_tool_dynamic_fn=lambda *_args, **_kwargs: {
            "ok": True,
            "result": {"mutations": {"added": [], "removed": []}},
        },
    )

    assert status == 503
    assert env["error"]["retryable"] is True
    assert store.load_manifest(backend, tenant, drawing)["latest"] == 1


def test_shared_fence_blocks_extraction_commit_without_marker_write(
    monkeypatch, tmp_path
):
    from contextlib import contextmanager

    import dxf_intake
    import store

    backend = store.InMemoryBackend()
    tenant, drawing = "tenant-a", "drawing-a"
    marker = guest_uploads.new_marker(
        filename="drawing.dxf",
        data=b"DXF",
        tenant_kind="account",
        source_ext=".dxf",
    )
    guest_uploads.write_marker(backend, tenant, drawing, marker)
    before = {key: backend.get(key) for key in backend.keys()}

    uploads = tmp_path / "uploads"
    monkeypatch.setenv("LEAF_UPLOADS_DIR", str(uploads))
    staged = guest_uploads.staged_path(tenant, drawing, ".dxf")
    staged.parent.mkdir(parents=True, exist_ok=True)
    staged.write_bytes(b"DXF")
    monkeypatch.setattr(
        write_loop, "upload_backend_for_tenant", lambda _tenant: backend
    )
    monkeypatch.setattr(guest_uploads, "upload_store_mode", lambda: "legacy")
    monkeypatch.setattr(write_loop, "fence_refusal", lambda: None)
    monkeypatch.setattr(
        dxf_extract_child,
        "parse_file",
        lambda *_args, **_kwargs: {"layers": [], "polylines": []},
    )

    @contextmanager
    def drained_commit():
        yield write_loop.MUTATION_REFUSED_FENCE_CLOSED

    # Extraction is the UPLOAD lane, so it holds the TYPED upload guard.
    # Patching the authored guard, or the boolean projection, would leave
    # extraction running and the test vacuous.
    monkeypatch.setattr(
        write_loop, "upload_mutation_refusal_guard", drained_commit
    )

    guest_uploads.run_extraction(tenant, drawing, ".dxf")

    assert {key: backend.get(key) for key in backend.keys()} == before
    assert guest_uploads.read_marker(backend, tenant, drawing) == marker


@pytest.mark.skipif(os.name != "posix", reason="fcntl is a Linux deployment contract")
def test_exclusive_fence_transition_waits_for_shared_commit(monkeypatch, tmp_path):
    import fcntl
    import threading

    fence = tmp_path / "drawing-mutations"
    fence.write_text("1\n", encoding="utf-8")
    monkeypatch.setenv("LEAF_DRAWING_MUTATIONS_ENABLED", "1")
    monkeypatch.setenv("LEAF_DRAWING_MUTATIONS_FENCE_FILE", str(fence))
    commit_entered = threading.Event()
    release_commit = threading.Event()
    exclusive_acquired = threading.Event()

    def commit():
        with write_loop.drawing_mutation_commit_guard() as enabled:
            assert enabled
            commit_entered.set()
            assert release_commit.wait(5)

    def drain():
        assert commit_entered.wait(5)
        with open(f"{fence}.lock", "a+b") as lock_file:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            exclusive_acquired.set()
            temp = fence.with_suffix(".tmp")
            with open(temp, "w", encoding="utf-8") as output:
                output.write("0\n")
                output.flush()
                os.fsync(output.fileno())
            os.replace(temp, fence)
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)

    commit_thread = threading.Thread(target=commit)
    drain_thread = threading.Thread(target=drain)
    commit_thread.start()
    drain_thread.start()
    assert commit_entered.wait(5)
    assert not exclusive_acquired.wait(0.1)
    release_commit.set()
    commit_thread.join(5)
    drain_thread.join(5)
    assert exclusive_acquired.is_set()
    assert not write_loop.drawing_mutations_enabled()


def test_scratch_cleanup_failure_logs_only_key_digest(caplog):
    raw_key = "t/tenant-secret/in/private-file.dwg"

    class _Da:
        @staticmethod
        def delete_scratch_object(_key):
            raise OSError("cleanup unavailable")

    with caplog.at_level("WARNING", logger=write_loop.LOGGER.name):
        write_loop._cleanup_scratch_objects(_Da(), [raw_key])

    assert "APS scratch cleanup failed" in caplog.text
    assert raw_key not in caplog.text
    assert len(caplog.records[0].scratch_key_sha256) == 64
    assert caplog.records[0].error_type == "OSError"


def test_missing_scratch_delete_api_is_observable_without_key(caplog):
    raw_key = "t/tenant-secret/in/private-file.dwg"

    with caplog.at_level("WARNING", logger=write_loop.LOGGER.name):
        write_loop._cleanup_scratch_objects(object(), [raw_key])

    assert "APS scratch cleanup unavailable" in caplog.text
    assert raw_key not in caplog.text
    assert caplog.records[0].error_type == "DeleteMethodUnavailable"


@pytest.fixture()
def client(monkeypatch, tmp_path):
    monkeypatch.setenv("LEAF_GUEST_STORE_DIR", str(tmp_path / "guest"))
    monkeypatch.setenv("LEAF_UPLOADS_DIR", str(tmp_path / "uploads"))
    monkeypatch.setenv("LEAF_STORE_DIR", str(tmp_path / "store"))
    monkeypatch.setenv("LEAF_DRAWING_STORE", "legacy")
    monkeypatch.setenv("LEAF_UPLOAD_STORE", "legacy")
    monkeypatch.setenv("LEAF_BLOB_STORE", "filesystem")
    monkeypatch.setenv("APS_LIVE", "0")
    monkeypatch.setenv("LEAF_DRAWING_MUTATIONS_ENABLED", "1")
    monkeypatch.delenv("LEAF_DRAWING_MUTATIONS_FENCE_FILE", raising=False)
    monkeypatch.delenv("LEAF_AUTH_LIVE", raising=False)
    guest_uploads._reset_rate_state()
    return TestClient(app_module.app)


def _in_memory_backend():
    import store
    return store.InMemoryBackend()


def test_ensure_demo_drawing_guest_guard_raises_and_writes_nothing():
    backend = _in_memory_backend()
    with pytest.raises(KeyError):
        write_loop.ensure_demo_drawing(backend, "guest-abc123", "u-deadbeef")
    assert backend.keys() == []  # not one byte was bootstrapped


def test_ensure_demo_drawing_marker_guard_raises():
    backend = _in_memory_backend()
    backend.put(write_loop.upload_marker_key("acme-solar", "u-cafe"),
                b'{"status": "extracting"}')
    with pytest.raises(ValueError) as exc:
        write_loop.ensure_demo_drawing(backend, "acme-solar", "u-cafe")
    assert "upload-status" in str(exc.value)
    # the marker is the ONLY key; no manifest / no demo v1 appeared
    assert all("manifest" not in k and "/v/" not in k for k in backend.keys())


def test_ensure_demo_drawing_postgres_upload_row_guard_raises(monkeypatch):
    import store

    backend = _in_memory_backend()
    monkeypatch.setattr(store, "authority_mode", lambda: "postgres")
    monkeypatch.setattr(
        store, "load_manifest",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(KeyError("missing")),
    )
    monkeypatch.setattr(guest_uploads, "upload_store_mode", lambda: "postgres")
    monkeypatch.setattr(
        guest_uploads, "read_marker",
        lambda *_args, **_kwargs: {"status": "extracting"},
    )

    with pytest.raises(ValueError) as exc:
        write_loop.ensure_demo_drawing(backend, "acme-solar", "u-cafe")

    assert "upload-status" in str(exc.value)
    assert backend.keys() == []


def test_postgres_upload_intake_read_rejects_cache_without_matching_proof(
        monkeypatch):
    import store

    backend = _in_memory_backend()
    tenant, drawing = "acme-solar", "source-drawing"
    cache_key = write_loop.intake_cache_key(tenant, drawing, 1)
    source_key = store.drawing_version_key(tenant, drawing, 1)
    source_bytes = b"AC1032\x00SOURCE-DWG"
    backend.put(source_key, source_bytes)
    backend.put(cache_key, b'{"layers":["wrong"],"polylines":[]}')
    monkeypatch.setattr(store, "authority_mode", lambda: "postgres")
    monkeypatch.setattr(
        store, "resolve_version",
        lambda *_args, **_kwargs: (
            1, store.drawing_version_key(tenant, drawing, 1)),
    )
    monkeypatch.setattr(guest_uploads, "upload_store_mode", lambda: "postgres")
    monkeypatch.setattr(
        guest_uploads, "read_marker",
        lambda *_args, **_kwargs: {
            "status": "ready",
                "extracted_version": 1,
                "intake_ref": cache_key,
                "content_sha256": hashlib.sha256(source_bytes).hexdigest(),
                "intake_sha256": "0" * 64,
        },
    )

    with pytest.raises(ValueError, match="does not match its source proof"):
        write_loop.read_intake(backend, tenant, drawing, 1)


def test_guest_unknown_drawing_404_no_bootstrap(client, tmp_path):
    r = client.get("/api/drawings/some-drawing/intake",
                   headers={"X-Tenant-Id": "guest-abc123"})
    assert r.status_code == 404
    # and the guest store stayed empty on disk
    guest_root = Path(write_loop.guest_store_dir())
    assert not (guest_root / "tenants" / "guest-abc123").exists()


def test_pending_upload_intake_404_with_honest_message(client, monkeypatch):
    # Suppress extraction entirely: the marker stays "extracting".
    monkeypatch.setattr(guest_uploads, "start_extraction_thread",
                        lambda *a, **k: None)
    dxf = b"0\nSECTION\n2\nENTITIES\n0\nENDSEC\n0\nEOF\n"
    r = client.post("/api/drawings/upload",
                    files={"file": ("f.dxf", io.BytesIO(dxf))})
    assert r.status_code == 202
    tenant, did = r.json()["tenant_id"], r.json()["drawing_id"]

    i = client.get(f"/api/drawings/{did}/intake", headers={"X-Tenant-Id": tenant})
    assert i.status_code == 404

    s = client.get(f"/api/drawings/{did}/upload-status",
                   headers={"X-Tenant-Id": tenant})
    assert s.status_code == 200
    assert s.json()["status"] == "extracting"


def test_pending_upload_versions_and_checkout_fail_closed(client, monkeypatch):
    monkeypatch.setattr(guest_uploads, "start_extraction_thread",
                        lambda *a, **k: None)
    dxf = b"0\nSECTION\n2\nENTITIES\n0\nENDSEC\n0\nEOF\n"
    r = client.post("/api/drawings/upload",
                    files={"file": ("f.dxf", io.BytesIO(dxf))})
    tenant, did = r.json()["tenant_id"], r.json()["drawing_id"]
    assert client.get(f"/api/drawings/{did}/versions",
                      headers={"X-Tenant-Id": tenant}).status_code == 404
    assert client.post(f"/api/drawings/{did}/checkout",
                       headers={"X-Tenant-Id": tenant}).status_code == 404


def test_account_demo_bootstrap_regression_byte_identical(client, tmp_path):
    """Ordinary tenants retain exact demo bytes; unlisted IDs stay missing."""
    r = client.get("/api/drawings/demo/intake",
                   headers={"X-Tenant-Id": "acme-regression"})
    assert r.status_code == 200
    assert r.json()["intake"] == ROOFTOP
    before = {p.relative_to(tmp_path): p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    r2 = client.get("/api/drawings/any-fresh-id/intake",
                    headers={"X-Tenant-Id": "acme-regression"})
    assert r2.status_code == 404
    assert r2.json()["error"]["error_code"] == "BAD_PARAMS"
    assert {p.relative_to(tmp_path): p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()} == before


def test_guest_cannot_reach_demo_bootstrap_even_for_wellknown_id(client):
    r = client.get("/api/drawings/demo/intake",
                   headers={"X-Tenant-Id": "guest-abc123"})
    assert r.status_code == 404


def test_live_write_refuses_non_dwg_uploaded_source():
    """Round-3 MAJOR: a live write signs the v1 blob as HostDwg — for a DXF
    upload that blob is the extracted intake, so the write path must refuse
    honestly instead of handing APS a mislabeled file."""
    import store

    class _NeverCalledDa:
        def __getattr__(self, name):  # any DA use would mean the guard failed
            raise AssertionError(f"da.{name} must not be reached")

    backend = store.InMemoryBackend()
    backend.put(store.manifest_key("acme-solar", "u-dxf1"),
                json.dumps({"schema": 1, "tenant_id": "acme-solar",
                            "drawing_id": "u-dxf1", "head": 1, "latest": 1,
                            "versions": [], "checkout": None}).encode())
    backend.put(write_loop.upload_marker_key("acme-solar", "u-dxf1"),
                json.dumps({"status": "ready", "source_ext": ".dxf"}).encode())
    import time
    env, status = write_loop.run_write_live(
        {"name": "delete-marked-panel"}, {"drawing_id": "u-dxf1"},
        "acme-solar", backend=backend, da=_NeverCalledDa(), t0=time.perf_counter())
    assert status == 400
    assert "DWG source" in env["error"]["message"]


def test_live_write_refuses_unreadable_legacy_upload_marker():
    import store
    import time

    class _NeverCalledDa:
        def __getattr__(self, name):
            raise AssertionError(f"da.{name} must not be reached")

    backend = store.InMemoryBackend()
    backend.put(
        store.manifest_key("acme-solar", "u-corrupt1"),
        json.dumps({
            "schema": 1, "tenant_id": "acme-solar",
            "drawing_id": "u-corrupt1", "head": 1, "latest": 1,
            "versions": [], "checkout": None,
        }).encode(),
    )
    backend.put(
        write_loop.upload_marker_key("acme-solar", "u-corrupt1"),
        b"{not-json",
    )

    env, status = write_loop.run_write_live(
        {"name": "delete-marked-panel"}, {"drawing_id": "u-corrupt1"},
        "acme-solar", backend=backend, da=_NeverCalledDa(),
        t0=time.perf_counter(),
    )

    assert status == 400
    assert "unknown format" in env["error"]["message"]


def test_storage_cutover_gate_blocks_authored_app_drawing_mutations(client, monkeypatch):
    monkeypatch.setenv("LEAF_DRAWING_MUTATIONS_ENABLED", "0")
    headers = {"X-Tenant-Id": "account-a"}
    assert client.post("/api/drawings/any/undo", headers=headers).status_code == 503
    assert client.post("/api/drawings/any/redo", headers=headers).status_code == 503
    assert client.post(
        "/api/drawings/any/checkout", headers=headers, json={}
    ).status_code == 503
    assert client.delete(
        "/api/drawings/any/checkout", headers=headers
    ).status_code == 503

    platform_api = (
        Path(__file__).resolve().parents[2] / "platform" / "api.py"
    ).read_text(encoding="utf-8")
    platform_fence = (
        Path(__file__).resolve().parents[2] / "platform" / "mutation_fence.py"
    ).read_text(encoding="utf-8")
    assert 'os.environ.get("LEAF_UPLOAD_IMPORT_MUTATIONS_ENABLED", "0")' in platform_api
    # The import lane holds the TYPED fence guard, so its 503 names the fence
    # state from the guard's own read. The boolean form could only say "no".
    assert "with drawing_mutation_refusal_guard() as refusal" in platform_api
    assert 'os.environ.get("LEAF_DRAWING_MUTATIONS_FENCE_FILE", "")' in platform_fence
    # The import lane keeps its OWN env flag; folding the authored-lane drain
    # into the platform fence would block canonical import on an unrelated
    # cutover. Pinned so a future edit cannot quietly re-couple the two lanes.
    # Matches the CALL, not the word, so the docstring may still explain why.
    assert 'os.environ.get("LEAF_DRAWING_MUTATIONS_ENABLED"' not in platform_fence


@pytest.mark.parametrize(
    "method, path, surface",
    [
        ("post", "/api/drawings/any/undo", "drawings.undo"),
        ("post", "/api/drawings/any/redo", "drawings.redo"),
        ("post", "/api/drawings/any/checkout", "drawings.acquire_checkout"),
        ("delete", "/api/drawings/any/checkout", "drawings.release_checkout"),
        ("post", "/api/drawings/any/versions/1/restore",
         "drawings.restore_version"),
    ],
)
def test_authored_app_refusal_names_the_env_drain(
    client, monkeypatch, caplog, method, path, surface,
):
    """The measured staging shape (2026-09-10): LEAF_DRAWING_MUTATIONS_ENABLED=0
    refused, and each of these routes blamed a storage cutover and logged
    nothing. Status, error code and retryability are unchanged."""
    from routers import drawings as drawings_router

    monkeypatch.delenv("LEAF_DRAWING_MUTATIONS_FENCE_FILE", raising=False)
    monkeypatch.setenv("LEAF_DRAWING_MUTATIONS_ENABLED", "0")
    kwargs = {"json": {}} if path.endswith("/checkout") and method == "post" else {}

    with caplog.at_level(logging.WARNING, logger=drawings_router.LOGGER.name):
        response = getattr(client, method)(
            path, headers={"X-Tenant-Id": "account-secret-a"}, **kwargs)

    reason = write_loop.MUTATION_REFUSED_ENV_DISABLED
    assert response.status_code == 503
    error = response.json()["error"]
    assert error["error_code"] == "INTERNAL"
    assert error["retryable"] is True
    assert error["reason_code"] == reason
    assert error["message"] == write_loop.mutation_refusal_message(reason)
    assert "storage cutover" not in error["message"]
    lines = _refusal_lines(caplog)
    assert lines == [f"drawing_mutation_refused reason={reason} surface={surface}"]
    assert "account-secret-a" not in lines[0]


def test_checkout_commit_refusal_names_the_state_its_guard_read(
    client, monkeypatch, caplog,
):
    """A drain that starts after the route's gate is refused by the commit
    guard, which reports what IT read, not a re-read."""
    from contextlib import contextmanager

    from routers import drawings as drawings_router

    monkeypatch.delenv("LEAF_DRAWING_MUTATIONS_FENCE_FILE", raising=False)
    monkeypatch.setenv("LEAF_DRAWING_MUTATIONS_ENABLED", "1")
    headers = {"X-Tenant-Id": "account-commit-a"}
    # Bootstrap while open, so only the checkout's own commit guard is shut.
    assert client.get("/api/drawings/demo/intake", headers=headers).status_code == 200
    reason = write_loop.MUTATION_REFUSED_FENCE_UNREADABLE

    @contextmanager
    def unreadable_at_commit():
        yield reason

    monkeypatch.setattr(
        write_loop, "drawing_mutation_refusal_guard", unreadable_at_commit)
    with caplog.at_level(logging.WARNING, logger=drawings_router.LOGGER.name):
        response = client.post(
            "/api/drawings/demo/checkout", headers=headers, json={})

    assert response.status_code == 503
    assert response.json()["error"]["reason_code"] == reason
    assert _refusal_lines(caplog) == [
        f"drawing_mutation_refused reason={reason} "
        "surface=drawings.acquire_checkout.commit"]


def test_upload_refusal_names_the_fence_never_the_authored_drain(
    client, monkeypatch, caplog,
):
    from routers import uploads as uploads_router

    monkeypatch.setenv("LEAF_DRAWING_MUTATIONS_ENABLED", "0")
    monkeypatch.setenv("LEAF_UPLOAD_IMPORT_MUTATIONS_ENABLED", "1")
    monkeypatch.delenv("LEAF_DRAWING_MUTATIONS_FENCE_FILE", raising=False)
    reason = write_loop.MUTATION_REFUSED_FENCE_CLOSED
    monkeypatch.setattr(write_loop, "fence_refusal", lambda: reason)
    dxf = b"0\nSECTION\n2\nENTITIES\n0\nENDSEC\n0\nEOF\n"

    with caplog.at_level(logging.WARNING, logger=uploads_router.LOGGER.name):
        response = client.post(
            "/api/drawings/upload",
            headers={"X-Tenant-Id": "account-secret-a"},
            files={"file": ("f.dxf", io.BytesIO(dxf))},
        )

    assert response.status_code == 503
    error = response.json()["error"]
    assert error["error_code"] == "INTERNAL"
    assert error["retryable"] is True
    assert error["reason_code"] == reason
    assert "LEAF_DRAWING_MUTATIONS_ENABLED" not in error["message"]
    lines = _refusal_lines(caplog)
    assert lines == [
        f"drawing_mutation_refused reason={reason} surface=uploads.upload_drawing"]
    assert "account-secret-a" not in lines[0]


@pytest.mark.parametrize(
    "reason", [write_loop.MUTATION_REFUSED_FENCE_CLOSED, None])
def test_checkpoint_restore_refusal_names_its_precondition(
    monkeypatch, caplog, reason,
):
    """A restore refused at its commit guard reports the guard's reason; one
    that carries none is attributed as unattributed, never guessed."""
    from routers import checkpoints as checkpoints_router

    monkeypatch.setattr(checkpoints_router, "_require_owned_session",
                        lambda *_a, **_k: {"drawing_id": "drawing-secret-a"})
    monkeypatch.setattr(
        checkpoints_router.checkpoints, "get_checkpoint",
        lambda *_a: {"checkpoint_id": "cp-1", "drawing_id": "drawing-secret-a",
                     "drawing_version": 1})
    monkeypatch.setattr(checkpoints_router, "store_authority_mode", lambda: "legacy")
    monkeypatch.setattr(
        checkpoints_router.session_store, "try_begin_turn", lambda *_a: True)
    monkeypatch.setattr(
        checkpoints_router.session_store, "end_turn", lambda *_a: None)
    monkeypatch.setattr(
        checkpoints_router.turn_runner, "drain_session_followups",
        lambda *_a: None)

    def refused(*_args, **_kwargs):
        raise checkpoints_router.drawings.RestoreMutationsDisabled(reason)

    monkeypatch.setattr(
        checkpoints_router.drawings, "restore_drawing_version", refused)

    with caplog.at_level(logging.WARNING, logger=checkpoints_router.LOGGER.name):
        response = checkpoints_router.restore_checkpoint(
            "session-a", "cp-1", tenant="account-secret-a")

    attributed = reason or write_loop.MUTATION_REFUSED_UNATTRIBUTED
    assert response.status_code == 503
    error = json.loads(response.body)["error"]
    assert error["error_code"] == "INTERNAL"
    assert error["retryable"] is True
    assert error["reason_code"] == attributed
    assert error["message"] == write_loop.mutation_refusal_message(attributed)
    lines = _refusal_lines(caplog)
    assert lines == [
        f"drawing_mutation_refused reason={attributed} "
        "surface=checkpoints.restore_checkpoint"]
    assert "account-secret-a" not in lines[0]
    assert "drawing-secret-a" not in lines[0]


def test_purge_extraction_race_cannot_resurrect(client, monkeypatch, tmp_path):
    """Round-3 MAJOR: an extraction that finishes AFTER the purge deleted its
    drawing must not resurrect anything — the marker re-check under the shared
    store lock aborts the ingest, and the deletion receipt stays true."""
    import time
    import guest_uploads as gu
    monkeypatch.setattr(gu, "start_extraction_thread", lambda *a, **k: None)
    monkeypatch.setenv("LEAF_GUEST_RETENTION_HOURS", "0.00002")
    import io
    dxf = b"0\nSECTION\n2\nENTITIES\n0\nLWPOLYLINE\n5\nAB\n8\nL1\n70\n1\n" \
          b"10\n1.0\n20\n2.0\n10\n3.0\n20\n4.0\n0\nENDSEC\n0\nEOF\n"
    r = client.post("/api/drawings/upload",
                    files={"file": ("f.dxf", io.BytesIO(dxf))})
    tenant, did = r.json()["tenant_id"], r.json()["drawing_id"]
    time.sleep(0.2)
    assert gu.purge_expired()["count"] == 1  # deleted + receipted while "extracting"

    gu.run_extraction(tenant, did, ".dxf")  # the slow extraction lands NOW

    guest_root = Path(write_loop.guest_store_dir())
    assert not (guest_root / "tenants" / tenant).exists(), \
        "nothing may be recreated after the deletion receipt"
    assert client.get(f"/api/drawings/{did}/upload-status",
                      headers={"X-Tenant-Id": tenant}).status_code == 404
    assert client.get(f"/api/drawings/{did}/intake",
                      headers={"X-Tenant-Id": tenant}).status_code == 404


def test_live_write_dwg_marker_without_source_ext_uses_filename():
    """Round-4 MINOR (compat): markers persisted before source_ext existed
    must not brick live writes — the guard falls back to the recorded
    filename's extension. A .dwg filename passes the guard; a .dxf filename
    is still refused."""
    import store
    import time

    def _marker_backend(filename):
        backend = store.InMemoryBackend()
        backend.put(store.manifest_key("acme-solar", "u-old1"),
                    json.dumps({"schema": 1, "tenant_id": "acme-solar",
                                "drawing_id": "u-old1", "head": 1, "latest": 1,
                                "versions": [], "checkout": None}).encode())
        backend.put(write_loop.upload_marker_key("acme-solar", "u-old1"),
                    json.dumps({"status": "ready", "filename": filename}).encode())
        return backend

    class _NeverCalledDa:
        def __getattr__(self, name):
            raise AssertionError(f"da.{name} must not be reached")

    # .dxf filename, no source_ext: refused at the guard, DA never touched.
    env, status = write_loop.run_write_live(
        {"name": "delete-marked-panel"}, {"drawing_id": "u-old1"},
        "acme-solar", backend=_marker_backend("roof plan.dxf"),
        da=_NeverCalledDa(), t0=time.perf_counter())
    assert status == 400
    assert "DWG source" in env["error"]["message"]

    # .dwg filename, no source_ext: PASSES the guard (the next failure, if
    # any, is version resolution — not the DWG-source refusal).
    class _SentinelDa:
        def signed_download_url(self, key):
            raise RuntimeError("guard-passed-reached-DA")

    env, status = write_loop.run_write_live(
        {"name": "delete-marked-panel"}, {"drawing_id": "u-old1"},
        "acme-solar", backend=_marker_backend("roof plan.dwg"),
        da=_SentinelDa(), t0=time.perf_counter())
    assert not (status == 400 and "DWG source" in (env.get("error") or {}).get("message", ""))


def test_live_write_stages_filesystem_blob_in_broker_owned_aps_scratch():
    """An EFS-backed DWG is copied to APS scratch before its URL is signed."""
    import store
    import time

    backend = store.InMemoryBackend()
    tenant, drawing = "acme-solar", "u-live1"
    raw = b"AC1032" + b"\x00" * 64
    vkey = store.drawing_version_key(tenant, drawing, 1)
    backend.put(vkey, raw)
    backend.put(
        store.manifest_key(tenant, drawing),
        json.dumps({
            "schema": 1,
            "tenant_id": tenant,
            "drawing_id": drawing,
            "head": 1,
            "latest": 1,
            "versions": [{
                "v": 1, "parent": None, "created": "2026-07-24T00:00:00Z",
                "bytes": len(raw), "sha256": "source", "workitem_id": None,
                "tool": None, "note": "upload",
            }],
            "checkout": None,
        }).encode(),
    )
    backend.put(
        write_loop.upload_marker_key(tenant, drawing),
        json.dumps({"status": "ready", "source_ext": ".dwg"}).encode(),
    )
    write_loop.publish_intake_cache(
        backend, tenant, drawing, 1, raw, _live_remove_fixture())

    class DA:
        def __init__(self):
            self.staged = {}
            self.deleted = []

        def ephemeral_input_key(self, name, tenant_id, ts):
            return f"t/{tenant_id}/in/{ts}_{name}"

        def upload_scratch_object(self, local_path, key):
            self.staged[key] = Path(local_path).read_bytes()

        def scratch_signed_download_url(self, key):
            assert self.staged[key] == raw or self.staged[key].startswith(
                b"LEAF_MUTATION_PLAN|1\n")
            return "https://aps.test/input"

        def scratch_signed_upload_url(self, key):
            assert key.startswith(f"t/{tenant}/out/")
            return "upload-key", "https://aps.test/output"

        def activity_qualified(self, name):
            return f"owner.{name}+prod"

        def submit_workitem(self, *_args, **_kwargs):
            return {"id": "wi-1", "status": "success"}

        def finalize_scratch_upload(self, object_key, upload_key):
            assert upload_key == "upload-key"

        def download_scratch_object(self, object_key):
            if object_key.endswith(".txt"):
                return b"LAYER|Updated\n"
            return raw + b"updated"

        def delete_scratch_object(self, object_key):
            self.deleted.append(object_key)

        def extract(self, local_path):
            raise AssertionError("live writes must not launch a second extraction")

        def _engine_seconds(self, status):
            return 1.0

    da = DA()
    env, status = write_loop.run_write_live(
        {"name": "delete-marked-panel"},
        {"drawing_id": drawing},
        tenant,
        backend=backend,
        da=da,
        t0=time.perf_counter(),
        run_tool_dynamic_fn=_live_remove_planner,
    )

    assert status == 200
    assert env["result"]["new_version"]["version"] == 2
    assert backend.get(store.drawing_version_key(tenant, drawing, 2)) == raw + b"updated"
    assert len(da.deleted) == 4
    assert all(key.startswith(f"t/{tenant}/") for key in da.deleted)


@pytest.mark.parametrize("fault, readable", [("proof", True), ("cache", False)])
def test_live_write_publication_failure_reports_committed_truth(fault, readable):
    """A post-commit cache/proof fault never invites a paid retry."""
    import store
    import time

    backend = store.InMemoryBackend()
    tenant, drawing = "publication-tenant", "publication-drawing"
    raw = b"AC1032" + b"\x00" * 32
    backend.put(store.drawing_version_key(tenant, drawing, 1), raw)
    backend.put(
        store.manifest_key(tenant, drawing),
        json.dumps({
            "schema": 1, "tenant_id": tenant, "drawing_id": drawing,
            "head": 1, "latest": 1,
            "versions": [{
                "v": 1, "parent": None, "created": "now",
                "bytes": len(raw), "sha256": "source",
                "workitem_id": None, "tool": None, "note": "upload",
            }],
            "checkout": None,
        }).encode(),
    )
    backend.put(
        write_loop.upload_marker_key(tenant, drawing),
        json.dumps({"status": "ready", "source_ext": ".dwg"}).encode(),
    )
    write_loop.publish_intake_cache(
        backend, tenant, drawing, 1, raw, _live_remove_fixture())

    original_publish = backend.put_if_absent_or_verify
    cache_key = write_loop.intake_cache_key(tenant, drawing, 2)
    proof_key = write_loop.intake_cache_proof_key(tenant, drawing, 2)

    def fail_selected_publication(key, data):
        if (fault == "cache" and key == cache_key) or (
            fault == "proof" and key == proof_key
        ):
            raise OSError(f"simulated {fault} publication failure")
        return original_publish(key, data)

    backend.put_if_absent_or_verify = fail_selected_publication

    class DA:
        submissions = 0

        def upload_scratch_object(self, *_args): pass
        def scratch_signed_download_url(self, _key): return "https://aps.test/input"
        def scratch_signed_upload_url(self, _key): return "upload", "https://aps.test/output"
        def activity_qualified(self, name): return name
        def submit_workitem(self, *_args, **_kwargs):
            self.submissions += 1
            return {"id": "wi-publication", "status": "success"}
        def finalize_scratch_upload(self, *_args): pass
        def download_scratch_object(self, key):
            return b"LAYER|Updated\n" if key.endswith(".txt") else raw + b"-updated"
        def delete_scratch_object(self, _key): pass
        def extract(self, _path):
            raise AssertionError("live writes must not launch a second extraction")
        def _engine_seconds(self, _status): return 1.0

    da = DA()
    env, status = write_loop.run_write_live(
        {"name": "write"}, {"drawing_id": drawing}, tenant,
        backend=backend, da=da, t0=time.perf_counter(),
        run_tool_dynamic_fn=_live_remove_planner,
    )

    assert status == 200 and env["ok"] is True
    assert env["result"]["new_version"] == {
        "drawing_id": drawing, "version": 2, "parent": 1,
    }
    assert env["result"]["new_version_readable"] is readable
    assert da.submissions == 1
    manifest = store.load_manifest(backend, tenant, drawing)
    assert manifest["head"] == 2 and manifest["latest"] == 2
    if readable:
        assert write_loop.read_intake(backend, tenant, drawing, 2)[0] == 2
    else:
        with pytest.raises(ValueError, match="no intake cache"):
            write_loop.read_intake(backend, tenant, drawing, 2)


def test_live_write_scratch_keys_are_unique_within_one_second(monkeypatch):
    """Concurrent tenant writes cannot share APS input or output objects."""
    import store
    import time

    monkeypatch.setattr(write_loop.time, "time", lambda: 1_800_000_000)
    nonces = iter(("nonce-a", "nonce-b"))
    monkeypatch.setattr(
        write_loop.secrets, "token_hex", lambda _size: next(nonces),
    )

    def run(tenant):
        backend = store.InMemoryBackend()
        drawing = "demo"
        raw = b"AC1032" + (tenant + "-dwg").encode()
        backend.put(store.drawing_version_key(tenant, drawing, 1), raw)
        backend.put(
            store.manifest_key(tenant, drawing),
            json.dumps({
                "schema": 1, "tenant_id": tenant, "drawing_id": drawing,
                "head": 1, "latest": 1,
                "versions": [{
                    "v": 1, "parent": None, "created": "now",
                    "bytes": len(raw), "sha256": "source",
                    "workitem_id": None, "tool": None, "note": None,
                }],
                "checkout": None,
            }).encode(),
        )
        write_loop.publish_intake_cache(
            backend, tenant, drawing, 1, raw, _live_remove_fixture())

        class DA:
            def __init__(self):
                self.inputs = []
                self.outputs = []

            def upload_object(self, path, key):
                self.inputs.append(key)

            def signed_download_url(self, key):
                return "https://aps.test/input"

            def signed_upload_url(self, key):
                self.outputs.append(key)
                return "upload", "https://aps.test/output"

            def activity_qualified(self, name):
                return name

            def submit_workitem(self, *args, **kwargs):
                return {"id": tenant, "status": "success"}

            def finalize_upload(self, *args):
                pass

            def download_object(self, key):
                if key.endswith(".txt"):
                    return b"LAYER|Updated\n"
                return raw + b"-out"

            def extract(self, path):
                raise AssertionError("live writes must not launch a second extraction")

            def _engine_seconds(self, status):
                return 0

        da = DA()
        env, status = write_loop.run_write_live(
            {"name": "write"}, {"drawing_id": drawing}, tenant,
            backend=backend, da=da, t0=time.perf_counter(),
            run_tool_dynamic_fn=_live_remove_planner,
        )
        assert status == 200, env
        return da.inputs[0], da.outputs[0]

    first = run("tenant-a")
    second = run("tenant-b")
    assert first != second
    assert first[0].startswith("t/tenant-a/in/")
    assert first[1].startswith("t/tenant-a/out/")
    assert second[0].startswith("t/tenant-b/in/")
    assert second[1].startswith("t/tenant-b/out/")


def test_purge_landing_mid_extraction_cannot_resurrect(client, monkeypatch):
    """Round-4 MINOR: the round-3 race test only proved the ENTRY check
    (purge fully before extraction). This one interleaves the purge INSIDE
    extraction — after the initial marker read, before ingest — so it
    exercises the locked re-check itself: the ingest tail must see the
    vanished marker and abort, leaving the deletion receipt true."""
    import time
    import guest_uploads as gu
    import dxf_intake

    monkeypatch.setattr(gu, "start_extraction_thread", lambda *a, **k: None)
    monkeypatch.setenv("LEAF_GUEST_RETENTION_HOURS", "0.00002")
    dxf = b"0\nSECTION\n2\nENTITIES\n0\nLWPOLYLINE\n5\nAB\n8\nL1\n70\n1\n" \
          b"10\n1.0\n20\n2.0\n10\n3.0\n20\n4.0\n0\nENDSEC\n0\nEOF\n"
    r = client.post("/api/drawings/upload",
                    files={"file": ("f.dxf", io.BytesIO(dxf))})
    tenant, did = r.json()["tenant_id"], r.json()["drawing_id"]
    time.sleep(0.2)  # let the retention window lapse

    receipts = {}
    real_parse = dxf_intake.parse_dxf_file

    def parse_then_purge(*args, **kwargs):
        intake = real_parse(*args, **kwargs)
        # The sweep lands NOW: extraction already passed its entry check and
        # holds real intake in hand — only the locked re-check can stop it.
        receipts["purge"] = gu.purge_expired()
        return intake

    monkeypatch.setattr(dxf_extract_child, "parse_file", parse_then_purge)
    gu.run_extraction(tenant, did, ".dxf")

    assert receipts["purge"]["count"] == 1  # deleted + receipted mid-flight
    guest_root = Path(write_loop.guest_store_dir())
    assert not (guest_root / "tenants" / tenant).exists(), \
        "nothing may be recreated after the deletion receipt"
    assert client.get(f"/api/drawings/{did}/upload-status",
                      headers={"X-Tenant-Id": tenant}).status_code == 404
    assert client.get(f"/api/drawings/{did}/intake",
                      headers={"X-Tenant-Id": tenant}).status_code == 404

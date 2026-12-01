"""Studio upload intake stays outside the application process and inside caps."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

import app as app_module  # noqa: F401 - establish the server's store import paths
import deps
import dwg_convert
import dxf_extract_child
import dxf_intake
import guest_uploads
import write_loop


ROOT = Path(__file__).resolve().parents[2]
FIXTURES = sorted((ROOT / "engine" / "corpus").glob("*.dxf")) + [
    ROOT / "web" / "public" / "sample.dxf",
    ROOT / "web" / "e2e" / "fixtures" / "block-fixture.dxf",
]
DXF = (b"0\nSECTION\n2\nENTITIES\n0\nLINE\n5\nAB\n8\nLines\n"
       b"10\n111.25\n20\n222.5\n11\n333.75\n21\n444\n0\nENDSEC\n0\nEOF\n")
NON_LINUX_REASON = "util-linux prlimit/setpriv are not available on this non-Linux host"
linux_cage = pytest.mark.skipif(sys.platform != "linux", reason=NON_LINUX_REASON)


@pytest.fixture(autouse=True)
def clean_knobs(monkeypatch):
    for name in ("LEAF_EXTRACT_PARSE_MEM_BYTES", "LEAF_EXTRACT_PARSE_TIMEOUT_S",
                 "LEAF_EXTRACT_INTAKE_MAX_BYTES", "LEAF_DWG_CONVERT_REQUIRE_CAGE"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def source(tmp_path):
    path = tmp_path / "input.dxf"
    path.write_bytes(DXF)
    return path


@pytest.fixture(scope="module")
def large_source(tmp_path_factory):
    path = tmp_path_factory.mktemp("large-dxf") / "lines.dxf"
    with path.open("w", encoding="ascii") as fh:
        fh.write("0\nSECTION\n2\nENTITIES\n")
        for i in range(300_000):
            fh.write(f"0\nLINE\n5\n{i + 1:X}\n8\nLines\n10\n0\n20\n0\n11\n1\n21\n1\n")
        fh.write("0\nENDSEC\n0\nEOF\n")
    return path


@pytest.fixture
def upload_store(monkeypatch, tmp_path):
    monkeypatch.setenv("LEAF_GUEST_STORE_DIR", str(tmp_path / "guest"))
    monkeypatch.setenv("LEAF_UPLOADS_DIR", str(tmp_path / "uploads"))
    monkeypatch.setenv("LEAF_STORE_DIR", str(tmp_path / "store"))
    monkeypatch.delenv("LEAF_AUTH_LIVE", raising=False)
    monkeypatch.setattr(deps, "APS_LIVE", False)
    monkeypatch.setattr(guest_uploads, "upload_store_mode", lambda: "legacy")


def _require_linux_tools():
    for tool in ("prlimit", "setpriv"):
        assert shutil.which(tool), f"Linux acceptance requires util-linux {tool}"


def _extract(data, ext, drawing):
    tenant = "guest-child-parser"
    backend = write_loop.upload_backend_for_tenant(tenant)
    marker = guest_uploads.new_marker(
        filename="site" + ext, data=data, tenant_kind="guest",
        source_ext=ext, extract_engine="local" if ext == ".dwg" else None)
    guest_uploads.write_marker(backend, tenant, drawing, marker)
    path = guest_uploads.staged_path(tenant, drawing, ext)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    guest_uploads.run_extraction(tenant, drawing, ext)
    return backend, guest_uploads.read_marker(backend, tenant, drawing)


@pytest.mark.parametrize("path", FIXTURES, ids=lambda p: p.name)
def test_child_intake_equals_the_existing_parser(path):
    assert path.is_file()
    expected = dxf_intake.parse_dxf_file(
        path, source_name="x", include_model_entity_counts=True)
    assert dxf_extract_child.parse_file(
        path, source_name="x", include_model_entity_counts=True) == expected


@pytest.mark.parametrize("ext", [".dxf", ".dwg"])
def test_upload_never_parses_in_the_parent(ext, source, upload_store, monkeypatch):
    expected = dxf_intake.parse_dxf_file(
        source, source_name="site" + ext, include_model_entity_counts=True)

    @contextmanager
    def converted(_path):
        copied = source.with_name("converted.dxf")
        shutil.copyfile(source, copied)
        yield copied

    def forbidden(*args, **kwargs):
        raise AssertionError("drawing parse ran in the application process")

    monkeypatch.setattr(dwg_convert, "converted_dxf", converted)
    monkeypatch.setattr(dxf_intake, "parse_dxf_file", forbidden)
    monkeypatch.setattr(dxf_intake, "parse_dxf_bytes", forbidden)
    backend, marker = _extract(DXF if ext == ".dxf" else b"AC1032stub", ext, "isolated")
    assert marker["status"] == "ready", marker
    key = write_loop.intake_cache_key("guest-child-parser", "isolated", 1)
    assert backend.get(key) == json.dumps(expected, separators=(",", ":")).encode("utf-8")


@linux_cage
def test_memory_cap_fails_upload_closed_and_default_cap_succeeds(
        large_source, upload_store, monkeypatch):
    _require_linux_tools()
    monkeypatch.setenv("LEAF_EXTRACT_PARSE_MEM_BYTES", "268435456")
    data = large_source.read_bytes()
    _, failed = _extract(data, ".dxf", "over-cap")
    assert failed["status"] == "failed", failed
    assert failed["error"]["error_code"] == "BAD_PARAMS", failed
    assert failed["error"]["retryable"] is False
    assert "too large to read" in failed["error"]["message"]
    assert "256 MiB" in failed["error"]["message"]
    monkeypatch.delenv("LEAF_EXTRACT_PARSE_MEM_BYTES")
    _, ready = _extract(data, ".dxf", "default-cap")
    assert ready["status"] == "ready", ready


@linux_cage
def test_timeout_kills_and_reaps_the_real_child(large_source, monkeypatch):
    _require_linux_tools()
    children = []
    real_popen = subprocess.Popen

    def capture(*args, **kwargs):
        proc = real_popen(*args, **kwargs)
        children.append((proc, Path(kwargs["cwd"])))
        return proc

    monkeypatch.setattr(dxf_extract_child.subprocess, "Popen", capture)
    monkeypatch.setenv("LEAF_EXTRACT_PARSE_TIMEOUT_S", "0.2")
    with pytest.raises(dxf_extract_child.ParseLimitError) as caught:
        dxf_extract_child.parse_file(large_source, source_name="large.dxf")
    assert caught.value.error_code == "TIMEOUT"
    assert caught.value.retryable is False
    assert len(children) == 1
    proc, scratch = children[0]
    assert proc.returncode is not None
    with pytest.raises(ProcessLookupError):
        os.kill(proc.pid, 0)
    assert not scratch.exists()


def test_binary_dxf_retains_the_exact_parser_error(source):
    source.write_bytes(b"AutoCAD Binary DXF\r\n\x1a\x00")
    with pytest.raises(dxf_intake.DxfParseError) as expected:
        dxf_intake.parse_dxf_file(source, source_name="binary.dxf")
    with pytest.raises(dxf_intake.DxfParseError) as caught:
        dxf_extract_child.parse_file(source, source_name="binary.dxf")
    assert str(caught.value) == str(expected.value)


def _fake_child(monkeypatch, *, returncode=0, payload=b"{}"):
    seen = {}

    class Child:
        def __init__(self, argv, **kwargs):
            self.returncode = returncode
            seen.update(argv=argv, kwargs=kwargs, scratch=Path(kwargs["cwd"]))
            if payload is not None:
                (seen["scratch"] / "intake.json").write_bytes(payload)

        def wait(self, timeout=None):
            seen["timeout"] = timeout
            return self.returncode

    monkeypatch.setattr(dxf_extract_child.subprocess, "Popen", Child)
    return seen


def test_launch_uses_isolation_absolute_input_and_exact_allowlisted_env(source, monkeypatch):
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "must-not-reach-child")
    seen = _fake_child(monkeypatch)
    monkeypatch.chdir(source.parent)
    source_name = "quoted ; $ source name.dxf"
    assert dxf_extract_child.parse_file(
        Path(source.name), source_name=source_name, include_model_entity_counts=True) == {}
    argv, kwargs = seen["argv"], seen["kwargs"]
    script = argv.index(str(Path(dxf_extract_child.__file__).resolve()))
    assert argv[script - 3:script] == [sys.executable, "-I", "-B"]
    assert argv[script + 1:] == [str(source), source_name, "1"]
    assert kwargs["env"] == dwg_convert.parser_child_env()
    assert kwargs["stdin"] == subprocess.DEVNULL
    assert kwargs["stdout"] == kwargs["stderr"] == subprocess.DEVNULL
    assert not kwargs.get("shell", False)
    assert "preexec_fn" not in kwargs
    assert seen["scratch"] != source.parent
    assert not seen["scratch"].exists()


@pytest.mark.parametrize("missing", ["prlimit", "setpriv"])
def test_required_missing_cage_refuses_before_spawn(source, monkeypatch, missing):
    monkeypatch.setenv("LEAF_DWG_CONVERT_REQUIRE_CAGE", "1")
    monkeypatch.setattr(dxf_extract_child.shutil, "which",
                        lambda tool: None if tool == missing else "/usr/bin/" + tool)

    def forbidden(*args, **kwargs):
        pytest.fail("required cage missing, child must never be spawned")

    monkeypatch.setattr(dxf_extract_child.subprocess, "Popen", forbidden)
    with pytest.raises(dxf_extract_child.ParseLimitError) as caught:
        dxf_extract_child.parse_file(source, source_name="x")
    assert caught.value.error_code == "INTERNAL"
    assert caught.value.retryable is False


def test_development_host_can_launch_without_cage(source, monkeypatch):
    monkeypatch.setattr(dxf_extract_child.shutil, "which", lambda _: None)
    seen = _fake_child(monkeypatch)
    assert dxf_extract_child.parse_file(source, source_name="x") == {}
    assert seen["argv"][:3] == [sys.executable, "-I", "-B"]


@linux_cage
@pytest.mark.parametrize("override", [None, "536870912"])
def test_linux_cage_argv_has_the_default_or_configured_cap(source, monkeypatch, override):
    _require_linux_tools()
    if override is not None:
        monkeypatch.setenv("LEAF_EXTRACT_PARSE_MEM_BYTES", override)
    seen = _fake_child(monkeypatch)
    dxf_extract_child.parse_file(source, source_name="x")
    assert seen["argv"][:12] == [
        "prlimit", "--as=" + (override or "1610612736"), "--cpu=301",
        "--core=0", "--nofile=64", "--fsize=134221824", "--", "setpriv",
        "--no-new-privs", "--inh-caps=-all", "--", sys.executable,
    ]
    assert not any(arg.startswith("--seccomp-filter") for arg in seen["argv"])


@pytest.mark.parametrize("value", ["typo", "-1", "0", "nan", "inf"])
def test_invalid_knobs_fall_back_to_capped_defaults(source, monkeypatch, value):
    for name in ("LEAF_EXTRACT_PARSE_MEM_BYTES", "LEAF_EXTRACT_PARSE_TIMEOUT_S",
                 "LEAF_EXTRACT_INTAKE_MAX_BYTES"):
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(dxf_extract_child.shutil, "which", lambda tool: "/usr/bin/" + tool)
    seen = _fake_child(monkeypatch)
    dxf_extract_child.parse_file(source, source_name="x")
    assert "--as=1610612736" in seen["argv"]
    assert "--cpu=301" in seen["argv"]
    assert "--fsize=134221824" in seen["argv"]
    assert seen["timeout"] == 300


def test_output_larger_than_intake_cap_is_rejected(source, monkeypatch):
    monkeypatch.setenv("LEAF_EXTRACT_INTAKE_MAX_BYTES", "16")
    with pytest.raises(dxf_extract_child.ParseLimitError) as caught:
        dxf_extract_child.parse_file(source, source_name="x")
    assert caught.value.error_code == "BAD_PARAMS"
    assert caught.value.retryable is False
    assert "too large to read" in caught.value.message
    assert "MiB intake cap" in caught.value.message


def test_spawn_failure_is_internal_and_cleans_scratch(source, monkeypatch):
    seen = {}

    def fail(*args, **kwargs):
        seen["scratch"] = Path(kwargs["cwd"])
        raise OSError("private scratch path must not leak")

    monkeypatch.setattr(dxf_extract_child.subprocess, "Popen", fail)
    with pytest.raises(dxf_extract_child.ParseLimitError) as caught:
        dxf_extract_child.parse_file(source, source_name="x")
    assert caught.value.error_code == "INTERNAL"
    assert caught.value.retryable is False
    assert "private scratch" not in caught.value.message
    assert not seen["scratch"].exists()


@pytest.mark.parametrize("returncode,code", [(3, "BAD_PARAMS"), (-9, "BAD_PARAMS"), (4, "INTERNAL")])
def test_child_failures_are_structured_and_cleaned(source, monkeypatch, returncode, code):
    seen = _fake_child(monkeypatch, returncode=returncode)
    with pytest.raises(dxf_extract_child.ParseLimitError) as caught:
        dxf_extract_child.parse_file(source, source_name="x")
    assert caught.value.error_code == code
    assert caught.value.retryable is False
    assert str(seen["scratch"]) not in caught.value.message
    assert not seen["scratch"].exists()


@pytest.mark.parametrize("payload", [None, b"invalid-json", b"[]"])
def test_invalid_or_missing_child_output_is_internal(source, monkeypatch, payload):
    seen = _fake_child(monkeypatch, payload=payload)
    with pytest.raises(dxf_extract_child.ParseLimitError) as caught:
        dxf_extract_child.parse_file(source, source_name="x")
    assert caught.value.error_code == "INTERNAL"
    assert caught.value.retryable is False
    assert not seen["scratch"].exists()


def test_converter_default_is_one_gib(monkeypatch):
    monkeypatch.delenv("LEAF_DWG_CONVERT_MEM_BYTES", raising=False)
    assert dwg_convert.convert_mem_limit_bytes() == 1_073_741_824


@pytest.mark.parametrize("ext", [".dxf", ".dwg"])
@pytest.mark.parametrize("code", ["BAD_PARAMS", "TIMEOUT", "INTERNAL"])
def test_upload_maps_child_failures_verbatim(source, upload_store, monkeypatch, ext, code):
    @contextmanager
    def converted(_path):
        yield source

    def fail(*args, **kwargs):
        raise dxf_extract_child.ParseLimitError(code, "bounded reader failure", False)

    monkeypatch.setattr(dwg_convert, "converted_dxf", converted)
    monkeypatch.setattr(dxf_extract_child, "parse_file", fail)
    _, marker = _extract(DXF if ext == ".dxf" else b"AC1032stub", ext, "failed")
    assert marker["status"] == "failed", marker
    assert marker["error"] == {
        "error_code": code, "message": "bounded reader failure", "retryable": False,
    }

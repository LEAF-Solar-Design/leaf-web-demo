"""Archicad compile checker: locked restore, build, and the check protocol on both fixtures.

Builds harness/archicad-compile once per session (restore --locked-mode, so a drifted
packages.lock.json fails here exactly as it fails the harness image build), then runs
`archicad-check check <pkgdir>` and parses its single JSON stdout line. The emulate tests run
`archicad-check run <pkgdir> <args.json> --emulate` (contract leaf.host-run/v1 section 1) against
the in-memory Archicad emulator; args files go under pytest's tmp_path, never the repository.
Restore and build write nothing under the repository: the project sources (csproj, .cs and
both packages.lock.json files) are copied to a temporary directory outside the repo and
restored and built there, so every obj/ and bin/ for the host and its Sdk project reference
lands in that directory (one obj/ per project, which a single global
BaseIntermediateOutputPath cannot give because global properties flow into project
references). The directory is removed at session end.
Skips only when `dotnet` is not on PATH.
"""
from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
from collections.abc import Iterator
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
REPO = HERE.parent.parent
FIXTURES = "harness/archicad-compile/fixtures"
TIMEOUT_S = 600  # bounded: a cold NuGet restore plus build; a hang fails, never blocks the run.
# Only build inputs are copied; obj/, bin/, fixtures, tests and docs stay behind.
_IGNORE = shutil.ignore_patterns("obj", "bin", "fixtures", "__pycache__", ".pytest_cache", "*.py", "*.md")


def _run(cmd: list[str], cwd: Path = REPO) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=TIMEOUT_S)


@pytest.fixture(scope="session")
def checker_dll() -> Iterator[Path]:
    if shutil.which("dotnet") is None:
        pytest.skip("dotnet is not on PATH")
    tmp = Path(tempfile.mkdtemp(prefix="archicad-check-"))
    try:
        src = tmp / "src"
        shutil.copytree(HERE, src, ignore=_IGNORE)
        project = src / "Leaf.Archicad.ScriptHost.csproj"
        restore = _run(["dotnet", "restore", str(project), "--locked-mode"], cwd=src)
        assert restore.returncode == 0, restore.stdout + restore.stderr
        out = tmp / "bin"
        # The image publishes self-contained for linux-x64. Here the build is framework-dependent
        # so `dotnet <dll>` runs on any host OS against the installed runtime.
        build = _run([
            "dotnet", "build", str(project), "-c", "Release", "--no-restore", "-o", str(out),
            "-p:SelfContained=false", "-p:UseAppHost=false", "-p:RollForward=Major",
        ], cwd=src)
        assert build.returncode == 0, build.stdout + build.stderr
        dll = out / "archicad-check.dll"
        assert dll.is_file(), f"missing {dll}"
        yield dll
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _check(dll: Path, fixture: str) -> tuple[int, dict]:
    proc = _run(["dotnet", str(dll), "check", f"{FIXTURES}/{fixture}"])
    lines = [line for line in proc.stdout.splitlines() if line.strip()]
    assert len(lines) == 1, f"expected one JSON line, got {proc.stdout!r} stderr={proc.stderr!r}"
    return proc.returncode, json.loads(lines[0])


def test_good_fixture_compiles(checker_dll: Path) -> None:
    rc, doc = _check(checker_dll, "good")
    assert doc["ok"] is True, doc
    assert doc["decision"] == "compiled", doc
    assert doc["mode"] == "check"
    assert doc["tool"] == "fixture-slab" and doc["version"] == "1.0.0"
    assert doc["diagnostics"] == []
    assert rc == 0


def test_bad_fixture_fails_compile(checker_dll: Path) -> None:
    rc, doc = _check(checker_dll, "bad")
    assert doc["ok"] is False, doc
    assert doc["decision"] == "compile_failed", doc
    assert doc["diagnostics"], doc
    assert all(d.get("code") for d in doc["diagnostics"]), doc
    assert rc == 1


# ---- run --emulate (contract leaf.host-run/v1 section 1) ------------------------------------------------


def _emulate(dll: Path, fixture: str, args: dict, tmp_path: Path) -> tuple[int, dict]:
    args_file = tmp_path / "_args.json"
    args_file.write_text(json.dumps(args), encoding="utf-8")
    proc = _run(["dotnet", str(dll), "run", f"{FIXTURES}/{fixture}", str(args_file), "--emulate"])
    lines = [line for line in proc.stdout.splitlines() if line.strip()]
    assert len(lines) == 1, f"expected one JSON line, got {proc.stdout!r} stderr={proc.stderr!r}"
    return proc.returncode, json.loads(lines[0])


def _assert_closed_ring(outline: list) -> None:
    assert len(outline) >= 3, outline
    assert all(len(p) == 2 and all(isinstance(c, (int, float)) for c in p) for p in outline), outline
    assert outline[0] != outline[-1], f"closed ring must not repeat its first point: {outline}"


def _approx_ring(outline: list, expected: list) -> bool:
    return len(outline) == len(expected) and all(
        abs(a[0] - b[0]) < 1e-9 and abs(a[1] - b[1]) < 1e-9 for a, b in zip(outline, expected)
    )


def _codes(doc: dict) -> list[str]:
    return [f["code"] for f in doc["fidelity"]]


def test_good_fixture_runs_in_emulator(checker_dll: Path, tmp_path: Path) -> None:
    rc, doc = _emulate(checker_dll, "good", {"width": 5, "depth": 2}, tmp_path)
    assert doc["ok"] is True, doc
    assert doc["mode"] == "emulate" and doc["decision"] == "compiled", doc
    assert doc["tool"] == "fixture-slab" and doc["version"] == "1.0.0"
    assert doc["diagnostics"] == []
    assert doc["returned"] == {"slabs": 1}
    assert doc["archicad_calls"] == 1
    assert doc["log"] == ["created 1 slab(s)"]
    assert isinstance(doc["ms"], int)
    assert [e["type"] for e in doc["elements"]] == ["Slab"], doc["elements"]
    slab = doc["elements"][0]
    _assert_closed_ring(slab["outline"])
    assert _approx_ring(slab["outline"], [[0, 0], [5, 0], [5, 2], [0, 2]]), slab
    assert slab["thickness"] == pytest.approx(0.2) and slab["level"] == pytest.approx(0.0)
    assert slab["guid"]
    assert _codes(doc) == ["emulated_host"], doc["fidelity"]
    assert rc == 0


def test_emulator_store_reads_deletes_and_moves(checker_dll: Path, tmp_path: Path) -> None:
    rc, doc = _emulate(checker_dll, "emulate-unsupported", {"probe_unsupported": False}, tmp_path)
    assert doc["ok"] is True, doc
    assert doc["returned"] == {"walls": 2, "details": 2, "polylines": 1}, doc
    assert doc["archicad_calls"] == 10
    elements = doc["elements"]
    assert [e["type"] for e in elements] == ["Wall", "Wall", "Slab", "Polyline"], elements
    assert len({e["guid"] for e in elements}) == 4
    wall = elements[0]
    assert wall["begin"] == [0, 0] and wall["end"] == [4, 0]
    assert wall["thickness"] == pytest.approx(0.3) and wall["height"] == pytest.approx(3.0)
    assert wall["level"] == pytest.approx(0.0)
    assert _approx_ring(wall["outline"], [[0, 0.15], [4, 0.15], [4, -0.15], [0, -0.15]]), wall
    for e in elements[:3]:
        _assert_closed_ring(e["outline"])
    assert elements[2]["level"] == pytest.approx(0.5), "MoveElements dz must raise the slab"
    assert elements[3]["points"] == [[0, -1], [4, -1]] and elements[3]["closed"] is False
    assert _codes(doc) == ["emulated_host"], doc["fidelity"]
    assert rc == 0


def test_emulator_unsupported_command_fails_closed(checker_dll: Path, tmp_path: Path) -> None:
    rc, doc = _emulate(checker_dll, "emulate-unsupported", {}, tmp_path)
    assert doc["ok"] is False, doc
    assert doc["mode"] == "emulate"
    assert "ArchicadException" in doc["error"] and "CreateZones" in doc["error"], doc
    assert {"code": "unsupported_command", "message": "CreateZones"} in doc["fidelity"], doc
    assert _codes(doc)[0] == "emulated_host"
    assert len(doc["elements"]) == 4, "what the tool created before the failure is still reported"
    assert rc == 1


def test_emulate_is_refused_for_check(checker_dll: Path) -> None:
    proc = _run(["dotnet", str(checker_dll), "check", f"{FIXTURES}/good", "--emulate"])
    assert json.loads(proc.stdout.strip())["ok"] is False
    assert proc.returncode == 2


def test_server_reuses_compiled_script_and_isolates_runs(checker_dll: Path, tmp_path: Path) -> None:
    proc = subprocess.Popen(["dotnet", str(checker_dll), "--server", "--max-requests", "2"],
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        assert json.loads(proc.stdout.readline()) == {"ready": True, "protocol": 1}
        for width, depth in ((5, 2), (8, 3)):
            args_path = tmp_path / "_args.json"
            args_path.write_text(json.dumps({"width": width, "depth": depth}), encoding="utf-8")
            proc.stdin.write(json.dumps({"dir": str(REPO / FIXTURES / "good"), "argsPath": str(args_path)}) + "\n")
            proc.stdin.flush()
            doc = json.loads(proc.stdout.readline())
            assert doc["ok"] is True and doc["mode"] == "emulate", doc
            assert len(doc["elements"]) == 1
            assert _approx_ring(doc["elements"][0]["outline"], [[0, 0], [width, 0], [width, depth], [0, depth]])
        assert proc.wait(timeout=5) == 0
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


def test_server_compile_failure_does_not_poison_worker(checker_dll: Path, tmp_path: Path) -> None:
    proc = subprocess.Popen(["dotnet", str(checker_dll), "--server"], stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        assert json.loads(proc.stdout.readline()) == {"ready": True, "protocol": 1}
        for fixture, expected in (("bad", False), ("good", True)):
            args_path = tmp_path / "_args.json"
            args_path.write_text("{}", encoding="utf-8")
            proc.stdin.write(json.dumps({"dir": str(REPO / FIXTURES / fixture), "argsPath": str(args_path)}) + "\n")
            proc.stdin.flush()
            doc = json.loads(proc.stdout.readline())
            assert doc["ok"] is expected, doc
            if not expected:
                assert doc["decision"] == "compile_failed"
        proc.stdin.close()
        assert proc.wait(timeout=5) == 0
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)

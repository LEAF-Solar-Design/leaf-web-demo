"""Archicad compile checker: locked restore, build, and the check protocol on both fixtures.

Builds harness/archicad-compile once per session (restore --locked-mode, so a drifted
packages.lock.json fails here exactly as it fails the harness image build), then runs
`archicad-check check <pkgdir>` and parses its single JSON stdout line.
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

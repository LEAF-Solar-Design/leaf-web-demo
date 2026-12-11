"""Build smoke and Revit emulator invariants, with all build output outside the repository."""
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
FIXTURES = HERE / "fixtures"
IGNORE = shutil.ignore_patterns("obj", "bin", "fixtures", "__pycache__", ".pytest_cache", "*.py", "*.md")


def run(cmd: list[str], cwd: Path = REPO) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=600)


@pytest.fixture(scope="session")
def checker_dll() -> Iterator[Path]:
    if shutil.which("dotnet") is None:
        pytest.skip("dotnet is not on PATH")
    tmp = Path(tempfile.mkdtemp(prefix="revit-check-"))
    try:
        src = tmp / "src"
        shutil.copytree(HERE, src, ignore=IGNORE)
        project = src / "Leaf.Revit.ScriptHost.csproj"
        restore = run(["dotnet", "restore", str(project), "--locked-mode"], src)
        assert restore.returncode == 0, restore.stdout + restore.stderr
        out = tmp / "bin"
        build = run(["dotnet", "build", str(project), "-c", "Release", "--no-restore", "-o", str(out),
                     "-p:SelfContained=false", "-p:UseAppHost=false", "-p:RollForward=Major"], src)
        assert build.returncode == 0, build.stdout + build.stderr
        dll = out / "revit-check.dll"
        assert dll.is_file()
        yield dll
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def invoke(dll: Path, *args: str) -> tuple[int, dict]:
    proc = run(["dotnet", str(dll), *args])
    lines = [line for line in proc.stdout.splitlines() if line.strip()]
    assert len(lines) == 1, (proc.stdout, proc.stderr)
    return proc.returncode, json.loads(lines[0])


def emulate(dll: Path, fixture: str, args: dict, tmp_path: Path, seed: dict | None = None) -> tuple[int, dict]:
    arg_file = tmp_path / "args.json"
    arg_file.write_text(json.dumps(args), encoding="utf-8")
    argv = ["run", str(FIXTURES / fixture), str(arg_file), "--emulate"]
    if seed is not None:
        seed_file = tmp_path / "seed.json"
        seed_file.write_text(json.dumps(seed), encoding="utf-8")
        argv += ["--seed", str(seed_file)]
    return invoke(dll, *argv)


def test_good_fixture_compiles(checker_dll: Path) -> None:
    rc, doc = invoke(checker_dll, "check", str(FIXTURES / "good"))
    assert rc == 0 and doc["ok"] and doc["decision"] == "compiled" and doc["diagnostics"] == []


def test_bad_fixture_fails_compile(checker_dll: Path) -> None:
    rc, doc = invoke(checker_dll, "check", str(FIXTURES / "bad"))
    assert rc == 1 and doc["decision"] == "compile_failed" and doc["diagnostics"]


def test_v18_banned_api_refused(checker_dll: Path, tmp_path: Path) -> None:
    package = tmp_path / "package"
    shutil.copytree(FIXTURES / "good", package)
    (package / "main.csx").write_text('var n = 1;\nSystem.IO.File.ReadAllText("x");', encoding="utf-8")
    rc, doc = invoke(checker_dll, "check", str(package))
    assert rc == 1 and "V18 allowlist" in doc["error"]
    # The refusal is a structured compile_failed report the authoring loop can parse and repair from.
    assert doc["ok"] is False and doc["decision"] == "compile_failed" and doc["mode"] == "check"
    assert doc["tool"] == "fixture-floor" and doc["version"] == "1.0.0"
    assert len(doc["diagnostics"]) == 1
    diag = doc["diagnostics"][0]
    assert diag["code"] == "V18" and diag["file"] == "main.csx" and diag["line"] == 2 and "System.IO" in diag["message"]


def test_good_fixture_runs_in_emulator(checker_dll: Path, tmp_path: Path) -> None:
    rc, doc = emulate(checker_dll, "good", {"width": 5, "depth": 2}, tmp_path)
    assert rc == 0 and doc["ok"] and doc["mode"] == "emulate" and doc["revit_calls"] == 1
    assert doc["returned"] == {"floors": 1} and doc["log"] == ["created 1 floor(s)"]
    assert len(doc["elements"]) == 1 and doc["elements"][0]["type"] == "Floor"
    assert doc["elements"][0]["closed"] is True and len(doc["elements"][0]["points"]) == 4
    assert len(doc["delta"]["created"]) == 1 and doc["plan_lines"] == []
    assert [f["code"] for f in doc["fidelity"]] == ["emulated_host"]


def test_emulator_store_reads_deletes_and_moves_with_delta(checker_dll: Path, tmp_path: Path) -> None:
    rc, doc = emulate(checker_dll, "emulate-unsupported", {"probe_unsupported": False}, tmp_path)
    assert rc == 0 and doc["ok"], doc
    assert [e["type"] for e in doc["elements"]] == ["Wall", "Wall", "Floor", "Conduit", "ModelLine"]
    assert len(doc["delta"]["created"]) == 5 and doc["delta"]["updated"] == []
    assert doc["elements"][2]["level"] == pytest.approx(0.5)
    assert len(doc["elements"][0]["points"]) == 4
    assert doc["returned"] == {"walls": 2, "details": 2, "conduits": 1, "lines": 1}


def test_emulator_seed_prepopulates_and_tracks_moves_and_erases(checker_dll: Path, tmp_path: Path) -> None:
    package = tmp_path / "package"
    shutil.copytree(FIXTURES / "good", package)
    (package / "main.csx").write_text('var walls = Ctx.Rv.GetElements("Wall"); Ctx.Rv.Move(walls, 1, 0); '
                                      'Ctx.Rv.Delete(Ctx.Rv.GetElements("ModelLine")); return new { count = walls.Count };', encoding="utf-8")
    seed = {"walls": [{"uniqueId": "W1", "begin": [0, 0], "end": [3, 0], "height": 3, "thickness": 0.3}],
            "polylines": [{"uniqueId": "L1", "points": [[0, 0], [1, 1]]}]}
    arg_file = tmp_path / "args.json"
    seed_file = tmp_path / "seed.json"
    arg_file.write_text("{}", encoding="utf-8")
    seed_file.write_text(json.dumps(seed), encoding="utf-8")
    rc, doc = invoke(checker_dll, "run", str(package), str(arg_file), "--emulate", "--seed", str(seed_file))
    assert rc == 0 and doc["ok"], doc
    assert [e["uniqueId"] for e in doc["elements"]] == ["W1"]
    assert [e["uniqueId"] for e in doc["delta"]["updated"]] == ["W1"]
    assert doc["delta"]["erased"] == ["L1"]


def test_emulator_details_preserve_elevation(checker_dll: Path, tmp_path: Path) -> None:
    package = tmp_path / "package"
    shutil.copytree(FIXTURES / "good", package)
    (package / "main.csx").write_text(
        'var runs = Ctx.Rv.CreateConduits(new[] { (new Pt(0,0,0), new Pt(0,0,3)) });\n'
        'var walls = Ctx.Rv.CreateWalls(new[] { (new Pt(0,0,1), new Pt(4,0,1)) }, 3, 0.2);\n'
        'return Ctx.Rv.GetDetails(runs.Concat(walls)).ToJsonString();', encoding="utf-8")
    arg_file = tmp_path / "args.json"
    arg_file.write_text("{}", encoding="utf-8")
    rc, doc = invoke(checker_dll, "run", str(package), str(arg_file), "--emulate")
    assert rc == 0 and doc["ok"], doc
    conduit, wall = (entry["details"] for entry in json.loads(doc["returned"]))
    # Element details keep XYZ, so a vertical run's length and endpoint elevations survive.
    assert conduit["type"] == "Conduit" and conduit["points"] == [[0, 0, 0], [0, 0, 3]]
    assert wall["begin"] == [0, 0, 1] and wall["end"] == [4, 0, 1] and all(len(p) == 3 for p in wall["points"])
    # The overlay snapshot stays an XY projection.
    assert doc["elements"][0]["points"] == [[0, 0], [0, 0]] and doc["elements"][1]["begin"] == [0, 0]


def test_emulator_unsupported_command_fails_closed(checker_dll: Path, tmp_path: Path) -> None:
    rc, doc = emulate(checker_dll, "emulate-unsupported", {"probe_unsupported": True}, tmp_path)
    assert rc == 1 and not doc["ok"] and "RevitException" in doc["error"] and "CreateRoofs" in doc["error"]
    assert any(f == {"code": "unsupported_command", "message": "CreateRoofs"} for f in doc["fidelity"])
    assert len(doc["elements"]) == 5


def test_emulate_is_refused_for_check(checker_dll: Path) -> None:
    rc, doc = invoke(checker_dll, "check", str(FIXTURES / "good"), "--emulate")
    assert rc == 2 and not doc["ok"]

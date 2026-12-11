"""Tapir 2.2 emulator contracts through the compiled Archicad ScriptHost.

Copy build inputs outside the repository so restore and build leave the worktree clean.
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
FIXTURES = HERE / "fixtures"
TIMEOUT_S = 600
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


def _invoke(dll: Path, mode: str, package: Path, tmp_path: Path | None = None,
            args: dict | None = None, seed: dict | None = None) -> tuple[int, dict]:
    cmd = ["dotnet", str(dll), mode, str(package)]
    if mode == "run":
        assert tmp_path is not None
        args_file = tmp_path / "args.json"
        args_file.write_text(json.dumps(args or {}), encoding="utf-8")
        cmd.append(str(args_file))
        if seed is not None:
            seed_file = tmp_path / "seed.json"
            seed_file.write_text(json.dumps(seed), encoding="utf-8")
            cmd.extend(["--seed", str(seed_file)])
        cmd.append("--emulate")
    proc = _run(cmd)
    lines = [line for line in proc.stdout.splitlines() if line.strip()]
    assert len(lines) == 1, f"expected one JSON line, got {proc.stdout!r} stderr={proc.stderr!r}"
    return proc.returncode, json.loads(lines[0])


def _package(tmp_path: Path, source: str) -> Path:
    package = tmp_path / "package"
    package.mkdir(parents=True)
    shutil.copyfile(FIXTURES / "good" / "tool.json", package / "tool.json")
    (package / "main.csx").write_text(source, encoding="utf-8")
    return package


def test_fixtures_compile_and_emulate(checker_dll: Path, tmp_path: Path) -> None:
    rc, doc = _invoke(checker_dll, "check", FIXTURES / "good")
    assert rc == 0 and doc["ok"] is True and doc["decision"] == "compiled", doc
    rc, doc = _invoke(checker_dll, "run", FIXTURES / "good", tmp_path)
    assert rc == 0 and doc["ok"] is True and doc["returned"] == {"slabs": 1}, doc
    assert [e["type"] for e in doc["elements"]] == ["Slab"]
    rc, doc = _invoke(checker_dll, "check", FIXTURES / "bad")
    assert rc == 1 and doc["ok"] is False and doc["decision"] == "compile_failed", doc
    rc, doc = _invoke(checker_dll, "run", FIXTURES / "emulate-unsupported", tmp_path,
                      args={"probe_unsupported": False})
    assert rc == 0 and doc["ok"] is True, doc
    assert doc["returned"] == {"walls": 2, "details": 2, "polylines": 1}
    assert [e["type"] for e in doc["elements"]] == ["Wall", "Wall", "Slab", "Polyline"]


def test_get_elements_by_type_accepts_tapir_polyline_and_rejects_wrong_case(
    checker_dll: Path, tmp_path: Path,
) -> None:
    seed = {"polylines": [{"points": [[0, 0], [1, 1]]}]}
    source = """Ctx.Ac.CreatePolylines(new[] { new[] { new Pt(2, 2), new Pt(3, 3) } });
return new { polylines = Ctx.Ac.GetElements("PolyLine").Count,
    objects = Ctx.Ac.GetElements("Object").Count, zones = Ctx.Ac.GetElements("Zone").Count,
    columns = Ctx.Ac.GetElements("Column").Count, beams = Ctx.Ac.GetElements("Beam").Count };
"""
    rc, doc = _invoke(checker_dll, "run", _package(tmp_path, source), tmp_path, seed=seed)
    assert rc == 0 and doc["ok"] is True, doc
    assert doc["returned"] == {"polylines": 2, "objects": 0, "zones": 0, "columns": 0, "beams": 0}

    for invalid in ("Polyline", "BogusElement"):
        package = _package(tmp_path / invalid, f'return Ctx.Ac.GetElements("{invalid}").Count;')
        rc, doc = _invoke(checker_dll, "run", package, tmp_path / invalid)
        assert rc == 1 and doc["ok"] is False, doc
        error = doc["error"]
        assert "ArchicadException" in error and "GetElementsByType" in error
        assert '"succeeded":false' in error and "schema enum error" in error
        assert "elementType" in error and invalid in error


def test_get_details_reports_polyline_type_for_created_and_seeded_polylines(
    checker_dll: Path, tmp_path: Path,
) -> None:
    seed = {"polylines": [{"points": [[0, 0], [1, 1]]}]}
    source = """Ctx.Ac.CreatePolylines(new[] { new[] { new Pt(2, 2), new Pt(3, 3) } });
var ids = Ctx.Ac.GetElements("PolyLine");
return new { count = ids.Count, detailsJson = Ctx.Ac.GetDetails(ids).ToJsonString() };
"""
    rc, doc = _invoke(checker_dll, "run", _package(tmp_path, source), tmp_path, seed=seed)
    assert rc == 0 and doc["ok"] is True and doc["returned"]["count"] == 2, doc
    details = json.loads(doc["returned"]["detailsJson"])
    assert len(details) == 2
    assert all(entry["type"] == "PolyLine" and entry["details"]["coordinates"] for entry in details)
    assert [e["type"] for e in doc["elements"]] == ["Polyline"]


def test_slab_details_return_z_coordinate_level_zero_and_closed_polygon_outline(
    checker_dll: Path, tmp_path: Path,
) -> None:
    seed = {"slabs": [{"outline": [[10, 10], [12, 10], [12, 12], [10, 12]],
                       "level": 1.2, "thickness": 0.2}]}
    source = """var seeded = Ctx.Ac.GetElements("Slab");
var created = Ctx.Ac.CreateSlabs(new[] { new[] { new Pt(0, 0), new Pt(4, 0),
    new Pt(4, 3), new Pt(0, 3) } }, 3.5, 0.25);
var before = Ctx.Ac.GetDetails(new[] { created[0], seeded[0] });
double levelBefore = before[0]!["details"]!["level"]!.GetValue<double>();
double zBefore = before[0]!["details"]!["zCoordinate"]!.GetValue<double>();
Ctx.Ac.Move(created, 0, 0, 0.5);
var after = Ctx.Ac.GetDetails(new[] { created[0], seeded[0] });
double levelAfter = after[0]!["details"]!["level"]!.GetValue<double>();
double zAfter = after[0]!["details"]!["zCoordinate"]!.GetValue<double>();
return new { beforeJson = before.ToJsonString(), afterJson = after.ToJsonString(),
    levelBefore, zBefore, levelAfter, zAfter };
"""
    rc, doc = _invoke(checker_dll, "run", _package(tmp_path, source), tmp_path, seed=seed)
    assert rc == 0 and doc["ok"] is True, doc
    returned = doc["returned"]
    assert returned["levelBefore"] == returned["levelAfter"] == 0
    assert returned["zBefore"] == pytest.approx(3.5)
    assert returned["zAfter"] == pytest.approx(4.0)
    expected_outline = [{"x": 0, "y": 0}, {"x": 4, "y": 0}, {"x": 4, "y": 3},
                        {"x": 0, "y": 3}, {"x": 0, "y": 0}]
    for key, elevation in (("beforeJson", 3.5), ("afterJson", 4.0)):
        created, seeded = json.loads(returned[key])
        for entry, z, thickness in ((created, elevation, 0.25), (seeded, 1.2, 0.2)):
            assert entry["type"] == "Slab"
            details = entry["details"]
            assert details["level"] == 0 and details["zCoordinate"] == pytest.approx(z)
            assert details["thickness"] == pytest.approx(thickness) and details["holes"] == []
            assert "polygonOutline" in details and "polygonCoordinates" not in details
            outline = details["polygonOutline"]
            assert len(outline) == 5 and outline[0] == outline[-1]
        assert created["details"]["polygonOutline"] == expected_outline
    assert len(doc["elements"]) == 1
    snapshot = doc["elements"][0]
    assert snapshot["type"] == "Slab" and len(snapshot["outline"]) == 4
    assert snapshot["outline"] == [[0, 0], [4, 0], [4, 3], [0, 3]]
    assert snapshot["level"] == pytest.approx(4.0)


def test_archicad_sdk_doc_comment_uses_tapir_polyline() -> None:
    sdk = (HERE / "Sdk" / "Archicad.cs").read_text(encoding="utf-8")
    assert '"PolyLine"' in sdk
    assert '"Polyline"' not in sdk

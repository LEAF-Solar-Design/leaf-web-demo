"""Archicad emulator contracts and the shared Archicad and Revit script gate.

Copy build inputs outside the repository so restore and build leave the worktree clean.
"""
from __future__ import annotations

import json
import math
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


def _build_checker(host: str) -> Iterator[Path]:
    if shutil.which("dotnet") is None:
        pytest.skip("dotnet is not on PATH")
    tmp = Path(tempfile.mkdtemp(prefix=f"{host}-check-"))
    try:
        src = tmp / f"{host}-src"
        shutil.copytree(HERE.parent / f"{host}-compile", src, ignore=_IGNORE)
        shutil.copytree(HERE.parent / "script-host-gate", tmp / "script-host-gate", ignore=_IGNORE)
        project = src / f"Leaf.{host.capitalize()}.ScriptHost.csproj"
        restore = _run(["dotnet", "restore", str(project), "--locked-mode"], cwd=src)
        assert restore.returncode == 0, restore.stdout + restore.stderr
        out = tmp / "bin"
        build = _run([
            "dotnet", "build", str(project), "-c", "Release", "--no-restore", "-o", str(out),
            "-p:SelfContained=false", "-p:UseAppHost=false", "-p:RollForward=Major",
        ], cwd=src)
        assert build.returncode == 0, build.stdout + build.stderr
        dll = out / f"{host}-check.dll"
        assert dll.is_file(), f"missing {dll}"
        yield dll
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


@pytest.fixture(scope="session")
def checker_dll() -> Iterator[Path]:
    yield from _build_checker("archicad")


@pytest.fixture(scope="session", params=["archicad", "revit"])
def gate_host(request: pytest.FixtureRequest, checker_dll: Path) -> Iterator[tuple[Path, Path]]:
    if request.param == "archicad":
        yield checker_dll, FIXTURES
    else:
        for dll in _build_checker("revit"):
            yield dll, HERE.parent / "revit-compile" / "fixtures"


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


def _package(tmp_path: Path, source: str, fixtures: Path = FIXTURES) -> Path:
    package = tmp_path / "package"
    package.mkdir(parents=True)
    shutil.copyfile(fixtures / "good" / "tool.json", package / "tool.json")
    (package / "main.csx").write_text(source, encoding="utf-8")
    return package


@pytest.mark.parametrize("source", [  # perf-allow: one dotnet process start per case
    pytest.param('System . IO . File . ReadAllText("/proc/self/environ");', id="spacing"),
    pytest.param('System/**/.IO.File.ReadAllText("/proc/self/environ");', id="comment"),
    pytest.param(r'Syst\u0065m.I\u004f.F\u0069le.ReadAllText("/proc/self/environ");', id="escapes"),
    pytest.param('Type.GetType("System." + "IO.Fi" + "le").GetMethod("ReadAllText", new[]{typeof(string)})'
                 '.Invoke(null, new object[]{"/proc/self/environ"});', id="reflection"),
    pytest.param("var e = Environment.GetEnvironmentVariables();", id="environment"),
    pytest.param('[System.Runtime.InteropServices.DllImport("libc")] static extern int getpid(); getpid();',
                 id="extern"),
    pytest.param('dynamic d = "x"; var t = d.GetType();', id="dynamic"),
    pytest.param('#r "/usr/lib/dotnet/shared/Microsoft.NETCore.App/8.0.0/System.Diagnostics.Process.dll"',
                 id="reference"),
    pytest.param('#load "/etc/passwd"', id="absolute"),
    pytest.param('#load "../outside.csx"', id="parent"),
    pytest.param('var t = "x".GetType();', id="get-type"),
])
def test_v18_gate_refuses_bypasses(gate_host: tuple[Path, Path], tmp_path: Path, source: str) -> None:
    dll, fixtures = gate_host
    rc, doc = _invoke(dll, "check", _package(tmp_path, source, fixtures))
    assert rc == 1 and doc["ok"] is False and doc["decision"] == "compile_failed", doc
    assert any(d["code"] == "V18" and d["file"] == "main.csx" and d["line"] == 1
               for d in doc["diagnostics"]), doc


def test_v18_gate_permits_normal_scripts(gate_host: tuple[Path, Path], tmp_path: Path) -> None:
    dll, fixtures = gate_host
    source = """var numbers = new List<int> { 1, -2 };
foreach (var n in numbers) Ctx.Log($"value {Math.Abs(n)}");
var slot = new Slot { X = Kind.Wide.GetHashCode() };
return numbers.Select(n => Math.Abs(n)).Sum() + slot.X;
class Slot { public int X; }
enum Kind { Wide }"""
    for package in (fixtures / "good", _package(tmp_path, source, fixtures)):
        rc, doc = _invoke(dll, "check", package)
        assert rc == 0 and doc["ok"] is True and doc["decision"] == "compiled", doc


def verify_slab_preview(doc: dict, boxes: list[tuple[float, float, float, float]], *,
                        level: float, thickness: float) -> None:
    """Check one emulated batch against independently supplied R02 boxes, in metres.

    Empty expectations require zero non-read attempts. A snapshot alone cannot
    distinguish a clean preview from a create/delete pair.
    """
    assert doc["ok"] is True and doc["mode"] == "emulate"
    assert doc["non_read_calls"] == (1 if boxes else 0), "unexpected non-read commands"
    assert len(doc["elements"]) == len(boxes), "unexpected element count"
    assert len(set(boxes)) == len(boxes), "duplicate expected placement"
    for i, (slab, (x, y, right, top)) in enumerate(zip(doc["elements"], boxes)):
        assert slab["type"] == "Slab", f"unexpected element at {i}"
        assert x < right and y < top and thickness > 0
        assert slab["level"] == level and slab["thickness"] == thickness, f"section at {i}"
        points = slab["outline"]
        corners = [[x, y], [right, y], [right, top], [x, top]]
        assert len(points) == 4, f"outline length at {i}"
        for point, expected in zip(points, corners):
            assert len(point) == 2 and all(type(v) in (int, float) and math.isfinite(v) for v in point)
            assert point == expected, f"outline at {i}"


def test_fixtures_compile_and_emulate(checker_dll: Path, tmp_path: Path) -> None:
    rc, doc = _invoke(checker_dll, "check", FIXTURES / "good")
    assert rc == 0 and doc["ok"] is True and doc["decision"] == "compiled", doc
    rc, doc = _invoke(checker_dll, "run", FIXTURES / "good", tmp_path)
    assert rc == 0 and doc["ok"] is True and doc["returned"] == {"slabs": 1}, doc
    verify_slab_preview(doc, [(0, 0, 4, 3)], level=0, thickness=0.2)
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


def test_read_only_preview_excludes_seed_loading(checker_dll: Path, tmp_path: Path) -> None:
    source = """var ids = Ctx.Ac.GetElements("PolyLine");
return new { details = Ctx.Ac.GetDetails(ids).Count, selected = Ctx.Ac.GetSelection().Count };
"""
    seed = {"polylines": [{"points": [[0, 0], [1, 1]]}]}
    rc, doc = _invoke(checker_dll, "run", _package(tmp_path, source), tmp_path, seed=seed)
    assert rc == 0 and doc["returned"]["details"] == 1, doc
    verify_slab_preview(doc, [], level=0, thickness=0.2)


def _selection_seed() -> dict:
    def row(index: int, kind: str) -> dict:
        return {"elementId": {"guid": f"AA123456-7890-4000-8000-{index:012d}"}, "type": kind, "details": {}}

    elements = [row(i, kind) for i, kind in enumerate(
        ["Opening", "Slab", "Object", "CurtainWallPanel", "PolyLine", "Zone"])]
    elements[0].update(mark="O-01", floorIndex=-1, layerIndex=42,
                       properties={"Fire rating": 90, "Open": True, "Assembly": "A"},
                       bounds3D={"xMin": 1, "yMin": 2, "zMin": -3, "xMax": 3, "yMax": 4, "zMax": 0})
    elements[1]["details"] = {
        "holes": [{"polygonOutline": [{"x": 1.125, "y": 2}, {"x": 2, "y": 2},
                                      {"x": 2, "y": 3}, {"x": 1.125, "y": 2}]}],
        "properties": {"custom": {"name": "Existing slab", "enabled": False}},
    }
    return {"archicad": {"version": 1, "elements": elements,
                         "selectedIds": [e["elementId"]["guid"].lower() for e in reversed(elements)],
                         "coveredTypes": [e["type"] for e in elements] + ["Window"]}}


def test_native_selection_round_trip_and_cloud_preview(checker_dll: Path, tmp_path: Path) -> None:
    seed = _selection_seed()
    rows = seed["archicad"]["elements"]
    source = """var picked = Ctx.Ac.GetSelection();
var original = Ctx.Ac.GetDetails(picked);
original[4]!["details"]!["holes"] = null;
var types = new[] { "Opening", "Slab", "Object", "CurtainWallPanel", "PolyLine", "Zone", "Window" };
var counts = types.Select(t => Ctx.Ac.GetElements(t).Count).ToArray();
Ctx.Ac.CreatePolylines(new[] { new[] { new Pt(1, 2), new Pt(3, 2), new Pt(3, 4),
    new Pt(1, 4), new Pt(1, 2) } });
return new { counts, details = Ctx.Ac.GetDetails(Ctx.Ac.GetSelection()).ToJsonString(),
    polylines = Ctx.Ac.GetElements("PolyLine").Count, objects = Ctx.Leaf.Select.Picked("object") };
"""
    rc, doc = _invoke(checker_dll, "run", _package(tmp_path, source), tmp_path, seed=seed)
    assert rc == 0 and doc["ok"] is True, doc
    assert doc["returned"]["counts"] == [1, 1, 1, 1, 1, 1, 0]
    assert json.loads(doc["returned"]["details"]) == rows[::-1]
    assert doc["returned"]["objects"] == [rows[2]["elementId"]["guid"]]
    assert doc["returned"]["polylines"] == 2 and doc["non_read_calls"] == 1
    assert len(doc["elements"]) == 1 and doc["elements"][0]["closed"] is True
    assert {note["code"] for note in doc["fidelity"]} == {"emulated_host", "archicad_selection_snapshot"}


def test_empty_selection_distinguishes_missing_coverage_and_legacy_gaps(checker_dll: Path, tmp_path: Path) -> None:
    seed = {"archicad": {"version": 1, "elements": [], "selectedIds": [], "coveredTypes": ["Opening"]},
            "objects": [], "slabs": [{"outline": [[0, 0], [4, 0], [2, 2]], "thickness": 0.4, "holes": []}]}
    source = """return new { selected = Ctx.Ac.GetSelection().Count, windows = Ctx.Ac.GetElements("Window").Count,
    openings = Ctx.Ac.GetElements("Opening").Count, slabs = Ctx.Ac.GetElements("Slab").Count };"""
    rc, doc = _invoke(checker_dll, "run", _package(tmp_path, source), tmp_path, seed=seed)
    assert rc == 0 and doc["non_read_calls"] == 0, doc
    assert doc["returned"] == {"selected": 0, "windows": 0, "openings": 0, "slabs": 1}
    assert all(f["code"] != "emulated_selection" for f in doc["fidelity"])
    gaps = [f["message"] for f in doc["fidelity"] if f["code"] == "archicad_type_not_captured"]
    assert any("Window" in msg for msg in gaps) and not any("Opening" in msg for msg in gaps)
    legacy = [f["message"] for f in doc["fidelity"] if f["code"] == "unsupported_seed_field"]
    assert any("objects" in msg for msg in legacy) and any("slabs[].holes" in msg for msg in legacy)


def test_native_capture_edits_reject_whole_batch(checker_dll: Path, tmp_path: Path) -> None:
    source = """var own = Ctx.Ac.CreatePolylines(new[] { new[] { new Pt(0, 0), new Pt(1, 1) } });
var mixed = own.Concat(Ctx.Ac.GetSelection()).ToArray();
int refused = 0;
try { Ctx.Ac.Delete(mixed); } catch (ArchicadException) { refused++; }
try { Ctx.Ac.Move(mixed, 1, 1); } catch (ArchicadException) { refused++; }
try { Ctx.Ac.Move(mixed, 1, 1, copy:true); } catch (ArchicadException) { refused++; }
return new { refused, selected = Ctx.Ac.GetSelection().Count };"""
    rc, doc = _invoke(checker_dll, "run", _package(tmp_path, source), tmp_path, seed=_selection_seed())
    assert rc == 0 and doc["returned"] == {"refused": 3, "selected": 6}, doc
    assert [e["points"] for e in doc["elements"]] == [[[0, 0], [1, 1]]]
    assert any(f["code"] == "archicad_read_only" for f in doc["fidelity"])


@pytest.mark.parametrize("bad", ["duplicate", "invalid", "unknown", "repeated", "enum", "version",
                                 "details", "properties", "bounds", "index"])
def test_invalid_native_capture_fails_before_run(checker_dll: Path, tmp_path: Path, bad: str) -> None:
    seed = _selection_seed()
    capture = seed["archicad"]
    first = capture["elements"][0]
    if bad == "duplicate":
        capture["elements"][1]["elementId"]["guid"] = first["elementId"]["guid"].lower()
    elif bad == "invalid":
        first["elementId"]["guid"] = "not-a-guid"
    elif bad == "unknown":
        capture["selectedIds"].append("BB123456-7890-4000-8000-000000000000")
    elif bad == "repeated":
        capture["selectedIds"].append(first["elementId"]["guid"])
    elif bad == "enum":
        capture["coveredTypes"].append("Bogus")
    elif bad == "version":
        capture["version"] = 2
    elif bad == "details":
        first["details"] = []
    elif bad == "properties":
        first["properties"]["nested"] = {}
    elif bad == "bounds":
        first["bounds3D"]["xMin"] = 99
    elif bad == "index":
        first["floorIndex"] = 1.5
    rc, doc = _invoke(checker_dll, "run", FIXTURES / "good", tmp_path, seed=seed)
    assert rc == 1 and doc["ok"] is False and "drawing_seed.archicad" in doc["error"], doc
    assert "archicad_calls" not in doc and "elements" not in doc


def test_native_detail_cap_stays_latched(checker_dll: Path, tmp_path: Path) -> None:
    seed = _selection_seed()
    seed["archicad"]["elements"][0]["details"]["note"] = "x" * 100_000
    source = """var id = Ctx.Ac.GetElements("Opening").Single();
try { Ctx.Ac.GetDetails(Enumerable.Repeat(id, 100)); } catch (Exception) {}
return true;"""
    rc, doc = _invoke(checker_dll, "run", _package(tmp_path, source), tmp_path, seed=seed)
    assert rc == 1 and doc["error"] == "emulator_cap_exceeded", doc


def test_create_then_delete_is_not_a_read_only_preview(checker_dll: Path, tmp_path: Path) -> None:
    source = """var ids = Ctx.Ac.CreatePolylines(new[] { new[] { new Pt(2, 2), new Pt(3, 3) } });
Ctx.Ac.Delete(ids);
return new { remaining = Ctx.Ac.GetElements("PolyLine").Count };
"""
    rc, doc = _invoke(checker_dll, "run", _package(tmp_path, source), tmp_path)
    assert rc == 0 and doc["returned"]["remaining"] == 0, doc
    assert doc["elements"] == [] and doc["non_read_calls"] == 2
    with pytest.raises(AssertionError, match="non-read"):
        verify_slab_preview(doc, [], level=0, thickness=0.2)


def test_offset_grid_requires_exact_positions(checker_dll: Path, tmp_path: Path) -> None:
    source = """var rings = new[] { 1, 4 }.Select(x => new[] {
    new Pt(x, 1), new Pt(x+2, 1), new Pt(x+2, 2), new Pt(x, 2), new Pt(x, 1)
}).ToArray();
return Ctx.Ac.CreateSlabs(rings, 1.5, 0.25).Count;
"""
    rc, doc = _invoke(checker_dll, "run", _package(tmp_path, source), tmp_path)
    assert rc == 0, doc
    boxes = [(1, 1, 3, 2), (4, 1, 6, 2)]
    verify_slab_preview(doc, boxes, level=1.5, thickness=0.25)
    for wrong in [[(-3, 1, -1, 2), (-6, 1, -4, 2)], [(2, 1, 4, 2), boxes[1]]]:
        with pytest.raises(AssertionError, match="outline"):
            verify_slab_preview(doc, wrong, level=1.5, thickness=0.25)
    duplicate = dict(doc, elements=[doc["elements"][0]] * 2)
    with pytest.raises(AssertionError, match="outline"):
        verify_slab_preview(duplicate, boxes, level=1.5, thickness=0.25)
    with pytest.raises(AssertionError, match="section"):
        verify_slab_preview(doc, boxes, level=0, thickness=0.25)


def test_v18_allowlist_pure_csharp(gate_host: tuple[Path, Path], tmp_path: Path) -> None:
    dll, _ = gate_host
    good = """using System.Collections.ObjectModel;
using System.Globalization;
int sample = 42;
ReadOnlyCollection<int> ro = Array.AsReadOnly(new[] { sample });
IFormatProvider fmt = CultureInfo.InvariantCulture;
return new { name = nameof(sample), count = ro.Count, text = ro[0].ToString("D", fmt) };
"""
    rc, doc = _invoke(dll, "check", _package(tmp_path / "ok", good), tmp_path)
    assert rc == 0 and doc["ok"] is True, doc
    bad = 'return System.Globalization.CultureInfo.GetCultureInfo("en-US").Name;'
    rc_bad, doc_bad = _invoke(dll, "check", _package(tmp_path / "bad", bad), tmp_path)
    assert rc_bad == 1 and doc_bad["ok"] is False, doc_bad

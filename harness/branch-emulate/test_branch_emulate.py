"""branch-emulate build smoke: the rect-placer package validates, compiles and runs against the AutoCAD emulator.

The package check needs only Python. The emulator tests build harness/branch-emulate once per session in a temp
directory outside the repository (framework-dependent, so `dotnet <dll>` runs on any host OS; the image publishes
self-contained linux-x64), then run `branch-emulate run <pkgdir> <args.json> [--seed <seed.json>] --emulate` on a
copy of the fixture under pytest's tmp_path and parse its single JSON stdout line. They skip only when `dotnet` is
not on PATH. The compile-check test runs the real tool-check-portable (pinned Autodesk references) when
LEAF_BRANCH_COMPILE_BIN names it, as in the harness image.
"""
from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import zipfile
from collections.abc import Iterator
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
REPO = HERE.parent.parent
FIXTURE = HERE / "fixtures" / "rect-placer"
TIMEOUT_S = 600  # bounded: a cold NuGet restore plus build; a hang fails, never blocks the run.
_SOURCES = (
    "BranchEmulate.csproj", "Leaf.AutoCAD.Emulator.csproj", "Program.cs", "Emulator/AutoCadEmulator.cs",
    "Vendor/PortHost.cs", "Emulator/Geometry/Tolerance.cs", "Emulator/Geometry/Geometry2d.cs",
    "Emulator/Geometry/Geometry3d.cs", "Emulator/Geometry/GeometryBridge.cs",
)
RECT = [[100, 200], [110, 200], [110, 205], [100, 205]]
RECT_PLAN = "ADD|RECTANGLES|0,0,1|0|100,200;110,200;110,205;100,205"


def _run(cmd: list[str], cwd: Path = REPO, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=TIMEOUT_S, env=env)


def _fixture_files() -> dict[str, bytes]:
    return {path.relative_to(FIXTURE).as_posix(): path.read_bytes() for path in FIXTURE.rglob("*") if path.is_file()}


def test_fixture_passes_the_package_check() -> None:
    sys.path.insert(0, str(REPO / "server"))
    try:
        from branch_tools.package_check import check_branch_package
    finally:
        sys.path.remove(str(REPO / "server"))
    result = check_branch_package(_fixture_files(), "rect-placer", target="branch")
    assert result.ok, result.failures
    assert result.manifest["params"]["x-leaf-ui"]["mode"] == "toggle"


@pytest.fixture(scope="session")
def emulator_dll() -> Iterator[Path]:
    if shutil.which("dotnet") is None:
        pytest.skip("dotnet is not on PATH")
    tmp = Path(tempfile.mkdtemp(prefix="branch-emulate-"))
    try:
        src = tmp / "src"
        for name in _SOURCES:
            (src / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(HERE / name, src / name)
        project = src / "BranchEmulate.csproj"
        compile_dir = f"-p:BranchCompileDir={(REPO / 'harness' / 'branch-compile').as_posix()}/"
        restore = _run(["dotnet", "restore", str(project), compile_dir], cwd=src)
        assert restore.returncode == 0, restore.stdout + restore.stderr
        out = tmp / "bin"
        build = _run([
            "dotnet", "build", str(project), "-c", "Release", "--no-restore", "-o", str(out), compile_dir,
            "-p:SelfContained=false", "-p:UseAppHost=false", "-p:RollForward=Major",
        ], cwd=src)
        assert build.returncode == 0, build.stdout + build.stderr
        dll = out / "branch-emulate.dll"
        assert dll.is_file(), f"missing {dll}"
        yield dll
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _emulate(dll: Path, tmp_path: Path, args: dict, seed: dict | None = None, main: str | None = None) -> tuple[int, dict]:
    pkg = tmp_path / "pkg"
    shutil.copytree(FIXTURE, pkg)
    if main is not None:
        (pkg / "main.csx").write_text(main, encoding="utf-8")
    (pkg / "_args.json").write_text(json.dumps(args), encoding="utf-8")
    cmd = ["dotnet", str(dll), "run", str(pkg), str(pkg / "_args.json")]
    if seed is not None:
        (pkg / "_seed.json").write_text(json.dumps(seed), encoding="utf-8")
        cmd += ["--seed", str(pkg / "_seed.json")]
    proc = _run(cmd + ["--emulate"])
    lines = [line for line in proc.stdout.splitlines() if line.strip()]
    assert len(lines) == 1, f"expected one JSON line, got {proc.stdout!r} stderr={proc.stderr!r}"
    return proc.returncode, json.loads(lines[0])


def test_rect_placer_runs_and_places_a_closed_rectangle(emulator_dll: Path, tmp_path: Path) -> None:
    rc, doc = _emulate(emulator_dll, tmp_path, {"width": 10, "height": 5, "point": [100, 200]})
    assert rc == 0 and doc["ok"] is True, doc
    assert doc["mode"] == "emulate" and doc["tool"] == "rect-placer" and doc["version"] == "1.0.0"
    (rect,) = doc["elements"]
    assert rect["type"] == "Polyline" and rect["layer"] == "RECTANGLES" and rect["closed"] is True
    assert rect["points"] == RECT
    assert doc["delta"] == {"created": [rect["handle"]], "updated": [], "erased": []}
    assert doc["plan_lines"] == [RECT_PLAN]
    assert doc["returned"] == {"placed": 1, "at": [100.0, 200.0]}
    assert doc["fidelity"][0]["code"] == "emulated_host"


def test_seeded_drawing_is_visible_and_left_out_of_the_output(emulator_dll: Path, tmp_path: Path) -> None:
    seed = {"layers": [{"name": "RECTANGLES", "color": 1}],
            "polylines": [{"handle": "1F", "layer": "RECTANGLES", "points": [[0, 0], [5, 0], [5, 5]], "closed": True}]}
    rc, doc = _emulate(emulator_dll, tmp_path, {"point": [100, 200]}, seed)
    assert rc == 0 and doc["ok"] is True, doc
    (rect,) = doc["elements"]
    assert rect["handle"] != "1F" and rect["color"] == "#ff0000"


def test_runtime_error_fails_closed_with_a_code(emulator_dll: Path, tmp_path: Path) -> None:
    rc, doc = _emulate(emulator_dll, tmp_path, {"point": [1, 2]}, main='throw new System.InvalidOperationException("boom");\n')
    assert rc == 1 and doc["ok"] is False and doc["error"] == "script_error", doc
    assert any("boom" in line for line in doc["log"])


def test_rect_placer_compiles_against_the_real_autocad_references(tmp_path: Path) -> None:
    checker = os.environ.get("LEAF_BRANCH_COMPILE_BIN")
    if not checker:
        pytest.skip("LEAF_BRANCH_COMPILE_BIN (tool-check-portable) is not set")
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for path, data in sorted(_fixture_files().items()):
            archive.writestr(f"rect-placer/{path}", data)
    package = tmp_path / "rect-placer.zip"
    package.write_bytes(buffer.getvalue())
    env = dict(os.environ)
    if os.environ.get("LEAF_BRANCH_COMPILE_REFS"):
        env["NUGET_PACKAGES"] = os.environ["LEAF_BRANCH_COMPILE_REFS"]
    proc = _run([checker, "--package", str(package)], env=env)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert json.loads(proc.stdout.strip().splitlines()[-1])["decision"] == "accept"


def test_server_reuses_compiled_script_and_isolates_runs(emulator_dll: Path, tmp_path: Path) -> None:
    pkg = tmp_path / "pkg"
    shutil.copytree(FIXTURE, pkg)
    proc = subprocess.Popen(["dotnet", str(emulator_dll), "--server", "--max-requests", "3"],
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        assert json.loads(proc.stdout.readline()) == {"ready": True, "protocol": 1}
        for point in ([100, 200], [200, 300], [300, 400]):
            (pkg / "_args.json").write_text(json.dumps({"point": point}), encoding="utf-8")
            proc.stdin.write(json.dumps({"dir": str(pkg), "argsPath": str(pkg / "_args.json")}) + "\n")
            proc.stdin.flush()
            doc = json.loads(proc.stdout.readline())
            assert doc["ok"] is True and doc["mode"] == "emulate", doc
            assert len(doc["elements"]) == 1
            assert doc["elements"][0]["points"] == [point, [point[0] + 10, point[1]],
                                                       [point[0] + 10, point[1] + 5], [point[0], point[1] + 5]]
        assert proc.wait(timeout=5) == 0
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


def test_server_survives_script_error_and_exits_on_eof(emulator_dll: Path, tmp_path: Path) -> None:
    bad = tmp_path / "bad"
    good = tmp_path / "good"
    shutil.copytree(FIXTURE, bad)
    shutil.copytree(FIXTURE, good)
    (bad / "main.csx").write_text('throw new System.InvalidOperationException("boom");\n', encoding="utf-8")
    proc = subprocess.Popen(["dotnet", str(emulator_dll), "--server"], stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        assert json.loads(proc.stdout.readline()) == {"ready": True, "protocol": 1}
        for pkg, expected in ((bad, False), (good, True)):
            (pkg / "_args.json").write_text(json.dumps({"point": [1, 2]}), encoding="utf-8")
            proc.stdin.write(json.dumps({"dir": str(pkg), "argsPath": str(pkg / "_args.json")}) + "\n")
            proc.stdin.flush()
            assert json.loads(proc.stdout.readline())["ok"] is expected
        proc.stdin.close()
        assert proc.wait(timeout=5) == 0
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


def test_server_idle_exit_and_bad_flags(emulator_dll: Path) -> None:
    proc = subprocess.Popen(["dotnet", str(emulator_dll), "--server", "--idle-ms", "250"],
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    assert json.loads(proc.stdout.readline()) == {"ready": True, "protocol": 1}
    assert proc.wait(timeout=5) == 0
    invalid = _run(["dotnet", str(emulator_dll), "--server", "--emulate"])
    assert invalid.returncode == 2 and json.loads(invalid.stdout)["error"] == "usage"


def test_geometry_onramp_compiles_and_runs(emulator_dll: Path, tmp_path: Path) -> None:
    main = """
using Autodesk.AutoCAD.Geometry;
using Autodesk.AutoCAD.DatabaseServices;
var tol = Tolerance.Global;
var rotated = Matrix2d.Rotation(System.Math.PI / 2, Point2d.Origin) * new Point2d(1, 0);
var a = new LineSegment2d(new Point2d(0, 0), new Point2d(2, 2));
var b = new LineSegment2d(new Point2d(0, 2), new Point2d(2, 0));
var hit = a.IntersectWith(b);
var ext2 = new Extents2d(new Point2d(0, 0), new Point2d(2, 2));
var ext3 = new Extents3d(new Point3d(0, 0, 0), new Point3d(2, 2, 2));
var matrix = Matrix3d.PlaneToWorld(Vector3d.ZAxis);
var roundTrip = matrix.Inverse() * (matrix * new Point3d(3, 4, 5));
return new { tolerance = tol.EqualPoint > 0, rotation = rotated.Y,
    intersection = hit[0].X, width = ext2.MaxPoint.X - ext2.MinPoint.X,
    depth = ext3.MaxPoint.Z - ext3.MinPoint.Z, roundTrip = roundTrip.Z };
"""
    rc, doc = _emulate(emulator_dll, tmp_path, {"point": [1, 2]}, main=main)
    assert rc == 0 and doc["ok"] is True, doc
    assert doc["returned"] == {
        "tolerance": True, "rotation": 1.0, "intersection": 1.0,
        "width": 2.0, "depth": 2.0, "roundTrip": 5.0,
    }


def test_port_serializer_tuple_and_nonfinite_result(emulator_dll: Path, tmp_path: Path) -> None:
    (tmp_path / "tuple").mkdir()
    (tmp_path / "nonfinite").mkdir()
    rc, doc = _emulate(emulator_dll, tmp_path / "tuple", {"point": [1, 2]},
                       main='return (1, "ok", new[] { 2.5, 3.5 });\n')
    assert rc == 0 and doc["returned"] == [1, "ok", [2.5, 3.5]], doc
    rc, doc = _emulate(emulator_dll, tmp_path / "nonfinite", {"point": [1, 2]},
                       main="return double.NaN;\n")
    assert rc == 0 and doc["ok"] is True and doc["returned"] is None, doc
    assert any(note["code"] == "returned_unserializable" for note in doc["fidelity"])


@pytest.mark.parametrize(("points_key", "position_key"), [("points", "position"), ("pts", "pt")])
def test_seed_key_compatibility_and_blank_insert_name(
    emulator_dll: Path, tmp_path: Path, points_key: str, position_key: str,
) -> None:
    seed = {
        "polylines": [{"handle": "1F", points_key: [[0, 0], [5, 0], [5, 5]]}],
        "inserts": [{"name": " ", position_key: [1, 2]}, {"name": "PANEL", position_key: [3, 4]}],
    }
    rc, doc = _emulate(emulator_dll, tmp_path, {"point": [100, 200]}, seed)
    assert rc == 0 and doc["ok"] is True, doc
    assert len(doc["elements"]) == 1

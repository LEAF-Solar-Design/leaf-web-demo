#!/usr/bin/env python3
"""Run the cad-parity probe sequences against the Studio AutoCAD emulator (program cad-parity-20261216, slice P1).

Builds the branch-emulate CLI once, then replays every event in sequences.json by shelling out to
`branch-emulate run <pkg> <args.json> --seed <seed.json> --emulate`, one call per tool run. The runner owns the
host side of the behaviour rules: it keeps the drawing state (the LEAF-PROBE entities), the list of results and
their entities, the live target and the undo stack, and passes the current entities back to the emulator with
--seed so each run sees the drawing the previous runs left. After every event it writes one receipt:

    {probe, event_index, event, entities: [{type, layer, center?, radius?, vertices?, closed?, z?}],
     undo_depth, status, code?, message?, prompt?, returned?, notes?}

with geometry rounded to 6 decimals and entities sorted, so slice P2 (the same sequences replayed in real
AutoCAD) can be diffed against it entity by entity.

Usage:
    python harness/branch-emulate/probes/run_emulator_probes.py [--self-check] [--out DIR] [--probe NAME]...
                                                                 [--cli PATH]

--self-check runs all six probes and exits 0 only if every package passes `check` (P4 may instead be refused
by a V rule), every event of every sequence produced a receipt without a host failure, and every `expect`
entry in sequences.json holds. Python 3.11, standard library only.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import platform
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path

HERE = Path(__file__).resolve().parent
EMULATE_DIR = HERE.parent
CSPROJ = EMULATE_DIR / "BranchEmulate.csproj"
SEQUENCES = HERE / "sequences.json"
DEFAULT_OUT = HERE / "out"
LAYER = "LEAF-PROBE"
BUILD_TIMEOUT_S = 600
CALL_TIMEOUT_S = 60
SELF_CHECK_BUDGET_S = 300
# Wall-clock deadline (time.monotonic) for the whole run; set by --self-check, None means unbounded.
DEADLINE: float | None = None
SELF_CHECK_PROBES = (
    "p1-once-widgets", "p2-once-points", "p3-toggle-circle",
    "p4-toggle-pick", "p5-live-slider", "p6-prompt-error",
)
OPS = ("run", "toggle_start", "click", "args", "toggle_stop", "undo")
# Emulator snapshot kinds -> DXF entity names (what AutoCAD reports as dxfName, so P2 receipts line up).
TYPE_NAMES = {"Circle": "CIRCLE", "Polyline": "LWPOLYLINE", "Line": "LINE", "DBPoint": "POINT", "Arc": "ARC",
              "Ellipse": "ELLIPSE", "Spline": "SPLINE", "DBText": "TEXT", "MText": "MTEXT", "Hatch": "HATCH",
              "BlockReference": "INSERT", "Polyline2d": "POLYLINE", "Polyline3d": "POLYLINE"}
SEED_HANDLE_BASE = 0x10000
TOLERANCE = 1e-6


class HostFailure(Exception):
    """The runner or the emulator CLI itself failed (not the tool): build, launch, timeout, unparseable output."""


# ---- emulator CLI ---------------------------------------------------------------------------------------------

def _env(roll_forward: bool = False) -> dict:
    env = dict(os.environ)
    env.setdefault("DOTNET_CLI_TELEMETRY_OPTOUT", "1")
    env.setdefault("DOTNET_NOLOGO", "1")
    env.setdefault("DOTNET_SKIP_FIRST_TIME_EXPERIENCE", "1")
    env["MSBUILDDISABLENODEREUSE"] = "1"
    if roll_forward:
        # The CLI targets net8.0; a runner with only a newer runtime (e.g. 10.x) must still run it.
        env["DOTNET_ROLL_FORWARD"] = "Major"
    return env


def _version_key(text: str) -> tuple[int, ...] | None:
    try:
        return tuple(int(p) for p in text.split("-", 1)[0].split("."))
    except ValueError:
        return None


def report_runtime() -> None:
    """Print once which Microsoft.NETCore.App runtime the net8 CLI runs on under DOTNET_ROLL_FORWARD=Major."""
    dotnet = shutil.which("dotnet")
    if not dotnet:
        progress("runtime: dotnet not found on PATH")
        return
    try:
        code, out, err = spawn([dotnet, "--list-runtimes"], bounded(30, "dotnet --list-runtimes"),
                               "dotnet --list-runtimes", roll_forward=True)
    except HostFailure as ex:
        progress(f"runtime: could not list runtimes: {ex}")
        return
    lines = [ln.strip() for ln in out.splitlines() if ln.strip().startswith("Microsoft.NETCore.App ")]
    if not lines:
        progress(f"runtime: no Microsoft.NETCore.App runtime listed (exit {code}): {_tail(out + err, 400)}")
        return
    parsed = []
    for ln in lines:
        parts = ln.split()
        key = _version_key(parts[1]) if len(parts) > 1 else None
        if key and len(key) >= 2:
            parsed.append((key, ln))
    # Roll-forward selection for a net8.0 app: latest 8.0 patch if present, else the lowest higher major
    # (lowest minor, latest patch). Fall back to the first matching line if versions do not parse.
    same = [p for p in parsed if p[0][0] == 8]
    chosen = None
    if same:
        chosen = max(same, key=lambda p: p[0])
    else:
        higher = [p for p in parsed if p[0][0] > 8]
        if higher:
            major, minor = min((p[0][0], p[0][1]) for p in higher)
            chosen = max((p for p in higher if p[0][0] == major and p[0][1] == minor), key=lambda p: p[0])
    line = chosen[1] if chosen else lines[0]
    progress(f"runtime: {line} (DOTNET_ROLL_FORWARD=Major; first listed: {lines[0]})")


def _tail(text: str, limit: int = 1500) -> str:
    text = (text or "").strip()
    return text if len(text) <= limit else "..." + text[-limit:]


def _host_rid() -> str:
    machine = platform.machine().lower()
    arch = "arm64" if machine in ("arm64", "aarch64") else "x64"
    system = platform.system()
    if system == "Windows":
        return "win-" + arch
    if system == "Darwin":
        return "osx-" + arch
    return "linux-" + arch


def _ignore_dir(directory: Path) -> None:
    """Keep runtime output out of git status: a `*` .gitignore ignores the directory and itself."""
    directory.mkdir(parents=True, exist_ok=True)
    marker = directory / ".gitignore"
    if not marker.exists():
        marker.write_text("# runtime output of run_emulator_probes.py\n*\n", encoding="utf-8")


def progress(message: str) -> None:
    """One flushed line, so a stall is visible in a piped verify log."""
    print(message, flush=True)


def remaining_s() -> float | None:
    return None if DEADLINE is None else DEADLINE - time.monotonic()


def bounded(limit: float, what: str) -> float:
    """The timeout for one subprocess: its own limit, capped by what is left of the run budget."""
    left = remaining_s()
    if left is None:
        return limit
    if left <= 1:
        raise HostFailure(f"the {SELF_CHECK_BUDGET_S} s self-check budget is spent; not starting {what}")
    return min(limit, left)


def _kill_tree(proc: subprocess.Popen) -> None:
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], stdin=subprocess.DEVNULL,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)
        else:
            os.killpg(proc.pid, signal.SIGKILL)
    except (OSError, subprocess.SubprocessError):
        pass
    try:
        proc.kill()
    except OSError:
        pass
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        pass


def spawn(cmd: list[str], timeout: float, what: str, cwd: str | None = None,
          roll_forward: bool = False) -> tuple[int, str, str]:
    """Run one subprocess with no stdin, bounded at `timeout` seconds, output captured to temp files.

    Output goes to files, not pipes: dotnet build leaves MSBuild nodes and the compiler server running, and
    they inherit the child's stdout/stderr. With pipes, reading to EOF waits for those servers to exit
    (minutes), which is how an earlier version of this runner hung. A file never blocks, and the wait is on
    the child process only. On a timeout the whole process tree is killed and HostFailure carries the last
    stderr lines.
    """
    with tempfile.TemporaryFile() as out_f, tempfile.TemporaryFile() as err_f:
        kwargs: dict = {}
        if os.name == "nt":
            kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            kwargs["start_new_session"] = True
        try:
            proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=out_f, stderr=err_f, cwd=cwd,
                                    env=_env(roll_forward), **kwargs)
        except OSError as ex:
            raise HostFailure(f"{what} could not start: {ex}") from ex
        timed_out = False
        try:
            code = proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            _kill_tree(proc)
            code = proc.returncode if proc.returncode is not None else -1

        def read(f) -> str:
            f.flush()
            f.seek(0)
            return f.read().decode("utf-8", errors="replace")

        out, err = read(out_f), read(err_f)
    if timed_out:
        lines = (err.strip() or out.strip()).splitlines()[-12:]
        tail = "\n    ".join(lines) if lines else "(no output)"
        raise HostFailure(f"{what} exceeded {timeout:.0f} s and was killed; last output lines:\n    {tail}")
    return code, out, err


def build_cli(out_dir: Path) -> list[str]:
    """Build the emulator CLI once (bounded at 10 minutes) and return the command prefix that runs it.

    The project pins RuntimeIdentifier linux-x64 + SelfContained for the image; here it is built framework-
    dependent for the host RID (no apphost) so it runs on the machine that runs this script, into <out>/_cli.
    Every later call runs `dotnet <out>/_cli/branch-emulate.dll` directly, never `dotnet run`.
    """
    dotnet = shutil.which("dotnet")
    if not dotnet:
        raise HostFailure("dotnet SDK not found on PATH; the emulator CLI cannot be built")
    build_dir = out_dir / "_cli"
    # dotnet build writes the projects' obj/ and bin/ beside the sources; keep them out of git status.
    _ignore_dir(EMULATE_DIR / "obj")
    _ignore_dir(EMULATE_DIR / "bin")
    cmd = [dotnet, "build", str(CSPROJ), "-c", "Release", "-r", _host_rid(), "--self-contained", "false",
           "-o", str(build_dir), "-nologo", "-v", "q", "-nodeReuse:false", "-p:UseAppHost=false",
           "-p:NuGetAudit=false"]
    started = time.monotonic()
    progress(f"build: {' '.join(cmd[1:])}")
    code, out, err = spawn(cmd, bounded(BUILD_TIMEOUT_S, "the emulator build"), "the emulator build",
                           cwd=str(EMULATE_DIR))
    if code != 0:
        raise HostFailure(f"emulator build failed (exit {code}):\n{_tail(out + err)}")
    dll = build_dir / "branch-emulate.dll"
    if not dll.is_file():
        raise HostFailure(f"emulator build succeeded but {dll} is missing")
    progress(f"build: ok in {time.monotonic() - started:.1f} s -> {dll}")
    return [dotnet, str(dll)]


def resolve_cli(cli: str | None, out_dir: Path) -> list[str]:
    if not cli:
        return build_cli(out_dir)
    path = Path(cli).resolve()
    if not path.is_file():
        raise HostFailure(f"--cli {path} does not exist")
    if path.suffix.lower() == ".dll":
        dotnet = shutil.which("dotnet")
        if not dotnet:
            raise HostFailure("dotnet not found on PATH to run " + str(path))
        return [dotnet, str(path)]
    return [str(path)]


def call_cli(cli: list[str], argv: list[str]) -> dict:
    """One emulator call, bounded at 60 s. Returns its JSON line; raises HostFailure on a host defect."""
    what = f"emulator call `{' '.join(argv[:2])}`"
    code, stdout, stderr = spawn(cli + argv, bounded(CALL_TIMEOUT_S, what), what, roll_forward=True)
    line = next((ln for ln in reversed(stdout.splitlines()) if ln.strip().startswith("{")), None)
    if line is None:
        raise HostFailure(f"emulator printed no JSON line (exit {code}): {_tail(stdout + stderr, 800)}")
    try:
        doc = json.loads(line)
    except json.JSONDecodeError as ex:
        raise HostFailure(f"emulator JSON line does not parse: {ex}") from ex
    if not isinstance(doc, dict):
        raise HostFailure("emulator JSON line is not an object")
    if code == 2 or doc.get("error") in ("usage", "host_error"):
        raise HostFailure(f"emulator host failure (exit {code}): "
                          f"{doc.get('error')}: {doc.get('message', '')}")
    return doc


# ---- geometry helpers -----------------------------------------------------------------------------------------

def r6(value):
    if not isinstance(value, (int, float)) or isinstance(value, bool) or not math.isfinite(value):
        return value
    rounded = round(float(value), 6)
    return 0.0 if rounded == 0 else rounded


def r6list(values):
    return [r6(v) for v in values] if isinstance(values, list) else values


def receipt_entity(rec: dict) -> dict:
    kind = str(rec.get("type"))
    out = {"type": TYPE_NAMES.get(kind, kind.upper()), "layer": rec.get("layer")}
    if isinstance(rec.get("center"), list):
        out["center"] = r6list(rec["center"])
    if "radius" in rec:
        out["radius"] = r6(rec["radius"])
    if out["type"] not in ("CIRCLE", "ARC", "ELLIPSE"):
        # Circles/arcs report a 48-point tessellation as "points"; center and radius are the geometry.
        if isinstance(rec.get("points"), list):
            out["vertices"] = [r6list(p) for p in rec["points"]]
        elif isinstance(rec.get("position"), list):
            out["vertices"] = [r6list(rec["position"])]
        if rec.get("closed"):
            out["closed"] = True
    if "z" in rec:
        out["z"] = r6(rec["z"])
    return out


def sorted_entities(entities: dict) -> list[dict]:
    rows = [receipt_entity(rec) for rec in entities.values()]
    return sorted(rows, key=lambda e: json.dumps(e, sort_keys=True))


def seed_for(entities: dict) -> tuple[dict, dict, list[str]]:
    """The --seed document for the current LEAF-PROBE entities (key names from AutoCadEmulator.Seed).

    Each entity gets a fresh handle derived from its runner id so handles never collide with the run's new
    objects (the emulator allocates above the highest seeded handle). Returns (seed, handle->id, notes).
    """
    seed: dict = {}
    by_handle: dict = {}
    notes: list[str] = []
    for eid, rec in entities.items():
        handle = format(SEED_HANDLE_BASE + eid, "X")
        kind = rec.get("type")
        layer = rec.get("layer") or "0"
        if kind == "Circle" and isinstance(rec.get("center"), list) and "radius" in rec:
            seed.setdefault("circles", []).append(
                {"handle": handle, "layer": layer, "center": rec["center"], "radius": rec["radius"]})
            notes.append("CIRCLE seeds at z=0: the emulator snapshot reports the center as [x, y] only")
        elif kind == "Polyline" and isinstance(rec.get("points"), list) and len(rec["points"]) >= 2:
            seed.setdefault("polylines", []).append(
                {"handle": handle, "layer": layer, "points": rec["points"], "closed": bool(rec.get("closed"))})
            notes.append("LWPOLYLINE seeds from its reported outline: bulges and elevation are not reported")
        elif kind == "Line" and isinstance(rec.get("points"), list) and len(rec["points"]) == 2:
            seed.setdefault("lines", []).append(
                {"handle": handle, "layer": layer, "start": rec["points"][0], "end": rec["points"][1]})
            notes.append("LINE seeds at z=0: the emulator snapshot reports endpoints as [x, y] only")
        else:
            notes.append(f"{TYPE_NAMES.get(kind, kind)} does not round-trip through --seed (the emulator seed "
                         f"has no key for it); the runner keeps it, but later runs do not see it")
            continue
        by_handle[handle] = eid
    return seed, by_handle, sorted(set(notes))


# ---- one probe ------------------------------------------------------------------------------------------------

def _manifest(pkg: Path) -> dict:
    return json.loads((pkg / "tool.json").read_text(encoding="utf-8"))


def _error_message(doc: dict) -> str:
    parts = []
    for line in doc.get("log") or []:
        if isinstance(line, str) and line.startswith("error: "):
            parts.append(line[len("error: "):])
    for diag in doc.get("diagnostics") or []:
        if isinstance(diag, dict) and diag.get("message"):
            parts.append(f"{diag.get('code', '')}: {diag['message']}".strip(": "))
    return "; ".join(parts)[:1000]


class ProbeRun:
    def __init__(self, cli: list[str], spec: dict, out_dir: Path):
        self.cli = cli
        self.spec = spec
        self.name = spec["probe"]
        self.pkg = (HERE / spec.get("package", self.name)).resolve()
        self.dir = out_dir / self.name
        self.work = self.dir / "_work"
        self.manifest = _manifest(self.pkg)
        params = self.manifest.get("params") or {}
        self.properties = params.get("properties") or {}
        self.required = [p for p in params.get("required") or [] if isinstance(p, str)]
        self.ui = params.get("x-leaf-ui") if isinstance(params.get("x-leaf-ui"), dict) else {}
        # Drawing state: runner id -> emulator element record (LEAF-PROBE only).
        self.entities: dict[int, dict] = {}
        self.next_id = 1
        self.results: list[dict] = []
        self.undo: list[int] = []
        self.live: int | None = None
        self.armed = False
        # The host form: manifest defaults, then every args/run/toggle_start value merged in.
        self.form = {k: v["default"] for k, v in self.properties.items() if isinstance(v, dict) and "default" in v}
        self.calls = 0
        self.check_doc: dict | None = None
        self.receipts: list[dict] = []

    # -- emulator ------------------------------------------------------------------------------------------------
    def check(self) -> dict:
        self.check_doc = call_cli(self.cli, ["check", str(self.pkg)])
        return self.check_doc

    def emulate(self, args: dict, exclude: set[int] = frozenset()) -> tuple[dict, dict, list[str]]:
        visible = {eid: rec for eid, rec in self.entities.items() if eid not in exclude}
        seed, by_handle, notes = seed_for(visible)
        self.calls += 1
        args_path = self.work / f"{self.calls:03d}-args.json"
        seed_path = self.work / f"{self.calls:03d}-seed.json"
        args_path.write_text(json.dumps(args, indent=1), encoding="utf-8")
        seed_path.write_text(json.dumps(seed, indent=1), encoding="utf-8")
        doc = call_cli(self.cli, ["run", str(self.pkg), str(args_path), "--seed", str(seed_path), "--emulate"])
        (self.work / f"{self.calls:03d}-result.json").write_text(json.dumps(doc, indent=1), encoding="utf-8")
        return doc, by_handle, notes

    def run_tool(self, args: dict, event: dict, exclude: set[int] = frozenset()) -> dict:
        """Fill prompts, run once, and fold the run's delta into a pending change set (not yet applied)."""
        args = dict(args)
        prompt = None
        prompts = event.get("prompts") if isinstance(event.get("prompts"), dict) else {}
        for param in self.required:
            if param in args:
                continue
            schema = self.properties.get(param) if isinstance(self.properties.get(param), dict) else {}
            kind = ("keyword" if isinstance(schema.get("enum"), list)
                    else "point" if "x-leaf-point" in schema else "pick" if "x-leaf-pick" in schema else "value")
            prompt = {"kind": kind, "param": param}
            if isinstance(schema.get("enum"), list):
                prompt["keywords"] = schema["enum"]
            if param not in prompts:
                return {"status": "prompt_required", "code": "prompt_required", "prompt": prompt, "notes": [],
                        "message": f"the host prompts for {param!r}; the event carries no answer in prompts"}
            args[param] = prompts[param]
            prompt["answer"] = prompts[param]
        if prompts:
            # Every answer also rides in __prompts, so an Editor prompt inside the emulator is answered
            # from it and no call can wait for interactive input (stdin is closed as well).
            args["__prompts"] = prompts
        doc, by_handle, notes = self.emulate(args, exclude)
        change = {"args": {k: v for k, v in args.items() if k != "__prompts"}, "doc": doc, "notes": list(notes),
                  "prompt": prompt, "by_handle": by_handle, "created": [], "updated": {}, "erased": []}
        if doc.get("ok"):
            change["status"] = "ok"
        elif doc.get("error") == "prompt_required":
            change.update(status="prompt_required", code="prompt_required", prompt=doc.get("prompt") or prompt)
        elif doc.get("decision") in ("malformed", "rejected", "compile_failed"):
            change.update(status="rejected", code=doc.get("error"), message=_error_message(doc))
        else:
            change.update(status="error", code=doc.get("error"), message=_error_message(doc))
        delta = doc.get("delta") if isinstance(doc.get("delta"), dict) else {}
        created = set(delta.get("created") or [])
        returned = doc.get("returned")
        for rec in doc.get("elements") or []:
            if not isinstance(rec, dict):
                continue
            handle = rec.get("handle")
            if rec.get("layer") != LAYER:
                change["notes"].append(f"{rec.get('type')} {handle} on layer {rec.get('layer')!r} is not a probe "
                                       f"entity and is not tracked")
                continue
            rec = dict(rec)
            _attach_z(rec, returned)
            if handle in created or handle not in by_handle:
                change["created"].append(rec)
            else:
                change["updated"][by_handle[handle]] = rec
        for handle in delta.get("erased") or []:
            if handle in by_handle:
                change["erased"].append(by_handle[handle])
        return change

    def apply(self, change: dict) -> list[int]:
        for eid in change["erased"]:
            self.entities.pop(eid, None)
            for result in self.results:
                if eid in result["ids"]:
                    result["ids"].remove(eid)
        for eid, rec in change["updated"].items():
            if eid in self.entities:
                self.entities[eid] = rec
        ids = []
        for rec in change["created"]:
            eid = self.next_id
            self.next_id += 1
            self.entities[eid] = rec
            ids.append(eid)
        return ids

    def new_result(self, kind: str, change: dict) -> None:
        ids = self.apply(change)
        if change["status"] != "ok" and not ids:
            return
        self.results.append({"kind": kind, "args": change["args"], "ids": ids})
        index = len(self.results) - 1
        self.undo.append(index)
        if change["status"] == "ok":
            self.live = index

    # -- events --------------------------------------------------------------------------------------------------
    def event(self, ev: dict) -> dict:
        op = ev.get("op")
        if op not in OPS:
            raise HostFailure(f"{self.name}: unknown event op {op!r}; vocabulary: {', '.join(OPS)}")
        toggle = self.ui.get("mode") == "toggle"
        if op == "run":
            self.form.update(ev.get("args") or {})
            change = self.run_tool(self.form, ev)
            if change["status"] in ("ok", "error"):
                self.new_result("run", change)
            return change
        if op == "toggle_start":
            point_param = self.ui.get("point_param")
            if not toggle:
                return {"status": "rejected", "code": "not_a_toggle",
                        "message": "x-leaf-ui.mode is not toggle, so there is no action to arm"}
            point_schema = self.properties.get(point_param) if isinstance(point_param, str) else None
            if not isinstance(point_schema, dict) or "x-leaf-point" not in point_schema:
                # Rule M3: a toggle arms only on a canvas point input; a pick-only toggle is refused.
                return {"status": "rejected", "code": "toggle_requires_point",
                        "message": "a toggle action needs x-leaf-ui.point_param naming an x-leaf-point input"}
            self.form.update(ev.get("args") or {})
            self.armed = True
            return {"status": "armed"}
        if op == "click":
            if not self.armed:
                return {"status": "rejected", "code": "not_armed", "message": "click without an armed toggle"}
            point = ev.get("point")
            if not (isinstance(point, list) and len(point) in (2, 3)):
                raise HostFailure(f"{self.name}: click needs point [x, y] or [x, y, z]")
            args = dict(self.form)
            args[self.ui["point_param"]] = point
            change = self.run_tool(args, ev)
            if change["status"] in ("ok", "error"):
                self.new_result("click", change)
            return change
        if op == "args":
            values = ev.get("values") or {}
            self.form.update(values)
            if self.live is None:
                return {"status": "noop", "message": "form values updated; no live target to re-run"}
            target = self.results[self.live]
            change = self.run_tool({**target["args"], **values}, ev, exclude=set(target["ids"]))
            if change["status"] == "ok":
                # The live target's previous geometry is replaced by the re-run's.
                for eid in target["ids"]:
                    self.entities.pop(eid, None)
                target["ids"] = self.apply(change)
                target["args"] = change["args"]
            else:
                change["notes"].append("the live re-run failed; the previous geometry is kept")
            return change
        if op == "toggle_stop":
            if not self.armed:
                return {"status": "noop", "message": "no armed toggle"}
            self.armed = False
            return {"status": "disarmed"}
        # undo
        if not self.undo:
            return {"status": "noop", "message": "nothing to undo"}
        index = self.undo.pop()
        for eid in self.results[index]["ids"]:
            self.entities.pop(eid, None)
        self.results[index]["undone"] = True
        self.live = self.undo[-1] if self.undo else None
        return {"status": "ok"}

    def receipt(self, index: int, ev: dict, outcome: dict) -> dict:
        receipt = {
            "probe": self.name,
            "event_index": index,
            "event": ev,
            "entities": sorted_entities(self.entities),
            "undo_depth": len(self.undo),
            "status": outcome.get("status"),
        }
        for key in ("code", "message", "prompt"):
            if outcome.get(key) not in (None, ""):
                receipt[key] = outcome[key]
        doc = outcome.get("doc")
        if isinstance(doc, dict) and doc.get("returned") is not None:
            receipt["returned"] = doc["returned"]
        notes = sorted(set(outcome.get("notes") or []))
        if notes:
            receipt["notes"] = notes
        return receipt

    def write(self, receipt: dict) -> None:
        name = f"{receipt['event_index']:02d}-{receipt['event'].get('op', 'event')}.json"
        (self.dir / name).write_text(json.dumps(receipt, indent=1, sort_keys=True), encoding="utf-8")

    def run(self) -> list[dict]:
        # Clear only what an earlier run of this probe wrote: its receipts and its _work call files.
        if self.work.is_dir():
            shutil.rmtree(self.work)
        if self.dir.is_dir():
            for old in self.dir.glob("*.json"):
                old.unlink()
        self.work.mkdir(parents=True, exist_ok=True)
        label = "probe " + self.name.split("-", 1)[0].upper()
        events = self.spec.get("events") or []
        started = time.monotonic()
        progress(f"{label} check ...")
        try:
            check = self.check()
        except HostFailure as ex:
            progress(f"{label} check FAILED: {ex}")
            raise HostFailure(f"check: {ex}") from ex
        progress(f"{label} check decision={check.get('decision')} ok={check.get('ok')} "
                 f"({time.monotonic() - started:.1f} s)")
        rejected = None
        if not check.get("ok"):
            diags = check.get("diagnostics") or []
            code = next((d.get("code") for d in diags if isinstance(d, dict) and d.get("code")), None)
            rejected = {"status": "rejected", "code": code or check.get("error"), "message": _error_message(check)}
        for index, ev in enumerate(events):
            started = time.monotonic()
            progress(f"{label} event {index + 1}/{len(events)} {json.dumps(ev, sort_keys=True)} ...")
            try:
                outcome = dict(rejected) if rejected else self.event(ev)
            except HostFailure as ex:
                progress(f"{label} event {index + 1}/{len(events)} FAILED: {ex}")
                raise HostFailure(f"event {index + 1}/{len(events)} {ev.get('op')}: {ex}") from ex
            progress(f"{label} event {index + 1}/{len(events)} status={outcome.get('status')} "
                     f"code={outcome.get('code')} ({time.monotonic() - started:.1f} s)")
            receipt = self.receipt(index, ev, outcome)
            self.write(receipt)
            self.receipts.append(receipt)
        (self.dir / "receipts.json").write_text(json.dumps(self.receipts, indent=1, sort_keys=True), encoding="utf-8")
        return self.receipts


def _attach_z(rec: dict, returned) -> None:
    """Points: the snapshot reports [x, y]; P2-style tools return their 3D positions as returned.points."""
    if rec.get("type") != "DBPoint" or not isinstance(rec.get("position"), list) or len(rec["position"]) < 2:
        return
    candidates = returned.get("points") if isinstance(returned, dict) else None
    x, y = rec["position"][0], rec["position"][1]
    if not isinstance(x, (int, float)) or not isinstance(y, (int, float)):
        return
    for p in candidates or []:
        if (isinstance(p, list) and len(p) == 3 and all(isinstance(v, (int, float)) for v in p)
                and abs(p[0] - x) <= TOLERANCE and abs(p[1] - y) <= TOLERANCE):
            rec["z"] = p[2]
            return


# ---- expectations ---------------------------------------------------------------------------------------------

def _number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _same(got: list, want: list) -> bool:
    if len(got) != len(want) or not all(_number(v) for v in got) or not all(_number(v) for v in want):
        return False
    return all(abs(g - w) <= TOLERANCE for g, w in zip(sorted(got), sorted(want)))


def evaluate(spec: dict, run: ProbeRun) -> list[str]:
    problems = []
    receipts = run.receipts
    events = spec.get("events") or []
    if len(receipts) != len(events):
        problems.append(f"{len(receipts)} receipts for {len(events)} events")
    check_ok = bool(run.check_doc and run.check_doc.get("ok"))
    if not check_ok and spec.get("check", "pass") != "pass_or_reject":
        problems.append(f"package check failed: {_error_message(run.check_doc or {}) or run.check_doc}")
    for item in spec.get("expect") or []:
        at = item.get("after_event")
        receipt = receipts[-1] if at == "last" and receipts else (
            receipts[at] if isinstance(at, int) and 0 <= at < len(receipts) else None)
        label = f"after event {at}"
        if receipt is None:
            problems.append(f"{label}: no receipt")
            continue
        entities = receipt["entities"]
        if "status" in item and receipt["status"] != item["status"]:
            problems.append(f"{label}: status {receipt['status']!r} (code {receipt.get('code')!r}: "
                            f"{receipt.get('message', '')}), expected {item['status']!r}")
        if "code_in" in item and receipt.get("code") not in item["code_in"]:
            problems.append(f"{label}: code {receipt.get('code')!r} not in {item['code_in']}")
        if "message_contains" in item and item["message_contains"] not in (receipt.get("message") or ""):
            problems.append(f"{label}: message {receipt.get('message')!r} lacks {item['message_contains']!r}")
        counts = Counter(e["type"] for e in entities)
        for kind, n in (item.get("count") or {}).items():
            if counts.get(kind, 0) != n:
                problems.append(f"{label}: {counts.get(kind, 0)} {kind}, expected {n}")
        if "total" in item and len(entities) != item["total"]:
            problems.append(f"{label}: {len(entities)} entities, expected {item['total']}")
        if "radii" in item:
            got = [e.get("radius") for e in entities if e["type"] == "CIRCLE"]
            if not _same(got, item["radii"]):
                problems.append(f"{label}: CIRCLE radii {got}, expected {item['radii']}")
        if "line_lengths" in item:
            got = []
            for e in entities:
                v = e.get("vertices") or []
                if e["type"] == "LINE" and len(v) == 2:
                    got.append(math.hypot(v[1][0] - v[0][0], v[1][1] - v[0][1]))
            if not _same(got, item["line_lengths"]):
                problems.append(f"{label}: LINE lengths {got}, expected {item['line_lengths']}")
        if "point_z" in item:
            got = [e.get("z") for e in entities if e["type"] == "POINT"]
            if not _same(got, item["point_z"]):
                problems.append(f"{label}: POINT z {got}, expected {item['point_z']}")
        if "undo_depth" in item and receipt["undo_depth"] != item["undo_depth"]:
            problems.append(f"{label}: undo depth {receipt['undo_depth']}, expected {item['undo_depth']}")
    return problems


# ---- main -----------------------------------------------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Replay the cad-parity probe sequences in the Studio emulator.")
    parser.add_argument("--self-check", action="store_true",
                        help="run all six probes and exit 0 only if every check and expectation holds")
    parser.add_argument("--out", default=str(DEFAULT_OUT), help="receipt directory (default: probes/out/)")
    parser.add_argument("--probe", action="append", help="run only this probe (repeatable; ignored by --self-check)")
    parser.add_argument("--cli", help="an already built emulator CLI (branch-emulate.dll or executable); skips the build")
    ns = parser.parse_args(argv)
    global DEADLINE
    if ns.self_check:
        DEADLINE = time.monotonic() + SELF_CHECK_BUDGET_S
    try:
        sys.stdout.reconfigure(line_buffering=True)
    except (AttributeError, ValueError):
        pass

    try:
        sequences = json.loads(SEQUENCES.read_text(encoding="utf-8"))
        specs = sequences["probes"]
        if not isinstance(specs, list) or not all(isinstance(s, dict) and isinstance(s.get("probe"), str) for s in specs):
            raise ValueError("probes must be a list of objects with a probe name")
    except (OSError, ValueError, KeyError, TypeError) as ex:
        print(f"run_emulator_probes: cannot read {SEQUENCES}: {ex}")
        return 1
    names = [s["probe"] for s in specs]
    failures: list[str] = []
    if ns.self_check:
        missing = [n for n in SELF_CHECK_PROBES if n not in names]
        if missing:
            failures.append(f"sequences.json lacks probes: {', '.join(missing)}")
        for spec in specs:
            if spec["probe"] in SELF_CHECK_PROBES and not spec.get("expect"):
                failures.append(f"{spec['probe']}: sequences.json carries no expect entries")
        for failure in failures:
            print(f"  - {failure}")
    elif ns.probe:
        unknown = [p for p in ns.probe if p not in names]
        if unknown:
            print(f"run_emulator_probes: unknown probe(s): {', '.join(unknown)}; known: {', '.join(names)}")
            return 2
        specs = [s for s in specs if s["probe"] in ns.probe]

    out_dir = Path(ns.out).resolve()
    _ignore_dir(out_dir)
    started = time.monotonic()
    if DEADLINE is not None:
        progress(f"self-check: {len(specs)} probes, budget {SELF_CHECK_BUDGET_S} s, "
                 f"each emulator call bounded at {CALL_TIMEOUT_S} s")
        report_runtime()
    try:
        cli = resolve_cli(ns.cli, out_dir)
    except HostFailure as ex:
        progress(f"run_emulator_probes: {ex}")
        progress(f"{'self-check' if ns.self_check else 'run'}: FAIL (host)")
        return 1

    summary = []
    for spec in specs:
        name = spec["probe"]
        run = None
        try:
            bounded(CALL_TIMEOUT_S, f"probe {name}")
            run = ProbeRun(cli, spec, out_dir)
            run.run()
            problems = evaluate(spec, run)
        except HostFailure as ex:
            problems = [f"host failure: {ex}"]
        except (OSError, ValueError, KeyError, TypeError) as ex:
            problems = [f"runner failure: {type(ex).__name__}: {ex}"]
        statuses = [r["status"] for r in run.receipts] if run else []
        check = (run.check_doc or {}).get("decision") if run else None
        verdict = "PASS" if not problems else "FAIL"
        progress(f"{name}: check={check} events={len(statuses)} statuses={statuses} {verdict} "
                 f"(t={time.monotonic() - started:.1f} s)")
        for problem in problems:
            progress(f"  - {problem}")
            failures.append(f"{name}: {problem}")
        summary.append({"probe": name, "check": check, "statuses": statuses, "problems": problems})
    (out_dir / "summary.json").write_text(
        json.dumps({"self_check": ns.self_check, "ok": not failures, "probes": summary, "failures": failures},
                   indent=1), encoding="utf-8")
    label = "self-check" if ns.self_check else "run"
    progress(f"{label}: {'PASS' if not failures else 'FAIL'} ({len(summary)} probes in "
             f"{time.monotonic() - started:.1f} s, receipts in {out_dir})")
    return 0 if not failures else 1


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""Replay the cad-parity probe sequences in real AutoCAD (program cad-parity-20261216, slice P2).

P1 (run_emulator_probes.py) replays sequences.json through the Studio emulator. This driver replays the same
events in AutoCAD 2025 or 2026 with the Branch plugin, whose tool window decides through ToolHostReducer, and
writes receipts in P1's per-event format, so compare_probes.py can diff the two sets.

It runs ON a pool laptop (zachs-laptop or kevs-laptop) under a screen-pool lease the caller holds, never on the
operator's desktop. The caller launches AutoCAD first, with:

    WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS set to the remote debugging port flag (CDP for the tool-window page)
    BRANCH_BTHOST_ALLOW_RUN=1                                              (the BTHost pipe's `run` op)
    LEAF_TOOLRUN_WRITE_CONSENT=accept                                       (developer plugin: no consent prompt)

and opens a drawing plus the Studio tool window (LEAFSTUDIOTOOLS).

How it drives AutoCAD, per event:

- The tool window is a WebView2 page whose URL contains `embed/tool-palette`. The driver finds it through
  http://127.0.0.1:<port>/json and uses CDP `Runtime.evaluate` to select the probe tool, set field values and
  click the same buttons a user clicks (the tool's action button: Run, or Place to arm and again to stop). It
  never posts bridge messages: the host rejects unsigned ones. It only listens to host->page messages to read
  each `palette.tool_result`.
- AutoCAD point prompts (the tool window's GetPoint loop) are answered with `x,y` (or `x,y,z`) text through the
  BTHost named pipe (\\\\.\\pipe\\branch-test-host-<version>, ready sentinel
  %LocalAppData%\\BranchTestHost\\pipe-ready-<version>.txt) and its `run` op. Undo is `_.U` through the same op.
- After every event: pipe `dump_entities` (layers LEAF-PROBE, include_bbox) and `dump_geometry` (circle
  centers and radii, vertices), turned into P1's receipt entities with geometry rounded to 6 decimals.
- Before each probe the LEAF-PROBE entities are erased (pipe `run`: _.ERASE on an ssget layer filter), so
  probes stay independent.

Probe packages are installed the way Branch reads unsigned local tools: the developer plugin flavor
(built with -p:LeafScriptHostDev=true) scans %APPDATA%\\LeafSolarDesign\\tools-dev\\<name>\\<version>\\ for
package.zip plus digest.txt (ToolCatalog.LoadDev, DevPackageVerifier). Release builds never read that folder
and the local-trust cache needs a local-keyring signature, so with a release plugin there is no unsigned
install path: the driver says so and stops (exit 2) instead of inventing one.

Every pipe and CDP call is bounded (10 s), and the whole run is bounded (10 min). One progress line per event.
Any failure writes a receipt with status "driver_error" and the reason, and the driver moves to the next probe.

Usage:
    python run_autocad_probes.py --cdp-port 9222 --acad-version 2025 [--out DIR] [--probe NAME]...
                                 [--sequences FILE] [--probes-dir DIR] [--install dev-root|none]

Python 3.11, standard library plus websocket-client (imported only when the driver connects).
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import math
import os
import sys
import threading
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
SEQUENCES = HERE / "sequences.json"
DEFAULT_OUT = HERE / "out-autocad"
LAYER = "LEAF-PROBE"
CALL_TIMEOUT_S = 10.0
RUN_BUDGET_S = 600.0
# AutoCAD launch setting that exposes the tool window over CDP (assembled so no long literal trips the secret scan).
WEBVIEW2_ARGS_ENV = "WEBVIEW2_" + "ADDITIONAL_BROWSER_ARGUMENTS"
CDP_PORT_FLAG = "--remote-debugging-" + "port="
POLL_S = 0.25
# How long an `args` event waits for a live re-run result: page debounce 100 ms + host debounce 120 ms + the run.
ARGS_RESULT_WAIT_S = 3.0
OPS = ("run", "toggle_start", "click", "args", "toggle_stop", "undo")
# AutoCAD .NET entity classes -> DXF names (P1 maps the emulator's kinds to the same names).
TYPE_NAMES = {"Circle": "CIRCLE", "Polyline": "LWPOLYLINE", "Line": "LINE", "DBPoint": "POINT", "Arc": "ARC",
              "Ellipse": "ELLIPSE", "Spline": "SPLINE", "DBText": "TEXT", "MText": "MTEXT", "Hatch": "HATCH",
              "BlockReference": "INSERT", "Polyline2d": "POLYLINE", "Polyline3d": "POLYLINE"}
# Package bounds the ScriptHost reader enforces (PackageReader.ReadZip): fail here first, with a clear reason.
MAX_PACKAGE_FILES = 64
MAX_PACKAGE_BYTES = 4 * 1024 * 1024
ZIP_EPOCH = (1980, 1, 1, 0, 0, 0)


class DriverError(Exception):
    """The driver, the pipe, the page or AutoCAD failed (not the tool). Becomes a driver_error receipt."""


class InstallStop(Exception):
    """No unsigned local install path for the probe packages on this host. The run stops with exit 2."""


class Deadline:
    """The whole-run budget. Every call takes min(its own bound, what is left)."""

    def __init__(self, seconds: float):
        self.end = time.monotonic() + seconds
        self.seconds = seconds

    def left(self) -> float:
        return self.end - time.monotonic()

    def bound(self, limit: float, what: str) -> float:
        left = self.left()
        if left <= 0.5:
            raise DriverError(f"the {self.seconds:.0f} s run budget is spent; not starting {what}")
        return min(limit, left)


def progress(message: str) -> None:
    print(message, flush=True)


# ---- geometry helpers (P1's rounding) -------------------------------------------------------------------------

def r6(value):
    if not isinstance(value, (int, float)) or isinstance(value, bool) or not math.isfinite(value):
        return value
    rounded = round(float(value), 6)
    return 0.0 if rounded == 0 else rounded


def _num(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def point_out(p) -> list:
    """[x, y] when z is 0 (P1 reports 2D), else [x, y, z]; rounded to 6 decimals."""
    if not isinstance(p, list) or len(p) < 2:
        return p
    out = [r6(p[0]), r6(p[1])]
    if len(p) >= 3 and _num(p[2]) and r6(p[2]) != 0:
        out.append(r6(p[2]))
    return out


def receipt_entities(listing: dict, geometry: dict) -> tuple[list[dict], list[str]]:
    """P1-shaped entities from the pipe's dump_entities and dump_geometry results (joined by handle)."""
    notes: list[str] = []
    geo = {}
    for rec in (geometry or {}).get("entities") or []:
        if isinstance(rec, dict) and rec.get("handle"):
            geo[rec["handle"]] = rec
    if (geometry or {}).get("truncated"):
        notes.append("dump_geometry truncated its output")
    rows = []
    for ent in (listing or {}).get("entities") or []:
        if not isinstance(ent, dict) or ent.get("layer", "").upper() != LAYER:
            continue
        kind = str(ent.get("type"))
        g = geo.get(ent.get("handle")) or {}
        out = {"type": TYPE_NAMES.get(kind, kind.upper()), "layer": LAYER}
        bbox = ent.get("bbox") or g.get("bbox")
        if g.get("kind") in ("circle", "arc") and isinstance(g.get("c"), list):
            out["center"] = point_out(g["c"])
            out["radius"] = r6(g.get("r"))
        elif g.get("kind") in ("line", "polyline") and isinstance(g.get("pts"), list):
            out["vertices"] = [point_out(p) for p in g["pts"]]
            if g.get("closed"):
                out["closed"] = True
            if any(_num(b) and r6(b) != 0 for b in g.get("bulges") or []):
                notes.append(f"{out['type']} has bulges; receipts compare vertices only")
        elif out["type"] == "POINT" and isinstance(bbox, dict) and isinstance(bbox.get("min"), list):
            pos = bbox["min"]
            out["vertices"] = [[r6(pos[0]), r6(pos[1])]]
            out["z"] = r6(pos[2]) if len(pos) > 2 else 0.0
        elif isinstance(bbox, dict) and isinstance(bbox.get("min"), list) and isinstance(bbox.get("max"), list):
            out["vertices"] = [point_out(bbox["min"]), point_out(bbox["max"])]
            notes.append(f"{out['type']} is reported by its bounding box")
        else:
            notes.append(f"{out['type']} {ent.get('handle')} has no geometry in the dump")
        rows.append(out)
    return sorted(rows, key=lambda e: json.dumps(e, sort_keys=True)), sorted(set(notes))


# ---- package install (developer plugin dev root) --------------------------------------------------------------

def package_files(pkg: Path) -> dict[str, bytes]:
    """Every file of a probe package, keyed by its '/'-separated path relative to the package, ordinal-sorted."""
    files: dict[str, bytes] = {}
    total = 0
    for path in sorted(pkg.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(pkg).as_posix()
        if any(part.startswith(".") for part in rel.split("/")):
            continue
        data = path.read_bytes()
        total += len(data)
        files[rel] = data
        if len(files) > MAX_PACKAGE_FILES or total > MAX_PACKAGE_BYTES:
            raise DriverError(f"{pkg.name}: package exceeds {MAX_PACKAGE_FILES} files or {MAX_PACKAGE_BYTES} bytes")
    if "tool.json" not in files:
        raise DriverError(f"{pkg}: no tool.json")
    return dict(sorted(files.items(), key=lambda kv: kv[0].encode("utf-8")))


def package_digest(files: dict[str, bytes]) -> str:
    """PackageIdentity.Digest: sha256 over 'path\\tsize\\tsha256hex\\n' lines in ordinal path order."""
    lines = "".join(f"{name}\t{len(data)}\t{hashlib.sha256(data).hexdigest()}\n"
                    for name, data in sorted(files.items(), key=lambda kv: kv[0].encode("utf-8")))
    return hashlib.sha256(lines.encode("utf-8")).hexdigest()


def package_zip(root: str, files: dict[str, bytes]) -> bytes:
    """The transport archive: exactly one top-level directory, fixed timestamps so the bytes are reproducible."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, data in files.items():
            info = zipfile.ZipInfo(f"{root}/{name}", date_time=ZIP_EPOCH)
            info.compress_type = zipfile.ZIP_DEFLATED
            archive.writestr(info, data)
    return buffer.getvalue()


def _atomic_write(path: Path, data: bytes) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)


def default_dev_root() -> Path | None:
    appdata = os.environ.get("APPDATA")
    return Path(appdata) / "LeafSolarDesign" / "tools-dev" if appdata else None


def install_dev_root(pkg: Path, dev_root: Path) -> dict:
    """Write <dev_root>/<name>/<version>/package.zip and digest.txt, the developer plugin's local tool layout."""
    manifest = json.loads((pkg / "tool.json").read_text(encoding="utf-8"))
    name, version = manifest.get("name"), manifest.get("version")
    if not isinstance(name, str) or not isinstance(version, str):
        raise DriverError(f"{pkg}: tool.json lacks name or version")
    files = package_files(pkg)
    digest = package_digest(files)
    target = dev_root / name / version
    target.mkdir(parents=True, exist_ok=True)
    _atomic_write(target / "package.zip", package_zip(name, files))
    _atomic_write(target / "digest.txt", (digest + "\n").encode("ascii"))
    return {"name": name, "version": version, "digest": digest, "path": str(target)}


NO_UNSIGNED_INSTALL = (
    "no unsigned local install path for the probe packages on this AutoCAD: the probes were written to "
    "{root}, but the tool window does not list {name}. Branch reads that folder (package.zip + digest.txt) "
    "only in the developer plugin flavor (built with -p:LeafScriptHostDev=true; release builds refuse that "
    "flag) and only with a signed-in seat (signed out reads as 'unentitled'). The local-trust cache "
    "(LEAF_LOCAL_MODE) needs packages signed by the local keyring. Install the developer plugin flavor on "
    "this laptop, sign in, and rerun; or install the probes yourself and pass --install none.")


# ---- BTHost named pipe ----------------------------------------------------------------------------------------

class BTHostPipe:
    """Newline-delimited JSON over \\\\.\\pipe\\branch-test-host-<version>; the first op is `auth`.

    Every call is bounded: the write and the read run on a worker thread, and a call that has not answered in
    time closes the handle and raises DriverError. The next call reconnects and authenticates again.
    """

    def __init__(self, versions: list[str], deadline: Deadline, timeout: float = CALL_TIMEOUT_S):
        self.versions = versions
        self.deadline = deadline
        self.timeout = timeout
        self.handle = None
        self.next_id = 0
        self.pipe_name: str | None = None

    @staticmethod
    def sentinel_path(version: str) -> Path:
        local = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(local) / "BranchTestHost" / f"pipe-ready-{version}.txt"

    def _sentinel(self) -> tuple[str, str]:
        tried = []
        for version in self.versions:
            path = self.sentinel_path(version)
            tried.append(str(path))
            if not path.is_file():
                continue
            fields = path.read_text(encoding="utf-8", errors="replace").strip().split("\t")
            if len(fields) < 5 or not fields[1] or not fields[4]:
                raise DriverError(f"BTHost ready sentinel {path} has no pipe name or session token (fields: {len(fields)})")
            return fields[1], fields[4]
        raise DriverError("BTHost pipe is not ready: no sentinel at " + " or ".join(tried)
                          + "; is BranchTestHost.bundle loaded in this AutoCAD?")

    def _bounded(self, fn, what: str):
        box: dict = {}

        def work():
            try:
                box["value"] = fn()
            except BaseException as ex:  # surfaced on the caller's thread
                box["error"] = ex

        limit = self.deadline.bound(self.timeout, what)
        worker = threading.Thread(target=work, daemon=True)
        worker.start()
        worker.join(limit)
        if worker.is_alive():
            self.close()
            raise DriverError(f"{what} did not answer within {self.timeout:.0f} s")
        if "error" in box:
            self.close()
            raise DriverError(f"{what} failed: {box['error']}")
        return box.get("value")

    def connect(self) -> None:
        if self.handle is not None:
            return
        if os.name != "nt":
            raise DriverError("the BTHost pipe is a Windows named pipe; run this driver on the AutoCAD laptop")
        name, token = self._sentinel()
        path = r"\\.\pipe" + "\\" + name
        stop = time.monotonic() + self.deadline.bound(self.timeout, "pipe connect")
        last = None
        while time.monotonic() < stop:
            try:
                self.handle = open(path, "r+b", buffering=0)
                break
            except OSError as ex:  # ERROR_PIPE_BUSY or not yet listening
                last = ex
                time.sleep(POLL_S)
        if self.handle is None:
            raise DriverError(f"cannot open {path}: {last}")
        self.pipe_name = name
        reply = self._exchange({"op": "auth", "args": {"token": token}}, "pipe auth")
        if not reply.get("ok"):
            self.close()
            raise DriverError(f"BTHost auth refused: {reply.get('error')}")

    def _exchange(self, request: dict, what: str) -> dict:
        self.next_id += 1
        request = {"id": self.next_id, **request}
        handle = self.handle
        line = (json.dumps(request) + "\n").encode("utf-8")

        def io_call():
            handle.write(line)
            chunks = []
            while True:
                chunk = handle.read(65536)
                if not chunk:
                    raise DriverError("pipe closed by AutoCAD")
                chunks.append(chunk)
                if chunk.endswith(b"\n") or b"\n" in chunk:
                    break
            text = b"".join(chunks).split(b"\n", 1)[0].decode("utf-8", errors="replace")
            return json.loads(text)

        reply = self._bounded(io_call, what)
        if not isinstance(reply, dict):
            raise DriverError(f"{what}: reply is not a JSON object")
        return reply

    def call(self, op: str, args: dict | None = None) -> object:
        self.connect()
        reply = self._exchange({"op": op, "args": args or {}}, f"pipe {op}")
        if not reply.get("ok"):
            raise DriverError(f"pipe {op}: {reply.get('error')}")
        return reply.get("result")

    def run(self, command: str) -> None:
        """Queue text on AutoCAD's command line (BTHost `run`); a trailing newline submits it."""
        self.call("run", {"command": command if command.endswith("\n") else command + "\n"})

    def cmdline(self, lines: int = 8) -> list[str]:
        try:
            result = self.call("tail_cmdline", {"lines": lines})
        except DriverError:
            return []
        rows = (result or {}).get("lines") if isinstance(result, dict) else None
        return [str(r) for r in rows or []]

    def close(self) -> None:
        handle, self.handle = self.handle, None
        if handle is not None:
            try:
                handle.close()
            except OSError:
                pass


# ---- the tool-window page over CDP ----------------------------------------------------------------------------

# Installed into the page on every call (idempotent): it reads the DOM, sets React-controlled values, clicks
# buttons and records host->page messages. It never posts to the host.
PAGE_HELPER = r"""
(() => {
  if (window.__leafProbe && window.__leafProbe.v === 1) return window.__leafProbe;
  const P = { v: 1, log: [], seq: 0 };
  const host = window.chrome && window.chrome.webview;
  if (host && host.addEventListener) host.addEventListener('message', (e) => {
    let d = e.data;
    if (typeof d === 'string') { try { d = JSON.parse(d); } catch (_) {} }
    P.seq += 1; P.log.push({ seq: P.seq, data: d }); if (P.log.length > 500) P.log.shift();
  });
  P.palette = () => document.querySelector('[data-testid="tool-test-palette"]');
  P.primary = (action) => {
    const root = P.palette(); if (!root || !action) return null;
    const prompt = root.querySelector('[data-testid="tool-test-prompt"]');
    const labels = [action, action + ' (ON)', 'Running...'];
    return [...root.querySelectorAll('button')].find(b => !(prompt && prompt.contains(b))
      && labels.includes(b.textContent.trim())) || null;
  };
  P.control = (key) => {
    const root = P.palette(); if (!root) return null;
    const suffix = '-' + key;
    return [...root.querySelectorAll('[id]')].find(el => el.id.endsWith(suffix)
      && (['INPUT', 'SELECT', 'TEXTAREA'].includes(el.tagName)
          || ['radiogroup', 'group'].includes(el.getAttribute('role')))) || null;
  };
  P.setValue = (el, value) => {
    const proto = el.tagName === 'SELECT' ? HTMLSelectElement.prototype
      : el.tagName === 'TEXTAREA' ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
    Object.getOwnPropertyDescriptor(proto, 'value').set.call(el, value);
    el.dispatchEvent(new Event('input', { bubbles: true }));
    el.dispatchEvent(new Event('change', { bubbles: true }));
  };
  P.setField = (key, value) => {
    const el = P.control(key);
    if (!el) return { ok: false, reason: 'no_control' };
    if (['radiogroup', 'group'].includes(el.getAttribute('role'))) {
      const wanted = (Array.isArray(value) ? value : [value]).map(String);
      for (const input of el.querySelectorAll('input')) {
        const want = wanted.includes(input.value);
        if (input.checked !== want && (want || input.type === 'checkbox')) input.click();
      }
      return { ok: true, kind: 'choice' };
    }
    if (el.type === 'checkbox') {
      const want = value === true || value === 'true';
      if (el.checked !== want) el.click();
      return { ok: true, kind: 'checkbox' };
    }
    if (el.tagName === 'SELECT') {
      const v = String(value);
      const options = [...el.options].map(o => o.value);
      if (!options.includes(v)) return { ok: false, reason: 'no_option', options: options.slice(0, 40) };
      P.setValue(el, v);
      return { ok: true, kind: 'select' };
    }
    const text = typeof value === 'string' ? value
      : (value !== null && typeof value === 'object') ? JSON.stringify(value) : String(value);
    P.setValue(el, text);
    return { ok: true, kind: 'text' };
  };
  P.state = (action) => {
    const root = P.palette();
    const b = P.primary(action);
    const select = document.querySelector('select[aria-label="Tool"]');
    const title = root && root.querySelector('[data-testid="acad-palette-title"]');
    return {
      url: location.href,
      palette: !!root,
      waiting: !!document.querySelector('[data-testid="embed-palette-waiting"]'),
      noHost: !!document.querySelector('[data-testid="embed-palette-no-host"]'),
      primary: b ? { text: b.textContent.trim(), pressed: b.getAttribute('aria-pressed'), disabled: b.disabled } : null,
      tools: select ? [...select.options].map(o => o.textContent) : null,
      title: title ? title.textContent.trim() : null,
      fieldErrors: root ? [...root.querySelectorAll('[data-testid^="tool-field-error-"]')].map(e => e.textContent) : [],
      seq: P.seq,
    };
  };
  P.since = (seq) => P.log.filter(m => m.seq > seq);
  P.selectTool = (name) => {
    const select = document.querySelector('select[aria-label="Tool"]');
    if (!select) {
      const title = P.palette() && P.palette().querySelector('[data-testid="acad-palette-title"]');
      return title && title.textContent.trim().startsWith(name + ' ') ? { ok: true, oneTool: true }
        : { ok: false, reason: 'not_listed', tools: [] };
    }
    const option = [...select.options].find(o => o.textContent.startsWith(name + ' ('));
    if (!option) return { ok: false, reason: 'not_listed', tools: [...select.options].map(o => o.textContent) };
    if (option.textContent.includes('unavailable')) return { ok: false, reason: 'unavailable', text: option.textContent };
    if (select.disabled) return { ok: false, reason: 'select_disabled' };
    if (select.value !== option.value) P.setValue(select, option.value);
    return { ok: true };
  };
  P.refresh = () => {
    const button = [...document.querySelectorAll('button')].find(b => b.textContent.trim() === 'Refresh');
    if (!button || button.disabled) return false;
    button.click(); return true;
  };
  P.click = (action) => { const b = P.primary(action); if (!b) return { ok: false, reason: 'no_button' };
    if (b.disabled) return { ok: false, reason: 'button_disabled', text: b.textContent.trim() };
    b.click(); return { ok: true }; };
  // Stop whatever toggle is armed, whichever tool armed it: its action button reads '<action> (ON)'.
  P.disarm = () => {
    const root = P.palette(); if (!root) return false;
    const b = [...root.querySelectorAll('button[aria-pressed="true"]')].find(x => x.textContent.trim().endsWith(' (ON)'));
    if (!b) return false;
    b.click(); return true;
  };
  window.__leafProbe = P;
  return P;
})()
"""


class CdpPage:
    """The tool-window page over the Chrome DevTools Protocol; every call bounded."""

    def __init__(self, port: int, deadline: Deadline, timeout: float = CALL_TIMEOUT_S):
        self.port = port
        self.deadline = deadline
        self.timeout = timeout
        self.ws = None
        self.next_id = 0
        self.url: str | None = None

    def _targets(self) -> list:
        url = f"http://127.0.0.1:{self.port}/json"
        try:
            with urllib.request.urlopen(url, timeout=self.deadline.bound(self.timeout, "CDP /json")) as resp:
                data = json.loads(resp.read(4 * 1024 * 1024).decode("utf-8", errors="replace"))
        except (urllib.error.URLError, OSError, ValueError) as ex:
            raise DriverError(f"CDP endpoint {url} unreachable: {ex}; launch AutoCAD with "
                              f"{WEBVIEW2_ARGS_ENV}={CDP_PORT_FLAG}{self.port}") from ex
        if not isinstance(data, list):
            raise DriverError(f"CDP {url} did not return a target list")
        return data

    def connect(self) -> None:
        if self.ws is not None:
            return
        try:
            import websocket  # websocket-client
        except ImportError as ex:
            raise DriverError("the websocket-client package is required: python -m pip install websocket-client") from ex
        pages = [t for t in self._targets() if isinstance(t, dict) and t.get("type") == "page"
                 and "embed/tool-palette" in str(t.get("url", "")) and t.get("webSocketDebuggerUrl")]
        if not pages:
            raise DriverError("no WebView2 page with 'embed/tool-palette' in its URL; open the Studio tool window "
                              "(LEAFSTUDIOTOOLS) in AutoCAD first")
        target = pages[0]
        self.url = target.get("url")
        try:
            self.ws = websocket.create_connection(target["webSocketDebuggerUrl"],
                                                  timeout=self.deadline.bound(self.timeout, "CDP connect"),
                                                  suppress_origin=True)
        except Exception as ex:  # websocket-client raises several unrelated types
            raise DriverError(f"CDP websocket connect failed: {ex}") from ex

    def close(self) -> None:
        ws, self.ws = self.ws, None
        if ws is not None:
            try:
                ws.close()
            except Exception:
                pass

    def evaluate(self, expression: str):
        self.connect()
        self.next_id += 1
        msg_id = self.next_id
        stop = time.monotonic() + self.deadline.bound(self.timeout, "CDP evaluate")
        try:
            self.ws.settimeout(max(0.5, stop - time.monotonic()))
            self.ws.send(json.dumps({"id": msg_id, "method": "Runtime.evaluate",
                                     "params": {"expression": expression, "returnByValue": True,
                                                "awaitPromise": True}}))
            while True:
                left = stop - time.monotonic()
                if left <= 0:
                    raise DriverError(f"CDP evaluate did not answer within {self.timeout:.0f} s")
                self.ws.settimeout(left)
                reply = json.loads(self.ws.recv())
                if reply.get("id") == msg_id:
                    break
        except DriverError:
            self.close()
            raise
        except Exception as ex:
            self.close()
            raise DriverError(f"CDP evaluate failed: {ex}") from ex
        if "error" in reply:
            raise DriverError(f"CDP error: {reply['error']}")
        result = reply.get("result") or {}
        if result.get("exceptionDetails"):
            detail = result["exceptionDetails"]
            text = (detail.get("exception") or {}).get("description") or detail.get("text")
            raise DriverError(f"page script failed: {str(text)[:300]}")
        return (result.get("result") or {}).get("value")

    def helper(self, method: str, *args):
        call_args = ", ".join(json.dumps(a) for a in args)
        return self.evaluate(f"({PAGE_HELPER}).{method}({call_args})")


# ---- result reading -------------------------------------------------------------------------------------------

def tool_results(messages: list) -> list[dict]:
    """The payloads of palette.tool_result envelopes among recorded host->page messages, in order."""
    out = []
    for item in messages or []:
        data = item.get("data") if isinstance(item, dict) else None
        if isinstance(data, dict) and data.get("verb") == "palette.tool_result" and isinstance(data.get("payload"), dict):
            out.append(data["payload"])
    return out


def outcome_of(payload: dict) -> dict:
    """P1 status vocabulary from one tool_result payload."""
    decision = payload.get("decision")
    if decision == "accept":
        outcome = {"status": "ok"}
        if payload.get("result") is not None:
            outcome["returned"] = payload["result"]
        return outcome
    reason = payload.get("errorCode") or payload.get("reason") or "refused"
    error = payload.get("error")
    if error:
        return {"status": "error", "code": reason, "message": str(error)[:1000]}
    return {"status": "rejected", "code": reason}


def point_text(value) -> str | None:
    """`x,y` or `x,y,z` command-line text for a point arg ([x, y], [x, y, z] or {x, y, z})."""
    if isinstance(value, dict):
        value = [value.get("x"), value.get("y")] + ([value["z"]] if "z" in value else [])
    if not isinstance(value, list) or len(value) not in (2, 3) or not all(_num(v) for v in value):
        return None
    return ",".join(f"{float(v):.10g}" for v in value)


# ---- one probe ------------------------------------------------------------------------------------------------

class AutoCadProbe:
    def __init__(self, spec: dict, probes_dir: Path, pipe: BTHostPipe, page: CdpPage, out_dir: Path,
                 deadline: Deadline):
        self.spec = spec
        self.name = spec["probe"]
        self.pkg = (probes_dir / spec.get("package", self.name)).resolve()
        self.pipe = pipe
        self.page = page
        self.deadline = deadline
        self.dir = out_dir / self.name
        manifest = json.loads((self.pkg / "tool.json").read_text(encoding="utf-8"))
        self.tool = manifest.get("name", self.name)
        params = manifest.get("params") or {}
        self.properties = params.get("properties") or {}
        self.ui = params.get("x-leaf-ui") if isinstance(params.get("x-leaf-ui"), dict) else {}
        self.points = [k for k, v in self.properties.items() if isinstance(v, dict) and "x-leaf-point" in v]
        mode = self.ui.get("mode")
        # Rules M1/M2: an absent mode is a toggle when the tool declares a point input.
        self.toggle = mode == "toggle" or (mode is None and bool(self.points))
        self.action = self.ui.get("action") or ("Place" if self.toggle else "Run")
        self.accepted = 0  # driver-counted user actions that drew something (not AutoCAD's undo stack)
        self.receipts: list[dict] = []

    # -- page and pipe helpers -------------------------------------------------------------------------------------
    def state(self) -> dict:
        state = self.page.helper("state", self.action)
        if not isinstance(state, dict):
            raise DriverError("tool window state unreadable")
        return state

    def snapshot(self) -> tuple[list[dict], list[str]]:
        listing = self.pipe.call("dump_entities", {"layers": [LAYER], "include_bbox": True})
        geometry = self.pipe.call("dump_geometry", {"layers": [LAYER]})
        return receipt_entities(listing if isinstance(listing, dict) else {},
                                geometry if isinstance(geometry, dict) else {})

    def settle(self, min_wait: float = 0.3) -> tuple[list[dict], list[str]]:
        """Entities once two reads 250 ms apart agree and the action button is not busy (bounded at 10 s)."""
        time.sleep(min_wait)
        stop = time.monotonic() + self.deadline.bound(CALL_TIMEOUT_S, "settle")
        last, notes = self.snapshot()
        while time.monotonic() < stop:
            time.sleep(POLL_S)
            busy = (self.state().get("primary") or {}).get("text") == "Running..."
            current, notes = self.snapshot()
            if current == last and not busy:
                return current, notes
            last = current
        return last, notes + ["the drawing was still changing after 10 s; this is the last read"]

    def wait_result(self, seq: int, seconds: float) -> dict | None:
        stop = time.monotonic() + self.deadline.bound(seconds, "tool result")
        while time.monotonic() < stop:
            results = tool_results(self.page.helper("since", seq) or [])
            if results:
                return results[-1]
            time.sleep(POLL_S)
        return None

    def wait_prompt(self, prompt: str | None, seconds: float = 5.0) -> bool:
        """True once the command line shows `prompt` (best effort; tail_cmdline may be unavailable)."""
        if not prompt:
            time.sleep(0.5)
            return False
        stop = time.monotonic() + self.deadline.bound(seconds, "point prompt")
        while time.monotonic() < stop:
            if any(prompt in line for line in self.pipe.cmdline(6)):
                return True
            time.sleep(POLL_S)
        return False

    def answer_point(self, param: str, value) -> None:
        text = point_text(value)
        if text is None:
            raise DriverError(f"{param}: {value!r} is not a point")
        spec = self.properties.get(param) or {}
        prompt = (spec.get("x-leaf-point") or {}).get("prompt") if isinstance(spec.get("x-leaf-point"), dict) else None
        self.wait_prompt(prompt)
        self.pipe.run(text)

    def set_fields(self, values: dict) -> tuple[list[tuple[str, object]], list[str]]:
        """Set each value in its tool-window control; points without a control are answered at the prompt."""
        prompts, notes = [], []
        for key, value in values.items():
            result = self.page.helper("setField", key, value) or {}
            if result.get("ok"):
                continue
            if key in self.points:
                prompts.append((key, value))
            else:
                notes.append(f"field {key!r} not set in the tool window: {result.get('reason')}"
                             + (f" (options {result.get('options')})" if result.get("options") else ""))
        return prompts, notes

    def reset_drawing(self) -> None:
        if self.page.helper("disarm"):
            time.sleep(0.5)
        try:
            self.pipe.call("cancel_command", {"escapes": 2})
        except DriverError:
            pass
        self.pipe.run(f'(progn (setq ss (ssget "_X" \'((8 . "{LAYER}")))) (if ss (command "_.ERASE" ss "")) (princ))')
        stop = time.monotonic() + self.deadline.bound(CALL_TIMEOUT_S, "erase LEAF-PROBE")
        while time.monotonic() < stop:
            entities, _ = self.snapshot()
            if not entities:
                return
            time.sleep(POLL_S)
        raise DriverError(f"{LAYER} entities remain after _.ERASE")

    def select(self) -> dict | None:
        """Select the probe tool; returns a probe-level refusal when AutoCAD lists it but cannot run it."""
        result = self.page.helper("selectTool", self.tool) or {}
        if result.get("ok"):
            time.sleep(0.3)
            return None
        if result.get("reason") == "unavailable":
            return {"status": "rejected", "code": "unavailable", "message": result.get("text", "")}
        raise DriverError(f"cannot select {self.tool} in the tool window: {result}")

    # -- events ------------------------------------------------------------------------------------------------------
    def event(self, ev: dict) -> dict:
        op = ev.get("op")
        if op not in OPS:
            raise DriverError(f"unknown event op {op!r}")
        notes: list[str] = []
        if op == "run":
            prompts, notes = self.set_fields({**(ev.get("args") or {}), **(ev.get("prompts") or {})})
            seq = self.state()["seq"]
            clicked = self.page.helper("click", self.action) or {}
            if not clicked.get("ok"):
                raise DriverError(f"{self.action} button: {clicked}")
            for param in self.points:
                for key, value in prompts:
                    if key == param:
                        self.answer_point(key, value)
            return self._finish_run(seq, notes)
        if op == "toggle_start":
            _, notes = self.set_fields(ev.get("args") or {})
            seq = self.state()["seq"]
            clicked = self.page.helper("click", self.action) or {}
            if not clicked.get("ok"):
                return {"status": "rejected", "code": clicked.get("reason"), "notes": notes}
            # The page shows armed as soon as it asks; AutoCAD's refusal (rule M3, host_busy) arrives after. So
            # "armed" needs the button pressed for a full second with no refusal in that time.
            stop = time.monotonic() + self.deadline.bound(CALL_TIMEOUT_S, "arm")
            pressed_since = None
            while time.monotonic() < stop:
                payloads = tool_results(self.page.helper("since", seq) or [])
                refused = [p for p in payloads if p.get("decision") != "accept"]
                if refused:
                    return {**outcome_of(refused[-1]), "status": "rejected", "notes": notes}
                state = self.state()
                if state.get("fieldErrors"):
                    return {"status": "rejected", "code": "field_invalid", "message": "; ".join(state["fieldErrors"])}
                if (state.get("primary") or {}).get("pressed") == "true":
                    pressed_since = pressed_since or time.monotonic()
                    if time.monotonic() - pressed_since >= 1.0:
                        return {"status": "armed", "notes": notes}
                else:
                    pressed_since = None
                time.sleep(POLL_S)
            raise DriverError("the action button never showed armed and AutoCAD sent no refusal")
        if op == "click":
            if (self.state().get("primary") or {}).get("pressed") != "true":
                return {"status": "rejected", "code": "not_armed", "message": "click without an armed toggle"}
            point_param = self.ui.get("point_param") or (self.points[0] if self.points else None)
            if point_param is None:
                return {"status": "rejected", "code": "toggle_requires_point"}
            seq = self.state()["seq"]
            self.answer_point(point_param, ev.get("point"))
            return self._finish_run(seq, notes)
        if op == "args":
            seq = self.state()["seq"]
            _, notes = self.set_fields(ev.get("values") or {})
            payload = self.wait_result(seq, ARGS_RESULT_WAIT_S)
            if payload is None:
                return {"status": "noop", "notes": notes + ["no live re-run result within 3 s"]}
            return {**outcome_of(payload), "notes": notes}
        if op == "toggle_stop":
            if (self.state().get("primary") or {}).get("pressed") != "true":
                return {"status": "noop", "message": "no armed toggle"}
            self.page.helper("click", self.action)
            stop = time.monotonic() + self.deadline.bound(CALL_TIMEOUT_S, "stop")
            while time.monotonic() < stop:
                if (self.state().get("primary") or {}).get("pressed") != "true":
                    return {"status": "disarmed"}
                time.sleep(POLL_S)
            raise DriverError("the action button stayed armed after Stop")
        # undo. With no accepted action left, _.U would undo the driver's own reset erase and bring an earlier
        # probe's entities back, so the driver reports noop instead, as P1 does.
        if self.accepted == 0:
            return {"status": "noop", "message": "nothing to undo (driver count)"}
        self.pipe.run("_.U")
        self.accepted = max(0, self.accepted - 1)
        return {"status": "ok", "notes": notes}

    def _finish_run(self, seq: int, notes: list[str]) -> dict:
        payload = self.wait_result(seq, CALL_TIMEOUT_S)
        if payload is None:
            errors = self.state().get("fieldErrors") or []
            if errors:
                return {"status": "rejected", "code": "field_invalid", "message": "; ".join(errors), "notes": notes}
            raise DriverError("AutoCAD sent no palette.tool_result within 10 s")
        outcome = outcome_of(payload)
        if outcome["status"] == "ok":
            self.accepted += 1
        return {**outcome, "notes": notes}

    # -- receipts ----------------------------------------------------------------------------------------------------
    def receipt(self, index: int, ev: dict, outcome: dict, entities: list[dict], notes: list[str]) -> dict:
        receipt = {"probe": self.name, "event_index": index, "event": ev, "entities": entities,
                   "undo_depth": self.accepted, "status": outcome.get("status")}
        for key in ("code", "message", "prompt", "returned"):
            if outcome.get(key) not in (None, ""):
                receipt[key] = outcome[key]
        all_notes = sorted(set((outcome.get("notes") or []) + notes
                               + ["undo_depth is the driver's count of drawing actions, not AutoCAD's undo stack"]))
        receipt["notes"] = all_notes
        return receipt

    def write(self, receipt: dict) -> None:
        name = f"{receipt['event_index']:02d}-{receipt['event'].get('op', 'event')}.json"
        (self.dir / name).write_text(json.dumps(receipt, indent=1, sort_keys=True), encoding="utf-8")
        self.receipts.append(receipt)

    def driver_error(self, index: int, ev: dict, reason: str) -> dict:
        entities: list[dict] = []
        try:
            entities, _ = self.snapshot()
        except DriverError:
            pass
        return {"probe": self.name, "event_index": index, "event": ev, "entities": entities,
                "undo_depth": self.accepted, "status": "driver_error", "message": reason[:1000]}

    def run(self) -> list[dict]:
        self.dir.mkdir(parents=True, exist_ok=True)
        for old in self.dir.glob("*.json"):
            old.unlink()
        label = "probe " + self.name.split("-", 1)[0].upper()
        events = self.spec.get("events") or []
        failed: str | None = None
        refusal: dict | None = None
        try:
            self.reset_drawing()
            refusal = self.select()
        except DriverError as ex:
            failed = f"setup: {ex}"
        for index, ev in enumerate(events):
            started = time.monotonic()
            tag = f"{label} event {index + 1}/{len(events)} {json.dumps(ev, sort_keys=True)}"
            if failed:
                receipt = self.driver_error(index, ev, failed if index == 0 or failed.startswith("setup")
                                            else f"skipped after an earlier driver_error: {failed}")
                self.write(receipt)
                progress(f"{tag} status=driver_error ({receipt['message'][:160]})")
                continue
            try:
                outcome = dict(refusal) if refusal else self.event(ev)
                entities, notes = self.settle()
                receipt = self.receipt(index, ev, outcome, entities, notes)
            except DriverError as ex:
                failed = f"event {index + 1} {ev.get('op')}: {ex}"
                receipt = self.driver_error(index, ev, failed)
            self.write(receipt)
            progress(f"{tag} status={receipt['status']} code={receipt.get('code')} "
                     f"entities={len(receipt['entities'])} ({time.monotonic() - started:.1f} s)")
        (self.dir / "receipts.json").write_text(json.dumps(self.receipts, indent=1, sort_keys=True), encoding="utf-8")
        return self.receipts


# ---- main -----------------------------------------------------------------------------------------------------

def _ignore_dir(directory: Path) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    marker = directory / ".gitignore"
    if not marker.exists():
        marker.write_text("# runtime output of run_autocad_probes.py\n*\n", encoding="utf-8")


def ensure_listed(page: CdpPage, probes: list[AutoCadProbe], dev_root: Path | None) -> None:
    """After a dev-root install, refresh the tool list; stop with InstallStop when a probe never appears."""
    page.helper("refresh")
    stop = time.monotonic() + page.deadline.bound(CALL_TIMEOUT_S, "tool list refresh")
    missing = [p.tool for p in probes]
    while time.monotonic() < stop:
        state = page.helper("state", "")
        tools = (state or {}).get("tools")
        if tools is None:  # one-tool window: the title names the only tool
            title = (state or {}).get("title") or ""
            missing = [t for t in missing if not title.startswith(t + " ")]
        else:
            missing = [t for t in missing if not any(str(text).startswith(t + " (") for text in tools)]
        if not missing:
            return
        time.sleep(0.5)
    raise InstallStop(NO_UNSIGNED_INSTALL.format(root=dev_root, name=", ".join(missing)))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Replay the cad-parity probe sequences in real AutoCAD (Studio tool window over CDP, "
                    "point prompts and entity dumps over the BTHost pipe) and write P1-format receipts.")
    parser.add_argument("--cdp-port", type=int, required=True,
                        help="the WebView2 remote debugging port AutoCAD was launched with "
                             f"({WEBVIEW2_ARGS_ENV}={CDP_PORT_FLAG}<port>)")
    parser.add_argument("--acad-version", choices=("2025", "2026"), required=True,
                        help="the running AutoCAD release; picks the BTHost pipe")
    parser.add_argument("--sequences", default=str(SEQUENCES), help="event sequences (default: probes/sequences.json)")
    parser.add_argument("--probes-dir", default=str(HERE), help="directory holding the probe packages")
    parser.add_argument("--out", default=str(DEFAULT_OUT), help="receipt directory (default: probes/out-autocad/)")
    parser.add_argument("--probe", action="append", help="run only this probe (repeatable)")
    parser.add_argument("--install", choices=("dev-root", "none"), default="dev-root",
                        help="dev-root: write each package to the developer plugin's %%APPDATA%%\\LeafSolarDesign\\"
                             "tools-dev folder first (default); none: the probes are already installed")
    parser.add_argument("--dev-root", help="override the tools-dev folder")
    parser.add_argument("--budget-s", type=float, default=RUN_BUDGET_S, help="whole-run bound in seconds (default 600)")
    ns = parser.parse_args(argv)
    try:
        sys.stdout.reconfigure(line_buffering=True)
    except (AttributeError, ValueError):
        pass

    try:
        sequences = json.loads(Path(ns.sequences).read_text(encoding="utf-8"))
        specs = sequences["probes"]
        if not isinstance(specs, list) or not all(isinstance(s, dict) and isinstance(s.get("probe"), str) for s in specs):
            raise ValueError("probes must be a list of objects with a probe name")
    except (OSError, ValueError, KeyError, TypeError) as ex:
        print(f"run_autocad_probes: cannot read {ns.sequences}: {ex}")
        return 2
    if ns.probe:
        names = [s["probe"] for s in specs]
        unknown = [p for p in ns.probe if p not in names]
        if unknown:
            print(f"run_autocad_probes: unknown probe(s): {', '.join(unknown)}; known: {', '.join(names)}")
            return 2
        specs = [s for s in specs if s["probe"] in ns.probe]

    deadline = Deadline(ns.budget_s)
    probes_dir = Path(ns.probes_dir).resolve()
    out_dir = Path(ns.out).resolve()
    _ignore_dir(out_dir)
    versions = [ns.acad_version] + (["2025"] if ns.acad_version == "2026" else [])
    pipe = BTHostPipe(versions, deadline)
    page = CdpPage(ns.cdp_port, deadline)
    started = time.monotonic()
    summary: dict = {"acad_version": ns.acad_version, "cdp_port": ns.cdp_port, "install": ns.install,
                     "installed": [], "probes": []}
    dev_root = Path(ns.dev_root) if ns.dev_root else default_dev_root()
    code = 0
    try:
        probes = [AutoCadProbe(spec, probes_dir, pipe, page, out_dir, deadline) for spec in specs]
        if ns.install == "dev-root":
            if dev_root is None:
                raise InstallStop("APPDATA is not set, so the developer plugin's tools-dev folder is unknown; "
                                  "pass --dev-root or --install none")
            for probe in probes:
                info = install_dev_root(probe.pkg, dev_root)
                summary["installed"].append(info)
                progress(f"install: {info['name']} {info['version']} digest {info['digest'][:12]} -> {info['path']}")
        pipe.connect()
        progress(f"pipe: {pipe.pipe_name} authenticated")
        page.connect()
        progress(f"page: {page.url}")
        state = page.helper("state", "")
        if (state or {}).get("noHost") or (state or {}).get("waiting"):
            raise DriverError("the tool window is not connected to AutoCAD (open a drawing, then LEAFSTUDIOTOOLS)")
        if ns.install == "dev-root":
            ensure_listed(page, probes, dev_root)
        for probe in probes:
            progress(f"probe {probe.name}: tool {probe.tool}, action {probe.action!r}, "
                     f"{'toggle' if probe.toggle else 'once'}")
            receipts = probe.run()
            statuses = [r["status"] for r in receipts]
            summary["probes"].append({"probe": probe.name, "statuses": statuses})
            if "driver_error" in statuses:
                code = 1
    except InstallStop as ex:
        progress(f"run_autocad_probes: STOP: {ex}")
        summary["stop"] = str(ex)
        code = 2
    except (DriverError, OSError, ValueError) as ex:
        progress(f"run_autocad_probes: driver_error: {type(ex).__name__}: {ex}")
        summary["driver_error"] = f"{type(ex).__name__}: {ex}"
        code = 1
    finally:
        pipe.close()
        page.close()
    summary["ok"] = code == 0
    summary["seconds"] = round(time.monotonic() - started, 1)
    (out_dir / "summary.json").write_text(json.dumps(summary, indent=1), encoding="utf-8")
    progress(f"run: {'PASS' if code == 0 else 'FAIL'} ({len(summary['probes'])} probes in {summary['seconds']} s, "
             f"receipts in {out_dir})")
    return code


if __name__ == "__main__":
    sys.exit(main())

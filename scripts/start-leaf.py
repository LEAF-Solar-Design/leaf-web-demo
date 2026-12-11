#!/usr/bin/env python3
"""
start-leaf.py — one command that boots the Leaf platform for LOCAL DEV.

    python scripts/start-leaf.py                 # broker + app + web (mock APS)
    python scripts/start-leaf.py --with-harness  # + the real Agent-SDK Build sidecar
    python scripts/start-leaf.py --no-web         # backend only (broker + app)

What it starts (all at APS_LIVE=0 — no cloud, no secrets):

    broker   127.0.0.1:8140   sole APS-credential holder, ledger, kill-switch  (server/broker.py)
    app      127.0.0.1:8130   tenant-facing FastAPI: jobs spine, catalog,      (server/app.py)
                              write loop, NL router, usage/ops/tenant surfaces
    web      127.0.0.1:5175   Vite/React/three.js dev server (VITE_MOCK=0 ->    (web/)
                              talks to the live app)
    harness  127.0.0.1:8150   (optional) real Agent-SDK author loop, Build lane (harness/dist/scripts/serve.js)

If a default port is already taken (a stale squatter from a previous run is a
real gotcha), the next free port is chosen automatically and every dependent URL
is re-wired to match. Readiness is confirmed by hitting each service's health
endpoint; the URLs are printed once the stack is green. Ctrl-C tears the whole
tree down — no orphaned python/node left on your ports.

Pure standard library. Launch children with THIS interpreter (sys.executable) so
the app/broker run on the same Python that has fastapi/uvicorn installed.

Contract sources: server/CONTRACT-ADDENDUM.md (ports, envs), server/app.py:109,
server/broker.py (uvicorn bind), harness/scripts/serve.ts (HARNESS_PORT),
web/vite.config.js (5175), deploy/README.md (env table).
"""
from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

# ---- Layout -----------------------------------------------------------------
REPO = Path(__file__).resolve().parent.parent
SERVER_DIR = REPO / "server"
WEB_DIR = REPO / "web"
HARNESS_DIR = REPO / "harness"
HARNESS_ENTRY = HARNESS_DIR / "dist" / "scripts" / "serve.js"

IS_WIN = os.name == "nt"

# ---- Defaults (env-overridable, mirrored from the contract) -----------------
DEFAULT_BROKER_PORT = 8140   # server/broker.py  (BROKER_PORT)
DEFAULT_APP_PORT = 8130      # server/app.py     (APP_PORT)
DEFAULT_HARNESS_PORT = 8150  # harness serve.ts  (HARNESS_PORT)
DEFAULT_WEB_PORT = 5175      # web/vite.config.js

# A cold subscription-backed turn can spend several minutes in the spine and
# then several more in authoring. The app timeout and busy-session lease must
# outlive the harness timeout, or the UI reports failure while the harness
# continues and commits in the background.
DEFAULT_SPINE_TURN_TIMEOUT_S = "900"
DEFAULT_TURN_MAX_S = "930"
DEFAULT_AUTHOR_TIMEOUT_S = "600"


# ---- Small terminal helpers -------------------------------------------------
def say(msg: str) -> None:
    print(f"[start-leaf] {msg}", flush=True)


def is_port_free(port: str | int, exclusive: bool = False) -> bool:
    """A port is free if we can bind 127.0.0.1:<port> right now."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        try:
            if exclusive and IS_WIN:
                s.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            if not IS_WIN:
                # Match uvicorn/Node on POSIX: a closed connection in TIME_WAIT
                # is reusable, not a stale listener. Without this, a clean CI
                # restart silently moves services away from fixed client URLs.
                s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind(("127.0.0.1", int(port)))
            return True
        except OSError:
            return False


def pick_port(name: str, preferred: int, taken: set[int], strict: bool = False) -> int:
    """Return the preferred port if free, else the next free one (skipping ports
    already claimed for this run). Warn loudly when we move off the default so a
    stale squatter never silently breaks the wiring."""
    if preferred not in taken and is_port_free(preferred, exclusive=strict):
        taken.add(preferred)
        return preferred
    if strict:
        # Strict mode fails closed on a busy port, before spawning any child.
        raise SystemExit(f"ERROR: {name} port {preferred} is busy (--strict-ports)")
    say(f"WARNING: {name} default port {preferred} is busy (stale squatter?) — finding a free one")
    for candidate in range(preferred + 1, preferred + 200):
        if candidate not in taken and is_port_free(candidate):
            taken.add(candidate)
            say(f"         {name} -> {candidate}")
            return candidate
    raise SystemExit(f"could not find a free port for {name} near {preferred}")


def http_ok(url: str, timeout: float = 1.5, strict: bool = False) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            status = resp.status
    except urllib.error.HTTPError as exc:
        if strict:
            raise RuntimeError(f"health probe {url} returned HTTP {exc.code}; 2xx required") from exc
        return 200 <= exc.code < 500  # a 4xx still proves the server is listening
    except Exception:
        return False
    if strict:
        # Ready-file health probes accept 2xx only.
        if not 200 <= status < 300:
            raise RuntimeError(f"health probe {url} returned HTTP {status}; 2xx required")
        return True
    return 200 <= status < 500  # any real HTTP answer means it's up


def wait_healthy(name: str, url: str, deadline_s: float = 40.0, strict: bool = False) -> bool:
    """Poll a health URL until it answers or we time out."""
    start = time.time()
    while time.time() - start < deadline_s:
        if strict:
            for child in _children:
                if child.proc.poll() is not None:
                    raise RuntimeError(f"{child.name} exited during startup (code {child.proc.returncode})")
        if http_ok(url, strict=strict):
            say(f"OK   {name:<8} healthy  ({url})")
            return True
        time.sleep(0.5)
    if strict:
        raise RuntimeError(f"{name} did not report 2xx healthy within {int(deadline_s)}s ({url})")
    say(f"WARN {name:<8} did not report healthy within {int(deadline_s)}s ({url})")
    return False


OS_ENV_NAMES = frozenset({
    "PATH", "SYSTEMROOT", "TEMP", "TMP", "HOME", "USERPROFILE", "APPDATA",
    "LOCALAPPDATA", "PATHEXT", "COMSPEC", "LANG", "LD_LIBRARY_PATH",
})


def build_child_env(parent: dict[str, str], allowlist: list[str] | None) -> dict[str, str]:
    """An omitted list preserves inheritance; an empty list permits only OS essentials."""
    if allowlist is None:
        return dict(parent)
    names = set(OS_ENV_NAMES)
    for group in allowlist:
        for name in filter(None, (part.strip() for part in group.split(","))):
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
                raise ValueError(f"invalid environment variable name in --env-allowlist: {name!r}")
            names.add(name.upper() if IS_WIN else name)
    # Database URLs have no implicit exception: each must be explicitly named.
    return {key: value for key, value in parent.items()
            if (key.upper() if IS_WIN else key) in names}


def write_ready_file(path: Path, ports: dict[str, int | None]) -> None:
    """Publish a complete readiness record by replacing a temp file on the same volume."""
    payload = {
        "ports": {role: port for role, port in ports.items() if port is not None},
        "pids": {child.name: child.proc.pid for child in _children},
        "launcher_pid": os.getpid(),
    }
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                         prefix=f".{path.name}.", delete=False) as stream:
            temporary = Path(stream.name)
            json.dump(payload, stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def harness_authoring_defaults(env: dict[str, str]) -> tuple[str, str]:
    """Enable local repo mutation only when its PostgreSQL lease is configured."""
    has_database = bool(
        env.get("LEAF_HARNESS_DATABASE_URL", "").strip()
        or env.get("DATABASE_URL", "").strip()
    )
    return ("1", "singleton") if has_database else ("0", "disabled")


def harness_session_store_default(env: dict[str, str]) -> str:
    """Use the configured PostgreSQL authority instead of silently using files."""
    return (
        "postgres"
        if env.get("LEAF_HARNESS_DATABASE_URL", "").strip()
        or env.get("DATABASE_URL", "").strip()
        else "file"
    )


def agent_store_default(env: dict[str, str]) -> str:
    """Keep approvals, grants, rates, and audit on the configured shared database."""
    return (
        "postgres"
        if env.get("LEAF_HARNESS_DATABASE_URL", "").strip()
        or env.get("DATABASE_URL", "").strip()
        else "legacy"
    )


def platform_database_configured(env: dict[str, str]) -> bool:
    """Return true when the canonical worker's PostgreSQL authority is available."""
    return bool(env.get("DATABASE_URL", "").strip())


# One grammar for a selectable worker tool: the option check and the table's members share it.
CANONICAL_WORKER_TOOL_RE = re.compile(r"[a-z][a-z0-9-]{0,63}")


def project_worker_tools() -> frozenset[str] | None:
    """Read the worker's graph tool table; None when unreadable (callers fail closed).

    The table's source is compiled and run in a private namespace, so no server
    package, database driver, sys.path or sys.modules entry reaches the launcher
    and no bytecode cache is written beside the table. Fails closed: every way of
    leaving the table's code except an operator interrupt, and any member the
    launcher itself could not select, reads as no table.
    """
    path = SERVER_DIR / "solar_project_tools.py"
    try:
        namespace: dict[str, object] = {"__name__": "_leaf_solar_project_tools"}
        exec(compile(path.read_bytes(), str(path), "exec", dont_inherit=True), namespace)
        tools = namespace.get("SUPPORTED_TOOLS")
    except KeyboardInterrupt:
        # An operator interrupt is never a table failure.
        raise
    except BaseException:
        # Unreadable, uncompilable, failing or exiting in any way: the table is unavailable.
        return None
    if type(tools) is not frozenset or not tools:
        return None
    # Every member must be an exact str the launcher itself could select.
    if not all(type(tool) is str and CANONICAL_WORKER_TOOL_RE.fullmatch(tool) for tool in tools):
        return None
    return tools


def source_revision(env: dict[str, str]) -> str | None:
    """Resolve the checkout revision without overriding an operator value."""
    for name in (
        "LEAF_BUILD_REVISION",
        "LEAF_SOURCE_SHA",
        "SOURCE_REVISION",
        "GIT_COMMIT",
    ):
        value = env.get(name, "").strip()
        if value:
            return value
    try:
        completed = subprocess.run(
            ["git", "-C", str(REPO), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            env=env,
            timeout=5,
            check=True,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    revision = completed.stdout.strip().lower()
    return revision or None


# ---- Child-process management ----------------------------------------------
class Child:
    def __init__(self, name: str, proc: subprocess.Popen):
        self.name = name
        self.proc = proc


_children: list[Child] = []

# Windows Job Object (kill-on-close) — the bulletproof orphan guard. Every child
# is assigned to this job; when the launcher exits FOR ANY REASON (clean Ctrl-C,
# a crash, or a hard kill that skips our Python cleanup), Windows terminates the
# whole job tree. This is what guarantees "no orphaned python/node on your ports".
_win_job = None


def _make_win_job():
    """Create a kill-on-close Job Object. Returns a HANDLE or None on any failure."""
    global _win_job
    if not IS_WIN:
        return None
    try:
        import ctypes
        from ctypes import wintypes

        class JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
            _fields_ = [
                ("PerProcessUserTimeLimit", ctypes.c_int64),
                ("PerJobUserTimeLimit", ctypes.c_int64),
                ("LimitFlags", ctypes.c_uint32),
                ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t),
                ("ActiveProcessLimit", ctypes.c_uint32),
                ("Affinity", ctypes.c_size_t),
                ("PriorityClass", ctypes.c_uint32),
                ("SchedulingClass", ctypes.c_uint32),
            ]

        class IO_COUNTERS(ctypes.Structure):
            _fields_ = [(n, ctypes.c_uint64) for n in (
                "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
                "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]

        class JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
            _fields_ = [
                ("BasicLimitInformation", JOBOBJECT_BASIC_LIMIT_INFORMATION),
                ("IoInfo", IO_COUNTERS),
                ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t),
            ]

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateJobObjectW.restype = wintypes.HANDLE
        k32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int,
                                                ctypes.c_void_p, ctypes.c_uint32]
        job = k32.CreateJobObjectW(None, None)
        if not job:
            return None
        info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        info.BasicLimitInformation.LimitFlags = 0x2000  # KILL_ON_JOB_CLOSE
        ok = k32.SetInformationJobObject(
            job, 9, ctypes.byref(info), ctypes.sizeof(info))  # 9 = ExtendedLimitInformation
        if not ok:
            return None
        _win_job = (k32, job)
        say("orphan guard armed (Windows job object, kill-on-close)")
        return _win_job
    except Exception as exc:  # ctypes/OS edge — fall back to taskkill-only
        say(f"note: job-object guard unavailable ({exc}); relying on taskkill cleanup")
        return None


def _assign_to_job(proc: subprocess.Popen) -> None:
    if not _win_job:
        return
    try:
        import ctypes
        from ctypes import wintypes
        k32, job = _win_job
        k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        k32.AssignProcessToJobObject(job, int(proc._handle))
    except Exception:
        pass  # graceful taskkill still covers cleanup


def spawn(name: str, cmd: list[str], cwd: Path, env: dict) -> Child:
    say(f"start {name}: {' '.join(str(c) for c in cmd)}  (cwd={cwd.name})")
    creationflags = 0
    if IS_WIN:
        # New process group so a console Ctrl-C does NOT race us to the children;
        # we orchestrate the teardown ourselves via taskkill /T.
        creationflags = subprocess.CREATE_NEW_PROCESS_GROUP
    kwargs: dict = {"cwd": str(cwd), "env": env, "creationflags": creationflags}
    if not IS_WIN:
        kwargs["start_new_session"] = True  # own process group for killpg
    proc = subprocess.Popen([str(c) for c in cmd], **kwargs)
    _assign_to_job(proc)  # Windows kill-on-close job guard (no-op elsewhere)
    child = Child(name, proc)
    _children.append(child)
    return child


def kill_child(child: Child) -> None:
    proc = child.proc
    try:
        if IS_WIN:
            # /T kills the whole tree (npm -> node -> vite; node -> git worker).
            subprocess.run(
                ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False,
            )
        else:
            # The group can outlive its leader (npm -> node -> vite).
            os.killpg(proc.pid, signal.SIGTERM)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def cleanup() -> None:
    global _win_job
    if not _children and not _win_job:
        return
    say("shutting down (Ctrl-C) - stopping child processes ...")
    for child in reversed(_children):
        kill_child(child)
    # Brief confirm — kept short so the whole teardown fits inside Windows'
    # console-control grace window (the job-object guard is the backstop).
    deadline = time.time() + 2.5
    for child in reversed(_children):
        while child.proc.poll() is None and time.time() < deadline:
            time.sleep(0.1)
        state = "stopped" if child.proc.poll() is not None else "signaled"
        say(f"  {child.name:<8} {state}")
    if _win_job:
        from ctypes import wintypes
        k32, job = _win_job
        k32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        k32.TerminateJobObject(job, 1)  # includes descendants whose parent already exited
        k32.CloseHandle(job)
        _win_job = None
    if not IS_WIN:
        for child in reversed(_children):
            try:
                os.killpg(child.proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
    for child in _children:
        try:
            child.proc.wait(timeout=2.5)
        except subprocess.TimeoutExpired:
            child.proc.kill()
            child.proc.wait()
    _children.clear()
    say("done.")


# ---- Node / npm resolution --------------------------------------------------
def resolve_exe(name: str) -> str | None:
    """shutil.which finds the .cmd shim on Windows (npm.cmd) and the bare exe elsewhere."""
    return shutil.which(name)


# ---- Main -------------------------------------------------------------------
def main() -> int:
    ap = argparse.ArgumentParser(
        description="Boot the Leaf platform for local dev (broker + app + web, APS_LIVE=0).",
    )
    ap.add_argument("--no-web", action="store_true", help="skip the Vite web dev server (backend only)")
    ap.add_argument("--canonical-worker-tool", metavar="TOOL")
    ap.add_argument("--no-canonical-worker", action="store_true", help="skip the canonical worker")
    ap.add_argument("--test-identity", action="store_true", help="verify live local test identity configuration")
    ap.add_argument("--canonical-worker-id", metavar="ID")
    ap.add_argument("--with-harness", action="store_true",
                    help="also boot the compiled Agent-SDK harness sidecar (Build lane)")
    ap.add_argument("--broker-port", type=int, default=int(os.environ.get("BROKER_PORT", DEFAULT_BROKER_PORT)))
    ap.add_argument("--app-port", type=int, default=int(os.environ.get("APP_PORT", DEFAULT_APP_PORT)))
    ap.add_argument("--harness-port", type=int, default=int(os.environ.get("HARNESS_PORT", DEFAULT_HARNESS_PORT)))
    ap.add_argument("--web-port", type=int, default=DEFAULT_WEB_PORT)
    ap.add_argument("--strict-ports", action="store_true", help="fail if a requested service port is busy")
    ap.add_argument("--ready-file", type=Path, help="atomically write JSON after all services return 2xx")
    ap.add_argument("--env-allowlist", action="append", metavar="NAME[,NAME...]",
                    help="inherit only named variables plus OS essentials (repeatable)")
    ap.add_argument("--print-child-env", action="store_true", help="print the base child environment as JSON and exit")
    args = ap.parse_args()

    if args.no_canonical_worker and args.canonical_worker_tool is not None:
        print("--no-canonical-worker conflicts with --canonical-worker-tool.", file=sys.stderr)
        return 2

    # Refuse explicit project-worker configuration before ports, files or children.
    if args.canonical_worker_tool is not None and not CANONICAL_WORKER_TOOL_RE.fullmatch(
            args.canonical_worker_tool):
        print("Invalid canonical worker tool.", file=sys.stderr)
        return 2
    if args.canonical_worker_tool is not None:
        # The worker runs a selected tool with --readiness, which admits graph tools only.
        supported = project_worker_tools()
        if supported is None:
            print("Canonical worker tool table is unavailable.", file=sys.stderr)
            return 2
        if args.canonical_worker_tool not in supported:
            print("Unsupported canonical worker tool.", file=sys.stderr)
            return 2
    if args.canonical_worker_id is not None and (
            args.canonical_worker_tool is None or not re.fullmatch(
                r"[A-Za-z0-9._:-]{1,128}", args.canonical_worker_id)):
        print("A valid canonical worker id requires --canonical-worker-tool.", file=sys.stderr)
        return 2

    operator_env = build_child_env(os.environ, args.env_allowlist)
    base_env = dict(operator_env, APS_LIVE="0")
    if args.test_identity:
        if not (
                args.env_allowlist is not None
                and base_env.get("LEAF_AUTH_LIVE") == "1"
                and base_env.get("LEAF_RUNTIME_ENV") in ("local", "test")
                and Path(base_env.get("LEAF_AUTH0_JWKS_FILE", "")).is_file()
                and base_env.get("LEAF_AUTH0_ISSUER", "").startswith("https://test-identity.leaf.invalid/")
                and base_env.get("LEAF_AUTH0_AUDIENCE")):
            print("--test-identity requires an allowlisted live local/test identity with an existing JWKS file, test issuer and audience.", file=sys.stderr)
            return 2
    if args.canonical_worker_tool is not None:
        if not platform_database_configured(base_env):
            print("Canonical worker selection requires a platform database.", file=sys.stderr)
            return 2
        if ("LEAF_CANONICAL_WORKER_TOOL" in base_env
                and base_env["LEAF_CANONICAL_WORKER_TOOL"] != args.canonical_worker_tool):
            print("Canonical worker tool conflicts with the child environment.", file=sys.stderr)
            return 2
        base_env["LEAF_CANONICAL_WORKER_TOOL"] = args.canonical_worker_tool
    if args.env_allowlist is not None and not args.test_identity:
        base_env["LEAF_AUTH_LIVE"] = "0"
    if args.print_child_env:
        base_env.setdefault(
            "LEAF_TENANTS_DIR",
            "C:/tmp/leaf-tenants" if os.name == "nt" else "/tmp/leaf-tenants",
        )
        print(json.dumps(base_env), flush=True)
        return 0
    if args.ready_file:
        # A previous boot's receipt must never be mistaken for this boot's readiness.
        args.ready_file.unlink(missing_ok=True)
    if args.strict_ports:
        requested = [("broker", args.broker_port), ("app", args.app_port)]
        if args.with_harness:
            requested.append(("harness", args.harness_port))
        if not args.no_web:
            requested.append(("web", args.web_port))
        checked: set[int] = set()
        for role, port in requested:
            pick_port(role, port, checked, strict=True)

    # Sanity: the two backend entrypoints must exist.
    for entry in (SERVER_DIR / "app.py", SERVER_DIR / "broker.py"):
        if not entry.exists():
            say(f"ERROR: missing {entry} — run this from inside the leaf-web-demo repo.")
            return 2

    want_web = not args.no_web
    want_harness = args.with_harness

    if want_harness and not HARNESS_ENTRY.exists():
        say(f"ERROR: --with-harness needs the compiled sidecar at {HARNESS_ENTRY}")
        say("       build it first:  cd harness && npm install && npm run build")
        return 2

    npm = resolve_exe("npm") if want_web else None
    if want_web and not npm:
        if args.ready_file:
            raise RuntimeError("npm not found on PATH; cannot start the requested web service")
        say("WARNING: npm not found on PATH — skipping the web dev server (backend still boots).")
        want_web = False

    # ---- Allocate ports up front so every dependent URL is wired correctly ---
    taken: set[int] = set()
    broker_port = pick_port("broker", args.broker_port, taken, args.strict_ports)
    app_port = pick_port("app", args.app_port, taken, args.strict_ports)
    harness_port = pick_port("harness", args.harness_port, taken, args.strict_ports) if want_harness else None
    web_port = pick_port("web", args.web_port, taken, args.strict_ports) if want_web else None

    broker_url = f"http://127.0.0.1:{broker_port}"
    app_url = f"http://127.0.0.1:{app_port}"
    harness_url = f"http://127.0.0.1:{harness_port}" if harness_port else None
    web_url = f"http://127.0.0.1:{web_port}" if web_port else None

    base_env["APS_LIVE"] = "0"  # local dev is always mock — no cloud, no secrets
    revision = source_revision(base_env)
    if revision:
        base_env.setdefault("LEAF_BUILD_REVISION", revision)
    # The harness authors into this tenant repo root. The app must catalog the
    # same files and the broker must resolve their entry scripts from it.
    # Without one shared value, authoring appears to work but every design-time
    # test and later runtime dispatch reports "no local implementation".
    base_env.setdefault(
        "LEAF_TENANTS_DIR",
        "C:/tmp/leaf-tenants" if os.name == "nt" else "/tmp/leaf-tenants",
    )

    # Converse back-edge secret (wire contract §0): the harness authenticates to
    # the app with X-Dispatch-Secret. Unset in EITHER child => /internal/agent/gate
    # 401s and every spine tool is denied while all four services report healthy —
    # a silent dead end. Mint one ephemeral value per boot and give it to BOTH
    # children so a clean environment works; an operator-set secret always wins.
    dispatch_secret = operator_env.get("LEAF_APP_DISPATCH_SECRET", "").strip()
    ephemeral_dispatch = want_harness and not dispatch_secret
    if ephemeral_dispatch:
        dispatch_secret = secrets.token_urlsafe(32)

    def _startup_stop(_signum=None, _frame=None):
        raise KeyboardInterrupt

    signal.signal(signal.SIGINT, _startup_stop)
    if IS_WIN:
        if hasattr(signal, "SIGBREAK"):
            signal.signal(signal.SIGBREAK, _startup_stop)
    else:
        signal.signal(signal.SIGTERM, _startup_stop)

    _make_win_job()  # arm the kill-on-close guard before any child is spawned

    say("=" * 70)
    say("Leaf platform — local dev boot (APS_LIVE=0, no secrets)")
    say("=" * 70)

    # ---- 1) broker (sole credential holder; binds 127.0.0.1) -----------------
    broker_env = dict(base_env, BROKER_PORT=str(broker_port))
    spawn("broker", [sys.executable, "broker.py"], SERVER_DIR, broker_env)

    # ---- 2) canonical solver worker (shared PostgreSQL authority) -----------
    # Local Projects should exercise the same queued job boundary as staging.
    # Without this process, readiness is degraded and string-autofill is offline.
    worker_enabled = not args.no_canonical_worker and platform_database_configured(base_env)
    if worker_enabled:
        base_env.setdefault("LEAF_CANONICAL_WORKER_REQUIRED", "1")
        worker_argv = [sys.executable, "canonical_worker.py"]
        if args.canonical_worker_tool is not None:
            worker_argv += ["--tool", args.canonical_worker_tool, "--readiness"]
            if args.canonical_worker_id is not None:
                # A leading hyphen is valid in an ID but argparse treats a
                # separate token as an option. Bind that value with '='.
                if args.canonical_worker_id.startswith("-"):
                    worker_argv += ["--worker-id=" + args.canonical_worker_id]
                else:
                    worker_argv += ["--worker-id", args.canonical_worker_id]
        spawn(
            "worker",
            worker_argv,
            SERVER_DIR,
            base_env,
        )

    # ---- 3) harness sidecar (optional Build lane) ----------------------------
    if want_harness:
        node = resolve_exe("node") or "node"
        authored_execution, authoring_mode = harness_authoring_defaults(base_env)
        harness_env = dict(
            base_env,
            HARNESS_PORT=str(harness_port),
            BROKER_URL=broker_url,
            LEAF_REPO_ROOT=str(REPO),
            # Repo mutation also needs the PostgreSQL writer lease. Keep the
            # sidecar read-only when that database is not configured.
            LEAF_AUTHORED_EXECUTION=operator_env.get(
                "LEAF_AUTHORED_EXECUTION", authored_execution
            ),
            LEAF_HARNESS_AUTHORING_MODE=operator_env.get(
                "LEAF_HARNESS_AUTHORING_MODE", authoring_mode
            ),
            LEAF_HARNESS_SESSION_STORE=operator_env.get(
                "LEAF_HARNESS_SESSION_STORE",
                harness_session_store_default(base_env),
            ),
            LEAF_SPINE_TURN_TIMEOUT_S=operator_env.get(
                "LEAF_SPINE_TURN_TIMEOUT_S", DEFAULT_SPINE_TURN_TIMEOUT_S
            ),
            # Converse back-edge: the harness must call the SAME app this launcher
            # boots even when the app moved off its default port (stale squatter).
            LEAF_APP_URL=app_url,
            LEAF_APP_DISPATCH_SECRET=dispatch_secret,
        )
        spawn("harness", [node, str(HARNESS_ENTRY)], HARNESS_DIR, harness_env)

    # ---- 4) app (talks to broker over HTTP; never holds the APS credential) --
    app_env = dict(
        base_env,
        APP_PORT=str(app_port),
        BROKER_URL=broker_url,
        LEAF_AGENT_STORE=operator_env.get(
            "LEAF_AGENT_STORE", agent_store_default(base_env)
        ),
    )
    if web_url and app_env.get("LEAF_CORS_ORIGINS"):
        origins = [origin.strip() for origin in app_env["LEAF_CORS_ORIGINS"].split(",")]
        origins = [origin for origin in origins if origin]
        if origins and "*" not in origins:
            # The web port can move when 5175 is taken.
            app_env["LEAF_CORS_ORIGINS"] = ",".join(dict.fromkeys(
                [*origins, web_url, f"http://localhost:{web_port}"]
            ))
    if harness_url:
        app_env["LEAF_AUTHOR_HARNESS_URL"] = harness_url
        app_env["LEAF_CONVERSE_HARNESS_URL"] = harness_url
        app_env["LEAF_APP_DISPATCH_SECRET"] = dispatch_secret
        # A live harness can take longer than the historical synchronous proxy
        # budget. Keep both sides aligned and never mask a harness failure with
        # the deterministic template path in this real-service launcher.
        app_env["LEAF_AUTHOR_TIMEOUT_S"] = operator_env.get(
            "LEAF_AUTHOR_TIMEOUT_S", DEFAULT_AUTHOR_TIMEOUT_S
        )
        app_env["TURN_MAX_S"] = operator_env.get(
            "TURN_MAX_S", DEFAULT_TURN_MAX_S
        )
        app_env["LEAF_AUTHOR_TEMPLATE_FALLBACK"] = operator_env.get(
            "LEAF_AUTHOR_TEMPLATE_FALLBACK", "0"
        )
    spawn("app", [sys.executable, "app.py"], SERVER_DIR, app_env)

    # ---- 5) web (Vite dev; VITE_MOCK=0 so the browser hits the live app) -----
    if want_web:
        web_env = dict(base_env, VITE_MOCK="0", VITE_API_BASE=app_url)
        # Bind Vite to IPv4 explicitly: its default `localhost` resolves to IPv6
        # (::1) on Windows, so a 127.0.0.1 health check (and the URL we print)
        # would miss it. Same IPv4/IPv6 trap deploy/README.md flags for nginx.
        spawn(
            "web",
            [npm, "run", "dev", "--", "--host", "127.0.0.1", "--port", str(web_port), "--strictPort"],
            WEB_DIR, web_env,
        )

    # ---- Readiness (health endpoints) ---------------------------------------
    say("-" * 70)
    say("waiting for services to report healthy ...")
    wait_healthy("broker", f"{broker_url}/broker/health", strict=bool(args.ready_file))
    if want_harness:
        wait_healthy("harness", f"{harness_url}/health", strict=bool(args.ready_file))
    wait_healthy("app", f"{app_url}/api/health", strict=bool(args.ready_file))
    if worker_enabled:
        wait_healthy("worker", f"{app_url}/api/ready", strict=bool(args.ready_file))
    if want_web:
        wait_healthy("web", f"{web_url}/", strict=bool(args.ready_file))
    if args.ready_file:
        for child in _children:
            if child.proc.poll() is not None:
                raise RuntimeError(f"{child.name} exited before readiness could be published")
        write_ready_file(args.ready_file, {
            "broker": broker_port, "app": app_port, "harness": harness_port, "web": web_port,
        })

    # ---- Summary banner ------------------------------------------------------
    say("=" * 70)
    say("Leaf is up. Open:")
    if want_web:
        say(f"    Web UI     {web_url}     <- open this")
    say(f"    App API    {app_url}/api/health")
    say(f"    Broker     {broker_url}/broker/health   (internal; app talks to it)")
    if want_harness:
        say(f"    Harness    {harness_url}/health          (Build lane sidecar)")
        if ephemeral_dispatch:
            say("    Converse back edge ENABLED with an ephemeral dev secret")
            say("          (regenerated every boot; set LEAF_APP_DISPATCH_SECRET to pin it).")
        else:
            say("    Converse back edge ENABLED with the LEAF_APP_DISPATCH_SECRET from your env.")
        say("    NOTE: authoring a tool needs a linked Claude grant per tenant")
        say("          (POST /api/tenant/claude-grant); without it /api/author")
        say("          returns a calm GRANT_REQUIRED (401) — no LLM credit spent.")
        if authored_execution != "1" or authoring_mode != "singleton":
            say("    NOTE: Build repo mutation is read-only until PostgreSQL")
            say("          writer-lease configuration is provided.")
    if worker_enabled:
        say("    Worker     canonical PostgreSQL solve worker ENABLED")
    say("")
    say("Everything runs at APS_LIVE=0 (pure-python results from real geometry).")
    say("Press Ctrl-C to stop the whole stack.")
    say("=" * 70)

    # ---- Graceful-stop signals -----------------------------------------------
    # Route every stop signal to a flag the monitor loop polls (short sleeps), so
    # teardown starts within ~0.2s regardless of platform signal-delivery quirks:
    #   Ctrl-C (SIGINT / CTRL_C_EVENT), CTRL_BREAK_EVENT (SIGBREAK, Windows),
    #   and SIGTERM (POSIX). The job-object guard is the backstop if we're killed
    #   before cleanup runs at all.
    stop = {"requested": False}

    def _request_stop(_signum=None, _frame=None):
        stop["requested"] = True

    signal.signal(signal.SIGINT, _request_stop)
    if IS_WIN:
        if hasattr(signal, "SIGBREAK"):
            signal.signal(signal.SIGBREAK, _request_stop)
    else:
        signal.signal(signal.SIGTERM, _request_stop)

    # ---- Monitor loop: block until a stop signal, watching for a core crash --
    core = {"broker", "app"} | ({"worker"} if worker_enabled else set())
    if args.ready_file:
        core.update(child.name for child in _children)
    rc = 0
    try:
        while not stop["requested"]:
            time.sleep(0.2)
            for child in list(_children):
                if child.proc.poll() is not None:
                    code = child.proc.returncode
                    if child.name in core:
                        say(f"ERROR: {child.name} exited unexpectedly (code {code}) - tearing down.")
                        rc = 1
                        stop["requested"] = True
                        break
                    say(f"NOTE: {child.name} exited (code {code}); leaving the rest running.")
                    _children.remove(child)
    except KeyboardInterrupt:
        pass
    finally:
        cleanup()
    return rc


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        raise SystemExit(130)
    except Exception as exc:
        print(f"[start-leaf] ERROR: {exc}", file=sys.stderr, flush=True)
        raise SystemExit(1)
    finally:
        cleanup()

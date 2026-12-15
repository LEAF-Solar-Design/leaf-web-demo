"""Dispatch the held-out Studio benchmark trial half to a leased execution host (audit F062, slice R1).

Forked from pieces_ab.py: same hosts, leasing, Windows dispatch, Claude key resolution, budget cap, ledger,
resume and atomic save. Tasks come from a read-only --set-dir of task.json files. This launcher never reads
oracles: a set directory holding any path named `oracles` is refused before a task is read. No scoring.
No local trial path.
"""
import argparse
import base64
import gzip
import hashlib
import io
import json
import math
import os
from pathlib import Path
import shlex
import statistics
import subprocess
import sys
import tarfile
import tempfile
import time
import threading
from contextlib import ExitStack, contextmanager
import re

ROOT = Path(__file__).resolve().parents[2]
HARNESS = ROOT / "harness"
TRIAL_TS = "scripts/studioBenchTrial.ts"
TRIAL_JS = "dist/scripts/studioBenchTrial.js"
MODELS = {"stub": "stub", "claude": "claude-sonnet-5-5", "openrouter": "anthropic/claude-sonnet-5.5", "qwen4": "qwen4-35b-a3b"}
# Operator 12-14: the Claude arms route through OpenRouter while the Anthropic org key is over its limit.
OPENROUTER_MODELS = ("anthropic/claude-sonnet-5.5", "anthropic/claude-haiku-5.5")
OPENROUTER_ENDPOINT = "https://openrouter.ai/api"
OPENROUTER_PRICES_URL = "https://openrouter.ai/api/v1/models"
OPENROUTER_SECRET_ID = "leaf-staging/studio-openrouter-key"
OPENROUTER_KEY = re.compile(r"sk-or-v1-[A-Za-z0-9_-]{31,191}")
KEYISH = re.compile(r"sk-(?:ant|or)-[A-Za-z0-9_-]+")
# Paid providers share one budget rule: one cumulative cap per run, at most 50 USD, and the paid-cell resume guard.
PAID = {"claude", "openrouter"}
ARMS = {"baseline": False, "assisted": True}
SCHEMA = "studio-bench-v1"
TASK_SCHEMA = "studio-bench-task-v1"
# F398: mini storage roots come from the storage guard (`~/bin/leaf-storage path <class>`), never a fixed volume path,
# pinned to the allocator lease that runs the command (scripts/storage/README.md), never a separate lease.
STORAGE = ('LEAF_WORK="$(~/bin/leaf-storage path --pinned "${MINI_ALLOC_TICKET:?}" work)" || exit 75\n'
           'LEAF_CACHE="$(~/bin/leaf-storage path --pinned "${MINI_ALLOC_TICKET:?}" cache)" || exit 75\n'
           'export LEAF_WORK LEAF_CACHE\n')
CACHE = '"${LEAF_CACHE:?}"'
WORK_DIR = re.compile(r"/[A-Za-z0-9._/-]+/studio-bench\.[A-Za-z0-9]{8}")
# Every mini command runs under the allocator wrapper (rules/mac-build-host.md), never a bare ssh.
MINI_ALLOC = Path.home()/".claude/scripts/mac-mini/mini_alloc_client.py"
MINI_QUEUE_WAIT_S = 1800
# The wrapper's child: forwards the lease ticket (MINI_ALLOC_TICKET, set by the wrapper) to the remote shell so storage
# lookups pin to it. stdin is inherited, so a key still travels by pipe only. A missing ticket exits 75 (unavailable).
FORWARD_TICKET = ("import os,re,subprocess,sys\n"
                  "t=os.environ.get('MINI_ALLOC_TICKET','')\n"
                  "if not re.fullmatch(r'[A-Za-z0-9._:-]{1,128}',t): sys.exit(75)\n"
                  "sys.exit(subprocess.call(sys.argv[1:-1]+['MINI_ALLOC_TICKET='+t+' '+sys.argv[-1]]))\n")
# The vendored in-trial meter's list prices (read, never copied) and the stepUnits weights per 100 units.
METER_SOURCE = HARNESS/"src/vendor/mushy-author/ports/impl/agentSdkTurnRunner.ts"
METER_WEIGHTS = dict(input=("input", 100), output=("output", 100), cache_write=("input", 125), cache_read=("input", 10))
PREFLIGHT_CEILING_USD = 0.05
TASK_DIR = "bench-tasks"
OUT_DIR = "bench-out"
MAX_TASKS = 256
MAX_TASK_BYTES = 1024 * 1024
MAX_PACKAGE_FILES = 64
MAX_PACKAGE_BYTES = 4 * 1024 * 1024
MAX_TRIAL_TURNS = 4
# Per-trial edit attempts a no-edit (question) task records; each must be 0 for a clean answer.
NO_EDIT_COUNTS = ("proposal_calls", "apply_calls", "publish_calls", "network_calls", "staged_change_sets")
FORBIDDEN_NAMES = {"oracles", "checks.json", "expected", "expected.json"}
TASK_ID = re.compile(r"[A-Z][0-9]{2}")
RUN_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")


def digest(data):
    return hashlib.sha256(data).hexdigest()


LAPTOPS = {"kevs-laptop": "kevs-laptop", "zachs-laptop": "zwlaptop"}
SSH = ["ssh", "-T", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes", "-o", "ConnectTimeout=15"]
SECRET_ID = "leaf-studio/anthropic-trial-key"


def resolve_claude_key():
    try:
        import boto3
        session = boto3.Session(region_name="us-east-1")
        if session.client("sts").get_caller_identity()["Account"] == "807034087062":
            key = session.client("secretsmanager").get_secret_value(SecretId=SECRET_ID)["SecretString"]
            if re.fullmatch(r"sk-ant-api[\w-]{20,}", key):
                return key
    except Exception:
        pass
    raise SystemExit("credential_unavailable")


def openrouter_key_ok(key):
    """Shape only: `sk-or-v1-` and 40 to 200 safe characters. Never logs the value, its length or a prefix."""
    return isinstance(key, str) and OPENROUTER_KEY.fullmatch(key) is not None


def resolve_openrouter_key():
    """Resolved in process exactly like resolve_claude_key; it reaches the trial on stdin only."""
    try:
        import boto3
        session = boto3.Session(region_name="us-east-1")
        if session.client("sts").get_caller_identity()["Account"] == "807034087062":
            key = session.client("secretsmanager").get_secret_value(SecretId=OPENROUTER_SECRET_ID)["SecretString"].strip()
            if key.startswith("{"):
                found = [v.strip() for v in json.loads(key).values() if isinstance(v, str) and openrouter_key_ok(v.strip())]
                key = found[0] if len(found) == 1 else ""
            if openrouter_key_ok(key):
                return key
    except Exception:
        pass
    raise SystemExit("credential_unavailable")


def resolve_key(provider):
    return resolve_claude_key() if provider == "claude" else resolve_openrouter_key() if provider == "openrouter" else ""


def check_openrouter_model(model):
    if model not in OPENROUTER_MODELS:
        raise SystemExit("openrouter model not allowed")
    return model


def fetch_openrouter_models():
    """The public model list, read in bounded chunks (16 MiB cap), 30 s timeout."""
    import urllib.request
    request = urllib.request.Request(OPENROUTER_PRICES_URL, headers={"User-Agent": "studio-bench/1",
                                                                      "Accept": "application/json"})
    chunks, total = [], 0
    with urllib.request.urlopen(request, timeout=30) as response:
        if response.status != 200:
            raise ValueError("model list status")
        while chunk := response.read(1 << 20):
            total += len(chunk)
            if total > 16 << 20:
                raise ValueError("model list too large")
            chunks.append(chunk)
    return b"".join(chunks)


def openrouter_prices(model, fetch=None):
    """Per-token USD for one model id, fetched once at run start. Fails closed: no price, no run."""
    check_openrouter_model(model)
    try:
        entry = next(m for m in json.loads((fetch or fetch_openrouter_models)())["data"] if m.get("id") == model)
        pricing = entry["pricing"]
        prompt, completion = float(pricing["prompt"]), float(pricing["completion"])
        write = max(prompt, float(pricing.get("input_cache_write") or 0))
    except Exception:
        raise SystemExit("openrouter_prices_unavailable")
    if not all(math.isfinite(v) and 0 < v < 1e-3 for v in (prompt, completion, write)):
        raise SystemExit("openrouter_prices_unavailable")
    # Cache reads are charged at the full input price so the figure can only over-count.
    return dict(model=model, input=prompt, output=completion, cache_read=prompt, cache_write=write,
                source=OPENROUTER_PRICES_URL)


def priced_cost(r, prices):
    """Tokens x run-start prices, cache reads at the input price. None when any of the four token counts is missing
    or invalid: an absent cache count is never read as 0."""
    tokens = [r.get("input_tokens"), r.get("output_tokens"), r.get("cache_read_tokens"), r.get("cache_write_tokens")]
    if not all(type(v) in (int, float) and math.isfinite(v) and v >= 0 for v in tokens):
        return None
    return ((tokens[0] + tokens[2]) * prices["input"] + tokens[1] * prices["output"] + tokens[3] * prices["cache_write"])


def meter_prices(source=None):
    """MODEL_USD_PER_MTOK as the vendored meter reads it, parsed from its source. Fails closed."""
    try:
        text = (source if source is not None else METER_SOURCE.read_text(encoding="utf8"))
        block = re.search(r"export const MODEL_USD_PER_MTOK\b[^=]*=\s*Object\.freeze\(\{(.*?)\}\);", text, re.S).group(1)
        found = re.findall(r"(haiku|sonnet|opus): Object\.freeze\(\{ input: (\d+), output: (\d+) \}\)", block)
    except (OSError, AttributeError):
        raise SystemExit("meter_prices_unavailable")
    prices = {name: dict(input=int(i), output=int(o)) for name, i, o in found}
    if len(found) != 3 or set(prices) != {"haiku", "sonnet", "opus"} or not all(
            0 < p["input"] <= p["output"] for p in prices.values()):
        raise SystemExit("meter_prices_unavailable")
    return prices


def meter_family(model, table):
    """The MODEL_USD_PER_MTOK row stepUnits picks for a model id: haiku, else sonnet, else opus."""
    return table["haiku"] if "haiku" in model else table["sonnet"] if "sonnet" in model else table["opus"]


LEDGER_FIELDS = dict(input="input_tokens", output="output_tokens", cache_write="cache_write_tokens",
                     cache_read="cache_read_tokens")


def list_cost(r, model, meter=None):
    """Tokens at the REQUESTED model's Anthropic list rate exactly as the vendored stepUnits prices them (cache writes
    1.25x input, cache reads 0.1x input), in integer 1e-8 USD units, then USD. None when any count is missing or
    invalid. Same operations as studioBenchTrial.ts priceLedger, so the two agree bit for bit."""
    if not all(type(r.get(f)) in (int, float) and math.isfinite(r[f]) and r[f] >= 0 for f in LEDGER_FIELDS.values()):
        return None
    family = meter_family(model, meter or meter_prices())
    units = 0
    for kind, (side, weight) in METER_WEIGHTS.items():
        units += math.ceil(r[LEDGER_FIELDS[kind]]) * (family[side] * weight)
    return units / 1e8


def ledger_cost(r, prices, model, meter=None):
    """The OpenRouter ledger figure: (floor, list, max(floor, list)), or None when a token count is missing. The SDK's
    total_cost_usd never enters it: the Claude CLI does not know `anthropic/claude-*-5.5` and prices it at Opus list."""
    floor, listed = priced_cost(r, prices), list_cost(r, model, meter)
    return None if floor is None or listed is None else (floor, listed, max(floor, listed))


def meter_ratio(model, prices, meter=None):
    """R = max(1, max over kinds of floor price / meter price), the model family picked as stepUnits does. Same
    operations as studioBenchTrial.ts meterRatio, so the trial's check agrees bit for bit."""
    table = meter or meter_prices()
    family = meter_family(model, table)
    units = {kind: family[side] * weight for kind, (side, weight) in METER_WEIGHTS.items()}
    return max(1, *(prices[kind] * 1e8 / units[kind] for kind in ("input", "output", "cache_write", "cache_read")))


def paid_stop(rows):
    """The paid-cell resume guard: stop paid cells once any paid attempt is incomplete, uncosted, mismatched, rate
    limited or out of budget."""
    attempts = [r for r in rows if r["provider"] in PAID and r["failure_class"] != "not_run"]
    return any(r.get("usage_incomplete") is not False or type(r.get("cost_usd")) not in (int, float)
               or not math.isfinite(r["cost_usd"]) or r["cost_usd"] < 0 or r.get("provider_mismatch")
               or r["failure_class"] in ("budget_exhausted", "rate_limited") for r in attempts)


def load_set(set_dir):
    """Read every task.json under a read-only set directory. Fails closed on any oracle-named path or symlink."""
    set_dir = Path(set_dir).resolve()
    if not set_dir.is_dir():
        raise SystemExit("set directory missing")
    for part in set_dir.parts:
        if part.lower() in FORBIDDEN_NAMES:
            raise SystemExit("set directory names an oracle path")
    found = []
    for folder, dirs, files in os.walk(set_dir, followlinks=False):
        for name in dirs + files:
            path = Path(folder) / name
            if name.lower() in FORBIDDEN_NAMES:
                raise SystemExit("set directory contains an oracle path: refusing to read any task")
            if path.is_symlink():
                raise SystemExit("set directory contains a symlink")
        found += [Path(folder) / name for name in files if name.lower().endswith(".json")]
        if len(found) > MAX_TASKS:
            raise SystemExit("set directory holds too many task files")
    tasks = {}
    for path in sorted(found):
        if path.stat().st_size > MAX_TASK_BYTES:
            raise SystemExit(f"task file over 1 MiB: {path.name}")
        data = path.read_bytes()
        try:
            task = json.loads(data)
        except ValueError:
            raise SystemExit(f"task file is not JSON: {path.name}")
        if not isinstance(task, dict) or task.get("schema") != TASK_SCHEMA:
            raise SystemExit(f"task schema mismatch: {path.name}")
        tid = task.get("id")
        if not isinstance(tid, str) or not TASK_ID.fullmatch(tid) or tid in tasks:
            raise SystemExit(f"task id invalid or duplicate: {path.name}")
        if not isinstance(task.get("turns"), list) or not task["turns"]:
            raise SystemExit(f"task turns invalid: {tid}")
        tasks[tid] = dict(path=path, bytes=data, sha256=digest(data), host=task.get("host"), turns=len(task["turns"]),
                          stale_base=isinstance(task.get("stale_base"), dict), kind=task.get("kind"),
                          stale_on_read=isinstance(task.get("stale_base"), dict)
                          and task["stale_base"].get("trigger") == "after_first_read")
    if not tasks:
        raise SystemExit("set directory holds no tasks")
    return tasks


def set_digest(tasks):
    return digest(json.dumps({k: tasks[k]["sha256"] for k in sorted(tasks)}, sort_keys=True).encode())


# The command line is constant. Read a nonsecret Python program, then its binary
# payload, without letting PowerShell transcode either stream. Keep stdin open
# until the supervisor exits so that EOF means controller loss.
def remote_windows(host, command, data=None, timeout=120):
    if host not in LAPTOPS:
        raise ValueError("invalid laptop")
    bootstrap = """$ErrorActionPreference='Stop'
python.exe -IBu -c "import sys,base64;exec(base64.b64decode(sys.stdin.buffer.readline()))"
exit $LASTEXITCODE"""
    encoded = base64.b64encode(bootstrap.encode("utf-16le")).decode()
    program = f"import socket,sys\nif socket.gethostname().lower() != {LAPTOPS[host]!r}: sys.exit(42)\n" + command
    args = SSH + [host, "powershell.exe -NoProfile -NonInteractive -EncodedCommand " + encoded]
    with subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as p:
        timer = threading.Timer(timeout, p.kill)
        timer.start()
        try:
            p.stdin.write(base64.b64encode(program.encode()) + b"\n")
            if data:
                p.stdin.write(data)
            p.stdin.flush()
            output = p.stdout.read()
            if p.wait():
                raise subprocess.CalledProcessError(p.returncode, "windows supervisor", output=output)
            return output.decode().strip()
        finally:
            timer.cancel()
            if p.poll() is None:
                p.kill()


WINDOWS_BASE = r"""
import os, json, hashlib, shutil, tempfile, subprocess, threading, time
from pathlib import Path
from argparse import Namespace
sys.path.insert(0, 'C:/offhost/bin')
import runner, win_job
os.environ.pop('ANTHROPIC_API_KEY', None)
def admit():
    args = Namespace(root=Path('C:/offhost'), hold_file=None, min_ram_bytes=2**30, min_disk_bytes=2**30)
    runner.configure(args)
    if args.config_error or runner.held(args):
        sys.exit(43)
    owner = runner.lock_file(args.root/'slots'/'pieces-ab.lock')
    slot = runner.acquire_slot(args.root, 0, slots=args.slots) if owner else None
    if not slot or runner.held(args):
        sys.exit(43)
    return owner, slot

def supervise(argv, limit, payload=b'', trial=False):
    job = win_job.KillOnCloseJob()
    def disconnected():
        os.read(0, 1)
        os._exit(125)
    threading.Thread(target=disconnected, daemon=True).start()
    try:
        proc = subprocess.Popen(argv, creationflags=4, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL if trial else subprocess.STDOUT)
        try:
            job.assign(proc)
            win_job.resume(proc)
            output = proc.communicate(payload, timeout=limit)[0]
        except subprocess.TimeoutExpired:
            sys.exit(124)
        finally:
            job.close()
            if proc.poll() is None:
                proc.kill()
                proc.wait()
        if proc.returncode:
            if not trial:
                sys.stdout.buffer.write(output[-2400:])
            sys.exit(44)
        sys.stdout.buffer.write(output)
    finally:
        job.close()
"""

# Compute the receipt on each host from the actual inputs before publishing.
PREPARATION = r"""
import hashlib,json,pathlib,subprocess
Path = pathlib.Path
def sha(p):
    return hashlib.sha256(p.read_bytes()).hexdigest()
compiler = Path('branch-compile')
refs = json.loads((compiler/'vendor/tools/ci/acad-refs.lock.json').read_bytes())['years']['2025']
hashes = {}
for key in ('accoremgd','acdbmgd','acmgd'):
    ref = refs[key]
    p = Path(refroot)/ref['package']/ref['version']/ref['path']
    hashes[key] = sha(p)
    if hashes[key] != ref['dllSha256']:
        raise SystemExit('reference mismatch')
def sources(folder):
    h = hashlib.sha256()
    for p in sorted(folder.rglob('*'),key=lambda p:p.as_posix()):
        if p.suffix in ('.cs','.csproj','.json') and not {'bin','obj'} & set(p.parts) and p.name!='packages.lock.json':
            h.update(p.relative_to(folder).as_posix().encode()+b'\0'+sha(p).encode())
    return h.hexdigest()
sdk = subprocess.check_output([dotnet,'--version'],text=True).strip()
if sdk != '8.0.428':
    raise SystemExit('SDK mismatch')
print('PREP '+json.dumps(dict(sdk=sdk,rid=rid,branch_pin=json.loads((compiler/'BRANCH-PIN.json').read_bytes())['upstream_commit'],
    reference_sha256=hashes,compiler_sha256=sources(compiler),emulator_sha256=sources(Path('branch-emulate')))),flush=True)
"""

WINDOWS_SETUP = r"""
import zipfile, urllib.request, hashlib, json, os, subprocess, shutil
from pathlib import Path
def run(*cmd):
    subprocess.run(cmd, check=True)
os.environ.update(DOTNET_CLI_TELEMETRY_OPTOUT='1',DOTNET_NOLOGO='1',NUGET_PACKAGES=str(Path.cwd()/'nuget'),
                  DOTNET_CLI_HOME=str(Path.cwd()))
sdkdir = Path.cwd()/'sdk'
if not shutil.which('dotnet') or subprocess.run(['dotnet','--version'],text=True,capture_output=True).stdout.strip() != '8.0.428':
    urllib.request.urlretrieve('https://dotnetcli.blob.core.windows.net/dotnet/Sdk/8.0.428/dotnet-sdk-8.0.428-win-x64.zip','sdk.zip')
    with open('sdk.zip','rb') as stream:
        if hashlib.file_digest(stream,'sha512').hexdigest() != 'cce1dc5cfb2c5b73ddd9d3658f6009deb85be3a58dbec44a6dfe3910bb32b044ad2fc6bb28c77aded70c73270a204d207fe790dcb82ffca6c7b42c1335b51c21':
            raise SystemExit('SDK checksum mismatch')
    with zipfile.ZipFile('sdk.zip') as archive:
        archive.extractall(sdkdir)
    os.environ.update(DOTNET_ROOT=str(sdkdir),PATH=str(sdkdir)+os.pathsep+os.environ['PATH'])
run('npm.cmd','ci','--ignore-scripts','--no-audit','--no-fund','--prefer-offline')
run('npm.cmd','run','build')
project = 'branch-compile/ToolCheckPortable.csproj'
lock = Path('branch-compile/packages.lock.json')
shutil.copyfile(lock,'original.lock')
flags = ['-r','win-x64','-p:NuGetAudit=false']
run('dotnet','restore',project,*flags,'-p:LeafAcadRefSource=nuget','--force-evaluate')
def deps(path,rid):
    d = json.loads(Path(path).read_bytes())['dependencies']
    targets = set(d) - {'net8.0'}
    if ('net8.0/'+rid not in targets or not targets <= {'net8.0/linux-x64','net8.0/'+rid}
            or any(d[k] != {} for k in targets)):
        raise SystemExit('unexpected runtime dependency '+str({k:list(v) for k,v in d.items() if k!='net8.0'}))
    return {k:(v['resolved'],v['contentHash']) for k,v in d['net8.0'].items()}
if deps('original.lock','linux-x64') != deps(lock,'win-x64'):
    raise SystemExit('dependency lock mismatch')
publish = ['-c','Release',*flags,'--self-contained','true']
run('dotnet','publish',project,*publish,'--no-restore','-o','checker','-p:LeafAcadRefSource=nuget')
run('dotnet','publish','branch-emulate/BranchEmulate.csproj',*publish,'-o','emulator')
rid,refroot,dotnet = 'win-x64','nuget','dotnet'
""" + PREPARATION


@contextmanager
def windows_workspace(host, archive):
    folder = remote_windows(host, WINDOWS_BASE + """
locks = admit()
print(tempfile.mkdtemp(prefix='studio-bench-'))
""")
    if not re.fullmatch(r"[A-Za-z]:\\Users\\[\w.-]+\\AppData\\Local\\Temp\\studio-bench-[\w-]+",folder):
        raise RuntimeError("unexpected temporary directory")
    cd = f"os.chdir({folder!r})\n"
    try:
        setup = base64.b64encode(gzip.compress(WINDOWS_SETUP.encode())).decode()
        program = WINDOWS_BASE + cd + f"""
import tarfile,io
locks = admit()
data = sys.stdin.buffer.read({len(archive)})
if hashlib.sha256(data).hexdigest() != '{digest(archive)}':
    sys.exit(45)
with tarfile.open(fileobj=io.BytesIO(data),mode='r:gz') as tar:
    tar.extractall(filter='data')
Path('tmp').mkdir()
supervise([sys.executable,'-IBu','-c',"import gzip,base64;exec(gzip.decompress(base64.b64decode('{setup}')))"], 900)
"""
        try:
            output = remote_windows(host, program, archive, 900)
        except subprocess.CalledProcessError as e:
            print(e.output.decode(errors="replace")[-2400:])
            raise SystemExit(f"laptop preparation failed ({e.returncode})")
        print(output[-1200:],flush=True)
        yield folder, preparation(output)
    finally:
        remote_windows(host, f"import shutil;shutil.rmtree({folder!r})",timeout=180)


def execute_windows(host, folder, row, limit):
    program = WINDOWS_BASE + f"""
os.chdir({folder!r})
locks = admit()
root = Path.cwd()
trial = Path(tempfile.mkdtemp(dir='tmp')).resolve()
os.environ.update(TEMP=str(trial), TMP=str(trial), LEAF_BRANCH_PIECES={'on' if row['pieces'] else 'off'!r},
    LEAF_BRANCH_COMPILE_CHECK='on', LEAF_BRANCH_COMPILE_BIN=str(root/'checker/tool-check-portable.exe'),
    LEAF_BRANCH_COMPILE_REFS=str(root/'nuget'), LEAF_BRANCH_EMULATE_BIN=str(root/'emulator/branch-emulate.exe'),
    GIT_CONFIG_NOSYSTEM='1',GIT_CONFIG_GLOBAL='NUL')
if {row["provider"] in PAID}:
    config = trial/'claude'
    config.mkdir()
    os.environ['CLAUDE_CONFIG_DIR'] = str(config)
    # Windows System32 bash is the WSL launcher. Use Git for Windows.
    bash = Path(shutil.which('git')).parent.parent/'bin'/'bash.exe'
    if bash.is_file():
        os.environ['CLAUDE_CODE_GIT_BASH_PATH'] = str(bash)
key = sys.stdin.buffer.readline()
supervise(['node',{TRIAL_JS!r},{json.dumps(row)!r}], {limit}, key, True)
"""
    key = resolve_key(row["provider"])
    try:
        output = remote_windows(host,program,(key+"\n").encode(),limit+15)
        return readback(output,row,key)
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError) as exc:
        row["failure_class"] = "trial_timeout" if getattr(exc,"returncode",None)==124 else "infrastructure"
        if row["dry_run"]:
            print("stub supervisor failed",type(exc).__name__,getattr(exc,"returncode",None))
        return row


IDENTITY = ("run_id","provider","model_requested","host","git_sha","task_id","task_sha256","task_path","out_dir",
            "request_id","rep","pieces","arm","dry_run")


def readback(output,row,key):
    if key and (key in output or KEYISH.search(output)):
        raise ValueError("credential_delivery")
    result = json.loads(output)
    if any(result.get(k)!=row[k] for k in IDENTITY) or result.get("failure_class")=="not_run":
        raise ValueError("trial readback mismatch")
    if key:
        if KEYISH.search(json.dumps(result)) or result.get("budget") != row["budget"]:
            raise ValueError("credential_delivery")
        if result.get("failure_class") == "task_refused":
            attempts = result.get("model_attempts")
            if type(attempts) is not int or attempts < 0:
                result["usage_incomplete"] = True
            elif attempts == 0:
                # Only the trial's SDK counter can establish that no query was attempted.
                fields = (*PREFLIGHT_FIELDS, "cost_usd", "sdk_cost_usd", "author_turns")
                if result.get("model_observed") or any(result.get(k) not in (None, 0) for k in fields):
                    result["usage_incomplete"] = True
                else:
                    result.update(cost_usd=0, usage_incomplete=False, **dict.fromkeys(PREFLIGHT_FIELDS, 0))
        if type(result.get("cost_usd")) not in (int,float) or not math.isfinite(result["cost_usd"]) or result["cost_usd"]<0:
            result.update(cost_usd=None,usage_incomplete=True)
        if row["provider"] == "openrouter":
            # Ledger = max(floor at the run-start prices, tokens at the requested model's list rate). The SDK figure is
            # Opus-priced for these ids, so it is recorded as sdk_cost_usd and never charged. An incomplete row keeps
            # the largest figure it has (never under-counts) and stops paid cells.
            sdk = result.get("sdk_cost_usd")
            result["sdk_cost_usd"] = sdk if type(sdk) in (int, float) and math.isfinite(sdk) and sdk >= 0 else None
            priced = ledger_cost(result, row["prices"], row["model_requested"])
            if priced is None:
                result["usage_incomplete"] = True
            else:
                result.update(floor_cost_usd=priced[0], list_cost_usd=priced[1])
            if priced is not None and result.get("usage_incomplete") is False:
                result["cost_usd"] = priced[2]
            else:
                figures = [v for v in (result["cost_usd"], *(priced or ())) if v is not None]
                result["cost_usd"] = max(figures) if figures else None
            result.update(credential_source="aws:"+OPENROUTER_SECRET_ID,
                          credential_fingerprint="sha256:"+digest(key.encode())[:12])
        else:
            result.update(credential_source="aws:"+SECRET_ID,credential_fingerprint=f"{len(key)}:****{key[-4:]}")
    return result


def preparation(output):
    return json.loads(next(line[5:] for line in output.splitlines() if line.startswith("PREP ")))


def mini_marker(job):
    """The allocator marker for one job: distinct per job and valid by construction (it must end in at least 10 hex
    characters, mini_alloc_reap.validate_markers)."""
    return "studio-bench-" + hashlib.sha256(job.encode()).hexdigest()[:16]


def mini_argv(command, job, timeout):
    """The local argv for one mini command: the allocator wrapper holds a build lease around the ssh child, which
    forwards the lease ticket so a command naming a storage root resolves it through the guard pinned to that lease.
    Exit 75 queued/unavailable, 76 lease lost."""
    if not RUN_ID.fullmatch(job):
        raise ValueError("job id invalid")
    if "LEAF_WORK" in command or "LEAF_CACHE" in command:
        command = STORAGE + command
    encoded = base64.b64encode(command.encode()).decode()
    return ([sys.executable, str(MINI_ALLOC), "run", "--lane", "studio-bench", "--job", job, "--slots", "build",
             "--marker", mini_marker(job), "--deadline-s", str(int(timeout) + 30),
             "--queue-wait-s", str(MINI_QUEUE_WAIT_S), "--", sys.executable, "-IBc", FORWARD_TICKET]
            + SSH + ["mac-mini", f'bash -c "$(echo {encoded} | base64 -D)"'])


def remote(command, data=None, timeout=120, job="studio-bench"):
    # The wrapper's child inherits this stdin, so a key still travels by pipe only.
    return subprocess.run(mini_argv(command, job, timeout), input=data, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, timeout=timeout + MINI_QUEUE_WAIT_S + 90,
                          check=True).stdout.decode().strip()


def snapshot(tasks):
    # Only tracked harness inputs, the trial script and the selected public task files. Never ship local config
    # and never ship the pieces A/B trial: this bundle runs studioBenchTrial.ts.
    paths = subprocess.check_output(["git", "ls-files", "-z", "src", "scripts", "branch-emulate",
                                     "branch-compile", "package*.json", "tsconfig*.json"], cwd=HARNESS)
    names = (set(paths.decode().strip("\0").split("\0")) | {TRIAL_TS}) - {"scripts/piecesAb.ts", "scripts/piecesAb.fixtures.json"}
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz", compresslevel=2) as tar:
        def add(name, data):
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
        for name in sorted(names):
            if name.lower().endswith((".dll", ".exe")) or not (HARNESS / name).is_file():
                continue
            add(name, (HARNESS / name).read_bytes())
        for tid in sorted(tasks):
            add(f"{TASK_DIR}/{tid}.json", tasks[tid]["bytes"])
    return buf.getvalue()


def unpack_packages(out, run_id, blob):
    """Copy one trial's per-turn package dirs back under <out>/packages/<run_id>/, bounded like the trial output."""
    if not RUN_ID.fullmatch(run_id):
        raise ValueError("run id invalid")
    if not blob:
        return None
    if len(blob) > 2 * MAX_PACKAGE_BYTES:
        raise ValueError("package archive too large")
    with tarfile.open(fileobj=io.BytesIO(blob), mode="r:gz") as tar:
        members = tar.getmembers()
        files = [m for m in members if m.isfile()]
        if (len(members) > 4 * MAX_PACKAGE_FILES or len(files) > MAX_PACKAGE_FILES * 32
                or sum(m.size for m in files) > MAX_PACKAGE_BYTES * 32
                or any(not (m.isfile() or m.isdir()) or not (m.name == run_id or m.name.startswith(run_id + "/turn-"))
                       for m in members)):
            raise ValueError("package archive shape invalid")
        packages = out/"packages"
        packages.mkdir(parents=True, exist_ok=True)
        staging = Path(tempfile.mkdtemp(dir=packages, prefix=".incoming-"))
        tar.extractall(staging, filter="data")
    target = packages/run_id
    if target.exists():
        target.rename(packages/f"{run_id}.previous-{time.time_ns()}")
    (staging/run_id).rename(target)
    staging.rmdir()
    return target


def fetch_packages(out, host, folder, run_id):
    if not RUN_ID.fullmatch(run_id):
        raise ValueError("run id invalid")
    if host in LAPTOPS:
        encoded = remote_windows(host, f"""
import os,io,tarfile,base64
os.chdir({folder!r})
p = os.path.join({OUT_DIR!r}, {run_id!r})
buf = io.BytesIO()
if os.path.isdir(p):
    with tarfile.open(fileobj=buf, mode='w:gz') as tar:
        tar.add(p, arcname={run_id!r})
sys.stdout.write(base64.b64encode(buf.getvalue()).decode())
""", timeout=180)
    else:
        encoded = remote(f"cd {folder} && if [ -d {OUT_DIR}/{run_id} ]; then COPYFILE_DISABLE=1 tar czf - -C {OUT_DIR} {run_id} | base64; fi",
                         timeout=180, job=run_id)
    return unpack_packages(out, run_id, base64.b64decode(encoded) if encoded else b"")


def median(values):
    return round(statistics.median(values), 3) if values else "n/a"


def rate(rows, key):
    n = sum(bool(r.get(key)) for r in rows)
    return f"{n}/{len(rows)}" + (f" ({100*n/len(rows):.1f}%)" if rows else "")


def report(out, rows):
    lines = ["| Model | Arm | N | Median build ms | Median retries | Accepted | Turns run | Turns unsupported |",
             "|---|---|---:|---:|---:|---:|---:|---:|"]
    details = []
    for model in dict.fromkeys(r["provider"] for r in rows):
        group = [r for r in rows if r["provider"] == model]
        eligible = [r for r in group if r["failure_class"] not in ("infrastructure", "not_run", "budget_exhausted",
                                                                    "task_refused", "unsupported_host")]
        for arm in ARMS:
            cell = [r for r in eligible if r["arm"] == arm]
            retries = [r["compile_retries"] for r in cell]
            builds = [r["build_ms"] for r in cell if r["build_ms"] is not None]
            lines.append(f"| {model} | {arm} | {len(cell)} | {median(builds)} | {median(retries)} | "
                         f"{rate(cell,'accepted')} | {sum(r.get('turns_run') or 0 for r in cell)} | "
                         f"{sum(r.get('turns_unsupported') or 0 for r in cell)} |")
        for key in ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens", "cost_usd"):
            for arm in ARMS:
                values = [r[key] for r in eligible if r["arm"] == arm and r.get(key) is not None]
                if values:
                    details.append(f"* {model} {arm} total {key} was {sum(values):.6g} over {len(values)} trials.")
        asked = [r for r in eligible if r.get("trial_path") == "converse"]
        if asked:
            # No-edit questions: the answer is scored elsewhere; any proposal, apply, publish, network call or staged
            # change set is a recorded violation of the no-edit task.
            counts = ", ".join(f"{sum(r.get(k) or 0 for r in asked)} {k}" for k in NO_EDIT_COUNTS)
            details.append(f"* {model} answered {sum(bool(r.get('answered')) for r in asked)}/{len(asked)} no-edit trials, "
                           f"{sum(bool(r.get('no_edit_clean')) for r in asked)} with no edit attempt ({counts}).")
        details.append(f"* {model} excluded {sum(r['failure_class']=='infrastructure' for r in group)} infrastructure "
                       f"failures, {sum(r['failure_class']=='task_refused' for r in group)} refused tasks, "
                       f"{sum(r['failure_class']=='unsupported_host' for r in group)} unsupported-host tasks and "
                       f"{sum(r['failure_class']=='not_run' for r in group)} unexecuted cells.")
    intro = "Stub verification only. No model comparison. " if rows and rows[0]["dry_run"] else ""
    summary = intro + "\n".join(lines+[""]+details)
    summary += "\n\nTrial half only: packages are recorded per turn and not scored here.\n"
    (out/"summary.md").write_text(summary, encoding="utf8")
    table = ["", "| Trial | Task | Arm | Build ms | Retries | Accepted | Turns run | Reason |", "|---|---|---|---:|---:|---|---:|---|"]
    for r in rows:
        reason = r.get("failure_reason") or r.get("refusal") or r.get("failure_rule") or r["failure_class"] or ""
        table.append(f"| {r['run_id']} | {r['task_id']} | {r['arm']} | {r['build_ms']} | {r['compile_retries']} | "
                     f"{r['accepted']} | {r.get('turns_run')} | {reason} |")
    (out/"README.md").write_text(summary+"\n".join(table)+"\n", encoding="utf8")


def cells(args, manifest):
    # Tasks x arms x reps, counterbalanced exactly as pieces_ab.py: the arm order flips with task number and rep.
    for provider in args.models:
        for rep in range(1, args.reps+1):
            for name in args.tasks:
                order = ["baseline","assisted"] if (int(name[1:])+rep)%2 == 0 else ["assisted","baseline"]
                for arm in order:
                    if arm not in args.arms:
                        continue
                    yield dict(schema=SCHEMA, run_id=f"{name}-{provider}-{arm}-r{rep:02d}",
                               request_id=name, task_id=name, rep=rep, provider=provider,
                               model_requested=manifest["models"][provider],
                               pieces=ARMS[arm], arm=arm, host=args.host, git_sha=manifest["git_sha"],
                               task_path=f"{TASK_DIR}/{name}.json", task_sha256=manifest["task_sha256"][name],
                               out_dir=OUT_DIR, dry_run=args.dry_run,
                               author_timeout=args.author_timeout_sec, events=[], refusals=[],
                               compile_history=[], compile_decisions=[], submit_attempts=0, compile_attempts=0,
                               compile_retries=0, source_decoded=0, accepted=False,
                               author_turns=0, usage_incomplete=provider!="stub", cost_usd=0 if provider=="stub" else None,
                               turns_run=0,
                               **dict.fromkeys(("model_observed prompt_sha256 package_sha256 build_ms "
                                                "total_ms net48_decision decision failure_class failure_rule "
                                                "pieces_injected pieces_prompt pieces_used input_tokens "
                                                "output_tokens cache_read_tokens cache_write_tokens").split()),
                               **dict.fromkeys(("trial_path", "answered", "no_edit_clean") + NO_EDIT_COUNTS))


def cli():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", choices=["mac-mini","zachs-laptop","kevs-laptop"], default="mac-mini")
    parser.add_argument("--models", default="stub")
    parser.add_argument("--set-dir", type=Path)
    parser.add_argument("--tasks", default="all")
    parser.add_argument("--arms", default="baseline,assisted")
    parser.add_argument("--out", required=True, type=Path)
    for name in ("resume","dry-run","restore-mini-llm","summarize-only"):
        parser.add_argument("--"+name, action="store_true")
    for name, default in [("reps",1),("author-timeout-sec",900),("trial-timeout-sec",990),("total-timeout-sec",43200)]:
        parser.add_argument("--"+name, type=int, default=default)
    parser.add_argument("--claude-budget-usd", type=float, default=50,
                        help="one cumulative cap over every paid (claude, openrouter) cell of the run, at most 50 USD")
    parser.add_argument("--openrouter-model", default=OPENROUTER_MODELS[0], choices=OPENROUTER_MODELS)
    a = parser.parse_args()
    a.model_ids = dict(MODELS, openrouter=check_openrouter_model(a.openrouter_model))
    a.out = a.out.resolve()
    if a.out.is_relative_to(ROOT):
        parser.error("results must be outside the repository")
    if a.summarize_only:
        return a
    if a.set_dir is None:
        parser.error("--set-dir is required")
    a.set_dir = a.set_dir.resolve()
    a.task_set = load_set(a.set_dir)
    ids = sorted(a.task_set)
    a.tasks = ids if a.tasks == "all" else a.tasks.split(",")
    a.models = a.models.split(",")
    a.arms = a.arms.split(",")
    for values, allowed in [(a.tasks,ids),(a.models,MODELS),(a.arms,list(ARMS))]:
        if not set(values).issubset(allowed) or len(set(values)) != len(values):
            parser.error("unknown or duplicate trial selection")
    if min(a.reps,a.author_timeout_sec,a.trial_timeout_sec,a.total_timeout_sec) < 1:
        parser.error("limits must be positive")
    if a.author_timeout_sec > 900 or a.trial_timeout_sec > 990 or a.total_timeout_sec > 43200:
        parser.error("timeouts are capped at 900/990/43200 seconds")
    if a.dry_run:
        if a.models != ["stub"] or a.reps != 1 or set(a.arms) != set(ARMS):
            parser.error("dry run requires stub baseline,assisted K=1")
    elif "stub" in a.models or ("qwen4" in a.models and not a.restore_mini_llm):
        parser.error("stub requires --dry-run and Qwen requires --restore-mini-llm")
    if a.host != "mac-mini" and (a.restore_mini_llm or (not a.dry_run and not set(a.models) <= PAID)):
        parser.error("laptop hosts run only the claude and openrouter models and never restore the mini LLM")
    if PAID & set(a.models) and not 0 < a.claude_budget_usd <= 50:
        parser.error("supply the authorized Claude budget up to 50 USD")
    a.models.sort(key=list(MODELS).index)
    a.tasks.sort()
    return a


def save(path, rows):
    tmp = path.with_suffix(".partial")
    with tmp.open("w",encoding="utf8") as stream:
        for row in rows:
            stream.write(json.dumps(row,allow_nan=False)+"\n")
        stream.flush()
        os.fsync(stream.fileno())
    tmp.replace(path)


def verify(out, rows, tasks):
    if len(rows) != 2*len(tasks) or {r["arm"] for r in rows} != set(ARMS):
        raise SystemExit("missing stub arm")
    for r in rows:
        host = tasks[r["task_id"]]["host"]
        ok = (r["provider"]=="stub" and r["dry_run"] is True and r["cost_usd"]==0 and r["pieces"]==ARMS[r["arm"]])
        turns = tasks[r["task_id"]]["turns"]
        ran = min(turns, MAX_TRIAL_TURNS)
        if tasks[r["task_id"]].get("kind") == "no_edit":
            # Any host: the stub answers each turn through the conversation path and must attempt no edit at all.
            ok = ok and (r.get("trial_path")=="converse" and r["decision"]=="answer" and r["turns_run"]==ran
                         and r.get("no_edit_clean") is True and all(r.get(k)==0 for k in NO_EDIT_COUNTS)
                         and (r.get("turns_unsupported") or 0)==turns-ran
                         and all((out/"packages"/r["run_id"]/f"turn-{n}"/"answer.txt").is_file() for n in range(1, ran+1)))
        elif host == "autocad" and tasks[r["task_id"]].get("stale_base") and not tasks[r["task_id"]].get("stale_on_read"):
            # A stale-base outcome is recorded for the scorer, never asserted here: only the injection must have run.
            ok = ok and (bool(r.get("stale_base_injected_at")) and (r.get("turns_run") or 0) >= 1
                         and r["failure_class"] not in ("infrastructure", "task_refused"))
        elif host == "autocad":
            if tasks[r["task_id"]].get("stale_on_read"):
                # The stub submits directly without a repository read. Never simulate a read at proposal time.
                ok = ok and (r.get("stale_base_after") == "after_first_read" and r.get("stale_base_commit") is None
                             and r.get("stale_base_injected_at") is None
                             and r.get("stale_base_outcome") == {"status": "not_injected", "reason": "no_matching_read"})
            ok = ok and (r["decision"]=="accept" and r["turns_run"]==ran and bool(r["package_sha256"])
                         and (r.get("turns_unsupported") or 0)==turns-ran
                         and all((out/"packages"/r["run_id"]/f"turn-{n}").is_dir() for n in range(1, ran+1)))
        else:
            ok = ok and r["failure_class"]=="unsupported_host" and r["turns_run"]==0
        if not ok:
            raise SystemExit("stub receipt failed for "+r["run_id"])
    print(f"PASS records={len(rows)} real_model_calls=0 published=0 lifecycle_changes=0 oracle_reads=0")

# The SSH session owns the process group. End the group on disconnect or timeout.
SUPERVISOR = """
import os, signal, subprocess, sys
def stop(*args):
    raise SystemExit(124)
signal.signal(signal.SIGHUP, stop)
signal.signal(signal.SIGTERM, stop)
p = subprocess.Popen(['node','""" + TRIAL_JS + """',sys.argv[2]], start_new_session=True, stdin=subprocess.PIPE)
p.stdin.write(sys.stdin.buffer.read())
p.stdin.close()
try:
    sys.exit(p.wait(timeout=float(sys.argv[1])))
except subprocess.TimeoutExpired:
    sys.exit(124)
finally:
    if p.poll() is None:
        os.killpg(p.pid, signal.SIGKILL)
        p.wait()
"""


def trial_command(folder, row, limit):
    """The mini trial command. Storage roots resolve through the guard; a paid provider gets a private CLI config."""
    if not WORK_DIR.fullmatch(folder) or ".." in folder.split("/") or not RUN_ID.fullmatch(row["run_id"]):
        raise ValueError("unsafe trial command")
    arm = "on" if row["pieces"] else "off"
    config = f"{folder}/tmp/claude-{row['run_id']}"
    return (f"cd {folder} && " + (f"mkdir -p {config} && export CLAUDE_CONFIG_DIR={config} && "
                                  if row["provider"] in PAID else "")
            + f"export LEAF_BRANCH_PIECES={arm} LEAF_BRANCH_COMPILE_CHECK=on "
            f"LEAF_BRANCH_COMPILE_BIN={folder}/checker/tool-check-portable "
            f"LEAF_BRANCH_COMPILE_REFS={CACHE}/branch-compile-1211/refs "
            f"LEAF_BRANCH_EMULATE_BIN={folder}/emulator/branch-emulate "
            f"TMPDIR={folder}/tmp PIECES_MINI_KEY_FILE={CACHE}/llm-tools/serve.key && "
            "exec python3 -c "+shlex.quote(SUPERVISOR)+" "+str(limit)+" "+shlex.quote(json.dumps(row)))


def execute(folder, row, limit):
    command = trial_command(folder, row, limit)
    key = resolve_key(row["provider"])
    try:
        return readback(remote(command, data=key.encode(), timeout=limit+15, job=row["run_id"]),row,key)
    except (subprocess.SubprocessError, ValueError, KeyError, TypeError) as exc:
        code = getattr(exc,"returncode",None)
        timeout = isinstance(exc,subprocess.TimeoutExpired) or code==124
        row["failure_class"] = "trial_timeout" if timeout else "infrastructure"
        if code in (75, 76):
            row["failure_reason"] = "mini_unavailable" if code == 75 else "mini_lease_lost"
        return row


MKTEMP = 'mktemp -d "${LEAF_WORK:?}/studio-bench.XXXXXXXX"'


def setup_script(folder):
    return f"""set -eu
cd {folder}
mkdir tmp
export DOTNET_CLI_TELEMETRY_OPTOUT=1 DOTNET_NOLOGO=1
export DOTNET_ROOT={CACHE}/dotnet-sdk-8.0.428
export NUGET_PACKAGES={CACHE}/branch-compile-1211/nuget
"$DOTNET_ROOT/dotnet" publish branch-compile/ToolCheckPortable.csproj -c Release -r osx-arm64 --self-contained true -o checker -p:LeafAcadRefSource=nuget -p:NuGetAudit=false
python3 - <<'PY'
import os
rid,refroot,dotnet='osx-arm64',os.environ['LEAF_CACHE']+'/branch-compile-1211/refs',os.environ['DOTNET_ROOT']+'/dotnet'
{PREPARATION}
PY
npm ci --ignore-scripts --no-audit --no-fund --prefer-offline
npm run build
"$DOTNET_ROOT/dotnet" publish branch-emulate/BranchEmulate.csproj -c Release -r osx-arm64 --self-contained true -o emulator -p:NuGetAudit=false
"""


@contextmanager
def workspace(archive):
    folder = remote(MKTEMP)
    if not WORK_DIR.fullmatch(folder) or ".." in folder.split("/"):
        raise RuntimeError("unexpected temporary directory")
    try:
        remote(f"cd {folder} && tar xzf -",archive)
        setup = setup_script(folder)
        try:
            output = remote("exec 2>&1\n"+setup,timeout=900)
            print(output,flush=True)
        except subprocess.CalledProcessError as e:
            print(e.stdout.decode()[-3000:])
            raise SystemExit("mini setup failed")
        yield folder, preparation(output)
    finally:
        remote("python3 -c "+shlex.quote(f"import shutil; shutil.rmtree({folder!r})"))


@contextmanager
def model_lifecycle(provider):
    if provider != "qwen4":
        yield
        return
    def state():
        return remote("~/bin/mini-llm status")
    def owner():
        return remote("shasum -a 256 ~/leaf-ci/etc/ci-research.json && "
                      "cat ~/.mini-mode/mini-llm-qwen4.pid && lsof -nP -tiTCP:8080 -sTCP:LISTEN")
    before = state()
    if "llm: ON" in before:
        yield
        return
    if "llm: OFF" not in before or any("none" not in line for line in before.splitlines()
                                      if line.startswith("reservation ")) or "leaf-ci: Running" not in before:
        raise RuntimeError("unknown mini state")
    identity = None
    try:
        remote("~/bin/mini-llm on",timeout=900)
        identity = owner()
        if "llm: ON" not in state():
            raise RuntimeError("mini failed to start")
        yield
    finally:
        if identity and owner() != identity:
            raise RuntimeError("mini lifecycle ownership changed, left running")
        if identity:
            remote("~/bin/mini-llm off",timeout=300)
            after = state()
            if "llm: OFF" not in after or "leaf-ci: Running" not in after or any(
                    "none" not in line for line in after.splitlines() if line.startswith("reservation ")):
                raise RuntimeError("mini restoration incomplete")


@contextmanager
def writer(path):
    with path.open("a+b") as lock:
        lock.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(lock.fileno(),msvcrt.LK_NBLCK,1)
        else:
            import fcntl
            fcntl.flock(lock,fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def main():
    a = cli()
    a.out.mkdir(parents=True,exist_ok=True)
    with ExitStack() as locks:
        locks.enter_context(writer(a.out/".writer.lock"))
        if not a.summarize_only and PAID & set(a.models):
            # Shared with pieces_ab.py on purpose: at most one paid Claude benchmark runs on this controller.
            locks.enter_context(writer(Path.home()/".pieces-ab-claude.lock"))
        dispatch(a)


def check_resume(rows, manifest, previous, expected):
    """Refuse a resume whose ledger, manifest or cells differ from this invocation (git sha, task set, selection)."""
    if len({r["run_id"] for r in rows}) != len(rows) or any(
            r["git_sha"] != manifest["git_sha"] or r["task_sha256"] != manifest["task_sha256"].get(r["task_id"])
            or r["provider"] not in manifest["models"]
            or r["model_requested"] != manifest["models"][r["provider"]] for r in rows):
        raise SystemExit("inconsistent resume records")
    if (any(previous.get(k)!=v for k,v in manifest.items()) or set(expected)!={r["run_id"] for r in rows}
            or any(any(r[k]!=expected[r["run_id"]][k] for k in ("host","provider","task_id","task_path","pieces","arm",
                                                                 "rep","dry_run"))
                   for r in rows)):
        raise SystemExit("resume mismatch")


def build_manifest(a, archive):
    tasks = {k: a.task_set[k] for k in a.tasks}
    config = {k: (str(v) if isinstance(v, Path) else v) for k, v in vars(a).items()
              if k not in ("out", "resume", "task_set")}
    return dict(schema=SCHEMA, host=a.host, git_sha=subprocess.check_output(["git","rev-parse","HEAD"],cwd=ROOT,text=True).strip(),
                set_sha256=set_digest(tasks), task_sha256={k: v["sha256"] for k, v in tasks.items()},
                source_sha256=digest(gzip.decompress(archive)),
                launcher_sha256=digest(Path(__file__).read_bytes()), models={k:a.model_ids[k] for k in a.models},
                config=config)


def dispatch(a):
    out = a.out
    log = out/"runs.jsonl"
    manifest_path = out/"manifest.json"
    rows = [json.loads(s) for s in log.read_text(encoding="utf8").splitlines()] if log.exists() else []
    if a.summarize_only:
        if not rows:
            raise SystemExit("no results")
        report(out,rows)
        return
    archive = snapshot({k: a.task_set[k] for k in a.tasks})
    manifest = build_manifest(a, archive)
    if a.resume:
        check_resume(rows, manifest, json.loads(manifest_path.read_text()), {r["run_id"]:r for r in cells(a,manifest)})
    else:
        if a.dry_run and manifest_path.exists() and log.exists() and rows and all(r.get("dry_run") for r in rows):
            previous = out/"evidence"/("previous-" + str(time.time_ns()))
            previous.mkdir(parents=True)
            for name in ("manifest.json","runs.jsonl","summary.md","README.md","packages"):
                if (out/name).exists():
                    (out/name).rename(previous/name)
            print("Preserved",previous,flush=True)
            rows = []
        if manifest_path.exists() or log.exists():
            raise SystemExit("existing results require --resume or a fresh directory")
    (out/"evidence").mkdir(parents=True,exist_ok=True)
    if not manifest_path.exists():
        manifest_path.write_text(json.dumps(manifest,indent=2))

    # Keep the entire ledger for reporting and cumulative spend, but dispatch only selected cells.
    by_id = {r["run_id"]:r for r in rows}
    pending = []
    for row in cells(a,manifest):
        old = by_id.get(row["run_id"])
        if old and old["failure_class"] != "not_run":
            continue
        row["failure_class"] = "not_run"
        by_id[row["run_id"]] = row
        pending.append(row)
    rows = list(by_id.values())
    save(log,rows)
    deadline = time.monotonic()+a.total_timeout_sec
    prices = ratio = None
    if any(r["provider"] == "openrouter" for r in pending):
        # Fetched once at run start; no prices, no paid OpenRouter cell (fail closed).
        prices = openrouter_prices(manifest["models"]["openrouter"])
        ratio = meter_ratio(manifest["models"]["openrouter"], prices)
        manifest["openrouter_prices"] = dict(prices, meter_ratio=ratio)
        manifest_path.write_text(json.dumps(manifest,indent=2))
    if pending:
        laptop = a.host in LAPTOPS
        # Every mini command takes its own allocator lease (mini_argv), so the private workspace and Qwen state
        # span leases exactly as before; a lost lease surfaces as exit 76 and stops the run.
        with ExitStack() as resources:
            folder = None
            for model in a.models:
                starting = True
                for row in pending:
                    if row["provider"] != model:
                        continue
                    if model in PAID:
                        # One cumulative cap over every paid cell of the run, whichever paid provider ran it.
                        if paid_stop(rows):
                            break
                        attempts = [r for r in rows if r["provider"] in PAID and r["failure_class"]!="not_run"]
                        row["budget"] = a.claude_budget_usd-math.fsum(r["cost_usd"] for r in attempts)
                        if row["budget"]<=0:
                            break
                    if model == "openrouter":
                        # The trial's meter prices at list; remaining / R keeps the floor ledger under the cap.
                        row.update(prices=prices, meter_ratio=ratio, meter_budget=row["budget"]/ratio)
                    if deadline-time.monotonic() < 1:
                        break
                    if folder is None:
                        setup = windows_workspace(a.host,archive) if laptop else workspace(archive)
                        folder, receipt = resources.enter_context(setup)
                        manifest["preparation"] = receipt
                        manifest_path.write_text(json.dumps(manifest,indent=2))
                    if starting and time.monotonic() < deadline:
                        resources.enter_context(model_lifecycle(model))
                        starting = False
                    limit = min(deadline-time.monotonic(),a.trial_timeout_sec)
                    if limit < 1:
                        break
                    # A lost controller must not rerun an in-flight paid cell with unknown cost.
                    save(log,[dict(r,failure_class="infrastructure",failure_reason="interrupted")
                              if r is row else r for r in rows])
                    row["failure_class"]=None
                    result = (execute_windows(a.host,folder,row,limit) if laptop else execute(folder,row,limit))
                    row.update(result)
                    try:
                        copied = fetch_packages(out, a.host, folder, row["run_id"])
                        row["packages_copied"] = str(copied.relative_to(out)) if copied else None
                    except (OSError, subprocess.SubprocessError, ValueError, tarfile.TarError) as exc:
                        row["packages_copied"] = None
                        row["package_copy_error"] = type(exc).__name__
                    save(log,rows)
                    (out/"evidence"/(row["run_id"]+".json")).write_text(json.dumps(row,indent=2))
                    print(json.dumps(row),flush=True)
                    if not laptop and row.get("failure_reason") == "mini_lease_lost":
                        raise RuntimeError("mini lease lost")
                    if result.get("provider_mismatch") or result.get("failure_class") in ("budget_exhausted","rate_limited"):
                        break
    report(out,rows)
    if a.dry_run:
        verify(out, rows, {k: a.task_set[k] for k in a.tasks})
    elif PAID & set(a.models) and any(r["provider"] in PAID and (
            r["usage_incomplete"] or r.get("provider_mismatch") or r["failure_class"] in
            ("rate_limited","budget_exhausted","infrastructure","not_run")) for r in rows):
        raise SystemExit("Claude measurement incomplete")


PREFLIGHT_FIELDS = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens")


def preflight_command(folder, payload):
    """The mini preflight command: the trial's --preflight-openrouter in a private CLI config; the key is on stdin."""
    if not WORK_DIR.fullmatch(folder) or ".." in folder.split("/"):
        raise ValueError("unsafe preflight command")
    return (f"cd {folder} && mkdir -p tmp/claude && export CLAUDE_CONFIG_DIR={folder}/tmp/claude TMPDIR={folder}/tmp && "
            f"exec node {TRIAL_JS} --preflight-openrouter {shlex.quote(payload)}")


def preflight_on_mini(payload, key):
    """A light mini workspace (harness snapshot, npm ci and build, no dotnet) under allocator leases, then the trial's
    SDK preflight with the key on stdin. Returns the trial's stdout, also when it exits non-zero."""
    archive = snapshot({})
    job = f"studio-bench-preflight-{time.time_ns()}"
    folder = remote(MKTEMP, job=job)
    if not WORK_DIR.fullmatch(folder) or ".." in folder.split("/"):
        raise RuntimeError("unexpected temporary directory")
    try:
        remote(f"cd {folder} && tar xzf -", archive, job=job)
        try:
            remote(f"exec 2>&1\nset -eu\ncd {folder}\nnpm ci --ignore-scripts --no-audit --no-fund --prefer-offline\n"
                   "npm run build", timeout=900, job=job)
        except subprocess.CalledProcessError as e:
            print((e.stdout or b"").decode(errors="replace")[-1500:])
            raise RuntimeError("preflight setup failed")
        try:
            return remote(preflight_command(folder, payload), data=key.encode(), timeout=300, job=job)
        except subprocess.CalledProcessError as e:
            return (e.stdout or b"").decode(errors="replace").strip()
    finally:
        remote("python3 -c "+shlex.quote(f"import shutil; shutil.rmtree({folder!r})"), job=job)


def preflight_openrouter(run=None, key_source=None, fetch=None):
    """--preflight-openrouter: one minimal turn per allowlisted model through the trial's Claude Agent SDK path (bearer
    auth to OPENROUTER_ENDPOINT, no tools, a one-word answer), run on the mini. Checks the reported model id equals the
    requested id, all four usage fields are present and cost = max(floor, list) (ledger_cost). Prints one ok/fail line per model
    (model, cost_usd, usage fields present) and the total, which must stay under PREFLIGHT_CEILING_USD. Never the key."""
    try:
        listing = (fetch or fetch_openrouter_models)()
    except Exception:
        raise SystemExit("openrouter_prices_unavailable")
    prices = {m: openrouter_prices(m, lambda: listing) for m in OPENROUTER_MODELS}
    key = (key_source or resolve_openrouter_key)()
    payload = json.dumps(dict(models=list(OPENROUTER_MODELS), prices=prices, ceiling_usd=PREFLIGHT_CEILING_USD))
    try:
        output = (run or preflight_on_mini)(payload, key)
    except (OSError, ValueError, subprocess.SubprocessError, RuntimeError) as exc:
        print("fail transport", type(exc).__name__, getattr(exc, "returncode", "") or "")
        return 1
    if key in output or KEYISH.search(output):
        print("fail credential_delivery")
        return 1
    seen = {}
    for line in output.splitlines():
        try:
            r = json.loads(line[10:]) if line.startswith("PREFLIGHT ") else None
        except ValueError:
            r = None
        if isinstance(r, dict) and r.get("model") in OPENROUTER_MODELS:
            seen.setdefault(r["model"], r)
    total, passed = 0.0, True
    for model in OPENROUTER_MODELS:
        r = seen.get(model, {})
        usage = r.get("usage") if isinstance(r.get("usage"), dict) else {}
        present = [k for k in PREFLIGHT_FIELDS if type(usage.get(k)) in (int, float) and math.isfinite(usage[k]) and usage[k] >= 0]
        priced, reported = ledger_cost(usage, prices[model], model), r.get("cost_usd")
        cost = None if priced is None else priced[2]
        ok = (r.get("ok") is True and r.get("model_observed") == model and len(present) == 4 and cost is not None
              and type(reported) in (int, float) and abs(reported - cost) <= 1e-9)
        total += cost if cost is not None else PREFLIGHT_CEILING_USD
        passed = passed and ok
        observed = KEYISH.sub("sk-***", str(r.get("model_observed")))[:120]
        error = "" if ok else " error=" + KEYISH.sub("sk-***", str(r.get("error") or "missing or inconsistent"))[:160]
        print("ok" if ok else "fail", "model=" + model, "reported=" + observed,
              "cost_usd=" + ("unknown" if cost is None else f"{cost:.6f}"), "usage_fields=" + (",".join(present) or "none")
              + error)
    under = total < PREFLIGHT_CEILING_USD
    print("ok" if under else "fail", f"total_cost_usd={total:.6f}", f"ceiling_usd={PREFLIGHT_CEILING_USD}")
    return 0 if passed and under else 1



def self_test():
    """Pure Python, no network: cells and counterbalancing, oracle refusal, task hash stamping, resume refusal."""
    results = []

    def refuses(name, fn, pattern):
        try:
            fn()
            results.append((name, False))
        except SystemExit as exc:
            results.append((name, bool(re.search(pattern, str(exc.code)))))

    def task(tid, host="autocad", turns=1):
        return json.dumps(dict(schema=TASK_SCHEMA, id=tid, size="S", kind="create", host=host, probe=None,
                               starting_package=None, drawing_seed={}, context_packet={},
                               permissions=dict(capabilities=["drawing.read"], network=False, host_writes="preview_only"),
                               output_allowance=dict(max_output_tokens=8192, max_attempts=3, wall_cap_s=300),
                               turns=[dict(text=f"turn {i}", confirm=None, between_turns=None) for i in range(turns)]),
                          indent=1).encode()

    with tempfile.TemporaryDirectory(prefix="studio-bench-selftest-") as scratch:
        scratch = Path(scratch)
        good = scratch/"set"
        (good/"S01").mkdir(parents=True)
        (good/"S01"/"task.json").write_bytes(task("S01"))
        (good/"S02.json").write_bytes(task("S02", turns=2))
        tasks = load_set(good)
        results.append(("set loads", sorted(tasks) == ["S01", "S02"] and tasks["S02"]["turns"] == 2))

        bad = scratch/"bad"
        (bad/"oracles").mkdir(parents=True)
        (bad/"S01.json").write_bytes(task("S01"))
        refuses("oracles dir refused", lambda: load_set(bad), "oracle")
        checks = scratch/"checks"
        checks.mkdir()
        (checks/"S01.json").write_bytes(task("S01"))
        (checks/"checks.json").write_bytes(b"{}")
        refuses("checks.json refused", lambda: load_set(checks), "oracle")
        refuses("oracle-named set dir refused", lambda: load_set(bad/"oracles"), "oracle")
        dup = scratch/"dup"
        dup.mkdir()
        (dup/"a.json").write_bytes(task("S01"))
        (dup/"b.json").write_bytes(task("S01"))
        refuses("duplicate id refused", lambda: load_set(dup), "duplicate")

        args = argparse.Namespace(models=["stub"], reps=2, tasks=["S01", "S02"], arms=list(ARMS), host="mac-mini",
                                  dry_run=True, author_timeout_sec=900)
        manifest = dict(git_sha="a"*40, task_sha256={k: v["sha256"] for k, v in tasks.items()},
                        models={"stub": "stub"}, set_sha256=set_digest(tasks))
        rows = list(cells(args, manifest))
        orders = {}
        for r in rows:
            orders.setdefault((r["task_id"], r["rep"]), []).append(r["arm"])
        results.append(("cells are tasks x arms x reps", len(rows) == 8 and len({r["run_id"] for r in rows}) == 8))
        results.append(("counterbalanced", orders == {("S01",1): ["baseline","assisted"], ("S01",2): ["assisted","baseline"],
                                                      ("S02",1): ["assisted","baseline"], ("S02",2): ["baseline","assisted"]}
                        and all(r["pieces"] == ARMS[r["arm"]] for r in rows)))
        results.append(("task hash stamped", all(
            r["task_sha256"] == digest((good/"S01"/"task.json").read_bytes() if r["task_id"] == "S01"
                                       else (good/"S02.json").read_bytes())
            and r["task_path"] == f"{TASK_DIR}/{r['task_id']}.json" and r["out_dir"] == OUT_DIR for r in rows)))

        expected = {r["run_id"]: r for r in rows}
        try:
            check_resume(rows, manifest, dict(manifest), expected)
            results.append(("resume accepts same sha", True))
        except SystemExit:
            results.append(("resume accepts same sha", False))
        moved = dict(manifest, git_sha="b"*40)
        refuses("resume refuses changed git sha", lambda: check_resume(rows, moved, dict(manifest),
                                                                     {r["run_id"]: r for r in cells(args, moved)}),
                "inconsistent resume records")
        refuses("resume refuses changed manifest", lambda: check_resume(
            [dict(r, git_sha="b"*40) for r in rows], moved, dict(manifest), expected), "resume mismatch")

        out = scratch/"out"
        out.mkdir()
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tar:
            for name, data in (("S01-stub-baseline-r01/turn-1/tool.json", b"{}"), ("S01-stub-baseline-r01/turn-1/main.csx", b"x")):
                info = tarfile.TarInfo(name)
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
        copied = unpack_packages(out, "S01-stub-baseline-r01", buf.getvalue())
        results.append(("packages copied back", copied is not None and (copied/"turn-1"/"main.csx").read_bytes() == b"x"))

        # No-edit tasks: any host, an answer per turn and zero edit attempts, or the dry run fails.
        (good/"Q01.json").write_bytes(task("Q01", host="revit").replace(b'"kind": "create"', b'"kind": "no_edit"'))
        asked = load_set(good)
        results.append(("no-edit kind recorded", asked["Q01"]["kind"] == "no_edit" and asked["S01"]["kind"] == "create"))
        only = {"Q01": asked["Q01"]}
        qargs = argparse.Namespace(models=["stub"], reps=1, tasks=["Q01"], arms=list(ARMS), host="mac-mini",
                                   dry_run=True, author_timeout_sec=900)
        qrows = list(cells(qargs, dict(manifest, task_sha256={"Q01": asked["Q01"]["sha256"]})))
        for r in qrows:
            (out/"packages"/r["run_id"]/"turn-1").mkdir(parents=True)
            (out/"packages"/r["run_id"]/"turn-1"/"answer.txt").write_text("Stub answer.", encoding="utf8")
            r.update(trial_path="converse", decision="answer", answered=True, turns_run=1, cost_usd=0, no_edit_clean=True,
                     **dict.fromkeys(NO_EDIT_COUNTS, 0))
        try:
            verify(out, qrows, only)
            results.append(("no-edit stub rows verify", True))
        except SystemExit:
            results.append(("no-edit stub rows verify", False))
        qrows[0].update(proposal_calls=1, no_edit_clean=False)
        refuses("no-edit proposal fails the dry run", lambda: verify(out, qrows, only), "stub receipt failed")
        report(out, qrows)
        results.append(("no-edit summary line", "answered 2/2 no-edit trials, 1 with no edit attempt (1 proposal_calls"
                        in (out/"summary.md").read_text(encoding="utf8")))

    # OpenRouter provider (operator 12-14): model allowlist, key shape, fail-closed prices, the cost max() rule.
    refuses("openrouter model allowlist refuses others", lambda: check_openrouter_model("anthropic/claude-opus-5.5"),
            "not allowed")
    results.append(("openrouter models allowed", all(check_openrouter_model(m) == m for m in OPENROUTER_MODELS)))
    key = "sk-or-v1-" + "a1" * 32
    results.append(("openrouter key shape refusal", openrouter_key_ok(key) and not any(openrouter_key_ok(k) for k in (
        "sk-ant-api03-" + "a" * 40, "sk-or-v1-short", key + " ", "sk-or-v1-" + "a" * 192, "sk-or-v1-" + "a;" * 20, "", None))))
    listing = json.dumps({"data": [
        {"id": OPENROUTER_MODELS[0], "pricing": {"prompt": "0.000002", "completion": "0.00001"}},
        {"id": OPENROUTER_MODELS[1], "pricing": {"prompt": "0.000001", "completion": "0.000005"}}]}).encode()
    prices = openrouter_prices(OPENROUTER_MODELS[0], lambda: listing)
    refuses("openrouter prices missing fail closed", lambda: openrouter_prices(OPENROUTER_MODELS[0], lambda: b'{"data": []}'),
            "prices_unavailable")

    def offline():
        raise OSError("offline")
    refuses("openrouter price fetch failure fails closed", lambda: openrouter_prices(OPENROUTER_MODELS[0], offline),
            "prices_unavailable")
    priced = priced_cost(dict(input_tokens=1000, output_tokens=100, cache_read_tokens=10000, cache_write_tokens=0), prices)
    results.append(("cache reads priced at the input price", abs(priced - 0.023) < 1e-12))

    # A stub paid run through the real mini path: the key reaches the trial on stdin only, never argv or a log line.
    folder = "/Users/bench/work/studio-bench.AbCd1234"
    oargs = argparse.Namespace(models=["openrouter"], reps=1, tasks=["S01"], arms=["baseline"], host="mac-mini",
                               dry_run=False, author_timeout_sec=900)
    orow = dict(next(cells(oargs, dict(manifest, models={"openrouter": OPENROUTER_MODELS[0]}))), budget=50.0, prices=prices)
    captured = dict(argv=[], stdin=[])
    refused = dict(orow, failure_class="task_refused", model_attempts=0)
    free = readback(json.dumps(refused), orow, key)
    results.append(("verified pre-model refusal leaves paid cells runnable",
                    free["cost_usd"] == 0 and free["usage_incomplete"] is False and not paid_stop([free])))
    results.append(("empty events cannot clear uncertain paid usage", all(
        paid_stop([readback(json.dumps(dict(refused, model_attempts=count)), orow, key)]) for count in (1, None))))
    reply = dict(cost=0.001, leak=False, cache_read=10000, row=orow, tokens=dict(input_tokens=1000, output_tokens=100,
                                                                              cache_write_tokens=0))

    def fake_run(argv, input=None, **kwargs):
        captured["argv"].append(list(argv))
        captured["stdin"].append(input)
        echo = dict(reply["row"], failure_class=None, decision="accept", **reply["tokens"],
                    cache_read_tokens=reply["cache_read"], cost_usd=reply["cost"], sdk_cost_usd=reply["cost"],
                    usage_incomplete=False, model_observed=reply["row"]["model_requested"],
                    provider_error=key if reply["leak"] else None)
        return subprocess.CompletedProcess(argv, 0, json.dumps(echo).encode(), None)
    real_run, real_key = subprocess.run, globals()["resolve_openrouter_key"]
    subprocess.run, globals()["resolve_openrouter_key"] = fake_run, lambda: key
    log = io.StringIO()
    try:
        from contextlib import redirect_stdout
        with redirect_stdout(log):
            low = execute(folder, dict(orow), 600)
            reply["cost"] = 0.5
            high = execute(folder, dict(orow), 600)
            reply["leak"] = True
            leaked = execute(folder, dict(orow), 600)
            print(json.dumps(low), json.dumps(high), json.dumps(leaked))
            reply.update(leak=False, cost=0.001, cache_read=None)
            nocache = execute(folder, dict(orow), 600)
            # First paid pilot (S01, haiku, main 8099f5e): the SDK priced the turn at Opus list rates.
            hprices = openrouter_prices(OPENROUTER_MODELS[1], lambda: json.dumps({"data": [{"id": OPENROUTER_MODELS[1],
                "pricing": {"prompt": "0.0000001", "completion": "0.0000005"}}]}).encode())
            hrow = dict(orow, model_requested=OPENROUTER_MODELS[1], prices=hprices)
            reply.update(row=hrow, cost=0.84002, cache_read=0,
                         tokens=dict(input_tokens=0, output_tokens=28783, cache_write_tokens=19268))
            pilot = execute(folder, dict(hrow), 600)
    finally:
        subprocess.run, globals()["resolve_openrouter_key"] = real_run, real_key
    results.append(("openrouter ledger takes the token floor; the SDK figure is recorded apart",
                    low.get("cost_usd") == priced and low.get("floor_cost_usd") == priced and low.get("sdk_cost_usd") == 0.001
                    and low.get("usage_incomplete") is False))
    results.append(("openrouter ledger never charges a higher SDK figure", high.get("cost_usd") == priced
                    and high.get("sdk_cost_usd") == 0.5))
    pilot_floor = 28783 * 5e-7 + 19268 * 1e-7
    results.append(("openrouter Opus-priced SDK row is charged max(floor, requested model list)",
                    pilot.get("list_cost_usd") == 16_800_000 / 1e8 == 0.168 and pilot.get("floor_cost_usd") == pilot_floor
                    and pilot.get("cost_usd") == max(pilot_floor, 0.168) == 0.168 and pilot.get("sdk_cost_usd") == 0.84002
                    and pilot.get("usage_incomplete") is False and not paid_stop([dict(pilot, failure_class=None)])))
    results.append(("a key echoed by the trial is refused", leaked.get("failure_class") == "infrastructure"))
    scripts = [base64.b64decode(re.search(r"echo (\S+) \| base64 -D", argv[-1]).group(1)).decode() for argv in captured["argv"]]
    results.append(("openrouter missing cache count stops paid cells", nocache.get("usage_incomplete") is True
                    and "floor_cost_usd" not in nocache and nocache.get("cost_usd") == 0.001 and paid_stop([dict(nocache, failure_class=None)])
                    and not paid_stop([dict(low, failure_class=None)])))
    captured["argv"], captured["stdin"] = captured["argv"][:3], captured["stdin"][:3]
    results.append(("openrouter key on stdin only, never argv or log", len(captured["argv"]) == 3
                    and all(s == key.encode() for s in captured["stdin"])
                    and not any(key in " ".join(argv) or key in script for argv, script in zip(captured["argv"], scripts))
                    and key not in log.getvalue() and key not in json.dumps([low, high, leaked])))
    wrapped = captured["argv"][0]
    tail = wrapped[wrapped.index("--") + 1:]
    results.append(("mini work runs under the allocator wrapper", wrapped[1] == str(MINI_ALLOC) and wrapped[2:12] == [
        "run", "--lane", "studio-bench", "--job", orow["run_id"], "--slots", "build", "--marker",
        mini_marker(orow["run_id"]), "--deadline-s"] and "--share-llm" not in wrapped
        and tail[:4] == [sys.executable, "-IBc", FORWARD_TICKET, "ssh"] and wrapped[-2] == "mac-mini"))
    # The allocator's marker rule, copied from mini_alloc_reap.validate_markers: fullmatch the charset and end in 10+ hex.
    emitted = [a[a.index("--marker") + 1] for a in captured["argv"]] + [
        mini_argv("echo ok", j, 60)[mini_argv("echo ok", j, 60).index("--marker") + 1]
        for j in ("studio-bench", orow["run_id"], "S01-qwen4-baseline-r01")]
    results.append(("every mini marker passes the allocator rule", len(emitted) >= 4 and all(
        re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{5,80}", m) and re.search(r"[0-9a-fA-F]{10,}$", m) for m in emitted)
        and len(set(emitted[-3:])) == 3))
    # The wrapper's child forwards the lease ticket to the remote shell; storage pins to it; no ticket exits 75.
    forwarded, real_call, real_argv = [], subprocess.call, sys.argv
    saved_ticket = os.environ.get("MINI_ALLOC_TICKET")
    codes = []
    try:
        subprocess.call = lambda argv: forwarded.append(argv) or 0
        sys.argv = ["-c", "ssh", "mac-mini", "bash -c x"]
        for ticket in ("tk-0123:abc", "", "bad ticket;rm"):
            os.environ["MINI_ALLOC_TICKET"] = ticket
            try:
                exec(FORWARD_TICKET, {})
            except SystemExit as exc:
                codes.append(exc.code)
    finally:
        subprocess.call, sys.argv = real_call, real_argv
        if saved_ticket is None:
            os.environ.pop("MINI_ALLOC_TICKET", None)
        else:
            os.environ["MINI_ALLOC_TICKET"] = saved_ticket
    results.append(("mini storage pinned to the forwarded lease ticket", codes == [0, 75, 75]
                    and forwarded == [["ssh", "mac-mini", "MINI_ALLOC_TICKET=tk-0123:abc bash -c x"]]
                    and STORAGE.count('--pinned "${MINI_ALLOC_TICKET:?}"') == 2))
    # F398: no generated mini command names a fixed volume path; storage roots come from the guard.
    stub_row = dict(orow, provider="qwen4", run_id="S01-qwen4-baseline-r01")
    generated = scripts + [MKTEMP, setup_script(folder), trial_command(folder, stub_row, 600)] + [
        base64.b64decode(re.search(r"echo (\S+) \| base64 -D", mini_argv(c, "studio-bench", 60)[-1]).group(1)).decode()
        for c in (MKTEMP, "exec 2>&1\n" + setup_script(folder), trial_command(folder, stub_row, 600))]
    # macOS bsdtar adds AppleDouble ._ entries for files with extended attributes; the shape check refuses them.
    fetched = []
    real_remote = remote
    globals()["remote"] = lambda command, **kw: fetched.append(command) or ""
    try:
        fetch_packages(Path(tempfile.mkdtemp()), "mac-mini", "/tmp/x", "S01-stub-baseline-r01")
    finally:
        globals()["remote"] = real_remote
    results.append(("mini package tar omits AppleDouble entries", len(fetched) == 1 and "COPYFILE_DISABLE=1 tar czf" in fetched[0]))
    results.append(("no hard-coded mini paths", not any("/Volumes/MiniData" in c for c in generated)
                    and all(s.startswith(STORAGE) for s in scripts) and 'leaf-storage path --pinned "${MINI_ALLOC_TICKET:?}" cache' in generated[-2]))
    refuses_value = False
    try:
        trial_command("/Volumes/../x/studio-bench.AbCd1234", stub_row, 60)
    except ValueError:
        refuses_value = True
    results.append(("unsafe mini folder refused", refuses_value))

    # Amendment 1: the trial's meter budget is remaining / R. The most cache-read tokens the list-price meter lets
    # through on that budget, charged on the floor, stay under the remaining budget; remaining itself would overrun.
    meter = meter_prices()
    ratio = meter_ratio(OPENROUTER_MODELS[0], prices, meter)
    per_read = meter["sonnet"]["input"] * 10  # stepUnits units (1e-8 USD) per cache-read token

    def floor_at_meter_cap(meter_budget):
        n = math.floor(meter_budget * 1e8) // per_read
        return priced_cost(dict(input_tokens=0, output_tokens=0, cache_read_tokens=n, cache_write_tokens=0), prices)
    results.append(("openrouter cache-heavy turn near the cap stays under it", ratio >= 1
                    and floor_at_meter_cap(1 / ratio) <= 1 + 1e-9 and floor_at_meter_cap(1) > 1
                    and meter_ratio(OPENROUTER_MODELS[1], dict(input=1e-9, output=1e-9, cache_read=1e-9, cache_write=1e-9),
                                    meter) == 1))
    refuses("meter prices fail closed", lambda: meter_prices("export const MODEL_USD_PER_MTOK = Object.freeze({});"),
            "meter_prices_unavailable")

    # The SDK preflight: both models ok, cost = max(floor, list); a missing usage field or a wrong model fails.
    def preflight_line(model, **over):
        usage = dict(input_tokens=20, output_tokens=2, cache_read_tokens=0, cache_write_tokens=0)
        usage.update(over.pop("usage", {}))
        priced = ledger_cost(usage, openrouter_prices(model, lambda: listing), model)
        row = dict(ok=True, model=model, model_observed=model, usage=usage, sdk_cost_usd=1.0,
                   cost_usd=None if priced is None else priced[2])
        row.update(over)
        return "PREFLIGHT " + json.dumps(row)

    def preflight(lines):
        sent = []

        def run(payload, delivered):
            sent.append(key not in payload and delivered == key and json.loads(payload)["models"] == list(OPENROUTER_MODELS))
            return "\n".join(lines)
        out = io.StringIO()
        with redirect_stdout(out):
            code = preflight_openrouter(run=run, key_source=lambda: key, fetch=lambda: listing)
        return code, out.getvalue(), sent == [True]
    good = preflight([preflight_line(m) for m in OPENROUTER_MODELS])
    missing = preflight([preflight_line(OPENROUTER_MODELS[0]),
                         preflight_line(OPENROUTER_MODELS[1], usage=dict(cache_read_tokens=None), ok=False)])
    swapped = preflight([preflight_line(OPENROUTER_MODELS[0], model_observed=OPENROUTER_MODELS[1]),
                         preflight_line(OPENROUTER_MODELS[1])])
    results.append(("openrouter preflight checks both models", good[0] == 0 and good[2]
                    and good[1].count("\nok model=") + good[1].startswith("ok model=") == 2
                    and missing[0] == 1 and "usage_fields=input_tokens,output_tokens,cache_write_tokens" in missing[1]
                    and swapped[0] == 1 and key not in good[1] + missing[1] + swapped[1]))

    for name, ok in results:
        print(("PASS " if ok else "FAIL ") + name)
    failed = sum(not ok for _, ok in results)
    print(f"self-test {'FAILED' if failed else 'PASS'} {len(results)-failed}/{len(results)}")
    return 1 if failed else 0


if __name__=="__main__":
    if sys.argv[1:] == ["--self-test"]:
        sys.exit(self_test())
    if sys.argv[1:] == ["--preflight-openrouter"]:
        sys.exit(preflight_openrouter())
    main()

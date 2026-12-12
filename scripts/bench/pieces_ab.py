"""Dispatch the Branch pieces benchmark to a leased execution host. No local trial path."""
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
import time
import threading
from contextlib import ExitStack, contextmanager
import re

ROOT = Path(__file__).resolve().parents[2]
HARNESS = ROOT / "harness"
FIXTURE = HARNESS / "scripts/piecesAb.fixtures.json"
MODELS = {"stub": "stub", "claude": "claude-sonnet-5-5", "qwen4": "qwen4-35b-a3b"}
SCHEMA = "pieces-ab-v1"
CACHE = "/Volumes/MiniData/leaf/cache"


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
print(tempfile.mkdtemp(prefix='pieces-ab-'))
""")
    if not re.fullmatch(r"[A-Za-z]:\\Users\\[\w.-]+\\AppData\\Local\\Temp\\pieces-ab-[\w-]+",folder):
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
if {row["provider"] == "claude"}:
    config = trial/'claude'
    config.mkdir()
    os.environ['CLAUDE_CONFIG_DIR'] = str(config)
    # Windows System32 bash is the WSL launcher. Use Git for Windows.
    bash = Path(shutil.which('git')).parent.parent/'bin'/'bash.exe'
    if bash.is_file():
        os.environ['CLAUDE_CODE_GIT_BASH_PATH'] = str(bash)
key = sys.stdin.buffer.readline()
supervise(['node','dist/scripts/piecesAb.js',{json.dumps(row)!r}], {limit}, key, True)
"""
    key = resolve_claude_key() if row["provider"] == "claude" else ""
    try:
        output = remote_windows(host,program,(key+"\n").encode(),limit+15)
        return readback(output,row,key)
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError) as exc:
        row["failure_class"] = "trial_timeout" if getattr(exc,"returncode",None)==124 else "infrastructure"
        if row["dry_run"]:
            print("stub supervisor failed",type(exc).__name__,getattr(exc,"returncode",None))
        return row


def readback(output,row,key):
    if key and (key in output or re.search(r"sk-ant-[A-Za-z0-9_-]+", output)):
        raise ValueError("credential_delivery")
    result = json.loads(output)
    if any(result[k]!=row[k] for k in ("run_id","provider","model_requested","host","git_sha","fixture_sha256",
                                       "request_id","rep","pieces","dry_run")) or result.get("failure_class")=="not_run":
        raise ValueError("trial readback mismatch")
    if key:
        if re.search(r"sk-ant-[A-Za-z0-9_-]+", json.dumps(result)) or result.get("budget") != row["budget"]:
            raise ValueError("credential_delivery")
        if type(result.get("cost_usd")) not in (int,float) or not math.isfinite(result["cost_usd"]) or result["cost_usd"]<0:
            result.update(cost_usd=None,usage_incomplete=True)
        result.update(credential_source="aws:"+SECRET_ID,credential_fingerprint=f"{len(key)}:****{key[-4:]}")
    return result


def preparation(output):
    return json.loads(next(line[5:] for line in output.splitlines() if line.startswith("PREP ")))


def remote(command, data=None, timeout=120):
    encoded = base64.b64encode(command.encode()).decode()
    return subprocess.run(SSH + [
                           "mac-mini", f'bash -c "$(echo {encoded} | base64 -D)"'], input=data, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, timeout=timeout, check=True).stdout.decode().strip()


def snapshot():
    # Only tracked harness inputs plus the two new benchmark inputs. Never ship local config.
    paths = subprocess.check_output(["git", "ls-files", "-z", "src", "scripts", "branch-emulate",
                                     "branch-compile", "package*.json", "tsconfig*.json"], cwd=HARNESS)
    names = set(paths.decode().strip("\0").split("\0")) | {"scripts/piecesAb.ts", "scripts/piecesAb.fixtures.json"}
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz", compresslevel=2) as tar:
        for name in sorted(names):
            if name.lower().endswith((".dll", ".exe")) or not (HARNESS / name).is_file():
                continue
            data = (HARNESS / name).read_bytes()
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def median(values):
    return round(statistics.median(values), 3) if values else "n/a"


def rate(rows, key):
    n = sum(bool(r[key]) for r in rows)
    return f"{n}/{len(rows)}" + (f" ({100*n/len(rows):.1f}%)" if rows else "")


def report(out, rows):
    lines = ["| Model | Arm | N | Median build ms | Median retries | Accepted | First-run OK | Semantic OK |",
             "|---|---|---:|---:|---:|---:|---:|---:|"]
    answers, details = [], []
    for model in dict.fromkeys(r["provider"] for r in rows):
        group = [r for r in rows if r["provider"] == model]
        eligible = [r for r in group if r["failure_class"] not in ("infrastructure", "not_run", "budget_exhausted")
                    and not r["contaminated"]]
        for pieces, label in [(False, "Raw"), (True, "Pieces")]:
            arm = [r for r in eligible if r["pieces"] == pieces]
            accepted = [r for r in arm if r["accepted"]]
            retries = [r["compile_retries"] for r in arm]
            builds = [r["build_ms"] for r in arm if r["build_ms"] is not None]
            lines.append(f"| {model} | {label} | {len(arm)} | {median(builds)} | {median(retries)} | "
                         f"{rate(arm,'accepted')} | {rate(arm,'first_run_ok')} | {rate(arm,'semantic_ok')} |")
            first = sum(r["compile_attempts"] == 1 for r in accepted)
            percent = f" ({100*first/len(arm):.1f}%)" if arm else ""
            details.append(f"* {model} {label} had {sum(retries)} retries, {first}/{len(arm)}{percent} accepted on "
                           f"first compile and {rate(accepted,'first_run_ok')} first runs among accepted builds.")
        pairs = {}
        for r in eligible:
            if r["accepted"]:
                pairs.setdefault((r["request_id"], r["rep"]), {})[r["pieces"]] = r
        both = [(p[False], p[True]) for p in pairs.values() if len(p) == 2]
        delta = [a["build_ms"]-b["build_ms"] for a, b in both]
        pct = [100*d/a["build_ms"] for d, (a, _) in zip(delta, both) if a["build_ms"]]
        answers.append(f"{model} median time saved with pieces was {median(delta)} ms ({median(pct)}%, "
                       f"{len(both)} accepted pairs). Wins/ties/losses were "
                       f"{sum(d>0 for d in delta)}/{delta.count(0)}/{sum(d<0 for d in delta)}.")
        for key in ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens", "cost_usd"):
            diff = [b[key]-a[key] for a,b in both if a[key] is not None and b[key] is not None]
            if diff:
                details.append(f"* {model} total {key} difference (pieces minus raw) was {sum(diff):.6g} over {len(diff)} pairs.")
        details.append(f"* {model} excluded {sum(r['failure_class']=='infrastructure' for r in group)} infrastructure "
                       f"failures, {sum(r['contaminated'] for r in group)} contaminated controls and "
                       f"{sum(r['failure_class']=='not_run' for r in group)} unexecuted cells.")
    intro = "Stub verification only. No model comparison. " if rows and rows[0]["dry_run"] else ""
    summary = intro + "\n\n".join(answers) + "\n\n" + "\n".join(lines+[""]+details)
    summary += "\n\nDirectional benchmark only. Emulation does not establish physical AutoCAD behavior.\n"
    (out/"summary.md").write_text(summary, encoding="utf8")
    table = ["", "| Trial | Build ms | Retries | Accepted | Runtime | Semantic | Reason |", "|---|---:|---:|---|---|---|---|"]
    for r in rows:
        reason = r["emulator_error"] or r.get("failure_reason") or r.get("failures") or r["failure_rule"] or r["failure_class"] or ""
        table.append(f"| {r['run_id']} | {r['build_ms']} | {r['compile_retries']} | {r['accepted']} | "
                     f"{r['first_run_ok']} | {r['semantic_ok']} | {reason} |")
    (out/"README.md").write_text(summary+"\n".join(table)+"\n", encoding="utf8")


def cells(args, manifest):
    for provider in args.models:
        for rep in range(1, args.reps+1):
            for name in args.requests:
                order = ["off","on"] if (int(name[1:])+rep)%2 == 0 else ["on","off"]
                for arm in order:
                    if arm not in args.arms:
                        continue
                    yield dict(schema=SCHEMA, run_id=f"{name}-{provider}-{arm}-r{rep:02d}",
                               request_id=name, rep=rep, provider=provider, model_requested=MODELS[provider],
                               pieces=arm=="on", host=args.host, git_sha=manifest["git_sha"],
                               fixture_sha256=manifest["fixture_sha256"], dry_run=args.dry_run,
                               author_timeout=args.author_timeout_sec, events=[], refusals=[],
                               compile_history=[], compile_decisions=[], submit_attempts=0, compile_attempts=0,
                               compile_retries=0, source_decoded=0, accepted=False, contaminated=False,
                               author_turns=0, usage_incomplete=provider!="stub", cost_usd=0 if provider=="stub" else None,
                               **dict.fromkeys(("model_observed prompt_sha256 package_sha256 build_ms emulate_ms "
                                                "total_ms net48_decision decision failure_class failure_rule first_run_ok "
                                                "semantic_ok assertions_passed assertions_total emulator_error "
                                                "pieces_injected pieces_load pieces_prompt pieces_used input_tokens "
                                                "output_tokens cache_read_tokens cache_write_tokens").split()))


def cli():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", choices=["mac-mini","zachs-laptop","kevs-laptop"], default="mac-mini")
    parser.add_argument("--models", default="stub")
    parser.add_argument("--requests", default="P01")
    parser.add_argument("--arms", default="off,on")
    parser.add_argument("--out", required=True, type=Path)
    for name in ("resume","dry-run","restore-mini-llm","summarize-only"):
        parser.add_argument("--"+name, action="store_true")
    for name, default in [("reps",1),("author-timeout-sec",900),("trial-timeout-sec",990),("total-timeout-sec",43200)]:
        parser.add_argument("--"+name, type=int, default=default)
    parser.add_argument("--claude-budget-usd", type=float, default=50)
    a = parser.parse_args()
    a.out = a.out.resolve()
    if a.out.is_relative_to(ROOT):
        parser.error("results must be outside the repository")
    if a.summarize_only:
        return a
    ids = [r["id"] for r in json.loads(FIXTURE.read_bytes())["requests"]]
    a.requests = ids if a.requests == "all" else a.requests.split(",")
    a.models = a.models.split(",")
    a.arms = a.arms.split(",")
    for values, allowed in [(a.requests,ids),(a.models,MODELS),(a.arms,["on","off"])]:
        if not set(values).issubset(allowed) or len(set(values)) != len(values):
            parser.error("unknown or duplicate trial selection")
    if min(a.reps,a.author_timeout_sec,a.trial_timeout_sec,a.total_timeout_sec) < 1:
        parser.error("limits must be positive")
    if a.author_timeout_sec > 900 or a.trial_timeout_sec > 990 or a.total_timeout_sec > 43200:
        parser.error("timeouts are capped at 900/990/43200 seconds")
    if a.dry_run:
        if a.models != ["stub"] or a.requests != ["P01"] or a.reps != 1 or set(a.arms) != {"off","on"}:
            parser.error("dry run requires stub P01 off,on K=1")
    elif "stub" in a.models or ("qwen4" in a.models and not a.restore_mini_llm):
        parser.error("stub requires --dry-run and Qwen requires --restore-mini-llm")
    if a.host != "mac-mini" and (a.restore_mini_llm or (not a.dry_run and a.models != ["claude"])):
        parser.error("laptop hosts run only the claude model and never restore the mini LLM")
    if "claude" in a.models and not 0 < a.claude_budget_usd <= 50:
        parser.error("supply the authorized Claude budget up to 50 USD")
    a.models.sort(key=list(MODELS).index)
    return a


def save(path, rows):
    tmp = path.with_suffix(".partial")
    with tmp.open("w",encoding="utf8") as stream:
        for row in rows:
            stream.write(json.dumps(row,allow_nan=False)+"\n")
        stream.flush()
        os.fsync(stream.fileno())
    tmp.replace(path)


def verify(rows):
    if len(rows)!=2 or {r["pieces"] for r in rows}!={True,False}:
        raise SystemExit("missing stub arm")
    for r in rows:
        if not (r["provider"]=="stub" and r["decision"]=="accept" and r["compile_attempts"]==2
                and r["compile_retries"]==1 and r["submit_attempts"]==2 and r["refusals"][0]["rule"]=="V18"
                and r["refusals"][0]["decision"]=="compile_failed" and r["first_run_ok"] and r["semantic_ok"]
                and all(r[k]==r["pieces"] for k in ("pieces_prompt","pieces_injected","pieces_load","pieces_used"))
                and (not r["pieces"] or r.get("default_identical"))
                and r["dry_run"] is True and r["cost_usd"]==0
                and r["assertions_passed"]==r["assertions_total"]==27):
            raise SystemExit("stub receipt failed for "+r["run_id"])
    print("PASS records=2 real_model_calls=0 published=0 lifecycle_changes=0 unset_equals_on=true")

# The SSH session owns the process group. End the group on disconnect or timeout.
SUPERVISOR = """
import os, signal, subprocess, sys
def stop(*args):
    raise SystemExit(124)
signal.signal(signal.SIGHUP, stop)
signal.signal(signal.SIGTERM, stop)
p = subprocess.Popen(['node','dist/scripts/piecesAb.js',sys.argv[2]], start_new_session=True, stdin=subprocess.PIPE)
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


def execute(folder, row, limit):
    arm = "on" if row["pieces"] else "off"
    command = (f"cd {folder} && export LEAF_BRANCH_PIECES={arm} LEAF_BRANCH_COMPILE_CHECK=on "
               f"LEAF_BRANCH_COMPILE_BIN={folder}/checker/tool-check-portable "
               f"LEAF_BRANCH_COMPILE_REFS={CACHE}/branch-compile-1211/refs "
               f"LEAF_BRANCH_EMULATE_BIN={folder}/emulator/branch-emulate "
               f"TMPDIR={folder}/tmp PIECES_MINI_KEY_FILE={CACHE}/llm-tools/serve.key && "
               "exec python3 -c "+shlex.quote(SUPERVISOR)+" "+str(limit)+" "+shlex.quote(json.dumps(row)))
    key = resolve_claude_key() if row["provider"] == "claude" else ""
    try:
        return readback(remote(command, data=key.encode(), timeout=limit+15),row,key)
    except (subprocess.SubprocessError, ValueError, KeyError, TypeError) as exc:
        timeout = isinstance(exc,subprocess.TimeoutExpired) or getattr(exc,"returncode",None)==124
        row["failure_class"] = "trial_timeout" if timeout else "infrastructure"
        return row

@contextmanager
def workspace(archive):
    folder = remote(f"mktemp -d /Volumes/MiniData/leaf/work/pieces-ab.XXXXXXXX")
    if not re.fullmatch(r"/Volumes/MiniData/leaf/work/pieces-ab\.[A-Za-z0-9]{8}",folder):
        raise RuntimeError("unexpected temporary directory")
    try:
        remote(f"cd {folder} && tar xzf -",archive)
        setup = f"""set -eu
cd {folder}
mkdir tmp
export DOTNET_CLI_TELEMETRY_OPTOUT=1 DOTNET_NOLOGO=1
export DOTNET_ROOT={CACHE}/dotnet-sdk-8.0.428
export NUGET_PACKAGES={CACHE}/branch-compile-1211/nuget
"$DOTNET_ROOT/dotnet" publish branch-compile/ToolCheckPortable.csproj -c Release -r osx-arm64 --self-contained true -o checker -p:LeafAcadRefSource=nuget -p:NuGetAudit=false
python3 - <<'PY'
rid,refroot,dotnet='osx-arm64','{CACHE}/branch-compile-1211/refs','{CACHE}/dotnet-sdk-8.0.428/dotnet'
{PREPARATION}
PY
npm ci --ignore-scripts --no-audit --no-fund --prefer-offline
npm run build
"$DOTNET_ROOT/dotnet" publish branch-emulate/BranchEmulate.csproj -c Release -r osx-arm64 --self-contained true -o emulator -p:NuGetAudit=false
"""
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
        if not a.summarize_only and "claude" in a.models:
            locks.enter_context(writer(Path.home()/".pieces-ab-claude.lock"))
        dispatch(a)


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
    archive = snapshot()
    manifest = dict(schema=SCHEMA, host=a.host, git_sha=subprocess.check_output(["git","rev-parse","HEAD"],cwd=ROOT,text=True).strip(),
                    fixture_sha256=digest(FIXTURE.read_bytes()), source_sha256=digest(gzip.decompress(archive)),
                    launcher_sha256=digest(Path(__file__).read_bytes()), models={k:MODELS[k] for k in a.models},
                    config={k:v for k,v in vars(a).items() if k not in ("out","resume")})
    if a.resume:
        if len({r["run_id"] for r in rows}) != len(rows) or any(
                r["git_sha"] != manifest["git_sha"] or r["fixture_sha256"] != manifest["fixture_sha256"]
                or r["provider"] not in manifest["models"]
                or r["model_requested"] != manifest["models"][r["provider"]] for r in rows):
            raise SystemExit("inconsistent resume records")
        previous = json.loads(manifest_path.read_text())
        expected = {r["run_id"]:r for r in cells(a,manifest)}
        if (any(previous.get(k)!=v for k,v in manifest.items()) or set(expected)!={r["run_id"] for r in rows}
                or any(any(r[k]!=expected[r["run_id"]][k] for k in ("host","provider","request_id","pieces","rep","dry_run"))
                       for r in rows) or digest((out/"fixtures.json").read_bytes())!=manifest["fixture_sha256"]):
            raise SystemExit("resume mismatch")
    else:
        if a.dry_run and manifest_path.exists() and log.exists() and rows and all(r.get("dry_run") for r in rows):
            previous = out/"evidence"/("previous-" + str(time.time_ns()))
            previous.mkdir(parents=True)
            for name in ("manifest.json","fixtures.json","runs.jsonl","summary.md","README.md"):
                if (out/name).is_file():
                    (out/name).rename(previous/name)
            print("Preserved",previous,flush=True)
            rows = []
        if manifest_path.exists() or log.exists():
            raise SystemExit("existing results require --resume or a fresh directory")
    (out/"evidence").mkdir(parents=True,exist_ok=True)
    if not manifest_path.exists():
        manifest_path.write_text(json.dumps(manifest,indent=2))
    if not (out/"fixtures.json").exists():
        (out/"fixtures.json").write_bytes(FIXTURE.read_bytes())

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
    if pending:
        laptop = a.host in LAPTOPS
        if not laptop:
            sys.path.insert(0,str(Path.home()/".claude/scripts/mac-mini"))
            from mini_alloc_client import lease
        # The private workspace and Qwen state span leases. Enter each under its first grant.
        with ExitStack() as resources:
            folder = None
            for model in a.models:
                starting = True
                for row in pending:
                    if row["provider"] != model:
                        continue
                    if model=="claude":
                        attempts = [r for r in rows if r["provider"]=="claude" and r["failure_class"]!="not_run"]
                        if any(r.get("usage_incomplete") is not False or type(r.get("cost_usd")) not in (int,float)
                               or not math.isfinite(r["cost_usd"]) or r["cost_usd"]<0 or r.get("provider_mismatch")
                               or r["failure_class"] in ("budget_exhausted","rate_limited") for r in attempts):
                            break
                        row["budget"] = a.claude_budget_usd-math.fsum(r["cost_usd"] for r in attempts)
                        if row["budget"]<=0:
                            break
                    remaining = deadline-time.monotonic()
                    if remaining < 1:
                        break
                    margin = 60 + (900 if folder is None else 0) + (900 if starting and model=="qwen4" else 0)
                    lease_s = min(a.trial_timeout_sec + margin, 3000)
                    admission = ExitStack() if laptop else lease("pieces-ab","branch-measure",slots="build",share_llm=True,
                               deadline_s=lease_s,queue_wait_s=int(remaining))
                    with admission as held:
                        trial_deadline = min(deadline,time.monotonic()+lease_s-30)
                        if time.monotonic() >= trial_deadline:
                            break
                        if folder is None:
                            setup = windows_workspace(a.host,archive) if laptop else workspace(archive)
                            folder, receipt = resources.enter_context(setup)
                            manifest["preparation"] = receipt
                            manifest_path.write_text(json.dumps(manifest,indent=2))
                        if starting and time.monotonic() < trial_deadline:
                            resources.enter_context(model_lifecycle(model))
                            starting = False
                        if not laptop and held.lost:
                            raise RuntimeError("mini lease lost")
                        limit = min(trial_deadline-time.monotonic(),a.trial_timeout_sec)
                        if limit < 1:
                            break
                        # A lost controller must not rerun an in-flight paid cell with unknown cost.
                        save(log,[dict(r,failure_class="infrastructure",failure_reason="interrupted")
                                  if r is row else r for r in rows])
                        row["failure_class"]=None
                        result = (execute_windows(a.host,folder,row,limit) if laptop else execute(folder,row,limit))
                        row.update(result)
                        save(log,rows)
                        (out/"evidence"/(result["run_id"]+".json")).write_text(json.dumps(result,indent=2))
                        print(json.dumps(result),flush=True)
                        if not laptop and held.lost:
                            raise RuntimeError("mini lease lost")
                        if result.get("provider_mismatch") or result.get("failure_class") in ("budget_exhausted","rate_limited"):
                            break
    report(out,rows)
    if a.dry_run:
        verify(rows)
    elif "claude" in a.models and any(r["provider"]=="claude" and (
            r["usage_incomplete"] or r.get("provider_mismatch") or r["failure_class"] in
            ("rate_limited","budget_exhausted","infrastructure","not_run")) for r in rows):
        raise SystemExit("Claude measurement incomplete")


if __name__=="__main__":
    main()

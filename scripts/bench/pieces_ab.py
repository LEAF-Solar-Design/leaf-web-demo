"""Dispatch the Branch pieces benchmark to the leased Mac mini. No local trial path."""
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


def remote(command, data=None, timeout=120):
    encoded = base64.b64encode(command.encode()).decode()
    return subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15",
                           "mac-mini", f'bash -c "$(echo {encoded} | base64 -D)"'], input=data, stdout=subprocess.PIPE,
                          timeout=timeout, check=True).stdout.decode().strip()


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
                               pieces=arm=="on", host="mac-mini", git_sha=manifest["git_sha"],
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
    parser.add_argument("--host", choices=["mac-mini"], default="mac-mini")
    parser.add_argument("--models", default="stub")
    parser.add_argument("--requests", default="P01")
    parser.add_argument("--arms", default="off,on")
    parser.add_argument("--out", required=True, type=Path)
    for name in ("resume","dry-run","restore-mini-llm","summarize-only"):
        parser.add_argument("--"+name, action="store_true")
    for name, default in [("reps",1),("author-timeout-sec",900),("trial-timeout-sec",990),("total-timeout-sec",43200)]:
        parser.add_argument("--"+name, type=int, default=default)
    parser.add_argument("--claude-budget-usd", type=float, default=0)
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
    if a.dry_run:
        if a.models != ["stub"] or a.requests != ["P01"] or a.reps != 1 or set(a.arms) != {"off","on"}:
            parser.error("dry run requires stub P01 off,on K=1")
    elif "stub" in a.models or ("qwen4" in a.models and not a.restore_mini_llm):
        parser.error("stub requires --dry-run and Qwen requires --restore-mini-llm")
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
                and (not r["pieces"] or r.get("default_identical"))):
            raise SystemExit("stub receipt failed for "+r["run_id"])
    print("PASS records=2 real_model_calls=0 published=0 lifecycle_changes=0 unset_equals_on=true")

# The SSH session owns the process group. End the group on disconnect or timeout.
SUPERVISOR = """
import os, signal, subprocess, sys
def stop(*args):
    raise SystemExit(124)
signal.signal(signal.SIGHUP, stop)
signal.signal(signal.SIGTERM, stop)
p = subprocess.Popen(['node','dist/scripts/piecesAb.js',sys.argv[2]], start_new_session=True)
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
               f"LEAF_BRANCH_COMPILE_BIN={CACHE}/branch-compile-1211/bin-osx/tool-check-portable "
               f"LEAF_BRANCH_COMPILE_REFS={CACHE}/branch-compile-1211/refs "
               f"LEAF_BRANCH_EMULATE_BIN={folder}/emulator/branch-emulate "
               f"TMPDIR={folder}/tmp PIECES_MINI_KEY_FILE={CACHE}/llm-tools/serve.key && "
               "exec python3 -c "+shlex.quote(SUPERVISOR)+" "+str(limit)+" "+shlex.quote(json.dumps(row)))
    try:
        result = json.loads(remote(command, timeout=limit+15))
        if result["run_id"] != row["run_id"] or result["fixture_sha256"] != row["fixture_sha256"]:
            raise ValueError("trial readback mismatch")
        return result
    except (subprocess.SubprocessError, ValueError, KeyError) as exc:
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
test -x {CACHE}/branch-compile-1211/bin-osx/tool-check-portable
python3 - <<'PY'
import json,hashlib,pathlib
refs=json.load(open('branch-compile/vendor/tools/ci/acad-refs.lock.json'))['years']['2025']
for key in ('accoremgd','acdbmgd','acmgd'):
    ref=refs[key]
    p=pathlib.Path('{CACHE}/branch-compile-1211/refs')/ref['package']/ref['version']/ref['path']
    if hashlib.sha256(p.read_bytes()).hexdigest()!=ref['dllSha256']: raise SystemExit('reference mismatch')
print('2025 reference hashes verified',flush=True)
PY
npm ci --ignore-scripts --no-audit --no-fund --prefer-offline
npm run build
"$DOTNET_ROOT/dotnet" publish branch-emulate/BranchEmulate.csproj -c Release -r osx-arm64 --self-contained true -o emulator -p:NuGetAudit=false
"""
        try:
            print(remote(setup,timeout=900),flush=True)
        except subprocess.CalledProcessError as e:
            print(e.stdout.decode()[-3000:])
            raise SystemExit("mini setup failed")
        yield folder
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


def main():
    a = cli()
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
    manifest = dict(schema=SCHEMA, git_sha=subprocess.check_output(["git","rev-parse","HEAD"],cwd=ROOT,text=True).strip(),
                    fixture_sha256=digest(FIXTURE.read_bytes()), source_sha256=digest(gzip.decompress(archive)),
                    launcher_sha256=digest(Path(__file__).read_bytes()), models={k:MODELS[k] for k in a.models},
                    config={k:v for k,v in vars(a).items() if k not in ("out","resume")})
    if a.resume:
        if len({r["run_id"] for r in rows}) != len(rows) or any(
                r["git_sha"] != manifest["git_sha"] or r["fixture_sha256"] != manifest["fixture_sha256"]
                or r["provider"] not in manifest["models"]
                or r["model_requested"] != manifest["models"][r["provider"]] for r in rows):
            raise SystemExit("inconsistent resume records")
        if manifest_path.exists():
            previous = json.loads(manifest_path.read_text())
            if any(previous.get(k) != manifest[k] for k in ("git_sha","fixture_sha256","models")):
                raise SystemExit("resume mismatch")
        if (out/"fixtures.json").exists() and digest((out/"fixtures.json").read_bytes()) != manifest["fixture_sha256"]:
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
        if old and old["failure_class"] != "not_run" and old.get("decision") != "not_run":
            continue
        row["failure_class"] = "not_run"
        by_id[row["run_id"]] = row
        pending.append(row)
    rows = list(by_id.values())
    save(log,rows)
    deadline = time.monotonic()+a.total_timeout_sec
    if pending:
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
                        costs = [r["cost_usd"] for r in rows if r["provider"]=="claude" and r["failure_class"]!="not_run"]
                        if any(c is None or not math.isfinite(c) or c<0 for c in costs):
                            break
                        row["budget"] = a.claude_budget_usd-sum(costs)
                        if row["budget"]<=0:
                            break
                    remaining = deadline-time.monotonic()
                    if remaining < 1:
                        break
                    margin = 60 + (900 if folder is None else 0) + (900 if starting and model=="qwen4" else 0)
                    lease_s = min(a.trial_timeout_sec + margin, 3000)
                    with lease("pieces-ab","branch-measure",slots="build",share_llm=True,
                               deadline_s=lease_s,queue_wait_s=int(remaining)) as held:
                        trial_deadline = min(deadline,time.monotonic()+lease_s-30)
                        if time.monotonic() >= trial_deadline:
                            break
                        if folder is None:
                            folder = resources.enter_context(workspace(archive))
                        if starting and time.monotonic() < trial_deadline:
                            resources.enter_context(model_lifecycle(model))
                            starting = False
                        if held.lost:
                            raise RuntimeError("mini lease lost")
                        limit = min(trial_deadline-time.monotonic(),a.trial_timeout_sec)
                        if limit < 1:
                            break
                        # A lost controller must not rerun an in-flight paid cell with unknown cost.
                        save(log,[dict(r,failure_class="infrastructure",failure_reason="interrupted")
                                  if r is row else r for r in rows])
                        row["failure_class"]=None
                        result = execute(folder,row,limit)
                        row.update(result)
                        save(log,rows)
                        (out/"evidence"/(result["run_id"]+".json")).write_text(json.dumps(result,indent=2))
                        print(json.dumps(result),flush=True)
                        if held.lost:
                            raise RuntimeError("mini lease lost")
                        if result.get("provider_mismatch") or result.get("failure_class") == "budget_exhausted":
                            break
    report(out,rows)
    if a.dry_run:
        verify(rows)


if __name__=="__main__":
    main()

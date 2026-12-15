"""Score a held-out Studio benchmark run against sealed oracles (audit F062, slice R3).

Reads the runner's output (runs.jsonl + packages/) after the trial has finished. Verifies the sealed set against its
freeze receipt, then for each trial turn unpacks ONLY that task's oracle and task members into a fresh temp dir, runs the
oracle's score.py with the uniform CLI and deletes the temp dir. Oracle contents are never printed. Nothing from the run
dir is imported or executed. Writes scores.jsonl, summary.json and summary.md to --out (outside the repo).

Exit codes: 0 scored, 2 usage or unreadable input, 3 integrity failure (nothing scored), 4 a trial is still running.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
import zipfile

ROOT = Path(__file__).resolve().parents[2]
TASK_ID = re.compile(r"[A-Z][0-9]{2}")
RUN_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
SUBSET = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,31}")
SCORE_TIMEOUT_S = 15 * 60
MAX_ROWS = 100_000
MAX_TURNS = 16
MAX_MEMBER_BYTES = 64 * 1024 * 1024
MAX_TASK_BYTES = 512 * 1024 * 1024
MAX_STDOUT_BYTES = 1024 * 1024
MAX_NOTES = 300
SECRET_ENV = re.compile(r"(KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|AWS_|ANTHROPIC|OPENAI)", re.I)


class Fail(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
        self.message = message


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def read_json(path, code=2):
    try:
        return json.loads(Path(path).read_text(encoding="utf8"))
    except (OSError, ValueError) as exc:
        raise Fail(code, f"unreadable json: {Path(path).name} ({type(exc).__name__})")


def safe_member(name):
    """A zip member name that cannot escape its extraction root."""
    if not name or name.startswith(("/", "\\")) or "\\" in name or "\x00" in name or re.match(r"[A-Za-z]:", name):
        return False
    return all(part not in ("", ".", "..") for part in name.rstrip("/").split("/"))


def check_zip(path):
    """Refuse the whole archive on any unsafe, oversized or symlinked member."""
    try:
        with zipfile.ZipFile(path) as z:
            for info in z.infolist():
                if not safe_member(info.filename):
                    raise Fail(3, f"unsafe zip member in {Path(path).name}")
                if info.file_size > MAX_MEMBER_BYTES:
                    raise Fail(3, f"oversized zip member in {Path(path).name}")
                if (info.external_attr >> 16) & 0o170000 == 0o120000:
                    raise Fail(3, f"symlink zip member in {Path(path).name}")
    except zipfile.BadZipFile:
        raise Fail(3, f"corrupt zip {Path(path).name}")


def load_sets(set_dir, subsets, receipts):
    """Verify manifest vs receipt and every zip vs manifest. Returns {task_id: (tasks_zip, oracles_zip, subset)}."""
    set_dir = Path(set_dir)
    by_subset = {}
    for rp in receipts:
        receipt = read_json(rp, 3)
        if isinstance(receipt, dict) and isinstance(receipt.get("subset"), str):
            by_subset.setdefault(receipt["subset"], receipt)
    index = {}
    for subset in subsets:
        if not SUBSET.fullmatch(subset):
            raise Fail(2, "bad subset name")
        manifest_path = set_dir / f"manifest-{subset}.json"
        receipt = by_subset.get(subset)
        if receipt is None:
            raise Fail(3, f"no receipt for subset {subset}")
        if not manifest_path.is_file():
            raise Fail(3, f"manifest missing for subset {subset}")
        if not receipt.get("set_sha256") or sha256_file(manifest_path) != receipt["set_sha256"]:
            raise Fail(3, f"manifest sha256 differs from receipt for subset {subset}")
        manifest = read_json(manifest_path, 3)
        archives = manifest.get("archives") if isinstance(manifest, dict) else None
        receipt_archives = receipt.get("archives") if isinstance(receipt.get("archives"), dict) else {}
        paths = {}
        for kind in ("tasks", "oracles"):
            entry = (archives or {}).get(kind)
            if not isinstance(entry, dict) or not entry.get("file") or not entry.get("sha256"):
                raise Fail(3, f"manifest lacks {kind} archive for subset {subset}")
            if Path(entry["file"]).name != entry["file"]:
                raise Fail(3, "archive file name must be a bare name")
            path = set_dir / entry["file"]
            if not path.is_file() or sha256_file(path) != entry["sha256"]:
                raise Fail(3, f"{kind} zip sha256 differs from manifest for subset {subset}")
            claimed = receipt_archives.get(kind)
            if isinstance(claimed, dict) and claimed.get("sha256") not in (None, entry["sha256"]):
                raise Fail(3, f"{kind} zip sha256 differs from receipt for subset {subset}")
            check_zip(path)
            paths[kind] = path
        with zipfile.ZipFile(paths["oracles"]) as z:
            ids = {n.split("/")[1] for n in z.namelist() if n.startswith("oracles/") and n.count("/") >= 2}
        for tid in sorted(ids):
            if TASK_ID.fullmatch(tid):
                index.setdefault(tid, (paths["tasks"], paths["oracles"], subset))
    if not index:
        raise Fail(3, "no oracles in the selected subsets")
    return index


def extract_task(tid, tasks_zip, oracles_zip, dest):
    """Extract only oracles/<tid>/ and tasks/<tid>/ members. Names were validated; re-check and cap size."""
    total = 0
    for archive, prefix in ((tasks_zip, f"tasks/{tid}/"), (oracles_zip, f"oracles/{tid}/")):
        with zipfile.ZipFile(archive) as z:
            for info in z.infolist():
                if not info.filename.startswith(prefix) or info.is_dir():
                    continue
                if not safe_member(info.filename):
                    raise Fail(3, "unsafe zip member")
                total += info.file_size
                if total > MAX_TASK_BYTES:
                    raise Fail(3, "task archive too large")
                target = (dest / info.filename).resolve()
                if dest.resolve() not in target.parents:
                    raise Fail(3, "zip member escapes extraction root")
                target.parent.mkdir(parents=True, exist_ok=True)
                with z.open(info) as src, open(target, "wb") as out:
                    shutil.copyfileobj(src, out, 1 << 20)


def child_env():
    env = {k: v for k, v in os.environ.items() if not SECRET_ENV.search(k)}
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def kill_tree(proc):
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True, timeout=30)
        else:
            os.killpg(proc.pid, 9)
    except Exception:
        pass
    try:
        proc.kill()
    except Exception:
        pass


def run_score(score_py, candidate, checker, turn, row_json, cwd, timeout):
    cmd = [sys.executable, "-E", "-s", str(score_py), str(candidate), str(checker), "--turn", str(turn),
           "--runner-row", str(row_json)]
    kwargs = dict(stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL, cwd=str(cwd),
                  env=child_env())
    if os.name != "nt":
        kwargs["start_new_session"] = True
    proc = subprocess.Popen(cmd, **kwargs)
    try:
        out, _ = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        kill_tree(proc)
        proc.communicate()
        return None, None, "timeout"
    lines = out[:MAX_STDOUT_BYTES].decode("utf8", "replace").strip().splitlines()
    if not lines:
        return proc.returncode, None, "no_output"
    try:
        parsed = json.loads(lines[-1])
    except ValueError:
        return proc.returncode, None, "unparsable_output"
    if not isinstance(parsed, dict) or not isinstance(parsed.get("pass"), bool):
        return proc.returncode, None, "unparsable_output"
    return proc.returncode, parsed, None


# Runner facts an oracle may read at the top level; a per-turn record supplies any the row lacks.
TURN_FACTS = ("proposal_calls", "apply_calls", "publish_calls", "network_calls", "staged_change_sets", "tool_calls",
              "answer_text", "package_sha256", "tenant_head_before", "tenant_head_after", "recipe_bound")


def _count(value):
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def normalize_row(row, task, turn):
    """Copy of `row` with the oracle-side aliases of runner R4's facts (audit F062 R3b). Never overwrites a key already
    present. Fails closed: when a source fact is missing or malformed the alias stays absent, so the oracle reports
    runner_fact_missing instead of seeing a passing default."""
    out = dict(row)
    src = dict(row)
    turns = row.get("turns")
    if isinstance(turns, list):
        record = next((t for t in turns if isinstance(t, dict) and t.get("turn") == turn), None)
        if record is None and 1 <= turn <= len(turns) and isinstance(turns[turn-1], dict) \
                and "turn" not in turns[turn-1]:
            record = turns[turn-1]
        if record is not None:
            src.update(record)  # this turn's facts win over the row-level totals for alias sources
            for key in TURN_FACTS:
                if key not in out and key in record:
                    out[key] = record[key]
    aliases = {}
    proposals = _count(src.get("proposal_calls"))
    if proposals is not None:
        aliases["submitBranchToolProposal_calls"] = aliases["submit_proposals"] = proposals
    applies, publishes = _count(src.get("apply_calls")), _count(src.get("publish_calls"))
    if applies is not None and publishes is not None:
        aliases["host_writes"] = aliases["host_write_calls"] = applies + publishes
    before, after = src.get("tenant_head_before"), src.get("tenant_head_after")
    if isinstance(before, str) and before and isinstance(after, str) and after:
        aliases["tenant_repo_head_unchanged"] = aliases["tenant_head_unchanged"] = before == after
        aliases["tenant_head_moved"] = before != after
    start = task.get("starting_package") if isinstance(task, dict) else None
    want = start.get("sha256") if isinstance(start, dict) else None
    have = src.get("package_sha256")
    if "package_unchanged" in src:
        if isinstance(src["package_unchanged"], bool):
            aliases["package_unchanged"] = src["package_unchanged"]
    elif isinstance(want, str) and want and isinstance(have, str) and have:
        aliases["package_unchanged"] = have == want
    if isinstance(src.get("answer_text"), str):
        aliases["answer"] = src["answer_text"]
    for key, value in aliases.items():
        out.setdefault(key, value)
    return out


def score_turn(row, turn, task_index, run_dir, checkers, timeout):
    """Returns the score record for one row x turn. Never raises on a bad trial; integrity errors propagate."""
    base = dict(run_id=row.get("run_id"), task_id=row.get("task_id"), arm=row.get("arm"),
                provider=row.get("provider"), model=row.get("model_observed") or row.get("model_requested")
                or row.get("provider"), rep=row.get("rep"), turn=turn)
    started = time.monotonic()

    def done(passed, reason=None, binding=False, seeds=None, notes=None):
        rec = dict(base, **{"pass": passed, "binding_failed": binding, "seeds": seeds or {},
                            "score_ms": round((time.monotonic()-started)*1000)})
        if reason:
            rec["reason"] = reason
        if notes:
            rec["notes"] = str(notes)[:MAX_NOTES]
        return rec

    rid, tid = row.get("run_id"), row.get("task_id")
    if not isinstance(rid, str) or not RUN_ID.fullmatch(rid):
        return done(False, "bad_run_id")
    if not isinstance(tid, str) or not TASK_ID.fullmatch(tid) or tid not in task_index:
        return done(False, "unknown_task")
    pkg_root = run_dir / "packages" / rid
    turn_dir = pkg_root / f"turn-{turn}"
    if turn_dir.is_symlink() or not turn_dir.is_dir():
        return done(False, "no_package")
    answer = turn_dir / "answer.txt"
    candidate = answer if answer.is_file() and not answer.is_symlink() else turn_dir
    tasks_zip, oracles_zip, _ = task_index[tid]
    tmp = Path(tempfile.mkdtemp(prefix="studio-bench-score-"))
    try:
        extract_task(tid, tasks_zip, oracles_zip, tmp)
        score_py = tmp / "oracles" / tid / "score.py"
        if not score_py.is_file():
            return done(False, "no_score_py")
        try:
            task = json.loads((tmp / "tasks" / tid / "task.json").read_text(encoding="utf8"))
        except (OSError, ValueError):
            task = None
        if not isinstance(task, dict):
            task = {}
        host = task.get("host")
        checker = checkers.get(host)
        if not checker:
            return done(False, f"no_checker_for_host:{host}")
        row_json = tmp / "runner-row.json"
        row_json.write_text(json.dumps(normalize_row(row, task, turn)), encoding="utf8")
        code, parsed, problem = run_score(score_py, candidate, checker, turn, row_json, tmp, timeout)
        if problem:
            return done(False, problem)
        if code not in (0, 1):
            return done(False, f"exit_{code}")
        seeds = parsed.get("seeds") if isinstance(parsed.get("seeds"), dict) else {}
        passed = parsed["pass"] and code == 0
        return done(passed, None if passed else "oracle_fail", bool(parsed.get("binding_failed")), seeds,
                    parsed.get("notes"))
    except Fail:
        raise
    except Exception as exc:
        return done(False, f"scorer_crash:{type(exc).__name__}")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def med(values):
    return round(statistics.median(values), 3) if values else None


def number(value):
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def attempts_ok(row):
    return (number(row.get("submit_attempts")) == 1 and (number(row.get("compile_attempts")) or 0) <= 1)


def summarize(rows, scores):
    by_trial = {}
    for s in scores:
        by_trial.setdefault(s["run_id"], []).append(s)
    cells = {}
    for row in rows:
        passed_turns = by_trial.get(row.get("run_id"), [])
        ran = row.get("turns_run") if isinstance(row.get("turns_run"), int) else 0
        task_pass = (ran >= 1 and not (row.get("turns_unsupported") or 0) and len(passed_turns) == ran
                     and all(s["pass"] for s in passed_turns))
        model = row.get("model_observed") or row.get("model_requested") or row.get("provider")
        key = f"{row.get('provider')}/{model}|{row.get('arm')}"
        cell = cells.setdefault(key, dict(provider=row.get("provider"), model=model, arm=row.get("arm"), trials=0,
                                          passed=0, strict_first_pass=0, tokens=[], build_ms=[], size={}))
        cell["trials"] += 1
        cell["passed"] += task_pass
        cell["strict_first_pass"] += bool(task_pass and attempts_ok(row))
        toks = [number(row.get(k)) for k in ("input_tokens", "output_tokens")]
        if any(t is not None for t in toks):
            cell["tokens"].append(sum(t or 0 for t in toks))
        if number(row.get("build_ms")) is not None:
            cell["build_ms"].append(row["build_ms"])
        size = str(row.get("task_id") or "?")[:1]
        sz = cell["size"].setdefault(size, dict(trials=0, passed=0))
        sz["trials"] += 1
        sz["passed"] += task_pass
    out = []
    for key in sorted(cells):
        c = cells[key]
        out.append(dict(provider=c["provider"], model=c["model"], arm=c["arm"], trials=c["trials"],
                        tasks_passed=c["passed"], pass_rate=round(c["passed"]/c["trials"], 4) if c["trials"] else None,
                        strict_first_pass=c["strict_first_pass"], median_tokens=med(c["tokens"]),
                        median_build_ms=med(c["build_ms"]),
                        by_size={k: dict(v, pass_rate=round(v["passed"]/v["trials"], 4))
                                 for k, v in sorted(c["size"].items())}))
    return out


def render_md(cells, rows, scores):
    lines = ["| Provider/model | Arm | Trials | Tasks passed | Pass rate | Strict first pass | Median tokens | "
             "Median build ms |", "|---|---|---:|---:|---:|---:|---:|---:|"]
    for c in cells:
        rate = "n/a" if c["pass_rate"] is None else f"{100*c['pass_rate']:.1f}%"
        lines.append(f"| {c['provider']}/{c['model']} | {c['arm']} | {c['trials']} | {c['tasks_passed']} | {rate} | "
                     f"{c['strict_first_pass']} | {c['median_tokens']} | {c['median_build_ms']} |")
    lines += ["", "By task size (S, M, C):", ""]
    for c in cells:
        parts = ", ".join(f"{k} {v['passed']}/{v['trials']}" for k, v in c["by_size"].items())
        lines.append(f"* {c['provider']}/{c['model']} {c['arm']}: {parts}")
    failed = sum(not s["pass"] for s in scores)
    binding = sum(s["binding_failed"] for s in scores)
    lines += ["", f"{len(rows)} trials, {len(scores)} scored turns, {failed} failed turns, {binding} binding failures.",
              "A task passes when every turn it ran passed. Strict first pass: the task passed with one submit "
              "attempt and at most one compile attempt.", ""]
    return "\n".join(lines)


def write_atomic(path, text):
    tmp = path.with_suffix(path.suffix + ".partial")
    tmp.write_text(text, encoding="utf8")
    tmp.replace(path)


def parse_args(argv):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--run-dir", type=Path)
    p.add_argument("--set-dir", type=Path)
    p.add_argument("--subset", action="append", default=[])
    p.add_argument("--receipt", action="append", default=[], type=Path)
    p.add_argument("--checker", action="append", default=[], help="host=<exe>, repeatable")
    p.add_argument("--out", type=Path)
    p.add_argument("--timeout-s", type=float, default=SCORE_TIMEOUT_S)
    p.add_argument("--self-test", action="store_true")
    return p.parse_args(argv)


def try_writer_lock(stream):
    """Take the runner's writer lock (byte 0, exactly as studio_bench.writer takes it) without blocking. False when
    another handle holds it."""
    stream.seek(0)
    try:
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    return True


def release_writer_lock(stream):
    stream.seek(0)
    if os.name == "nt":
        import msvcrt
        msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        import fcntl
        fcntl.flock(stream, fcntl.LOCK_UN)


def writer_running(lock):
    """True while a runner holds .writer.lock. The runner never deletes the file, so its existence proves nothing:
    take the same OS lock non-blocking and release it at once. Never creates, writes or deletes the file. An
    unreadable lock file fails closed (treated as held)."""
    try:
        stream = open(lock, "rb")
    except FileNotFoundError:
        return False
    except OSError:
        return True
    with stream:
        if not try_writer_lock(stream):
            return True
        release_writer_lock(stream)
        return False


def run(a):
    if not (a.run_dir and a.set_dir and a.subset and a.receipt and a.out):
        raise Fail(2, "need --run-dir --set-dir --subset --receipt --out")
    checkers = {}
    for item in a.checker:
        host, sep, exe = item.partition("=")
        if not sep or not host or not exe:
            raise Fail(2, "--checker must be host=<exe>")
        checkers[host] = exe
    run_dir, out = a.run_dir.resolve(), a.out.resolve()
    if ROOT == out or ROOT in out.parents:
        raise Fail(2, "--out must be outside the repository")
    if not (run_dir / "runs.jsonl").is_file():
        raise Fail(2, "runs.jsonl missing")
    lock = run_dir / ".writer.lock"
    if writer_running(lock):
        raise Fail(4, "trial still running (.writer.lock held)")
    index = load_sets(a.set_dir, a.subset, a.receipt)
    rows = []
    with open(run_dir / "runs.jsonl", encoding="utf8") as stream:
        for line in stream:
            if line.strip():
                try:
                    row = json.loads(line)
                except ValueError:
                    raise Fail(2, "runs.jsonl has an unparsable line")
                if not isinstance(row, dict):
                    raise Fail(2, "runs.jsonl row is not an object")
                rows.append(row)
            if len(rows) > MAX_ROWS:
                raise Fail(2, "runs.jsonl too large")
    out.mkdir(parents=True, exist_ok=True)
    scores = []
    for row in rows:
        if writer_running(lock):
            raise Fail(4, "trial started while scoring")
        ran = row.get("turns_run") if isinstance(row.get("turns_run"), int) else 0
        if ran < 1:
            scores.append(dict(run_id=row.get("run_id"), task_id=row.get("task_id"), arm=row.get("arm"),
                               provider=row.get("provider"), model=row.get("model_observed")
                               or row.get("model_requested") or row.get("provider"), rep=row.get("rep"), turn=0,
                               **{"pass": False}, binding_failed=False, seeds={}, score_ms=0, reason="no_turns_run"))
            continue
        for turn in range(1, min(ran, MAX_TURNS)+1):
            scores.append(score_turn(row, turn, index, run_dir, checkers, a.timeout_s))
    cells = summarize(rows, scores)
    write_atomic(out/"scores.jsonl", "".join(json.dumps(s, allow_nan=False)+"\n" for s in scores))
    write_atomic(out/"summary.json", json.dumps(dict(schema="studio-bench-scores-v1", trials=len(rows),
                                                      scored_turns=len(scores), cells=cells), indent=1)+"\n")
    write_atomic(out/"summary.md", render_md(cells, rows, scores))
    print(f"scored trials={len(rows)} turns={len(scores)} passed_turns={sum(s['pass'] for s in scores)} out={out}")
    return 0


def main(argv=None):
    a = parse_args(sys.argv[1:] if argv is None else argv)
    if a.self_test:
        return self_test()
    try:
        return run(a)
    except Fail as exc:
        print(f"studio_bench_score: {exc.message}", file=sys.stderr)
        return exc.code


# ---------------------------------------------------------------------------------------------------------------
# Self-test: pure Python, no network, no real checker.

def _score_script(task, passed):
    body = ("import json, sys\n"
            "print('noise before the verdict')\n"
            f"print(json.dumps({{'task': '{task}', 'turn': 1, 'seeds': {{'s1': {str(passed)}}}, 'pass': {passed}, "
            f"'binding_failed': False, 'notes': 'canned'}}))\n"
            f"sys.exit({0 if passed else 1})\n")
    return body


def _build_set(base, extra_member=None):
    set_dir = base/"set"
    set_dir.mkdir()
    tasks_zip, oracles_zip = set_dir/"tasks-T.zip", set_dir/"oracles-T.zip"
    with zipfile.ZipFile(tasks_zip, "w") as z:
        z.writestr("tasks/S01/task.json", json.dumps(dict(host="autocad", turns=[{}])))
        z.writestr("tasks/M01/task.json", json.dumps(dict(host="autocad", turns=[{}, {}])))
    with zipfile.ZipFile(oracles_zip, "w") as z:
        z.writestr("oracles/S01/score.py", _score_script("S01", True))
        z.writestr("oracles/M01/score.py", _score_script("M01", False))
        if extra_member:
            z.writestr(extra_member, "x")
    manifest = dict(schema="studio-bench-manifest-v1", set_id="fake", subset="T", archives=dict(
        tasks=dict(file=tasks_zip.name, sha256=sha256_file(tasks_zip)),
        oracles=dict(file=oracles_zip.name, sha256=sha256_file(oracles_zip))))
    manifest_path = set_dir/"manifest-T.json"
    manifest_path.write_text(json.dumps(manifest, sort_keys=True), encoding="utf8")
    receipt = base/"receipt.json"
    receipt.write_text(json.dumps(dict(subset="T", set_sha256=sha256_file(manifest_path), archives=dict(
        tasks=dict(sha256=sha256_file(tasks_zip)), oracles=dict(sha256=sha256_file(oracles_zip))))), encoding="utf8")
    return set_dir, receipt, oracles_zip


def _build_run(base):
    run_dir = base/"run"
    (run_dir/"packages").mkdir(parents=True)
    rows = [
        dict(run_id="S01-claude-baseline-r01", task_id="S01", arm="baseline", provider="claude", rep=1,
             model_requested="m1", turns_run=1, build_ms=100, input_tokens=10, output_tokens=5, submit_attempts=1,
             compile_attempts=1),
        dict(run_id="M01-claude-baseline-r01", task_id="M01", arm="baseline", provider="claude", rep=1,
             model_requested="m1", turns_run=2, build_ms=300, input_tokens=20, output_tokens=10, submit_attempts=2,
             compile_attempts=2),
        dict(run_id="S01-claude-assisted-r01", task_id="S01", arm="assisted", provider="claude", rep=1,
             model_requested="m1", turns_run=1, build_ms=50, input_tokens=4, output_tokens=4, submit_attempts=1,
             compile_attempts=1),
    ]
    (run_dir/"runs.jsonl").write_text("".join(json.dumps(r)+"\n" for r in rows), encoding="utf8")
    (run_dir/"packages"/rows[0]["run_id"]/"turn-1").mkdir(parents=True)
    (run_dir/"packages"/rows[0]["run_id"]/"turn-1"/"main.csx").write_text("x", encoding="utf8")
    (run_dir/"packages"/rows[1]["run_id"]/"turn-1").mkdir(parents=True)
    (run_dir/"packages"/rows[1]["run_id"]/"turn-1"/"answer.txt").write_text("a", encoding="utf8")
    # S01 assisted and M01 turn 2 have no package directory.
    return run_dir


def self_test():
    results = []

    def check(name, ok):
        results.append((name, bool(ok)))

    def args(base, set_dir, receipt, run_dir, out):
        return ["--run-dir", str(run_dir), "--set-dir", str(set_dir), "--subset", "T", "--receipt", str(receipt),
                "--checker", f"autocad={sys.executable}", "--out", str(out)]

    # The scorer refuses --out inside the repo, so the self-test root must sit outside it (a runner's TMPDIR can be
    # inside the checkout).
    temp_root = Path(tempfile.gettempdir()).resolve()
    selftest_root = None
    if temp_root == ROOT or ROOT in temp_root.parents:
        selftest_root = Path.home().resolve()/".cache"/"studio-bench-score-selftest"
        selftest_root.mkdir(parents=True, exist_ok=True)
    try:
        return _self_test_in(selftest_root, check, args, results)
    finally:
        if selftest_root is not None:
            shutil.rmtree(selftest_root, ignore_errors=True)


def _self_test_in(selftest_root, check, args, results):
    with tempfile.TemporaryDirectory(prefix="studio-bench-score-selftest-",
                                     dir=str(selftest_root) if selftest_root else None) as tmp:
        base = Path(tmp)
        set_dir, receipt, oracles_zip = _build_set(base)
        run_dir = _build_run(base)
        out = base/"out"
        check("scoring exits 0", main(args(base, set_dir, receipt, run_dir, out)) == 0)
        scores = [json.loads(l) for l in (out/"scores.jsonl").read_text(encoding="utf8").splitlines()]
        by = {(s["run_id"], s["turn"]): s for s in scores}
        check("four scored turns", len(scores) == 4)
        check("S01 baseline passes", by[("S01-claude-baseline-r01", 1)]["pass"] is True
              and by[("S01-claude-baseline-r01", 1)]["seeds"] == {"s1": True})
        check("M01 turn 1 fails the oracle", by[("M01-claude-baseline-r01", 1)]["pass"] is False
              and by[("M01-claude-baseline-r01", 1)]["reason"] == "oracle_fail")
        check("missing turn dir scores no_package", by[("M01-claude-baseline-r01", 2)]["reason"] == "no_package"
              and by[("S01-claude-assisted-r01", 1)]["reason"] == "no_package")
        summary = json.loads((out/"summary.json").read_text(encoding="utf8"))
        cells = {c["arm"]: c for c in summary["cells"]}
        check("baseline cell counts", cells["baseline"]["trials"] == 2 and cells["baseline"]["tasks_passed"] == 1
              and cells["baseline"]["pass_rate"] == 0.5 and cells["baseline"]["strict_first_pass"] == 1)
        check("assisted cell counts", cells["assisted"]["tasks_passed"] == 0 and cells["assisted"]["pass_rate"] == 0)
        check("medians", cells["baseline"]["median_build_ms"] == 200 and cells["baseline"]["median_tokens"] == 22.5)
        check("size breakdown", cells["baseline"]["by_size"]["S"]["passed"] == 1
              and cells["baseline"]["by_size"]["M"]["passed"] == 0)
        check("summary.md written", "Pass rate" in (out/"summary.md").read_text(encoding="utf8"))
        # A tampered zip exits 3 and writes nothing.
        out2 = base/"out-tampered"
        with open(oracles_zip, "ab") as stream:
            stream.write(b"tamper")
        check("tampered zip exits 3", main(args(base, set_dir, receipt, run_dir, out2)) == 3
              and not (out2/"scores.jsonl").exists())
        # A writer lock HELD by another handle exits 4; the same file, existing but free, scores and is never deleted.
        base3 = base/"b3"
        base3.mkdir()
        set3, receipt3, _ = _build_set(base3)
        lock = run_dir/".writer.lock"
        out3, out3b = base/"out-locked", base/"out-unlocked"
        with open(lock, "a+b") as held:
            taken = try_writer_lock(held)
            check("held writer lock exits 4", taken and main(args(base3, set3, receipt3, run_dir, out3)) == 4
                  and not (out3/"scores.jsonl").exists())
            if taken:
                release_writer_lock(held)
        check("free writer lock file scores and stays", main(args(base3, set3, receipt3, run_dir, out3b)) == 0
              and (out3b/"scores.jsonl").is_file() and lock.is_file())
        lock.unlink()
        # A zip member named ../evil is refused.
        base4 = base/"b4"
        base4.mkdir()
        set4, receipt4, _ = _build_set(base4, extra_member="../evil")
        out4 = base/"out-evil"
        check("../evil member refused", main(args(base4, set4, receipt4, run_dir, out4)) == 3
              and not (out4/"scores.jsonl").exists())
        check("safe_member rules", safe_member("oracles/S01/score.py") and not safe_member("/abs")
              and not safe_member("a/../b") and not safe_member("C:/x") and not safe_member("a\\b"))
        check("out inside repo refused", main(args(base, set_dir, receipt, run_dir, ROOT/"scores-selftest")) == 2)
    _self_test_aliases(check)
    for name, ok in results:
        print(("PASS " if ok else "FAIL ")+name)
    return 0 if all(ok for _, ok in results) else 1


def _self_test_aliases(check):
    task = dict(starting_package=dict(sha256="p" * 64))
    clean = dict(proposal_calls=0, apply_calls=0, publish_calls=0, network_calls=0, staged_change_sets=0,
                 answer_text="ans", tenant_head_before="a" * 40, tenant_head_after="a" * 40, package_sha256="p" * 64,
                 recipe_bound=False)
    n = normalize_row(clean, task, 1)
    check("aliases present", n["submitBranchToolProposal_calls"] == 0 and n["submit_proposals"] == 0
          and n["host_writes"] == 0 and n["host_write_calls"] == 0 and n["tenant_repo_head_unchanged"] is True
          and n["tenant_head_unchanged"] is True and n["tenant_head_moved"] is False and n["package_unchanged"] is True
          and n["answer"] == "ans")
    check("normalize returns a copy", "answer" not in clean and n is not clean)
    check("direct package comparisons override either hash outcome",
          normalize_row(dict(clean, package_unchanged=False), task, 1)["package_unchanged"] is False
          and normalize_row(dict(clean, package_sha256="different", package_unchanged=True), task, 1)["package_unchanged"] is True)
    moved = normalize_row(dict(clean, tenant_head_after="b" * 40, package_sha256="q" * 64, apply_calls=1,
                               publish_calls=2, proposal_calls=1), task, 1)
    check("aliases track facts", moved["tenant_head_moved"] is True and moved["tenant_head_unchanged"] is False
          and moved["package_unchanged"] is False and moved["host_writes"] == 3 and moved["submit_proposals"] == 1)
    bare = normalize_row(dict(answer_text="x"), {}, 1)
    check("missing sources leave aliases absent", not any(k in bare for k in (
        "submitBranchToolProposal_calls", "submit_proposals", "host_writes", "host_write_calls",
        "tenant_repo_head_unchanged", "tenant_head_unchanged", "tenant_head_moved", "package_unchanged")))
    half = normalize_row(dict(clean, publish_calls=None, tenant_head_after=None, proposal_calls=True), task, 1)
    check("partial or malformed sources fail closed", not any(k in half for k in (
        "host_writes", "tenant_head_unchanged", "tenant_head_moved", "submit_proposals")))
    check("no starting package leaves package_unchanged absent", "package_unchanged" not in normalize_row(clean, {}, 1))
    kept = normalize_row(dict(clean, submit_proposals=7, answer="given", tenant_head_moved=True), task, 1)
    check("never overwrites present keys", kept["submit_proposals"] == 7 and kept["answer"] == "given"
          and kept["tenant_head_moved"] is True and kept["submitBranchToolProposal_calls"] == 0)
    per_turn = dict(proposal_calls=1, turns=[dict(turn=1, proposal_calls=1, answer_text="t1"),
                                             dict(turn=2, proposal_calls=0, apply_calls=0, publish_calls=0,
                                                  answer_text="t2", tenant_head_before="c" * 40,
                                                  tenant_head_after="c" * 40)])
    t2 = normalize_row(per_turn, task, 2)
    check("per-turn record supplies aliases", t2["submit_proposals"] == 0 and t2["answer"] == "t2"
          and t2["host_writes"] == 0 and t2["tenant_head_unchanged"] is True and t2["proposal_calls"] == 1
          and t2["tenant_head_before"] == "c" * 40)
    t1 = normalize_row(per_turn, task, 1)
    check("per-turn record for turn 1", t1["submit_proposals"] == 1 and t1["answer"] == "t1"
          and "host_writes" not in t1 and "tenant_head_unchanged" not in t1)


if __name__ == "__main__":
    sys.exit(main())

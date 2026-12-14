#!/usr/bin/env python3
"""Hard-ceiling anti-regrowth CI guard for repository test files.

Runs on pull requests only (``CODEBUILD_WEBHOOK_EVENT=PULL_REQUEST*``).
Fails if a PR adds (``A``) any new test file that leaves the total tracked
test file count in the repository above ``MAX_TEST_FILES`` (75), or adds or
modifies (``A``/``M``) a test file while the total tracked test bytes exceed
``MAX_TEST_BYTES``.

Policy (``rules/test-invariants-only.md``):
  - Permanent CI tests protect invariants only (auth/RBAC/tenancy/secrets,
    billing/metering/quotas, migrations/state integrity, build/boot smoke).
  - Append new invariant cases to an existing core test file, or delete an
    obsolete test file in the same PR so the repo stays at or below 75.

Kill switch: set ``LEAF_TEST_REGROWTH_OFF=1`` to bypass cleanly (exit 0).
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from typing import Mapping, Sequence

MAX_TEST_FILES = 75
# Tracked test bytes after the 12-14 invariant restore (1,921,331) plus 10 percent.
MAX_TEST_BYTES = 2_113_465

_PY_TEST_RE = re.compile(r"^(?:test_.+|.+_test)\.py$")
_JS_TEST_RE = re.compile(r"\.(?:test|spec)\.(?:[cm]?[jt]sx?)$")
_EXCLUDED_PREFIXES = ("vendor/", "tools/xbench/")
_EXCLUDED_EXACT = frozenset({
    "scripts/ci/test_hygiene_check.py",
})
_EXCLUDED_BASENAMES = frozenset({
    "conftest.py",
    "__init__.py",
    "setup.ts",
    "setup.js",
})
_KILL_SWITCH_TRUTHY = frozenset({"1", "true", "yes", "on"})


def normalize_posix_path(path: str) -> str:
    text = path.replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    return text


def is_test_file(path: str) -> bool:
    """Return True if ``path`` is a tracked repository test file."""
    posix = normalize_posix_path(path)
    if not posix or posix in _EXCLUDED_EXACT:
        return False
    if any(posix.startswith(prefix) for prefix in _EXCLUDED_PREFIXES):
        return False
    if "/fixtures/" in posix or "/helpers/" in posix:
        return False
    name = posix.rsplit("/", 1)[-1]
    if name in _EXCLUDED_BASENAMES:
        return False
    return bool(_PY_TEST_RE.match(name) or _JS_TEST_RE.search(name))


def evaluate(
    tracked_files: Sequence[str],
    added_files: Sequence[str],
    *,
    max_files: int = MAX_TEST_FILES,
    file_sizes: Mapping[str, int] | None = None,
    changed_files: Sequence[str] = (),
    max_bytes: int = MAX_TEST_BYTES,
) -> dict:
    """Pure policy decision: fail iff PR adds a test file pushing total > file ceiling,
    or adds/modifies a test file while total test bytes > byte ceiling."""
    all_tests = sorted(p for p in (normalize_posix_path(f) for f in tracked_files) if is_test_file(p))
    added_tests = sorted(p for p in (normalize_posix_path(f) for f in added_files) if is_test_file(p))
    changed_tests = sorted(p for p in (normalize_posix_path(f) for f in changed_files) if is_test_file(p))
    total = len(all_tests)
    exceeded = bool(added_tests) and total > max_files
    total_bytes = None
    bytes_exceeded = False
    if file_sizes is not None:
        sizes = {normalize_posix_path(k): v for k, v in file_sizes.items()}
        total_bytes = sum(sizes.get(p, 0) for p in all_tests)
        bytes_exceeded = bool(changed_tests) and total_bytes > max_bytes
    return {
        "status": "fail" if exceeded or bytes_exceeded else "pass",
        "total_test_files": total,
        "max_test_files": max_files,
        "added_test_files": added_tests,
        "over_by": max(0, total - max_files),
        "total_test_bytes": total_bytes,
        "max_test_bytes": max_bytes,
        "changed_test_files": changed_tests,
        "bytes_over_by": max(0, (total_bytes or 0) - max_bytes),
    }


def _git(repo_root: Path, *args: str) -> subprocess.CompletedProcess[str] | None:
    try:
        proc = subprocess.run(
            ["git", "--no-replace-objects", *args],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return proc if proc.returncode == 0 else None


def detect_base_ref(repo_root: Path, explicit_base: str | None = None) -> str | None:
    if explicit_base:
        if _git(repo_root, "rev-parse", "--verify", "--quiet", explicit_base) is not None:
            return explicit_base
        return None
    for candidate in ("origin/main", "main", "HEAD~1"):
        if _git(repo_root, "rev-parse", "--verify", "--quiet", candidate) is not None:
            return candidate
    return None


def list_tracked_files(repo_root: Path) -> list[str]:
    proc = _git(repo_root, "ls-files")
    if proc is None:
        raise RuntimeError("git ls-files failed")
    return [line for line in proc.stdout.splitlines() if line.strip()]


def tracked_file_sizes(repo_root: Path, tracked_files: Sequence[str]) -> dict[str, int]:
    """On-disk byte size of each tracked test file (missing files count as 0)."""
    sizes: dict[str, int] = {}
    for path in tracked_files:
        posix = normalize_posix_path(path)
        if is_test_file(posix):
            try:
                sizes[posix] = (repo_root / posix).stat().st_size
            except OSError:
                sizes[posix] = 0
    return sizes


def list_added_files(
    repo_root: Path, base_ref: str | None = None, diff_filter: str = "A",
) -> tuple[str | None, list[str]]:
    resolved = detect_base_ref(repo_root, base_ref)
    if resolved is None:
        return None, []
    mb = _git(repo_root, "merge-base", resolved, "HEAD")
    anchor = mb.stdout.strip() if mb is not None and mb.stdout.strip() else None
    diff = None
    if anchor:
        diff = _git(repo_root, "diff", "--name-status", f"--diff-filter={diff_filter}", "--no-renames",
                    anchor, "HEAD")
    if diff is None:
        diff = _git(repo_root, "diff", "--name-status", f"--diff-filter={diff_filter}", "--no-renames",
                    f"{resolved}...HEAD")
    if diff is None:
        return resolved, []
    added: list[str] = []
    for line in diff.stdout.splitlines():
        parts = line.split("\t", 1)
        if len(parts) == 2 and parts[0][:1] in diff_filter:
            added.append(parts[1].strip())
    return resolved, added


def is_pr_event(env: Mapping[str, str] | None = None) -> bool:
    source = os.environ if env is None else env
    return source.get("CODEBUILD_WEBHOOK_EVENT", "").startswith("PULL_REQUEST")


def is_disabled(env: Mapping[str, str] | None = None) -> bool:
    source = os.environ if env is None else env
    return source.get("LEAF_TEST_REGROWTH_OFF", "").strip().lower() in _KILL_SWITCH_TRUTHY


def _self_test() -> int:
    base_74 = [f"server/tests/test_inv_{i}.py" for i in range(74)]
    base_75 = base_74 + ["web/src/auth/login.test.js"]
    base_76 = base_75 + ["harness/test/newFeature.test.ts"]

    # 1. Adding a test file that stays at <= 75 passes.
    r1 = evaluate(base_75, ["web/src/auth/login.test.js"], max_files=75)
    assert r1["status"] == "pass" and r1["total_test_files"] == 75, r1

    # 2. Adding a test file pushing total > 75 fails.
    r2 = evaluate(base_76, ["harness/test/newFeature.test.ts"], max_files=75)
    assert r2["status"] == "fail" and r2["total_test_files"] == 76 and r2["over_by"] == 1, r2

    # 3. PR that does NOT add any test file (even if repo > 75) passes.
    r3 = evaluate(base_76, ["server/app.py"], max_files=75)
    assert r3["status"] == "pass" and r3["added_test_files"] == [], r3

    # 4. Exclusions (vendor, xbench, conftest, fixtures, hygiene script) are not counted.
    noise = [
        "vendor/assistant-contract/test/schema.test.ts",
        "tools/xbench/tests/x07_bridge.cjs",
        "server/tests/conftest.py",
        "server/tests/fixtures/test_sample.py",
        "scripts/ci/test_hygiene_check.py",
    ]
    r4 = evaluate(base_75 + noise, noise, max_files=75)
    assert r4["status"] == "pass" and r4["total_test_files"] == 75 and r4["added_test_files"] == [], r4

    # 5. Touching a test file while total test bytes exceed the byte ceiling fails;
    #    the same tree passes when the PR touches no test file or stays under it.
    sizes = {p: 100 for p in base_75}
    r5 = evaluate(base_75, [], file_sizes=sizes, changed_files=[base_74[0]], max_bytes=7_499)
    assert r5["status"] == "fail" and r5["total_test_bytes"] == 7_500 and r5["bytes_over_by"] == 1, r5
    r6 = evaluate(base_75, [], file_sizes=sizes, changed_files=["server/app.py"], max_bytes=7_499)
    assert r6["status"] == "pass", r6
    r7 = evaluate(base_75, [], file_sizes=sizes, changed_files=[base_74[0]], max_bytes=7_500)
    assert r7["status"] == "pass", r7

    print("test-regrowth-guard: self-test PASS (7 assertions)")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Fail PRs that add new test files pushing total repo test files above the ceiling.",
    )
    parser.add_argument("--base", default=None, help="Git base ref to diff against (default: origin/main).")
    parser.add_argument("--repo-root", default=None, help="Repository root directory.")
    parser.add_argument("--max-files", type=int, default=MAX_TEST_FILES, help=f"Hard ceiling (default: {MAX_TEST_FILES}).")
    parser.add_argument("--max-bytes", type=int, default=MAX_TEST_BYTES,
                        help=f"Hard byte ceiling (default: {MAX_TEST_BYTES}).")
    parser.add_argument("--force", action="store_true", help="Run even outside PULL_REQUEST* webhook events.")
    parser.add_argument("--self-test", action="store_true", help="Run built-in unit self-test and exit.")
    parser.add_argument("--json", action="store_true", help="Emit JSON result.")
    args = parser.parse_args(list(argv) if argv is not None else None)

    if args.self_test:
        return _self_test()

    if is_disabled():
        if args.json:
            print(json.dumps({"status": "disabled"}))
        else:
            print("test-regrowth-guard: disabled via LEAF_TEST_REGROWTH_OFF=1")
        return 0

    if not args.force and not is_pr_event():
        event = os.environ.get("CODEBUILD_WEBHOOK_EVENT", "none")
        if args.json:
            print(json.dumps({"status": "skipped", "event": event}))
        else:
            print(f"test-regrowth-guard: skipped (non-PR event: {event})")
        return 0

    repo_root = Path(args.repo_root).resolve() if args.repo_root else Path(__file__).resolve().parents[2]
    tracked = list_tracked_files(repo_root)
    resolved_base, added = list_added_files(repo_root, args.base)
    _, changed = list_added_files(repo_root, args.base, diff_filter="AM")
    result = evaluate(tracked, added, max_files=args.max_files,
                      file_sizes=tracked_file_sizes(repo_root, tracked), changed_files=changed,
                      max_bytes=args.max_bytes)
    result["base"] = resolved_base

    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True))
        return 1 if result["status"] == "fail" else 0

    total = result["total_test_files"]
    ceiling = result["max_test_files"]
    added_tests = result["added_test_files"]
    total_bytes = result["total_test_bytes"]
    byte_ceiling = result["max_test_bytes"]
    if result["status"] == "pass":
        print(
            f"test-regrowth-guard: PASS (total={total}/{ceiling}, bytes={total_bytes}/{byte_ceiling}, "
            f"added={len(added_tests)}, base={resolved_base or 'none'})"
        )
        return 0

    if result["bytes_over_by"] and result["changed_test_files"]:
        print(
            f"test-regrowth-guard: FAIL: PR adds or modifies {len(result['changed_test_files'])} test file(s) "
            f"while tracked test bytes are {total_bytes} (hard ceiling: {byte_ceiling}, "
            f"over by {result['bytes_over_by']}). Trim or delete obsolete tests in this PR "
            "(see rules/test-invariants-only.md).",
            file=sys.stderr,
        )
        if not (added_tests and total > ceiling):
            return 1

    print(
        f"test-regrowth-guard: FAIL — PR added {len(added_tests)} new test file(s), "
        f"pushing total tracked test files to {total} (hard ceiling: {ceiling}, over by {result['over_by']}).",
        file=sys.stderr,
    )
    for path in added_tests:
        print(f"  + {path}", file=sys.stderr)
    print(
        "  Action required: append real invariant cases to an existing invariant test file "
        "or delete an obsolete test file in this PR so total test files stay <= "
        f"{ceiling} (see rules/test-invariants-only.md).",
        file=sys.stderr,
    )
    return 1


if __name__ == "__main__":
    raise SystemExit(main())

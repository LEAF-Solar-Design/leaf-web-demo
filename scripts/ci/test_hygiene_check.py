#!/usr/bin/env python3
"""Static PR-diff test-hygiene gate for Studio (`leaf-web-demo`).

Inspects ONLY added lines in a git diff (or all lines of explicit `--files`
targets) and fails closed on concrete test-efficiency anti-patterns unless the
offending line (or the line immediately above it) carries an explicit
`# perf-allow: <reason>` or `// perf-allow: <reason>` annotation.

Anti-patterns checked:
  1. Python test files (`**/test_*.py`, `**/*_test.py`):
     - `time.sleep(<secs > 0.1>)` (or `sleep(<secs > 0.1>)` imported from `time`)
     - `*.reset_pool()` or `CREATE SCHEMA` / `DROP SCHEMA` inside per-test
       functions or function-scoped fixtures (module/package/session-scoped
       fixtures and `conftest.py` helpers are allowed)
     - `*.rglob("*.py")` / `*.rglob("**/*.py")` inside feature test files
       (excluding explicit allowlisted repo-wide contract tests)
  2. Playwright specs (`web/e2e/**/*.spec.*`):
     - `waitForTimeout(<ms > 300>)`
  3. Any Python file (`*.py`, excluding allowlisted files if any):
     - `.read(<bytes >= 16 MiB>)` (including constant expressions such as
       `16 * 1024 * 1024`, `32 << 20`, or module-level constant aliases)

Kill switch: set `LEAF_TEST_HYGIENE_OFF=1` to bypass cleanly (exit 0).
"""
from __future__ import annotations

import argparse
import ast
from dataclasses import asdict, dataclass
import fnmatch
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from typing import Iterable, Mapping, Sequence

SLEEP_THRESHOLD_S = 0.1
WAIT_FOR_TIMEOUT_THRESHOLD_MS = 300.0
LARGE_READ_THRESHOLD_BYTES = 16 * 1024 * 1024  # 16 MiB (16777216 bytes)

# Explicit allowlist of repo-wide contract / static tests that legitimately walk
# Python source trees with `rglob("*.py")`.
RGLOB_PY_ALLOWLIST: frozenset[str] = frozenset({
    "platform/tests/test_soft_delete_guard_static.py",
    "scripts/ci/tests/test_read_audit.py",
    "scripts/test_gate_runner.py",
    "server/tests/test_no_da_imports_static.py",
    "server/tests/test_postgres_container_wiring.py",
    "server/tests/test_task_local_state_authority_gate.py",
})

# File-level allowlist for `.read(>= 16 MiB)` (empty by default; prefer inline
# `# perf-allow: <reason>` on the specific call).
LARGE_READ_ALLOWLIST: frozenset[str] = frozenset()

_PERF_ALLOW_RE = re.compile(r"(?:#|//)\s*perf-allow:\s*\S")
_SCHEMA_DDL_RE = re.compile(r"\b(?:CREATE|DROP)\s+SCHEMA\b", re.IGNORECASE)
_RGLOB_PY_PATTERN_RE = re.compile(r"^\*+(?:/\*+)*\.py$")
_HUNK_HEADER_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")
_WAIT_FOR_TIMEOUT_RE = re.compile(r"\.waitForTimeout\s*\(\s*((?:[^()]|\([^()]*\))+?)\s*\)")
_JS_SCALED_CALL_RE = re.compile(r"^scaled\s*\(\s*(.+?)\s*\)$")
_JS_NUM_EXPR_RE = re.compile(r"^[0-9_.\s+\-*/()]+$")
_FALLBACK_SLEEP_RE = re.compile(r"\btime\.sleep\s*\(\s*([0-9_]+(?:\.[0-9_]+)?)\s*\)")

_MODULE_OR_HIGHER_SCOPES = frozenset({"module", "package", "session"})
_KILL_SWITCH_TRUTHY = frozenset({"1", "true", "yes", "on"})


@dataclass(frozen=True)
class Violation:
    path: str
    lineno: int
    rule: str
    message: str
    line_text: str


def normalize_posix_path(path: str | Path, repo_root: Path | None = None) -> str:
    raw = Path(path)
    if repo_root is not None:
        try:
            rel = raw.resolve().relative_to(repo_root.resolve())
            return rel.as_posix()
        except ValueError:
            pass
    text = str(path).replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    return text


def is_python_file(posix_path: str) -> bool:
    return posix_path.endswith(".py")


def is_python_test_file(posix_path: str) -> bool:
    name = posix_path.rsplit("/", 1)[-1]
    return fnmatch.fnmatch(name, "test_*.py") or fnmatch.fnmatch(name, "*_test.py")


def is_playwright_spec_file(posix_path: str) -> bool:
    if not (posix_path.startswith("web/e2e/") or "/web/e2e/" in posix_path):
        return False
    name = posix_path.rsplit("/", 1)[-1]
    return ".spec." in name


def has_perf_allow(lines: Sequence[str], lineno: int) -> bool:
    """True if 1-based `lineno` or the line immediately above has perf-allow."""
    if 1 <= lineno <= len(lines) and _PERF_ALLOW_RE.search(lines[lineno - 1]):
        return True
    if 2 <= lineno <= len(lines) and _PERF_ALLOW_RE.search(lines[lineno - 2]):
        return True
    return False


def _line_is_added(lineno: int, added_lines: set[int] | None) -> bool:
    return added_lines is None or lineno in added_lines


def _eval_numeric_ast(
    node: ast.AST,
    constants: Mapping[str, float] | None = None,
    *,
    depth: int = 0,
) -> float | None:
    """Safely evaluate a constant numeric Python AST expression."""
    if depth > 16:
        return None
    if isinstance(node, ast.Constant):
        if isinstance(node.value, bool):
            return None
        if isinstance(node.value, (int, float)):
            return float(node.value)
        return None
    if isinstance(node, ast.Name) and constants is not None:
        return constants.get(node.id)
    if isinstance(node, ast.UnaryOp):
        operand = _eval_numeric_ast(node.operand, constants, depth=depth + 1)
        if operand is None:
            return None
        if isinstance(node.op, ast.UAdd):
            return +operand
        if isinstance(node.op, ast.USub):
            return -operand
        return None
    if isinstance(node, ast.BinOp):
        left = _eval_numeric_ast(node.left, constants, depth=depth + 1)
        right = _eval_numeric_ast(node.right, constants, depth=depth + 1)
        if left is None or right is None:
            return None
        if isinstance(node.op, ast.Add):
            return left + right
        if isinstance(node.op, ast.Sub):
            return left - right
        if isinstance(node.op, ast.Mult):
            return left * right
        if isinstance(node.op, ast.Div):
            return None if right == 0 else left / right
        if isinstance(node.op, ast.FloorDiv):
            return None if right == 0 else float(int(left) // int(right))
        if isinstance(node.op, ast.Pow):
            if abs(right) > 40 or abs(left) > 10_000:
                return None
            return float(left ** right)
        if isinstance(node.op, ast.LShift):
            if right < 0 or right > 40:
                return None
            return float(int(left) << int(right))
        if isinstance(node.op, ast.RShift):
            if right < 0 or right > 40:
                return None
            return float(int(left) >> int(right))
    return None


def _collect_module_numeric_constants(tree: ast.Module) -> dict[str, float]:
    constants: dict[str, float] = {}
    for stmt in tree.body:
        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1:
            target = stmt.targets[0]
            if isinstance(target, ast.Name):
                val = _eval_numeric_ast(stmt.value, constants)
                if val is not None:
                    constants[target.id] = val
        elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name) and stmt.value is not None:
            val = _eval_numeric_ast(stmt.value, constants)
            if val is not None:
                constants[stmt.target.id] = val
    return constants


def _collect_sleep_aliases(tree: ast.Module) -> tuple[set[str], set[str]]:
    """Return (time_module_aliases, direct_sleep_aliases) imported in `tree`."""
    time_aliases = {"time"}
    sleep_aliases: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "time":
                    time_aliases.add(alias.asname or "time")
        elif isinstance(node, ast.ImportFrom) and node.module == "time":
            for alias in node.names:
                if alias.name == "sleep":
                    sleep_aliases.add(alias.asname or "sleep")
    return time_aliases, sleep_aliases


def _fixture_scope(func: ast.FunctionDef | ast.AsyncFunctionDef) -> str | None:
    """Return pytest fixture scope if decorated as a fixture, else None."""
    for dec in func.decorator_list:
        target = dec.func if isinstance(dec, ast.Call) else dec
        is_fixture = (
            (isinstance(target, ast.Name) and target.id == "fixture")
            or (isinstance(target, ast.Attribute) and target.attr == "fixture")
        )
        if not is_fixture:
            continue
        if isinstance(dec, ast.Call):
            for kw in dec.keywords:
                if kw.arg == "scope" and isinstance(kw.value, ast.Constant) and isinstance(kw.value.value, str):
                    return kw.value.value
            if dec.args and isinstance(dec.args[0], ast.Constant) and isinstance(dec.args[0].value, str):
                return dec.args[0].value
        return "function"
    return None


def _is_per_test_function(func: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    scope = _fixture_scope(func)
    if scope is not None:
        return scope not in _MODULE_OR_HIGHER_SCOPES
    return func.name.startswith("test_")


def _first_arg_or_kw(call: ast.Call, kw_names: Sequence[str]) -> ast.AST | None:
    if call.args:
        return call.args[0]
    for kw in call.keywords:
        if kw.arg in kw_names:
            return kw.value
    return None


def _docstring_node_ids(node: ast.AST) -> set[int]:
    ids: set[int] = set()
    for sub in ast.walk(node):
        body = getattr(sub, "body", None)
        if isinstance(body, list) and body:
            first = body[0]
            if (
                isinstance(first, ast.Expr)
                and isinstance(first.value, ast.Constant)
                and isinstance(first.value.value, str)
            ):
                ids.add(id(first.value))
    return ids


def _matching_lines_in_span(
    lines: Sequence[str],
    start_lineno: int,
    end_lineno: int,
    pattern: re.Pattern[str],
) -> list[int]:
    matched: list[int] = []
    lo = max(1, start_lineno)
    hi = min(len(lines), max(start_lineno, end_lineno))
    for ln in range(lo, hi + 1):
        if pattern.search(lines[ln - 1]):
            matched.append(ln)
    return matched or [start_lineno]


def _check_per_test_function(
    posix_path: str,
    func: ast.FunctionDef | ast.AsyncFunctionDef,
    lines: Sequence[str],
    added_lines: set[int] | None,
    docstring_ids: set[int],
    violations: list[Violation],
) -> None:
    seen_ddl_lines: set[int] = set()
    for node in ast.walk(func):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "reset_pool"
        ):
            ln = node.lineno
            if _line_is_added(ln, added_lines) and not has_perf_allow(lines, ln):
                violations.append(Violation(
                    path=posix_path,
                    lineno=ln,
                    rule="py-test-reset-pool",
                    message=(
                        f"per-test function `{func.name}` calls `.reset_pool()`; "
                        "share a module-scoped PG schema + TRUNCATE helper instead"
                    ),
                    line_text=lines[ln - 1].strip() if 1 <= ln <= len(lines) else "",
                ))
        elif (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and id(node) not in docstring_ids
            and _SCHEMA_DDL_RE.search(node.value)
        ):
            end_ln = getattr(node, "end_lineno", None) or node.lineno
            for ln in _matching_lines_in_span(lines, node.lineno, end_ln, _SCHEMA_DDL_RE):
                if ln in seen_ddl_lines:
                    continue
                if _line_is_added(ln, added_lines) and not has_perf_allow(lines, ln):
                    seen_ddl_lines.add(ln)
                    violations.append(Violation(
                        path=posix_path,
                        lineno=ln,
                        rule="py-test-schema-ddl",
                        message=(
                            f"per-test function `{func.name}` executes CREATE/DROP SCHEMA; "
                            "create schema once per module and TRUNCATE tables per test"
                        ),
                        line_text=lines[ln - 1].strip() if 1 <= ln <= len(lines) else "",
                    ))


def check_python_source(
    posix_path: str,
    source: str,
    added_lines: set[int] | None = None,
) -> list[Violation]:
    lines = source.splitlines()
    violations: list[Violation] = []
    is_test = is_python_test_file(posix_path)

    try:
        tree = ast.parse(source, filename=posix_path)
    except SyntaxError:
        if is_test:
            for idx, line in enumerate(lines, start=1):
                if not _line_is_added(idx, added_lines) or has_perf_allow(lines, idx):
                    continue
                m = _FALLBACK_SLEEP_RE.search(line)
                if m:
                    val = float(m.group(1).replace("_", ""))
                    if val > SLEEP_THRESHOLD_S:
                        violations.append(Violation(
                            path=posix_path,
                            lineno=idx,
                            rule="py-test-sleep",
                            message=f"time.sleep({val:g}) exceeds {SLEEP_THRESHOLD_S:g}s threshold in test file",
                            line_text=line.strip(),
                        ))
        return violations

    constants = _collect_module_numeric_constants(tree)
    time_aliases, sleep_aliases = _collect_sleep_aliases(tree)
    docstring_ids = _docstring_node_ids(tree)

    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            # Rule: Any Python file -> .read(>= 16 MiB)
            if (
                posix_path not in LARGE_READ_ALLOWLIST
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "read"
            ):
                arg = _first_arg_or_kw(node, ("size", "n", "amt"))
                if arg is not None:
                    size_val = _eval_numeric_ast(arg, constants)
                    if size_val is not None and size_val >= LARGE_READ_THRESHOLD_BYTES:
                        ln = node.lineno
                        if _line_is_added(ln, added_lines) and not has_perf_allow(lines, ln):
                            violations.append(Violation(
                                path=posix_path,
                                lineno=ln,
                                rule="py-large-read",
                                message=(
                                    f"single `.read({int(size_val)})` allocates >= 16 MiB "
                                    f"({LARGE_READ_THRESHOLD_BYTES} bytes); stream in bounded chunks"
                                ),
                                line_text=lines[ln - 1].strip() if 1 <= ln <= len(lines) else "",
                            ))

            if is_test:
                # Rule: Python test file -> time.sleep(> 0.1)
                is_sleep_call = (
                    (
                        isinstance(node.func, ast.Attribute)
                        and node.func.attr == "sleep"
                        and isinstance(node.func.value, ast.Name)
                        and node.func.value.id in time_aliases
                    )
                    or (isinstance(node.func, ast.Name) and node.func.id in sleep_aliases)
                )
                if is_sleep_call:
                    arg = _first_arg_or_kw(node, ("secs",))
                    if arg is not None:
                        secs = _eval_numeric_ast(arg, constants)
                        if secs is not None and secs > SLEEP_THRESHOLD_S:
                            ln = node.lineno
                            if _line_is_added(ln, added_lines) and not has_perf_allow(lines, ln):
                                violations.append(Violation(
                                    path=posix_path,
                                    lineno=ln,
                                    rule="py-test-sleep",
                                    message=(
                                        f"sleep({secs:g}) exceeds {SLEEP_THRESHOLD_S:g}s threshold; "
                                        "use condition polling, fake clocks, or events instead"
                                    ),
                                    line_text=lines[ln - 1].strip() if 1 <= ln <= len(lines) else "",
                                ))

                # Rule: Python test file -> rglob("*.py") outside explicit allowlist
                if (
                    posix_path not in RGLOB_PY_ALLOWLIST
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "rglob"
                ):
                    arg = _first_arg_or_kw(node, ("pattern",))
                    if (
                        isinstance(arg, ast.Constant)
                        and isinstance(arg.value, str)
                        and _RGLOB_PY_PATTERN_RE.match(arg.value.strip())
                    ):
                        ln = node.lineno
                        if _line_is_added(ln, added_lines) and not has_perf_allow(lines, ln):
                            violations.append(Violation(
                                path=posix_path,
                                lineno=ln,
                                rule="py-test-rglob-py",
                                message=(
                                    f"`.rglob({arg.value!r})` scans Python trees in feature test; "
                                    "target explicit paths or allowlist contract tests"
                                ),
                                line_text=lines[ln - 1].strip() if 1 <= ln <= len(lines) else "",
                            ))

    if is_test:
        # Walk top-level and class-level functions (avoid double-visiting nested defs)
        def _visit_container(body: Sequence[ast.stmt]) -> None:
            for stmt in body:
                if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    if _is_per_test_function(stmt):
                        _check_per_test_function(
                            posix_path, stmt, lines, added_lines, docstring_ids, violations
                        )
                elif isinstance(stmt, ast.ClassDef):
                    _visit_container(stmt.body)

        _visit_container(tree.body)

    return violations


def _strip_js_comments_preserve_lines(source: str) -> str:
    """Replace JS `//` and `/* ... */` comments with spaces, preserving newlines and strings."""
    out: list[str] = []
    i = 0
    n = len(source)
    in_quote: str | None = None
    while i < n:
        ch = source[i]
        nxt = source[i + 1] if i + 1 < n else ""
        if in_quote is not None:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(nxt)
                i += 2
                continue
            if ch == in_quote:
                in_quote = None
            i += 1
            continue
        if ch in ("'", '"', "`"):
            in_quote = ch
            out.append(ch)
            i += 1
            continue
        if ch == "/" and nxt == "/":
            while i < n and source[i] != "\n":
                out.append(" ")
                i += 1
            continue
        if ch == "/" and nxt == "*":
            out.append("  ")
            i += 2
            while i < n:
                if source[i] == "*" and i + 1 < n and source[i + 1] == "/":
                    out.append("  ")
                    i += 2
                    break
                out.append("\n" if source[i] == "\n" else " ")
                i += 1
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _eval_js_timeout_ms(expr: str) -> float | None:
    text = expr.strip()
    scaled_match = _JS_SCALED_CALL_RE.match(text)
    if scaled_match:
        text = scaled_match.group(1).strip()
    if not text or not _JS_NUM_EXPR_RE.match(text):
        return None
    cleaned = text.replace("_", "")
    try:
        parsed = ast.parse(cleaned, mode="eval")
    except SyntaxError:
        return None
    return _eval_numeric_ast(parsed.body)


def check_playwright_source(
    posix_path: str,
    source: str,
    added_lines: set[int] | None = None,
) -> list[Violation]:
    raw_lines = source.splitlines()
    code_lines = _strip_js_comments_preserve_lines(source).splitlines()
    violations: list[Violation] = []
    for idx, code_line in enumerate(code_lines, start=1):
        if not _line_is_added(idx, added_lines) or has_perf_allow(raw_lines, idx):
            continue
        for match in _WAIT_FOR_TIMEOUT_RE.finditer(code_line):
            ms = _eval_js_timeout_ms(match.group(1))
            if ms is not None and ms > WAIT_FOR_TIMEOUT_THRESHOLD_MS:
                violations.append(Violation(
                    path=posix_path,
                    lineno=idx,
                    rule="pw-wait-for-timeout",
                    message=(
                        f"waitForTimeout({ms:g}) exceeds {WAIT_FOR_TIMEOUT_THRESHOLD_MS:g}ms "
                        "threshold; await a locator/response/state assertion instead"
                    ),
                    line_text=raw_lines[idx - 1].strip() if idx <= len(raw_lines) else "",
                ))
    return violations


def check_file_content(
    posix_path: str,
    source: str,
    added_lines: set[int] | None = None,
) -> list[Violation]:
    if is_python_file(posix_path):
        violations = check_python_source(posix_path, source, added_lines)
    elif is_playwright_spec_file(posix_path):
        violations = check_playwright_source(posix_path, source, added_lines)
    else:
        return []
    violations.sort(key=lambda v: (v.path, v.lineno, v.rule))
    return violations


def _unquote_git_path(raw: str) -> str:
    if len(raw) >= 2 and raw[0] == '"' and raw[-1] == '"':
        inner = raw[1:-1]
        return bytes(inner, "utf-8").decode("unicode_escape")
    return raw


def parse_unified_diff_added_lines(diff_text: str) -> dict[str, set[int]]:
    """Parse `git diff --unified=0` output into `{posix_path: {1-based added line numbers}}`."""
    added: dict[str, set[int]] = {}
    current_path: str | None = None
    current_lineno = 0
    for line in diff_text.splitlines():
        if line.startswith("+++ "):
            target = line[4:].strip()
            if target == "/dev/null":
                current_path = None
                continue
            target = _unquote_git_path(target)
            if target.startswith("b/"):
                target = target[2:]
            current_path = target.replace("\\", "/")
            continue
        if line.startswith("--- "):
            continue
        if line.startswith("@@ "):
            m = _HUNK_HEADER_RE.match(line)
            if m and current_path is not None:
                current_lineno = int(m.group(1))
            continue
        if current_path is None:
            continue
        if line.startswith("+"):
            added.setdefault(current_path, set()).add(current_lineno)
            current_lineno += 1
        elif line.startswith(" "):
            current_lineno += 1
    return added


def _git_ok(repo_root: Path, *args: str) -> subprocess.CompletedProcess[str] | None:
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return proc if proc.returncode == 0 else None


def detect_base_ref(repo_root: Path, explicit_base: str | None = None) -> str | None:
    if explicit_base:
        if _git_ok(repo_root, "rev-parse", "--verify", "--quiet", explicit_base) is not None:
            return explicit_base
        return None
    for candidate in ("origin/main", "HEAD~1"):
        if _git_ok(repo_root, "rev-parse", "--verify", "--quiet", candidate) is not None:
            return candidate
    return None


def collect_diff_added_lines(repo_root: Path, base_ref: str | None = None) -> tuple[str | None, dict[str, set[int]]]:
    resolved_base = detect_base_ref(repo_root, base_ref)
    if resolved_base is None:
        return None, {}

    merge_base = _git_ok(repo_root, "merge-base", resolved_base, "HEAD")
    diff_proc = None
    if merge_base is not None:
        anchor = merge_base.stdout.strip()
        if anchor:
            diff_proc = _git_ok(
                repo_root, "diff", "--unified=0", "--no-color", "--diff-filter=AM", anchor
            )
    if diff_proc is None:
        diff_proc = _git_ok(
            repo_root, "diff", "--unified=0", "--no-color", "--diff-filter=AM", f"{resolved_base}...HEAD"
        )
    if diff_proc is None:
        diff_proc = _git_ok(
            repo_root, "diff", "--unified=0", "--no-color", "--diff-filter=AM", f"{resolved_base}..HEAD"
        )
    if diff_proc is None:
        return resolved_base, {}
    return resolved_base, parse_unified_diff_added_lines(diff_proc.stdout)


def run_check(
    repo_root: Path,
    *,
    base_ref: str | None = None,
    files: Sequence[str] | None = None,
) -> tuple[list[Violation], str]:
    violations: list[Violation] = []
    if files:
        checked = 0
        for raw_file in files:
            path = Path(raw_file)
            if not path.is_absolute():
                candidate = repo_root / path
                if candidate.is_file():
                    path = candidate
            if not path.is_file():
                continue
            posix_path = normalize_posix_path(path, repo_root)
            if not (is_python_file(posix_path) or is_playwright_spec_file(posix_path)):
                continue
            checked += 1
            source = path.read_text(encoding="utf-8", errors="replace")
            violations.extend(check_file_content(posix_path, source, added_lines=None))
        violations.sort(key=lambda v: (v.path, v.lineno, v.rule))
        return violations, f"checked {checked} file(s) via --files"

    resolved_base, added_map = collect_diff_added_lines(repo_root, base_ref)
    if resolved_base is None:
        return [], "no git diff base available; skipped cleanly"
    if not added_map:
        return [], f"no added lines against {resolved_base}"

    checked = 0
    for posix_path, added_lines in sorted(added_map.items()):
        if not (is_python_file(posix_path) or is_playwright_spec_file(posix_path)):
            continue
        file_path = repo_root / posix_path
        if not file_path.is_file():
            continue
        checked += 1
        source = file_path.read_text(encoding="utf-8", errors="replace")
        violations.extend(check_file_content(posix_path, source, added_lines=added_lines))

    violations.sort(key=lambda v: (v.path, v.lineno, v.rule))
    return violations, f"checked {checked} changed file(s) against {resolved_base}"


def is_disabled(env: Mapping[str, str] | None = None) -> bool:
    source_env = os.environ if env is None else env
    return source_env.get("LEAF_TEST_HYGIENE_OFF", "").strip().lower() in _KILL_SWITCH_TRUTHY


def _default_repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Static PR-diff test-hygiene guardrail for Studio CI.",
    )
    parser.add_argument(
        "--base",
        default=None,
        help="Git base ref to diff against (default: auto-detect origin/main or HEAD~1).",
    )
    parser.add_argument(
        "--files",
        nargs="+",
        default=None,
        help="Check all lines of the given files directly (bypasses git diff).",
    )
    parser.add_argument(
        "--repo-root",
        default=None,
        help="Repository root directory (default: auto-detected from script location).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON output.",
    )
    args = parser.parse_args(list(argv) if argv is not None else None)

    if is_disabled():
        if args.json:
            print(json.dumps({"status": "disabled", "violations": []}))
        else:
            print("test-hygiene-check: disabled via LEAF_TEST_HYGIENE_OFF=1")
        return 0

    repo_root = Path(args.repo_root).resolve() if args.repo_root else _default_repo_root()
    violations, summary = run_check(repo_root, base_ref=args.base, files=args.files)

    if args.json:
        print(json.dumps({
            "status": "fail" if violations else "pass",
            "summary": summary,
            "violations": [asdict(v) for v in violations],
        }, indent=2))
        return 1 if violations else 0

    if not violations:
        print(f"test-hygiene-check: PASS ({summary})")
        return 0

    print(f"test-hygiene-check: FAIL ({len(violations)} violation(s); {summary})", file=sys.stderr)
    for v in violations:
        print(f"  {v.path}:{v.lineno} [{v.rule}] {v.message}", file=sys.stderr)
        if v.line_text:
            print(f"    > {v.line_text}", file=sys.stderr)
    print(
        "  To grant an intentional exception, add `# perf-allow: <reason>` "
        "(Python) or `// perf-allow: <reason>` (JS/TS) on the line or line above.",
        file=sys.stderr,
    )
    return 1


if __name__ == "__main__":
    raise SystemExit(main())

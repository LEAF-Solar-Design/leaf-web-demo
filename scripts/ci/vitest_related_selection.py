"""Conservative Vitest graph inputs; no environment or git reads in select()."""
from __future__ import annotations

import posixpath
import re
import subprocess
from pathlib import Path, PurePosixPath

SOURCE_SUFFIXES = {".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx"}
NON_IMPORTABLE_SUFFIXES = {".py", ".pyi", ".md", ".rst", ".txt", ".sql", ".sh", ".ps1",
                           ".bat", ".tf", ".hcl", ".rs", ".go", ".cs", ".java", ".kt",
                           ".swift", ".rb"}
OUTSIDE_FULL_PREFIXES = (".codebuild/", ".leaf-ci/", ".github/", "scripts/ci/", "contract/", "vendor/")
# Vitest adds setupFiles as rerun triggers itself. They execute for every test
# already, so including them as artificial reader inputs selects the full suite.
SETUP_FILES = {"web/vitest.setup.js"}
SHA = re.compile(r"[0-9a-fA-F]{40}")
# A reader is a file whose tests can observe files outside the Vitest module
# graph. Node file and process access needs a quoted module specifier in the
# file itself, or in a helper it imports (that helper is then a reader, and
# `vitest related` reruns its importers). Aliases, destructuring, require(),
# dynamic import() and vi.importActual() all carry the quoted specifier, so no
# JavaScript parser is needed. Lexical on purpose, comments and strings included:
# a false positive costs work, a false negative loses a source-reading contract.
# Bare words do not count: production UI matched "Worker" (Web Workers), "exists",
# "file:" and "import.meta.url", which made 477 always-on inputs (App.jsx, api.js)
# and pulled about 19,000 tests into every PR.
IO_MODULES = re.compile(
    # Bare 'module' is a solar-panel noun and a Web Worker type; only the
    # node: form names Node's module loader.
    r"""['"`](?:(?:node:)?(?:fs|fs/promises|child_process|worker_threads|"""
    r"""fs-extra|graceful-fs|glob|fast-glob|globby|tinyglobby|execa|cross-spawn)|"""
    r"""node:module)['"`]""")
# Vite and Node reads that bypass a module specifier: glob and ?raw imports read
# arbitrary files at transform time, createRequire/getBuiltinModule reach fs.
BUILD_READS = re.compile(
    r"""import\.meta\.glob|\?(?:raw|url|inline)['"`]|"""
    r"""\b(?:createRequire|getBuiltinModule)\b|\bprocess\.binding\b""")
# Test files also count on call-shaped I/O APIs, which keeps a test that reaches
# fs through a global or injected binding always-on. A test input selects only
# itself, so this conservative margin is cheap; on production files it is not.
TEST_IO_CALLS = re.compile(
    r"\b(?:readFile\w*|readdir\w*|exists\w*|statSync|lstatSync|"
    r"createReadStream|readlink\w*|realpath\w*|opendir\w*|"
    r"execFile\w*|execSync|spawn\w*|fileURLToPath)\s*\(|\bnew\s+Worker\s*\(")
TEST_PATH = re.compile(r"\.(?:test|spec)\.[^/]+$")


def is_test_path(path):
    return bool(TEST_PATH.search(path)) or "__tests__" in PurePosixPath(path).parts


def is_reader(path, text):
    """True when tests touching `path` can read files outside the module graph."""
    if IO_MODULES.search(text) or BUILD_READS.search(text):
        return True
    return is_test_path(path) and TEST_IO_CALLS.search(text) is not None


def safe_path(path):
    return (isinstance(path, str) and bool(path) and not path.startswith(("/", "-"))
            and not any(ord(c) < 32 or ord(c) == 127 for c in path)
            and "\\" not in path and ":" not in path
            # npx.cmd uses the runner's existing Windows shim dispatch. These
            # characters cannot safely cross that command-interpreter boundary.
            and not any(c in path for c in "&|<>^%!\"'`$();")
            and all(part not in ("", ".", "..") and not part.startswith("-")
                    for part in path.split("/")))


def force_full(path):
    p = PurePosixPath(path)
    parts = {part.lower() for part in p.parts}
    name = p.name.lower()
    return (bool(parts & {"fixtures", "__fixtures__", "mocks", "__mocks__",
                          "generated", "__generated__", "public", "vendor",
                          "wasm", "dist", ".next", "test", "tests", "test-utils",
                          "testutils", "testing", "e2e"})
            or any(marker in name for marker in
                   ("config", "setup", "package", "fixture", "mock", "generated",
                    "testharness", "testhelper", "testutil", "testtimescale"))
            or name.endswith((".lock", ".lockb")) or "-lock." in name
            or p.suffix.lower() not in SOURCE_SUFFIXES)


# Separate packages that web never imports by bare specifier (web/package.json
# has no file:/link: dependency and there is no root workspace). An importable
# change under one of these roots stays outside the Vitest module graph only
# when vitest_reachable_roots() proves no file Vitest can load names a path
# into it; otherwise the change keeps forcing the full suite. Test readers are
# always inputs, so a test that reads such a root through fs still runs.
# PR #4135 (harness/src/agent/*.ts) ran all 631 web Vitest files because of
# this root before the rule existed.
IMPORT_ISOLATED_ROOTS = ("harness",)
# Where Vitest starts loading: the include glob (src/**), its setup file and
# its own config. Vitest reads vite.config.* only when no vitest.config.*
# exists. Everything else joins only through a literal reaching it.
VITEST_SEED_PREFIXES = ("web/src/",)
VITEST_CONFIGS = ("web/vitest.config.js", "web/vitest.config.mjs", "web/vitest.config.ts")
VITE_CONFIGS = ("web/vite.config.js", "web/vite.config.mjs", "web/vite.config.ts")
# Relative specifiers in the syntactic forms that put a module in Vitest's
# graph: static import/export, side-effect import, import(), require(),
# vi.mock/importActual-style hoists and import.meta.resolve(). Other relative
# literals (spawned scripts, fs paths) matter only to files that reach fs or a
# process; those files are readers, and readers are always inputs, so their
# tests run whatever changed.
RELATIVE_LITERAL = re.compile(r"""['"`](\.{1,2}/[^'"`\n]*)['"`]""")
IMPORT_CONTEXT = re.compile(
    r"""(?:\bfrom|\bimport|\bimport\s*\(|\brequire\s*\(|"""
    r"""\.(?:mock|doMock|unmock|importActual|importMock)\s*\(|"""
    r"""\bimport\.meta\.resolve\s*\()\s*\Z""")
# new URL('./w.js', import.meta.url) loads a Worker or asset in a non-reader.
# In a reader it is an fs path (fileURLToPath, readFileSync), already covered.
URL_CONTEXT = re.compile(r"""\bnew\s+URL\s*\(\s*\Z""")
# Substrings of a file that can build a path from bare segments, such as
# path.join(root, 'harness'). A superset on purpose: it only widens the check.
PATH_BUILDERS = ("path'", 'path"', "path`", "new URL", "pathToFileURL", "fileURLToPath")


def specifiers(text, *, urls):
    """Relative literals in import position, plus new URL() ones when urls."""
    for match in RELATIVE_LITERAL.finditer(text):
        before = text[max(0, match.start() - 48):match.start()]
        if IMPORT_CONTEXT.search(before) or (urls and URL_CONTEXT.search(before)):
            yield match.group(1)


def vitest_reachable_roots(sources, readers=None):
    """Repo top-level roots named by any file Vitest could load; '*' means any.

    Lexical over-approximation of the module graph: every import-shaped
    relative specifier (comments included) in a reachable file is resolved.
    A specifier naming a web source, a source without its extension, an index
    file or a directory pulls those sources into the closure, so a template
    prefix such as `../${x}` pulls in the whole directory. A specifier leaving
    web/ records its top-level root, and one reaching the repository root or
    above records '*'. Independently, any reachable non-reader holding a
    path-shaped quoted literal with an isolated root's '<root>/' segment
    records it, as does the bare quoted root name in a file that can build
    paths; that covers computed and absolute paths no specifier shows. A
    reader needs neither check: readers are always inputs or, when fixed,
    selected by the basenames they name. Callers treat '*' as every root.
    readers holds web-relative reader paths (select() passes its own set).
    Bounded: each file is lexed once and each directory lookup is a bisect.
    """
    import bisect

    if readers is None:
        readers = {p[4:] for p, text in sources.items() if is_reader(p, text)}
    ordered = sorted(sources)
    configs = ([p for p in VITEST_CONFIGS if p in sources]
               or [p for p in VITE_CONFIGS if p in sources])
    reachable = {p for p in sources if p.startswith(VITEST_SEED_PREFIXES)
                 or p in SETUP_FILES or p in configs}
    pending = sorted(reachable)
    roots = set()
    named = {root: (re.compile(r"""['"`](?:[^'"`\s]*/)?""" + re.escape(root) + "/"),
                    re.compile(r"""['"`]""" + re.escape(root) + r"""['"`]"""))
             for root in IMPORT_ISOLATED_ROOTS}

    def reach(target):
        found = [c for c in (target, *(target + s for s in SOURCE_SUFFIXES),
                             *(target + "/index" + s for s in SOURCE_SUFFIXES)) if c in sources]
        prefix = target + "/"
        start = bisect.bisect_left(ordered, prefix)
        while start < len(ordered) and ordered[start].startswith(prefix):
            found.append(ordered[start])
            start += 1
        for source in found:
            if source not in reachable:
                reachable.add(source)
                pending.append(source)

    while pending:
        path = pending.pop()
        text = sources[path]
        reader = path[4:] in readers
        if not reader:
            builds_paths = any(marker in text for marker in PATH_BUILDERS)
            for root, (segment, bare) in named.items():
                if segment.search(text) or (builds_paths and bare.search(text)):
                    roots.add(root)
        directory = posixpath.dirname(path)
        for literal in specifiers(text, urls=not reader):
            target = posixpath.normpath(posixpath.join(directory, literal.split("${", 1)[0]))
            if target in (".", "..") or target.startswith("../"):
                roots.add("*")
            elif target != "web" and not target.startswith("web/"):
                roots.add(target.split("/", 1)[0])
            else:
                reach(target)
    return roots


def select(base, changed, sources, *, error=None, reader_scope=True, isolated_roots=True):
    """sources maps EVERY tracked web source path to readable text.

    Missing inventory or deleted/unsafe inputs must never become a partial
    graph. Non-importable outside-web changes are covered by source readers.
    reader_scope=False restores the unfiltered reader inputs.
    isolated_roots=False restores the full fallback for IMPORT_ISOLATED_ROOTS.
    """
    decision = {"base": base if isinstance(base, str) and SHA.fullmatch(base) else None,
                "mode": "full", "reason": error or "missing_base",
                "changed_count": len(changed) if changed is not None else 0,
                "reader_count": 0, "reader_always_count": 0,
                "reader_fixed_count": 0, "reader_fixed_selected": 0, "inputs": []}
    if error or decision["base"] is None:
        return decision
    if changed is None or not sources:
        decision["reason"] = "inventory_unavailable"
        return decision
    if any(not safe_path(p) or not p.startswith("web/")
           or PurePosixPath(p).suffix.lower() not in SOURCE_SUFFIXES
           or not isinstance(text, str) for p, text in sources.items()):
        decision["reason"] = "inventory_unavailable"
        return decision
    readers = {p[4:] for p, text in sources.items()
               if p not in SETUP_FILES and is_reader(p, text)}
    decision["reader_count"] = len(readers)
    scan_or_process = re.compile(
        r"(?:readdir|opendir|glob|walk|exec|execFile|spawn)(?:Sync)?|execSync")
    filesystem_name = re.compile(
        r"(?:readFile\w*|readlink\w*|read(?:Sync|v|vSync)?|writeFile\w*|"
        r"write(?:Sync|v|vSync)?|exists\w*|(?:[fl]?stat|f?statfs|access|open|close|realpath|"
        r"mkdir|mkdtemp|rm|rmdir|unlink|rename|copyFile|cp|link|symlink|truncate|"
        r"[fl]?utimes|[fl]?chmod|[fl]?chown|ftruncate|watch|watchFile|unwatchFile|"
        r"appendFile)(?:Sync)?|create(?:Read|Write)Stream)")
    lexical_token = re.compile(
        r"//[^\n]*|/\*[\s\S]*?\*/|'(?:\\[\s\S]|[^'\\])*'|"
        r'"(?:\\[\s\S]|[^"\\])*"|`(?:\\[\s\S]|[^`\\])*`|'
        r"[A-Za-z_$][\w$]*|=>|\+\+|--|[^\s]")
    regex_literal = re.compile(r"/(?:\\.|\[(?:\\.|[^\]\\\n])*\]|[^/\\\[\n])+/[a-z]*")

    def literal_basenames(text):
        # Strings/comments/regexes are opaque: names and templates in assertions
        # are not I/O. Only the supported path grammar below proves a fixed read.
        tokens = []
        spans = []
        pos = 0
        while pos < len(text):
            match = lexical_token.search(text, pos)
            if match is None:
                break
            token = match.group()
            pos = match.end()
            if token.startswith(("//", "/*")):
                continue
            if token == "/" and (not tokens or tokens[-1] in {
                    "(", "[", "=", ",", ":", "return", "=>", "!", "&", "|", "?", ";", "{"}):
                regex = regex_literal.match(text, match.start())
                if regex:
                    token, pos = regex.group(), regex.end()
            tokens.append(token)
            spans.append((match.start(), pos))

        bases = set()
        namespaces = {"fs"}
        parens, enclosing, stack = {}, {}, []
        for i, token in enumerate(tokens):
            if stack:
                enclosing[i] = stack[-1]
            if token == "(":
                stack.append(i)
            elif token == ")" and stack:
                parens[stack.pop()] = i

        def stable_base(name, declaration):
            for j, item in enumerate(tokens):
                if item != name or j == declaration:
                    continue
                if (tokens[j - 1] in {"const", "let", "var", "function", "class", "++", "--"}
                        or tokens[j + 1:j + 2] in (["="], ["++"], ["--"], ["=>"])
                        or tokens[j + 1:j + 3] in (["+", "="], ["-", "="])):
                    return False
                opening = enclosing.get(j)
                closing = parens.get(opening)
                if closing is not None and tokens[closing + 1:closing + 2] in (["=>"], ["{"]):
                    return False
            return True

        for name in ("__dirname", "__filename"):
            if stable_base(name, None):
                bases.add(name)

        def expression(start, *, base=False, depth=0):
            # Return the end and last literal segment; None means unproved.
            if start >= len(tokens) or depth > 40:
                return None
            token = tokens[start]
            if token[0] in "'\"`":
                if (token[-1] != token[0] or "\\" in token
                        or token[0] == "`" and "${" in token):
                    return None
                return start + 1, token[1:-1]
            if base and token in bases:
                return start + 1, None
            if base and tokens[start:start + 5] == ["process", ".", "cwd", "(", ")"]:
                return start + 5, None
            if base and tokens[start:start + 5] == ["import", ".", "meta", ".", "url"]:
                return start + 5, None
            if tokens[start:start + 3] == ["new", "URL", "("]:
                literal = expression(start + 3, depth=depth + 1)
                if (literal and tokens[start + 3][0] in "'\"`"
                        and tokens[literal[0]:literal[0] + 7] ==
                        [",", "import", ".", "meta", ".", "url", ")"]):
                    return literal[0] + 7, literal[1]
                return None
            call = start
            if tokens[start:start + 2] == ["path", "."]:
                call += 2
            if call + 1 >= len(tokens) or tokens[call + 1] != "(":
                return None
            name = tokens[call]
            if name not in {"resolve", "join"} and not (base and name in {"dirname", "fileURLToPath"}):
                return None
            cursor, last = call + 2, None
            count = 0
            while cursor < len(tokens):
                arg = expression(cursor, base=True, depth=depth + 1)
                if not arg:
                    return None
                cursor, segment = arg
                count += 1
                if segment is not None:
                    last = segment
                if cursor < len(tokens) and tokens[cursor] == ")":
                    if name in {"dirname", "fileURLToPath"} and count != 1:
                        return None
                    return cursor + 1, None if name == "dirname" else last
                if cursor >= len(tokens) or tokens[cursor] != ",":
                    return None
                cursor += 1
            return None

        # Only module-level, single-binding consts may supply a base. Ignore
        # local declarations and reject writes/redeclarations/shadowed names.
        nesting = 0
        for i, token in enumerate(tokens):
            if token == "const" and nesting == 0 and i + 3 < len(tokens):
                name = tokens[i + 1]
                if name.isidentifier() and tokens[i + 2] == "=":
                    value = expression(i + 3, base=True)
                    end = value[0] if value else i + 3
                    complete = (end == len(tokens) or tokens[end] == ";"
                                or "\n" in text[spans[end - 1][1]:spans[end][0]]
                                and tokens[end].isidentifier()
                                and tokens[end] not in {"in", "instanceof", "as", "satisfies"})
                    if value and complete and stable_base(name, i + 1):
                        bases.add(name)
            if token in {"{", "(", "["}:
                nesting += 1
            elif token in {"}", ")", "]"}:
                nesting -= 1

        names = set()
        i = 0
        while i < len(tokens):
            token = tokens[i]
            if (scan_or_process.fullmatch(token) and tokens[i + 1:i + 2] == ["("]
                    # RegExp.exec is common in source assertions. Process
                    # namespace calls are covered by their module imports.
                    and not (token == "exec" and i > 0 and tokens[i - 1] == ".")
                    or token == "Worker" and i > 0 and tokens[i - 1] == "new"
                    and tokens[i + 1:i + 2] == ["("]
                    or token == "[" and i > 0 and tokens[i - 1] in namespaces):
                return None
            if token == "import" and i + 1 < len(tokens) and tokens[i + 1] not in {"(", "."}:
                end = i + 1
                while end < len(tokens) and tokens[end][0] not in "'\"`":
                    end += 1
                if end == len(tokens):
                    return None
                module = tokens[end][1:-1].removeprefix("node:")
                if (module in {"child_process", "worker_threads", "glob"}
                        or any(scan_or_process.fullmatch(t) for t in tokens[i + 1:end])
                        or "fs" in module and any(tokens[j] == "as" and tokens[j - 1] != "*"
                                                 for j in range(i + 1, end))):
                    return None
                if "fs" in module:
                    namespaces.update(t for t in tokens[i + 1:end] if t.isidentifier())
                i = end + 1
                continue
            if (token in {"require", "import"} and tokens[i + 1:i + 2] == ["("]
                    and i + 2 < len(tokens) and tokens[i + 2][1:-1].removeprefix("node:")
                    in {"child_process", "worker_threads", "glob"}):
                return None
            if filesystem_name.fullmatch(token):
                if i + 1 >= len(tokens) or tokens[i + 1] != "(":
                    return None
                path_count = 2 if token in {
                    "rename", "renameSync", "copyFile", "copyFileSync",
                    "cp", "cpSync", "link", "linkSync", "symlink", "symlinkSync"} else 1
                cursor = i + 2
                for arg in range(path_count):
                    value = expression(cursor)
                    if not value:
                        return None
                    cursor, segment = value
                    if (segment is None or cursor >= len(tokens)
                            or tokens[cursor] not in {",", ")"}
                            or arg < path_count - 1 and tokens[cursor] != ","):
                        return None
                    name = PurePosixPath(segment).name
                    if not name or name in {".", ".."}:
                        return None
                    names.add(name)
                    cursor += 1
            i += 1
        return names or None

    fixed = {}
    for path in readers:
        if is_test_path(path):
            names = literal_basenames(sources["web/" + path])
            if names:
                fixed[path] = names
    decision["reader_fixed_count"] = len(fixed)
    decision["reader_always_count"] = len(readers) - len(fixed)
    inputs = readers - fixed.keys()
    outside_web_ignored = 0
    outside_web_isolated = 0
    reachable_roots = None
    for path in changed:
        if not safe_path(path):
            decision["reason"] = "unsafe_path"
            return decision
        if path.startswith("web/"):
            if force_full(path):
                decision["reason"] = "global_input"
                return decision
            if path not in sources:
                decision["reason"] = "missing_source"
                return decision
            inputs.add(path[4:])
        else:
            # Outside-web non-importable files are covered by readers; web-only
            # global-input rules must not force the full suite for these paths.
            if "/" in path and not path.startswith(OUTSIDE_FULL_PREFIXES) \
                    and PurePosixPath(path).suffix.lower() in NON_IMPORTABLE_SUFFIXES:
                outside_web_ignored += 1
                continue
            root = path.split("/", 1)[0]
            if isolated_roots and "/" in path and root in IMPORT_ISOLATED_ROOTS:
                if reachable_roots is None:
                    reachable_roots = vitest_reachable_roots(sources, readers)
                if root not in reachable_roots and "*" not in reachable_roots:
                    outside_web_ignored += 1
                    outside_web_isolated += 1
                    continue
            decision["reason"] = "outside_web"
            return decision
    # A basename match deliberately suffices, including for relative or absolute
    # literals with directories and for permitted changes outside web/.
    changed_names = {PurePosixPath(path).name for path in changed}
    selected_fixed = {path for path, names in fixed.items()
                      if not reader_scope or path in inputs or names & changed_names}
    inputs.update(selected_fixed)
    decision["reader_fixed_selected"] = len(selected_fixed)
    if not inputs:
        decision["reason"] = "no_inputs"
        return decision
    decision.update(mode="related", reason="source_graph_and_readers", inputs=sorted(inputs),
                    outside_web_ignored=outside_web_ignored,
                    outside_web_isolated=outside_web_isolated)
    return decision


def collect(repo, env, *, run=None):
    """Resolve immutable local commits and inventory tracked working-tree sources.

    LEAF_CHANGED_PATHS is intentionally ignored: it proves neither the base nor
    the completeness of a diff. No network, shell, ref guessing or HEAD~1.
    """
    if env.get("LEAF_CI_FULL") == "1":
        return select(None, None, None, error="full_override")
    run = subprocess.run if run is None else run
    event = env.get("CODEBUILD_WEBHOOK_EVENT", "")
    ref = env.get("CODEBUILD_WEBHOOK_HEAD_REF", "")
    is_main = ref in {"refs/heads/main", "main"} or event == "PUSH"
    is_pr = (event.startswith("PULL_REQUEST") or ref.startswith("refs/pull/")
             or (not is_main and bool(env.get("TRUSTED_SHA") or env.get("LEAF_VITEST_PR_BASE"))))
    # A supplied invalid producer input must not silently select a legacy base.
    if is_pr:
        base = (env["LEAF_CI_BASE_SHA"] if "LEAF_CI_BASE_SHA" in env else
                env.get("TRUSTED_SHA") or env.get("LEAF_VITEST_PR_BASE"))
    else:
        base = next((env[key] for key in ("LEAF_CI_LAST_JUDGED_SHA",
                                         "LEAF_VITEST_LAST_GREEN_MAIN", "LEAF_CI_BASE_SHA")
                     if key in env), None)
    if not base or not SHA.fullmatch(base):
        return select(None, None, None)
    changed = None

    def git(*args):
        result = run(["git", "--no-replace-objects", *args], cwd=repo,
                     capture_output=True, text=True, encoding="utf-8", errors="strict", timeout=30)
        if result.returncode:
            raise ValueError("git input unavailable")
        return result.stdout

    try:
        if git("rev-parse", "--verify", base + "^{commit}").strip().lower() != base.lower():
            raise ValueError("base is not a commit")
        if is_pr:
            merges = git("merge-base", "--all", base, "HEAD").splitlines()
            if len(merges) != 1 or not SHA.fullmatch(merges[0]):
                raise ValueError("ambiguous merge base")
        else:
            head = git("rev-parse", "--verify", "HEAD^{commit}").strip()
            if not SHA.fullmatch(head):
                raise ValueError("HEAD is not a commit")
            if base.lower() == head.lower():
                # Main intake may use its own head; that does not prove last green.
                return select(base, None, None, error="main_base_is_head")
            git("merge-base", "--is-ancestor", base, "HEAD")
        raw = git("diff", "--name-only", "-z", "--no-renames", base + ("...HEAD" if is_pr else "..HEAD"), "--")
        if raw and not raw.endswith("\0"):
            raise ValueError("incomplete diff")
        changed = raw.split("\0")[:-1] if raw else []
        if any(not safe_path(p) for p in changed):
            return select(base, changed, {}, error="unsafe_path")
        root = Path(repo).resolve()
        for path in changed:
            target = root / path
            if not target.resolve().is_relative_to(root) or not target.is_file():
                return select(base, changed, {}, error="deleted_or_missing_path")
        raw = git("ls-files", "-z", "--", "web/")
        if not raw or not raw.endswith("\0"):
            raise ValueError("missing inventory")
        sources = {}
        for path in raw.split("\0")[:-1]:
            if not safe_path(path):
                raise ValueError("unsafe inventory")
            if PurePosixPath(path).suffix.lower() in SOURCE_SUFFIXES:
                target = root / path
                if not target.resolve().is_relative_to(root / "web") or target.is_symlink():
                    raise ValueError("unsafe inventory")
                sources[path] = target.read_text(encoding="utf-8")
        if not sources:
            raise ValueError("empty source inventory")
        return select(base, changed, sources,
                      reader_scope=env.get("LEAF_VITEST_READER_SCOPE") != "0",
                      isolated_roots=env.get("LEAF_PR_FAMILY_FILTER") != "0")
    except (OSError, ValueError, UnicodeError, RuntimeError, subprocess.SubprocessError):
        return select(base, changed, None, error="comparison_or_inventory_unavailable")


def related_argv(argv, inputs):
    """Convert the known npm test:unit launcher; preserve every option/path."""
    if len(argv) < 4 or argv[1:4] != ["run", "test:unit", "--"]:
        raise ValueError("unsupported Vitest launcher")
    # Existing explicit fail30 paths remain inputs (union, never intersection).
    tail = list(argv[4:])
    return ["npx.cmd" if str(argv[0]).lower().endswith(".cmd") else "npx",
            "vitest", "related", *inputs, "--run", "--passWithNoTests", *tail]


def valid_related_result(decision, executed):
    return (isinstance(decision, dict) and decision.get("mode") == "related"
            and isinstance(decision.get("base"), str) and bool(SHA.fullmatch(decision["base"]))
            and decision.get("reason") == "source_graph_and_readers"
            and all(type(decision.get(k)) is int and decision[k] >= 0
                    for k in ("changed_count", "reader_count"))
            and type(executed) is int and executed >= 0
            and (executed > 0 or decision.get("empty") is True))

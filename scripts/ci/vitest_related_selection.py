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


def _global_marker(path):
    """Directory or name markers that make any web file a global test input."""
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
            or name.endswith((".lock", ".lockb")) or "-lock." in name)


def force_full(path):
    return _global_marker(path) or PurePosixPath(path).suffix.lower() not in SOURCE_SUFFIXES


# ---------------------------------------------------------------------------
# Component stylesheets.
#
# Vitest runs with its default `css` option (vitest.config.js sets none), so a
# plain or module .css import compiles to an empty module: no test observes a
# stylesheet's content through the module graph. Tests observe it only by
# reading the file (readers, selected by their proved targets or always-on) or
# by importing it (its importers). A changed stylesheet under web/src/ is
# therefore an input itself (vitest related matches it against each test's
# dependency list) plus every web source naming its basename in a quoted
# literal, closed over stylesheets that name it (@import, composes, url()).
# Basename matching over-approximates on purpose: a false match costs work.
# Fail closed (full suite) when the stylesheet sits outside web/src/, carries a
# global marker, is unknown to the inventory, is named by a file every test
# loads (setup, Vitest/Vite config, *config*/*setup* names; directly or through
# an @import chain), or when a non-reader web source builds a .css specifier
# at run time (template or concatenation).
STYLE_SUFFIXES = {".css"}
STYLE_ROOT = "web/src/"
_MAX_STYLE_BYTES = 2 * 1024 * 1024
# A quoted literal ending in .css (optionally ?query or #hash) whose body is
# not a complete static path: a template hole or a bare suffix fragment.
_DYNAMIC_STYLE = re.compile(
    r"""`[^`\n]*\$\{[^`\n]*\.css(?:[?#][^`\n]*)?`|['"`](?:\.module)?\.css['"`]""")


def is_scoped_style(path):
    """A component stylesheet: .css under web/src/ with no global marker."""
    return (path.startswith(STYLE_ROOT) and PurePosixPath(path).suffix.lower() in STYLE_SUFFIXES
            and not _global_marker(path))


def _names_basename(text, name, *, quoted):
    """True when text names `name` as a path segment (quoted literal or CSS token)."""
    escaped = re.escape(name)
    if quoted:
        pattern = r"""['"`](?:[^'"`\n]*/)?""" + escaped + r"""(?:[?#][^'"`\n]*)?['"`]"""
    else:
        pattern = r"(?<![\w.-])" + escaped + r"(?![\w-])"
    return re.search(pattern, text) is not None


def _loads_every_test(source):
    """A file Vitest runs or reads for every test: setup, configs, *config*/*setup* names."""
    name = PurePosixPath(source).name.lower()
    return (source in SETUP_FILES or source in VITEST_CONFIGS or source in VITE_CONFIGS
            or "config" in name or "setup" in name)


def style_importers(path, sources, styles, readers=frozenset()):
    """Web sources (and stylesheets) that can import `path`, or None to fail closed.

    Returns (stylesheets, importers): every stylesheet in the @import closure
    of `path` (itself included) and every web source naming one of them.
    `readers` (web/... paths) are exempt from the run-time specifier rule: a
    reader is an input already, or selected by its proved targets. Any other
    importer, an e2e or fixture helper included, is a `vitest related` input,
    which reaches every test importing it; only files every test loads force
    the full suite. Bounded: each stylesheet is visited once and each visit is
    one regex scan per inventory file.
    """
    if any(_DYNAMIC_STYLE.search(text) for source, text in sources.items() if source not in readers):
        return None
    sheets, pending, importers = {path}, [path], set()
    while pending:
        current = pending.pop()
        name = PurePosixPath(current).name
        for source, text in sources.items():
            if _names_basename(text, name, quoted=True):
                if _loads_every_test(source):
                    return None
                importers.add(source)
        for sheet, text in styles.items():
            if sheet in sheets or not _names_basename(text, name, quoted=False):
                continue
            if not is_scoped_style(sheet):
                return None
            sheets.add(sheet)
            pending.append(sheet)
    return sheets, importers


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


# ---------------------------------------------------------------------------
# Scoped reader proof.
#
# A reader test is "scoped" when every file-system path it can touch is proved
# statically: each read resolves to an exact tracked repo path or to a tracked
# directory subtree. A scoped test is selected only when a changed path falls
# inside one of its targets, when the test itself changes, or through its own
# import graph (vitest related). Anything the evaluator cannot prove raises
# _Unprovable and the test stays always-on. A false "always" costs CPU; a false
# "scoped" silently skips a source contract, so every rule below fails closed.
#
# Values are abstract: a set of atoms, or None for "unknown".
#   ("s", text, open)  a string; open=True means text followed by a dynamic
#                      tail that is a readdir-derived relative path (never
#                      absolute, never containing "..").
#   ("a", elements)    an array whose elements are the atom set `elements`
#                      (None = unknown elements).
#   ("d", dir, open)   a Dirent from readdir(dir, {withFileTypes}); open as above.
# Paths carry an anchor: _ROOT (repository root) or _TMP (os.tmpdir()).
# Vitest runs from web/ (`npm run test:unit` in web), so process.cwd() is web.
_ROOT = "\x00R"
_TMP = "\x00T"
_CWD = _ROOT + "/web"
_SEG = ("s", "", True)
_MAX_ATOMS = 64          # bounded fan-out per value; larger sets are unknown
_MAX_DEPTH = 60          # bounded recursion in the expression evaluator
_MAX_TOKENS = 200_000    # bounded lexer work per file
# Targets this broad would select the test on nearly every web PR; report
# them as always-on rather than pretend they are scoped.
_BROAD_TARGETS = {"", "web", "web/src"}
# Paths produced by builds or installs are not tracked inputs; their content
# depends on arbitrary sources, so a read of one is never scoped.
_GENERATED_PARTS = {"node_modules", "dist", ".next", "out", "build", "coverage",
                    "target", "test-results", "playwright-report", ".vite",
                    ".vitest", ".turbo", ".cache"}
_FS_MODULES = {"fs", "fs/promises"}
_PATH_MODULES = {"path", "path/posix"}
_IO_MODULE = re.compile(
    r"(?:node:)?(?:fs|fs/promises|child_process|worker_threads|fs-extra|graceful-fs|"
    r"glob|fast-glob|globby|tinyglobby|execa|cross-spawn)|node:(?:module|cluster|vm|inspector)")
_MODULE_KINDS = {"fsns", "pathns", "urlns", "osns"}
_CONTINUE_WORDS = {"in", "instanceof", "as", "of", "satisfies"}
_COMPOUND = {"+=", "-=", "*=", "/=", "%=", "&&=", "||=", "??=", "++", "--", "**=", "<<=",
             ">>=", ">>>=", "&=", "|=", "^="}
# Binary precedence; "+" concatenates, "||" "??" "&&" union, the rest are opaque.
_BINARY = {"??": 1, "||": 1, "&&": 2, "|": 3, "^": 4, "&": 5, "==": 6, "!=": 6, "===": 6,
           "!==": 6, "<": 7, ">": 7, "<=": 7, ">=": 7, "instanceof": 7, "in": 7, "<<": 8,
           ">>": 8, ">>>": 8, "+": 9, "-": 9, "*": 10, "/": 10, "%": 10, "**": 11}
_FS_ONE_PATH = {
    "readFileSync", "readFile", "readdirSync", "readdir", "existsSync", "exists",
    "statSync", "stat", "lstatSync", "lstat", "accessSync", "access", "realpathSync",
    "realpath", "readlinkSync", "readlink", "opendirSync", "opendir", "createReadStream",
    "openSync", "open", "watch", "watchFile", "unwatchFile", "statfsSync", "statfs",
    "writeFileSync", "writeFile", "appendFileSync", "appendFile", "mkdirSync", "mkdir",
    "rmSync", "rm", "rmdirSync", "rmdir", "unlinkSync", "unlink", "mkdtempSync", "mkdtemp",
    "createWriteStream", "truncateSync", "truncate", "utimesSync", "utimes", "chmodSync",
    "chmod"}
_FS_TWO_PATHS = {"copyFileSync", "copyFile", "cpSync", "cp", "renameSync", "rename",
                 "linkSync", "link", "symlinkSync", "symlink"}
_FS_INERT = {"constants"}
# Call-shaped names that can reach files or processes. Each such call must be
# an analysed fs import, a path/url helper, an import from a graph-visible
# module, or a function declared in the file; a global or injected one is not
# provable.
_IO_CALL = re.compile(
    r"readFile\w*|readdir\w*|exists\w*|statSync|lstatSync|createReadStream|readlink\w*|"
    r"realpath\w*|opendir\w*|execFile\w*|execSync|exec|spawn\w*|fork|glob\w*|walk\w*|"
    r"fileURLToPath|copyFile\w*|cpSync|openSync")
_ARRAY_ITERATORS = {"forEach", "map", "filter", "flatMap", "some", "every", "find",
                    "findIndex", "findLast", "findLastIndex"}
_ARRAY_SAME = {"filter", "sort", "slice", "reverse", "toSorted", "toReversed"}
_ARRAY_SAFE_CALLEES = {"expect", "each", "for", "freeze", "JSON", "stringify", "String", "Array", "from", "Set",
                       "log", "assert", "equal", "deepEqual", "strictEqual", "ok", "Boolean",
                       "toEqual", "toContain", "toBe", "toMatch", "toStrictEqual", "includes"}
_CONTROL = {"if", "for", "while", "switch", "catch", "with", "function", "return", "typeof",
            "await", "yield", "new", "delete", "void", "in", "of", "instanceof", "do", "else",
            "case", "throw", "async", "super", "this", "import", "export", "class"}
_REGEX_BEFORE = {"(", "[", "=", ",", ":", "!", "&", "|", "?", ";", "{", "}", "+", "-", "*",
                 "%", "~", "^", "&&", "||", "??", "=>", "==", "===", "!=", "!==",
                 "+=", "-=", "return", "typeof", "case", "do", "else", "in", "of", "new",
                 "delete", "void", "throw", "yield", "await"}
_LEX = re.compile(
    r"(?P<ws>\s+)|(?P<com>//[^\n]*|/\*[\s\S]*?\*/)"
    r"""|(?P<str>'(?:\\[\s\S]|[^'\\\n])*'|"(?:\\[\s\S]|[^"\\\n])*")"""
    r"|(?P<id>[A-Za-z_$][\w$]*)|(?P<num>\d[\w.]*|\.\d\w*)"
    r"|(?P<punct>\.\.\.|=>|===|!==|\*\*=|>>>=|<<=|>>=|&&=|\|\|=|\?\?=|==|!=|<=|>=|\+=|-=|"
    r"\*=|/=|%=|&=|\|=|\^=|\+\+|--|&&|\|\||\?\?|\?\.|[^\s])")
_REGEX = re.compile(r"/(?:\\.|\[(?:\\.|[^\]\\\n])*\]|[^/\\\[\n])+/[a-z]*")


class _Unprovable(Exception):
    """The reader's file-system targets cannot be proved; keep it always-on."""


class _Cycle(Exception):
    def __init__(self, key):
        super().__init__(key)
        self.key = key


class _Tok:
    __slots__ = ("kind", "text", "nl", "parts", "exprs", "info", "declared")

    def __init__(self, kind, text, nl, parts=None, exprs=None):
        self.kind, self.text, self.nl, self.parts, self.exprs = kind, text, nl, parts, exprs
        self.info, self.declared = None, False


def _tokenize(text, pos=0, closer=False, budget=None):
    """Tokens of `text` from `pos`; closer=True stops at the unmatched `}` of `${`."""
    budget = budget if budget is not None else [_MAX_TOKENS]
    tokens, depth, nl = [], 0, False
    while pos < len(text):
        budget[0] -= 1
        if budget[0] < 0:
            raise _Unprovable("token budget")
        if text[pos] == "`":
            parts, exprs, buf, i = [], [], [], pos + 1
            while True:
                if i >= len(text):
                    raise _Unprovable("unterminated template")
                ch = text[i]
                if ch == "\\":
                    buf.append(text[i:i + 2])
                    i += 2
                elif ch == "`":
                    parts.append("".join(buf))
                    i += 1
                    break
                elif text.startswith("${", i):
                    parts.append("".join(buf))
                    buf = []
                    inner, i = _tokenize(text, i + 2, closer=True, budget=budget)
                    exprs.append(inner)
                else:
                    buf.append(ch)
                    i += 1
            tokens.append(_Tok("tpl", text[pos:i], nl, parts, exprs))
            nl, pos = False, i
            continue
        # `/>` closes a JSX element (often right after an attribute's `}`).
        if text[pos] == "/" and (not tokens or tokens[-1].text in _REGEX_BEFORE) \
                and not text.startswith(("//", "/*", "/>"), pos):
            match = _REGEX.match(text, pos)
            if match:
                tokens.append(_Tok("regex", match.group(), nl))
                nl, pos = False, match.end()
                continue
        match = _LEX.match(text, pos)
        kind, value, pos = match.lastgroup, match.group(), match.end()
        if kind in ("ws", "com"):
            nl = nl or "\n" in value
            continue
        if closer and kind == "punct":
            if value == "{":
                depth += 1
            elif value == "}":
                if depth == 0:
                    return tokens, pos
                depth -= 1
        tokens.append(_Tok(kind, value, nl))
        nl = False
    if closer:
        raise _Unprovable("unterminated template expression")
    return tokens, pos


def _unquote(tok):
    body = tok.text[1:-1]
    return None if "\\" in body else body


def _norm(text, keep_slash=True):
    """Normalize a closed path text; None when `..` escapes its anchor."""
    anchor = ""
    if text.startswith((_ROOT, _TMP)):
        anchor, text = text[:2], text[2:]
    absolute = text.startswith("/")
    parts = []
    for part in text.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            if parts and parts[-1] != "..":
                parts.pop()
            elif anchor or absolute:
                return None
            else:
                parts.append("..")
        else:
            parts.append(part)
    out = "/".join(parts)
    if anchor:
        out = anchor + ("/" + out if out else "")
    elif absolute:
        out = "/" + out
    if keep_slash and parts and text.endswith("/"):
        out += "/"
    return out


def _norm_atom(atom):
    _, text, is_open = atom
    if not is_open:
        text = _norm(text)
        return None if text is None else ("s", text, False)
    head, sep, partial = text.rpartition("/")
    if not sep:
        return atom
    head = _norm(head + "/", keep_slash=False)
    if head is None:
        return None
    return ("s", head + "/" + partial, True)


def _has_dotdot(text):
    return ".." in text.replace("\\", "/").split("/")


def _union(values):
    out = set()
    for value in values:
        if value is None:
            return None
        out |= value
        if len(out) > _MAX_ATOMS:
            return None
    return frozenset(out)


def _strings(value):
    if value is None or any(atom[0] != "s" for atom in value):
        return None
    return value


def _concat(left, right):
    left, right = _strings(left), _strings(right)
    if left is None or right is None:
        return None
    out = set()
    for a in left:
        for b in right:
            if a[2]:
                if _has_dotdot(b[1]):
                    return None
                out.add(a)
            else:
                out.add(("s", a[1] + b[1], b[2]))
    return _union([frozenset(out)])


def _path_join(values, resolve=False):
    values = [_strings(v) for v in values]
    if any(v is None for v in values):
        return None
    combos = [()]
    for value in values:
        combos = [combo + (atom,) for combo in combos for atom in value]
        if len(combos) > _MAX_ATOMS:
            return None
    out = set()
    for combo in combos:
        acc = ("s", _CWD, False) if resolve else None
        for atom in combo:
            anchored = atom[1].startswith((_ROOT, _TMP))
            if resolve and (anchored or atom[1].startswith("/")):
                if not anchored:
                    return None     # an absolute path outside the known anchors
                acc = atom
            elif acc is None:
                acc = atom
            elif anchored:
                return None         # join never resets; an anchor mid-path is unproved
            elif acc[2]:
                if _has_dotdot(atom[1]):
                    return None
            elif atom[1] == "" and not atom[2]:
                continue
            else:
                acc = ("s", acc[1] + "/" + atom[1], atom[2])
        if acc is None:
            return None
        acc = _norm_atom(acc)
        if acc is None:
            return None
        out.add(acc)
    return frozenset(out)


def _dirname(value):
    value = _strings(value)
    if value is None:
        return None
    out = set()
    for atom in value:
        atom = _norm_atom(atom)
        if atom is None:
            return None
        text = atom[1].rstrip("/") if not atom[2] else atom[1]
        head, sep, _ = text.rpartition("/")
        if not sep or head in (_ROOT, _TMP, ""):
            return None
        out.add(("s", head + "/", True) if atom[2] else ("s", head, False))
    return frozenset(out)


def _basename(value):
    value = _strings(value)
    if value is None:
        return None
    return frozenset(_SEG if atom[2] else ("s", atom[1].rstrip("/").rpartition("/")[2], False)
                     for atom in value)


def _url_resolve(relative, base):
    relative, base = _strings(relative), _strings(base)
    if relative is None or base is None:
        return None
    out = set()
    for b in base:
        if b[2] or not b[1].startswith((_ROOT, _TMP)):
            return None
        directory = b[1] if b[1].endswith("/") else b[1].rpartition("/")[0] + "/"
        for r in relative:
            if r[1].startswith("/") or ":" in r[1] or r[1].startswith(("\x00",)):
                return None
            atom = _norm_atom(("s", directory + r[1], r[2]))
            if atom is None:
                return None
            if not atom[2] and r[1].rstrip("/").split("/")[-1] in ("", ".", "..") \
                    and not atom[1].endswith("/"):
                atom = ("s", atom[1] + "/", False)
            out.add(atom)
    return _union([frozenset(out)])


class _ReaderProof:
    """Static file-system target proof for one test file.

    Names resolve lexically: every binding records its scope (a token range),
    and a use resolves to the innermost bindings whose scope contains it, plus
    every assignment that resolves to the same binding. A binding the scanner
    cannot model is "unknown", which poisons any path built from it.
    """

    def __init__(self, path, text):
        self.path = path
        self.file = _ROOT + "/" + path
        self.dir = _ROOT + "/" + str(PurePosixPath(path).parent)
        if BUILD_READS.search(text):
            raise _Unprovable("build-time read")
        self.top, _ = _tokenize(text)
        self.streams, self.parent, self.depth_of = [], {}, {}
        self._collect(self.top, None, 0)
        self.match, self.opener, self.encl = {}, {}, {}
        for stream in self.streams:
            self._pairs(stream)
        self.bind = {}
        self.events = []
        self.import_ranges = []
        self.global_dirty = set()
        self.cache, self.active, self.override = {}, set(), {}
        self.bounds = {}
        self.overriding = 0
        self.depth = 0
        self.targets = set()
        self.top_scope = (self.top, 0, max(len(self.top) - 1, 0))

    # -- structure ---------------------------------------------------------
    def _collect(self, stream, parent, depth):
        self.streams.append(stream)
        self.depth_of[id(stream)] = depth
        if parent is not None:
            self.parent[id(stream)] = parent
        for index, tok in enumerate(stream):
            if tok.kind == "tpl":
                for inner in tok.exprs:
                    self._collect(inner, (stream, index), depth + 1)

    def _pairs(self, stream):
        stack, encl = [], []
        for i, tok in enumerate(stream):
            encl.append(stack[-1] if stack else -1)
            if tok.kind == "punct" and tok.text in "([{":
                stack.append(i)
            elif tok.kind == "punct" and tok.text in ")]}":
                if not stack:
                    raise _Unprovable("unbalanced")
                start = stack.pop()
                if (stream[start].text + tok.text) not in ("()", "[]", "{}"):
                    raise _Unprovable("unbalanced")
                self.match[(id(stream), start)] = i
                self.opener[(id(stream), i)] = start
        if stack:
            raise _Unprovable("unbalanced")
        self.encl[id(stream)] = encl

    def close(self, stream, i):
        end = self.match.get((id(stream), i))
        if end is None:
            raise _Unprovable("unbalanced")
        return end

    def open_of(self, stream, j):
        start = self.opener.get((id(stream), j))
        if start is None:
            raise _Unprovable("unbalanced")
        return start

    @staticmethod
    def t(stream, k):
        return stream[k].text if 0 <= k < len(stream) else ""

    def contains(self, scope, stream, j):
        scope_stream, start, end = scope
        while stream is not scope_stream:
            parent = self.parent.get(id(stream))
            if parent is None:
                return False
            stream, j = parent
        return start <= j <= end

    def resolve(self, name, stream, j):
        best, rank = [], None
        for binding in self.bind.get(name, ()):
            if not self.contains(binding["scope"], stream, j):
                continue
            scope_stream, start, end = binding["scope"]
            key = (self.depth_of[id(scope_stream)], start - end)
            if rank is None or key > rank:
                best, rank = [binding], key
            elif key == rank:
                best.append(binding)
        return best

    def add(self, name, kind, scope, **extra):
        binding = {"name": name, "kind": kind, "scope": scope, "assigns": [], "dirty": False,
                   **extra}
        self.bind.setdefault(name, []).append(binding)
        return binding

    # -- scopes ------------------------------------------------------------
    def block_scope(self, stream, i):
        k = self.encl[id(stream)][i]
        while k != -1:
            if stream[k].text == "{":
                return (stream, k, self.close(stream, k))
            if stream[k].text == "(" and self.t(stream, k - 1) == "for":
                return (stream, k, self.for_end(stream, k))
            k = self.encl[id(stream)][k]
        return (stream, 0, max(len(stream) - 1, 0)) if stream is not self.top else self.top_scope

    def for_end(self, stream, k):
        head_end = self.close(stream, k)
        if self.t(stream, head_end + 1) == "{":
            return self.close(stream, head_end + 1)
        return self._skip_expr(stream, head_end + 1)

    def body_end(self, stream, body):
        if self.t(stream, body) == "{":
            return self.close(stream, body)
        return max(self._skip_expr(stream, body) - 1, body)

    def _skip_expr(self, stream, j):
        """Index after one assignment expression starting at j (ASI aware)."""
        start = j
        while j < len(stream):
            tok = stream[j]
            if tok.kind == "punct" and tok.text in "([{":
                j = self.close(stream, j) + 1
                continue
            if tok.kind == "punct" and tok.text in (",", ";", ")", "]", "}"):
                return j
            if j > start and tok.nl and tok.kind in ("id", "str", "num", "tpl") \
                    and tok.text not in _CONTINUE_WORDS and stream[j - 1].text not in _REGEX_BEFORE \
                    and stream[j - 1].text not in (".", "?."):
                return j
            j += 1
        return j

    # -- module and binding scan ------------------------------------------
    def scan(self):
        top = self.top
        i = 0
        while i < len(top):
            tok = top[i]
            if tok.kind == "id" and tok.text == "import" and self.t(top, i - 1) != "." \
                    and self.t(top, i + 1) not in ("(", "."):
                i = self._import(top, i)
                continue
            i += 1
        for stream in self.streams:
            for j, tok in enumerate(stream):
                if self.in_import(stream, j):
                    continue
                literal = tok.text[1:-1] if tok.kind == "str" else (
                    tok.parts[0] if tok.kind == "tpl" and not tok.exprs else None)
                if literal is not None and _IO_MODULE.fullmatch(literal):
                    raise _Unprovable(f"I/O module {tok.text} outside a static import")
                # A computed vi.mock/importActual specifier loads a module the
                # graph cannot see (unmocking only restores a graph import).
                if tok.kind == "id" and tok.text in ("importActual", "importMock", "mock", "doMock")                         and self.t(stream, j - 1) == "." and self.t(stream, j - 2) == "vi"                         and self.t(stream, j + 1) == "(":
                    arg = stream[j + 2] if j + 2 < len(stream) else None
                    if arg is None or not (arg.kind == "str" or arg.kind == "tpl" and not arg.exprs):
                        raise _Unprovable("computed module mock")
                if tok.kind == "id" and tok.text in ("require", "import") \
                        and self.t(stream, j + 1) == "(" and self.t(stream, j - 1) != ".":
                    arg = stream[j + 2] if j + 2 < len(stream) else None
                    if arg is None or arg.kind != "str" or self.t(stream, j + 3) != ")":
                        raise _Unprovable("dynamic module load")
                if tok.kind == "id" and tok.text in ("eval", "chdir") \
                        and self.t(stream, j + 1) == "(":
                    raise _Unprovable(f"{tok.text} call")
                if tok.text == "Worker" and self.t(stream, j - 1) == "new":
                    raise _Unprovable("worker")
            self._bindings(stream)
        for name, stream, j, kind, payload in self.events:
            bindings = self.resolve(name, stream, j)
            if not bindings:
                self.global_dirty.add(name)
            for binding in bindings:
                if kind == "dirty":
                    binding["dirty"] = True
                else:
                    binding["assigns"].append((kind, payload))

    def in_import(self, stream, j):
        return stream is self.top and any(a <= j <= b for a, b in self.import_ranges)

    def _import(self, top, i):
        j = i + 1
        while j < len(top) and top[j].kind != "str":
            if top[j].text == ";":
                raise _Unprovable("malformed import")
            j += 1
        if j >= len(top):
            raise _Unprovable("malformed import")
        self.import_ranges.append((i, j))
        module = top[j].text[1:-1]
        bare = module.removeprefix("node:")
        clause = top[i + 1:j]
        if clause and clause[-1].text == "from":
            clause = clause[:-1]
        if clause and clause[0].text == "type":
            return j + 1
        names, spaces, k = [], [], 0
        while k < len(clause):
            tok = clause[k]
            if tok.text == "*" and k + 2 < len(clause) and clause[k + 1].text == "as":
                spaces.append(clause[k + 2].text)
                k += 3
            elif tok.text == "{":
                k += 1
                while k < len(clause) and clause[k].text != "}":
                    if clause[k].text in (",", "type"):
                        k += 1
                        continue
                    imported = local = clause[k].text
                    if k + 2 < len(clause) and clause[k + 1].text == "as":
                        local = clause[k + 2].text
                        k += 2
                    names.append((imported, local))
                    k += 1
                k += 1
            elif tok.kind == "id":
                spaces.append(tok.text)
                k += 1
            else:
                k += 1
        scope = self.top_scope
        if bare in _FS_MODULES:
            for imported, local in names:
                if imported == "promises":
                    self.add(local, "fsns", scope)
                elif imported in _FS_ONE_PATH or imported in _FS_TWO_PATHS:
                    self.add(local, "fs", scope, method=imported)
                elif imported in _FS_INERT:
                    self.add(local, "unknown", scope)
                else:
                    raise _Unprovable(f"fs import {imported}")
            for local in spaces:
                self.add(local, "fsns", scope)
        elif _IO_MODULE.fullmatch(module):
            raise _Unprovable(f"I/O module {module}")
        elif bare in _PATH_MODULES or bare in ("url", "os"):
            family = "path" if bare in _PATH_MODULES else bare
            for imported, local in names:
                if family == "path" and imported == "posix":
                    self.add(local, "pathns", scope)
                else:
                    self.add(local, family, scope, method=imported)
            for local in spaces:
                self.add(local, family + "ns", scope)
        else:
            for _, local in names:
                self.add(local, "import", scope)
            for local in spaces:
                self.add(local, "import", scope)
        return j + 1

    def _pattern(self, stream, start, end, scope, kind="unknown", **extra):
        """Bind every identifier of a destructuring pattern; simple array patterns
        bind each name to an element of the source value."""
        simple = stream[start].text == "[" and all(
            tok.kind == "id" or tok.text == "," for tok in stream[start + 1:end])
        position = 0
        for k in range(start, end + 1):
            tok = stream[k]
            if simple and tok.text == ",":
                position += 1
            if tok.kind == "id" and tok.text not in _CONTROL and self.t(stream, k + 1) != ":":
                if simple and kind != "unknown":
                    self.add(tok.text, kind, scope, element=True, position=position, **extra)
                else:
                    self.add(tok.text, "unknown", scope)

    def _params(self, stream, open_i, close_i, info, scope):
        index, k = 0, open_i + 1
        while k < close_i:
            end = k
            while end < close_i and stream[end].text != ",":
                end = self.close(stream, end) + 1 if stream[end].text in ("(", "[", "{") else end + 1
            part = stream[k:end]
            if len(part) == 1 and part[0].kind == "id":
                self.add(part[0].text, "param", scope, info=info, index=index, default=None)
            elif len(part) >= 3 and part[0].kind == "id" and part[1].text == "=":
                self.add(part[0].text, "param", scope, info=info, index=index,
                         default=(stream, k + 2, end))
            elif part and part[0].text == "[":
                self._pattern(stream, k, end - 1, scope, "param", info=info, index=index,
                              default=None)
            else:
                self._pattern(stream, k, end - 1, scope)
            index += 1
            k = end + 1

    def _bindings(self, stream):
        n = len(stream)
        for i, tok in enumerate(stream):
            if self.in_import(stream, i):
                continue
            text, prev = tok.text, self.t(stream, i - 1)
            if tok.kind == "id" and text in ("const", "let", "var") and prev != ".":
                self._declaration(stream, i)
            elif tok.kind == "id" and text == "function" and prev != ".":
                j = i + 1 + (self.t(stream, i + 1) == "*")
                name = stream[j].text if stream[j].kind == "id" else None
                if name:
                    j += 1
                if self.t(stream, j) != "(":
                    raise _Unprovable("function syntax")
                close_i = self.close(stream, j)
                body = close_i + 1
                exported = prev in ("export", "default") or prev == "async" \
                    and self.t(stream, i - 2) == "export"
                scope = (stream, j, self.body_end(stream, body))
                info = {"body": (stream, body), "arrow": False, "binding": None,
                        "callback": None if name else self._callback_of(stream, i),
                        "exported": exported}
                if name and prev not in ("=", ":", "(", ",", "return", "?", "&&", "||"):
                    info["binding"] = self.add(name, "func", self.block_scope(stream, i),
                                               info=info, decl=(stream, i + 1))
                elif not name and prev == "=" and self.t(stream, i - 3) in ("const", "let", "var"):
                    info["named_by"] = stream[i - 2].text
                self._params(stream, j, close_i, info, scope)
                tok.info = info
            elif text == "=>":
                body = i + 1
                if prev == ")":
                    open_i = self.open_of(stream, i - 1)
                    head = open_i - 1 if self.t(stream, open_i - 1) == "async" else open_i
                elif stream[i - 1].kind == "id":
                    open_i = head = i - 1
                    if self.t(stream, i - 2) == "async":
                        head = i - 2
                else:
                    raise _Unprovable("arrow syntax")
                info = {"body": (stream, body), "arrow": True, "binding": None,
                        "callback": self._callback_of(stream, head), "exported": False}
                if self.t(stream, head - 1) == "=" and self.t(stream, head - 3) in ("const", "let", "var"):
                    info["named_by"] = stream[head - 2].text
                    info["exported"] = self.t(stream, head - 4) == "export"
                scope = (stream, open_i, self.body_end(stream, body))
                if prev == ")":
                    self._params(stream, open_i, i - 1, info, scope)
                else:
                    self.add(stream[i - 1].text, "param", scope, info=info, index=0, default=None)
                tok.info = info
            elif tok.kind == "id" and text == "catch" and self.t(stream, i + 1) == "(":
                close_i = self.close(stream, i + 1)
                end = self.close(stream, close_i + 1) if self.t(stream, close_i + 1) == "{" else close_i
                self._pattern(stream, i + 1, close_i, (stream, i + 1, end))
            elif tok.kind == "id" and text == "class" and i + 1 < n and stream[i + 1].kind == "id":
                self.add(stream[i + 1].text, "unknown", self.block_scope(stream, i))
            elif tok.kind == "id" and text not in _CONTROL and prev not in (".", "?.", "function") \
                    and self.t(stream, i + 1) == "(":
                close_i = self.close(stream, i + 1)
                if self.t(stream, close_i + 1) == "{" and prev not in (
                        "=", "(", ",", ":", "return", "=>", "?", "&&", "||", "!", "new", "await"):
                    # Method shorthand: parameters bound by unknown callers.
                    self._pattern(stream, i + 1, close_i,
                                  (stream, i + 1, self.close(stream, close_i + 1)))
            elif tok.kind == "id" and prev not in (".", "?.") and i + 1 < n \
                    and not getattr(tok, "declared", False):
                nxt = stream[i + 1].text
                if nxt == "=" :
                    self.events.append((text, stream, i, "assign", (stream, i + 2)))
                elif nxt in _COMPOUND or prev in ("++", "--"):
                    self.events.append((text, stream, i, "dirty", None))
                elif nxt == "of" and prev == "(" and self.t(stream, i - 2) in ("for", "await"):
                    self.events.append((text, stream, i, "forof", (stream, i + 2)))
                elif nxt == "in" and prev == "(" and self.t(stream, i - 2) == "for":
                    self.events.append((text, stream, i, "dirty", None))
            elif text in ("]", "}") and self.t(stream, i + 1) == "=":
                open_i = self.open_of(stream, i)
                if self.t(stream, open_i - 1) not in ("const", "let", "var"):
                    for k in range(open_i, i):
                        if stream[k].kind == "id" and self.t(stream, k + 1) != ":":
                            self.events.append((stream[k].text, stream, k, "dirty", None))

    def _declaration(self, stream, i):
        kind_word = stream[i].text
        in_for = self.t(stream, i - 1) == "(" and self.t(stream, i - 2) in ("for", "await")
        scope = self.top_scope if kind_word == "var" else self.block_scope(stream, i)
        if in_for and kind_word == "var":
            scope = self.top_scope
        j = i + 1
        while j < len(stream):
            tok = stream[j]
            if tok.text in ("{", "["):
                end = self.close(stream, j)
                nxt = self.t(stream, end + 1)
                if nxt == "=":
                    self._pattern(stream, j, end, scope, "init", rhs=(stream, end + 2))
                elif in_for and nxt == "of":
                    self._pattern(stream, j, end, scope, "forof", rhs=(stream, end + 2))
                else:
                    self._pattern(stream, j, end, scope)
                j = end + 1
            elif tok.kind == "id":
                tok.declared = True
                nxt = self.t(stream, j + 1)
                if nxt == "=":
                    self.add(tok.text, "init", scope, rhs=(stream, j + 2), decl=(stream, j))
                elif in_for and nxt == "of":
                    self.add(tok.text, "forof", scope, rhs=(stream, j + 2), decl=(stream, j))
                elif in_for:
                    self.add(tok.text, "unknown", scope)
                else:
                    self.add(tok.text, "undefined", scope, decl=(stream, j))
                j += 1
            else:
                return
            if self.t(stream, j) == "=":
                j = self._skip_expr(stream, j + 1)
            if self.t(stream, j) == "," and not in_for:
                j += 1
                continue
            return

    def _callback_of(self, stream, head):
        """(stream, call_open, arg_index) when the function at `head` is a call argument."""
        if head <= 0 or self.t(stream, head - 1) not in ("(", ","):
            return None
        k, index = head - 1, 0
        while k >= 0 and stream[k].text != "(":
            if stream[k].text == ",":
                index += 1
            if stream[k].text in (")", "]", "}"):
                k = self.open_of(stream, k)
            k -= 1
        if k < 0 or self.encl[id(stream)][head] != k:
            return None
        return (stream, k, index)

    # -- evaluation --------------------------------------------------------
    def args(self, stream, open_i):
        close_i = self.close(stream, open_i)
        out, k = [], open_i + 1
        while k < close_i:
            end = k
            while end < close_i and stream[end].text != ",":
                end = self.close(stream, end) + 1 if stream[end].text in ("(", "[", "{") else end + 1
            if end > k:
                out.append((k, end))
            k = end + 1
        return out, close_i + 1

    def value_at(self, stream, start, end):
        """Value of exactly stream[start:end]; parsing never runs past `end`."""
        if start >= end or stream[start].text == "...":
            return None
        key = id(stream)
        saved = self.bounds.get(key)
        self.bounds[key] = end      # a nested evaluation may jump anywhere in the stream
        try:
            value, stop = self.expr(stream, start)
        finally:
            if saved is None:
                del self.bounds[key]
            else:
                self.bounds[key] = saved
        return value if stop == end else None

    def limit(self, stream):
        return self.bounds.get(id(stream), len(stream))

    def site_value(self, stream, j):
        value, stop = self.expr(stream, j)
        if stop >= len(stream) or stream[stop].text in (";", ",", ")", "}", "]"):
            return value
        tok = stream[stop]
        if tok.nl and tok.kind in ("id", "str", "num") and tok.text not in _CONTINUE_WORDS:
            return value
        return None

    def expr(self, stream, i, level=0):
        self.depth += 1
        try:
            if self.depth > _MAX_DEPTH:
                raise _Unprovable("expression depth")
            value, i = self.unary(stream, i)
            while i < self.limit(stream):
                op = stream[i].text
                prec = _BINARY.get(op) if stream[i].kind in ("punct", "id") else None
                if prec is None or prec <= level:
                    break
                right, i = self.expr(stream, i + 1, prec)
                if op == "+":
                    value = _concat(value, right)
                elif op in ("||", "??", "&&"):
                    value = _union([value, right])
                else:
                    value = None
            if level == 0 and i < self.limit(stream) and stream[i].text == "?":
                consequent, i = self.expr(stream, i + 1)
                if self.t(stream, i) != ":":
                    return None, i
                alternate, i = self.expr(stream, i + 1)
                value = _union([consequent, alternate])
            return value, i
        finally:
            self.depth -= 1

    def unary(self, stream, i):
        if i >= self.limit(stream):
            return None, i
        tok = stream[i]
        if tok.text == "await":
            return self.unary(stream, i + 1)
        if tok.text in ("typeof", "!", "-", "+", "void", "delete", "~"):
            _, i = self.unary(stream, i + 1)
            return None, i
        return self.postfix(stream, i)

    def postfix(self, stream, i):
        value, i = self.primary(stream, i)
        while i < self.limit(stream):
            tok = stream[i]
            if tok.text in (".", "?.") and i + 1 < len(stream) and stream[i + 1].kind == "id":
                name = stream[i + 1].text
                if self.t(stream, i + 2) == "(":
                    value, i = self.method(value, name, stream, i + 2)
                else:
                    value, i = self.member(value, name), i + 2
            elif tok.text == "[" and not tok.nl:
                value, i = self.element(value), self.close(stream, i) + 1
            elif tok.text == "(" and not tok.nl:
                value, i = None, self.close(stream, i) + 1
            elif tok.kind == "tpl" and not tok.nl:
                value, i = None, i + 1
            else:
                break
        return value, i

    def primary(self, stream, i):
        tok = stream[i]
        nxt = self.t(stream, i + 1)
        if tok.kind == "str":
            body = _unquote(tok)
            return (None if body is None else frozenset({("s", body, False)})), i + 1
        if tok.kind == "num":
            return frozenset({("s", tok.text, False)}), i + 1
        if tok.kind == "tpl":
            return self.template(tok), i + 1
        if tok.text == "(":
            close_i = self.close(stream, i)
            if self.t(stream, close_i + 1) == "=>":
                return None, self.body_end(stream, close_i + 2) + 1
            return self.value_at(stream, i + 1, close_i), close_i + 1
        if tok.text == "[":
            return self.array_literal(stream, i)
        if tok.text == "{":
            return None, self.close(stream, i) + 1
        if tok.text == "new":
            k = i + 1
            while self.t(stream, k + 1) == "." and k + 2 < len(stream):
                k += 2
            ctor = self.t(stream, k)
            if self.t(stream, k + 1) != "(":
                return None, k + 1
            items, end = self.args(stream, k + 1)
            if ctor == "URL" and k == i + 1 and len(items) == 2:
                return _url_resolve(self.value_at(stream, *items[0]),
                                    self.value_at(stream, *items[1])), end
            if ctor == "Set" and k == i + 1 and len(items) == 1:
                return _array(self.element(self.value_at(stream, *items[0]))), end
            return None, end
        if tok.text == "import" and nxt == "." and self.t(stream, i + 2) == "meta" \
                and self.t(stream, i + 3) == ".":
            field = self.t(stream, i + 4)
            value = {"url": self.file, "filename": self.file, "dirname": self.dir}.get(field)
            return (None if value is None else frozenset({("s", value, False)})), i + 5
        if tok.kind != "id":
            return None, i
        if tok.text in ("function", "async") and (tok.text == "function" or nxt in ("function", "(")):
            k = i
            while self.t(stream, k) != "(":
                k += 1
            close_i = self.close(stream, k)
            if self.t(stream, close_i + 1) == "=>":
                return None, self.body_end(stream, close_i + 2) + 1
            return None, self.body_end(stream, close_i + 1) + 1
        if nxt == "=>":
            return None, self.body_end(stream, i + 2) + 1
        if tok.text == "process" and not self.resolve("process", stream, i) and nxt == "." \
                and self.t(stream, i + 2) == "cwd" and self.t(stream, i + 3) == "(" \
                and self.t(stream, i + 4) == ")":
            return frozenset({("s", _CWD, False)}), i + 5
        if nxt == ".":
            space = self.module_kind(tok.text, stream, i)
            if space and space.endswith("ns"):
                k = i + 2
                if space == "pathns" and self.t(stream, k) == "posix" and self.t(stream, k + 1) == ".":
                    k += 2
                if space == "fsns" and self.t(stream, k) == "promises" and self.t(stream, k + 1) == ".":
                    k += 2
                if self.t(stream, k + 1) == "(":
                    return self.module_call(space[:-2], stream[k].text, stream, k + 1)
                return None, k + 1
        if nxt == "(":
            return self.named_call(tok.text, stream, i)
        return self.ident(tok.text, stream, i), i + 1

    def module_kind(self, name, stream, i):
        bindings = self.resolve(name, stream, i)
        kinds = {binding["kind"] for binding in bindings}
        if len(kinds) == 1 and next(iter(kinds)) in _MODULE_KINDS:
            return next(iter(kinds))
        return None

    def array_literal(self, stream, i):
        close_i = self.close(stream, i)
        items, _ = self.args(stream, i)
        elements, ordered = [], []
        for start, end in items:
            if stream[start].text == "...":
                elements.append(self.element(self.value_at(stream, start + 1, end)))
                ordered = None
            else:
                value = self.value_at(stream, start, end)
                elements.append(value)
                if ordered is not None:
                    ordered.append(value)
        merged = _union(elements) if elements else frozenset()
        if ordered is not None and any(v is None for v in ordered):
            ordered = None
        return _array(merged, tuple(ordered) if ordered is not None else None), close_i + 1

    def template(self, tok):
        value = frozenset({("s", "", False)})
        for k, static in enumerate(tok.parts):
            if "\\" in static:
                return None
            value = _concat(value, frozenset({("s", static, False)}))
            if k < len(tok.exprs):
                inner = tok.exprs[k]
                part, stop = self.expr(inner, 0) if inner else (None, 0)
                value = _concat(value, part if stop == len(inner) else None)
        return value

    def member(self, value, name):
        if value is None:
            return None
        out = set()
        for atom in value:
            if atom[0] == "d" and name == "name":
                out.add(_SEG)
            elif atom[0] == "d" and name in ("parentPath", "path"):
                out.add(("s", atom[1] if atom[2] else atom[1] + "/", True))
            elif atom[0] == "s" and name in ("pathname", "href"):
                out.add(atom)
            else:
                return None
        return _union([frozenset(out)])

    def element(self, value):
        if value is None:
            return None
        out = []
        for atom in value:
            if atom[0] != "a":
                return None
            out.append(atom[1])
        return _union(out)

    def element_at(self, value, position):
        """Element `position` of every array in `value` (all elements if unordered)."""
        if value is None:
            return None
        out = []
        for atom in value:
            if atom[0] != "a":
                return None
            if atom[2] is None:
                out.append(atom[1])
            elif position < len(atom[2]):
                out.append(atom[2][position])
        return _union(out)

    def method(self, value, name, stream, open_i):
        items, end = self.args(stream, open_i)
        if value is None:
            return None, end
        kinds = {atom[0] for atom in value}
        if kinds == {"a"}:
            if name in _ARRAY_SAME:
                return _array(self.element(value)), end
            if name == "concat":
                parts = [self.element(self.value_at(stream, *item)) for item in items]
                return _array(_union([self.element(value), *parts])), end
            if name == "map" and items:
                return _array(self.callback_result(stream, *items[0])), end
            if name == "join" and len(items) == 1 and len(value) == 1:
                ordered = next(iter(value))[2]
                separator = _strings(self.value_at(stream, *items[0]))
                if ordered is None or separator is None:
                    return None, end
                joined = frozenset({("s", "", False)})
                for index, part in enumerate(ordered):
                    if index:
                        joined = _concat(joined, separator)
                    joined = _concat(joined, part)
                return joined, end
            return None, end
        if kinds == {"s"}:
            if name in ("toString", "valueOf") and not items:
                return value, end
            if name in ("replace", "replaceAll") and len(items) == 2 \
                    and all(stream[s].kind == "str" and e == s + 1 for s, e in items):
                old, new = (_unquote(stream[s]) for s, _ in items)
                if old is None or new is None or any(atom[2] for atom in value):
                    return None, end
                count = 1 if name == "replace" else -1
                return frozenset(("s", atom[1].replace(old, new, count), False)
                                 for atom in value), end
        return None, end

    def callback_result(self, stream, start, end):
        k = start + 1 if stream[start].text == "async" else start
        if stream[k].kind == "id" and self.t(stream, k + 1) == "=>":
            arrow = k + 1
        elif stream[k].text == "(" and self.t(stream, self.close(stream, k) + 1) == "=>":
            arrow = self.close(stream, k) + 1
        else:
            return None
        return self.function_result({"body": (stream, arrow + 1), "arrow": True})

    def function_result(self, info):
        stream, body = info["body"]
        if info["arrow"] and self.t(stream, body) != "{":
            return self.site_value(stream, body)
        if self.t(stream, body) != "{":
            return None
        close_i = self.close(stream, body)
        values, k = [], body + 1
        while k < close_i:
            tok = stream[k]
            nested = getattr(tok, "info", None)
            if nested is not None:
                # Nested functions return to their own callers.
                k = self.body_end(stream, nested["body"][1]) + 1
                continue
            if tok.text == "return":
                if self.t(stream, k + 1) in (";", "}") or stream[k + 1].nl:
                    return None
                values.append(self.site_value(stream, k + 1))
            k += 1
        return _union(values) if values else None

    def named_call(self, name, stream, i):
        bindings = self.resolve(name, stream, i)
        if len(bindings) == 1 and bindings[0]["kind"] in ("path", "url", "os", "fs"):
            return self.module_call(bindings[0]["kind"], bindings[0]["method"], stream, i + 1)
        items, end = self.args(stream, i + 1)
        functions = [self.function_of(binding) for binding in bindings]
        if functions and all(functions):
            return _union([self.function_result(info) for info in functions]), end
        if not bindings and name == "String" and len(items) == 1:
            return _strings(self.value_at(stream, *items[0])), end
        return None, end

    def function_of(self, binding):
        if binding["kind"] == "func":
            return binding["info"]
        if binding["kind"] == "init" and not binding["assigns"] and not binding.get("element"):
            stream, rhs = binding["rhs"]
            k = rhs + 1 if self.t(stream, rhs) == "async" else rhs
            if stream[k].text == "(" and self.t(stream, self.close(stream, k) + 1) == "=>":
                return getattr(stream[self.close(stream, k) + 1], "info", None)
            if stream[k].kind == "id" and self.t(stream, k + 1) == "=>":
                return getattr(stream[k + 1], "info", None)
            if stream[k].text == "function":
                return getattr(stream[k], "info", None)
        return None

    def module_call(self, family, method, stream, open_i):
        items, end = self.args(stream, open_i)
        values = lambda: [self.value_at(stream, *item) for item in items]  # noqa: E731
        if family == "path":
            if method in ("join", "normalize"):
                return _path_join(values()), end
            if method == "resolve":
                return _path_join(values(), resolve=True), end
            if method == "dirname" and len(items) == 1:
                return _dirname(values()[0]), end
            if method == "basename" and len(items) == 1:
                return _basename(values()[0]), end
            return None, end
        if family == "url" and method in ("fileURLToPath", "pathToFileURL") and len(items) == 1:
            return _strings(values()[0]), end
        if family == "os" and method == "tmpdir" and not items:
            return frozenset({("s", _TMP, False)}), end
        if family == "fs":
            return self.fs_value(method, stream, items), end
        return None, end

    def fs_value(self, method, stream, items):
        if method in ("readdirSync", "readdir") and items:
            base = _strings(self.value_at(stream, *items[0]))
            if base is None:
                return None
            options = stream[items[1][0]:items[1][1]] if len(items) > 1 else []
            if not any(tok.text == "withFileTypes" for tok in options):
                return _array(frozenset({_SEG}))
            atoms = set()
            for atom in base:
                norm = _norm_atom(atom)
                if norm is None:
                    return None
                atoms.add(("d", norm[1] if norm[2] else norm[1].rstrip("/"), norm[2]))
            return _array(frozenset(atoms))
        if method in ("mkdtempSync", "mkdtemp") and items:
            prefix = _strings(self.value_at(stream, *items[0]))
            return None if prefix is None else frozenset(("s", a[1], True) for a in prefix)
        if method in ("realpathSync", "realpath") and items:
            return _strings(self.value_at(stream, *items[0]))
        return None

    def ident(self, name, stream, i):
        bindings = self.resolve(name, stream, i)
        if not bindings:
            if name in self.global_dirty:
                return None
            if name == "__dirname":
                return frozenset({("s", self.dir, False)})
            if name == "__filename":
                return frozenset({("s", self.file, False)})
            return None
        return _union([self.binding_value(binding) for binding in bindings])

    def binding_value(self, binding):
        key = id(binding)
        if key in self.override:
            return self.override[key]
        if key in self.cache:
            return self.cache[key]
        if key in self.active:
            raise _Cycle(key)
        if binding["dirty"]:
            return None
        self.active.add(key)
        try:
            kind = binding["kind"]
            if kind == "init":
                value = self.site_value(*binding["rhs"])
            elif kind == "forof":
                value = self.element(self.for_source(*binding["rhs"]))
            elif kind == "param":
                value = self.param(key, binding)
            elif kind == "undefined":
                value = frozenset()
            else:
                value = None
            if value is not None and binding.get("element"):
                value = self.element_at(value, binding["position"])
            values = [value]
            for kind, payload in binding["assigns"]:
                if kind == "assign":
                    values.append(self.site_value(*payload))
                else:
                    values.append(self.element(self.for_source(*payload)))
            value = _union(values)
            if value is not None and any(atom[0] == "a" for atom in value):
                value = self.array_mutations(binding, value)
        finally:
            self.active.discard(key)
        if not self.overriding:
            self.cache[key] = value
        return value

    def for_source(self, stream, start):
        close_i = self.encl[id(stream)][start]
        if close_i == -1 or stream[close_i].text != "(":
            return None
        return self.value_at(stream, start, self.close(stream, close_i))

    def references(self, binding):
        """Every token that resolves to `binding`, excluding its declaration."""
        name = binding["name"]
        decl = binding.get("decl")
        for stream in self.streams:
            for j, tok in enumerate(stream):
                if tok.kind != "id" or tok.text != name or self.t(stream, j - 1) in (".", "?."):
                    continue
                if decl and decl[0] is stream and decl[1] == j or self.in_import(stream, j):
                    continue
                if self.t(stream, j + 1) == ":" and self.t(stream, j - 1) in ("{", ","):
                    continue        # object literal key
                if binding in self.resolve(name, stream, j):
                    yield stream, j

    def array_mutations(self, binding, value):
        pushed = []
        for stream, j in self.references(binding):
            nxt, prev = self.t(stream, j + 1), self.t(stream, j - 1)
            if nxt == "." and self.t(stream, j + 2) in ("push", "unshift") \
                    and self.t(stream, j + 3) == "(":
                items, _ = self.args(stream, j + 3)
                for start, end in items:
                    pushed.append(self.element(self.value_at(stream, start + 1, end))
                                  if stream[start].text == "..." else
                                  self.value_at(stream, start, end))
            elif nxt == "." and self.t(stream, j + 2) in ("splice", "fill", "copyWithin"):
                return None
            elif nxt == "." and self.t(stream, j + 2) == "length" and self.t(stream, j + 3) == "=":
                return None
            elif nxt == "[":
                close_i = self.close(stream, j + 1)
                if self.t(stream, close_i + 1) in ("=", "+=", "-=", "++", "--"):
                    return None
            elif prev in ("(", ",") and nxt in (")", ","):
                call = self._callback_of(stream, j)
                callee = self.t(stream, call[1] - 1) if call else ""
                if callee not in _ARRAY_SAFE_CALLEES:
                    return None
            elif prev in ("=", ":", "return", "=>") and nxt in (";", ")", ",", "}", "") \
                    and prev != "return":
                return None
        if not pushed:
            return value
        extra = _union(pushed)
        if extra is None:
            return None
        return _union([_array(_union([atom[1], extra])) if atom[0] == "a" else frozenset({atom})
                       for atom in value])

    def param(self, key, binding):
        info, index, default = binding["info"], binding["index"], binding["default"]
        if info.get("callback"):
            return self.callback_param(info["callback"], index)
        if info.get("exported"):
            return None
        owner = info.get("binding")
        if owner is None and info.get("named_by"):
            stream, body = info["body"]
            candidates = [b for b in self.bind.get(info["named_by"], ())
                          if b["kind"] == "init" and self.function_of(b) is info]
            owner = candidates[0] if len(candidates) == 1 else None
        if owner is None:
            return None
        calls = []
        for stream, j in self.references(owner):
            if self.t(stream, j + 1) != "(":
                return None         # the function escapes; its callers are unknown
            items, _ = self.args(stream, j + 1)
            calls.append((stream, items))
        values, cyclic = [], []
        for stream, items in calls:
            if any(stream[s].text == "..." for s, _ in items[:index + 1]):
                return None
            try:
                if index < len(items):
                    values.append(self.value_at(stream, *items[index]))
                elif default:
                    values.append(self.value_at(*default))
                else:
                    return None
            except _Cycle as cycle:
                if cycle.key != key:
                    raise
                cyclic.append((stream, items[index]))
        base = _union(values)
        if base is None or not cyclic:
            return base
        # Self-recursive helper (directory walkers): widen to the subtrees of the
        # non-recursive arguments and prove the recursive arguments stay inside.
        widened = set(base)
        for atom in base:
            if atom[0] != "s":
                return None
            widened.add(("s", atom[1] if atom[2] else atom[1].rstrip("/") + "/", True))
        widened = frozenset(widened)
        self.override[key] = widened
        self.overriding += 1
        try:
            for stream, item in cyclic:
                result = _strings(self.value_at(stream, *item))
                if result is None or not all(_within(atom, widened) for atom in result):
                    raise _Unprovable("recursive path leaves its subtree")
        finally:
            self.overriding -= 1
            del self.override[key]
        return widened

    def callback_param(self, callback, index):
        stream, open_i, arg_index = callback
        if open_i == 0:
            return None
        callee = self.t(stream, open_i - 1)
        if stream[open_i - 1].kind == "id" and self.t(stream, open_i - 2) in (".", "?.") \
                and callee in _ARRAY_ITERATORS and arg_index == 0:
            if index != 0:
                return None
            receiver = self._receiver(stream, open_i - 2)
            return None if receiver is None else self.element(receiver)
        if callee == ")" and arg_index >= 1:
            each_open = self.open_of(stream, open_i - 1)
            if self.t(stream, each_open - 1) in ("each", "for") \
                    and self.t(stream, each_open - 2) == "." and self.t(stream, each_open - 3) in (
                        "it", "test", "describe", "bench", "concurrent", "only", "skip",
                        "sequential", "fails"):
                rows = self.element(self.value_at(stream, each_open + 1, open_i - 1))
                if rows is None:
                    return None
                if all(atom[0] == "a" for atom in rows):
                    return self.element_at(rows, index)
                return rows if index == 0 and all(atom[0] == "s" for atom in rows) else None
        return None

    def _receiver(self, stream, dot):
        start = dot - 1
        while start >= 0:
            tok = stream[start]
            if tok.text in (")", "]"):
                start = self.open_of(stream, start)
                before = stream[start - 1] if start else None
                if before is not None and (before.kind == "id" and before.text not in _CONTROL
                                           or before.text in (")", "]")):
                    start -= 1
                    continue
            elif tok.kind not in ("id", "str", "tpl"):
                return None
            if start >= 2 and self.t(stream, start - 1) in (".", "?."):
                start -= 2
                continue
            if self.t(stream, start - 1) == "new":
                start -= 1
            break
        if start < 0:
            return None
        return self.value_at(stream, start, dot)

    # -- fs calls ----------------------------------------------------------
    def prove(self, tracked):
        self.scan()
        for stream in self.streams:
            for j, tok in enumerate(stream):
                if tok.kind != "id" or self.in_import(stream, j):
                    continue
                prev, nxt = self.t(stream, j - 1), self.t(stream, j + 1)
                if prev in (".", "?."):
                    receiver = j - 2
                    while self.t(stream, receiver) in ("promises", "posix") \
                            and self.t(stream, receiver - 1) == ".":
                        receiver -= 2
                    if stream[receiver].kind == "id" and \
                            self.module_kind(stream[receiver].text, stream, receiver) == "fsns":
                        continue        # handled at the namespace token
                    if _IO_CALL.fullmatch(tok.text) and nxt == "(" and tok.text != "exec":
                        raise _Unprovable(f"{tok.text}() on an unproved receiver")
                    continue
                if self.t(stream, j + 1) == ":" and prev in ("{", ","):
                    continue            # object literal key
                bindings = self.resolve(tok.text, stream, j)
                kinds = {binding["kind"] for binding in bindings}
                if "fsns" in kinds or "fs" in kinds:
                    if len(bindings) != 1:
                        raise _Unprovable("fs binding shadowed")
                    if kinds == {"fs"}:
                        if nxt != "(":
                            raise _Unprovable(f"fs function {tok.text} escapes")
                        self.fs_call(bindings[0]["method"], stream, j + 1, tracked)
                        continue
                    k = j + 2 if nxt == "." else None
                    if k is not None and self.t(stream, k) == "promises" and self.t(stream, k + 1) == ".":
                        k += 2
                    if k is None or stream[k].kind != "id" or self.t(stream, k + 1) != "(":
                        raise _Unprovable(f"fs namespace {tok.text} escapes")
                    self.fs_call(stream[k].text, stream, k + 1, tracked)
                elif _IO_CALL.fullmatch(tok.text) and nxt == "(":
                    if bindings and all(binding["kind"] in ("import", "url", "path")
                                        or self.function_of(binding) for binding in bindings):
                        continue
                    raise _Unprovable(f"global or injected {tok.text}()")
        return self.targets

    def fs_call(self, method, stream, open_i, tracked):
        if method in _FS_INERT:
            return
        if method not in _FS_ONE_PATH and method not in _FS_TWO_PATHS:
            raise _Unprovable(f"fs method {method}")
        items, _ = self.args(stream, open_i)
        count = 2 if method in _FS_TWO_PATHS else 1
        if len(items) < count:
            raise _Unprovable("fs call without a path")
        for start, end in items[:count]:
            try:
                value = _strings(self.value_at(stream, start, end))
            except _Cycle as cycle:
                names = [b["name"] for bs in self.bind.values() for b in bs if id(b) == cycle.key]
                raise _Unprovable(f"cyclic binding {names}") from None
            if not value:
                raise _Unprovable(f"unresolved {method} path: "
                                  + " ".join(tok.text for tok in stream[start:end])[:120])
            for atom in value:
                self.target(atom, tracked)

    def target(self, atom, tracked):
        text = atom[1]
        if text.startswith(_TMP):
            return
        if not text.startswith(_ROOT):
            if text.startswith("/") or ":" in text or "\x00" in text or "\\" in text:
                raise _Unprovable("absolute or non-repository path")
            text = _CWD + "/" + text
        norm = _norm_atom(("s", text, atom[2]))
        if norm is None or not norm[1].startswith(_ROOT):
            raise _Unprovable("path escapes the repository")
        rel = norm[1][len(_ROOT) + 1:]
        if norm[2]:
            directory = rel.rpartition("/")[0]
            if directory in _BROAD_TARGETS or _GENERATED_PARTS & set(directory.split("/")):
                raise _Unprovable(f"broad or generated directory {directory!r}")
            if not any(path.startswith(rel) for path in tracked):
                raise _Unprovable(f"untracked directory {rel!r}")
            self.targets.add(("prefix", rel))
        else:
            rel = rel.rstrip("/")
            if rel in _BROAD_TARGETS or _GENERATED_PARTS & set(rel.split("/")):
                raise _Unprovable(f"broad or generated path {rel!r}")
            if rel not in tracked and not any(path.startswith(rel + "/") for path in tracked):
                raise _Unprovable(f"untracked path {rel!r}")
            self.targets.add(("exact", rel))


def _array(elements, ordered=None):
    return frozenset({("a", elements, ordered)})


def _within(atom, widened):
    for outer in widened:
        if outer[2] and atom[1].startswith(outer[1]):
            return True
        if not outer[2] and not atom[2] and outer[1] == atom[1]:
            return True
    return False


def reader_targets(path, text, tracked):
    """Proved targets of a reader (test or helper module), or None for always-on.

    A helper module's proof covers its import-time code and every function it
    exports: an exported function's parameters are unknown callers' values, so
    a path built from one is unproved and the helper stays always-on.
    """
    try:
        proof = _ReaderProof(path, text)
        return frozenset(proof.prove(tracked))
    except (_Unprovable, _Cycle, IndexError, KeyError, RecursionError):
        return None


def target_matches(targets, changed_path):
    for kind, target in targets:
        if kind == "exact":
            if changed_path == target or changed_path.startswith(target + "/"):
                return True
        elif changed_path.startswith(target) or changed_path == target.rstrip("/"):
            return True
    return False


def select(base, changed, sources, *, error=None, reader_scope=True, tracked=None,
           isolated_roots=True, styles=None, helper_scope=True):
    """sources maps EVERY tracked web source path to readable text.

    `tracked` is the complete tracked-file inventory used to prove that a
    scoped reader's targets are repository inputs; without it only the paths
    select() already knows (sources and changed) count, which can only make
    more readers always-on. Missing inventory or deleted/unsafe inputs must
    never become a partial graph. Non-importable outside-web changes are
    covered by source readers. reader_scope=False restores every reader input.
    isolated_roots=False restores the full fallback for IMPORT_ISOLATED_ROOTS.
    `styles` maps EVERY tracked web stylesheet to its text; without it a
    changed stylesheet keeps forcing the full suite. helper_scope=False keeps
    every non-test reader (helper module) always-on, as before Wave 6.
    """
    decision = {"base": base if isinstance(base, str) and SHA.fullmatch(base) else None,
                "mode": "full", "reason": error or "missing_base",
                "changed_count": len(changed) if changed is not None else 0,
                "reader_count": 0, "reader_always_count": 0,
                "reader_scoped_count": 0, "reader_scoped_selected": 0,
                "helper_scoped_count": 0, "style_changed": 0, "style_importers": 0,
                "inputs": []}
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
    known = frozenset(tracked) if tracked is not None else frozenset(sources) | frozenset(changed)
    readers = {p[4:] for p, text in sources.items()
               if p not in SETUP_FILES and is_reader(p, text)}
    decision["reader_count"] = len(readers)
    if styles is not None and any(
            not safe_path(p) or not p.startswith("web/") or not isinstance(text, str)
            or PurePosixPath(p).suffix.lower() not in STYLE_SUFFIXES
            for p, text in styles.items()):
        decision["reason"] = "inventory_unavailable"
        return decision
    scoped = {}
    for path in readers:
        if is_test_path(path) or helper_scope:
            targets = reader_targets("web/" + path, sources["web/" + path], known)
            if targets is not None:
                scoped[path] = targets
    decision["reader_scoped_count"] = len(scoped)
    decision["reader_always_count"] = len(readers) - len(scoped)
    decision["helper_scoped_count"] = sum(1 for path in scoped if not is_test_path(path))
    inputs = readers - scoped.keys()
    outside_web_ignored = 0
    outside_web_isolated = 0
    reachable_roots = None
    changed_styles = []
    for path in changed:
        if not safe_path(path):
            decision["reason"] = "unsafe_path"
            return decision
        if path.startswith("web/"):
            if is_scoped_style(path) and styles is not None:
                if path not in styles:
                    decision["reason"] = "missing_source"
                    return decision
                changed_styles.append(path)
                continue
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
    style_inputs = set()
    for path in changed_styles:
        closure = style_importers(path, sources, styles, {"web/" + reader for reader in readers})
        if closure is None:
            decision["reason"] = "global_input"
            return decision
        sheets, importers = closure
        style_inputs.update(sheet[4:] for sheet in sheets)
        style_inputs.update(source[4:] for source in importers)
    decision["style_changed"] = len(changed_styles)
    decision["style_importers"] = len(style_inputs)
    inputs.update(style_inputs)
    selected_scoped = {path for path, targets in scoped.items()
                       if not reader_scope or path in inputs
                       or any(target_matches(targets, c) for c in changed)}
    inputs.update(selected_scoped)
    decision["reader_scoped_selected"] = len(selected_scoped)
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
        # One repository-wide inventory: web sources feed the graph, and every
        # tracked path proves (or refuses) a scoped reader's targets.
        raw = git("ls-files", "-z")
        if not raw or not raw.endswith("\0"):
            raise ValueError("missing inventory")
        tracked = raw.split("\0")[:-1]
        sources, styles = {}, {}
        for path in tracked:
            if not path.startswith("web/"):
                continue
            if not safe_path(path):
                raise ValueError("unsafe inventory")
            suffix = PurePosixPath(path).suffix.lower()
            if suffix in SOURCE_SUFFIXES or suffix in STYLE_SUFFIXES:
                target = root / path
                if not target.resolve().is_relative_to(root / "web") or target.is_symlink():
                    raise ValueError("unsafe inventory")
                if suffix in SOURCE_SUFFIXES:
                    sources[path] = target.read_text(encoding="utf-8")
                elif target.stat().st_size > _MAX_STYLE_BYTES:
                    raise ValueError("stylesheet over the size bound")
                else:
                    styles[path] = target.read_text(encoding="utf-8")
        if not sources:
            raise ValueError("empty source inventory")
        # LEAF_VITEST_STYLE_SCOPE=0 / LEAF_VITEST_HELPER_SCOPE=0 restore the
        # pre-Wave-6 full fallback for stylesheets and always-on helpers.
        return select(base, changed, sources, tracked=tracked,
                      reader_scope=env.get("LEAF_VITEST_READER_SCOPE") != "0",
                      isolated_roots=env.get("LEAF_PR_FAMILY_FILTER") != "0",
                      styles=styles if env.get("LEAF_VITEST_STYLE_SCOPE") != "0" else None,
                      helper_scope=env.get("LEAF_VITEST_HELPER_SCOPE") != "0")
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

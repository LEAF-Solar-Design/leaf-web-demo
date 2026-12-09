"""Off-host selection contracts; git/process outcomes are bounded fixtures."""
import importlib.util
import posixpath
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

_spec = importlib.util.spec_from_file_location(
    "vitest_related_policy", Path(__file__).with_name("vitest_related_selection.py"))
policy = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(policy)
BASE = "a" * 40
HEAD = "b" * 40
SOURCES = {"web/src/view.jsx": "export const View = () => null",
           "web/src/plain.js": "export const plain = 1"}


def test_base_required_even_with_changed_paths(tmp_path):
    def forbidden(*a, **kw):
        pytest.fail("missing base must not invoke git")
    for env in ({}, {"LEAF_CHANGED_PATHS": '["web/src/plain.js"]'},
                {"TRUSTED_SHA": "origin/main"}, {"LEAF_VITEST_LAST_GREEN_MAIN": "HEAD~1"}):
        decision = policy.collect(tmp_path, env, run=forbidden)
        assert decision["mode"] == "full"
        assert decision["reason"] == "missing_base"


def test_full_override_bypasses_git_and_related_selection(tmp_path):
    def forbidden(*a, **kw):
        pytest.fail("full override must not invoke git")
    decision = policy.collect(tmp_path, {"TRUSTED_SHA": BASE, "LEAF_CI_FULL": "1"},
                              run=forbidden)
    assert decision["mode"] == "full" and decision["reason"] == "full_override"


def test_reader_trigger_paths_remain_inputs_but_setup_is_not_artificial_input():
    readers = {"web/scripts/next-fence-fixtures.mjs":
               "import fs from 'node:fs'; fs.readFileSync(process.argv[2])",
               "web/src/configReader.js": "require('child_process')",
               "web/vitest.setup.js": "import fs from 'node:fs'"}
    sources = {**SOURCES, **readers}
    decision = policy.select(BASE, ["web/src/view.jsx"], sources)
    assert decision["mode"] == "related"
    assert decision["inputs"] == ["scripts/next-fence-fixtures.mjs", "src/configReader.js",
                                   "src/view.jsx"]
    assert decision["reader_count"] == 2
    for path in readers:
        assert policy.select(BASE, [path], sources)["mode"] == "full"


READER = "web/src/reader.test.js"
IMPORTS = ("import fs, { readFileSync, readdirSync, existsSync } from 'node:fs'\n"
           "import path, { resolve, join, dirname } from 'node:path'\n"
           "import { fileURLToPath } from 'node:url'\n")
TRACKED = frozenset({*SOURCES, "web/src/other.js", "server/app.py", "web/src/solar/a.js",
                     "web/src/solar/b.css", "web/src/solar/deep/c.js", "web/package.json"})
PROVED = "readFileSync(new URL('./view.jsx', import.meta.url))"


SOLAR = {path: "export const x = 1" for path in (
    "web/src/solar/a.js", "web/src/solar/deep/c.js", "web/src/solar/new.js", "web/src/solarX.js")}


def scoped(body, changed, *, reader=READER, tracked=TRACKED):
    return policy.select(BASE, changed, {**SOURCES, **SOLAR, reader: IMPORTS + body},
                         tracked=tracked)


@pytest.mark.parametrize("body,target", [
    ("readFileSync('src/view.jsx', 'utf8')", "web/src/view.jsx"),
    ("readFileSync(resolve(__dirname, '../src/view.jsx'), 'utf8')", "web/src/view.jsx"),
    ("readFileSync(path.resolve(__dirname, '..', 'src', 'view.jsx'), 'utf8')", "web/src/view.jsx"),
    ("readFileSync(path.join(process.cwd(), 'src/view.jsx'), 'utf8')", "web/src/view.jsx"),
    ("readFileSync(`${process.cwd()}/src/view.jsx`, 'utf8')", "web/src/view.jsx"),
    ("fs.readFileSync(process.cwd() + '/../server/app.py', 'utf8')", "server/app.py"),
    ("readFileSync(new URL('../../server/app.py', import.meta.url), 'utf8')", "server/app.py"),
    ("const ROOT = resolve(__dirname, '..'); existsSync(resolve(ROOT, 'src/view.jsx'))",
     "web/src/view.jsx"),
    ("const ROOT = fileURLToPath(new URL('../', import.meta.url)); "
     "readFileSync(join(ROOT, 'src', 'view.jsx'))", "web/src/view.jsx"),
    ("const HERE = dirname(fileURLToPath(import.meta.url));\n"
     "const ROOT = path.resolve(HERE, '..');\nreadFileSync(join(ROOT, 'src', 'view.jsx'))",
     "web/src/view.jsx"),
    ("const __filename = fileURLToPath(import.meta.url); "
     "const __dirname = dirname(__filename); readFileSync(resolve(__dirname, 'view.jsx'))",
     "web/src/view.jsx"),
    ("readFileSync(path.join(path.dirname(__filename), 'view.jsx'))", "web/src/view.jsx"),
    ("readFileSync(resolve('src', 'view.jsx'))", "web/src/view.jsx"),
    ("let ROOT = resolve(__dirname, '..'); readFileSync(resolve(ROOT, 'src/view.jsx'))",
     "web/src/view.jsx"),
    ("function load() { const ROOT = resolve(__dirname, '..'); "
     "return readFileSync(resolve(ROOT, 'src/view.jsx')) }", "web/src/view.jsx"),
    ("const read = (file) => readFileSync(new URL(file, import.meta.url), 'utf8')\n"
     "read('./view.jsx'); read('../../server/app.py')", "web/src/view.jsx"),
    ("function source(file) { return readFileSync(resolve(process.cwd(), 'src', file)) }\n"
     "it.each(['view.jsx'])('%s', (file) => source(file))", "web/src/view.jsx"),
    ("const rows = [['view.jsx', '.selector { color: red }']]\n"
     "it.each(rows)('%s', (file, selector) => readFileSync(new URL(file, import.meta.url)))",
     "web/src/view.jsx"),
    ("const sheets = [['view', './view.jsx']].map(([name, file]) => "
     "readFileSync(new URL(file, import.meta.url)))", "web/src/view.jsx"),
    ("for (const name of ['view.jsx']) readFileSync(join(__dirname, name))", "web/src/view.jsx"),
    ("const FILES = ['src/' + 'view.jsx', ['src/vi', 'ew.jsx'].join('')]\n"
     "for (const file of FILES) readFileSync(file)", "web/src/view.jsx"),
    ("const src = `${process.cwd()}/src/components/../view.jsx`.replace('/components/../', '/')\n"
     "readFileSync(src)", "web/src/view.jsx"),
    ("await new Promise((resolve) => setTimeout(resolve, 1)); "
     "readFileSync(resolve(__dirname, 'view.jsx'))", "web/src/view.jsx"),
    ("const executor = globalThis.executor; const walkthrough = 'Worker'; "
     "const message = `outside ${executor}`; readFileSync(resolve(__dirname, 'view.jsx'))",
     "web/src/view.jsx"),
    ("const pattern = /readFileSync\\(.*\\)/; pattern.exec('x'); readFileSync('src/view.jsx')",
     "web/src/view.jsx"),
    ("readFileSync('src/view.jsx', { encoding: `utf${8}` })", "web/src/view.jsx"),
    ("const dir = mkdtempSync(join(tmpdir(), 'x-')); readFileSync(join(dir, 'out.json'))\n"
     "readFileSync('src/view.jsx')", "web/src/view.jsx"),
])
def test_proved_reader_targets_select_only_their_exact_paths(body, target):
    if "mkdtempSync" in body:
        body = ("import { mkdtempSync } from 'node:fs'\nimport { tmpdir } from 'node:os'\n" + body)
    matched = scoped(body, [target])
    assert matched["reader_scoped_count"] == matched["reader_scoped_selected"] == 1, matched
    assert matched["reader_always_count"] == 0
    assert "src/reader.test.js" in matched["inputs"]
    for unrelated in ("web/src/plain.js", "web/src/other/view.jsx", "server/other.py"):
        decision = scoped(body, [unrelated])
        assert decision["reader_scoped_count"] == 1
        assert decision["reader_scoped_selected"] == 0, (unrelated, decision)
        assert "src/reader.test.js" not in decision["inputs"]


@pytest.mark.parametrize("body,inside,outside", [
    ("for (const name of readdirSync(new URL('./solar', import.meta.url))) "
     "readFileSync(join(fileURLToPath(new URL('./solar', import.meta.url)), name))",
     ["web/src/solar/new.js", "web/src/solar/a.js", "web/src/solar/deep/c.js"],
     ["web/src/plain.js", "web/src/solarX.js"]),
    ("const SOLAR = resolve(process.cwd(), 'src/solar')\nconst files = []\n"
     "function walk(dir) {\n  for (const entry of readdirSync(dir, { withFileTypes: true })) {\n"
     "    const full = join(dir, entry.name)\n    if (entry.isDirectory()) walk(full)\n"
     "    else files.push(full)\n  }\n}\nwalk(SOLAR)\n"
     "for (const file of files) readFileSync(file, 'utf8')",
     ["web/src/solar/deep/c.js", "web/src/solar/new.js"], ["web/src/view.jsx"]),
    ("const names = readdirSync(join(__dirname, 'solar')).filter((n) => n.endsWith('.js'))\n"
     "const texts = names.map((n) => readFileSync(join(__dirname, 'solar', n)))",
     ["web/src/solar/a.js"], ["web/src/plain.js"]),
])
def test_directory_scans_scope_to_their_subtree(body, inside, outside):
    for changed in inside:
        decision = scoped(body, [changed])
        assert decision["reader_scoped_selected"] == 1, (changed, decision)
    for changed in outside:
        decision = scoped(body, [changed])
        assert decision["reader_scoped_count"] == 1
        assert decision["reader_scoped_selected"] == 0, (changed, decision)


@pytest.mark.parametrize("body", [
    "readFileSync(variable)",
    "fs.readFileSync(file)",
    "readdirSync('src')",                                  # all of web/src
    "readdirSync(process.cwd())",                          # all of web
    "existsSync(resolve(__dirname, '..', '..'))",          # the repository root
    "readFileSync('/etc/hosts')",                          # outside the repository
    "readFileSync(resolve(__dirname, '../../../outside.js'))",
    "readFileSync('src/missing.js')",                      # untracked: maybe generated
    "readFileSync('dist/index.html')",                     # build output
    "readFileSync(resolve(process.cwd(), 'node_modules/next/package.json'))",
    "function load(dir, name) { return readFileSync(resolve(dir, name)) }",
    "function load(__dirname) { return readFileSync(resolve(__dirname, 'view.jsx')) }",
    "readFileSync(resolve(__dirname, `src/${name}.jsx`))",
    "readFileSync(new URL(`./${name}.jsx`, import.meta.url))",
    "readFileSync(resolve(__dirname, 'src/' + name))",
    "readFileSync(resolve(settings.root, 'view.jsx'))",
    "readFileSync(resolve(getRoot(), 'view.jsx'))",
    PROVED + "; readFileSync(resolve(__dirname, name))",
    PROVED + "; glob('src/*.js')",
    PROVED + "; walk('src')",
    PROVED + "; import.meta.glob('src/*.js')",
    PROVED + "; exec('tool')",
    PROVED + "; spawn('tool')",
    PROVED + "; execSync('tool')",
    PROVED + "; execFileSync('tool')",
    PROVED + "; spawnSync('tool')",
    PROVED + "; new Worker('./worker.js')",
    PROVED + "; require('child_process')",
    PROVED + "; require('worker_threads')",
    PROVED + "; vi.mock('node:fs')",
    PROVED + "; await import(target)",
    PROVED + "; eval('x')",
    PROVED + "; process.chdir('..')",
    PROVED + "; const load = fs.readFileSync; load(file)",
    PROVED + "; fs[method](file)",
    PROVED + "; fs['readFileSync'](file)",
    PROVED + "; helper.readFile('x')",                      # unproved receiver
    PROVED + "; readFileFixture('x')",                      # global helper
    PROVED + "; [ './view.jsx' ].map(read); function read(file) { return readFileSync(file) }",
    "import { readdirSync as scan } from 'node:fs'; scan('src')",
    "import { readFileSync as load } from 'graceful-fs'; load('src/view.jsx')",
    "import { glob as scan } from 'glob'; readFileSync('src/view.jsx')",
    "import { execSync } from 'node:child_process'; readFileSync('src/view.jsx')",
    "import { Worker } from 'node:worker_threads'; readFileSync('src/view.jsx')",
    "const ROOT = resolve(__dirname, '..') + suffix; readFileSync(resolve(ROOT, 'view.jsx'))",
    "const ROOT = resolve(__dirname, '..')\n + suffix; readFileSync(resolve(ROOT, 'view.jsx'))",
    "let ROOT = resolve(__dirname, '..'); ROOT = variable; "
    "readFileSync(resolve(ROOT, 'src/view.jsx'))",
    "const ROOT = resolve(__dirname, '..'); "
    "function load(a, b, ROOT, c, d) { return readFileSync(resolve(ROOT, 'src/view.jsx')) }",
    "const names = readdirSync(join(__dirname, 'solar'))\n"
    "for (const n of names) readFileSync(join(__dirname, 'solar', n, '..', '..', '..', 'x'))",
    "const files = ['src/view.jsx']; mutate(files); for (const f of files) readFileSync(f)",
    "const files = ['src/view.jsx']; files.splice(0, 1, other); for (const f of files) readFileSync(f)",
    "const files = ['src/view.jsx']; files[0] = other; for (const f of files) readFileSync(f)",
])
def test_unproved_paths_and_scan_or_process_apis_remain_always_on(body):
    sources = {**SOURCES, READER: IMPORTS + body}
    decision = policy.select(BASE, ["web/src/plain.js"], sources, tracked=TRACKED)
    assert decision["reader_count"] == decision["reader_always_count"] == 1, decision
    assert decision["reader_scoped_count"] == decision["reader_scoped_selected"] == 0
    assert decision["inputs"] == ["src/plain.js", "src/reader.test.js"]


def test_untracked_targets_need_the_inventory_and_default_to_what_select_knows():
    body = IMPORTS + "readFileSync(resolve(process.cwd(), '../server/app.py'))"
    sources = {**SOURCES, READER: body}
    # Without an inventory only sources and changed paths are known.
    assert policy.select(BASE, ["web/src/plain.js"], sources)["reader_always_count"] == 1
    assert policy.select(BASE, ["server/app.py"], sources)["reader_scoped_selected"] == 1
    decision = policy.select(BASE, ["web/src/plain.js"], sources, tracked=TRACKED)
    assert decision["reader_scoped_count"] == 1 and decision["reader_scoped_selected"] == 0


def test_an_unused_fs_import_is_a_scoped_reader_with_no_targets():
    decision = scoped("// imported for a type-only reference", ["web/src/view.jsx"])
    assert decision["reader_scoped_count"] == 1 and decision["reader_scoped_selected"] == 0
    assert scoped("// unused", [READER])["reader_scoped_selected"] == 1


def test_non_test_fixed_path_helper_is_scoped_and_kill_switch_restores_it():
    # Wave 6: a helper module whose reads are proved is selected only when a
    # target (or the helper itself) changes; helper_scope=False is the rollback.
    sources = {**SOURCES, "web/src/reader.js":
               "import { readFileSync } from 'node:fs'; readFileSync('src/view.jsx', 'utf8')"}
    decision = policy.select(BASE, ["web/src/plain.js"], sources, tracked=TRACKED)
    assert decision["inputs"] == ["src/plain.js"]
    assert decision["reader_always_count"] == 0
    assert decision["reader_scoped_count"] == decision["helper_scoped_count"] == 1
    hit = policy.select(BASE, ["web/src/view.jsx"], sources, tracked=TRACKED)
    assert hit["inputs"] == ["src/reader.js", "src/view.jsx"] and hit["reader_scoped_selected"] == 1
    itself = policy.select(BASE, ["web/src/reader.js"], sources, tracked=TRACKED)
    assert itself["inputs"] == ["src/reader.js"]
    legacy = policy.select(BASE, ["web/src/plain.js"], sources, tracked=TRACKED, helper_scope=False)
    assert legacy["inputs"] == ["src/plain.js", "src/reader.js"]
    assert legacy["reader_always_count"] == 1 and legacy["helper_scoped_count"] == 0


HELPER = "web/scripts/helper.mjs"


@pytest.mark.parametrize("body", [
    # Caller-supplied paths: exported parameters, escaping functions, argv, env.
    "export function load(file) { return readFileSync(file, 'utf8') }",
    "export const load = (dir) => readdirSync(join(dir, 'x'))",
    "function load(file) { return readFileSync(file) }\nexport { load }",
    "function load(file) { return readFileSync(file) }\nexport default { load }",
    "export class Reader { read(file) { return readFileSync(file) } }",
    "readFileSync(process.argv[2])",
    "readFileSync(process.env.LEAF_FILE)",
    "export { readFileSync }",
    "export const io = fs",
    # Whole-tree scans and generated output.
    "readdirSync(resolve(__dirname, '..'))",
    "readdirSync(resolve(__dirname, '../src'))",
    "readFileSync(resolve(__dirname, '../dist/index.html'))",
    # Processes, dynamic loads and build-time reads.
    "import { execFileSync } from 'node:child_process'",
    "const mod = await import(target)",
    "const files = import.meta.glob('./*.json')",
])
def test_unprovable_helpers_stay_always_on(body):
    sources = {**SOURCES, HELPER: IMPORTS + body}
    decision = policy.select(BASE, ["web/src/plain.js"], sources, tracked=TRACKED)
    assert decision["reader_always_count"] == 1 and decision["helper_scoped_count"] == 0, decision
    assert "scripts/helper.mjs" in decision["inputs"]


def test_provable_helper_selects_by_its_targets_only():
    body = ("const HERE = dirname(fileURLToPath(import.meta.url))\n"
            "const ROOT = resolve(HERE, '..')\n"
            "export function loadRegistry() { return JSON.parse(readFileSync(join(ROOT, 'src/view.jsx'))) }\n"
            "export function solarFiles() { return readdirSync(join(ROOT, 'src/solar')) }\n")
    sources = {**SOURCES, **SOLAR, HELPER: IMPORTS + body}
    for changed, selected in ((["web/src/plain.js"], False), (["web/src/view.jsx"], True),
                              (["web/src/solar/deep/c.js"], True), (["web/src/solarX.js"], False),
                              ([HELPER], True)):
        decision = policy.select(BASE, changed, sources, tracked=TRACKED | {HELPER})
        assert decision["helper_scoped_count"] == 1
        assert ("scripts/helper.mjs" in decision["inputs"]) is selected, (changed, decision)


def test_reader_scope_kill_switch_restores_all_inputs_and_collect_passes_flag(tmp_path):
    sources = {**SOURCES,
               "web/src/fixed.test.js": IMPORTS + "readFileSync('src/view.jsx')",
               "web/src/dynamic.test.js": IMPORTS + "readFileSync(file)",
               "web/src/reader.js": "require('fs').readFileSync('view.jsx')",
               "web/vitest.setup.js": "require('fs')"}
    expected = ["src/dynamic.test.js", "src/fixed.test.js", "src/plain.js", "src/reader.js"]
    assert policy.select(BASE, ["web/src/plain.js"], sources, reader_scope=False)["inputs"] == expected
    assert "src/fixed.test.js" not in policy.select(BASE, ["web/src/plain.js"], sources)["inputs"]
    for path, text in sources.items():
        target = tmp_path / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")

    def git(argv, **kwargs):
        if "rev-parse" in argv:
            out = BASE + "\n"
        elif "merge-base" in argv:
            out = HEAD + "\n"
        elif "diff" in argv:
            out = "web/src/plain.js\0"
        else:
            assert "ls-files" in argv and "web/" not in argv
            out = "\0".join(sources) + "\0"
        return SimpleNamespace(returncode=0, stdout=out)

    disabled = policy.collect(tmp_path, {"TRUSTED_SHA": BASE, "LEAF_VITEST_READER_SCOPE": "0"}, run=git)
    assert disabled["inputs"] == expected
    assert disabled["reader_scoped_selected"] == disabled["reader_scoped_count"] == 1
    enabled = policy.collect(tmp_path, {"TRUSTED_SHA": BASE, "LEAF_VITEST_READER_SCOPE": "1"}, run=git)
    assert enabled["inputs"] == [path for path in expected if path != "src/fixed.test.js"]


def test_reader_decision_counts_partition_all_readers():
    sources = {**SOURCES,
               "web/src/matched.test.js": IMPORTS + "readFileSync('src/view.jsx')",
               "web/src/unmatched.spec.js": IMPORTS + 'fs.existsSync("src/other.js")',
               "web/src/dynamic.test.js": IMPORTS + "readFileSync(file)",
               "web/src/reader.js": "require('node:fs').readFileSync('other.js')",
               "web/vitest.setup.js": "require('fs')"}
    decision = policy.select(BASE, ["web/src/view.jsx"], sources, tracked=TRACKED)
    assert decision["reader_count"] == 4
    assert decision["reader_always_count"] == 2
    assert decision["reader_scoped_count"] == 2
    assert decision["reader_scoped_selected"] == 1
    assert decision["reader_count"] == decision["reader_always_count"] + decision["reader_scoped_count"]
    assert decision["inputs"] == ["src/dynamic.test.js", "src/matched.test.js", "src/reader.js", "src/view.jsx"]
    changed_reader = policy.select(BASE, ["web/src/unmatched.spec.js"], sources, tracked=TRACKED)
    assert changed_reader["reader_scoped_selected"] == 1
    assert "src/unmatched.spec.js" in changed_reader["inputs"]
    for key in ("reader_count", "reader_always_count", "reader_scoped_count", "reader_scoped_selected"):
        assert policy.select(None, None, None)[key] == 0


def test_unrelated_change_selects_only_ten_dynamic_readers_in_synthetic_tree():
    fixed = {f"web/src/fixed{i}.test.js": IMPORTS + f"readFileSync('src/target{i}.js')"
             for i in range(10)}
    dynamic = {f"web/src/dynamic{i}.test.js": IMPORTS + "readFileSync(path.join(dir, name))"
               for i in range(10)}
    tracked = TRACKED | {f"web/src/target{i}.js" for i in range(10)}
    decision = policy.select(BASE, ["web/src/plain.js"], {**SOURCES, **fixed, **dynamic},
                             tracked=tracked)
    assert decision["mode"] == "related"
    assert decision["inputs"] == sorted(["src/plain.js", *(path[4:] for path in dynamic)])
    assert len(decision["inputs"]) == 11
    assert decision["reader_count"] == 20
    assert decision["reader_always_count"] == decision["reader_scoped_count"] == 10
    assert decision["reader_scoped_selected"] == 0


def _real_tree():
    repo = Path(__file__).resolve().parents[2]
    try:
        listed = subprocess.run(["git", "ls-files", "-z"], cwd=repo, check=True,
                                capture_output=True, text=True, encoding="utf-8",
                                timeout=30).stdout.split("\0")[:-1]
    except (OSError, subprocess.SubprocessError):
        listed = []
    if not listed:
        # A snapshot without .git: every file on disk (a superset of tracked).
        skip = {".git", "node_modules", ".next", "dist", "__pycache__"}
        listed = [path.relative_to(repo).as_posix() for path in repo.rglob("*")
                  if path.is_file() and not skip & set(path.relative_to(repo).parts)]
    sources = {path: (repo / path).read_text(encoding="utf-8") for path in listed
               if path.startswith("web/") and Path(path).suffix in policy.SOURCE_SUFFIXES
               and (repo / path).is_file()}
    return frozenset(listed), sources


def test_every_scoped_reader_on_the_real_tree_is_selected_by_each_of_its_targets():
    """Recall self-check: a change to any proved target selects its reader."""
    tracked, sources = _real_tree()
    readers = [path for path, text in sources.items()
               if path not in policy.SETUP_FILES and policy.is_reader(path, text)
               and policy.is_test_path(path)]
    scoped_count = 0
    for path in readers:
        targets = policy.reader_targets(path, sources[path], tracked)
        if targets is None:
            continue
        scoped_count += 1
        for kind, target in targets:
            assert kind in ("exact", "prefix")
            assert target not in ("", "web", "web/src") and not target.startswith(("/", ".."))
            probes = [target] if kind == "exact" else [target + "zz_probe.js", target.rstrip("/")]
            if kind == "exact":
                assert target in tracked or any(p.startswith(target + "/") for p in tracked)
                probes.append(target + "/zz_probe.js")
            for probe in probes:
                assert policy.target_matches(targets, probe), (path, target, probe)
    # Ratchet: most source-contract readers are scoped. A large drop means the
    # proof regressed into always-on selection (cost), never into a missed test.
    assert scoped_count >= 150, scoped_count


def test_config_only_suppresses_triggers_for_verified_related_execution():
    config = (Path(__file__).resolve().parents[2] / "web/vitest.config.js").read_text(encoding="utf-8")
    assert "process.env.LEAF_VITEST_VERIFIED_RELATED === '1'" in config
    assert "process.env.LEAF_CI_FULL !== '1'" in config
    assert "process.argv.includes('related')" in config
    assert "forceRerunTriggers: verifiedRelated ? [] : [" in config
    assert "setupFiles: ['./vitest.setup.js']" in config
    for trigger in ("**/*config*", "**/*setup*", "**/*fixture*", "**/public/**",
                    "**/vendor/**", "**/generated/**", "../contract/**", "../scripts/**"):
        assert repr(trigger) in config


@pytest.mark.parametrize("env,revision,ancestry", [
    ({"TRUSTED_SHA": BASE}, BASE + "...HEAD", "--all"),
    ({"LEAF_VITEST_PR_BASE": BASE, "CODEBUILD_WEBHOOK_EVENT": "PULL_REQUEST_UPDATED"},
     BASE + "...HEAD", "--all"),
    ({"LEAF_VITEST_LAST_GREEN_MAIN": BASE}, BASE + "..HEAD", "--is-ancestor"),
    ({"TRUSTED_SHA": "b" * 40, "LEAF_VITEST_LAST_GREEN_MAIN": BASE,
      "CODEBUILD_WEBHOOK_HEAD_REF": "refs/heads/main"}, BASE + "..HEAD", "--is-ancestor"),
    ({"LEAF_CI_BASE_SHA": BASE, "TRUSTED_SHA": HEAD,
      "LEAF_VITEST_PR_BASE": HEAD, "CODEBUILD_WEBHOOK_EVENT": "PULL_REQUEST_UPDATED"},
     BASE + "...HEAD", "--all"),
    ({"LEAF_CI_LAST_JUDGED_SHA": BASE, "LEAF_VITEST_LAST_GREEN_MAIN": HEAD,
      "LEAF_CI_BASE_SHA": HEAD, "CODEBUILD_WEBHOOK_EVENT": "PUSH",
      "CODEBUILD_WEBHOOK_HEAD_REF": "refs/heads/main"}, BASE + "..HEAD", "--is-ancestor"),
    ({"LEAF_VITEST_LAST_GREEN_MAIN": BASE, "LEAF_CI_BASE_SHA": HEAD,
      "CODEBUILD_WEBHOOK_EVENT": "PUSH"}, BASE + "..HEAD", "--is-ancestor"),
    ({"LEAF_CI_BASE_SHA": BASE, "CODEBUILD_WEBHOOK_EVENT": "PUSH",
      "CODEBUILD_WEBHOOK_HEAD_REF": "refs/heads/main"}, BASE + "..HEAD", "--is-ancestor"),
])
def test_explicit_comparison_and_inventory(tmp_path, env, revision, ancestry):
    target = tmp_path / "web/src/view.jsx"
    target.parent.mkdir(parents=True)
    target.write_text(SOURCES["web/src/view.jsx"], encoding="utf-8")
    calls = []

    def git(argv, **kwargs):
        calls.append(argv)
        assert kwargs["timeout"] == 30 and kwargs["cwd"] == tmp_path
        assert "shell" not in kwargs
        if "rev-parse" in argv:
            out = (HEAD if "HEAD^{commit}" in argv else BASE) + "\n"
        elif "merge-base" in argv:
            out = "c" * 40 + "\n" if "--all" in argv else ""
        elif "diff" in argv:
            out = "web/src/view.jsx\0"
        else:
            assert "ls-files" in argv
            out = "web/src/view.jsx\0"
        return SimpleNamespace(returncode=0, stdout=out)

    decision = policy.collect(tmp_path, env, run=git)
    assert decision["mode"] == "related"
    assert decision["base"] == BASE
    assert decision["inputs"] == ["src/view.jsx"]
    assert any(ancestry in call for call in calls)
    diff = next(call for call in calls if "diff" in call)
    assert revision in diff and "-z" in diff and "--no-renames" in diff
    assert "--changed" not in diff


@pytest.mark.parametrize("invalid", ["", "origin/main", "a" * 39, "g" * 40])
@pytest.mark.parametrize("env,key", [
    ({"CODEBUILD_WEBHOOK_EVENT": "PULL_REQUEST_UPDATED", "TRUSTED_SHA": BASE,
      "LEAF_VITEST_PR_BASE": BASE}, "LEAF_CI_BASE_SHA"),
    ({"CODEBUILD_WEBHOOK_EVENT": "PUSH", "LEAF_VITEST_LAST_GREEN_MAIN": BASE,
      "LEAF_CI_BASE_SHA": BASE}, "LEAF_CI_LAST_JUDGED_SHA"),
    ({"CODEBUILD_WEBHOOK_EVENT": "PUSH", "LEAF_CI_BASE_SHA": BASE},
     "LEAF_VITEST_LAST_GREEN_MAIN"),
    ({"CODEBUILD_WEBHOOK_EVENT": "PUSH"}, "LEAF_CI_BASE_SHA"),
])
def test_invalid_preferred_base_does_not_select_lower_priority(tmp_path, invalid, env, key):
    def forbidden(*a, **kw):
        pytest.fail("invalid preferred base must not invoke git")
    decision = policy.collect(tmp_path, {**env, key: invalid}, run=forbidden)
    assert decision["mode"] == "full" and decision["reason"] == "missing_base"


@pytest.mark.parametrize("key", ["LEAF_CI_BASE_SHA", "LEAF_CI_LAST_JUDGED_SHA",
                                 "LEAF_VITEST_LAST_GREEN_MAIN"])
def test_main_self_base_falls_back_before_diff(tmp_path, key):
    def git(argv, **kw):
        assert "rev-parse" in argv
        return SimpleNamespace(returncode=0, stdout=HEAD.upper() + "\n")
    decision = policy.collect(tmp_path, {"CODEBUILD_WEBHOOK_EVENT": "PUSH", key: HEAD}, run=git)
    assert decision["mode"] == "full" and decision["reason"] == "main_base_is_head"


@pytest.mark.parametrize("event,key", [
    ("PULL_REQUEST_UPDATED", "LEAF_CI_BASE_SHA"),
    ("PUSH", "LEAF_CI_LAST_JUDGED_SHA"),
    ("PUSH", "LEAF_CI_BASE_SHA"),
])
def test_unresolvable_preferred_base_falls_back(tmp_path, event, key):
    def git(argv, **kw):
        assert "rev-parse" in argv and BASE + "^{commit}" in argv
        return SimpleNamespace(returncode=1, stdout="")
    env = {"CODEBUILD_WEBHOOK_EVENT": event, key: BASE, "TRUSTED_SHA": HEAD}
    if key == "LEAF_CI_LAST_JUDGED_SHA":
        env["LEAF_VITEST_LAST_GREEN_MAIN"] = HEAD
        env["LEAF_CI_BASE_SHA"] = HEAD
    decision = policy.collect(tmp_path, env, run=git)
    assert decision["mode"] == "full"
    assert decision["reason"] == "comparison_or_inventory_unavailable"


@pytest.mark.parametrize("failure", ["head", "ancestor"])
def test_main_requires_resolved_head_and_ancestor(tmp_path, failure):
    def git(argv, **kw):
        if "rev-parse" in argv:
            out = ("invalid" if failure == "head" else HEAD) if "HEAD^{commit}" in argv else BASE
            return SimpleNamespace(returncode=0, stdout=out)
        assert "merge-base" in argv and "--is-ancestor" in argv
        assert failure == "ancestor"
        return SimpleNamespace(returncode=1, stdout="")
    decision = policy.collect(tmp_path, {"CODEBUILD_WEBHOOK_EVENT": "PUSH",
                                        "LEAF_CI_LAST_JUDGED_SHA": BASE}, run=git)
    assert decision["mode"] == "full"
    assert decision["reason"] == "comparison_or_inventory_unavailable"


@pytest.mark.parametrize("failure", ["rev-parse", "merge-base", "diff", "ls-files", "timeout", "ambiguous"])
def test_unavailable_git_inputs_fall_back(tmp_path, failure):
    def git(argv, **kw):
        if failure == "timeout":
            raise subprocess.TimeoutExpired(argv, 30)
        if failure in argv:
            return SimpleNamespace(returncode=1, stdout="")
        if "rev-parse" in argv:
            out = BASE
        elif "merge-base" in argv:
            out = ("b" * 40 + "\n") * (2 if failure == "ambiguous" else 1)
        elif "diff" in argv:
            out = ""
        else:
            out = "web/src/missing.js\0"
        return SimpleNamespace(returncode=0, stdout=out)
    assert policy.collect(tmp_path, {"TRUSTED_SHA": BASE}, run=git)["mode"] == "full"


@pytest.mark.parametrize("path,reason", [
    ("web/src/deleted.js", "deleted_or_missing_path"),
    ("../outside.js", "unsafe_path"),
])
def test_local_diff_deleted_and_unsafe_paths(tmp_path, path, reason):
    def git(argv, **kw):
        if "rev-parse" in argv:
            out = HEAD if "HEAD^{commit}" in argv else BASE
        elif "merge-base" in argv:
            out = ""
        else:
            assert "diff" in argv  # Unsafe/deleted diff fails before inventory.
            out = path + "\0"
        return SimpleNamespace(returncode=0, stdout=out)
    decision = policy.collect(tmp_path, {"LEAF_VITEST_LAST_GREEN_MAIN": BASE}, run=git)
    assert decision["mode"] == "full" and decision["reason"] == reason


@pytest.mark.parametrize("path", [
    "../web/src/plain.js", "/web/src/plain.js", "web//src/plain.js",
    "web/src/../plain.js", "web/src/a\n.js", "web\\src\\plain.js", "-flag.js", "web/-flag.js",
    "web/src/a&echo.js", "web/src/%SECRET%.js",
])
def test_unsafe_paths_fall_back(path):
    assert policy.select(BASE, [path], SOURCES)["mode"] == "full"


@pytest.mark.parametrize("path", [
    "web/vitest.config.js", "web/vitest.setup.js", "web/package.json",
    "web/package-lock.json", "web/src/__fixtures__/a.js",
    "web/src/mocks/a.js", "web/src/test-utils/a.js", "web/src/testing/a.js",
    "web/src/generated/input.js", "web/public/engine.wasm", "web/src/vendor/pin.js",
    "web/src/view.css", "web/src/icon.svg", "web/src/testTimeScale.js",
])
def test_global_inputs_fall_back(path):
    decision = policy.select(BASE, [path], {**SOURCES, path: ""} if path.startswith("web/")
                             and Path(path).suffix in policy.SOURCE_SUFFIXES else SOURCES)
    assert decision["mode"] == "full" and decision["reason"] == "global_input"


@pytest.mark.parametrize("path", [
    "server/app.py", "server/tests/test_x.py", "platform/db/x.sql", "docs/a.md",
    "tools/run.sh", "scripts/test-harness.py", "server/APP.PY",
])
def test_non_importable_outside_changes_select_readers(path):
    sources = {**SOURCES, "web/src/read.js": "require('fs')",
               "web/tools/shared.cjs": "require('child_process')"}
    decision = policy.select(BASE, [path], sources)
    assert decision["mode"] == "related"
    assert decision["reason"] == "source_graph_and_readers"
    assert decision["outside_web_ignored"] == 1
    assert decision["inputs"] == ["src/read.js", "tools/shared.cjs"]
    assert policy.valid_related_result(decision, 5)


@pytest.mark.parametrize("outside", [["server/app.py"], ["server/app.py", "docs/a.md"]])
def test_mixed_web_and_non_importable_outside_changes_select_sources_and_readers(outside):
    sources = {**SOURCES, "web/src/read.js": "require('fs')"}
    decision = policy.select(BASE, ["web/src/view.jsx", *outside], sources)
    assert decision["mode"] == "related"
    assert decision["reason"] == "source_graph_and_readers"
    assert decision["inputs"] == ["src/read.js", "src/view.jsx"]
    assert decision["outside_web_ignored"] == len(outside)
    assert policy.valid_related_result(decision, 5)


@pytest.mark.parametrize("path", [
    "other/library.js", "scripts/shared.js", "contract/x.json", "vendor/a.py",
    "scripts/ci/x.py", ".codebuild/ci.sh", ".leaf-ci/ci.sh", ".github/ci.sh",
    "Makefile", "pyproject.toml", "pnpm-lock.yaml", "harness",
    "server/data.json", "server/style.css", "device-agent/src/a.ts",
])
def test_importable_or_protected_outside_changes_fall_back(path):
    decision = policy.select(BASE, [path], SOURCES)
    assert decision["mode"] == "full" and decision["reason"] == "outside_web"


HARNESS_READER = {"web/src/read.js": "require('fs')"}


@pytest.mark.parametrize("path", [
    "harness/src/agent/converseLoop.ts", "harness/test/a.test.ts", "harness/package.json",
])
def test_isolated_root_change_unreachable_from_vitest_selects_readers(path):
    decision = policy.select(BASE, [path], {**SOURCES, **HARNESS_READER})
    assert decision["mode"] == "related"
    assert decision["inputs"] == ["src/read.js"]
    assert decision["outside_web_ignored"] == 1 and decision["outside_web_isolated"] == 1
    assert policy.valid_related_result(decision, 3)


def test_pr_4135_shape_selects_related_instead_of_all_files():
    # #4135 changed harness .ts, server .py and web sources; the harness edits
    # alone forced all 631 web Vitest files through six full shards.
    changed = ["harness/src/agent/converseLoop.ts", "harness/test/conversePlanMode.test.ts",
               "server/turn_runner.py", "web/src/view.jsx"]
    decision = policy.select(BASE, changed, {**SOURCES, **HARNESS_READER})
    assert decision["mode"] == "related"
    assert decision["inputs"] == ["src/read.js", "src/view.jsx"]
    assert (decision["outside_web_ignored"], decision["outside_web_isolated"]) == (3, 2)


@pytest.mark.parametrize("extra", [
    # Direct relative import from the Vitest include tree.
    {"web/src/a.js": "import { x } from '../../harness/src/x.ts'"},
    # Reached only through a helper outside src/ that src/ imports.
    {"web/src/a.js": "import h from '../lib/h.js'",
     "web/lib/h.js": "export * from '../../harness/src/x.ts'"},
    # Directory and template-prefix specifiers pull in every source below.
    {"web/src/a.js": "const m = await import(`../tools/${name}`)",
     "web/tools/t.js": "export { y } from '../../harness/y.ts'"},
    # require, vi.mock and side-effect forms.
    {"web/src/a.test.js": "vi.mock('../../harness/src/x.ts')"},
    {"web/src/a.cjs": "const x = require('../../harness/x.cjs')"},
    {"web/src/a.js": "import '../../harness/side.ts'"},
    # A non-reader Worker or asset URL.
    {"web/src/a.js": "new Worker(new URL('../../harness/w.js', import.meta.url))"},
    # Computed or absolute paths naming the root in a non-reader.
    {"web/src/a.js": "const p = `${root}/harness/src/x.ts`; export default p"},
    {"web/src/a.js": "import path from 'node:path'; export const p = path.join(r, 'harness')"},
    # A specifier reaching the repository root could name any root.
    {"web/src/a.js": "const m = await import(`../../${name}`)"},
    # Vitest loads its own config and setup file.
    {"web/vitest.config.js": "import x from '../harness/cfg.js'"},
    {"web/vitest.setup.js": "import '../harness/setup.js'"},
])
def test_isolated_root_change_reachable_from_vitest_falls_back(extra):
    decision = policy.select(BASE, ["harness/src/x.ts"], {**SOURCES, **HARNESS_READER, **extra})
    assert decision["mode"] == "full" and decision["reason"] == "outside_web"


@pytest.mark.parametrize("extra", [
    # Prose and data values never name a path.
    {"web/src/a.jsx": "// the authoring agent's harness/broker was unreachable"},
    {"web/src/a.js": "export const row = { source: 'harness' }"},
    # Spawned scripts and fs paths in readers are covered because readers run.
    {"web/src/a.test.js": "import fs from 'node:fs'; fs.readFileSync('../../harness/x.json')"},
    {"web/src/a.test.js": "const d = fileURLToPath(new URL('../../', import.meta.url)); "
                          "readFileSync(join(d, 'harness', 'x.json'))"},
    # Not loaded by Vitest: e2e specs and vite.config when vitest.config exists.
    {"web/e2e/a.spec.mjs": "import h from '../../harness/src/x.ts'"},
    {"web/vitest.config.js": "export default {}",
     "web/vite.config.js": "import p from '../harness/plugin.js'"},
])
def test_isolated_root_ignores_unloaded_or_reader_references(extra):
    decision = policy.select(BASE, ["harness/src/x.ts"], {**SOURCES, **HARNESS_READER, **extra})
    assert decision["mode"] == "related" and decision["outside_web_isolated"] == 1


def test_vite_config_is_a_seed_without_vitest_config():
    sources = {**SOURCES, **HARNESS_READER, "web/vite.config.js": "import p from '../harness/plugin.js'"}
    assert policy.select(BASE, ["harness/src/x.ts"], sources)["reason"] == "outside_web"


def test_isolated_roots_kill_switch_restores_full_fallback(tmp_path):
    sources = {**SOURCES, **HARNESS_READER}
    decision = policy.select(BASE, ["harness/src/x.ts"], sources, isolated_roots=False)
    assert decision["mode"] == "full" and decision["reason"] == "outside_web"
    for path, text in {**sources, "harness/src/x.ts": "export {}"}.items():
        target = tmp_path / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")

    def git(argv, **kwargs):
        if "rev-parse" in argv:
            out = BASE + "\n"
        elif "merge-base" in argv:
            out = HEAD + "\n"
        elif "diff" in argv:
            out = "harness/src/x.ts\0"
        else:
            assert "ls-files" in argv
            out = "\0".join(sources) + "\0"
        return SimpleNamespace(returncode=0, stdout=out)

    for value, mode in ((None, "related"), ("1", "related"), ("0", "full")):
        env = {"TRUSTED_SHA": BASE}
        if value is not None:
            env["LEAF_PR_FAMILY_FILTER"] = value
        assert policy.collect(tmp_path, env, run=git)["mode"] == mode


def test_reachable_roots_is_a_bounded_closure():
    sources = {f"web/src/m{i}.js": f"import x from './m{i + 1}.js'" for i in range(300)}
    sources["web/src/m300.js"] = "import h from '../../harness/x.ts'"
    assert policy.vitest_reachable_roots(sources) == {"harness"}


@pytest.mark.parametrize("changed", [[], ["server/app.py"], ["server/app.py", "docs/a.md"]])
def test_no_readers_or_changed_web_sources_fall_back(changed):
    decision = policy.select(BASE, changed, SOURCES)
    assert decision["mode"] == "full" and decision["reason"] == "no_inputs"


def test_missing_deleted_source_and_inventory_fall_back():
    assert policy.select(BASE, ["web/src/deleted.js"], SOURCES)["reason"] == "missing_source"
    assert policy.select(BASE, [], None)["reason"] == "inventory_unavailable"
    assert policy.select(BASE, [], {"web/src/a.js": None})["mode"] == "full"


MODULE_READS = [
    "import { readFile as load } from 'node:fs/promises'; await load(path)",
    "const io = require('fs'); io.readFileSync(path)",
    "import * as disk from 'node:fs'; disk.readdir(path)",
    "const { existsSync: present } = require('fs')",
    "import { spawn as child } from 'node:child_process'",
    "const cp = require('child_process')",
    "const disk = await import('node:fs')",
    "const real = await vi.importActual(`fs`)",
    "import { Worker } from 'worker_threads'",
    "import { globSync } from 'tinyglobby'",
    "const require = createRequire(import.meta.url)",
    "const disk = process.getBuiltinModule('fs')",
    "const files = import.meta.glob('../../server/*.py', { eager: true })",
    "import source from '../../server/app.py?raw'",
]
# Call-shaped I/O with no module evidence: always-on in a test file, where the
# input selects only that test; never in a production or helper module.
TEST_ONLY_CALLS = [
    "new Worker(new URL('./worker.js', import.meta.url))",
    "const fixture = fileURLToPath(new URL('./fixture', import.meta.url))",
    "readFileSync(path)", "readdirSync(path)", "exists(path)",
]


@pytest.mark.parametrize("text", MODULE_READS)
def test_all_source_readers_and_shared_helpers_are_inputs(text):
    sources = {**SOURCES, "web/src/rules.test.js": text, "web/tools/shared.cjs": text}
    decision = policy.select(BASE, ["web/src/view.jsx"], sources)
    assert decision["mode"] == "related"
    assert decision["reader_count"] == 2
    assert decision["inputs"] == ["src/rules.test.js", "src/view.jsx", "tools/shared.cjs"]
    assert "src/plain.js" not in decision["inputs"]


@pytest.mark.parametrize("text", TEST_ONLY_CALLS)
def test_call_shaped_io_is_a_reader_only_in_test_files(text):
    sources = {**SOURCES, "web/src/rules.test.js": text, "web/tools/shared.cjs": text}
    decision = policy.select(BASE, ["web/src/view.jsx"], sources)
    assert decision["reader_count"] == 1
    assert decision["inputs"] == ["src/rules.test.js", "src/view.jsx"]


@pytest.mark.parametrize("text", [
    # Real shapes from web/src/App.jsx, api.js, engineWorker.js and the solar
    # editors that made 477 always-on inputs before 2026-12-08.
    "// Off the main thread in a Web Worker\nexport const a = 1",
    "return new Worker(new URL('./engineWorker.js', import.meta.url), { type: 'module' })",
    "const names = ['module', 'obstruction', 'roof', 'trackers']",
    "window.open(url); dialog.close(); if (existsInCatalog(id)) spawnToast('saved')",
    "const href = 'file:///tmp/x'; const fs = props.fs; const subprocess = 1",
    "if (has('delete', 'remove') && has('panel', 'module')) return 1",
])
def test_production_ui_words_are_not_readers(text):
    sources = {**SOURCES, "web/src/App.jsx": text, "web/src/App.test.jsx": "import App from './App.jsx'"}
    for changed in (["server/app.py"], ["web/src/view.jsx"]):
        decision = policy.select(BASE, changed, sources)
        assert decision["reader_count"] == 0
        assert "src/App.jsx" not in decision.get("inputs", [])


def test_is_reader_partitions_test_and_production_paths():
    assert policy.is_reader("web/src/a.test.jsx", "readFileSync(p)")
    assert policy.is_reader("web/src/__tests__/a.js", "new Worker(u)")
    assert not policy.is_reader("web/src/a.jsx", "readFileSync(p)")
    assert policy.is_reader("web/src/a.jsx", "import fs from 'fs'")
    assert policy.is_reader("web/src/a.jsx", 'import m from "node:module"')
    assert not policy.is_reader("web/src/a.test.jsx", "const t = { type: 'module' }; fs; Worker")


def test_normal_sources_include_readers_and_external_sources_fall_back():
    sources = {**SOURCES, "web/src/read.js": "require('fs')"}
    assert policy.select(BASE, ["web/src/plain.js", "web/src/view.jsx"], sources)["mode"] == "related"
    assert policy.select(BASE, [], sources)["inputs"] == ["src/read.js"]
    decision = policy.select(BASE, ["scripts/shared.js"], sources)
    assert decision["mode"] == "full" and decision["reader_count"] == 1


def test_related_command_preserves_fixed_tests_flags_and_reporters():
    tail = ["--shard=2/3", "--exclude=src/stage.test.js", "--maxWorkers=2",
            "src/fail30.test.jsx", "--reporter=default", "--reporter=/tmp/leaf.mjs"]
    argv = policy.related_argv(["npm", "run", "test:unit", "--", *tail], ["src/a b.jsx"])
    assert argv == ["npx", "vitest", "related", "src/a b.jsx", "--run", "--passWithNoTests", *tail]
    assert "run" not in argv
    assert policy.related_argv(["npm.cmd", "run", "test:unit", "--"], [])[0] == "npx.cmd"


def test_empty_result_requires_explicit_valid_evidence():
    decision = policy.select(BASE, [], {**SOURCES, "web/src/read.js": "require('fs')"})
    assert decision["outside_web_ignored"] == 0
    decision.pop("inputs")
    assert policy.valid_related_result(decision, 1)
    assert not policy.valid_related_result(decision, 0)
    decision["empty"] = True
    assert policy.valid_related_result(decision, 0)
    for executed in (-1, True, None):
        assert not policy.valid_related_result(decision, executed)
    assert not policy.valid_related_result({**decision, "mode": "full"}, 0)
    assert not policy.valid_related_result({**decision, "base": None}, 0)


# --- Wave 6: component stylesheets -------------------------------------------
STYLES = {"web/src/site/panel.css": ".panel { color: red }",
          "web/src/site/base.css": ".base { margin: 0 }",
          "web/src/site/theme.css": "@import './base.css';\n.theme {}",
          "web/src/site/panel.module.css": ".x { composes: base from './base.css' }"}
CSS_SOURCES = {**SOURCES,
               "web/src/site/Panel.jsx": "import './panel.css'\nexport const Panel = () => null",
               "web/src/site/Theme.jsx": "import \"./theme.css\"\nexport const Theme = 1",
               "web/src/site/Module.jsx": "import styles from './panel.module.css?used'\nexport default styles",
               "web/src/site/Unrelated.jsx": "export const Unrelated = 1"}


def css_select(changed, *, sources=CSS_SOURCES, styles=STYLES, **kwargs):
    return policy.select(BASE, changed, sources, styles=styles, **kwargs)


def test_component_stylesheet_selects_itself_and_its_importers_only():
    decision = css_select(["web/src/site/panel.css"])
    assert decision["mode"] == "related", decision
    assert decision["inputs"] == ["src/site/Panel.jsx", "src/site/panel.css"]
    assert decision["style_changed"] == 1 and decision["style_importers"] == 2
    module = css_select(["web/src/site/panel.module.css"])
    assert module["inputs"] == ["src/site/Module.jsx", "src/site/panel.module.css"]


def test_stylesheet_closure_follows_imports_and_composes_between_sheets():
    decision = css_select(["web/src/site/base.css"])
    assert decision["mode"] == "related", decision
    assert decision["inputs"] == ["src/site/Module.jsx", "src/site/Theme.jsx", "src/site/base.css",
                                  "src/site/panel.module.css", "src/site/theme.css"]


def test_stylesheet_change_keeps_readers_and_selects_scoped_readers_by_target():
    sources = {**CSS_SOURCES,
               "web/src/site/tokens.test.js": IMPORTS + "readFileSync('src/site/panel.css', 'utf8')",
               "web/src/site/other.test.js": IMPORTS + "readFileSync('src/site/theme.css', 'utf8')",
               "web/src/site/dynamic.test.js": IMPORTS + "readFileSync(file)"}
    tracked = TRACKED | set(STYLES) | set(sources)
    decision = css_select(["web/src/site/panel.css"], sources=sources, tracked=tracked)
    assert decision["mode"] == "related", decision
    assert decision["inputs"] == ["src/site/Panel.jsx", "src/site/dynamic.test.js",
                                  "src/site/panel.css", "src/site/tokens.test.js"]
    assert decision["reader_scoped_selected"] == 1


def test_mixed_stylesheet_and_source_change_unions_both():
    decision = css_select(["web/src/site/panel.css", "web/src/plain.js"])
    assert decision["inputs"] == ["src/plain.js", "src/site/Panel.jsx", "src/site/panel.css"]


@pytest.mark.parametrize("changed,sources,styles,reason", [
    # No stylesheet inventory: the pre-Wave-6 behaviour.
    (["web/src/site/panel.css"], CSS_SOURCES, None, "global_input"),
    # Outside web/src or carrying a global marker.
    (["web/public/app.css"], CSS_SOURCES, {**STYLES, "web/public/app.css": ""}, "global_input"),
    (["web/app.css"], CSS_SOURCES, {**STYLES, "web/app.css": ""}, "global_input"),
    (["web/src/setup.css"], CSS_SOURCES, {**STYLES, "web/src/setup.css": ""}, "global_input"),
    (["web/src/__fixtures__/a.css"], CSS_SOURCES, {**STYLES, "web/src/__fixtures__/a.css": ""}, "global_input"),
    (["web/src/site/panel.scss"], CSS_SOURCES, STYLES, "global_input"),
    # Named by the setup file or a Vitest/Vite config, directly or via an @import chain.
    (["web/src/site/panel.css"], {**CSS_SOURCES, "web/vitest.setup.js": "import './src/site/panel.css'"},
     STYLES, "global_input"),
    (["web/src/site/base.css"], {**CSS_SOURCES, "web/vitest.config.js": "css: { include: ['src/site/theme.css'] }"},
     STYLES, "global_input"),
    (["web/src/site/panel.css"], {**CSS_SOURCES, "web/src/site/renderSetup.js": "import './panel.css'"},
     STYLES, "global_input"),
    (["web/src/site/base.css"], CSS_SOURCES, {**STYLES, "web/public/global.css": "@import '../src/site/base.css';"},
     "global_input"),
    # A run-time specifier could name any stylesheet.
    (["web/src/site/panel.css"], {**CSS_SOURCES, "web/src/site/themes.js": "import(`./themes/${name}.css`)"},
     STYLES, "global_input"),
    (["web/src/site/panel.css"], {**CSS_SOURCES, "web/src/site/themes.js": "load(name + '.css')"},
     STYLES, "global_input"),
    (["web/src/site/panel.css"], {**CSS_SOURCES, "web/src/site/themes.js": "load(name + '.module.css')"},
     STYLES, "global_input"),
    # Unknown to the inventory, or an invalid inventory.
    (["web/src/site/gone.css"], CSS_SOURCES, STYLES, "missing_source"),
    (["web/src/site/panel.css"], CSS_SOURCES, {**STYLES, "web/src/site/x.js": ""}, "inventory_unavailable"),
    (["web/src/site/panel.css"], CSS_SOURCES, {**STYLES, "web/src/site/x.css": None}, "inventory_unavailable"),
])
def test_global_dynamic_or_unknown_stylesheets_fail_closed(changed, sources, styles, reason):
    decision = css_select(changed, sources=sources, styles=styles)
    assert decision["mode"] == "full" and decision["reason"] == reason, decision


def test_shared_helpers_importing_a_stylesheet_are_inputs_and_readers_may_build_names():
    sources = {**CSS_SOURCES,
               "web/src/test-utils/render.js": "import '../site/panel.css'",
               "web/e2e/harness.jsx": "import '../src/site/panel.css'",
               "web/src/site/lint.test.js": IMPORTS + "readFileSync(`src/site/${name}.css`)"}
    decision = css_select(["web/src/site/panel.css"], sources=sources)
    assert decision["mode"] == "related", decision
    assert decision["inputs"] == ["e2e/harness.jsx", "src/site/Panel.jsx", "src/site/lint.test.js",
                                  "src/site/panel.css", "src/test-utils/render.js"]


def test_basename_matching_is_segment_exact_but_over_approximates_safely():
    sources = {**CSS_SOURCES, "web/src/site/Other.jsx": "import './otherpanel.css'",
               "web/src/lab/Lab.jsx": "import '../lab/panel.css'"}
    decision = css_select(["web/src/site/panel.css"], sources=sources)
    # otherpanel.css is a different segment; lab/panel.css shares the basename (a safe extra).
    assert decision["inputs"] == ["src/lab/Lab.jsx", "src/site/Panel.jsx", "src/site/panel.css"]


def _collect_tree(tmp_path, files, changed):
    for path, text in files.items():
        target = tmp_path / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")

    def git(argv, **kwargs):
        if "rev-parse" in argv:
            out = BASE + "\n"
        elif "merge-base" in argv:
            out = HEAD + "\n"
        elif "diff" in argv:
            out = "".join(path + "\0" for path in changed)
        else:
            out = "\0".join(files) + "\0"
        return SimpleNamespace(returncode=0, stdout=out)
    return git


def test_collect_reads_stylesheets_and_both_kill_switches_restore_the_old_rules(tmp_path):
    files = {**CSS_SOURCES, **STYLES, "web/src/reader.js":
             "import { readFileSync } from 'node:fs'; readFileSync('src/view.jsx', 'utf8')"}
    git = _collect_tree(tmp_path, files, ["web/src/site/panel.css"])
    enabled = policy.collect(tmp_path, {"TRUSTED_SHA": BASE}, run=git)
    assert enabled["mode"] == "related", enabled
    assert enabled["inputs"] == ["src/site/Panel.jsx", "src/site/panel.css"]
    assert enabled["helper_scoped_count"] == 1
    disabled = policy.collect(tmp_path, {"TRUSTED_SHA": BASE, "LEAF_VITEST_STYLE_SCOPE": "0"}, run=git)
    assert disabled["mode"] == "full" and disabled["reason"] == "global_input"
    git = _collect_tree(tmp_path, files, ["web/src/plain.js"])
    legacy = policy.collect(tmp_path, {"TRUSTED_SHA": BASE, "LEAF_VITEST_HELPER_SCOPE": "0"}, run=git)
    assert legacy["inputs"] == ["src/plain.js", "src/reader.js"] and legacy["helper_scoped_count"] == 0


def test_every_real_stylesheet_selects_every_static_importer():
    """Recall self-check on the real tree: a stylesheet change is scoped, and its
    inputs hold every source whose import-position specifier resolves to it."""
    tracked, sources = _real_tree()
    repo = Path(__file__).resolve().parents[2]
    styles = {path: (repo / path).read_text(encoding="utf-8") for path in tracked
              if path.startswith("web/") and Path(path).suffix in policy.STYLE_SUFFIXES and (repo / path).is_file()}
    importers = {}
    for path, text in sources.items():
        directory = posixpath.dirname(path)
        for literal in policy.specifiers(text, urls=True):
            target = posixpath.normpath(posixpath.join(directory, literal.split("?", 1)[0]))
            if target in styles:
                importers.setdefault(target, set()).add(path[4:])
    readers = {path for path, text in sources.items()
               if path not in policy.SETUP_FILES and policy.is_reader(path, text)}
    scoped = 0
    for css in sorted(styles):
        if not policy.is_scoped_style(css):
            continue
        closure = policy.style_importers(css, sources, styles, readers)
        assert closure is not None, css
        sheets, found = closure
        assert css in sheets
        assert importers.get(css, set()) <= {path[4:] for path in found}, css
        scoped += 1
    assert scoped >= 50, scoped
    # One end-to-end decision on the real inventory.
    css = sorted(path for path in styles if policy.is_scoped_style(path))[0]
    decision = policy.select(BASE, [css], sources, styles=styles, tracked=tracked)
    assert decision["mode"] == "related" and css[4:] in decision["inputs"], decision["reason"]

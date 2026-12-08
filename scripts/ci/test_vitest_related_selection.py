"""Off-host selection contracts; git/process outcomes are bounded fixtures."""
import importlib.util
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
    readers = {"web/scripts/next-fence-fixtures.mjs": "import fs from 'node:fs'",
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


def test_non_test_fixed_path_reader_remains_an_input():
    sources = {**SOURCES, "web/src/reader.js":
               "import { readFileSync } from 'node:fs'; readFileSync('src/view.jsx', 'utf8')"}
    decision = policy.select(BASE, ["web/src/plain.js"], sources, tracked=TRACKED)
    assert decision["inputs"] == ["src/plain.js", "src/reader.js"]
    assert decision["reader_always_count"] == 1
    assert decision["reader_scoped_count"] == 0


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

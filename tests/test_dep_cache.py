"""Deterministic dependency cache contracts; no installers or network."""

import builtins
import errno
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
from types import SimpleNamespace

import pytest


SPEC = importlib.util.spec_from_file_location(
    "leaf_dep_cache", Path(__file__).resolve().parents[1] / "scripts/ci/dep_cache.py")
cache = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(cache)


@pytest.fixture
def fixture(tmp_path, monkeypatch):
    monkeypatch.setattr(os, "environ", {"PATH": os.environ.get("PATH", ""), "HOME": str(tmp_path / "home")})
    repo = tmp_path / "repo"
    for rel in cache.DEPENDENCY_FILES:
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("pytest>=8\n")
    (repo / "web/package-lock.json").write_text(json.dumps({"packages": {
        "node_modules/playwright-core": {"version": "1.60.0", "integrity": "sha512-fixture"}}}))
    (repo / "server/requirements.txt").write_text("playwright==1.60.0\npytest\n")
    (repo / "web/next.config.mjs").write_text("export default {};\n")
    for tree in ("web", "harness"):
        (repo / tree / "package.json").write_text('{"private":true}\n')
    release = tmp_path / "os-release"
    release.write_text('ID=ubuntu\nVERSION_ID="24.04"\n')
    argv = ["--repo", str(repo), "--cache-dir", str(tmp_path / "cache"),
            "--run", "device:fixture", "--writable", "1", "--day", "20261111",
            "--node-version", "v22.1.0", "--npm-version", "10.9.0", "--tree", "web",
            "--os-release", str(release),
            "--pip-cache", str(tmp_path / "pip"), "--npm-cache", str(tmp_path / "npm"),
            "--revision", "a" * 40, "--src", str(tmp_path / "snapshot"),
            "--dest", str(tmp_path / "dest")]
    return tmp_path, argv


def arguments(fixture, action="seed", kind="dl", **changes):
    args = cache.parser().parse_args([action, "--kind", kind, *fixture[1]])
    for key, value in changes.items():
        setattr(args, key, str(value))
    return args


def invoke(fixture, capsys, action="seed", kind="dl", **changes):
    args = arguments(fixture, action, kind, **changes)
    argv = [args.action]
    for key, value in vars(args).items():
        if key != "action":
            argv.extend(["--" + key.replace("_", "-"), value])
    assert cache.main(argv) == 0
    output = capsys.readouterr().out
    assert len(output.splitlines()) == 1
    assert re.match(r"^LEAF_DEP_CACHE kind=\S+ action=\S+ result=\S+ ", output)
    return dict(item.split("=", 1) for item in output.split()[1:])


def write(path, content=b"fixture", executable=False):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    path.chmod(0o755 if executable else 0o644)


def sources(fixture, kind="dl"):
    root = fixture[0]
    if kind == "dl":
        write(root / "pip/http/body", b"wheel")
        write(root / "npm/_cacache/content/tool", b"tarball", executable=True)
        write(root / "pip/selfcheck/state")
        write(root / "npm/_logs/log")
        write(root / "npm/_npx/transient")
        write(root / "npm/_cacache/tmp/partial")
        write(root / "npm/_update-notifier-last-checked")
        (root / "pip/http/link").symlink_to("body")
    elif kind == "pw":
        browser = root / "home/.cache/ms-playwright"
        write(browser / "chromium-1/INSTALLATION_COMPLETE", b"")
        write(browser / "chromium-1/chrome", b"browser", executable=True)
        write(browser / "chromium-1/DEPENDENCIES_VALIDATED")
        write(browser / ".links/old")
        write(browser / "__dirlock")
    else:
        write(root / "snapshot/snapshot.bundle", b"git bundle")
        write(root / "snapshot/manifest.json", json.dumps({"head_sha": "a" * 40,
              "repository": "LEAF-Solar-Design/autofill-solver"}).encode())


def bump(fixture, tag):
    """Change a dependency input; the key no longer carries a UTC day to vary."""
    (fixture[0] / "repo/scripts/requirements-ci.txt").write_text(f"pytest>=8\n# {tag}\n")


def entry_for(fixture, kind="dl", **changes):
    args = arguments(fixture, kind=kind, **changes)
    return Path(args.cache_dir) / f"{kind}-v1-{cache.digest(cache.key_inputs(args))}"


def snapshot(root):
    if not root.exists():
        return {}
    return {p.relative_to(root).as_posix():
            (p.lstat().st_mode, p.lstat().st_mtime_ns,
             os.readlink(p) if p.is_symlink() else p.read_bytes() if p.is_file() else None)
            for p in [root, *root.rglob("*")]}


def test_dl_key_stable_and_sensitive(fixture):
    args = arguments(fixture)
    original = cache.key_inputs(args)
    assert cache.key_inputs(args) == original
    for rel in cache.DEPENDENCY_FILES:
        path = Path(args.repo) / rel
        content = path.read_bytes()
        path.write_bytes(content + b"x")
        assert cache.key_inputs(args) != original
        path.write_bytes(content)
    write(Path(args.repo) / "unrelated")
    assert cache.key_inputs(args) == original
    assert cache.key_inputs(arguments(fixture, node_version="v20.0.0")) != original
    assert cache.key_inputs(arguments(fixture, node_version="v22.9.9")) == original


@pytest.mark.parametrize("kind", ["dl", "py", "nx"])
def test_keys_survive_utc_day_rollover(fixture, capsys, kind):
    """ci.sh still passes --day; it must not reach the key, so 00:00 UTC is not a fleet-wide miss."""
    days = ("20261111", "20261112", "", "2026-11-11", "not-a-day")
    keys = {cache.digest(cache.key_inputs(arguments(fixture, kind=kind, day=day))) for day in days}
    assert len(keys) == 1
    assert all("day" not in cache.key_inputs(arguments(fixture, kind=kind, day=day)) for day in days)


def test_nm_key_stable_and_sensitive(fixture):
    args = arguments(fixture, kind="nm")
    original = cache.key_inputs(args)
    assert cache.key_inputs(args) == original
    assert set(original) == {"schema", "tree", "lock", "package", "node", "npm", "platform", "arch", "os"}
    for name in ("package-lock.json", "package.json"):
        path = Path(args.repo) / "web" / name
        content = path.read_bytes()
        path.write_bytes(content + b"x")
        assert cache.key_inputs(args) != original
        path.write_bytes(content)
        path.unlink()
        with pytest.raises(ValueError):
            cache.key_inputs(args)
        path.write_bytes(content)
        # Identical files still belong to separate tree keys.
        write(Path(args.repo) / "harness" / name, content)
    for changes in ({"node_version": "v22.1.1"}, {"npm_version": "10.9.1"}, {"tree": "harness"}):
        assert cache.key_inputs(arguments(fixture, kind="nm", **changes)) != original
    args.tree = None
    with pytest.raises(ValueError):
        cache.key_inputs(args)


@pytest.mark.parametrize("field,value", [
    ("node_version", "22.1.0"), ("node_version", "v22"), ("node_version", "v22.1.0-extra"),
    ("npm_version", "v10.9.0"), ("npm_version", "10.9"), ("npm_version", "10.9.0\n"),
])
def test_nm_bad_versions_fail_open(fixture, capsys, field, value):
    assert invoke(fixture, capsys, kind="nm", **{field: value})["result"] == "error"
    assert not (fixture[0] / "cache").exists()


def test_nm_installed_tree_round_trip(fixture, capsys):
    root = fixture[0] / "repo/web/node_modules"
    write(root / "tool/bin/run", b"#!/bin/sh\n", executable=True)
    write(root / "tool/index.js", b"module.exports = 1;")
    (root / ".bin").mkdir()
    (root / ".bin/tool").symlink_to("../tool/bin/run")
    for name in (".cache", ".vite", ".vitest"):
        write(root / name / "transient")
    assert invoke(fixture, capsys, "publish", "nm")["result"] == "published"
    cache.shutil.rmtree(root)
    result = invoke(fixture, capsys, kind="nm", writable="0")
    assert result["result"] == "exact" and result["node_modules"] == "seeded"
    assert (root / "tool/bin/run").read_bytes() == b"#!/bin/sh\n"
    assert (root / "tool/bin/run").stat().st_mode & 0o111
    assert (root / "tool/index.js").read_bytes() == b"module.exports = 1;"
    assert not (root / "tool/index.js").stat().st_mode & 0o111
    assert os.readlink(root / ".bin/tool") == "../tool/bin/run"
    for name in (".cache", ".vite", ".vitest"):
        assert not (root / name).exists()
    assert invoke(fixture, capsys, kind="nm", writable="0", npm_version="10.9.1")["result"] == "miss"


@pytest.mark.parametrize("tree", ["web", "harness"])
def test_nm_seed_stages_inside_git(fixture, capsys, monkeypatch, tree):
    repo = fixture[0] / "repo"
    git = repo / ".git"
    git.mkdir()
    root = repo / tree / "node_modules"
    write(root / "tool/index.js", b"module.exports = 1;")
    assert invoke(fixture, capsys, "publish", "nm", tree=tree)["result"] == "published"
    cache.shutil.rmtree(root)
    copy_file = cache.copy_file
    copied = []

    def copy(source_root, rel, destination, row, verify):
        assert destination.is_relative_to(git / f"{tree}-node_modules.leaf-seed-{os.getpid()}")
        assert not list(root.parent.glob("*.leaf-seed-*"))
        copied.append(destination)
        return copy_file(source_root, rel, destination, row, verify)

    monkeypatch.setattr(cache, "copy_file", copy)
    result = invoke(fixture, capsys, kind="nm", tree=tree, writable="0")
    assert result["result"] == "exact" and result["node_modules"] == "seeded"
    assert copied
    assert (root / "tool/index.js").read_bytes() == b"module.exports = 1;"
    assert not list(git.glob("*.leaf-seed-*"))


def test_nm_interrupted_seed_leaves_no_staging_in_source(fixture, capsys, monkeypatch):
    repo = fixture[0] / "repo"
    git = repo / ".git"
    git.mkdir()
    root = repo / "web/node_modules"
    write(root / "tool/index.js")
    assert invoke(fixture, capsys, "publish", "nm")["result"] == "published"
    cache.shutil.rmtree(root)

    def fail_copy(source_root, rel, destination, row, verify):
        write(destination, b"partial")
        raise OSError("fixture interrupted copy")

    monkeypatch.setattr(cache, "copy_file", fail_copy)
    monkeypatch.setattr(cache, "_remove_tree", lambda path: None)
    assert invoke(fixture, capsys, kind="nm", writable="0")["result"] == "error"
    assert not root.exists()
    assert not list(root.parent.glob("*.leaf-seed-*"))
    assert list(git.glob("*.leaf-seed-*"))


@pytest.mark.parametrize("git_state", ["absent", "file", "symlink", "different-device", "probe-error"])
def test_nm_seed_falls_back_to_adjacent_staging(fixture, capsys, monkeypatch, git_state):
    repo = fixture[0] / "repo"
    git = repo / ".git"
    if git_state == "file":
        git.write_text("gitdir: /worktree/git\n")
    elif git_state == "symlink":
        target = fixture[0] / "git-dir"
        target.mkdir()
        git.symlink_to(target, target_is_directory=True)
    elif git_state != "absent":
        git.mkdir()
    root = repo / "web/node_modules"
    write(root / "tool/index.js", b"module.exports = 1;")
    assert invoke(fixture, capsys, "publish", "nm")["result"] == "published"
    cache.shutil.rmtree(root)
    lstat = Path.lstat

    def probe(path):
        if path == git:
            if git_state == "probe-error":
                raise OSError("fixture probe failed")
            if git_state == "different-device":
                info = lstat(path)
                return SimpleNamespace(st_mode=info.st_mode, st_dev=lstat(root.parent).st_dev + 1)
        return lstat(path)

    monkeypatch.setattr(Path, "lstat", probe)
    copy_file = cache.copy_file
    copied = []

    def copy(source_root, rel, destination, row, verify):
        assert destination.is_relative_to(root.with_name(f"node_modules.leaf-seed-{os.getpid()}"))
        copied.append(destination)
        return copy_file(source_root, rel, destination, row, verify)

    monkeypatch.setattr(cache, "copy_file", copy)
    result = invoke(fixture, capsys, kind="nm", writable="0")
    assert result["result"] == "exact" and result["node_modules"] == "seeded"
    assert copied
    assert (root / "tool/index.js").read_bytes() == b"module.exports = 1;"
    assert not list(root.parent.glob("*.leaf-seed-*"))


def test_dl_seed_stages_beside_destination_with_git_directory(fixture, capsys, monkeypatch):
    git = fixture[0] / "repo/.git"
    git.mkdir()
    sources(fixture)
    assert invoke(fixture, capsys, "publish")["result"] == "published"
    root = fixture[0] / "out/pip"
    copy_file = cache.copy_file
    copied = []

    def copy(source_root, rel, destination, row, verify):
        assert destination.is_relative_to(root.with_name(f"pip.leaf-seed-{os.getpid()}"))
        copied.append(destination)
        return copy_file(source_root, rel, destination, row, verify)

    monkeypatch.setattr(cache, "copy_file", copy)
    result = invoke(fixture, capsys, writable="0", pip_cache=root, npm_cache="")
    assert result["result"] == "exact" and result["pip"] == "seeded"
    assert copied
    assert (root / "http/body").read_bytes() == b"wheel"
    assert not list(root.parent.glob("*.leaf-seed-*"))
    assert not list(git.glob("*.leaf-seed-*"))


def test_nx_key_stable_and_sensitive(fixture, monkeypatch):
    args = arguments(fixture, kind="nx")
    original = cache.key_inputs(args)
    assert cache.key_inputs(args) == original
    assert original == {
        "schema": "leaf.dep-cache.nx.v1",
        "lock": hashlib.sha256((Path(args.repo) / "web/package-lock.json").read_bytes()).hexdigest(),
        "config": hashlib.sha256((Path(args.repo) / "web/next.config.mjs").read_bytes()).hexdigest(),
        "node": "v22.1.0", "platform": cache.sysconfig.get_platform(),
        "arch": cache.platform.machine(),
    }
    for rel in ("web/package-lock.json", "web/next.config.mjs"):
        path = Path(args.repo) / rel
        content = path.read_bytes()
        path.write_bytes(content + b"x")
        assert cache.key_inputs(args) != original
        path.write_bytes(content)
    assert cache.key_inputs(arguments(fixture, kind="nx", node_version="v22.1.1")) != original
    for module, name in ((cache.sysconfig, "get_platform"), (cache.platform, "machine")):
        with monkeypatch.context() as context:
            context.setattr(module, name, lambda: "fixture-other")
            assert cache.key_inputs(args) != original
    write(Path(args.repo) / "web/app/page.tsx", b"changed source")
    Path(args.os_release).unlink()
    assert cache.key_inputs(args) == original


@pytest.mark.parametrize("field,value", [
    ("node_version", "22.1.0"), ("node_version", "v22"),
    ("node_version", "v22.1.0-extra"), ("node_version", "v22.1.0\n"),
])
def test_nx_invalid_inputs_fail_open(fixture, capsys, field, value):
    with pytest.raises(ValueError):
        cache.key_inputs(arguments(fixture, kind="nx", **{field: value}))
    assert invoke(fixture, capsys, kind="nx", **{field: value})["result"] == "error"
    assert not (fixture[0] / "cache").exists()


@pytest.mark.parametrize("rel", ["web/package-lock.json", "web/next.config.mjs"])
def test_nx_missing_inputs_fail_open(fixture, capsys, rel):
    (fixture[0] / "repo" / rel).unlink()
    with pytest.raises(ValueError):
        cache.key_inputs(arguments(fixture, kind="nx"))
    assert invoke(fixture, capsys, kind="nx")["result"] == "error"
    assert not (fixture[0] / "cache").exists()


def test_nx_round_trip_excludes_other_cache_data(fixture, capsys):
    root = fixture[0] / "repo/web/.next/cache"
    payloads = {"webpack/client/0.pack": b"webpack client", "webpack/server/index.pack": b"webpack server",
                "swc/plugins/tool.wasm": b"swc"}
    for rel, payload in payloads.items():
        write(root / rel, payload)
    for rel in ("images/image", "fetch-cache/response", "config.json", "webpack-other/partial"):
        write(root / rel)
    assert invoke(fixture, capsys, "publish", "nx")["result"] == "published"
    entry = entry_for(fixture, "nx")
    assert cache.ENTRY_RE.fullmatch(entry.name)
    meta = cache.load_meta(entry, "nx")
    assert {row[0] for row in meta["files"]} == {"next-cache/" + rel for rel in payloads}
    cache.shutil.rmtree(root)
    before = snapshot(entry.parent)
    result = invoke(fixture, capsys, kind="nx", writable="0")
    assert result["result"] == "exact" and result["next-cache"] == "seeded"
    assert {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()} == payloads
    assert snapshot(entry.parent) == before
    assert invoke(fixture, capsys, kind="nx", writable="0", day="20261112")["result"] == "exact"


def test_py_key_stable_and_sensitive(fixture, monkeypatch):
    base = fixture[0] / "base"
    base.mkdir()
    (base / "z.dist-info").mkdir()
    (base / "a.egg-info").write_text("metadata")
    (base / "unrelated").mkdir()
    monkeypatch.setattr(cache.sysconfig, "get_paths", lambda: {"purelib": str(base), "platlib": str(base)})
    args = arguments(fixture, kind="py")
    original = cache.key_inputs(args)
    assert cache.key_inputs(args) == original
    assert original["base"] == ["a.egg-info", "z.dist-info"]
    assert set(original["files"]) == set(cache.DEPENDENCY_FILES[2:])
    assert original["executable"] == os.path.realpath(cache.sys.executable)
    for rel in cache.DEPENDENCY_FILES[2:]:
        path = Path(args.repo) / rel
        content = path.read_bytes()
        path.write_bytes(content + b"x")
        assert cache.key_inputs(args) != original
        path.unlink()
        assert cache.key_inputs(args)["files"][rel] == "absent"
        path.write_bytes(content)
    assert cache.key_inputs(arguments(fixture, kind="py", dest=fixture[0] / "other-venv")) != original
    assert cache.key_inputs(arguments(fixture, "publish", "py", src=args.dest)) == original
    (base / "new.dist-info").mkdir()
    assert cache.key_inputs(args) != original


@pytest.mark.parametrize("changes", [
    {"dest": ""}, {"dest": "relative/venv"},
])
def test_py_invalid_inputs_fail_open(fixture, capsys, changes):
    assert invoke(fixture, capsys, kind="py", **changes)["result"] == "error"


def test_py_installed_tree_round_trip(fixture, capsys):
    root = fixture[0] / "venv"
    write(root / "pyvenv.cfg")
    write(root / "lib/python/site-packages/tool.py", b"tool = 1\n")
    write(root / "lib/python/site-packages/__pycache__/tool.cpython-312.pyc", b"bytecode")
    write(root / "__pycache__/root.pyc")
    write(root / "bin/pytest", b"#!/venv/bin/python\n", executable=True)
    for name in ("python", "python3", "python3.12"):
        (root / "bin" / name).symlink_to("/usr/bin/python3")
    stamps = {}
    for index, path in enumerate(sorted(p for p in root.rglob("*") if p.is_file() and not p.is_symlink())):
        os.utime(path, ns=(1_700_000_000_000_000_000 + index, 1_600_000_000_123_456_789 + index))
        stamps[path.relative_to(root).as_posix()] = path.stat().st_mtime_ns
    assert invoke(fixture, capsys, "publish", "py", src=root)["result"] == "published"
    cache.shutil.rmtree(root)
    result = invoke(fixture, capsys, kind="py", dest=root, writable="0")
    assert result["result"] == "exact" and result["venv"] == "seeded"
    assert (root / "lib/python/site-packages/tool.py").read_bytes() == b"tool = 1\n"
    assert (root / "lib/python/site-packages/__pycache__/tool.cpython-312.pyc").read_bytes() == b"bytecode"
    assert (root / "bin/pytest").stat().st_mode & 0o111
    restored = {p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file()}
    assert restored == {"lib/python/site-packages/tool.py", "bin/pytest", "__pycache__/root.pyc",
                        "lib/python/site-packages/__pycache__/tool.cpython-312.pyc"}
    assert not any(p.is_symlink() for p in root.rglob("*"))
    # Timestamp .pyc validation compares the source mtime, so it must survive publish and seed.
    assert {rel: (root / rel).stat().st_mtime_ns for rel in restored} == {rel: stamps[rel] for rel in restored}
    cache.shutil.rmtree(root)
    assert invoke(fixture, capsys, kind="py", dest=root, day="20261112", writable="0")["result"] == "exact"


def test_py_restored_bytecode_is_valid_for_import(fixture, capsys):
    """A real timestamp .pyc restored from the cache still matches its source header."""
    import importlib.util as util
    import py_compile
    root = fixture[0] / "venv"
    source = root / "lib/python/site-packages/leaf_fixture_mod.py"
    write(source, b"VALUE = 41 + 1\n")
    os.utime(source, ns=(1_600_000_000_000_000_000, 1_600_000_000_000_000_000))
    compiled = Path(py_compile.compile(str(source), cfile=util.cache_from_source(str(source)), doraise=True,
                                       invalidation_mode=py_compile.PycInvalidationMode.TIMESTAMP))
    original = compiled.read_bytes()
    assert invoke(fixture, capsys, "publish", "py", src=root)["result"] == "published"
    cache.shutil.rmtree(root)
    assert invoke(fixture, capsys, kind="py", dest=root, writable="0")["venv"] == "seeded"
    restored_pyc = Path(util.cache_from_source(str(source)))
    assert restored_pyc.read_bytes() == original
    stats = util.spec_from_file_location("leaf_fixture_mod", source).loader.path_stats(str(source))
    header = original[:16]
    assert int.from_bytes(header[4:8], "little") == 0
    assert int.from_bytes(header[8:12], "little") == int(stats["mtime"]) & 0xFFFFFFFF
    assert int.from_bytes(header[12:16], "little") == stats["size"] & 0xFFFFFFFF


@pytest.mark.parametrize("kind", ["dl", "pw", "as", "nm", "py", "nx"])
def test_per_kind_off_is_scoped(fixture, capsys, kind):
    write(fixture[0] / "cache" / (".leaf-dep-cache-off-" + kind), b"")
    assert invoke(fixture, capsys, kind=kind)["result"] == "off"
    other = "nm" if kind != "nm" else "py"
    assert invoke(fixture, capsys, kind=other)["result"] == "miss"


def test_pw_key_depends_only_on_versions_os_arch(fixture, monkeypatch):
    args = arguments(fixture, kind="pw")
    original = cache.key_inputs(args)
    write(Path(args.repo) / "harness/package-lock.json", b"unrelated")
    assert cache.key_inputs(args) == original
    lockfile = Path(args.repo) / "web/package-lock.json"
    data = json.loads(lockfile.read_text())
    for field in ("version", "integrity"):
        old = data["packages"]["node_modules/playwright-core"][field]
        data["packages"]["node_modules/playwright-core"][field] = old + "x"
        lockfile.write_text(json.dumps(data))
        assert cache.key_inputs(args) != original
        data["packages"]["node_modules/playwright-core"][field] = old
    lockfile.write_text(json.dumps(data))
    req = Path(args.repo) / "server/requirements.txt"
    old = req.read_text()
    req.write_text("playwright==1.61.0\n")
    assert cache.key_inputs(args) != original
    req.write_text(old)
    with monkeypatch.context() as context:
        context.setattr(cache.platform, "machine", lambda: "fixture-other-arch")
        assert cache.key_inputs(args) != original
    Path(args.os_release).write_text("ID=other\nVERSION_ID=1\n")
    assert cache.key_inputs(args) != original


def test_pw_key_records_absent_python_requirement(fixture):
    args = arguments(fixture, kind="pw")
    requirements = Path(args.repo) / "server/requirements.txt"
    requirements.write_text("pytest\n")
    without_pin = cache.key_inputs(args)
    assert without_pin["python_playwright"] == "absent"
    requirements.unlink()
    assert cache.key_inputs(args) == without_pin


@pytest.mark.parametrize("kind", ["dl", "pw", "as"])
def test_publish_then_exact_seed_round_trip(fixture, capsys, kind):
    sources(fixture, kind)
    result = invoke(fixture, capsys, "publish", kind)
    assert result["result"] == "published"
    root = fixture[0]
    changes = {"pip_cache": root / "new/home/cache/pip", "npm_cache": root / "new/npm"}
    if kind == "pw":
        # Source and destination use the same Playwright registry resolution.
        cache.shutil.rmtree(root / "home/.cache/ms-playwright")
    result = invoke(fixture, capsys, kind=kind, writable="0", **changes)
    assert result["result"] == "exact"
    entry = entry_for(fixture, kind)
    meta = json.loads((entry / "meta.json").read_text())
    destinations = cache.parts(arguments(fixture, kind=kind, **changes))
    for name, size, sha, executable in meta["files"]:
        part, rel = name.split("/", 1)
        path = Path(destinations[part]) / rel
        assert path.read_bytes() == (entry / name).read_bytes()
        assert bool(path.stat().st_mode & 0o111) == executable
    for name, target in meta["symlinks"]:
        part, rel = name.split("/", 1)
        assert os.readlink(Path(destinations[part]) / rel) == target
    assert not any(x in name for name, *_ in meta["files"]
                   for x in ("selfcheck", "_logs", "_npx", "_cacache/tmp", ".links", "__dirlock", "DEPENDENCIES_VALIDATED"))


def test_publish_race_loser_removes_tmp(fixture, capsys, monkeypatch):
    sources(fixture)
    entry = entry_for(fixture)
    rename = os.rename
    def race(source, destination):
        if Path(destination) == entry:
            entry.mkdir()
            write(entry / "winner", b"winner")
            raise OSError(errno.ENOTEMPTY, "concurrent winner")
        return rename(source, destination)
    monkeypatch.setattr(os, "rename", race)
    assert invoke(fixture, capsys, "publish")["result"] == "lost"
    assert (entry / "winner").read_bytes() == b"winner"
    assert not list(entry.parent.glob("*.tmp-*"))


def test_publish_exists_is_noop(fixture, capsys):
    sources(fixture)
    invoke(fixture, capsys, "publish")
    before = snapshot(fixture[0] / "cache")
    assert invoke(fixture, capsys, "publish")["result"] == "exists"
    assert snapshot(fixture[0] / "cache") == before


def test_publish_refuses_without_writable(fixture, capsys):
    assert invoke(fixture, capsys, "publish", writable="0")["result"] == "refused"
    assert not (fixture[0] / "cache").exists()


@pytest.mark.parametrize("writable", ["0", "1"])
def test_corrupt_entry_falls_back_cold(fixture, capsys, writable):
    sources(fixture)
    invoke(fixture, capsys, "publish")
    entry = entry_for(fixture)
    (entry / "npm/_cacache/content/tool").write_bytes(b"changed")
    before = snapshot(entry.parent)
    result = invoke(fixture, capsys, writable=writable,
                    pip_cache=fixture[0] / "empty/pip", npm_cache=fixture[0] / "empty/npm")
    assert result["result"] == "corrupt"
    assert not list((fixture[0] / "empty").glob("*"))
    if writable == "0":
        assert snapshot(entry.parent) == before
    else:
        assert not entry.exists()
        assert list(entry.parent.glob("*.tmp-corrupt-*"))


def test_readonly_never_writes(fixture, capsys, monkeypatch):
    sources(fixture)
    invoke(fixture, capsys, "publish")
    root = fixture[0] / "cache"
    def guard(function, write_check=lambda a, kw: True):
        def wrapped(path, *args, **kwargs):
            if Path(path).is_relative_to(root) and write_check(args, kwargs):
                pytest.fail("read-only operation wrote cache")
            return function(path, *args, **kwargs)
        return wrapped
    monkeypatch.setattr(os, "rename", guard(os.rename))
    monkeypatch.setattr(os, "utime", guard(os.utime))
    monkeypatch.setattr(os, "mkdir", guard(os.mkdir))
    monkeypatch.setattr(builtins, "open", guard(builtins.open,
                        lambda a, kw: any(c in str(a[0] if a else kw.get("mode", "r")) for c in "wax+")))
    for tag, node, expected in (("same", "v22", "exact"), ("changed", "v22", "nearest"),
                                ("changed", "v20", "miss")):
        if tag == "changed":
            bump(fixture, tag)
        result = invoke(fixture, capsys, writable="0", node_version=node,
                        pip_cache=fixture[0] / tag / node / "pip", npm_cache="")
        assert result["result"] == expected
    (fixture[0] / "repo/scripts/requirements-ci.txt").write_text("pytest>=8\n")
    (entry_for(fixture) / "pip/http/body").write_bytes(b"bad")
    assert invoke(fixture, capsys, writable="0", pip_cache=fixture[0] / "corrupt", npm_cache="")["result"] == "corrupt"


def test_nearest_only_for_readonly_dl(fixture, capsys, monkeypatch):
    sources(fixture)
    for tag, stamp, node in (("a", 10, "v22"), ("b", 20, "v22"), ("c", 30, "v20")):
        bump(fixture, tag)
        invoke(fixture, capsys, "publish", node_version=node)
        os.utime(entry_for(fixture, node_version=node), (stamp, stamp))
    with monkeypatch.context() as context:
        context.setattr(cache.sysconfig, "get_platform", lambda: "other-platform")
        bump(fixture, "d")
        invoke(fixture, capsys, "publish")
        os.utime(entry_for(fixture), (40, 40))
    bump(fixture, "b")
    newest = entry_for(fixture).name
    bump(fixture, "current")
    root = fixture[0] / "cache"
    (root / "dl-v1-bad").mkdir()
    (root / ("dl-v1-" + "f" * 64 + ".tmp-run")).mkdir()
    result = invoke(fixture, capsys, writable="0", pip_cache="", npm_cache="")
    assert result["result"] == "nearest"
    assert result["entry"] == newest
    assert invoke(fixture, capsys, writable="1")["result"] == "miss"
    assert invoke(fixture, capsys, kind="pw", writable="0")["result"] == "miss"


def test_existing_destination_untouched(fixture, capsys):
    sources(fixture)
    invoke(fixture, capsys, "publish")
    before = snapshot(fixture[0] / "pip")
    result = invoke(fixture, capsys, writable="0")
    assert result["pip"] == "present"
    assert snapshot(fixture[0] / "pip") == before


def test_readonly_nearest_after_invalid_exact_metadata(fixture, capsys):
    sources(fixture)
    bump(fixture, "older")
    invoke(fixture, capsys, "publish")
    older = entry_for(fixture).name
    (fixture[0] / "repo/scripts/requirements-ci.txt").write_text("pytest>=8\n")
    invoke(fixture, capsys, "publish")
    (entry_for(fixture) / "meta.json").write_text("{}")
    before = snapshot(fixture[0] / "cache")
    result = invoke(fixture, capsys, writable="0", pip_cache=fixture[0] / "out/pip",
                    npm_cache=fixture[0] / "out/npm")
    assert result["result"] == "nearest"
    assert result["entry"] == older
    assert (fixture[0] / "out/pip/http/body").read_bytes() == b"wheel"
    assert snapshot(fixture[0] / "cache") == before


def test_writable_exact_hit_touches_entry(fixture, capsys):
    sources(fixture)
    invoke(fixture, capsys, "publish")
    entry = entry_for(fixture)
    os.utime(entry, (10, 10))
    assert invoke(fixture, capsys)["result"] == "exact"
    assert entry.stat().st_mtime > 10


def test_destination_failure_is_error_without_quarantine(fixture, capsys, monkeypatch):
    sources(fixture)
    invoke(fixture, capsys, "publish")
    entry = entry_for(fixture)
    original = os.rename
    def fail_commit(source, destination):
        if str(source).endswith(f".leaf-seed-{os.getpid()}"):
            raise OSError(errno.ENOSPC, "fixture destination full")
        return original(source, destination)
    monkeypatch.setattr(os, "rename", fail_commit)
    result = invoke(fixture, capsys, pip_cache=fixture[0] / "out/pip", npm_cache=fixture[0] / "out/npm")
    assert result["result"] == "error"
    assert entry.is_dir()
    assert not list(entry.parent.glob("*.tmp-corrupt-*"))
    assert not list((fixture[0] / "out").iterdir())


@pytest.mark.skipif(os.name == "nt", reason="POSIX directory permissions are not supported on Windows")
@pytest.mark.parametrize("version", [(3, 11), (3, 12)])
def test_remove_tree_permission_callback(tmp_path, monkeypatch, version):
    root = tmp_path / "tree"
    path = root / "file"
    write(path)
    path.chmod(0o444)
    root.chmod(0o555)
    calls = []

    def unlink(name):
        calls.append(name)
        assert path.stat().st_mode & 0o200
        assert root.stat().st_mode & 0o200
        Path(name).unlink()

    def rmtree(name, **kwargs):
        error = PermissionError("fixture read-only entry")
        if version >= (3, 12):
            kwargs["onexc"](unlink, str(path), error)
        else:
            kwargs["onerror"](unlink, str(path), (PermissionError, error, None))
        Path(name).rmdir()

    monkeypatch.setattr(cache.sys, "version_info", version)
    monkeypatch.setattr(cache.shutil, "rmtree", rmtree)
    cache._remove_tree(root)
    assert calls == [path]
    assert not root.exists()


@pytest.mark.parametrize("version", [(3, 11), (3, 12)])
@pytest.mark.parametrize("permission_error", [False, True])
def test_remove_tree_propagates_callback_failure(tmp_path, monkeypatch, version, permission_error):
    root = tmp_path / "tree"
    write(root / "file")
    original = PermissionError("fixture still denied") if permission_error else OSError("fixture I/O error")
    calls = []

    def fail_remove(name):
        calls.append(name)
        raise original

    def rmtree(name, **kwargs):
        if version >= (3, 12):
            kwargs["onexc"](fail_remove, str(root), original)
        else:
            kwargs["onerror"](fail_remove, str(root), (type(original), original, None))

    monkeypatch.setattr(cache.sys, "version_info", version)
    monkeypatch.setattr(cache.shutil, "rmtree", rmtree)
    with pytest.raises(OSError) as error:
        cache._remove_tree(root)

    assert error.value is original
    assert calls == ([root] if permission_error else [])


@pytest.mark.skipif(os.name == "nt", reason="POSIX directory permissions are not supported on Windows")
@pytest.mark.parametrize("directory_mode", [0o555, 0o500, 0])
def test_remove_tree_removes_readonly_entries(tmp_path, directory_mode):
    root = tmp_path / "tree"
    directory = root / "readonly"
    write(directory / "file")
    (directory / "file").chmod(0o444)
    directory.chmod(directory_mode)
    root.chmod(0o555)

    cache._remove_tree(root)

    assert not root.exists()


@pytest.mark.skipif(os.name == "nt", reason="POSIX directory permissions are not supported on Windows")
def test_remove_tree_retries_unreadable_directory_with_readonly_children(tmp_path, monkeypatch):
    root = tmp_path / "tree"
    directory = root / "unreadable"
    write(directory / "nested/file")
    (directory / "nested/file").chmod(0o444)
    (directory / "nested").chmod(0o555)
    directory.chmod(0)
    rmtree = cache.shutil.rmtree
    attempts = []

    def denied_open(name, **kwargs):
        if not attempts:
            attempts.append(Path(name))
            error = PermissionError("fixture unreadable directory")
            if "onexc" in kwargs:
                kwargs["onexc"](os.open, str(directory), error)
            else:
                kwargs["onerror"](os.open, str(directory), (PermissionError, error, None))
            Path(name).rmdir()
        else:
            # The retried traversal must retain the permission callback.
            assert "onexc" in kwargs or "onerror" in kwargs
            rmtree(name, **kwargs)

    monkeypatch.setattr(cache.shutil, "rmtree", denied_open)
    cache._remove_tree(root)

    assert attempts == [root]
    assert not root.exists()


@pytest.mark.skipif(os.name == "nt", reason="POSIX directory permissions are not supported on Windows")
def test_remove_tree_retries_failed_scandir(tmp_path, monkeypatch):
    root = tmp_path / "tree"
    write(root / "nested/file")
    (root / "nested/file").chmod(0o444)
    (root / "nested").chmod(0o555)
    root.chmod(0o555)
    scandir = os.scandir
    attempts = []

    def denied_scan(path):
        attempts.append(path)
        if len(attempts) == 1:
            raise PermissionError("fixture unreadable directory")
        return scandir(path)

    monkeypatch.setattr(os, "scandir", denied_scan)
    cache._remove_tree(root)

    assert len(attempts) > 1
    assert not root.exists()


@pytest.mark.skipif(os.name == "nt", reason="POSIX symlinks and directory permissions are required")
def test_remove_tree_does_not_follow_symlinks(tmp_path):
    target = tmp_path / "target"
    write(target / "file", b"keep")
    (target / "file").chmod(0o444)
    target.chmod(0o555)
    before = snapshot(target)
    root = tmp_path / "tree"
    root.mkdir()
    (root / "link").symlink_to(target, target_is_directory=True)
    (root / "file-link").symlink_to(target / "file")
    root.chmod(0o555)

    cache._remove_tree(root)

    assert not root.exists()
    assert snapshot(target) == before
    # A tree path that is itself a symlink must also leave its target intact.
    root.symlink_to(target, target_is_directory=True)
    cache._remove_tree(root)
    assert not root.is_symlink()
    assert snapshot(target) == before


@pytest.mark.skipif(os.name == "nt", reason="POSIX directory permissions are not supported on Windows")
@pytest.mark.parametrize("error_type", [OSError, cache.Corrupt])
def test_failed_seed_removes_readonly_temporary(fixture, capsys, monkeypatch, error_type):
    root = fixture[0] / "repo/web/node_modules"
    write(root / "package/file")
    invoke(fixture, capsys, "publish", "nm")
    cache.shutil.rmtree(root)
    original = error_type("fixture copy failed")

    def fail_copy(source_root, rel, destination, row, verify):
        write(destination)
        destination.chmod(0o444)
        destination.parent.chmod(0o555)
        raise original

    monkeypatch.setattr(cache, "copy_file", fail_copy)
    args = arguments(fixture, kind="nm")
    with pytest.raises(error_type) as error:
        cache.seed(args, Path(args.cache_dir), entry_for(fixture, "nm"), cache.key_inputs(args), {})

    assert error.value is original
    assert not root.exists()
    assert not list(root.parent.glob("*.leaf-seed-*"))


@pytest.mark.parametrize("failure", ["copy", "commit", "none", "handled"])
def test_seed_cleanup_failure_preserves_active_error(fixture, capsys, monkeypatch, failure):
    sources(fixture)
    invoke(fixture, capsys, "publish")
    args = arguments(fixture, pip_cache=fixture[0] / "out/pip", npm_cache=fixture[0] / "out/npm")
    original = OSError("fixture seed failed")
    cleanup = OSError("fixture cleanup failed")
    rename = os.rename

    def fail_copy(*unused):
        raise original

    def commit(source, destination):
        if failure in ("none", "handled"):
            # Leave staged trees behind after an otherwise successful seed.
            return
        if Path(destination).name == "npm":
            raise original
        rename(source, destination)

    def fail_cleanup(path):
        raise cleanup

    if failure == "copy":
        monkeypatch.setattr(cache, "copy_file", fail_copy)
    else:
        monkeypatch.setattr(os, "rename", commit)
    monkeypatch.setattr(cache, "_remove_tree", fail_cleanup)

    with pytest.raises(OSError) as error:
        if failure == "handled":
            try:
                raise original
            except OSError:
                cache.seed(args, Path(args.cache_dir), entry_for(fixture), cache.key_inputs(args), {})
        else:
            cache.seed(args, Path(args.cache_dir), entry_for(fixture), cache.key_inputs(args), {})

    assert error.value is (cleanup if failure in ("none", "handled") else original)
    stderr = capsys.readouterr().err
    if failure in ("none", "handled"):
        assert stderr == ""
    else:
        assert stderr.splitlines() == [
            f"dep-cache: cleanup failed for {path}: {cleanup}"
            for path in ([fixture[0] / "out/pip"] if failure == "commit" else [])
            + sorted((fixture[0] / "out").glob("*.leaf-seed-*"))]


def test_missing_payload_is_corrupt(fixture, capsys):
    sources(fixture)
    invoke(fixture, capsys, "publish")
    (entry_for(fixture) / "pip/http/body").unlink()
    result = invoke(fixture, capsys, writable="0", pip_cache=fixture[0] / "out/pip", npm_cache="")
    assert result["result"] == "corrupt"
    assert not list((fixture[0] / "out").iterdir())


@pytest.mark.parametrize("target", ["/absolute", "../../outside"])
def test_publish_refuses_unsafe_symlinks(fixture, capsys, target):
    sources(fixture)
    (fixture[0] / "pip/unsafe").symlink_to(target)
    assert invoke(fixture, capsys, "publish")["result"] == "refused"
    assert not (fixture[0] / "cache").exists()


def test_readonly_rejects_cache_destination(fixture, capsys):
    sources(fixture)
    invoke(fixture, capsys, "publish")
    before = snapshot(fixture[0] / "cache")
    assert invoke(fixture, capsys, writable="0", pip_cache=fixture[0] / "cache/unsafe", npm_cache="")["result"] == "error"
    assert snapshot(fixture[0] / "cache") == before


@pytest.mark.parametrize("attack", ["../x", "/absolute", "pip/nul\x00", "link", "checksum", "ancestor",
                                  "link-path-type", "link-path-nul", "link-path-absolute"])
def test_unsafe_manifest_rejected(fixture, capsys, attack):
    sources(fixture)
    invoke(fixture, capsys, "publish")
    meta_path = entry_for(fixture) / "meta.json"
    meta = json.loads(meta_path.read_text())
    if attack == "link":
        meta["symlinks"] = [["pip/link", "../../escape"]]
    elif attack.startswith("link-path-"):
        name = {"link-path-type": 123, "link-path-nul": "pip/nul\x00",
                "link-path-absolute": "/absolute"}[attack]
        meta["symlinks"] = [[name, "body"]]
    elif attack == "ancestor":
        meta["symlinks"] = [["pip/http", "other"]]
    elif attack != "checksum":
        meta["files"][0][0] = attack
    meta["list_sha256"] = cache.digest({"files": meta["files"], "symlinks": meta["symlinks"]})
    if attack == "checksum":
        meta["list_sha256"] = "0" * 64
    meta_path.write_text(json.dumps(meta))
    result = invoke(fixture, capsys, writable="0", pip_cache=fixture[0] / "out/pip", npm_cache=fixture[0] / "out/npm")
    assert result["result"] == "corrupt"
    assert not (fixture[0] / "out").exists()


@pytest.mark.parametrize("cap", ["MAX_BYTES", "MAX_FILES"])
def test_bounds_fail_closed(fixture, capsys, monkeypatch, cap):
    sources(fixture)
    invoke(fixture, capsys, "publish")
    monkeypatch.setattr(cache, cap, 1)
    result = invoke(fixture, capsys, writable="0", pip_cache=fixture[0] / "out/pip", npm_cache=fixture[0] / "out/npm")
    assert result["result"] == "error"
    assert not (fixture[0] / "out").exists()
    bump(fixture, "new-key")
    assert invoke(fixture, capsys, "publish")["result"] == "error"
    assert not list((fixture[0] / "cache").glob("*.tmp-*"))


def test_off_switches(fixture, capsys, monkeypatch):
    root = fixture[0]
    monkeypatch.setenv("LEAF_DEP_CACHE_OFF", "1")
    assert invoke(fixture, capsys)["result"] == "off"
    assert not (root / "cache").exists()
    monkeypatch.delenv("LEAF_DEP_CACHE_OFF")
    write(root / "cache/.leaf-dep-cache-off", b"")
    before = snapshot(root / "cache")
    assert invoke(fixture, capsys)["result"] == "off"
    assert snapshot(root / "cache") == before
    (root / "cache/.leaf-dep-cache-off").unlink()
    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", "0")
    assert invoke(fixture, capsys, kind="pw")["result"] == "off"
    assert invoke(fixture, capsys, cache_dir="")["result"] == "off"


def test_pw_publish_requires_installation_complete(fixture, capsys):
    sources(fixture, "pw")
    (fixture[0] / "home/.cache/ms-playwright/chromium-1/INSTALLATION_COMPLETE").unlink()
    assert invoke(fixture, capsys, "publish", "pw")["result"] == "refused"


@pytest.mark.parametrize("field", ["repository", "head_sha"])
def test_as_publish_checks_manifest_identity(fixture, capsys, field):
    sources(fixture, "as")
    path = fixture[0] / "snapshot/manifest.json"
    data = json.loads(path.read_text())
    data[field] = "wrong"
    path.write_text(json.dumps(data))
    assert invoke(fixture, capsys, "publish", "as")["result"] == "refused"


def test_one_stdout_line_contract(fixture, capsys):
    assert invoke(fixture, capsys)["result"] == "miss"
    assert invoke(fixture, capsys, "publish", writable="0")["result"] == "refused"
    with pytest.raises(SystemExit) as error:
        cache.main(["unknown"])
    assert error.value.code == 2
    assert capsys.readouterr().out == ""


def test_proof_bundle_namespace_is_never_read_or_removed(fixture, capsys):
    """web/scripts/proof-bundle-cache.mjs shares LEAF_CI_CACHE_DIR under proof-bundles/.
    dep_cache must ignore it: no refusal, no rename, no deletion, on any action."""
    root = fixture[0]
    bundles = root / "cache/proof-bundles"
    write(bundles / ("a" * 24) / "index.html", b"<!doctype html>")
    write(bundles / ("a" * 24) / ".proof-bundle.json", b'{"schema":"leaf.proof-bundle.v2"}')
    write(bundles / (("b" * 24) + ".tmp-1-deadbeef") / "index.html", b"partial")
    before = snapshot(bundles)
    assert cache.ENTRY_RE.fullmatch("proof-bundles") is None
    write(root / "pip/http/body", b"wheel")
    write(root / "npm/_cacache/content/tool", b"tarball")
    assert invoke(fixture, capsys, "publish", "dl")["result"] == "published"
    bump(fixture, "proof-bundle-neighbour")
    # A read-only miss scans the cache for the nearest dl entry.
    report = invoke(fixture, capsys, "seed", "dl", writable=0, pip_cache=root / "pip2", npm_cache=root / "npm2")
    assert report["result"] == "nearest"
    write(root / "repo/web/.next/cache/webpack/client/0.pack", b"pack")
    assert invoke(fixture, capsys, "publish", "nx")["result"] == "published"
    write(root / "cache/.leaf-dep-cache-off-nx", b"")
    assert invoke(fixture, capsys, "seed", "nx")["result"] == "off"
    assert snapshot(bundles) == before

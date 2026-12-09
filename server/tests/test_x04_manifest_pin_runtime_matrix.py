"""Doubly pinned strict assembly is deterministic across safe optimized runtimes."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import subprocess
import sys
import pytest
from test_x04_assembly_source_pins import pinned_files
from test_x04_review_subprocess_chain import BOOTSTRAP
from test_x04_untrusted_derived_counts import X04_ROOT


@pytest.fixture(scope='module')
def baseline_procs(tmp_path_factory):
    root = tmp_path_factory.mktemp('x04-manifest-pin-base')
    source, manifest, expected = pinned_files(root); source.write_text(json.dumps(manifest), encoding='utf-8')
    raw = source.read_bytes(); digest = hashlib.sha256(raw).hexdigest()
    unrelated = root / 'unrelated'; unrelated.mkdir()
    script = str(X04_ROOT / 'scripts/assemble_x04_evidence_packet.py')
    args = [source, '--require-source-pins', '--expected-manifest-sha256', digest]
    baseline = subprocess.run([sys.executable, '-P', '-c', BOOTSTRAP, script, *map(str, args)],
        cwd=unrelated, env={'PYTHONHASHSEED': '0'}, capture_output=True, timeout=30)
    source.write_bytes(raw + b' ')
    output = root / 'packet.json'; output.write_bytes(b'previous')
    failed = subprocess.run([sys.executable, '-P', '-c', BOOTSTRAP, script, *map(str, args + ['--out', output])],
        cwd=unrelated, env={'PYTHONHASHSEED': '0'}, capture_output=True, timeout=30)
    assert output.read_bytes() == b'previous'
    return expected, baseline, failed


@pytest.mark.parametrize('seed', [1, 42, 123456])
def test_doubly_pinned_runtime_modes(seed, tmp_path, baseline_procs):
    source, manifest, expected = pinned_files(tmp_path); source.write_text(json.dumps(manifest), encoding='utf-8')
    raw = source.read_bytes(); digest = hashlib.sha256(raw).hexdigest()
    snapshots = {p: p.read_bytes() for p in tmp_path.iterdir()}
    unrelated = tmp_path / 'unrelated'; unrelated.mkdir()
    def run(arguments, optimized=False, chosen_seed=0):
        return subprocess.run([sys.executable, '-P', *(['-O'] if optimized else []), '-c', BOOTSTRAP,
            str(X04_ROOT / 'scripts/assemble_x04_evidence_packet.py'), *map(str, arguments)],
            cwd=unrelated, env={'PYTHONHASHSEED': str(chosen_seed)}, capture_output=True, timeout=30)
    args = [source, '--require-source-pins', '--expected-manifest-sha256', digest]
    base_expected, baseline, failed = baseline_procs
    assert base_expected == expected
    assert baseline.returncode == 0 and baseline.stderr == b'' and json.loads(baseline.stdout) == expected
    assert failed.returncode == 2 and failed.stdout == b'' and b'expected_sha256' in failed.stderr
    with ThreadPoolExecutor(max_workers=2) as pool:
        r0, r1 = pool.map(lambda opt: run(args, opt, seed), (False, True))
    for result in (r0, r1):
        assert (result.returncode, result.stdout, result.stderr) == (0, baseline.stdout, b'')
    assert all(p.read_bytes() == data for p, data in snapshots.items())
    source.write_bytes(raw + b' '); changed = source.read_bytes()
    out0, out1 = tmp_path / 'packet0.json', tmp_path / 'packet1.json'
    out0.write_bytes(b'previous'); out1.write_bytes(b'previous')
    with ThreadPoolExecutor(max_workers=2) as pool:
        f0, f1 = pool.map(lambda pair: run(args + ['--out', pair[1]], pair[0], seed), ((False, out0), (True, out1)))
    for result, output in ((f0, out0), (f1, out1)):
        assert (result.returncode, result.stdout, result.stderr) == (2, b'', failed.stderr)
        assert output.read_bytes() == b'previous' and source.read_bytes() == changed
    output = tmp_path / 'packet.json'; output.write_bytes(b'previous')
    args[-1] = hashlib.sha256(changed).hexdigest()
    assert run(args + ['--out', output]).returncode == 0 and output.read_bytes() == baseline.stdout

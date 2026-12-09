"""Safe optimized/hash-seed runtimes produce identical packets and stale refusals."""
from concurrent.futures import ThreadPoolExecutor
import json
import subprocess
import sys
import pytest
from test_x04_packet_assembly import manifest_files
from test_x04_review_subprocess_chain import BOOTSTRAP
from test_x04_untrusted_derived_counts import X04_ROOT
from compare_x04_offline_evidence import compare_evidence


@pytest.fixture(scope='module')
def baseline_procs(tmp_path_factory):
    root = tmp_path_factory.mktemp('x04-assembly-base')
    source, manifest, expected = manifest_files(root)
    unrelated = root / 'unrelated'; unrelated.mkdir()
    def run(script, args):
        return subprocess.run([sys.executable, '-P', '-c', BOOTSTRAP,
            str(X04_ROOT / 'scripts' / script), *map(str, args)], cwd=unrelated,
            env={'PYTHONHASHSEED': '0'}, capture_output=True, timeout=30)
    args = [source, '--max-total-input-bytes', '1000000']
    baseline = run('assemble_x04_evidence_packet.py', args)
    packet = root / 'packet.json'; packet.write_bytes(baseline.stdout)
    summary = run('validate_x04_evidence_packet.py', [packet])
    report = root / 'c.json'; artifact = expected['artifacts'][0]['artifact']
    report.write_text(json.dumps(compare_evidence(artifact, artifact)), encoding='utf-8')
    output = root / 'output.json'; output.write_bytes(b'previous')
    failed = run('assemble_x04_evidence_packet.py', args + ['--out', output])
    assert output.read_bytes() == b'previous'
    return expected, baseline, summary, failed


@pytest.mark.parametrize('seed', [1, 42, 123456])
def test_assembly_runtime_equivalence(seed, tmp_path, baseline_procs):
    source, manifest, expected = manifest_files(tmp_path)
    originals = {p: p.read_bytes() for p in tmp_path.iterdir()}
    unrelated = tmp_path / 'unrelated'; unrelated.mkdir()
    def run(script, args, optimized=False, chosen_seed=0):
        return subprocess.run([sys.executable, '-P', *(['-O'] if optimized else []), '-c', BOOTSTRAP,
            str(X04_ROOT / 'scripts' / script), *map(str, args)], cwd=unrelated,
            env={'PYTHONHASHSEED': str(chosen_seed)}, capture_output=True, timeout=30)
    args = [source, '--max-total-input-bytes', '1000000']
    base_expected, baseline, summary, failed = baseline_procs
    assert base_expected == expected
    assert baseline.returncode == 0 and baseline.stderr == b'' and json.loads(baseline.stdout) == expected
    packet = tmp_path / 'packet.json'; packet.write_bytes(baseline.stdout)
    assert summary.returncode == 0 and summary.stderr == b''
    assert json.loads(summary.stdout)['comparisons'][0]['report']['count'] == {'before': 6, 'after': 1, 'delta': -5}
    with ThreadPoolExecutor(max_workers=4) as pool:
        a0, v0, a1, v1 = pool.map(
            lambda call: run(*call),
            [('assemble_x04_evidence_packet.py', args, False, seed),
             ('validate_x04_evidence_packet.py', [packet], False, seed),
             ('assemble_x04_evidence_packet.py', args, True, seed),
             ('validate_x04_evidence_packet.py', [packet], True, seed)],
        )
    for result, checked in ((a0, v0), (a1, v1)):
        assert (result.returncode, result.stdout, result.stderr) == (0, baseline.stdout, b'')
        assert (checked.returncode, checked.stdout, checked.stderr) == (0, summary.stdout, b'')
    assert all(p.read_bytes() == data for p, data in originals.items())
    report = tmp_path / 'c.json'; artifact = expected['artifacts'][0]['artifact']
    report.write_text(json.dumps(compare_evidence(artifact, artifact)), encoding='utf-8')
    forged = report.read_bytes()
    out0, out1 = tmp_path / 'output0.json', tmp_path / 'output1.json'
    out0.write_bytes(b'previous'); out1.write_bytes(b'previous')
    assert failed.returncode == 2 and failed.stdout == b'' and b'contradict' in failed.stderr
    with ThreadPoolExecutor(max_workers=2) as pool:
        f0, f1 = pool.map(
            lambda pair: run('assemble_x04_evidence_packet.py', args + ['--out', pair[1]], pair[0], seed),
            ((False, out0), (True, out1)),
        )
    for result, output in ((f0, out0), (f1, out1)):
        assert (result.returncode, result.stdout, result.stderr) == (2, b'', failed.stderr)
        assert output.read_bytes() == b'previous' and report.read_bytes() == forged
    report.write_bytes(originals[report])
    output = tmp_path / 'output.json'; output.write_bytes(b'previous')
    assert run('assemble_x04_evidence_packet.py', args + ['--out', output]).returncode == 0
    assert output.read_bytes() == baseline.stdout and all(p.read_bytes() == data for p, data in originals.items())

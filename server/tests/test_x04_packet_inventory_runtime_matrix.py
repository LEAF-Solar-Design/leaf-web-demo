"""Network-denied file/stdin runtimes preserve optional inventory decisions."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import subprocess
import sys
import pytest
from test_x04_packet_cross_binding import packet
from test_x04_review_subprocess_chain import BOOTSTRAP
from test_x04_untrusted_derived_counts import X04_ROOT
import validate_x04_evidence_packet as checker


@pytest.fixture(scope='module')
def baseline_for(tmp_path_factory):
    """Run the deterministic seed=0 baseline once per stdin mode."""
    base_dir = tmp_path_factory.mktemp('inventory_baseline')
    value = packet(); raw = json.dumps(value).encode(); digest = hashlib.sha256(raw).hexdigest()
    source = base_dir / 'packet.json'; source.write_bytes(raw)
    other = base_dir / 'unrelated'; other.mkdir()
    script = str(X04_ROOT / 'scripts/validate_x04_evidence_packet.py')
    cache = {}

    def get(stdin):
        if stdin not in cache:
            args = ['-' if stdin else str(source), '--expected-packet-sha256', digest,
                    '--expected-artifact-id', 'a', '--expected-artifact-id', 'b']
            cache[stdin] = subprocess.run(
                [sys.executable, '-P', '-c', BOOTSTRAP, script, *args],
                input=raw if stdin else None, cwd=other, env={'PYTHONHASHSEED': '0'},
                capture_output=True, timeout=30)
        return raw, cache[stdin]

    return get


@pytest.mark.parametrize('stdin', [False, True])
@pytest.mark.parametrize('seed', [1, 42, 123456])
def test_inventory_runtime_matrix_and_retry(stdin, seed, tmp_path, baseline_for):
    value = packet(); raw = json.dumps(value).encode(); digest = hashlib.sha256(raw).hexdigest()
    source = tmp_path / 'packet.json'; source.write_bytes(raw); output = tmp_path / 'summary.json'
    other = tmp_path / 'unrelated'; other.mkdir(); script = str(X04_ROOT / 'scripts/validate_x04_evidence_packet.py')
    def run(optimized, selected_seed, ids, out_path=output):
        args = ['-' if stdin else str(source), '--expected-packet-sha256', digest]
        if out_path is not None: args += ['--out', str(out_path)]
        for identity in ids or []: args += ['--expected-artifact-id', identity]
        return subprocess.run([sys.executable, '-P', *(['-O'] if optimized else []), '-c', BOOTSTRAP, script, *args],
            input=raw if stdin else None, cwd=other, env={'PYTHONHASHSEED': str(selected_seed)},
            capture_output=True, timeout=30)
    baseline_raw, baseline = baseline_for(stdin)
    assert baseline_raw == raw
    assert baseline.returncode == 0 and baseline.stderr == b''
    refusal = None
    cases = [(optimized, ids, tmp_path / f'summary-{i}.json')
             for i, (optimized, ids) in enumerate(
                 (opt, ids) for opt in (False, True) for ids in (['b', 'a'], ['a'], None))]
    for _, _, out_path in cases:
        out_path.write_bytes(b'previous')
    with ThreadPoolExecutor(max_workers=len(cases)) as pool:
        results = list(pool.map(lambda c: run(c[0], seed, c[1], c[2]), cases))
    for (_, ids, out_path), actual in zip(cases, results):
        assert actual.stdout == b'' and source.read_bytes() == raw
        if ids == ['a']:
            assert actual.returncode == 2 and out_path.read_bytes() == b'previous'
            assert b'expected inventory' in actual.stderr and b'Traceback' not in actual.stderr
            if refusal is None: refusal = actual.stderr
            assert actual.stderr == refusal
        else:
            assert actual.returncode == 0 and actual.stderr == b'' and out_path.read_bytes() == baseline.stdout
    assert run(True, seed, ['a', 'b']).returncode == 0 and output.read_bytes() == baseline.stdout
    assert json.loads(output.read_bytes()) == checker.validate_packet(value)
    assert not list(tmp_path.glob('.x04-*'))

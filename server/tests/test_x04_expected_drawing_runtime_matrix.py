"""Network-denied safe-path runtimes preserve optional artifact identity decisions."""
from concurrent.futures import ThreadPoolExecutor
import json
import subprocess
import sys
import pytest
from test_x04_comparison_delta_algebra import artifact
from test_x04_review_subprocess_chain import BOOTSTRAP
from test_x04_untrusted_derived_counts import X04_ROOT


def _baseline_inputs():
    value = artifact(0); identity = 'synthetic-\u00e9'
    value['drawing']['id'] = value['request']['drawing_id'] = identity
    return identity, json.dumps(value).encode()


@pytest.fixture(scope='module')
def baseline_for(tmp_path_factory):
    """Seed-0, non-optimized baseline once per input mode (stdin or file) per module.

    Runs in its own temporary directory; every case still runs its own seeds,
    optimized mode, refusals, output-file checks and retry.
    """
    results = {}
    def get(stdin):
        if stdin not in results:
            identity, raw = _baseline_inputs()
            root = tmp_path_factory.mktemp('x04-baseline-' + ('stdin' if stdin else 'file'))
            source = root / 'artifact.json'; source.write_bytes(raw)
            other = root / 'unrelated'; other.mkdir()
            script = str(X04_ROOT / 'scripts/validate_x04_offline_evidence.py')
            args = ['-' if stdin else str(source), '--expected-drawing-id', identity]
            proc = subprocess.run([sys.executable, '-P', '-c', BOOTSTRAP, script, *args],
                input=raw if stdin else None, cwd=other, env={'PYTHONHASHSEED': '0'},
                capture_output=True, timeout=30)
            assert not list(root.glob('.x04-*'))
            results[stdin] = (raw, proc)
        return results[stdin]
    return get


@pytest.mark.parametrize('stdin', [False, True])
@pytest.mark.parametrize('seed', [1, 42, 123456])
def test_expected_identity_runtime_modes_and_retry(stdin, seed, tmp_path, baseline_for):
    value = artifact(0); identity = 'synthetic-\u00e9'
    value['drawing']['id'] = value['request']['drawing_id'] = identity
    raw = json.dumps(value).encode(); source = tmp_path / 'artifact.json'; source.write_bytes(raw)
    output = tmp_path / 'checked.json'; other = tmp_path / 'unrelated'; other.mkdir()
    script = str(X04_ROOT / 'scripts/validate_x04_offline_evidence.py')
    def run(optimized, selected_seed, expected, out_path=output):
        args = ['-' if stdin else str(source)]
        if out_path is not None: args += ['--out', str(out_path)]
        if expected is not None: args += ['--expected-drawing-id', expected]
        return subprocess.run([sys.executable, '-P', *(['-O'] if optimized else []), '-c', BOOTSTRAP, script, *args],
            input=raw if stdin else None, cwd=other, env={'PYTHONHASHSEED': str(selected_seed)},
            capture_output=True, timeout=30)
    baseline_raw, baseline = baseline_for(stdin)
    assert baseline_raw == raw
    assert baseline.returncode == 0 and baseline.stderr == b''
    wrong = identity + '-wrong'; refusal = None
    cases = [(optimized, expected, tmp_path / f'checked-{i}.json')
             for i, (optimized, expected) in enumerate(
                 (opt, exp) for opt in (False, True) for exp in (identity, wrong, None))]
    for _, _, out_path in cases:
        out_path.write_bytes(b'previous')
    with ThreadPoolExecutor(max_workers=len(cases)) as pool:
        results = list(pool.map(lambda c: run(c[0], seed, c[1], c[2]), cases))
    for (_, expected, out_path), actual in zip(cases, results):
        assert actual.stdout == b'' and source.read_bytes() == raw
        if expected == wrong:
            assert actual.returncode == 2 and out_path.read_bytes() == b'previous'
            assert b'Expected drawing ID' in actual.stderr and b'Traceback' not in actual.stderr
            if refusal is None: refusal = actual.stderr
            assert actual.stderr == refusal
        else:
            assert actual.returncode == 0 and actual.stderr == b'' and out_path.read_bytes() == baseline.stdout
    assert run(True, seed, identity, output).returncode == 0 and output.read_bytes() == baseline.stdout
    assert json.loads(output.read_bytes())['recomputed_result'] == {
        'count': 6, 'highlight_handles': ['A'], 'original_bytes_integrity': 'unverified'}
    assert not list(tmp_path.glob('.x04-*'))

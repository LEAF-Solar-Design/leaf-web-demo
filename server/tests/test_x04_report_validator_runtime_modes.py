"""Saved-report runtime modes preserve exact offline results and refusals."""
from concurrent.futures import ThreadPoolExecutor
import json
import subprocess
import sys
import pytest
from test_x04_comparison_report_contract import comparison
from test_x04_batch_report_contract import batch
from test_x04_review_subprocess_chain import BOOTSTRAP
from test_x04_untrusted_derived_counts import X04_ROOT


@pytest.fixture(scope='module')
def baseline_for(tmp_path_factory):
    cache = {}
    script = str(X04_ROOT / 'scripts' / 'validate_x04_review_report.py')
    def get(factory):
        if factory not in cache:
            root = tmp_path_factory.mktemp('x04-report-base-' + factory.__name__)
            source, target = root / 'report.json', root / 'output.json'
            unrelated = root / 'unrelated'; unrelated.mkdir()
            report = factory()
            source.write_text(json.dumps(report), encoding='utf-8')
            valid_base = subprocess.run([sys.executable, '-P', '-c', BOOTSTRAP, script, str(source)],
                cwd=unrelated, env={'PYTHONHASHSEED': '0'}, capture_output=True, timeout=30)
            if factory is comparison:
                report['count']['delta'] += 1
            else:
                report['results'][0]['index'] = 99
            forged = root / 'forged.json'; forged.write_text(json.dumps(report), encoding='utf-8')
            target.write_bytes(b'prior output')
            forged_base = subprocess.run([sys.executable, '-P', '-c', BOOTSTRAP, script, str(forged), '--out', str(target)],
                cwd=unrelated, env={'PYTHONHASHSEED': '0'}, capture_output=True, timeout=30)
            assert target.read_bytes() == b'prior output'
            cache[factory] = (valid_base, forged_base)
        return cache[factory]
    return get


@pytest.mark.parametrize('factory', [comparison, batch])
@pytest.mark.parametrize('seed', [1, 42, 123456])
def test_optimized_and_hash_seed_modes(factory, seed, tmp_path, baseline_for):
    source, target = tmp_path / 'report.json', tmp_path / 'output.json'
    forged_source = tmp_path / 'forged.json'
    unrelated = tmp_path / 'unrelated'; unrelated.mkdir()
    report = factory()
    source.write_text(json.dumps(report), encoding='utf-8')
    raw = source.read_bytes()
    if factory is comparison:
        report['count']['delta'] += 1
    else:
        report['results'][0]['index'] = 99
    forged_source.write_text(json.dumps(report), encoding='utf-8')
    forged = forged_source.read_bytes()
    script = str(X04_ROOT / 'scripts' / 'validate_x04_review_report.py')
    def run(optimized, arguments, selected_seed):
        return subprocess.run([sys.executable, '-P', *(['-O'] if optimized else []),
            '-c', BOOTSTRAP, script, *map(str, arguments)], cwd=unrelated,
            env={'PYTHONHASHSEED': str(selected_seed)}, capture_output=True, timeout=30)
    valid_base, forged_base = baseline_for(factory)
    assert valid_base.returncode == 0 and valid_base.stderr == b''
    assert forged_base.returncode == 2 and forged_base.stdout == b'' and b'refused' in forged_base.stderr
    t0, t1 = tmp_path / 'out0.json', tmp_path / 'out1.json'
    t0.write_bytes(b'prior output'); t1.write_bytes(b'prior output')
    with ThreadPoolExecutor(max_workers=4) as pool:
        v0, v1, f0, f1 = pool.map(
            lambda call: run(*call),
            [(False, [source], seed), (True, [source], seed),
             (False, [forged_source, '--out', t0], seed), (True, [forged_source, '--out', t1], seed)],
        )
    for actual in (v0, v1):
        assert (actual.returncode, actual.stdout, actual.stderr) == (
            valid_base.returncode, valid_base.stdout, valid_base.stderr)
    for actual, t in ((f0, t0), (f1, t1)):
        assert (actual.returncode, actual.stdout, actual.stderr) == (
            forged_base.returncode, forged_base.stdout, forged_base.stderr)
        assert t.read_bytes() == b'prior output' and forged_source.read_bytes() == forged
    source.write_bytes(raw)
    target.write_bytes(b'prior output')
    assert run(True, [source, '--out', target], seed).returncode == 0
    checked = json.loads(target.read_bytes())
    assert checked['validation_scope'] == 'saved_report_internal_consistency'
    assert checked['underlying_artifacts_revalidated'] is False
    assert checked['original_bytes_integrity'] == 'unverified'
    assert not list(tmp_path.glob('.x04-*'))

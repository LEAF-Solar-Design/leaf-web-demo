"""Offline regression controls for the zero-upload X07 grade path."""
from collections import Counter
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import importlib.util
import json
import sys
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from x07_window_walk import ProductFailure, Walk, profile_path, candidate_matches, candidate_oracles, exact_selection, same_pin
import xbench_session

spec = importlib.util.spec_from_file_location('x07', ROOT / 'benches' / 'x07.py')
x07 = importlib.util.module_from_spec(spec)
spec.loader.exec_module(x07)


class GradeControls(unittest.TestCase):
    def test_no_binding_or_historical_option_never_opens_browser(self):
        with TemporaryDirectory() as tmp, patch.object(xbench_session, 'signed_in') as login:
            for opts in ({}, {'keep_project': '1'}, {'window_binding': str(Path(tmp) / 'absent')}):
                ctx = SimpleNamespace(out_dir=Path(tmp), source_sha='1'*40, base=xbench_session.STAGING_ORIGIN, options=opts, manifest={})
                steps = x07.run(ctx)
                self.assertEqual([(s.n, s.verdict) for s in steps], [(n, 'UNREADABLE') for n in range(1, 8)])
                self.assertEqual(json.loads((Path(tmp) / 'window-observations.json').read_text())['browser'],
                                 'not opened')
            login.assert_not_called()

    def test_oracle_counts_and_locations_both_matter(self):
        with TemporaryDirectory() as tmp:
            csv = Path(tmp) / 'oracle.csv'
            csv.write_text('A,Rack,,PV,1,3\nA,Rack,,PV,4,2\nA,Spare,,PV,0,5\n', encoding='utf-8')
            manifest = {'fixtures': [{'id': 'native', 'role': 'oracle', 'path': str(csv)}]}
            oracles = candidate_oracles(manifest, {'window_oracle': {'fixture_id': 'native'}})
            cells = ['Rack', 'PV', '2', '1, 2, 4, 3']
            self.assertTrue(candidate_matches(cells, oracles))
            self.assertFalse(candidate_matches([*cells[:2], '3', cells[3]], oracles))
            self.assertFalse(candidate_matches([*cells[:3], '1, 2, 4, 4'], oracles))
            self.assertFalse(candidate_matches(['Spare', *cells[1:]], oracles))

    def test_scored_selection_must_match_exact_copy(self):
        fixture = dict(module_block='Module', module_layer='PV', design_window=[0, 0, 2, 4])
        selection = dict(block='Module', layer='PV', design_window=[0, 0, 2, 4], count=12)
        self.assertTrue(exact_selection({'selection': selection}, fixture, 12))
        for change in [dict(design_window=[10, 0, 12, 4]), dict(count=11), dict(layer='spare')]:
            self.assertFalse(exact_selection({'selection': dict(selection, **change)}, fixture, 12))
        with self.assertRaises(ValueError):
            exact_selection({}, fixture, 12)

    def test_reopen_requires_same_id_version_customer_project_and_roles(self):
        pin = dict(customer_key='a', project_key='x', profile_id='profile', version=1,
                   roles={'module': {'block': 'R', 'layer': 'M'}})
        self.assertTrue(same_pin(pin, dict(pin)))
        for key in pin:
            self.assertFalse(same_pin(pin, dict(pin, **{key: None})))

    def test_only_one_bound_write_and_no_upload_or_foreign_write(self):
        walk = Walk.__new__(Walk)
        walk.ctx = SimpleNamespace(base='https://staging.example')
        walk.check_source = Mock()
        walk.check_window = Mock()
        walk.allowed = ('POST', '/api/versions/exact/role-profile')
        walk.attempts = Counter()
        walk.blocked_requests = Counter()
        def issue(url, method='POST'):
            route = Mock(request=SimpleNamespace(method=method, url=url))
            walk.guard(route)
            return route
        issue('https://staging.example/api/drawings/upload').abort.assert_called_once()
        issue('https://elsewhere.example/api/versions/exact/role-profile').abort.assert_called_once()
        url = 'https://staging.example/api/versions/exact/role-profile'
        issue(url).continue_.assert_called_once()
        issue(url).abort.assert_called_once()
        self.assertEqual(sum(walk.attempts.values()), 1)
        walk.allowed = ('PUT', '/api/versions/exact/role-profile')
        walk.check_source.side_effect = ValueError('closed')
        issue(url, 'PUT').abort.assert_called_once()


class WindowSequenceTest(unittest.TestCase):
    """Exercise the scoring sequence with controlled receipts, never a live product verdict."""
    def run_sequence(self, *, foreign=False, stale_edit=False, missing_reuse=False):
        walk = Walk.__new__(Walk)
        cases = dict(first='a0', competing='b0', copy='b1', reuse=['a1', 'a2'])
        walk.packet = dict(cases=cases, edit=dict(role='roof', layer='Roof Outline'))
        walk.native = {k: dict(fixture=k, organization_id=k[0], project_id=k, drawing_id=k+'d', version_id=k+'v')
                       for k in ('a0','b0','b1','a1','a2')}
        walk.cross = [dict(walk.native['a1'], fixture='b0', drawing_id='cross-b', version_id='cross-bv'),
                      dict(walk.native['b1'], fixture='a0', drawing_id='cross-a', version_id='cross-av')]
        walk.fixtures = {k: dict(module_block='R', module_layer='PV') for k in walk.native}
        walk.fixtures['b1']['design_window'] = [0,0,2,4]
        walk.counts = {k: 12 for k in walk.native}
        walk.page = Mock()
        control = walk.page.get_by_role.return_value
        control.get_by_label.return_value.input_value.side_effect = lambda: 'PV'
        control.get_by_label.side_effect = lambda label, **kw: Mock(
            input_value=Mock(return_value={'Module block':'R','Module layer':'PV','Roof layer':''}[label]),
            is_editable=Mock(return_value=True))
        walk.responses = {}
        walk.attempts = Counter()
        walk.trace = []
        walk.pick_copy = Mock()
        def pin(row):
            return dict(profile_id='profile-'+row['organization_id'], project_key=row['project_id'],
                        customer_key=row['organization_id'], version=1, roles={'module':{'block':'R','layer':'PV'}})
        walk.confirm = lambda row, n: pin(row)
        def open_fixture(row, allow_apply=False):
            if allow_apply:
                f = walk.fixtures[row['fixture']]
                walk.responses[('POST', profile_path(row))] = dict(selection=dict(
                    count=12, block='R', layer='PV', design_window=f.get('design_window')))
            return {'application_record':None}, None
        walk.open = open_fixture
        edited = False
        def save(*args, **kw):
            nonlocal edited
            if walk.current == 7:
                key = ('PUT', profile_path(walk.native['a0']))
                walk.attempts[key] = 1
                walk.responses[key] = {}
                edited = True
        control.get_by_role.return_value.click.side_effect = save
        def read(row):
            if row in walk.cross:
                return dict(application_record={'profile_id':'profile-b'} if foreign else None,
                            compatibility=dict(decision='propose_fresh'))
            old = pin(row)
            if missing_reuse and row == walk.native['a1']:
                return dict(application_record=None)
            profile = dict(old, roles={**old['roles'],'roof':{'layer':'Roof Outline'}}, version=2)
            return dict(application_record=profile if stale_edit and edited else old,
                        profile=profile if edited else old)
        walk.read = read
        results = {}
        def score(n, ok, observed, expected):
            results[n] = ok
            if not ok:
                raise ProductFailure()
        walk.score = score
        try:
            walk.run()
        except ProductFailure:
            pass
        return results

    def test_reuse_is_scored_after_bidirectional_fresh_proposals(self):
        self.assertEqual(list(self.run_sequence()), [3,6,4,5,7])

    def test_foreign_pin_missing_reuse_and_overwritten_old_version(self):
        for option, step in [('foreign', 6), ('missing_reuse', 4), ('stale_edit', 7)]:
            with self.subTest(option=option):
                result = self.run_sequence(**{option: True})
                self.assertIs(result[step], False)
                self.assertEqual(list(result)[-1], step)

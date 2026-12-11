"""Synthetic controls for the seven-import setup receipt used by X07."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys
import unittest
from uuid import UUID

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from x07_resume_bindings import validate_bindings


def uid(n):
    return str(UUID(int=n))


class ResumeBindingsTest(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2030, 1, 1, tzinfo=timezone.utc)
        self.sha = 'e' * 40
        self.fixtures = [
            dict(id=f'file-{i}', role='drawing', sha256=str(i) * 64, customer=group)
            for i, group in enumerate(('a', 'a', 'a', 'b', 'b'), 1)
        ]
        rows = []
        for i, f in enumerate(self.fixtures):
            rows.append(dict(kind='ordinary', fixture=f['id'], sha256=f['sha256'],
                             project_id=uid(10+i), organization_id=uid(1 if i < 3 else 2),
                             project_name=f'setup-{i}', drawing_id=uid(20+i), version_id=uid(30+i)))
        for i, (src, dest) in enumerate(((0, 4), (3, 1))):
            rows.append(dict(rows[dest], kind='opposite-customer', fixture=rows[src]['fixture'],
                             sha256=rows[src]['sha256'], drawing_id=uid(40+i), version_id=uid(50+i)))
        self.packet = dict(state='OPEN', scope='zero-upload-grade', window_id='test-window',
                           source_sha=self.sha, opens_at=self.now.isoformat(),
                           cutoff=(self.now + timedelta(minutes=20)).isoformat(), inputs=rows)

    def validate(self, packet):
        return validate_bindings(packet, self.fixtures, self.sha, self.now)

    def test_seven_distinct_imports_and_five_projects(self):
        result = self.validate(self.packet)
        self.assertEqual(len(result), 7)
        self.assertEqual(len({r['project_id'] for r in result}), 5)

    def test_unusable_window(self):
        for key, value in [('state', 'CLOSED'), ('scope', 'setup'), ('source_sha', 'f'*40),
                           ('cutoff', (self.now + timedelta(minutes=3)).isoformat()),
                           ('opens_at', (self.now + timedelta(minutes=1)).isoformat())]:
            with self.subTest(key=key), self.assertRaises(ValueError):
                self.validate(dict(self.packet, **{key: value}))

    def test_incomplete_reused_or_swapped_import(self):
        for key, val in [('sha256', 'a'*64), ('drawing_id', uid(20)), ('version_id', uid(30)),
                         ('organization_id', uid(1)), ('project_id', uid(90)), ('project_name','wrong')]:
            packet = deepcopy(self.packet)
            packet['inputs'][-2][key] = val
            with self.subTest(key=key), self.assertRaises(ValueError):
                self.validate(packet)
        with self.assertRaises(ValueError):
            self.validate(dict(self.packet, inputs=self.packet['inputs'][:-1]))

    def test_two_distinct_orgs_and_both_directions_required(self):
        packet = deepcopy(self.packet)
        for row in packet['inputs']:
            row['organization_id'] = uid(1)
        with self.assertRaises(ValueError):
            self.validate(packet)
        packet = deepcopy(self.packet)
        packet['inputs'][-1] = dict(packet['inputs'][-2], drawing_id=uid(61), version_id=uid(62))
        with self.assertRaises(ValueError):
            self.validate(packet)

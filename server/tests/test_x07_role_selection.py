from contextlib import contextmanager
import copy
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from uuid import UUID

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from dxf_intake import parse_dxf_bytes
from test_x07_customer_profile_store import connection
from x07_role_selection import SelectionError, select_modules


def insert(handle, name, layer, x, y, *extra):
    return ((0, 'INSERT'), (5, handle), (2, name), (8, layer),
            (10, x), (20, y), *extra)


def block(name, x, y, *entities):
    return ((0, 'BLOCK'), (2, name), (10, x), (20, y),
            *entities, (0, 'ENDBLK'))


def parse(definitions, entities):
    pairs = ((0, 'SECTION'), (2, 'BLOCKS'), *definitions, (0, 'ENDSEC'),
             (0, 'SECTION'), (2, 'ENTITIES'), *entities, (0, 'ENDSEC'), (0, 'EOF'))
    return parse_dxf_bytes(''.join(f'{code}\n{value}\n' for code, value in pairs).encode())


def outline(handle, vertices, layer='ROOF'):
    coordinates = tuple(pair for x, y in vertices for pair in ((10, x), (20, y)))
    return ((0, 'LWPOLYLINE'), (5, handle), (8, layer), (90, len(vertices)), (70, 1), *coordinates)


@pytest.mark.parametrize(('kind', 'layers'), [
    ('outline', ('Deck East', 'Deck West')),
    ('outline', ('Roof Lower', 'Roof Upper')),
    ('insert', ('Roof East', 'Roof West')),
])
def test_mounted_roof_inheritance_candidates_preserve_original_pin(
        connection, monkeypatch, kind, layers):
    from fastapi.testclient import TestClient
    from app import app
    from routers import x07_profiles as profiles
    from x07_postgres_profile_store import PostgresProfileStore

    org, project, drawing, before, after = (UUID(int=num) for num in range(1, 6))
    module = insert('F1', 'Panel', 'MODULES', 1, 1)
    original_outline = outline('E1', [(0, 0), (20, 0), (20, 5), (0, 5)], 'Roof Middle')
    entities, expected = [], []
    names = ('Level East', 'Level West')
    for x, handle, layer, name in zip((0, 10), ('E1', 'E2'), layers, names):
        role = {'layer': layer}
        if kind == 'insert':
            entities.extend(insert(handle, name, layer, x, 0))
            bounds = [x, 0, x, 0]
            role['block'] = name
        else:
            entities.extend(outline(handle, [(x, 0), (x + 10, 0), (x + 10, 5), (x, 5)], layer))
            bounds = [x, 0, x + 10, 5]
        expected.append({'handle': handle, 'kind': kind, 'role': role, 'bounds': bounds})

    # Shared labels cannot establish an exact successor for a layer-only role.
    clip = [(30, 0), (35, 0), (35, 5), (30, 5)]
    entities.extend(outline('A3', clip, 'Unrelated'))
    entities.extend(outline('A4', [(x + 10, y) for x, y in clip], 'Unrelated'))
    definitions = (*block('Panel', 0, 0), *block(names[0], 0, 0), *block(names[1], 0, 0))
    intakes = {before: parse(definitions, (*module, *original_outline)),
               after: parse(definitions, (*module, *entities))}

    store = PostgresProfileStore(connection, str(org))
    roles = {'module': {'block': 'Panel', 'layer': 'MODULES'}, 'roof': {'layer': 'Roof Middle'}}
    with connection.db:
        store.save_version(str(org), roles, expected_version=0)
        pin = store.apply_to_project(str(project), str(org), expected_version=1)

    @contextmanager
    def transaction():
        with connection.db:
            yield connection

    def resolve(tenant, requested_project, revision, *, drawing_id, write):
        assert (tenant, requested_project, drawing_id) == (org, project, drawing)
        assert not write or revision == after
        return SimpleNamespace(binding=SimpleNamespace(organization_id=org), intake=intakes[revision])

    monkeypatch.setitem(app.dependency_overrides, profiles.deps.require_active_tenant, lambda: org)
    monkeypatch.setattr(profiles.context_service, 'resolve_context', resolve)
    monkeypatch.setattr(profiles.platform_link, 'platform_db', lambda: SimpleNamespace(transaction=transaction))
    client = TestClient(app)
    older, newer = (profiles.PATH.format(project_id=project, drawing_id=drawing, input_version_id=revision)
                    for revision in (before, after))
    connection.statements.clear()
    old = client.get(older)
    new = client.get(newer)
    assert old.status_code == new.status_code == 200, new.text
    assert old.json()['roof_inheritance_candidates'] == []
    assert new.json()['input_version_id'] == str(after)
    assert new.json()['roof_inheritance_candidates'] == expected
    assert new.json()['application_record'] == old.json()['application_record'] == pin
    assert all(sql.startswith('SELECT') for sql in connection.statements)

    selected = {**roles, 'roof': expected[1]['role']}
    saved = client.put(newer, json={'expected_version': 1, 'roles': selected})
    assert saved.status_code == 200, saved.text
    assert saved.json()['profile']['roles'] == selected
    assert client.get(newer).json()['roof_inheritance_candidates'] == []
    assert store.application_record(str(project), str(org)) == pin


class SelectionTests(unittest.TestCase):
    def select(self, rows, window=(0, 0, 2, 2)):
        return select_modules({'inserts': rows}, block='Panel', layer='MODULES', window=window)

    def row(self, x, y, **extra):
        return {'name': 'Panel', 'layer': 'MODULES', 'x': x, 'y': y, **extra}

    def test_three_repeated_copies_pick_exactly_one(self):
        rows = [self.row(x + offset, y) for offset in (0, 10, 20)
                for x, y in ((0, 0), (1, 1), (2, 2))]
        self.assertEqual(self.select(rows, (10, 0, 12, 2))['insert_indices'], [3, 4, 5])

    def test_inclusive_edges_and_no_implicit_tolerance(self):
        rows = [self.row(x, y) for x, y in ((0, 0), (0, 2), (2, 0), (2, 2),
                                            (-0.000001, 1), (2.000001, 1))]
        self.assertEqual(self.select(rows)['count'], 4)

    def test_case_insensitive_symbols_but_both_must_match(self):
        rows = [self.row(1, 1, name='pAnEl', layer='modules'), self.row(1, 1, name='Other'),
                self.row(1, 1, layer='Other')]
        self.assertEqual(self.select(rows)['count'], 1)

    def test_point_window_and_ignored_transform(self):
        self.assertEqual(self.select([self.row(1, 1, rot=5, scale=[9, 9], z=200)],
                                     (1, 1, 1, 1))['count'], 1)

    def test_invalid_windows_and_matching_origins_refuse(self):
        for window in ((2, 0, 1, 2), (0, 0, float('inf'), 2), (0, 0, True, 2), (0, 0, 2)):
            with self.subTest(window=window), self.assertRaises(SelectionError):
                self.select([], window)
        for value in (float('nan'), float('inf'), True, '1', None):
            with self.subTest(value=value), self.assertRaises(SelectionError):
                self.select([self.row(value, 1)])

    def test_no_input_mutation_or_output_alias(self):
        intake = {'inserts': [self.row(1, 1, handle='A')]}
        window = [0, 0, 2, 2]
        before = copy.deepcopy(intake)
        result = select_modules(intake, block='Panel', layer='MODULES', window=window)
        result['design_window'][0] = 90
        self.assertEqual(window, [0, 0, 2, 2])
        self.assertEqual(intake, before)

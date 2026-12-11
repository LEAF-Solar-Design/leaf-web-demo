"""Drive the X07 window through the mounted Studio controls and record per-step evidence."""
from collections import Counter
import csv
import math
from datetime import datetime, timezone
import json
from pathlib import Path
import re
from urllib.parse import urlsplit

from xbench_core import Step, read_health, write_json_atomic
from x07_resume_bindings import validate_bindings


def profile_path(row):
    return (f"/api/projects/{row['project_id']}/drawings/{row['drawing_id']}"
            f"/versions/{row['version_id']}/role-profile")


def same_pin(before, after):
    keys = ('customer_key', 'project_key', 'profile_id', 'version', 'roles')
    return (isinstance(before, dict) and isinstance(after, dict)
            and all(k in before and before[k] == after.get(k) for k in keys))


def exact_selection(result, fixture, count):
    if not isinstance(result, dict) or not isinstance(result.get('selection'), dict):
        raise ValueError('no observed selection receipt')
    value = result['selection']
    return (value.get('block') == fixture['module_block'] and value.get('layer') == fixture['module_layer']
            and type(value.get('count')) is int and value['count'] == count
            and ('design_window' not in fixture or value.get('design_window') == fixture['design_window']))


def candidate_oracles(manifest, fixture):
    """Independently count block/layer insertion rows and their extents."""
    oracle = fixture.get('count_oracle') or fixture['window_oracle']
    paths = {f['id']: f['path'] for f in manifest['fixtures'] if f.get('role') == 'oracle'}
    source = paths[oracle['fixture_id']] if 'fixture_id' in oracle else oracle['path']
    if source not in paths.values():
        raise ValueError('unbound competing-set oracle')
    records = {}
    with Path(source).open(newline='', encoding='utf-8-sig') as stream:
        for row in csv.reader(stream):
            if len(row) < 6 or row[0] != 'A':
                continue
            x, y = float(row[4]), float(row[5])
            if not all(map(math.isfinite, (x, y))):
                raise ValueError('nonfinite oracle coordinate')
            key = (row[1], row[3])
            count, box = records.get(key, (0, (x, y, x, y)))
            records[key] = (count + 1, (min(x, box[0]), min(y, box[1]), max(x, box[2]), max(y, box[3])))
    return records


def candidate_matches(cells, oracles):
    if len(cells) != 4 or tuple(cells[:2]) not in oracles or not cells[2].isdigit():
        return False
    count, expected = oracles[tuple(cells[:2])]
    try:
        bounds = list(map(float, cells[3].split(',')))
    except ValueError:
        return False
    return (int(cells[2]) == count and len(bounds) == 4 and
            all(math.isclose(a, b, rel_tol=1e-10, abs_tol=1e-6) for a, b in zip(bounds, expected)))


class ProductFailure(Exception):
    pass


class Walk:
    def __init__(self, ctx, input_file, open_version, counts, page, packet):
        self.ctx, self.input_file, self.open_version = ctx, input_file, open_version
        self.counts, self.page, self.packet = counts, page, packet
        self.fixtures = {f['id']: f for f in ctx.manifest['fixtures'] if f.get('role') == 'drawing'}
        self.steps = {}
        self.responses = {}
        self.blocked_requests = Counter()
        self.allowed = None
        self.attempts = Counter()
        self.evidence = ctx.out_dir / 'window-observations.json'
        self.rows = self.check_window()
        self.native = {r['fixture']: r for r in self.rows if r['kind'] == 'ordinary'}
        self.cross = [r for r in self.rows if r['kind'] == 'opposite-customer']
        self.current = 1
        self.trace = []

    def check_window(self):
        if json.loads(self.input_file.read_text(encoding='utf-8-sig')) != self.packet:
            raise ValueError('grade binding or window changed')
        return validate_bindings(self.packet, self.ctx.manifest['fixtures'], self.ctx.source_sha,
                                 datetime.now(timezone.utc))

    def check_source(self):
        self.check_window()
        if read_health(self.ctx.base) != self.ctx.source_sha:
            raise ValueError('deployment drift')

    def guard(self, route):
        request = route.request
        url = urlsplit(request.url)
        if url.netloc == urlsplit(self.ctx.base).netloc:
            try:
                self.check_window()
            except (OSError, ValueError):
                return route.abort()
        if request.method in ('GET', 'HEAD', 'OPTIONS'):
            return route.continue_()
        target = (request.method, url.path)
        if (url.scheme, url.netloc) != ('https', urlsplit(self.ctx.base).netloc) or target != self.allowed:
            self.blocked_requests[request.method] += 1
            if url.netloc == urlsplit(self.ctx.base).netloc and (
                    url.path.startswith(('/api/projects/', '/api/drawings', '/api/uploads'))):
                self.blocked_requests['scope'] += 1
            return route.abort()
        try:
            self.check_source()
        except Exception:
            return route.abort()
        self.allowed = None
        self.attempts[target] += 1
        return route.continue_()

    def response(self, response):
        request = response.request
        url = urlsplit(response.url)
        if (url.scheme, url.netloc) != ('https', urlsplit(self.ctx.base).netloc):
            return
        key = (request.method, url.path)
        if key not in self.attempts or request.method not in ('POST', 'PUT'):
            return
        if response.status == 200:
            self.responses[key] = response.json()

    def read(self, row):
        import xbench_session
        status, data = xbench_session.api_json(self.page, 'GET', profile_path(row), origin=self.ctx.base,
            headers={'X-Org-Id': row['organization_id'], 'X-Project-Id': row['project_id']}, timeout_s=10)
        expected = dict(customer_key=row['organization_id'], project_key=row['project_id'],
                        drawing_key=row['drawing_id'], input_version_id=row['version_id'])
        if (status != 200 or not isinstance(data, dict) or data.get('degraded_mode') is not False
                or any(data.get(k) != v for k, v in expected.items()) or 'application_record' not in data):
            raise ValueError('role profile read unavailable or outside bound project/version')
        return data

    def open(self, row, allow_apply=False):
        self.allowed = None
        self.check_source()
        before = self.read(row)
        if allow_apply:
            if before['application_record'] is not None:
                raise ValueError('reuse project already has a pin')
            self.allowed = ('POST', profile_path(row))
        self.open_version(self.page, {'project_id': row['project_id'], 'name': row['project_name'],
                                      'organization_id': row['organization_id']},
                          {'drawing_id': row['drawing_id'], 'version_id': row['version_id']})
        tools = self.page.get_by_role('button', name='Solar flow tools', exact=True)
        region = self.page.get_by_role('region', name='Drawing roles', exact=True)
        if not region.is_visible() and tools.is_visible() and tools.get_attribute('aria-expanded') != 'true':
            tools.click(timeout=5000)
        region.wait_for(state='visible', timeout=12000)
        self.check_source()
        self.trace.append(f"Open {row['project_name']} through Projects. Select version {row['version_id']} and Solar flow tools.")
        return before, region

    def score(self, n, ok, observed, expected):
        self.check_source()
        if self.blocked_requests.get('scope'):
            raise ValueError('unexpected write blocked during observation')
        screenshot = self.ctx.out_dir / f'step-{n}.png'
        self.page.screenshot(path=str(screenshot), full_page=False, timeout=5000)
        self.steps[n] = Step(n, 'PASS' if ok else 'FAIL', str(self.evidence), observed, expected)
        write_json_atomic(self.evidence, {'source_sha': self.ctx.source_sha, 'window_id': self.packet['window_id'],
                                          'steps': [vars(step) for step in self.steps.values()]})
        if not ok:
            raise ProductFailure(f'step {n} differs from the oracle')

    def pick_copy(self, fixture):
        picker = self.page.get_by_role('region', name='Choose design copy', exact=True)
        if not picker.is_visible():
            return False
        wanted = ', '.join(f'{v:.2f}' for v in fixture['design_window'])
        rows = picker.get_by_role('row').filter(has=self.page.get_by_role('cell', name=wanted, exact=True))
        if rows.count() != 1:
            raise ValueError('copy window cannot be identified uniquely')
        rows.get_by_role('button').click(timeout=5000)
        self.trace.append(f"Select the copy whose bounds read {wanted}.")
        return True

    def confirm(self, row, n):
        self.current = n
        fixture = self.fixtures[row['fixture']]
        before, region = self.open(row)
        if before.get('profile') is not None or before['application_record'] is not None:
            raise ValueError('confirmation fixture is no longer fresh')
        label = region.locator('p').filter(has_text=re.compile('^Module first choice:')).locator('strong').all_text_contents()
        if len(label) != 2:
            if region.get_by_text('No module set was identified.', exact=True).is_visible():
                self.score(n, False, 'No module set was identified.', 'visible module first choice')
            raise ValueError('first-choice semantics unreadable')
        pair = [fixture['module_block'], fixture['module_layer']]
        form = self.page.get_by_role('form', name='Confirm drawing roles')
        radio = form.get_by_role('radio', name=re.compile('^' + re.escape(pair[0] + ' on ' + pair[1]) + ', '))
        evidence = {'first_choice': label, 'module': pair}
        if n == 1:
            form.wait_for(state='visible', timeout=10000)
            if label != pair or radio.count() != 1 or not radio.is_checked():
                self.score(n, False, evidence, {'first_choice_and_default': pair})
        else:
            sets = []
            while True:
                self.check_window()
                sets.extend(r.locator('td').all_text_contents() for r in region.locator('tbody tr').all())
                next_page = region.get_by_role('button', name='Next module sets', exact=True)
                if not next_page.is_visible() or not next_page.is_enabled():
                    break
                if len(sets) >= 10000:
                    raise ValueError('module-set pagination did not finish')
                next_page.click(timeout=4000)
            oracles = candidate_oracles(self.ctx.manifest, fixture)
            evidence['competing_sets'] = sets
            if (not region.get_by_text('Multiple module sets need review.', exact=True).is_visible()
                    or len({tuple(r[:2]) for r in sets if candidate_matches(r, oracles)}) < 2 or label not in [r[:2] for r in sets]):
                self.score(n, False, evidence, 'at least two located, counted alternatives and one proposal')
            next_choices = form.get_by_role('button', name='Next choices', exact=True)
            for _ in range(len(sets)):
                if radio.count() or not next_choices.is_visible() or not next_choices.is_enabled():
                    break
                self.check_window()
                next_choices.click(timeout=4000)
            radio.check(timeout=5000)
        key = ('POST', profile_path(row))
        self.allowed = key
        form.get_by_role('button', name='Confirm roles', exact=True).click(timeout=6000)
        self.trace.append(f"Confirm {pair[0]} on {pair[1]} once.")
        picked = False
        if 'design_window' in fixture:
            self.page.get_by_role('region', name='Choose design copy', exact=True).or_(
                self.page.get_by_role('region', name='Customer role profile', exact=True)).first.wait_for(timeout=12000)
            picked = self.pick_copy(fixture)
        self.page.get_by_role('region', name='Customer role profile', exact=True).wait_for(timeout=15000)
        result = self.responses.get(key)
        after = self.read(row)
        pin = after['application_record']
        if (not isinstance(result, dict) or result.get('ok') is not True or not isinstance(pin, dict)
                or result.get('input_version_id') != row['version_id'] or result.get('drawing_key') != row['drawing_id']):
            raise ValueError('acknowledged confirmation and persisted pin unavailable')
        evidence.update(profile_id=pin.get('profile_id'), version=pin.get('version'),
                        confirmed_requests=self.attempts[key], selection_count=result.get('selection', {}).get('count'))
        ok = (self.attempts[key] == 1 and same_pin(result.get('applied_profile'), pin)
              and pin['customer_key'] == row['organization_id'] and pin['project_key'] == row['project_id']
              and bool(pin['profile_id']) and type(pin['version']) is int and pin['version'] > 0
              and pin['roles'].get('module') == {'block': pair[0], 'layer': pair[1]})
        if n == 2:
            if not picked and result.get('selection', {}).get('design_window') != fixture['design_window']:
                raise ValueError('design-copy choice not established')
            ok = ok and exact_selection(result, fixture, self.counts[row['fixture']])
        self.score(n, ok, evidence, 'one acknowledged confirmation bound to the selected set and project')
        return pin

    def run(self):
        cases = self.packet['cases']
        first, competing, copy = (self.native[cases[k]] for k in ('first', 'competing', 'copy'))
        reuse = [self.native[k] for k in cases['reuse']]
        if (len(reuse) != 2 or len({r['fixture'] for r in [first, competing, copy, *reuse]}) != 5
                or any(r['organization_id'] != first['organization_id'] for r in reuse)
                or competing['organization_id'] != copy['organization_id']
                or competing['organization_id'] == first['organization_id']
                or any(r['project_id'] in (first['project_id'], competing['project_id']) for r in self.cross)):
            raise ValueError('case assignments differ from the frozen customer topology')
        pins = {}
        for row, n in [(first, 1), (competing, 2)]:
            pin = self.confirm(row, n)
            pins[row['organization_id']] = pin
            if n == 1:
                self.current = 3
                editor = self.page.get_by_role('region', name='Customer role profile', exact=True)
                block = editor.get_by_label('Module block', exact=True)
                layer = editor.get_by_label('Module layer', exact=True)
                observed = dict(customer=pin['customer_key'], version=pin['version'], profile=pin['profile_id'],
                                block=block.input_value(), layer=layer.input_value())
                self.score(3, bool(observed['profile']) and type(pin['version']) is int and pin['version'] > 0
                           and pin['customer_key'] == row['organization_id'] and block.is_editable() and layer.is_editable()
                           and observed['block'] == self.fixtures[row['fixture']]['module_block']
                           and observed['layer'] == self.fixtures[row['fixture']]['module_layer']
                           and editor.get_by_text(f"Profile version: {pin['version']}", exact=True).is_visible(),
                           observed, 'editable and versioned profile for the bound customer')
        self.current = 6
        cross_reads = []
        for row in self.cross:
            before, _ = self.open(row)
            if before['application_record'] is not None:
                raise ValueError('cross-copy project previously pinned')
            data = self.read(row)
            decision = data.get('compatibility', {}).get('decision')
            if decision not in ('apply', 'propose_fresh'):
                raise ValueError('cross-copy decision unavailable')
            foreign = next(p['profile_id'] for org,p in pins.items() if org != row['organization_id'])
            applied = data['application_record']
            form = self.page.get_by_role('form', name='Confirm drawing roles')
            if decision == 'propose_fresh':
                form.wait_for(state='visible', timeout=10000)
            fresh_ui = form.is_visible()
            cross_reads.append(dict(decision=decision, fresh_ui=fresh_ui, foreign_profile=foreign,
                                    applied=applied and applied.get('profile_id')))
            if decision != 'propose_fresh' or not fresh_ui or (applied and applied.get('profile_id') == foreign):
                self.score(6, False, cross_reads, 'fresh proposal and no foreign profile in either direction')
        self.score(6, True, cross_reads, 'fresh proposal and no foreign profile in either direction')
        self.saved_reuse = {}
        for n, group in [(4, reuse), (5, [copy])]:
            self.current = n
            seen = []
            for row in group:
                fixture = self.fixtures[row['fixture']]
                self.open(row, allow_apply=True)
                if n == 5:
                    self.pick_copy(fixture)
                self.page.wait_for_load_state('networkidle', timeout=12000)
                data = self.read(row)
                key = ('POST', profile_path(row))
                pin = pins[row['organization_id']]
                actual = data['application_record']
                seen.append(dict(fixture=row['fixture'], pinned=actual and actual.get('profile_id'),
                                 count=(self.responses.get(key) or {}).get('selection', {}).get('count')))
                if actual is None:
                    form = self.page.get_by_role('form', name='Confirm drawing roles')
                    if not form.is_visible():
                        raise ValueError('profile application has not settled')
                    self.page.wait_for_load_state('networkidle', timeout=8000)
                    if self.read(row)['application_record'] is not None or not form.is_visible():
                        raise ValueError('profile application changed during readback')
                    self.score(n, False, seen, 'customer profile applied without role edits')
                self.saved_reuse[row['project_id']] = actual
                ok = (actual['profile_id'] == pin['profile_id'] and actual['version'] == pin['version']
                      and actual['customer_key'] == row['organization_id']
                      and exact_selection(self.responses.get(key), fixture, self.counts[row['fixture']]))
                if not ok:
                    self.score(n, False, seen, 'matching pinned customer profile, selected copy and oracle count')
            self.score(n, True, seen, 'matching pinned customer profile and oracle count without role edits')
        self.current = 7
        self.open(first)
        old = pins[first['organization_id']]
        editor = self.page.get_by_role('region', name='Customer role profile', exact=True)
        edit = self.packet['edit']
        role, layer = edit['role'], edit['layer']
        if role not in ('roof', 'obstruction') or not isinstance(layer, str) or not layer.strip():
            raise ValueError('expected a bound valid role-layer edit for the disposable profile')
        field = editor.get_by_label(role.title() + ' layer', exact=True)
        if not field.is_visible():
            editor.get_by_role('button', name='Add ' + role + ' role', exact=True).click(timeout=5000)
        if field.input_value() == layer:
            raise ValueError('planned edit would make no change')
        field.fill(layer)
        key = ('PUT', profile_path(first))
        self.allowed = key
        editor.get_by_role('button', name='Save profile', exact=True).click(timeout=6000)
        self.trace.append(f"Save the {role} layer as {layer} once. Reopen the original project and compare its pin.")
        self.page.wait_for_load_state('networkidle', timeout=10000)
        if key not in self.responses:
            raise ValueError('edit acknowledgement missing')
        self.open(first)
        after = self.read(first)
        latest = after.get('profile')
        if not isinstance(latest, dict):
            raise ValueError('editable profile unavailable after reopen')
        expected_roles = {**old['roles'], role: {**old['roles'].get(role, {}), 'layer': layer}}
        ok = (self.attempts[key] == 1 and latest.get('version') == old['version'] + 1 and latest.get('roles') == expected_roles
              and latest.get('profile_id') == old['profile_id'] and same_pin(old, after['application_record']))
        for row in reuse:
            other = self.read(row)['application_record']
            ok = ok and same_pin(self.saved_reuse[row['project_id']], other)
        self.score(7, ok, {'old': old, 'new': latest, 'reopened': after['application_record']},
                   'one new editable version and retained project pins')

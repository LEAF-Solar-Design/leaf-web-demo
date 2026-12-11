"""Score drawing role discovery and customer profile reuse in a zero-upload staging window."""

import csv
import json
from pathlib import Path
import re
from datetime import datetime, timezone

from xbench_core import Step, read_health, write_json_atomic


LIMITS = ("Requires an OPEN zero-upload grade binding for five projects and seven pre-imported drawings. "
          "Unavailable evidence is UNREADABLE. Stop after the first product failure or loss of admission.")


def independent_counts(manifest):
    """Recount pinned discovery inputs, never the product's extracted output."""
    fixtures = {f['id']: f for f in manifest['fixtures']}
    result = {}
    for fixture in fixtures.values():
        if fixture.get('role') != 'drawing':
            continue
        oracle = fixture.get('count_oracle') or fixture.get('window_oracle')
        if not isinstance(oracle, dict):
            raise ValueError('independent count oracle missing')
        source = (fixtures[oracle['fixture_id']]['path'] if 'fixture_id' in oracle
                  else oracle['path'])
        if source not in {f['path'] for f in fixtures.values() if f.get('role') == 'oracle'}:
            raise ValueError('count oracle is not pinned as a fixture')
        window = fixture.get('design_window')
        count = 0
        with Path(source).open(newline='', encoding='utf-8-sig') as stream:
            for row in csv.reader(stream):
                if len(row) < 6 or row[0] != 'A':
                    continue
                if (row[1], row[3]) != (fixture['module_block'], fixture['module_layer']):
                    continue
                if window is not None:
                    x, y = float(row[4]), float(row[5])
                    if not (window[0] <= x <= window[2] and window[1] <= y <= window[3]):
                        continue
                count += 1
        if count != fixture['modules'] or count != oracle['expected_count']:
            raise ValueError('independent oracle count differs from frozen count')
        result[fixture['id']] = count
    if len(result) < 5:
        raise ValueError('five drawing oracles required')
    return result


def first_choice_step(text, fixture, *, selected, source_matches, settled=False, evidence):
    expected = {'module_block': fixture['module_block'], 'module_layer': fixture['module_layer']}
    if not selected or not source_matches or not settled:
        return Step(1, 'UNREADABLE', evidence, 'drawing selection or source not established', expected)
    missing = [key for key, value in expected.items() if value.casefold() not in text.casefold()]
    if missing:
        return Step(1, 'FAIL', evidence,
                    {'blocker': 'ROLE_PROPOSAL_NOT_VISIBLE', 'missing_first_choice_names': missing}, expected)
    return Step(1, 'UNREADABLE', evidence,
                'Names are visible; first-choice semantics and confirmation still need grading', expected)


def open_version(page, project, version):
    page.reload()
    page.get_by_role('button', name=re.compile('^Projects: change project')).click(timeout=30000)
    page.get_by_role('menuitem', name=re.compile(re.escape(project['name']))).first.click(timeout=30000)

    def profile(value, *, show_project):
        page.get_by_role('combobox', name='Workspace profile', exact=True).select_option(value)
        page.wait_for_timeout(1000)
        if not page.locator('.environment-chooser[aria-hidden="true"]').count():
            page.get_by_role('button', name='Open project or material', exact=True).click(timeout=15000)
        sidebar = page.get_by_role('region', name='Project sidebar', exact=True)
        if show_project and not sidebar.is_visible():
            page.get_by_role('button', name='Project', exact=True).click(timeout=15000)
        if not show_project and sidebar.is_visible():
            page.get_by_role('button', name='Close Project', exact=True).click(timeout=15000)

    profile('browser', show_project=True)
    page.locator('[data-action="version"][data-id="' + version['version_id'] + '"]').click(timeout=30000)
    with page.expect_response(lambda r: version['version_id'] in r.url and '/context?' in r.url,
                              timeout=60000) as response:
        page.get_by_role('button', name=re.compile(re.escape(version['version_id']))).click(timeout=30000)
    if response.value.status != 200:
        raise ValueError('selected version context unavailable')
    body = response.value.json()
    binding = body.get('context', {})
    if body.get('degraded_mode') is not False or any(binding.get(key) != value for key, value in (
            ('project_id', project['project_id']), ('drawing_id', version['drawing_id']),
            ('input_version_id', version['version_id']))):
        raise ValueError('selected version context mismatch')
    if project.get('organization_id') and binding.get('organization_id') != project['organization_id']:
        raise ValueError('selected version belongs to another organization')
    profile('solar', show_project=False)
    page.get_by_text('Select a valid project drawing version to use Solar.', exact=True).wait_for(
        state='hidden', timeout=30000)


def settled_text(page):
    """An unsettled or unreadable surface cannot establish a product failure."""
    previous = None
    for _ in range(5):
        page.wait_for_load_state('networkidle', timeout=30000)
        text = page.locator('body').inner_text()
        if text == previous:
            return text
        previous = text
        page.wait_for_timeout(1000)
    raise ValueError('workspace text did not settle')


def run(ctx):
    import xbench_session
    from x07_resume_bindings import validate_bindings
    from x07_window_walk import ProductFailure, Walk

    ctx.out_dir.mkdir(parents=True, exist_ok=True)
    evidence = ctx.out_dir / 'window-observations.json'
    steps = {n: Step(n, 'UNREADABLE', str(evidence), 'not reached') for n in range(1, 8)}
    observation = {'source_sha': ctx.source_sha, 'browser': 'not opened'}
    walk = None
    try:
        options = getattr(ctx, 'options', {})
        if set(options) != {'window_binding'}:
            raise ValueError('X07 requires one private --opt window_binding=<file>')
        if ctx.base.rstrip('/') != xbench_session.STAGING_ORIGIN:
            raise ValueError('X07 grade requires staging')
        source = Path(options['window_binding'])
        packet = json.loads(source.read_text(encoding='utf-8-sig'))
        validate_bindings(packet, ctx.manifest['fixtures'], ctx.source_sha, datetime.now(timezone.utc))
        if packet.get('manifest_sha256') != ctx.manifest['manifest_sha256']:
            raise ValueError('window receipt does not bind the verified manifest')
        counts = independent_counts(ctx.manifest)
        observation['window_id'] = packet['window_id']
        with xbench_session.signed_in(Path(__file__).resolve().parents[3], ctx.source_sha,
                                      origin=ctx.base) as (page, _):
            observation['browser'] = 'opened'
            walk = Walk(ctx, source, open_version, counts, page, packet)
            page.context.route('**/*', walk.guard)
            page.on('response', walk.response)
            walk.run()
    except ProductFailure:
        observation['stopped'] = 'observed product mismatch'
    except Exception as exc:
        observation['error_type'] = type(exc).__name__
        if walk is not None and len(walk.steps) == 7 and all(s.verdict == 'PASS' for s in walk.steps.values()):
            walk.steps[7] = Step(7, 'UNREADABLE', str(evidence), 'session cleanup unavailable')
        # Do not record session exceptions containing credential-bearing URLs or headers.
        if type(exc) is ValueError and str(exc) in (
                'X07 requires one private --opt window_binding=<file>',
                'deployment drift', 'grade binding or window changed',
                'outside the admitted grading interval'):
            observation['reason'] = str(exc)
    finally:
        if walk is not None:
            observation['blocked_requests'] = dict(walk.blocked_requests)
            if walk.trace:
                recipe = [f"# X07 staging walk at {ctx.source_sha}", '',
                          "Use a fresh, admitted slot and disposable setup with equivalent starting state.", '']
                recipe.extend(f"{i}. {line}" for i, line in enumerate(walk.trace, 1))
                (ctx.out_dir / 'replay.md').write_text('\n'.join(recipe) + '\n', encoding='utf-8')
            steps.update(walk.steps)
            if walk.current not in walk.steps:
                steps[walk.current] = Step(walk.current, 'UNREADABLE', str(evidence),
                                           observation.get('reason', 'bound operation or readback unavailable'))
        if observation['browser'] == 'opened':
            observation['browser'] = 'session context exited'
        observation['steps'] = [vars(steps[n]) for n in range(1, 8)]
        write_json_atomic(evidence, observation)
    return list(steps.values())

"""Validate a window owner's X07 grade receipt without contacting staging."""
from datetime import datetime, timedelta
import re
from uuid import UUID


def _uuid(value):
    if not isinstance(value, str) or str(UUID(value)) != value:
        raise ValueError('expected a canonical UUID')
    return value


def _instant(value):
    if not isinstance(value, str):
        raise ValueError('window timestamp missing')
    result = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if result.utcoffset() is None:
        raise ValueError('window timestamp needs a timezone')
    return result


def validate_bindings(packet, fixtures, source_sha, now):
    """Check private setup provenance against the verified manifest and OPEN grade slot.

    The caller supplies the trusted notice, current staging SHA and clock, and
    must verify each live project/version before using its UI. This check alone
    does not authenticate an operator notice or prove any product behavior.
    """
    if not isinstance(packet, dict) or packet.get('state') != 'OPEN' or packet.get('scope') != 'zero-upload-grade':
        raise ValueError('expected an OPEN zero-upload grading window')
    if not isinstance(packet.get('window_id'), str) or not packet['window_id'].strip():
        raise ValueError('window identity missing')
    if not re.fullmatch('[0-9a-f]{40}', source_sha) or packet.get('source_sha') != source_sha:
        raise ValueError('staging source differs from grant')
    opened = _instant(packet.get('opens_at'))
    cutoff = _instant(packet.get('cutoff'))
    if not opened <= now < cutoff - timedelta(minutes=3) or cutoff - opened > timedelta(minutes=20):
        raise ValueError('outside the admitted grading interval')

    drawings = {f['id']: f for f in fixtures if f.get('role') == 'drawing'}
    rows = packet.get('inputs')
    if len(drawings) != 5 or not isinstance(rows, list) or len(rows) != 7:
        raise ValueError('five source drawings and seven imports required')
    native = {}
    opposite = []
    groups = {}
    drawing_ids = set()
    version_ids = set()
    projects = {}
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError('invalid import binding')
        fixture = drawings.get(row.get('fixture'))
        if not fixture or row.get('sha256') != fixture['sha256']:
            raise ValueError('fixture hash differs from verified manifest')
        org, project, drawing, version = (_uuid(row.get(key)) for key in
                                         ('organization_id', 'project_id', 'drawing_id', 'version_id'))
        name = row.get('project_name')
        if not isinstance(name, str) or not name.strip() or projects.setdefault(project, (org, name)) != (org, name):
            raise ValueError('project name or organization differs across imports')
        if drawing in drawing_ids or version in version_ids:
            raise ValueError('reused drawing or version identity')
        drawing_ids.add(drawing)
        version_ids.add(version)
        group = fixture['customer']
        if row.get('kind') == 'ordinary':
            if fixture['id'] in native or groups.setdefault(group, org) != org:
                raise ValueError('duplicate source or inconsistent customer workspace')
            native[fixture['id']] = project
        elif row.get('kind') == 'opposite-customer':
            opposite.append((group, org))
        else:
            raise ValueError('unknown import kind')
    if set(native) != set(drawings) or len(set(native.values())) != 5 or len(projects) != 5:
        raise ValueError('each source needs its own project and both cross copies must use those projects')
    if len(groups) != 2 or len(set(groups.values())) != 2:
        raise ValueError('two independent customer workspaces required')
    if len(opposite) != 2 or {group for group, _ in opposite} != set(groups):
        raise ValueError('one opposite import per source customer required')
    if any(org == groups[group] for group, org in opposite):
        raise ValueError('cross copy belongs to the original customer')
    return rows

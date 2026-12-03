"""Pure selection of confirmed module INSERT origins in drawing XY units.

Bounds are inclusive on all four edges, with no implicit tolerance. A zero-area
window is valid. Block/layer names match case-insensitively, like CAD symbols.
Each matching INSERT record counts once; block extents, rotation, scale and Z
do not affect origin membership. Invalid matching coordinates refuse the count.
Repeated nonempty handles among matching records refuse the operation (CAD
handles compare case-insensitively). Coincident distinct or unidentified records
remain separate INSERTs; coordinates alone never establish duplicate identity.
"""
from collections import Counter
import math
import re
import sys
import unicodedata

from solar_drawing_roles import discover_roles


MAX_ROOF_CANDIDATES = 64
MAX_OUTLINE_VERTICES = 128
MAX_OUTLINE_EXTENT = math.sqrt(sys.float_info.max) / 4


class SelectionError(ValueError):
    pass


def _finite(value):
    try:
        return type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        return False  # unsafe conversion of an unbounded integer to CAD double


def _orientation(a, b, c):
    return (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])


def _between(a, b, point):
    return all(min(start, end) <= pos <= max(start, end)
               for start, end, pos in zip(a, b, point))


def _edges_intersect(a, b, c, d):
    ac, ad = _orientation(a, b, c), _orientation(a, b, d)
    ca, cb = _orientation(c, d, a), _orientation(c, d, b)
    if (ac < 0 < ad or ad < 0 < ac) and (ca < 0 < cb or cb < 0 < ca):
        return True
    return ((ac == 0 and _between(a, b, c)) or (ad == 0 and _between(a, b, d))
            or (ca == 0 and _between(c, d, a)) or (cb == 0 and _between(c, d, b)))


def _roof_outline_bounds(row):
    points = row.get('pts')
    bulges = row.get('bulges', [])
    if (row.get('space') == 'paper' or row.get('layout', 'Model') not in ('Model', '')
            or row.get('closed') is not True or row.get('thickness', 0) != 0
            or not isinstance(bulges, (list, tuple)) or len(bulges) > MAX_OUTLINE_VERTICES + 1 or any(bulges)
            or not isinstance(points, (list, tuple))
            or not 3 <= len(points) <= MAX_OUTLINE_VERTICES + 1
            or any(not isinstance(point, (list, tuple)) or len(point) not in (2, 3)
                   or not all(_finite(value) for value in point) for point in points)
            or len({point[2] if len(point) == 3 else 0 for point in points}) != 1):
        raise SelectionError('outline must be a closed straight-edge model-space polyline parallel to XY')

    vertices = [tuple(point[:2]) for point in points]
    if vertices[0] == vertices[-1]:
        vertices.pop()
    count = len(vertices)
    if not 3 <= count <= MAX_OUTLINE_VERTICES or len(set(vertices)) != count:
        raise SelectionError('outline must have distinct vertices')
    xs, ys = zip(*vertices)
    xmin, xmax, ymin, ymax = min(xs), max(xs), min(ys), max(ys)
    if max(xmax - xmin, ymax - ymin) > MAX_OUTLINE_EXTENT:
        raise SelectionError('outline extent is too large')
    edges = list(zip(vertices, vertices[1:] + vertices[:1]))
    for i, (a, b) in enumerate(edges):
        previous = vertices[i - 1]
        if _orientation(previous, a, b) == 0 and (
                _between(previous, a, b) or _between(a, b, previous)):
            raise SelectionError('outline doubles back')
        stop = count - 1 if i == 0 else count
        if any(_edges_intersect(a, b, c, d) for c, d in edges[i + 2:stop]):
            raise SelectionError('outline intersects itself')

    return [xmin, ymin, xmax, ymax]


def _cad_label(value):
    return unicodedata.normalize('NFC', value).casefold()


def _handle(row):
    value = row.get('handle')
    if isinstance(value, str) and re.fullmatch(r'[0-9A-Fa-f]{1,32}', value):
        return value.upper()
    return None


def roof_inheritance_candidates(intake, roof):
    """Preview unambiguous model-space alternatives for an absent saved roof."""
    if not roof:
        return []

    polylines = [row for row in intake.get('polylines', []) if isinstance(row.get('layer'), str)]
    inserts = [row for row in intake.get('inserts', [])
               if isinstance(row.get('layer'), str) and isinstance(row.get('name'), str)]
    entities = polylines + inserts
    saved_layer = _cad_label(roof['layer'])
    saved_block = roof.get('block')
    layers = Counter(_cad_label(row['layer']) for row in entities)
    pairs = Counter((_cad_label(row['name']), _cad_label(row['layer'])) for row in inserts)
    if (pairs[_cad_label(saved_block), saved_layer] if saved_block else layers[saved_layer]):
        return []

    handles = Counter(_handle(row) for row in entities)
    candidates = []
    attempts = 0
    for row in polylines:
        handle, layer = _handle(row), row['layer']
        if not handle or handles[handle] != 1 or not layer.strip() or len(layer) > 512:
            continue
        if layers[_cad_label(layer)] != 1:
            continue
        if attempts == MAX_ROOF_CANDIDATES:
            break
        attempts += 1
        try:
            bounds = _roof_outline_bounds(row)
        except SelectionError:
            continue
        candidates.append({'handle': handle, 'role': {'layer': layer},
                           'kind': 'outline', 'bounds': bounds})

    if len(candidates) == MAX_ROOF_CANDIDATES or not inserts:
        return candidates
    roof_pairs = {(row['block'], row['layer']) for row in discover_roles(intake)['roof']}
    for row in inserts:
        handle, block, layer = _handle(row), row['name'], row['layer']
        if ((block, layer) in roof_pairs and handle and handles[handle] == 1
                and pairs[_cad_label(block), _cad_label(layer)] == 1
                and layer.strip() and len(layer) <= 512
                and block.strip() and len(block) <= 512 and not block.startswith('*')
                and row.get('space') != 'paper' and row.get('layout', 'Model') in ('Model', '')
                and _finite(row.get('x')) and _finite(row.get('y'))):
            x, y = row['x'], row['y']
            candidates.append({'handle': handle, 'role': {'block': block, 'layer': layer},
                               'kind': 'insert', 'bounds': [x, y, x, y]})
            if len(candidates) == MAX_ROOF_CANDIDATES:
                break
    return candidates


def select_modules(intake, *, block, layer, window):
    if not all(isinstance(value, str) and value and len(value) <= 1024
               for value in (block, layer)):
        raise SelectionError('confirmed block and layer are required')
    if (not isinstance(window, (list, tuple)) or len(window) != 4
            or not all(_finite(value) for value in window)):
        raise SelectionError('window must have four finite coordinates')
    xmin, ymin, xmax, ymax = window
    if xmin > xmax or ymin > ymax:
        raise SelectionError('window bounds are reversed')
    if not isinstance(intake, dict) or not isinstance(intake.get('inserts'), list):
        raise SelectionError('intake must contain an INSERT list')
    indices, handles, seen = [], [], set()
    for index, row in enumerate(intake['inserts']):
        if not isinstance(row, dict):
            raise SelectionError('INSERT record must be an object')
        if not all(isinstance(row.get(key), str) for key in ('name', 'layer')):
            raise SelectionError('INSERT names must be strings')
        if row['name'].casefold() != block.casefold() or row['layer'].casefold() != layer.casefold():
            continue
        handle = row.get('handle')
        if isinstance(handle, str) and handle:
            identity = handle.casefold()
            if identity in seen:
                raise SelectionError('duplicate matching INSERT handle')
            seen.add(identity)
        x, y = row.get('x'), row.get('y')
        if not _finite(x) or not _finite(y):
            raise SelectionError('matching INSERT origin is not finite')
        if xmin <= x <= xmax and ymin <= y <= ymax:
            indices.append(index)
            if isinstance(row.get('handle'), str):
                handles.append(row['handle'])
    return {'block': block, 'layer': layer, 'design_window': list(window),
            'boundary': 'inclusive_insert_origin', 'count': len(indices),
            'insert_indices': indices, 'handles': handles}

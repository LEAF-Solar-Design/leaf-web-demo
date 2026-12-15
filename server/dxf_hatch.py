"""Bounded HATCH decoding. A failed boundary invalidates the entire fill.

Loops remain arrays of XY points for Studio Lite. Curves are sampled at
most five degree intervals, or eight samples per nonempty spline knot span.
Pattern angles are degrees; gradient angles are radians, as in DXF.

Wire row: handle/layer/pattern strings, solid/associative booleans, scale/angle
numbers, style (DXF 75: normal=0, outer=1, ignore=2), pattern_type (DXF 76),
loops [[[x, y], ...], ...], parallel loop_flags integers, and pattern_lines
[{angle, base: [x, y], offset: [x, y], dashes: [number, ...]}, ...].
Optional: elev (DXF 30), double (DXF 77), and gradient containing enabled,
reserved, angle, shift, single_color, tint, colors [{position, rgb, aci?}],
and name. RGB is a packed 24-bit integer. Pattern lines retain source values;
scale/angle are not applied a second time. Loops retain source ordering.
Source handles, seed points and spline fit/tangent data are validated but not
stored. Curves are sampled, not retained as exact editable edge definitions.
"""
import bisect
import math

MAX_POINTS = 10_000
MAX_RECORD = 100_000
MAX_LOOPS = 256
MAX_ITEMS = 4096
MAX_VALUE = 1e12


def _number(value):
    value = float(value)
    if not math.isfinite(value) or abs(value) > MAX_VALUE:
        raise ValueError("HATCH numeric bound")
    return value


class _Reader:
    def __init__(self, pairs):
        self.pairs = pairs
        self.i = 0
        self.points = 0

    def code(self, offset=0):
        i = self.i + offset
        return self.pairs[i][0] if i < len(self.pairs) else None

    def take(self, code):
        if self.code() != code:
            raise ValueError("Truncated or malformed HATCH")
        value = self.pairs[self.i][1]
        self.i += 1
        return value

    def number(self, code):
        return _number(self.take(code))

    def integer(self, code, low=0, high=MAX_ITEMS):
        value = int(self.take(code))
        if not low <= value <= high:
            raise ValueError("HATCH count or flag bound")
        return value

    def point(self, code=10):
        return [self.number(code), self.number(code + 10)]

    def charge(self, points):
        self.points += len(points)
        if self.points > MAX_POINTS:
            raise ValueError("HATCH point budget")
        for point in points:
            for value in point:
                _number(value)
        return points


def _near(a, b):
    # Absolute drawing-unit tolerance, not a tolerance proportional to origin.
    return math.dist(a, b) <= 1e-7


def _curve(center, major, ratio, start, sweep):
    steps = max(2, math.ceil(abs(sweep) / (math.pi / 36)))
    return [[center[0] + major[0] * math.cos(t) - major[1] * ratio * math.sin(t),
             center[1] + major[1] * math.cos(t) + major[0] * ratio * math.sin(t)]
            for t in (start + sweep * i / steps for i in range(steps + 1))]


def _bulge(a, b, bulge):
    if not bulge:
        return [a, b]
    dx, dy = b[0] - a[0], b[1] - a[1]
    if _near(a, b):
        raise ValueError("Degenerate HATCH bulge")
    offset = (1 / bulge - bulge) / 4
    center = [(a[0] + b[0]) / 2 - dy * offset,
              (a[1] + b[1]) / 2 + dx * offset]
    points = _curve(center, [a[0] - center[0], a[1] - center[1]],
                    1, 0, 4 * math.atan(bulge))
    points[0], points[-1] = a, b
    return points


def _spline(r):
    degree = r.integer(94, 1, 10)
    rational = r.integer(73, 0, 1)
    r.integer(74, 0, 1)  # Periodicity is encoded by the supplied control net.
    nk = r.integer(95, 1, 267)
    nc = r.integer(96, degree + 1, 256)
    if nk != nc + degree + 1:
        raise ValueError("HATCH spline knot count")
    knots = [r.number(40) for _ in range(nk)]
    controls, weights = [], []
    for _ in range(nc):
        controls.append(r.point())
        if r.code() == 42:
            weights.append(r.number(42))
    while r.code() == 42 and len(weights) < nc:
        weights.append(r.number(42))
    if ((rational and len(weights) != nc) or (weights and len(weights) != nc)
            or any(w <= 0 for w in weights)
            or any(a > b for a, b in zip(knots, knots[1:]))
            or knots[degree] >= knots[nc]):
        raise ValueError("Invalid HATCH spline")
    # Internal discontinuities cannot be bridged by a polygon segment.
    for k in range(degree + 1, nc):
        if knots[degree] < knots[k] < knots[nc] and knots[k] == knots[k - degree]:
            raise ValueError("Discontinuous HATCH spline")
    weights = weights or [1.] * nc

    def evaluate(u):
        # Local rational De Boor handles unclamped ends as well as clamped nets.
        span = min(nc - 1, max(degree, bisect.bisect_right(knots, u) - 1))
        work = [[controls[j][0] * weights[j], controls[j][1] * weights[j], weights[j]]
                for j in range(span - degree, span + 1)]
        for level in range(1, degree + 1):
            for j in range(degree, level - 1, -1):
                k = span - degree + j
                den = knots[k + degree - level + 1] - knots[k]
                alpha = (u - knots[k]) / den if den else 0.
                work[j] = [(1 - alpha) * a + alpha * b for a, b in zip(work[j - 1], work[j])]
        x, y, w = work[degree]
        if w <= 0:
            raise ValueError("Invalid HATCH spline weight")
        return [x / w, y / w]

    points = []
    for k in range(degree, nc):
        if knots[k + 1] > knots[k]:
            points.extend(evaluate(knots[k] + (knots[k + 1] - knots[k]) * j / 8)
                          for j in range(8))
    points.append(evaluate(knots[nc]))
    # Older DXF versions omit fit data. Group 97 also introduces source handles.
    if r.code() == 97 and r.code(1) in (11, 12, 13, 72, 97):
        count = r.integer(97)
        for _ in range(count):
            r.point(11)
    for code in (12, 13):
        if r.code() == code:
            r.point(code)
    return points


def _edge(r):
    kind = r.integer(72, 1, 4)
    if kind == 1:
        return [r.point(), r.point(11)]
    if kind == 4:
        return _spline(r)
    center = r.point()
    if kind == 2:
        radius = r.number(40)
        if radius <= 0:
            raise ValueError("Invalid HATCH radius")
        major, ratio = [radius, 0.], 1.
    else:
        major, ratio = r.point(11), r.number(40)
        if math.hypot(*major) <= 0 or not 0 < ratio <= 1:
            raise ValueError("Invalid HATCH ellipse")
    start, end = r.number(50), r.number(51)
    ccw = r.integer(73, 0, 1)
    # HATCH clockwise angles use the clockwise coordinate convention.
    if not ccw:
        start, end = -start, -end
    full = (end - start) % 360 == 0
    start, end = math.radians(start % 360), math.radians(end % 360)
    if kind == 3:
        # DXF ellipse edge angles are geometric angles, not ellipse parameters.
        start = math.atan2(math.sin(start) / ratio, math.cos(start))
        end = math.atan2(math.sin(end) / ratio, math.cos(end))
    span = math.tau if full else ((end - start) if ccw else (start - end)) % math.tau
    return _curve(center, major, ratio, start, span if ccw else -span)


def _loop(r, flags):
    if flags & 2:
        has_bulge = r.integer(72, 0, 1)
        closed = r.integer(73, 0, 1)
        count = r.integer(93, 2)
        vertices, bulges = [], []
        for _ in range(count):
            vertices.append(r.point())
            bulges.append(r.number(42) if r.code() == 42 else 0.)
        if not has_bulge and any(bulges):
            raise ValueError("Undeclared HATCH bulge")
        if not closed and (not _near(vertices[0], vertices[-1]) or bulges[-1]):
            raise ValueError("Open HATCH boundary")
        points = []
        for i in range(count if closed else count - 1):
            segment = r.charge(_bulge(vertices[i], vertices[(i + 1) % count], bulges[i]))
            points.extend(segment[:-1])
    else:
        count = r.integer(93, 1)
        points = []
        for _ in range(count):
            edge = r.charge(_edge(r))
            if points and not _near(points[-1], edge[0]):
                raise ValueError("Disconnected HATCH edges")
            points.extend(edge if not points else edge[1:])
        if not _near(points[0], points[-1]):
            raise ValueError("Open HATCH edge boundary")
        points.pop()
    if len(points) < 3 or len(set(map(tuple, points))) < 3:
        raise ValueError("Degenerate HATCH loop")
    # Source handles are structural, never read as entity ownership.
    for _ in range(r.integer(97)):
        r.take(330)
    return points


def _gradient(r):
    gradient = {"enabled": bool(r.integer(450, 0, 1))}
    gradient["reserved"] = r.integer(451)
    gradient["angle"] = r.number(460)
    gradient["shift"] = r.number(461)
    gradient["single_color"] = bool(r.integer(452, 0, 1))
    gradient["tint"] = r.number(462)
    colors = []
    for _ in range(r.integer(453, 0, 2)):
        color = {"position": r.number(463)}
        if r.code() == 63:
            color["aci"] = r.integer(63, 0, 256)
        color["rgb"] = r.integer(421, 0, 0xFFFFFF)
        colors.append(color)
    gradient["colors"] = colors
    gradient["name"] = r.take(470)
    if len(gradient["name"]) > 255:
        raise ValueError("HATCH gradient name bound")
    return gradient


def parse_hatch(record):
    """Return a complete renderable row or None, never a subset of its loops."""
    try:
        if len(record) > MAX_RECORD:
            return None
        boundary = next(i for i, (code, _) in enumerate(record) if code == 91)
        header = dict(record[:boundary])
        # Do not project tilted OCS boundaries into a misleading XY fill.
        normal = [_number(header.get(c, default)) for c, default in ((210, 0), (220, 0), (230, 1))]
        if (normal[0] or normal[1] or normal[2] <= 0
                or any(_number(header.get(c, 0)) != 0 for c in (10, 20))):
            return None
        row = {"handle": header.get(5, ""), "layer": header.get(8) or "0",
               "pattern": header.get(2, "SOLID"), "solid": bool(int(header.get(70, 1))),
               "associative": bool(int(header.get(71, 0)))}
        if (any(len(row[k]) > 255 for k in ("handle", "layer", "pattern"))
                or int(header.get(70, 1)) not in (0, 1) or int(header.get(71, 0)) not in (0, 1)):
            return None
        if 30 in header:
            row["elev"] = _number(header[30])
        r = _Reader(record)
        r.i = boundary
        count = r.integer(91, 1, MAX_LOOPS)
        row["loops"], row["loop_flags"] = [], []
        for _ in range(count):
            flags = r.integer(92, 0, 31)
            row["loops"].append(_loop(r, flags))
            row["loop_flags"].append(flags)
        row["style"] = r.integer(75, 0, 2)
        row["pattern_type"] = r.integer(76, 0, 2)
        row.update(scale=1., angle=0., pattern_lines=[])
        if r.code() == 52:
            row["angle"] = r.number(52)
            row["scale"] = r.number(41)
            if row["scale"] <= 0:
                return None
            row["double"] = bool(r.integer(77, 0, 1))
        if r.code() == 78:
            for _ in range(r.integer(78, 0, 256)):
                line = {"angle": r.number(53), "base": [r.number(43), r.number(44)],
                        "offset": [r.number(45), r.number(46)]}
                # Pattern vectors use consecutive codes, unlike coordinate pairs.
                row["pattern_lines"].append(line)
                line["dashes"] = [r.number(49) for _ in range(r.integer(79, 0, 256))]
        if r.code() == 47:
            r.number(47)
        for _ in range(r.integer(98)):
            r.point()
        if r.code() == 450:
            row["gradient"] = _gradient(r)
        # Ignore only application data after all structural fields were consumed.
        if r.code() is not None and r.code() < 1000:
            return None
        return row
    except (ValueError, OverflowError, StopIteration, IndexError, TypeError):
        return None

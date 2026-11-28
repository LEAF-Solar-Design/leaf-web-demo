"""Geometry embedded in the offline closed-aisle tray author."""

CLOSED_AISLE_BODY = r"""

def translate(point, vector, scale):
    return point[0] + scale*vector[0], point[1] + scale*vector[1]


def normal(vector):
    return -vector[1], vector[0]


def radius_point(center, angle, radius):
    return translate(center, (math.cos(angle), math.sin(angle)), radius)


def offset_intersection(a, b, c, d):
    u, v = difference(b, a), difference(d, c)
    det = cross(u, v)
    if det:
        delta = difference(c, a)
        t, s = cross(delta, v)/det, cross(delta, u)/det
        if 0 <= t <= 1 and 0 <= s <= 1:
            return at(a, u, t)
    return None


def offset_circle_intersections(a, b, center, radius, eps):
    direction = difference(b, a)
    length = math.hypot(*direction)
    unit = (direction[0]/length, direction[1]/length)
    delta = difference(center, a)
    along, across = dot(delta, unit), abs(cross(delta, unit))
    if across > radius + eps:
        return []
    reach = math.sqrt(radius**2 - across**2) if across < radius - eps else 0
    return [translate(a, unit, t) for t in (along-reach, along+reach)
            if -eps <= t <= length+eps]


def tangent_normals(a, b, span, eps):
    delta = difference(b, a)
    distance = math.hypot(*delta)
    if distance == 0 or distance < abs(span) - eps:
        return []
    unit = (delta[0]/distance, delta[1]/distance)
    ratio = max(-1, min(1, span/distance))
    side = math.sqrt(max(0, 1 - ratio**2))
    return [translate((ratio*unit[0], ratio*unit[1]), normal(unit), sign*side)
            for sign in (-1, 1)]


def closed_aisle_route(start, end, aisles, boundary, arrays, radius):
    keepout_edges = [edge for _, ring in arrays for edge in ring]
    for endpoint in (start, end):
        if (not any(location(endpoint, ring) >= 0 for _, ring in aisles)
                or any(location(endpoint, ring) >= 0 for _, ring in arrays)
                or any(point_segment_distance_squared(endpoint, a, b) < radius**2
                       for a, b in boundary + keepout_edges)):
            return None

    # Work in route-local coordinates. Bound the absolute tolerance relative to
    # the swept width, and leave poorly resolved geometry to the caller.
    origin = start
    def local(point):
        return tuple(float(value) for value in difference(point, origin))

    def local_edges(edges):
        return [(local(a), local(b)) for a, b in edges]

    start, end = local(start), local(end)
    aisle_rings = [local_edges(edges) for _, edges in aisles]
    keepouts = [local_edges(edges) for _, edges in arrays]
    edges = local_edges(boundary) + [edge for ring in keepouts for edge in ring]
    radius = float(radius)
    scale = max(radius, math.hypot(*end), *(math.hypot(*p) for edge in edges for p in edge))
    eps = 32*math.ulp(scale)
    if eps > radius*1e-8 or any(a == b for a, b in edges):
        return None
    limit = (radius-eps)**2

    def point_legal(point):
        return (all(point_segment_distance_squared(point, a, b) >= limit for a, b in edges)
                and any(location(point, ring) >= 0 for ring in aisle_rings)
                and all(location(point, ring) < 0 for ring in keepouts))

    def line_legal(a, b):
        if a == b:
            return True
        cuts = set()
        split_at_edges(a, difference(b, a), edges, cuts)
        return not cuts and separated_from_edges(a, b, edges, limit)

    def arc_legal(center, angle, sweep):
        if not point_legal(radius_point(center, angle+sweep/2, radius)):
            return False
        for a, b in edges:
            # Distance to a finite segment is either distance to an endpoint
            # or perpendicular distance to its line. Check the stationary
            # directions of both functions and every crossing of the edge.
            perpendicular = normal(difference(b, a))
            angles = [math.atan2(y, x) for x, y in
                      (difference(a, center), difference(b, center), perpendicular)]
            angles.append(angles[-1] + math.pi)
            for point in offset_circle_intersections(a, b, center, radius, eps):
                x, y = difference(point, center)
                angles.append(math.atan2(y, x))
            for critical in (angle, angle+sweep, *angles):
                if critical == angle+sweep or (critical-angle) % math.tau <= sweep:
                    point = radius_point(center, critical, radius)
                    if point_segment_distance_squared(point, a, b) < limit:
                        return False
        return True

    if not (point_legal(start) and point_legal(end)):
        return None

    centers = sorted({point for edge in edges for point in edge})
    offsets = []
    for a, b in edges:
        perpendicular = normal(difference(b, a))
        for sign in (-1, 1):
            shift = sign*radius/math.hypot(*perpendicular)
            offsets.append((translate(a, perpendicular, shift), translate(b, perpendicular, shift)))
    if any(a == b for a, b in offsets):
        return None

    points, graph, buckets = [], [], {}
    events = {center: {} for center in centers}

    def node(point):
        key = tuple(round(value/eps) for value in point)
        if key in buckets:
            return buckets[key]
        if not point_legal(point):
            return None
        index = len(points)
        buckets[key] = index
        points.append(point)
        graph.append({})
        return index

    def event(center, point):
        index = node(point)
        if index is not None:
            dx, dy = difference(points[index], center)
            events[center][index] = math.atan2(dy, dx) % math.tau
        return index

    def line(i, j):
        if i is None or j is None or i == j:
            return
        a, b = points[i], points[j]
        if line_legal(a, b):
            distance = math.dist(a, b)
            graph[i][j] = (distance, None)
            graph[j][i] = (distance, None)

    source, target = node(start), node(end)
    if source == target:
        return None
    # Intersections partition the capsule boundaries into pieces with constant
    # feasibility. Include both offset sides, then discard points outside the domain.
    for index, (a, b) in enumerate(offsets):
        node(a)
        node(b)
        for c, d in offsets[:index]:
            point = offset_intersection(a, b, c, d)
            if point is not None:
                node(point)
        for center in centers:
            for point in offset_circle_intersections(a, b, center, radius, eps):
                event(center, point)

    for index, a in enumerate(centers):
        for b in centers[:index]:
            delta = difference(b, a)
            distance = math.hypot(*delta)
            if distance > 2*radius + eps:
                continue
            midpoint = translate(a, delta, .5)
            height = math.sqrt(max(0, radius**2 - (distance/2)**2))
            for sign in (-1, 1):
                meeting = translate(midpoint, normal(delta), sign*height/distance)
                event(a, meeting)
                event(b, meeting)

    fixed = len(points)
    for i in range(fixed):
        for j in range(i):
            line(i, j)
        for center in centers:
            for unit in tangent_normals(center, points[i], radius, eps):
                line(i, event(center, translate(center, unit, radius)))

    for index, a in enumerate(centers):
        for b in centers[:index]:
            for sign in (-1, 1):
                for unit in tangent_normals(a, b, radius*(1-sign), eps):
                    line(event(a, translate(a, unit, radius)),
                         event(b, translate(b, unit, sign*radius)))

    for center, contacts in events.items():
        ordered = sorted((angle, i) for i, angle in contacts.items())
        for (angle, i), (finish, j) in zip(ordered, ordered[1:] + ordered[:1]):
            sweep = (finish-angle) % math.tau
            if not sweep or i == j:
                continue
            if arc_legal(center, angle, sweep):
                length = radius*sweep
                if j not in graph[i] or length < graph[i][j][0]:
                    graph[i][j] = (length, (center, angle, sweep))
                    graph[j][i] = (length, (center, finish, -sweep))

    queue = [(0, source)]
    distances, previous = {source: 0}, {}
    while queue:
        distance, i = heappop(queue)
        if i == target:
            break
        if distance != distances[i]:
            continue
        for j, (weight, arc) in graph[i].items():
            candidate = distance + weight
            if j not in distances or candidate < distances[j]:
                distances[j], previous[j] = candidate, i
                heappush(queue, (candidate, j))
    if target not in distances:
        return None
    path = [target]
    while path[-1] != source:
        path.append(previous[path[-1]])
    path.reverse()

    def world(point):
        return [float(value) + coordinate for value, coordinate in zip(origin, point)]

    # Validate display pieces after conversion to the coordinates the viewer uses.
    def display_legal(a, b):
        start_local, end_local = (local(tuple(Fraction(v) for v in world(p))) for p in (a, b))
        return point_legal(start_local) and point_legal(end_local) and line_legal(start_local, end_local)

    display = [start]
    segments = []
    for i, j in zip(path, path[1:]):
        weight, arc = graph[i][j]
        segment = {"type": "line", "start": world(points[i]), "end": world(points[j]), "length": weight}
        if arc is None:
            if not display_legal(points[i], points[j]):
                return None
            display.append(points[j])
        else:
            center, angle, sweep = arc
            segment.update(type="arc", center=world(center), radius=radius, sweep_radians=sweep)
            # Intersections of successive tangents keep the displayed route on
            # the legal side of the arc. Check against every other boundary too.
            steps = math.ceil(abs(sweep)/(.125))
            for refinement in (1, 2, 4, 8):
                count = steps*refinement
                step = sweep/count
                outward = radius/math.cos(step/2)
                trace = [points[i]] + [
                    radius_point(center, angle+(k+.5)*step, outward) for k in range(count)
                ] + [points[j]]
                if all(display_legal(a, b) for a, b in zip(trace, trace[1:])):
                    display.extend(trace[1:])
                    break
            else:
                return None
        segments.append(segment)
    return {"status": "found", "length": math.fsum(row["length"] for row in segments),
            "points": [world(points[i]) for i in path], "segments": segments,
            "display_points": [world(p) for p in display],
            "display_approximation": "clearance_preserving_tangent_polyline"}

"""

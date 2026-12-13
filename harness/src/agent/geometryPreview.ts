type Point = { x: number; y: number; z?: number };
type Ring = { points: Point[]; closed?: boolean };
type Grid = { origin: Point; rows: number; cols: number; dx: number; dy: number };

function midpoint(a: number, b: number) {
  return Number.isFinite(b - a) ? a + (b - a) / 2 : a / 2 + b / 2;
}

function center(points: Point[]) {
  const low = [Infinity, Infinity, Infinity];
  const high = [-Infinity, -Infinity, -Infinity];
  for (const p of points) {
    for (const [i, value] of [p.x, p.y, p.z ?? 0].entries()) {
      low[i] = Math.min(low[i], value);
      high[i] = Math.max(high[i], value);
    }
  }
  return { x: midpoint(low[0], high[0]), y: midpoint(low[1], high[1]), z: midpoint(low[2], high[2]) };
}

// Keep up to a million coordinates implicit. Only the first and last points
// are needed for axis-aligned bounds, including grids with negative spacing.
export class GridPoints {
  readonly count: number;
  constructor(private readonly grid: Grid) { this.count = grid.rows * grid.cols; }
  at(index: number) {
    const { origin, cols, dx, dy } = this.grid;
    return { x: origin.x + (index % cols) * dx, y: origin.y + Math.floor(index / cols) * dy, z: origin.z ?? 0 };
  }
  bounds() { return [this.at(0), this.at(this.count - 1)]; }
}

function cross(a: Point, b: Point, c: Point) {
  return (b.x - a.x) * (c.y - a.y) - (b.y - a.y) * (c.x - a.x);
}
function intersects(a: Point, b: Point, c: Point, d: Point) {
  if (Math.max(a.x, b.x) < Math.min(c.x, d.x) || Math.max(c.x, d.x) < Math.min(a.x, b.x) ||
      Math.max(a.y, b.y) < Math.min(c.y, d.y) || Math.max(c.y, d.y) < Math.min(a.y, b.y)) return false;
  return Math.sign(cross(a, b, c)) * Math.sign(cross(a, b, d)) <= 0 &&
    Math.sign(cross(c, d, a)) * Math.sign(cross(c, d, b)) <= 0;
}

// Work relative to the first vertex to retain precision at large CAD offsets.
export function orientedRing({ closed, points }: Ring) {
  if (!closed || points.length < 3) return { error: "Supply a closed polygon with at least three vertices." };
  if (points.some(p => (p.z ?? 0) !== (points[0].z ?? 0))) return { error: "Use one XY plane." };
  const same = (a: Point, b: Point) => a.x === b.x && a.y === b.y;
  const ring = same(points[0], points[points.length - 1]) ? points.slice(0, -1) : points;
  const n = ring.length;
  if (n < 3) return { error: "Supply three distinct vertices." };
  let twiceArea = 0;
  for (let i = 0; i < n; i++) {
    const a = ring[i], b = ring[(i + 1) % n], c = ring[(i + 2) % n];
    if (same(a, b)) return { error: "Remove zero-length edges." };
    if (cross(a, b, c) === 0 && (b.x - a.x) * (c.x - b.x) + (b.y - a.y) * (c.y - b.y) < 0)
      return { error: "Adjacent edges overlap." };
    for (let j = i + 2; j < n; j++) {
      if (i === 0 && j === n - 1) continue;
      if (intersects(a, b, ring[j], ring[(j + 1) % n])) return { error: "Polygon edges intersect." };
    }
    twiceArea += cross(ring[0], a, b);
  }
  const area = Math.abs(twiceArea / 2);
  if (!Number.isFinite(area) || !area) return { error: "Expected a finite positive enclosed area." };
  return { area, points: twiceArea > 0 ? ring : [ring[0], ...ring.slice(1).reverse()] };
}

// The caller has checked literal schemas and resolved each linked input.
export function previewGeometry(op: string, args: Record<string, unknown>) {
  if (op === "geom.grid") {
    const points = new GridPoints(args as Grid);
    const [first, last] = points.bounds();
    if (!Number.isFinite(last.x) || !Number.isFinite(last.y)) return { error: "Grid coordinates overflow." };
    return { field: "points", value: points, summary: { count: points.count, first, last } };
  }
  if (op === "geom.center") {
    const value = center(args.points instanceof GridPoints ? args.points.bounds() : args.points as Point[]);
    return { field: "center", value, summary: { center: value } };
  }
  if (op === "draw.region") {
    // One row or column is collinear. With both axes populated, the closing
    // diagonal crosses the row-major traversal or passes through a vertex.
    if (args.outline instanceof GridPoints) return { error: "Provide an ordered perimeter instead of a row-major grid." };
    const ring = orientedRing({ closed: true, points: args.outline as Point[] });
    if (ring.error) return { error: ring.error };
    // A validated outline does not supply a CAD entity ID.
    return undefined;
  }
  if (op === "geom.area") {
    const ring = orientedRing(args.polyline as Ring);
    if (ring.error) return { error: ring.error };
    return { field: "area", value: ring.area, summary: { area: ring.area, units: "drawing^2" } };
  }
  return undefined;
}

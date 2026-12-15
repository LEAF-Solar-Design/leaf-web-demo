import { ShapeUtils, Vector2 } from 'three';

const MAX_POINTS = 10000;
const MAX_WORK = 4000000;
const MAX_OUTPUT = 20000;
const MAX_VALUE = 1e12;
const finite = (v) => typeof v === 'number' && Number.isFinite(v) && Math.abs(v) <= MAX_VALUE;
const pair = (v) => Array.isArray(v) && finite(v[0]) && finite(v[1]);

/** Flat world XYZ triples: three vertices per triangle, two per segment.
 * truncated also signals rejected, unsupported, or numerically unsafe input.
 * Zero dash lengths produce point segments; their appearance is up to the caller.
 */
export function hatchGeometry(hatch, maxSegments = 20000) {
  const result = { triangles: [], segments: [], truncated: false };
  const invalid = {};
  const exhausted = {};
  let work = MAX_WORK;
  const charge = (n = 1) => { if ((work -= n) < 0) throw exhausted; };
  const require = (ok) => { if (!ok) throw invalid; };
  try {
    require(Number.isFinite(maxSegments) && maxSegments >= 0);
    const limit = Math.min(MAX_OUTPUT, Math.floor(maxSegments));
    require(hatch && Array.isArray(hatch.loops) && hatch.loops.length > 0 && hatch.loops.length <= 256);
    const z = hatch.elev ?? 0;
    const style = hatch.style ?? 0;
    require(finite(z) && [0, 1, 2].includes(style));
    require(Array.isArray(hatch.loops[0]) && pair(hatch.loops[0][0]));
    const [ox, oy] = hatch.loops[0][0];
    let count = 0;
    let extent = 0;
    const rings = hatch.loops.map((loop) => {
      require(Array.isArray(loop) && loop.length >= 3);
      count += loop.length;
      require(count <= MAX_POINTS);
      const points = [];
      for (const p of loop) {
        require(pair(p));
        const v = new Vector2(p[0] - ox, p[1] - oy);
        extent = Math.max(extent, Math.abs(v.x), Math.abs(v.y));
        if (!points.length || !v.equals(points[points.length - 1])) points.push(v);
      }
      if (points.length > 1 && points[0].equals(points[points.length - 1])) points.pop();
      require(points.length >= 3);
      return { points, parent: -1, depth: 0 };
    });
    const eps = Math.max(Number.MIN_VALUE, extent * Number.EPSILON * 32);
    const cross = (a, b, c) => (b.x - a.x) * (c.y - a.y) - (b.y - a.y) * (c.x - a.x);
    const side = (a, b, c) => {
      const value = cross(a, b, c);
      const tolerance = eps * (Math.abs(b.x - a.x) + Math.abs(b.y - a.y));
      return Math.abs(value) <= tolerance ? 0 : Math.sign(value);
    };
    const edges = [];
    rings.forEach((ring, ri) => {
      const p = ring.points;
      ring.area = Math.abs(ShapeUtils.area(p));
      require(Number.isFinite(ring.area) && ring.area > eps * extent);
      p.forEach((a, i) => {
        const b = p[(i + 1) % p.length];
        const c = p[(i + 2) % p.length];
        require(side(a, b, c) !== 0 || (a.x - b.x) * (c.x - b.x) + (a.y - b.y) * (c.y - b.y) <= 0);
        edges.push({ a, b, ri, i });
      });
    });
    // Explicit work accounting bounds even adversarial crossing tests.
    for (let i = 0; i < edges.length; i++) {
      const a = edges[i];
      for (let j = i + 1; j < edges.length; j++) {
        charge();
        const b = edges[j];
        if (a.ri === b.ri && (b.i === a.i + 1 || (a.i === 0 && b.i === rings[a.ri].points.length - 1))) continue;
        if (Math.max(a.a.x, a.b.x) + eps < Math.min(b.a.x, b.b.x) ||
            Math.max(b.a.x, b.b.x) + eps < Math.min(a.a.x, a.b.x) ||
            Math.max(a.a.y, a.b.y) + eps < Math.min(b.a.y, b.b.y) ||
            Math.max(b.a.y, b.b.y) + eps < Math.min(a.a.y, a.b.y)) continue;
        require(!(side(a.a, a.b, b.a) * side(a.a, a.b, b.b) <= 0 &&
                  side(b.a, b.b, a.a) * side(b.a, b.b, a.b) <= 0));
      }
    }
    const inside = (p, polygon) => {
      let found = false;
      for (let i = 0, j = polygon.length - 1; i < polygon.length; j = i++) {
        charge();
        const a = polygon[i], b = polygon[j];
        if ((a.y > p.y) !== (b.y > p.y) && p.x < (b.x - a.x) * (p.y - a.y) / (b.y - a.y) + a.x) found = !found;
      }
      return found;
    };
    rings.forEach((ring, i) => {
      rings.forEach((outer, j) => {
        if (i !== j && outer.area > ring.area &&
            (ring.parent < 0 || outer.area < rings[ring.parent].area) && inside(ring.points[0], outer.points)) ring.parent = j;
      });
    });
    for (const ring of rings) {
      for (let p = ring.parent; p >= 0; p = rings[p].parent) { charge(); ring.depth++; }
    }
    // Normal alternates all levels; outer stops after the first holes; ignore fills roots.
    const active = rings.filter((r) => style === 0 || r.depth <= (style === 1 ? 1 : 0));
    const emit = (ax, ay, bx, by) => {
      if (result.segments.length / 6 >= limit) throw exhausted;
      const values = [ax + ox, ay + oy, z, bx + ox, by + oy, z];
      require(values.every(Number.isFinite));
      result.segments.push(...values);
    };
    const definitions = hatch.pattern_lines ?? [];
    require(Array.isArray(definitions) && definitions.length <= 256);
    const patterned = hatch.solid === false && definitions.length > 0;
    if (!patterned) {
      for (const outer of active.filter((r) => r.depth % 2 === 0)) {
        const holes = active.filter((r) => r.parent === rings.indexOf(outer));
        const vertices = outer.points.concat(...holes.map((r) => r.points));
        // Earcut is synchronous, so reserve a conservative quadratic work budget.
        charge(vertices.length * vertices.length);
        const faces = ShapeUtils.triangulateShape(outer.points.slice(), holes.map((r) => r.points.slice()));
        let area = 0;
        for (const face of faces) area += Math.abs(cross(...face.map((i) => vertices[i]))) / 2;
        const expected = outer.area - holes.reduce((sum, r) => sum + r.area, 0);
        require(expected > 0 && Math.abs(area - expected) <= Math.max(expected * 1e-8, eps * extent * vertices.length));
        for (const face of faces) {
          if (result.triangles.length / 9 >= limit) throw exhausted;
          for (const i of face) result.triangles.push(vertices[i].x + ox, vertices[i].y + oy, z);
        }
      }
      for (const ring of active) ring.points.forEach((a, i) => {
        const b = ring.points[(i + 1) % ring.points.length];
        emit(a.x, a.y, b.x, b.y);
      });
      return result;
    }
    // Definitions are already scaled and rotated by DXF. Do not apply hatch.angle/scale.
    const lines = definitions.map((line) => {
      require(line && finite(line.angle) && pair(line.base) && pair(line.offset));
      const dashes = line.dashes ?? [];
      require(Array.isArray(dashes) && dashes.length <= 256 && dashes.every(finite));
      const angle = (line.angle % 360) * Math.PI / 180;
      const dx = Math.cos(angle), dy = Math.sin(angle);
      const step = -dy * line.offset[0] + dx * line.offset[1];
      const period = dashes.reduce((sum, d) => sum + Math.abs(d), 0);
      require(Math.abs(step) > eps && (!dashes.length || period > eps));
      return { ...line, dashes, dx, dy, step, period };
    });
    for (const line of lines) {
      const { dx, dy, step, dashes, period } = line;
      const bx = line.base[0] - ox, by = line.base[1] - oy;
      let low = Infinity, high = -Infinity;
      for (const ring of active) for (const p of ring.points) {
        charge();
        const k = (-dy * (p.x - bx) + dx * (p.y - by)) / step;
        low = Math.min(low, k); high = Math.max(high, k);
      }
      const first = Math.ceil(low), last = Math.floor(high);
      require(Number.isSafeInteger(first) && Number.isSafeInteger(last));
      for (let k = first; k <= last; k++) {
        charge();
        const px = bx + k * line.offset[0], py = by + k * line.offset[1];
        require(Number.isFinite(px) && Number.isFinite(py));
        const hits = [];
        for (const ring of active) for (let i = 0; i < ring.points.length; i++) {
          charge();
          const a = ring.points[i], b = ring.points[(i + 1) % ring.points.length];
          const av = -dy * (a.x - px) + dx * (a.y - py);
          const bv = -dy * (b.x - px) + dx * (b.y - py);
          if ((av > 0) !== (bv > 0)) {
            const t = av / (av - bv);
            hits.push(dx * (a.x - px + t * (b.x - a.x)) + dy * (a.y - py + t * (b.y - a.y)));
            if (hits.length > MAX_POINTS) throw exhausted;
          }
        }
        charge(hits.length * Math.ceil(Math.log2(hits.length + 1)));
        hits.sort((a, b) => a - b);
        require(hits.length % 2 === 0 && hits.every(Number.isFinite));
        const stroke = (a, b) => emit(px + a * dx, py + a * dy, px + b * dx, py + b * dy);
        for (let i = 0; i < hits.length; i += 2) {
          const start = hits[i], end = hits[i + 1];
          if (end - start <= eps) continue;
          if (!dashes.length) { stroke(start, end); continue; }
          const firstCycle = Math.floor(start / period), lastCycle = Math.floor(end / period);
          require(Number.isSafeInteger(firstCycle) && Number.isSafeInteger(lastCycle));
          for (let cycle = firstCycle; cycle <= lastCycle; cycle++) {
            let cursor = cycle * period;
            for (const dash of dashes) {
              charge();
              const next = cursor + Math.abs(dash);
              require(Number.isFinite(next));
              if (dash >= 0 && cursor <= end && next >= start) {
                const a = Math.max(start, cursor), b = Math.min(end, next);
                if (b > a || (dash === 0 && cursor >= start && cursor < end)) stroke(a, b);
              }
              cursor = next;
            }
          }
        }
      }
    }
  } catch (error) {
    if (error !== invalid && error !== exhausted) throw error;
    result.truncated = true;
    // Invalid topology or definitions must never leave a misleading partial fill.
    if (error === invalid) { result.triangles.length = 0; result.segments.length = 0; }
  }
  return result;
}

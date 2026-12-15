// Adapted from leaf-studio 8866e851 (Lite), lib/intake.ts serverBlockChild and OCS helpers.
// Simple curve sampling reuses Full Studio engineIntake.entityToPolyline.
import { entityToPolyline } from '../cadedit/engineIntake.js';
export const MAX_POINTS = 1_000_000;
export const finiteNum = v => typeof v === 'number' && Number.isFinite(v);
const isPlainObject = v => v !== null && typeof v === 'object' && !Array.isArray(v);
const toPoint3 = v => [v[0], v[1], v[2] ?? 0];
const MAX_GLYPH_CHARS = 1024;
const OCS_IDENTITY_TOL = 1e-6;
function ocsBasis(nx, ny, nz) {
  let axx;
  let axy;
  let axz;
  if (Math.abs(nx) < 1 / 64 && Math.abs(ny) < 1 / 64) {
    axx = nz;
    axy = 0;
    axz = -nx;
  } else {
    axx = -ny;
    axy = nx;
    axz = 0;
  }
  const axLen = Math.hypot(axx, axy, axz) || 1;
  axx /= axLen;
  axy /= axLen;
  axz /= axLen;
  const ayx = ny * axz - nz * axy;
  const ayy = nz * axx - nx * axz;
  const ayz = nx * axy - ny * axx;
  return {
    ax: [axx, axy, axz],
    ay: [ayx, ayy, ayz],
    az: [nx, ny, nz]
  };
}
function ocsBasisForNormal(normal) {
  if (!Array.isArray(normal) || normal.length < 3) return null;
  const [x, y, z] = normal;
  if (!Number.isFinite(x) || !Number.isFinite(y) || !Number.isFinite(z)) return null;
  if (Math.abs(x) <= OCS_IDENTITY_TOL && Math.abs(y) <= OCS_IDENTITY_TOL && Math.abs(z - 1) <= OCS_IDENTITY_TOL) {
    return null;
  }
  const mag = Math.hypot(x, y, z);
  if (!(mag > 1e-12)) return null;
  return ocsBasis(x / mag, y / mag, z / mag);
}
function ocsToWcs(pt, {
  ax,
  ay,
  az
}) {
  const [x, y, z] = pt;
  return [x * ax[0] + y * ay[0] + z * az[0], x * ax[1] + y * ay[1] + z * az[1], x * ax[2] + y * ay[2] + z * az[2]];
}
function serverPoint(value) {
  if (!Array.isArray(value) || !finiteNum(value[0]) || !finiteNum(value[1]) || value[2] !== undefined && !finiteNum(value[2])) {
    return null;
  }
  return toPoint3(value);
}
// The same radius-dependent tessellation as Lite 41f0fd9a, in block
// coordinates before an INSERT's scale and rotation are applied.
export function circlePath(row) {
  const center = serverPoint(row?.c ?? row?.center);
  const r = row?.r ?? row?.radius;
  if (!center || !finiteNum(r) || r <= 0) return null;
  const count = Math.max(8, Math.min(48, Math.round(8 + Math.sqrt(r) * 4)));
  const pts = Array.from({ length: count }, (_, i) => {
    const angle = i / count * Math.PI * 2;
    return [center[0] + r * Math.cos(angle), center[1] + r * Math.sin(angle), center[2]];
  });
  return { ...row, layer: row.layer || '0', pts, closed: true };
}

function serverBlockChild(child) {
  if (!isPlainObject(child)) return null;
  if (typeof child.type === 'string' && Array.isArray(child.vertices)) {
    if (child.vertices.length > MAX_POINTS || !child.vertices.every(serverPoint)) return null;
    if (child.type === 'TEXT' && (typeof child.text !== 'string' || child.text.length > MAX_GLYPH_CHARS)) {
      return null;
    }
    return entityToPolyline(child);
  }
  const kind = child.kind;
  if (kind === 'OTHER' && child.type === 'POLYLINE') {
    const outline = isPlainObject(child.outline) ? child.outline : null;
    if (!outline || !Array.isArray(outline.pts) || outline.pts.length < 2 || outline.pts.length > MAX_POINTS || !outline.pts.every(serverPoint)) {
      return null;
    }
    return entityToPolyline({
      type: 'POLYLINE',
      vertices: outline.pts,
      layer: outline.layer,
      closed: outline.closed === true
    });
  }
  if (kind === 'SOLID') {
    if (!Array.isArray(child.pts) || child.pts.length < 3 || child.pts.length > MAX_POINTS || !child.pts.every(p => Array.isArray(p) && finiteNum(p[0]) && finiteNum(p[1]) && (p[2] === undefined || finiteNum(p[2])))) {
      return null;
    }
    const pts = child.pts.map(p => [p[0], p[1], p[2] ?? 0]);
    return {
      layer: typeof child.layer === 'string' && child.layer ? child.layer : '0',
      pts,
      closed: true
    };
  }
  if (typeof kind !== 'string' || !['LINE', 'LWPOLYLINE', 'CIRCLE', 'ARC'].includes(kind)) return null;
  let vertices;
  if (kind === 'LINE' || kind === 'LWPOLYLINE') {
    if (!Array.isArray(child.pts) || child.pts.length < 2 || child.pts.length > MAX_POINTS || !child.pts.every(p => Array.isArray(p) && finiteNum(p[0]) && finiteNum(p[1]) && (p[2] === undefined || finiteNum(p[2])))) {
      return null;
    }
    if (kind === 'LWPOLYLINE' && child.elev !== undefined && !finiteNum(child.elev)) return null;
    const elev = finiteNum(child.elev) ? child.elev : 0;
    vertices = child.pts.map(p => [p[0], p[1], kind === 'LWPOLYLINE' ? elev : p[2] ?? 0]);
  } else {
    const center = serverPoint(child.c);
    if (!center) return null;
    vertices = [center];
  }
  const row = {
    type: kind,
    layer: typeof child.layer === 'string' && child.layer ? child.layer : '0',
    vertices,
    closed: child.closed === true,
    radius: child.r,
    startDeg: child.start_deg,
    endDeg: child.end_deg,
    bulges: child.bulges,
    ...(child.aci !== undefined ? {
      aci: child.aci
    } : {}),
    ...(child.trueColor !== undefined ? {
      trueColor: child.trueColor
    } : {})
  };
  const pl = kind === 'CIRCLE' ? circlePath(child) : entityToPolyline(row);
  if (!pl) return null;
  if (kind === 'LINE') return pl;
  const normal = child.nrm ?? [0, 0, 1];
  if (!Array.isArray(normal) || normal.length !== 3 || !normal.every(finiteNum) || !finiteNum(Math.hypot(normal[0], normal[1], normal[2])) || Math.hypot(normal[0], normal[1], normal[2]) <= 1e-12) {
    return null;
  }
  const basis = ocsBasisForNormal(normal);
  return basis ? {
    ...pl,
    pts: pl.pts.map(p => ocsToWcs([p[0], p[1], p[2] ?? 0], basis))
  } : pl;
}
export { serverPoint, serverBlockChild, ocsBasisForNormal, ocsToWcs };

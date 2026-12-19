/**
 * Execution verification gate (V20) for authored Branch (AutoCAD) packages.
 *
 * Runs a compiled Branch package against the project drawing seed (or the bundled
 * off-origin synthetic stress fixture when no project drawing is attached) via an
 * injectable runner port (defaulting to the in-process `branch-emulate` host runner),
 * and verifies three runtime invariants before a build is reported done:
 *   1. Something was created or genuinely mutated (for drawing.write tools; non-null
 *      return for drawing.read-only tools).
 *   2. Locked layers and entities residing on locked layers are completely untouched.
 *   3. Placed/moved geometry stays inside any picked/site boundary polygon (excluding
 *      annotations/legends/schedules) and within sane off-origin coordinates.
 */
import type { BranchManifest } from "../../registry/branchPackageSchema.js";
import { runHostRun, type HostRunOutcome } from "../../../../hostRun/archicadHostRun.js";

export type BranchExecFailureCode =
  | "runtime_error"
  | "timeout"
  | "cap_exceeded"
  | "prompt_required"
  | "no_effect"
  | "locked_layer_violation"
  | "boundary_violation"
  | "out_of_bounds"
  | "emulator_error";

export interface BranchExecElement {
  handle?: string;
  type?: string;
  layer?: string;
  points?: Array<[number | null, number | null]>;
  preview_outline?: Array<[number | null, number | null]>;
  closed?: boolean;
  position?: [number | null, number | null];
  center?: [number | null, number | null];
  radius?: number;
  rotation?: number;
  scale?: number[];
  color?: string;
  linetype?: string;
  text?: string;
  name?: string;
  attributes?: Array<{ tag?: string; text?: string; handle?: string }>;
}

export interface BranchExecDelta {
  created: string[];
  updated: string[];
  erased: string[];
}

export interface BranchExecRawOutput {
  ok: boolean;
  mode?: string;
  tool?: string;
  version?: string;
  decision?: string;
  error?: string;
  ms?: number;
  elements?: BranchExecElement[];
  delta?: Partial<BranchExecDelta>;
  returned?: unknown;
  log?: Array<{ level?: string; message?: string } | string>;
  fidelity?: Array<{ code?: string; message?: string }>;
  diagnostics?: Array<{ code?: string; file?: string; line?: number; message?: string } | string>;
  prompt?: Record<string, unknown>;
}

export type BranchExecRunnerOutcome =
  | { status: "ran"; output: BranchExecRawOutput; ms: number }
  | {
      status: "unavailable";
      code: "not_configured" | "busy" | "spawn_failed" | "bad_output" | "timeout";
      ms: number;
    };

export interface BranchExecRunRequest {
  packageName: string;
  files: Record<string, string>;
  args: Record<string, unknown>;
  drawingSeed: Record<string, unknown>;
  timeoutMs?: number;
}

export type BranchExecRunner = (req: BranchExecRunRequest) => Promise<BranchExecRunnerOutcome>;

export interface BranchExecFeedback {
  code: BranchExecFailureCode;
  drawing: "project" | "fixture";
  delta: BranchExecDelta;
  diagnostics: string[];
  message: string;
}

export interface BranchExecAttempt {
  n: number;
  status: "pass" | "failed" | "skipped";
  code?: BranchExecFailureCode | "disabled" | "not_configured" | "fidelity_limited" | "unsupported_api";
  ms: number;
  drawing: "project" | "fixture";
  created: number;
  updated: number;
  erased: number;
  diagnostics: string[];
}

export type BranchExecVerifyOutcome =
  | {
      status: "pass";
      ms: number;
      drawing: "project" | "fixture";
      delta: BranchExecDelta;
      returned: unknown;
    }
  | {
      status: "failed";
      code: BranchExecFailureCode;
      ms: number;
      drawing: "project" | "fixture";
      delta: BranchExecDelta;
      diagnostics: string[];
      message: string;
    }
  | {
      status: "skipped";
      reason: "disabled" | "not_configured" | "fidelity_limited" | "unsupported_api";
      ms: number;
      drawing: "project" | "fixture";
    };

export interface BranchExecVerifyInput {
  packageName: string;
  manifest: BranchManifest;
  files: Record<string, string>;
  description: string;
  drawingSeed?: Record<string, unknown>;
  runner?: BranchExecRunner;
  timeoutMs?: number;
}

export function branchExecVerifyDisabled(env: NodeJS.ProcessEnv = process.env): boolean {
  return env.LEAF_BRANCH_EXEC_VERIFY === "off";
}

let testExecRunner: BranchExecRunner | null = null;
export function setBranchExecRunnerForTests(fn: BranchExecRunner | null): void {
  testExecRunner = fn;
}

/**
 * Bundled off-origin synthetic stress fixture (exact geometry of synthetic-stress-drawing.dxf):
 * 27 entities centered around (5000, 3000) — concave 8-vertex BOUNDARY polyline (handle 42),
 * 25 mixed unlocked entities across LINES/CIRCLES/POLYS/BLOCKS/TEXT in 3 clusters, and 1 locked
 * reference rectangle on LOCKED-REF (handle 61).
 */
export const STRESS_FIXTURE_DRAWING_SEED: Readonly<Record<string, unknown>> = Object.freeze({
  layers: [
    { name: "0", locked: false, frozen: false, off: false, color: 7 },
    { name: "Defpoints", locked: false, frozen: false, off: false, color: 7 },
    { name: "BOUNDARY", locked: false, frozen: false, off: false, color: 7 },
    { name: "LINES", locked: false, frozen: false, off: false, color: 1 },
    { name: "CIRCLES", locked: false, frozen: false, off: false, color: 3 },
    { name: "POLYS", locked: false, frozen: false, off: false, color: 5 },
    { name: "BLOCKS", locked: false, frozen: false, off: false, color: 6 },
    { name: "TEXT", locked: false, frozen: false, off: false, color: 2 },
    { name: "LOCKED-REF", locked: true, frozen: false, off: false, color: 8 },
  ],
  polylines: [
    {
      handle: "42",
      layer: "BOUNDARY",
      points: [
        [4840, 2880],
        [5120, 2880],
        [5160, 2930],
        [5160, 3120],
        [4960, 3120],
        [4960, 3045],
        [4840, 3045],
        [4840, 2960],
      ],
      closed: true,
    },
    { handle: "4D", layer: "POLYS", points: [[4926, 2940], [4942, 2940], [4942, 2949], [4926, 2949]], closed: true },
    { handle: "4E", layer: "POLYS", points: [[5054, 3034], [5065, 3034], [5065, 3048], [5054, 3048]], closed: true },
    { handle: "4F", layer: "POLYS", points: [[4976, 3044], [4994, 3044], [4994, 3054], [4976, 3054]], closed: true },
    {
      handle: "50",
      layer: "POLYS",
      points: [[4996.4127, 2918.7082], [4985, 2927], [4973.5873, 2918.7082], [4977.9466, 2905.2918], [4992.0534, 2905.2918]],
      closed: true,
    },
    {
      handle: "51",
      layer: "POLYS",
      points: [
        [5115.8329, 3083.9101], [5108.7622, 3092.3366], [5097.9293, 3090.4265],
        [5094.1671, 3080.0899], [5101.2378, 3071.6634], [5112.0707, 3073.5735],
      ],
      closed: true,
    },
    { handle: "61", layer: "LOCKED-REF", points: [[5122, 2902], [5136, 2902], [5136, 2912], [5122, 2912]], closed: true },
  ],
  lines: [
    { handle: "43", layer: "LINES", start: [4910, 2945], end: [4938, 2962] },
    { handle: "44", layer: "LINES", start: [5052, 3022], end: [5080, 3046] },
    { handle: "45", layer: "LINES", start: [4875, 3010], end: [4925, 3025] },
  ],
  circles: [
    { handle: "48", layer: "CIRCLES", center: [4918, 2960], radius: 5.5 },
    { handle: "49", layer: "CIRCLES", center: [5068, 3038], radius: 4.5 },
    { handle: "4A", layer: "CIRCLES", center: [5076, 3026], radius: 6.0 },
    { handle: "4B", layer: "CIRCLES", center: [4992, 3058], radius: 7.5 },
    { handle: "4C", layer: "CIRCLES", center: [5115, 2980], radius: 13.0 },
  ],
  arcs: [
    { handle: "46", layer: "LINES", center: [4928, 2952], radius: 10, start_deg: 15, end_deg: 165 },
    { handle: "47", layer: "LINES", center: [5035, 2925], radius: 16, start_deg: 200, end_deg: 350 },
  ],
  texts: [
    { handle: "5C", layer: "TEXT", kind: "TEXT", position: [4914, 2950], text: "ZONE-A1", height: 3.5, rot: 0 },
    { handle: "5D", layer: "TEXT", kind: "TEXT", position: [5062, 3018], text: "NODE-B2", height: 3.5, rot: 0 },
    { handle: "5E", layer: "TEXT", kind: "TEXT", position: [4982, 3072], text: "HUB-C3", height: 4.0, rot: 0 },
    { handle: "5F", layer: "TEXT", kind: "MTEXT", position: [5018, 3092], text: "SYNTHETIC NOTE 01\\PNORTH BAY", height: 3.2, width: 38, rot: 0 },
    { handle: "60", layer: "TEXT", kind: "MTEXT", position: [4968, 2988], text: "SYNTHETIC NOTE 02\\PCENTER HALL", height: 3.2, width: 42, rot: 0 },
  ],
  inserts: [
    { handle: "52", layer: "BLOCKS", name: "STRESS_WIDGET_A", position: [4934, 2966], rot: 25, scale: [1, 1, 1] },
    { handle: "54", layer: "BLOCKS", name: "STRESS_NODE_B", position: [5060, 3044], rot: 0, scale: [1, 1, 1] },
    { handle: "56", layer: "BLOCKS", name: "STRESS_WIDGET_A", position: [5002, 3062], rot: -15, scale: [1, 1, 1] },
    { handle: "58", layer: "BLOCKS", name: "STRESS_NODE_B", position: [4880, 2912], rot: 45, scale: [1, 1, 1] },
    { handle: "5A", layer: "BLOCKS", name: "STRESS_WIDGET_A", position: [5090, 2928], rot: 90, scale: [1, 1, 1] },
  ],
});

type Point2 = [number, number];
interface Box2 { minX: number; minY: number; maxX: number; maxY: number }

interface SeedEntity {
  handle: string;
  layer: string;
  layerLower: string;
  locked: boolean;
  dxfType: string;
  closed: boolean;
  points: Point2[];
  center: Point2;
  radius?: number;
  rotation?: number;
  text?: string;
  scale?: number[];
  colorHex?: string;
  area: number;
  bbox: Box2;
}

interface SeedIndex {
  lockedLayers: Set<string>;
  unlockedLayers: string[];
  lockedHandles: Set<string>;
  entitiesByHandle: Map<string, SeedEntity>;
  unlockedEntities: SeedEntity[];
  drawingBbox: Box2 | null;
  boundaryPolygon: Point2[] | null;
}

function isRec(v: unknown): v is Record<string, unknown> {
  return typeof v === "object" && v !== null && !Array.isArray(v);
}

function num(v: unknown): number | undefined {
  return typeof v === "number" && Number.isFinite(v) ? v : undefined;
}

function parsePoint(v: unknown): Point2 | null {
  if (!Array.isArray(v) || v.length < 2) return null;
  const x = num(v[0]);
  const y = num(v[1]);
  return x !== undefined && y !== undefined ? [x, y] : null;
}

function parsePoints(v: unknown): Point2[] {
  if (!Array.isArray(v)) return [];
  const out: Point2[] = [];
  for (const item of v) {
    const pt = parsePoint(item);
    if (pt) out.push(pt);
  }
  return out;
}

function bboxOf(pts: Point2[], pad = 0): Box2 | null {
  if (!pts.length) return null;
  let minX = Infinity, minY = Infinity, maxX = -Infinity, maxY = -Infinity;
  for (const [x, y] of pts) {
    if (x < minX) minX = x;
    if (y < minY) minY = y;
    if (x > maxX) maxX = x;
    if (y > maxY) maxY = y;
  }
  return { minX: minX - pad, minY: minY - pad, maxX: maxX + pad, maxY: maxY + pad };
}

function mergeBox(a: Box2 | null, b: Box2 | null): Box2 | null {
  if (!a) return b;
  if (!b) return a;
  return {
    minX: Math.min(a.minX, b.minX),
    minY: Math.min(a.minY, b.minY),
    maxX: Math.max(a.maxX, b.maxX),
    maxY: Math.max(a.maxY, b.maxY),
  };
}

function boxCenter(b: Box2): Point2 {
  return [(b.minX + b.maxX) * 0.5, (b.minY + b.maxY) * 0.5];
}

function polygonArea(ring: Point2[]): number {
  if (ring.length < 3) return 0;
  let twice = 0;
  for (let i = 0; i < ring.length; i++) {
    const [ax, ay] = ring[i]!;
    const [bx, by] = ring[(i + 1) % ring.length]!;
    twice += ax * by - bx * ay;
  }
  return Math.abs(twice) * 0.5;
}

function pointInPolygon(x: number, y: number, ring: Point2[]): boolean {
  let inside = false;
  for (let i = 0, j = ring.length - 1; i < ring.length; j = i++) {
    const [xi, yi] = ring[i]!;
    const [xj, yj] = ring[j]!;
    if ((yi > y) !== (yj > y) && x < ((xj - xi) * (y - yi)) / (yj - yi) + xi) {
      inside = !inside;
    }
  }
  return inside;
}

function distToSegment(px: number, py: number, ax: number, ay: number, bx: number, by: number): number {
  const dx = bx - ax;
  const dy = by - ay;
  const l2 = dx * dx + dy * dy;
  if (l2 <= 1e-18) return Math.hypot(px - ax, py - ay);
  const t = Math.max(0, Math.min(1, ((px - ax) * dx + (py - ay) * dy) / l2));
  return Math.hypot(px - (ax + t * dx), py - (ay + t * dy));
}

export function distanceOutsidePolygon(x: number, y: number, ring: Point2[]): number {
  if (ring.length < 3) return 0;
  if (pointInPolygon(x, y, ring)) return 0;
  let best = Infinity;
  for (let i = 0; i < ring.length; i++) {
    const [ax, ay] = ring[i]!;
    const [bx, by] = ring[(i + 1) % ring.length]!;
    const d = distToSegment(x, y, ax, ay, bx, by);
    if (d < best) best = d;
  }
  return best;
}

const BOUNDARY_LAYER_RE = /^(?:site[-_ ]?)?(?:boundary|roof|outline|perimeter)$/i;
const ANNOTATION_TYPES = new Set([
  "DBText", "MText", "Dimension", "AlignedDimension", "RadialDimension",
  "AngularDimension", "Point3AngularDimension", "LineAngularDimension", "MLeader",
]);
const ANNOTATION_LAYER_RE =
  /(?:^|[-_ ])(?:legend|schedule|title|banner|placard|note|notes|label|labels|dim|dims|callout)(?:$|[-_ ])/i;

function aciToHex(raw: unknown): string | undefined {
  if (typeof raw === "string") {
    const s = raw.trim().toLowerCase();
    if (/^#[0-9a-f]{6}$/.test(s)) return s === "#ffffff" ? undefined : s;
    const parsed = Number(s);
    if (!Number.isInteger(parsed)) return undefined;
    raw = parsed;
  }
  if (typeof raw !== "number" || !Number.isInteger(raw) || raw < 1 || raw > 255) return undefined;
  const fixed: Record<number, [number, number, number]> = {
    1: [255, 0, 0], 2: [255, 255, 0], 3: [0, 255, 0], 4: [0, 255, 255],
    5: [0, 0, 255], 6: [255, 0, 255], 7: [255, 255, 255], 8: [128, 128, 128], 9: [192, 192, 192],
  };
  let rgb = fixed[raw];
  if (!rgb) {
    if (raw >= 250) {
      const grays = [51, 91, 132, 173, 214, 255];
      const g = grays[raw - 250] ?? 255;
      rgb = [g, g, g];
    } else {
      const vals = [1.0, 0.65, 0.5, 0.3, 0.15];
      const hue = (Math.floor(raw / 10) - 1) * 15.0;
      const value = vals[Math.floor((raw % 10) / 2)] ?? 1.0;
      const sat = raw % 2 === 0 ? 1.0 : 0.5;
      const c = value * sat;
      const x = c * (1 - Math.abs(((hue / 60) % 2) - 1));
      const m = value - c;
      const [r, g, b] =
        hue < 60 ? [c, x, 0] : hue < 120 ? [x, c, 0] : hue < 180 ? [0, c, x]
          : hue < 240 ? [0, x, c] : hue < 300 ? [x, 0, c] : [c, 0, x];
      rgb = [Math.round((r + m) * 255), Math.round((g + m) * 255), Math.round((b + m) * 255)];
    }
  }
  const hex = `#${rgb.map(v => v.toString(16).padStart(2, "0")).join("")}`;
  return hex === "#ffffff" ? undefined : hex;
}

function indexDrawingSeed(seed: Record<string, unknown>): SeedIndex {
  const lockedLayers = new Set<string>();
  const unlockedLayers: string[] = [];
  const seenLayers = new Set<string>();
  const layerColors = new Map<string, string>();
  if (Array.isArray(seed.layers)) {
    for (const raw of seed.layers) {
      if (!isRec(raw) || typeof raw.name !== "string" || !raw.name.trim()) continue;
      const name = raw.name;
      const lower = name.toLowerCase();
      const locked = Boolean(raw.locked ?? raw.isLocked ?? raw.is_locked);
      const lHex = aciToHex(raw.color);
      if (lHex) layerColors.set(lower, lHex);
      if (locked) lockedLayers.add(lower);
      else if (!seenLayers.has(lower)) {
        seenLayers.add(lower);
        unlockedLayers.push(name);
      }
    }
  }

  const lockedHandles = new Set<string>();
  const entitiesByHandle = new Map<string, SeedEntity>();
  const unlockedEntities: SeedEntity[] = [];
  let drawingBbox: Box2 | null = null;
  let bestBoundary: { area: number; pts: Point2[] } | null = null;
  let syntheticSeq = 1;

  const register = (ent: Omit<SeedEntity, "handle" | "layerLower" | "locked"> & { handle?: string; rawColor?: unknown }) => {
    const handle = (ent.handle ?? `SEED_${syntheticSeq++}`).toUpperCase();
    const layerLower = ent.layer.toLowerCase();
    const locked = lockedLayers.has(layerLower);
    const colorHex = aciToHex(ent.rawColor) ?? layerColors.get(layerLower);
    const { rawColor: _ignored, ...rest } = ent;
    const full: SeedEntity = { ...rest, handle, layerLower, locked, colorHex };
    entitiesByHandle.set(handle, full);
    if (locked) lockedHandles.add(handle);
    else unlockedEntities.push(full);
    drawingBbox = mergeBox(drawingBbox, full.bbox);
    if (!locked && full.closed && full.points.length >= 3 && BOUNDARY_LAYER_RE.test(full.layer)) {
      if (!bestBoundary || full.area > bestBoundary.area) {
        bestBoundary = { area: full.area, pts: full.points };
      }
    }
  };

  const layerOf = (item: Record<string, unknown>): string =>
    typeof item.layer === "string" && item.layer.length > 0 ? item.layer : "0";
  const handleOf = (item: Record<string, unknown>): string | undefined =>
    typeof item.handle === "string" && item.handle.trim() ? item.handle.trim().toUpperCase() : undefined;

  for (const key of ["polylines", "polylines2d"] as const) {
    if (!Array.isArray(seed[key])) continue;
    for (const item of seed[key] as unknown[]) {
      if (!isRec(item)) continue;
      const pts = parsePoints(item.points ?? item.vertices ?? item.pts);
      const box = bboxOf(pts);
      if (!box) continue;
      const flags = num(item.flags ?? item.dxfFlags ?? item.dxf_flags) ?? 0;
      const closed = typeof item.closed === "boolean" ? item.closed : (flags & 1) !== 0;
      const area = closed ? polygonArea(pts) : 0;
      register({
        handle: handleOf(item),
        layer: layerOf(item),
        dxfType: key === "polylines2d" ? "POLYLINE" : "LWPOLYLINE",
        closed,
        points: pts,
        center: boxCenter(box),
        area,
        bbox: box,
      });
    }
  }
  if (Array.isArray(seed.lines)) {
    for (const item of seed.lines) {
      if (!isRec(item)) continue;
      const a = parsePoint(item.start);
      const b = parsePoint(item.end);
      if (!a || !b) continue;
      const box = bboxOf([a, b])!;
      register({
        handle: handleOf(item),
        layer: layerOf(item),
        dxfType: "LINE",
        closed: false,
        points: [a, b],
        center: boxCenter(box),
        area: 0,
        bbox: box,
      });
    }
  }
  if (Array.isArray(seed.circles)) {
    for (const item of seed.circles) {
      if (!isRec(item)) continue;
      const c = parsePoint(item.center ?? item.c);
      const r = num(item.radius ?? item.r);
      if (!c || r === undefined || r <= 0) continue;
      const box = bboxOf([c], r)!;
      register({
        handle: handleOf(item),
        layer: layerOf(item),
        dxfType: "CIRCLE",
        closed: true,
        points: [c],
        center: c,
        radius: r,
        area: Math.PI * r * r,
        bbox: box,
      });
    }
  }
  if (Array.isArray(seed.arcs)) {
    for (const item of seed.arcs) {
      if (!isRec(item)) continue;
      const c = parsePoint(item.center ?? item.c);
      const r = num(item.radius ?? item.r);
      if (!c || r === undefined || r <= 0) continue;
      const box = bboxOf([c], r)!;
      register({
        handle: handleOf(item),
        layer: layerOf(item),
        dxfType: "ARC",
        closed: false,
        points: [c],
        center: c,
        radius: r,
        area: 0,
        bbox: box,
      });
    }
  }
  if (Array.isArray(seed.texts)) {
    for (const item of seed.texts) {
      if (!isRec(item)) continue;
      const p = parsePoint(item.position ?? item.pt);
      if (!p) continue;
      const kind = typeof item.kind === "string" ? item.kind.toUpperCase() : "TEXT";
      const rot = num(item.rotation) ?? (num(item.rot) !== undefined ? (num(item.rot)! * Math.PI) / 180 : 0);
      register({
        handle: handleOf(item),
        layer: layerOf(item),
        dxfType: kind === "MTEXT" ? "MTEXT" : "TEXT",
        closed: false,
        points: [p],
        center: p,
        rotation: rot,
        text: typeof item.text === "string" ? item.text : "",
        area: 0,
        bbox: bboxOf([p])!,
      });
    }
  }
  if (Array.isArray(seed.inserts)) {
    for (const item of seed.inserts) {
      if (!isRec(item)) continue;
      const p = parsePoint(item.position ?? item.pt);
      if (!p) continue;
      const rot = num(item.rotation) ?? (num(item.rot) !== undefined ? (num(item.rot)! * Math.PI) / 180 : 0);
      const scale = Array.isArray(item.scale) ? item.scale.map(v => num(v) ?? 1) : undefined;
      register({
        handle: handleOf(item),
        layer: layerOf(item),
        dxfType: "INSERT",
        closed: false,
        points: [p],
        center: p,
        rotation: rot,
        scale,
        area: 0,
        bbox: bboxOf([p])!,
      });
    }
  }

  return {
    lockedLayers,
    unlockedLayers,
    lockedHandles,
    entitiesByHandle,
    unlockedEntities,
    drawingBbox,
    boundaryPolygon: bestBoundary ? (bestBoundary as { area: number; pts: Point2[] }).pts : null,
  };
}

export interface SynthesizedTestArgs {
  args: Record<string, unknown>;
  pickedBoundary: Point2[] | null;
  pickedHandles: string[];
}

export function synthesizeBranchTestArgs(
  paramsSchema: unknown,
  drawingSeed: Record<string, unknown>,
  seedIndex?: SeedIndex,
): SynthesizedTestArgs {
  const index = seedIndex ?? indexDrawingSeed(drawingSeed);
  const args: Record<string, unknown> = {};
  let pickedBoundary: Point2[] | null = null;
  const pickedHandles: string[] = [];

  if (!isRec(paramsSchema) || !isRec(paramsSchema.properties)) {
    return { args, pickedBoundary, pickedHandles };
  }
  const required = new Set<string>(
    Array.isArray(paramsSchema.required)
      ? paramsSchema.required.filter((x): x is string => typeof x === "string")
      : [],
  );

  const pickCenter = (): Point2 => {
    if (pickedBoundary && pickedBoundary.length >= 3) {
      const box = bboxOf(pickedBoundary)!;
      return boxCenter(box);
    }
    if (index.boundaryPolygon && index.boundaryPolygon.length >= 3) {
      return boxCenter(bboxOf(index.boundaryPolygon)!);
    }
    if (index.drawingBbox) return boxCenter(index.drawingBbox);
    return [5000, 3000];
  };

  for (const [key, rawProp] of Object.entries(paramsSchema.properties)) {
    if (!isRec(rawProp)) continue;

    // 1. x-leaf-pick: pick a real unlocked entity handle from the seed drawing.
    if (isRec(rawProp["x-leaf-pick"])) {
      const pick = rawProp["x-leaf-pick"];
      const dxfList = Array.isArray(pick.dxf)
        ? pick.dxf.filter((d): d is string => typeof d === "string").map(d => d.toUpperCase())
        : [];
      const wantClosed = pick.closed === true;
      const promptText = typeof pick.prompt === "string" ? pick.prompt : "";
      const matchesDxf = (ent: SeedEntity): boolean => {
        if (!dxfList.length) return true;
        if (dxfList.includes(ent.dxfType)) return true;
        if (ent.dxfType === "LWPOLYLINE" && dxfList.includes("POLYLINE")) return true;
        if (ent.dxfType === "POLYLINE" && dxfList.includes("LWPOLYLINE")) return true;
        return false;
      };
      const candidates = index.unlockedEntities.filter(e => matchesDxf(e) && (!wantClosed || e.closed));
      if (candidates.length > 0) {
        const prefersBoundary =
          wantClosed || /\b(?:boundary|site|roof|outline|perimeter|polygon)\b/i.test(`${key} ${promptText}`);
        const sorted = [...candidates].sort((a, b) => {
          if (prefersBoundary) {
            const aB = BOUNDARY_LAYER_RE.test(a.layer) ? 1 : 0;
            const bB = BOUNDARY_LAYER_RE.test(b.layer) ? 1 : 0;
            if (aB !== bB) return bB - aB;
            if (b.area !== a.area) return b.area - a.area;
          }
          return a.handle.localeCompare(b.handle);
        });
        const chosen = sorted[0]!;
        args[key] = chosen.handle;
        pickedHandles.push(chosen.handle);
        if (chosen.closed && chosen.points.length >= 3 && !pickedBoundary) {
          pickedBoundary = chosen.points;
        }
      }
      continue;
    }

    // 2. x-leaf-point: pick a real point inside the drawing/boundary.
    if (isRec(rawProp["x-leaf-point"])) {
      const [cx, cy] = pickCenter();
      const minItems = num(rawProp.minItems) ?? 2;
      args[key] = minItems >= 3 ? [cx, cy, 0] : [cx, cy];
      continue;
    }

    // 3. Explicit manifest default.
    if (rawProp.default !== undefined) {
      args[key] = rawProp.default;
      continue;
    }

    // 4. Optional params without defaults are omitted so C# fallback defaults run.
    if (!required.has(key)) continue;

    // 5. Required params without defaults: synthesize a valid schema-conforming value.
    if (Array.isArray(rawProp.enum) && rawProp.enum.length > 0) {
      args[key] = rawProp.enum[0];
      continue;
    }
    const type = typeof rawProp.type === "string" ? rawProp.type : "";
    const widget = typeof rawProp["x-leaf-widget"] === "string" ? rawProp["x-leaf-widget"] : "";
    if (type === "boolean") {
      args[key] = true;
    } else if (type === "integer" || type === "number") {
      if (widget === "color") {
        args[key] = 3;
      } else if (widget === "lineweight") {
        args[key] = -1;
      } else {
        const min = num(rawProp.minimum);
        const max = num(rawProp.maximum);
        let value: number;
        if (min !== undefined && max !== undefined) {
          value = min + (max - min) * 0.5;
        } else if (min !== undefined) {
          value = min > 0 ? min : Math.max(min, 5);
        } else if (max !== undefined) {
          value = Math.min(max, Math.max(1, Math.floor(max * 0.5)));
        } else {
          value = 5;
        }
        if (type === "integer") {
          value = Math.round(value);
          if (min !== undefined && value < Math.ceil(min)) value = Math.ceil(min);
          if (max !== undefined && value > Math.floor(max)) value = Math.floor(max);
        }
        args[key] = value;
      }
    } else if (type === "string") {
      if (widget === "layer") {
        const wantBoundary = /\b(?:boundary|roof|site|outline|perimeter)\b/i.test(key);
        const match = wantBoundary
          ? index.unlockedLayers.find(l => BOUNDARY_LAYER_RE.test(l))
          : index.unlockedLayers.find(l => l !== "0" && l.toLowerCase() !== "defpoints");
        args[key] = match ?? "0";
      } else if (widget === "linetype") {
        args[key] = "Continuous";
      } else {
        const minLen = num(rawProp.minLength) ?? 1;
        const maxLen = num(rawProp.maxLength) ?? 64;
        const base = "TEST".repeat(Math.max(1, Math.ceil(minLen / 4)));
        args[key] = base.slice(0, Math.max(minLen, Math.min(maxLen, 8)));
      }
    } else if (type === "array") {
      const items = isRec(rawProp.items) ? rawProp.items : null;
      if (items && Array.isArray(items.enum) && items.enum.length > 0) {
        args[key] = [items.enum[0]];
      } else {
        args[key] = [];
      }
    }
  }

  return { args, pickedBoundary, pickedHandles };
}

function logMessagesOf(raw: BranchExecRawOutput): string[] {
  if (!Array.isArray(raw.log)) return [];
  const out: string[] = [];
  for (const item of raw.log) {
    if (typeof item === "string" && item.trim()) out.push(item.trim());
    else if (isRec(item) && typeof item.message === "string" && item.message.trim()) {
      out.push(item.message.trim());
    }
  }
  return out;
}

function diagnosticMessagesOf(raw: BranchExecRawOutput): string[] {
  if (!Array.isArray(raw.diagnostics)) return [];
  const out: string[] = [];
  for (const item of raw.diagnostics) {
    if (typeof item === "string" && item.trim()) out.push(item.trim());
    else if (isRec(item) && typeof item.message === "string" && item.message.trim()) {
      const prefix = typeof item.file === "string" && item.file ? `${item.file}(${item.line ?? 0}): ` : "";
      const code = typeof item.code === "string" && item.code ? `${item.code}: ` : "";
      out.push(`${prefix}${code}${item.message.trim()}`);
    }
  }
  return out;
}

function normalizeDelta(raw?: Partial<BranchExecDelta>): BranchExecDelta {
  const clean = (arr: unknown): string[] =>
    Array.isArray(arr) ? arr.filter((x): x is string => typeof x === "string" && x.length > 0) : [];
  return {
    created: clean(raw?.created),
    updated: clean(raw?.updated),
    erased: clean(raw?.erased),
  };
}

function elementPoints(el: BranchExecElement): { points: Point2[]; hasNonFinite: boolean } {
  const out: Point2[] = [];
  let hasNonFinite = false;
  const collect = (pair: unknown) => {
    if (!Array.isArray(pair) || pair.length < 2) return;
    const x = num(pair[0]);
    const y = num(pair[1]);
    if (x === undefined || y === undefined) {
      hasNonFinite = true;
      return;
    }
    out.push([x, y]);
  };
  if (Array.isArray(el.points)) {
    for (const p of el.points) collect(p);
  }
  if (!out.length && Array.isArray(el.preview_outline)) {
    for (const p of el.preview_outline) collect(p);
  }
  if (!out.length && el.center !== undefined) collect(el.center);
  if (!out.length && el.position !== undefined) collect(el.position);
  return { points: out, hasNonFinite };
}

function boundaryCheckPoints(el: BranchExecElement): { points: Point2[]; hasNonFinite: boolean } {
  const type = el.type ?? "";
  if (type === "Circle" || type === "Arc") {
    if (el.center !== undefined) {
      const c = parsePoint(el.center);
      return c ? { points: [c], hasNonFinite: false } : { points: [], hasNonFinite: true };
    }
  }
  if (type === "BlockReference" || type === "DBPoint") {
    const out: Point2[] = [];
    let hasNonFinite = false;
    if (el.position !== undefined) {
      const p = parsePoint(el.position);
      if (p) out.push(p);
      else hasNonFinite = true;
    }
    if (Array.isArray(el.preview_outline)) {
      for (const raw of el.preview_outline) {
        const p = parsePoint(raw);
        if (p) out.push(p);
        else hasNonFinite = true;
      }
    }
    return { points: out, hasNonFinite };
  }
  return elementPoints(el);
}

function entityChangedFromSeed(el: BranchExecElement, seed: SeedEntity): boolean {
  const eps = 1e-4;
  if (typeof el.layer === "string" && el.layer.toLowerCase() !== seed.layerLower) return true;
  if (typeof el.text === "string" && seed.text !== undefined && el.text !== seed.text) return true;
  if (num(el.radius) !== undefined && seed.radius !== undefined && Math.abs(el.radius! - seed.radius) > eps) return true;
  if (num(el.rotation) !== undefined && seed.rotation !== undefined) {
    const diff = Math.abs(el.rotation! - seed.rotation) % (2 * Math.PI);
    const angDiff = Math.min(diff, 2 * Math.PI - diff);
    if (angDiff > eps) return true;
  }
  if (Array.isArray(el.scale) && seed.scale) {
    for (let i = 0; i < Math.min(el.scale.length, seed.scale.length); i++) {
      if (Math.abs((num(el.scale[i]) ?? 1) - seed.scale[i]!) > eps) return true;
    }
  }
  const elColor = typeof el.color === "string" && el.color.length > 0 ? el.color.toLowerCase() : undefined;
  const effElColor = elColor === "#ffffff" ? undefined : elColor;
  if (effElColor !== undefined && effElColor !== seed.colorHex) return true;
  if (typeof el.linetype === "string" && el.linetype.toLowerCase() !== "bylayer") return true;
  if (Array.isArray(el.attributes) && el.attributes.length > 0) return true;

  if ((el.type === "Circle" || el.type === "Arc") && el.center !== undefined) {
    const c = parsePoint(el.center);
    if (c) {
      const [bx, by] = seed.center;
      if (Math.hypot(c[0] - bx, c[1] - by) > eps) return true;
      return false;
    }
  }

  const { points } = elementPoints(el);
  if (points.length > 0) {
    const afterBox = bboxOf(points, 0)!;
    const [ax, ay] = boxCenter(afterBox);
    const [bx, by] = seed.center;
    if (Math.hypot(ax - bx, ay - by) > eps) return true;
    if (Math.abs((afterBox.maxX - afterBox.minX) - (seed.bbox.maxX - seed.bbox.minX)) > eps) return true;
    if (Math.abs((afterBox.maxY - afterBox.minY) - (seed.bbox.maxY - seed.bbox.minY)) > eps) return true;
    if (points.length === seed.points.length) {
      for (let i = 0; i < points.length; i++) {
        if (Math.hypot(points[i]![0] - seed.points[i]![0], points[i]![1] - seed.points[i]![1]) > eps) return true;
      }
    }
  }
  return false;
}

function asksForExteriorPlacement(description: string): boolean {
  return /\b(?:outside\s+(?:the\s+)?(?:drawing|right\s+edge|boundary)|to\s+the\s+right\s+of\s+(?:the\s+)?(?:original\s+)?drawing|next\s+to\s+(?:the\s+)?(?:original\s+)?drawing|padded\s+convex\s+hull)\b/i
    .test(description);
}

function asksForInteriorBoundary(description: string): boolean {
  if (asksForExteriorPlacement(description)) return false;
  return /\b(?:inside|within)\s+(?:the\s+)?(?:largest\s+closed\s+)?(?:site\s+|roof\s+|picked\s+)?(?:boundary|polyline|outline|perimeter|roof|polygon)\b|\b(?:boundary|polyline|outline|perimeter|roof|polygon)\b[\s\S]{0,160}\b(?:inside|within)\s+it\b|\binto\s+(?:a\s+)?(?:[a-z0-9-]+\s+){0,3}maze\b|\binward\s+setback\b/i
    .test(description);
}

function clip(text: string, max = 320): string {
  const clean = text.replace(/\s+/g, " ").trim();
  return clean.length <= max ? clean : clean.slice(0, max - 3) + "...";
}

/** Pure evaluator: turns an emulator run outcome into a pass/fail/skip verification verdict. */
export function evaluateBranchExecOutput(input: {
  manifest: BranchManifest;
  description: string;
  drawingSeed: Record<string, unknown>;
  drawing: "project" | "fixture";
  synthesized: SynthesizedTestArgs;
  runnerOutcome: BranchExecRunnerOutcome;
  seedIndex?: SeedIndex;
}): BranchExecVerifyOutcome {
  const { manifest, description, drawingSeed, drawing, synthesized, runnerOutcome } = input;
  const emptyDelta: BranchExecDelta = { created: [], updated: [], erased: [] };

  if (runnerOutcome.status === "unavailable") {
    if (runnerOutcome.code === "not_configured") {
      return { status: "skipped", reason: "not_configured", ms: runnerOutcome.ms, drawing };
    }
    if (runnerOutcome.code === "timeout") {
      const diag = "Tool timed out during execution verification; check for infinite loops or O(N^2) scans and honor Ctx.Cancel.";
      return {
        status: "failed",
        code: "timeout",
        ms: runnerOutcome.ms,
        drawing,
        delta: emptyDelta,
        diagnostics: [diag],
        message: `V20: execution verification failed (timeout): ${diag}`,
      };
    }
    const diag = `Execution verifier failed (${runnerOutcome.code}).`;
    return {
      status: "failed",
      code: "emulator_error",
      ms: runnerOutcome.ms,
      drawing,
      delta: emptyDelta,
      diagnostics: [diag],
      message: `V20: execution verification failed (emulator_error): ${diag}`,
    };
  }

  const out = runnerOutcome.output;
  const ms = num(out.ms) ?? runnerOutcome.ms;
  const delta = normalizeDelta(out.delta);
  const elements = Array.isArray(out.elements) ? out.elements : [];
  const fidelity = Array.isArray(out.fidelity) ? out.fidelity : [];
  const logs = logMessagesOf(out);
  const diags = diagnosticMessagesOf(out);

  // FidelityOnly: branch-emulate skipped execution because the script referenced an allowlisted
  // AutoCAD type that the emulator does not yet model. Never falsely reject valid AutoCAD code.
  const isFidelitySkip =
    out.ok === true &&
    ms === 0 &&
    out.returned === null &&
    delta.created.length === 0 &&
    delta.updated.length === 0 &&
    delta.erased.length === 0 &&
    fidelity.some(f => f.code === "fidelity_limited" && typeof f.message === "string" && f.message.startsWith("not emulated:"));
  if (isFidelitySkip) {
    return { status: "skipped", reason: "fidelity_limited", ms, drawing };
  }

  // Runtime / emulator failure path
  if (out.ok !== true) {
    const errCode = typeof out.error === "string" ? out.error : "runtime_error";
    if (
      errCode === "unsupported_api" &&
      fidelity.some(f => f.code === "unsupported_api" && typeof f.message === "string" && f.message.includes("emulator does not provide"))
    ) {
      return { status: "skipped", reason: "unsupported_api", ms, drawing };
    }
    const combined = [...logs, ...diags];
    if (combined.some(line => /eOnLockedLayer|layer\s+'[^']+'\s+is\s+locked/i.test(line))) {
      const detail = combined.find(line => /eOnLockedLayer|locked/i.test(line)) ?? "Attempted to write to a locked layer.";
      const diag = `${clip(detail)} Skip locked layers using Leaf_LockedLayers / Leaf_UnlockedEntities before calling UpgradeOpen, TransformBy, or Erase.`;
      return {
        status: "failed",
        code: "locked_layer_violation",
        ms,
        drawing,
        delta,
        diagnostics: [diag],
        message: `V20: execution verification failed (locked_layer_violation): ${diag}`,
      };
    }
    if (errCode === "timeout") {
      const diag = "Tool exceeded execution timeout on test drawing; avoid O(N^2) loops and honor Ctx.Cancel.";
      return {
        status: "failed",
        code: "timeout",
        ms,
        drawing,
        delta,
        diagnostics: [diag],
        message: `V20: execution verification failed (timeout): ${diag}`,
      };
    }
    if (errCode === "emulator_cap_exceeded") {
      const diag = "Tool exceeded the entity/point safety cap during test execution; bound created entities cleanly.";
      return {
        status: "failed",
        code: "cap_exceeded",
        ms,
        drawing,
        delta,
        diagnostics: [diag],
        message: `V20: execution verification failed (cap_exceeded): ${diag}`,
      };
    }
    if (errCode === "prompt_required") {
      const diag = "Tool called interactive Editor prompts inside main.csx; declare manifest params, x-leaf-pick, or x-leaf-point instead.";
      return {
        status: "failed",
        code: "prompt_required",
        ms,
        drawing,
        delta,
        diagnostics: [diag],
        message: `V20: execution verification failed (prompt_required): ${diag}`,
      };
    }
    const detail = combined.length > 0 ? clip(combined.slice(0, 3).join("; ")) : `Tool failed with error '${errCode}'.`;
    return {
      status: "failed",
      code: "runtime_error",
      ms,
      drawing,
      delta,
      diagnostics: [detail],
      message: `V20: execution verification failed (runtime_error): ${detail}`,
    };
  }

  // Tool ran and returned ok === true. Verify the three C1 runtime invariants.
  const seedIndex = input.seedIndex ?? indexDrawingSeed(drawingSeed);
  const elementsByHandle = new Map<string, BranchExecElement>();
  for (const el of elements) {
    if (typeof el.handle === "string" && el.handle) {
      elementsByHandle.set(el.handle.toUpperCase(), el);
    }
  }

  // --- Fact 2: Locked layer is untouched ---
  const lockedViolations: string[] = [];
  for (const h of [...delta.updated, ...delta.erased]) {
    const upper = h.toUpperCase();
    if (seedIndex.lockedHandles.has(upper)) {
      const ent = seedIndex.entitiesByHandle.get(upper);
      lockedViolations.push(`handle ${upper} on locked layer '${ent?.layer ?? "unknown"}'`);
    }
  }
  for (const el of elements) {
    if (typeof el.layer === "string" && seedIndex.lockedLayers.has(el.layer.toLowerCase())) {
      lockedViolations.push(`entity ${el.handle ?? "(new)"} written on locked layer '${el.layer}'`);
    }
  }
  if (lockedViolations.length > 0) {
    const sample = [...new Set(lockedViolations)].slice(0, 5).join(", ");
    const diag = `Tool modified, erased, or created entities on locked layers (${sample}). Use Leaf_LockedLayers / Leaf_UnlockedEntities and never unlock or mutate locked layers.`;
    return {
      status: "failed",
      code: "locked_layer_violation",
      ms,
      drawing,
      delta,
      diagnostics: [diag],
      message: `V20: execution verification failed (locked_layer_violation): ${diag}`,
    };
  }

  // --- Fact 1: Something was created or mutated ---
  const writesExpected = Array.isArray(manifest.capabilities) && manifest.capabilities.includes("drawing.write");
  if (writesExpected) {
    const createdOrErased = delta.created.length > 0 || delta.erased.length > 0;
    if (!createdOrErased) {
      if (delta.updated.length === 0) {
        const diag = "Tool ran without throwing, but made zero drawing changes (created=0, updated=0, erased=0). Check layer filters, entity selection, and tr.Commit().";
        return {
          status: "failed",
          code: "no_effect",
          ms,
          drawing,
          delta,
          diagnostics: [diag],
          message: `V20: execution verification failed (no_effect): ${diag}`,
        };
      }
      // Verify at least one updated entity actually moved or changed properties (not an identity no-op).
      let inspected = 0;
      let genuineMutations = 0;
      for (const h of delta.updated) {
        const upper = h.toUpperCase();
        const before = seedIndex.entitiesByHandle.get(upper);
        const after = elementsByHandle.get(upper);
        if (before && after) {
          inspected++;
          if (entityChangedFromSeed(after, before)) genuineMutations++;
        } else {
          // Output truncated or non-seed entity updated; count conservatively as mutated.
          genuineMutations++;
        }
      }
      if (inspected > 0 && genuineMutations === 0) {
        const diag = `Tool marked ${delta.updated.length} entit${delta.updated.length === 1 ? "y" : "ies"} updated, but produced zero geometric displacement or property changes (no-op transform). Verify transform vectors and Leaf_Place / Leaf_Translate targets.`;
        return {
          status: "failed",
          code: "no_effect",
          ms,
          drawing,
          delta,
          diagnostics: [diag],
          message: `V20: execution verification failed (no_effect): ${diag}`,
        };
      }
    }
  } else if (out.returned === null || out.returned === undefined) {
    const diag = "Read-only tool ran without throwing, but returned null/empty output. Return a JSON-serializable result object.";
    return {
      status: "failed",
      code: "no_effect",
      ms,
      drawing,
      delta,
      diagnostics: [diag],
      message: `V20: execution verification failed (no_effect): ${diag}`,
    };
  }

  // --- Fact 3: Coordinate sanity & boundary containment ---
  if (fidelity.some(f => f.code === "geometry_out_of_range")) {
    const note = fidelity.find(f => f.code === "geometry_out_of_range")?.message ?? "Entity has non-finite or out-of-range coordinates.";
    const diag = `${clip(note)} Check for division by zero, NaN, or backwards Matrix3d multiplication.`;
    return {
      status: "failed",
      code: "out_of_bounds",
      ms,
      drawing,
      delta,
      diagnostics: [diag],
      message: `V20: execution verification failed (out_of_bounds): ${diag}`,
    };
  }

  const seedBox = seedIndex.drawingBbox;
  const seedSpan = seedBox ? Math.max(seedBox.maxX - seedBox.minX, seedBox.maxY - seedBox.minY, 1) : 0;
  const seedCenter = seedBox ? boxCenter(seedBox) : null;
  const isFarOffOrigin = seedCenter !== null && Math.hypot(seedCenter[0], seedCenter[1]) > 5 * seedSpan;
  const maxAllowedBboxDist = Math.max(10 * seedSpan, 2000);

  for (const el of elements) {
    const { points, hasNonFinite } = elementPoints(el);
    if (hasNonFinite) {
      const diag = `Entity ${el.type ?? "Entity"} ${el.handle ?? ""} on layer '${el.layer ?? ""}' produced non-finite coordinates (NaN/Infinity).`;
      return {
        status: "failed",
        code: "out_of_bounds",
        ms,
        drawing,
        delta,
        diagnostics: [diag],
        message: `V20: execution verification failed (out_of_bounds): ${diag}`,
      };
    }
    if (isFarOffOrigin && seedBox && !ANNOTATION_TYPES.has(el.type ?? "")) {
      for (const [x, y] of points) {
        const dx = Math.max(seedBox.minX - x, 0, x - seedBox.maxX);
        const dy = Math.max(seedBox.minY - y, 0, y - seedBox.maxY);
        const dist = Math.hypot(dx, dy);
        if (dist > maxAllowedBboxDist) {
          const diag = `${el.type ?? "Entity"} (${el.handle ?? "new"}, layer '${el.layer ?? ""}') landed at (${x.toFixed(1)}, ${y.toFixed(1)}), ${dist.toFixed(1)} units away from the drawing extents (likely hardcoded (0,0) origin or backwards Matrix3d multiplication). Anchor geometry to actual drawing bounds or use Leaf_Place / Leaf_CopyPlace.`;
          return {
            status: "failed",
            code: "out_of_bounds",
            ms,
            drawing,
            delta,
            diagnostics: [diag],
            message: `V20: execution verification failed (out_of_bounds): ${diag}`,
          };
        }
      }
    }
  }

  // Strict polygon containment when a boundary was picked (x-leaf-pick) OR the prompt explicitly
  // requires placing geometry inside the site/drawing boundary.
  const activeBoundary: Point2[] | null =
    synthesized.pickedBoundary && !asksForExteriorPlacement(description)
      ? synthesized.pickedBoundary
      : seedIndex.boundaryPolygon && asksForInteriorBoundary(description)
        ? seedIndex.boundaryPolygon
        : null;

  if (activeBoundary && activeBoundary.length >= 3) {
    const bBox = bboxOf(activeBoundary)!;
    const bDiag = Math.hypot(bBox.maxX - bBox.minX, bBox.maxY - bBox.minY);
    const tol = Math.max(1e-2, 0.002 * bDiag);
    let worstDist = 0;
    let worstDesc = "";
    let violatingElements = 0;
    const pickedHandleSet = new Set(synthesized.pickedHandles.map(h => h.toUpperCase()));

    for (const el of elements) {
      if (el.handle && pickedHandleSet.has(el.handle.toUpperCase())) continue;
      if (ANNOTATION_TYPES.has(el.type ?? "")) continue;
      if (typeof el.layer === "string" && ANNOTATION_LAYER_RE.test(el.layer)) continue;
      const { points } = boundaryCheckPoints(el);
      let elMax = 0;
      let elPt: Point2 | null = null;
      for (const pt of points) {
        const d = distanceOutsidePolygon(pt[0], pt[1], activeBoundary);
        if (d > elMax) {
          elMax = d;
          elPt = pt;
        }
      }
      if (elMax > tol) {
        violatingElements++;
        if (elMax > worstDist && elPt) {
          worstDist = elMax;
          worstDesc = `${el.type ?? "Entity"} (${el.handle ?? "new"}, layer '${el.layer ?? ""}') at (${elPt[0].toFixed(2)}, ${elPt[1].toFixed(2)}) is ${elMax.toFixed(2)} units outside the boundary`;
        }
      }
    }
    if (violatingElements > 0) {
      const diag = `${violatingElements} entit${violatingElements === 1 ? "y" : "ies"} landed outside the boundary polygon (tolerance ${tol.toFixed(2)}; worst: ${worstDesc}). Clip or test every placed shape against the actual boundary polygon using Leaf_PointInPoly / Leaf_RectInPoly (respecting concave notches and corners).`;
      return {
        status: "failed",
        code: "boundary_violation",
        ms,
        drawing,
        delta,
        diagnostics: [diag],
        message: `V20: execution verification failed (boundary_violation): ${diag}`,
      };
    }
  }

  return {
    status: "pass",
    ms,
    drawing,
    delta,
    returned: out.returned,
  };
}

/** Default production runner: executes via in-process `branch-emulate` (`LEAF_BRANCH_EMULATE_BIN`). */
export async function defaultBranchExecRunner(req: BranchExecRunRequest): Promise<BranchExecRunnerOutcome> {
  const bin = process.env.LEAF_BRANCH_EMULATE_BIN;
  if (!bin || !bin.trim()) {
    return { status: "unavailable", code: "not_configured", ms: 0 };
  }
  const start = performance.now();
  const outcome: HostRunOutcome = await runHostRun(
    { target: "branch", files: req.files, args: req.args, drawing_seed: req.drawingSeed },
    { bin, timeoutMs: req.timeoutMs ?? 20_000 },
  );
  const ms = Math.round(performance.now() - start);
  if (outcome.status !== 200) {
    if (outcome.code === "host_run_timeout") return { status: "unavailable", code: "timeout", ms };
    if (outcome.code === "host_emulator_busy") return { status: "unavailable", code: "busy", ms };
    if (outcome.code === "host_run_bad_output") return { status: "unavailable", code: "bad_output", ms };
    return { status: "unavailable", code: "spawn_failed", ms };
  }
  try {
    const parsed = JSON.parse(outcome.body.toString("utf8")) as BranchExecRawOutput;
    if (!isRec(parsed) || typeof parsed.ok !== "boolean") {
      return { status: "unavailable", code: "bad_output", ms };
    }
    return { status: "ran", output: parsed, ms };
  } catch {
    return { status: "unavailable", code: "bad_output", ms };
  }
}

/** Run full S9 execution verification on a compiled Branch package. */
export async function branchExecVerify(input: BranchExecVerifyInput): Promise<BranchExecVerifyOutcome> {
  const drawing: "project" | "fixture" = input.drawingSeed ? "project" : "fixture";
  if (branchExecVerifyDisabled()) {
    return { status: "skipped", reason: "disabled", ms: 0, drawing };
  }
  const drawingSeed = input.drawingSeed ?? (STRESS_FIXTURE_DRAWING_SEED as Record<string, unknown>);
  const seedIndex = indexDrawingSeed(drawingSeed);
  const synthesized = synthesizeBranchTestArgs(input.manifest.params, drawingSeed, seedIndex);
  const runner = input.runner ?? testExecRunner ?? defaultBranchExecRunner;
  const runnerOutcome = await runner({
    packageName: input.packageName,
    files: input.files,
    args: synthesized.args,
    drawingSeed,
    timeoutMs: input.timeoutMs,
  });
  return evaluateBranchExecOutput({
    manifest: input.manifest,
    description: input.description,
    drawingSeed,
    drawing,
    synthesized,
    runnerOutcome,
    seedIndex,
  });
}

/**
 * Library Compose (audit F061 slice 5): a static, proposal-only check of a graph of library entries.
 *
 * Contract:
 * - Resolution runs only through a scoped handle from `forScope`: every ref and every dependency is read with
 *   `handle.inspect`, so nothing outside the caller's visible set is reachable. A node ref or a required
 *   dependency the caller cannot see returns Inspect's own frozen `unavailable` object, byte for byte, and names
 *   no hidden id.
 * - Every connection is checked port to port: both ports exist, and types, units and frames are equal.
 *   `drawing` means metres (and `drawing2` square metres) on Archicad and Revit. On AutoCAD a `drawing` <-> length
 *   link is a `missing` decision (`drawing_units`), never an automatic conversion.
 * - Nodes whose entries carry `lowers_to` are lowered into the existing `sdk:compose` graph and checked by
 *   `composeOperations` (schema, permission, cycle and preview checks).
 * - Never grants permission, writes, publishes or touches the drawing. Fails closed on malformed input. Bounded:
 *   input 8 KiB, 32 nodes, 64 connections, dependency depth 8, 128 resolved entries, result 8 KiB (optional
 *   fields dropped in a fixed order and listed in `omitted`, as registry.ts does).
 */
import { composeOperations } from "../composeOperations.js";
import { LIBRARY_INDEX_SHA256 } from "./index.generated.js";
import type { LibraryErrorResult, LibraryHandle } from "./registry.js";

export type ComposeHost = "autocad" | "archicad" | "revit";
type Permission = "drawing.read" | "drawing.write" | "file.read" | "file.write";
type UndoMode = "not-needed" | "host-transaction" | "compensating" | "unsupported";
type UndoVerified = "none" | "unit" | "emulator" | "native";
type DrawingEffect = "none" | "read" | "add" | "modify" | "delete";
type FileEffect = "none" | "read-local" | "write-local";

/** A project lock pin, supplied by the server from the tenant's lock file, never by the model. */
export interface LibraryLockPin {
  readonly version: string;
  readonly digest: string;
}

export interface LibraryComposeOptions {
  /** For a minimal proposal, omit optional edges unless requested as nodes or pinned. */
  readonly requiredOnly?: boolean;
  readonly lock?: { readonly entries: Readonly<Record<string, LibraryLockPin>> };
}

export interface LibraryComposeMissing {
  readonly path: string;
  readonly decision: "drawing_units" | "input";
}

export interface LibraryComposeResult {
  readonly valid: true;
  readonly order: readonly string[];
  readonly nodes?: readonly { readonly id: string; readonly ref: string; readonly digest: string }[];
  readonly required_permissions: readonly Permission[];
  readonly side_effects?: { readonly drawing: DrawingEffect; readonly files: FileEffect; readonly network: "none" };
  readonly undo: { readonly mode: UndoMode; readonly verified_on: UndoVerified };
  readonly missing: readonly LibraryComposeMissing[];
  readonly lock_proposal?: {
    readonly entries: Readonly<Record<string, { readonly version: string; readonly digest: string; readonly visibility: string }>>;
  };
  readonly lowered?: readonly string[];
  readonly preview?: readonly unknown[];
  readonly omitted?: readonly string[];
  readonly proposal_only: true;
  readonly library_index: string;
}

export interface LibraryComposeFailure {
  readonly valid: false;
  readonly path: string;
  readonly error: string;
  readonly fix?: string;
  readonly check?: "sdk:compose";
  readonly proposal_only: true;
  readonly library_index: string;
}

const MAX_INPUT_BYTES = 8192;
const MAX_RESULT_BYTES = 8192;
const MAX_NODES = 32;
const MAX_CONNECTIONS = 64;
const MAX_DEPENDENCY_DEPTH = 8;
const MAX_RESOLVED = 128;
const MAX_DEPENDENCIES = 16;
const MAX_LOCK_ENTRIES = 256;
const MAX_WALK_NODES = 4096;
const MAX_WALK_DEPTH = 16;
const MAX_REF = 96;

const ID = /^[a-z][a-z0-9-]*(?:\.[a-z0-9][a-z0-9-]*){1,5}$/;
const VERSION = /^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$/;
const REF = /^([a-z][a-z0-9.-]*)(?:@([0-9.]+))?$/;
const DIGEST = /^sha256:[0-9a-f]{64}$/;
const RANGE = /^(=|\^|~|>=)([0-9]+)\.([0-9]+)\.([0-9]+)(?: <([0-9]+)\.([0-9]+)\.([0-9]+))?$/;
/** Same node id grammar as composeOperations, so a lowered node keeps its id. */
const NODE_ID = /^[a-zA-Z][a-zA-Z0-9_]{0,39}$/;
const PORT = /^[a-z][a-z0-9_]{0,39}$/;
const ENDPOINT = /^([a-zA-Z][a-zA-Z0-9_]{0,39})\.([a-z][a-z0-9_]{0,39})$/;
const PORT_TYPE = /^[A-Z][A-Za-z0-9]{0,31}(?:\[\])?$/;

const HOSTS: ReadonlySet<string> = new Set(["autocad", "archicad", "revit"]);
const UNITS: ReadonlySet<string> = new Set([
  "none", "drawing", "drawing2", "mm", "cm", "m", "in", "ft", "deg", "m2", "m3", "W", "kW", "count",
]);
const FRAMES: ReadonlySet<string> = new Set(["none", "world", "site-lower-left", "entity-local"]);
const LENGTH_UNITS: ReadonlySet<string> = new Set(["mm", "cm", "m", "in", "ft"]);
const AREA_UNITS: ReadonlySet<string> = new Set(["m2"]);
export const PERMISSION_ORDER: readonly Permission[] = Object.freeze(["drawing.read", "drawing.write", "file.read", "file.write"] as const);
/** Strongest guarantee first; the composed undo is the weakest (highest index) mode present. */
const UNDO_RANK: readonly UndoMode[] = ["not-needed", "host-transaction", "compensating", "unsupported"];
const VERIFIED_RANK: readonly UndoVerified[] = ["none", "unit", "emulator", "native"];
const DRAWING_RANK: readonly DrawingEffect[] = ["none", "read", "add", "modify", "delete"];
const FILE_RANK: readonly FileEffect[] = ["none", "read-local", "write-local"];
const SCOPE_KEYS: ReadonlySet<string> = new Set(["tenant", "scope", "visibility"]);
const UNSAFE_KEYS: ReadonlySet<string> = new Set(["__proto__", "constructor", "prototype"]);
const INSPECT_FIELDS = ["ports", "side_effects", "dependencies", "lowers_to", "status"] as const;
/** Fixed order in which optional fields are dropped when a result exceeds MAX_RESULT_BYTES. */
const COMPOSE_DROP_ORDER = ["preview", "lowered", "lock_proposal", "side_effects", "nodes"] as const;

/** Same bytes as registry.ts, so a scope key is refused identically by Find, Inspect and Compose. */
const SCOPE_NOT_ALLOWED: LibraryErrorResult = Object.freeze({
  error: "scope_not_allowed",
  message: "Library scope comes from the signed-in session; remove tenant, scope and visibility.",
});

type Plain = Record<string, unknown>;

interface Port {
  readonly name: string;
  readonly type: string;
  readonly unit: string;
  readonly frame: string;
  readonly optional: boolean;
}

interface Resolved {
  readonly id: string;
  readonly version: string;
  readonly ref: string;
  readonly digest: string;
  readonly hosts: readonly string[];
  readonly permissions: readonly Permission[];
  readonly undo: { readonly mode: UndoMode; readonly verified_on: UndoVerified };
  readonly drawing: DrawingEffect;
  readonly files: FileEffect;
  readonly inputs: ReadonlyMap<string, Port>;
  readonly outputs: ReadonlyMap<string, Port>;
  readonly dependencies: readonly { readonly id: string; readonly range: string; readonly optional: boolean }[];
  readonly lowersTo?: string;
  readonly status: string;
}

interface ComposeNode {
  readonly id: string;
  readonly ref: string;
  readonly params: Plain;
}

interface Link {
  readonly from: string;
  readonly fromPort: string;
  readonly to: string;
  readonly toPort: string;
}

/** Thrown inside compose to return a refusal from any depth; never escapes `composeLibrary`. */
class Refusal {
  readonly result: LibraryComposeFailure | LibraryErrorResult;
  constructor(result: LibraryComposeFailure | LibraryErrorResult) {
    this.result = result;
  }
}

function isPlain(value: unknown): value is Plain {
  if (typeof value !== "object" || value === null || Array.isArray(value)) return false;
  const proto = Object.getPrototypeOf(value);
  return proto === Object.prototype || proto === null;
}

function reject(path: string, error: string, fix?: string): LibraryComposeFailure {
  return Object.freeze({ valid: false as const, path, error, ...(fix !== undefined ? { fix } : {}),
    proposal_only: true as const, library_index: LIBRARY_INDEX_SHA256 });
}

function jsonBytes(value: unknown): number {
  return Buffer.byteLength(JSON.stringify(value), "utf8");
}

/**
 * Bounded walk of model input: plain objects, arrays, strings, finite numbers, booleans and null only, no unsafe
 * keys, within node, depth and byte budgets. Returns the refusal, or undefined when the tree is acceptable.
 */
function walkInput(raw: unknown): LibraryComposeFailure | LibraryErrorResult | undefined {
  const stack: { value: unknown; depth: number }[] = [{ value: raw, depth: 0 }];
  let nodes = 0;
  let bytes = 0;
  while (stack.length > 0) {
    const { value, depth } = stack.pop()!;
    if (++nodes > MAX_WALK_NODES || depth > MAX_WALK_DEPTH) return reject("graph", "The proposal is nested too deeply.");
    if (value === null || typeof value === "boolean") bytes += 5;
    else if (typeof value === "number") {
      if (!Number.isFinite(value)) return reject("graph", "Numbers must be finite.");
      bytes += 24;
    } else if (typeof value === "string") bytes += value.length + 2;
    else if (Array.isArray(value)) {
      bytes += value.length + 2;
      for (const item of value) stack.push({ value: item, depth: depth + 1 });
    } else if (isPlain(value)) {
      const keys = Object.keys(value);
      bytes += keys.length + 2;
      for (const key of keys) {
        if (UNSAFE_KEYS.has(key)) return reject("graph", "Expected safe keys.");
        if (SCOPE_KEYS.has(key.toLowerCase())) return SCOPE_NOT_ALLOWED;
        bytes += key.length + 3;
        stack.push({ value: value[key], depth: depth + 1 });
      }
    } else {
      return reject("graph", "Expected a JSON object.");
    }
    if (bytes > MAX_INPUT_BYTES) return reject("graph", `Limit the proposal to ${MAX_INPUT_BYTES} bytes.`);
  }
  return undefined;
}

/** A detached plain copy of the model's proposal, or the refusal. Accepts the query JSON text or a parsed value. */
function detach(input: unknown): unknown {
  let value = input;
  if (typeof input === "string") {
    if (Buffer.byteLength(input, "utf8") > MAX_INPUT_BYTES) {
      throw new Refusal(reject("graph", `Limit the proposal to ${MAX_INPUT_BYTES} bytes.`));
    }
    try {
      value = JSON.parse(input, (key, item: unknown) => {
        if (typeof item === "number" && !Number.isFinite(item)) throw new Error("non-finite");
        if (UNSAFE_KEYS.has(key)) throw new Error("unsafe key");
        return item;
      });
    } catch {
      throw new Refusal(reject("graph", "Expected a JSON object with finite numbers and safe keys."));
    }
  }
  const refused = walkInput(value);
  if (refused) throw new Refusal(refused);
  return JSON.parse(JSON.stringify(value)) as unknown;
}

function onlyKeys(value: Plain, allowed: readonly string[]): boolean {
  return Object.keys(value).every(key => allowed.includes(key));
}

// Recipes may have no SDK lowering. Check the portable literal contract
// before counting a supplied value as a resolved input. Host-specific object
// schemas and ranges remain the responsibility of the corresponding adapter.
function checkLiteral(type: string, value: unknown, path: string): void {
  if (type.endsWith("[]") && Array.isArray(value)) {
    value.forEach((item, index) => checkLiteral(type.slice(0, -2), item, path + "[" + index + "]"));
    return;
  }
  const valid = type.endsWith("[]") ? false
    : type === "Integer" ? Number.isSafeInteger(value)
    : type === "Number" ? Number.isFinite(value)
    : type === "Boolean" ? typeof value === "boolean"
    : type === "String" ? typeof value === "string"
    : type === "Point" || type === "Rectangle" || type === "Polyline"
      ? isPlain(value) || Array.isArray(value)
      : value !== null;
  if (!valid) throw new Refusal(reject(path, "Expected " + type + ".", "Supply a matching literal or omit the input."));
}

function parseProposal(value: unknown): { host: ComposeHost; nodes: ComposeNode[]; links: Link[] } {
  if (!isPlain(value) || !onlyKeys(value, ["version", "host", "nodes", "connections"])) {
    throw new Refusal(reject("graph", "Compose accepts only version, host, nodes and connections."));
  }
  if (value.version !== 1) throw new Refusal(reject("version", "version must be 1."));
  if (typeof value.host !== "string" || !HOSTS.has(value.host)) {
    throw new Refusal(reject("host", "host must be autocad, archicad or revit."));
  }
  const host = value.host as ComposeHost;
  const rawNodes = value.nodes;
  if (!Array.isArray(rawNodes) || rawNodes.length < 1 || rawNodes.length > MAX_NODES) {
    throw new Refusal(reject("nodes", `nodes takes 1 to ${MAX_NODES} items.`));
  }
  const nodes: ComposeNode[] = [];
  const seen = new Set<string>();
  rawNodes.forEach((raw, index) => {
    if (!isPlain(raw) || !onlyKeys(raw, ["id", "ref", "params"])) {
      throw new Refusal(reject(`nodes[${index}]`, "Each node is {id, ref, params?}."));
    }
    if (typeof raw.id !== "string" || !NODE_ID.test(raw.id)) {
      throw new Refusal(reject(`nodes[${index}].id`, "A node id is a letter then up to 39 letters, digits or _."));
    }
    if (seen.has(raw.id)) throw new Refusal(reject(raw.id, "Duplicate node ID."));
    seen.add(raw.id);
    if (typeof raw.ref !== "string" || raw.ref.length === 0 || raw.ref.length > MAX_REF) {
      throw new Refusal(reject(`${raw.id}.ref`, "ref must be an id or id@version."));
    }
    const params = raw.params === undefined ? {} : raw.params;
    if (!isPlain(params)) throw new Refusal(reject(`${raw.id}.params`, "params is an object of input values."));
    for (const [key, item] of Object.entries(params)) {
      if (!PORT.test(key)) throw new Refusal(reject(`${raw.id}.inputs`, "params keys are input port names."));
      if (isPlain(item) && Object.hasOwn(item, "from")) {
        throw new Refusal(reject(`${raw.id}.inputs.${key}`, "params carry values; link ports with connections."));
      }
    }
    nodes.push({ id: raw.id, ref: raw.ref, params });
  });
  const rawLinks = value.connections === undefined ? [] : value.connections;
  if (!Array.isArray(rawLinks) || rawLinks.length > MAX_CONNECTIONS) {
    throw new Refusal(reject("connections", `connections takes at most ${MAX_CONNECTIONS} items.`));
  }
  const links: Link[] = rawLinks.map((raw, index) => {
    if (!isPlain(raw) || !onlyKeys(raw, ["from", "to"]) || typeof raw.from !== "string" || typeof raw.to !== "string") {
      throw new Refusal(reject(`connections[${index}]`, 'Each connection is {from: "a.port", to: "b.port"}.'));
    }
    const from = ENDPOINT.exec(raw.from);
    const to = ENDPOINT.exec(raw.to);
    if (!from) throw new Refusal(reject(`connections[${index}].from`, 'from must be "node.port".'));
    if (!to) throw new Refusal(reject(`connections[${index}].to`, 'to must be "node.port".'));
    return { from: from[1]!, fromPort: from[2]!, to: to[1]!, toPort: to[2]! };
  });
  return { host, nodes, links };
}

function parseLock(options: LibraryComposeOptions | undefined): ReadonlyMap<string, LibraryLockPin> {
  const pins = new Map<string, LibraryLockPin>();
  if (options === undefined) return pins;
  const lock = isPlain(options as unknown) ? (options as Plain).lock : undefined;
  if (lock === undefined) return pins;
  if (!isPlain(lock) || !isPlain(lock.entries) || Object.keys(lock.entries).length > MAX_LOCK_ENTRIES) {
    throw new Refusal(reject("lock", "The project lock is malformed."));
  }
  for (const [id, pin] of Object.entries(lock.entries)) {
    if (!ID.test(id) || !isPlain(pin) || typeof pin.version !== "string" || !VERSION.test(pin.version)
      || typeof pin.digest !== "string" || !DIGEST.test(pin.digest)) {
      throw new Refusal(reject("lock", "The project lock is malformed."));
    }
    pins.set(id, { version: pin.version, digest: pin.digest });
  }
  return pins;
}

function versionKey(version: string): [number, number, number] {
  const match = VERSION.exec(version);
  return match ? [Number(match[1]), Number(match[2]), Number(match[3])] : [-1, -1, -1];
}

function compare(a: readonly number[], b: readonly number[]): number {
  return (a[0]! - b[0]!) || (a[1]! - b[1]!) || (a[2]! - b[2]!);
}

/** The schema's small range grammar: `=`, `^`, `~`, `>=` and an optional exclusive upper bound. */
export function satisfiesRange(version: string, range: string): boolean {
  const match = RANGE.exec(range);
  if (!match || !VERSION.test(version)) return false;
  const v = versionKey(version);
  const low = [Number(match[2]), Number(match[3]), Number(match[4])];
  if (match[5] !== undefined && compare(v, [Number(match[5]), Number(match[6]), Number(match[7])]) >= 0) return false;
  const op = match[1];
  if (op === "=") return compare(v, low) === 0;
  if (compare(v, low) < 0) return false;
  if (op === ">=") return true;
  const upper = op === "~" ? [low[0]!, low[1]! + 1, 0]
    : low[0]! > 0 ? [low[0]! + 1, 0, 0] : low[1]! > 0 ? [0, low[1]! + 1, 0] : [0, 0, low[2]! + 1];
  return compare(v, upper) < 0;
}

function readPorts(value: unknown, at: string): Map<string, Port> {
  if (!Array.isArray(value) || value.length > 32) throw new Refusal(reject(at, "The entry's ports are malformed."));
  const ports = new Map<string, Port>();
  for (const raw of value) {
    if (!isPlain(raw) || typeof raw.name !== "string" || !PORT.test(raw.name) || ports.has(raw.name)
      || typeof raw.type !== "string" || !PORT_TYPE.test(raw.type)
      || typeof raw.unit !== "string" || !UNITS.has(raw.unit)
      || typeof raw.frame !== "string" || !FRAMES.has(raw.frame)) {
      throw new Refusal(reject(at, "The entry's ports are malformed."));
    }
    ports.set(raw.name, { name: raw.name, type: raw.type, unit: raw.unit, frame: raw.frame,
      optional: raw.optional === true });
  }
  return ports;
}

function rankOf<T extends string>(order: readonly T[], value: unknown, at: string): T {
  const index = order.indexOf(value as T);
  if (index < 0) throw new Refusal(reject(at, "The entry's declarations are malformed."));
  return order[index]!;
}

/** Reads an Inspect view into the fields Compose checks; fails closed if any required field is absent. */
function readView(view: Plain, at: string): Resolved {
  if (view.omitted !== undefined) throw new Refusal(reject(at, "The entry is too large to compose."));
  const ref = view.ref;
  if (typeof ref !== "string") throw new Refusal(reject(at, "The entry is malformed."));
  const split = ref.lastIndexOf("@");
  const id = ref.slice(0, split);
  const version = ref.slice(split + 1);
  const ports = view.ports;
  const effects = view.side_effects;
  const undo = view.undo;
  if (split <= 0 || !ID.test(id) || !VERSION.test(version) || typeof view.digest !== "string"
    || !DIGEST.test(view.digest) || !isPlain(ports) || !isPlain(effects) || !isPlain(undo)
    || effects.network !== "none" || !Array.isArray(view.hosts) || !Array.isArray(view.permissions)
    || typeof view.status !== "string") {
    throw new Refusal(reject(at, "The entry is malformed."));
  }
  const hosts = view.hosts.map(host => (isPlain(host) && typeof host.host === "string" ? host.host : ""));
  const permissions = view.permissions.map(permission => rankOf(PERMISSION_ORDER, permission, at));
  const rawDeps = view.dependencies ?? [];
  if (!Array.isArray(rawDeps) || rawDeps.length > MAX_DEPENDENCIES) {
    throw new Refusal(reject(`${at}.dependencies`, "The entry's dependencies are malformed."));
  }
  const dependencies = rawDeps.map(dep => {
    if (!isPlain(dep) || typeof dep.id !== "string" || !ID.test(dep.id) || typeof dep.range !== "string"
      || !RANGE.test(dep.range) || (dep.optional !== undefined && typeof dep.optional !== "boolean")) {
      throw new Refusal(reject(`${at}.dependencies`, "The entry's dependencies are malformed."));
    }
    return { id: dep.id, range: dep.range, optional: dep.optional === true };
  });
  const lowersTo = view.lowers_to;
  if (lowersTo !== undefined && (typeof lowersTo !== "string" || lowersTo.length > 64)) {
    throw new Refusal(reject(at, "The entry's lowering is malformed."));
  }
  return {
    id, version, ref, digest: view.digest, hosts, permissions,
    undo: { mode: rankOf(UNDO_RANK, undo.mode, at), verified_on: rankOf(VERIFIED_RANK, undo.verified_on, at) },
    drawing: rankOf(DRAWING_RANK, effects.drawing, at), files: rankOf(FILE_RANK, effects.files, at),
    inputs: readPorts(ports.inputs, at), outputs: readPorts(ports.outputs, at), dependencies,
    ...(lowersTo !== undefined ? { lowersTo } : {}), status: view.status,
  };
}

/** Unit agreement: equal, or `drawing_units` when AutoCAD must resolve drawing units, else a mismatch. */
function unitCheck(host: ComposeHost, from: string, to: string): "ok" | "drawing_units" | "mismatch" {
  if (from === to) return "ok";
  if (host !== "autocad") {
    const norm = (unit: string) => (unit === "drawing" ? "m" : unit === "drawing2" ? "m2" : unit);
    return norm(from) === norm(to) ? "ok" : "mismatch";
  }
  const drawingLink = (a: string, b: string) => (a === "drawing" && LENGTH_UNITS.has(b))
    || (a === "drawing2" && AREA_UNITS.has(b));
  return drawingLink(from, to) || drawingLink(to, from) ? "drawing_units" : "mismatch";
}

/** Map a composeOperations path ("node.arg...") onto the library port path ("node.inputs.arg..."). */
function sdkPath(path: string, lowered: ReadonlySet<string>): string {
  const match = /^([A-Za-z][A-Za-z0-9_]{0,39})\.([A-Za-z0-9_]+)(.*)$/.exec(path);
  return match && lowered.has(match[1]!) ? `${match[1]}.inputs.${match[2]}${match[3]}` : path;
}

/**
 * Compose library entries into a checked, proposal-only graph. `handle` is the caller's scoped handle from
 * `forScope`; `input` is the model's proposal (query JSON text or parsed value); `options.lock` is the project's
 * lock, supplied by the server.
 */
export function composeLibrary(
  handle: LibraryHandle,
  input: unknown,
  options?: LibraryComposeOptions,
): LibraryComposeResult | LibraryComposeFailure | LibraryErrorResult {
  try {
    return compose(handle, input, options);
  } catch (error) {
    if (error instanceof Refusal) return error.result;
    return reject("graph", "The proposal could not be checked.");
  }
}

function compose(
  handle: LibraryHandle,
  input: unknown,
  options: LibraryComposeOptions | undefined,
): LibraryComposeResult | LibraryComposeFailure {
  const { host, nodes, links } = parseProposal(detach(input));
  const pins = parseLock(options);
  const explicitIds = new Set(nodes.map(node => node.ref.split("@")[0]!));
  const cache = new Map<string, Resolved>();

  /** Inspect within the visible set; any Inspect error (including the uniform `unavailable`) is returned as is. */
  function inspect(ref: string, at: string, wantActive: boolean): Resolved {
    const cached = cache.get(ref);
    if (cached) return cached;
    if (cache.size >= MAX_RESOLVED) throw new Refusal(reject(at, `Compose resolves at most ${MAX_RESOLVED} entries.`));
    const view = handle.inspect({ ref, fields: [...INSPECT_FIELDS] });
    if ("error" in view) throw new Refusal(view as LibraryErrorResult);
    const resolved = readView(view as Plain, at);
    if (wantActive && resolved.status !== "active") {
      throw new Refusal(reject(at, "No active version is available; pin an exact version."));
    }
    if (!resolved.hosts.includes(host) && !resolved.hosts.includes("studio")) {
      throw new Refusal(reject(at, `${resolved.ref} does not run on ${host}.`));
    }
    cache.set(ref, resolved);
    return resolved;
  }

  /** Exact `id@version`, else the lock pin (digest must match), else the highest active version. */
  function resolve(id: string, version: string | undefined, at: string): Resolved {
    const pin = pins.get(id);
    if (version !== undefined) {
      const entry = inspect(`${id}@${version}`, at, false);
      if (pin && pin.version === version && pin.digest !== entry.digest) {
        throw new Refusal(reject(at, "The locked digest differs from the served entry.", "keep the pin and review"));
      }
      return entry;
    }
    if (pin) {
      const entry = inspect(`${id}@${pin.version}`, at, false);
      if (pin.digest !== entry.digest) {
        throw new Refusal(reject(at, "The locked digest differs from the served entry.", "keep the pin and review"));
      }
      return entry;
    }
    return inspect(id, at, true);
  }

  const chosen = new Map<string, Resolved>();
  function choose(entry: Resolved, at: string): void {
    const prior = chosen.get(entry.id);
    if (prior && prior.version !== entry.version) {
      throw new Refusal(reject(at, `${entry.id} resolves to both ${prior.version} and ${entry.version}.`));
    }
    chosen.set(entry.id, entry);
  }

  /** Transitive dependencies within the visible set; depth-bounded and cycle-checked. */
  function resolveDependencies(entry: Resolved, at: string, depth: number, trail: ReadonlySet<string>): void {
    for (const dep of entry.dependencies) {
      // Never filter a required edge or remove a node from the proposal.
      if (options?.requiredOnly && dep.optional && !explicitIds.has(dep.id) && !pins.has(dep.id)) continue;
      const path = `${at}.dependencies.${dep.id}`;
      if (depth + 1 > MAX_DEPENDENCY_DEPTH) {
        throw new Refusal(reject(`${at}.dependencies`, `Dependencies nest deeper than ${MAX_DEPENDENCY_DEPTH}.`));
      }
      if (trail.has(dep.id)) throw new Refusal(reject(path, "Dependency cycle."));
      let resolved: Resolved;
      try {
        resolved = resolve(dep.id, undefined, path);
      } catch (error) {
        if (dep.optional && error instanceof Refusal && "error" in error.result
          && error.result.error === "unavailable") continue;
        throw error;
      }
      if (!satisfiesRange(resolved.version, dep.range)) {
        throw new Refusal(reject(path, `${resolved.ref} does not satisfy ${dep.range}.`,
          "pin a version in range in the project lock"));
      }
      choose(resolved, path);
      resolveDependencies(resolved, path, depth + 1, new Set([...trail, dep.id]));
    }
  }

  // 1. Resolve every node and its dependencies inside the visible set.
  const entries = new Map<string, Resolved>();
  for (const node of nodes) {
    const match = REF.exec(node.ref);
    if (!match || !ID.test(match[1]!) || (match[2] !== undefined && !VERSION.test(match[2]))) {
      throw new Refusal(reject(`${node.id}.ref`, "ref must be an id or id@version."));
    }
    const entry = resolve(match[1]!, match[2], node.id);
    choose(entry, node.id);
    resolveDependencies(entry, node.id, 0, new Set([entry.id]));
    for (const [key, value] of Object.entries(node.params)) {
      const port = entry.inputs.get(key);
      const path = `${node.id}.inputs.${key}`;
      if (!port) throw new Refusal(reject(path, "Unknown input."));
      checkLiteral(port.type, value, path);
    }
    entries.set(node.id, entry);
  }

  // 2. Check every connection port to port.
  const missing: LibraryComposeMissing[] = [];
  const fed = new Map<string, Set<string>>(nodes.map(node => [node.id, new Set<string>()]));
  const upstream = new Map<string, Set<string>>(nodes.map(node => [node.id, new Set<string>()]));
  for (const [index, link] of links.entries()) {
    const source = entries.get(link.from);
    const target = entries.get(link.to);
    if (!source) throw new Refusal(reject(`connections[${index}].from`, "Unknown source node."));
    if (!target) throw new Refusal(reject(`connections[${index}].to`, "Unknown target node."));
    const fromPath = `${link.from}.outputs.${link.fromPort}`;
    const toPath = `${link.to}.inputs.${link.toPort}`;
    const out = source.outputs.get(link.fromPort);
    const into = target.inputs.get(link.toPort);
    if (!out) throw new Refusal(reject(fromPath, "Unknown output port."));
    if (!into) throw new Refusal(reject(toPath, "Unknown input port."));
    const node = nodes.find(item => item.id === link.to)!;
    if (fed.get(link.to)!.has(link.toPort) || Object.hasOwn(node.params, link.toPort)) {
      throw new Refusal(reject(toPath, "The input already has a value or a connection."));
    }
    fed.get(link.to)!.add(link.toPort);
    upstream.get(link.to)!.add(link.from);
    const label = `${link.from}.${link.fromPort}`;
    const sink = `${link.to}.${link.toPort}`;
    if (out.type !== into.type) {
      throw new Refusal(reject(toPath, `type mismatch: ${label} ${out.type} -> ${sink} ${into.type}`,
        "connect a port of the same type"));
    }
    const units = unitCheck(host, out.unit, into.unit);
    if (units === "mismatch") {
      throw new Refusal(reject(toPath, `unit mismatch: ${label} ${out.unit} -> ${sink} ${into.unit}`,
        "add a conversion entry or match units"));
    }
    if (out.frame !== into.frame) {
      throw new Refusal(reject(toPath, `frame mismatch: ${label} ${out.frame} -> ${sink} ${into.frame}`,
        "add an explicit frame transform or match frames"));
    }
    if (units === "drawing_units") missing.push({ path: toPath, decision: "drawing_units" });
  }
  for (const node of nodes) {
    for (const port of entries.get(node.id)!.inputs.values()) {
      if (!port.optional && !fed.get(node.id)!.has(port.name) && !Object.hasOwn(node.params, port.name)) {
        missing.push({ path: `${node.id}.inputs.${port.name}`, decision: "input" });
      }
    }
  }

  // Topological order, picked exactly as composeOperations picks it (first ready node in proposal order).
  const pending = new Map<string, Set<string>>([...upstream].map(([id, deps]) => [id, new Set(deps)]));
  const order: string[] = [];
  while (pending.size > 0) {
    const next = [...pending].find(([, deps]) => deps.size === 0);
    if (!next) {
      throw new Refusal(reject("nodes", "Cycle among unresolved nodes: " + [...pending.keys()].join(", ").slice(0, 240)));
    }
    order.push(next[0]);
    pending.delete(next[0]);
    for (const deps of pending.values()) deps.delete(next[0]);
  }

  // 4. Lower nodes with `lowers_to` whose every input comes from another lowered node, and run sdk:compose checks.
  const lowered = new Set<string>();
  for (const id of order) {
    if (entries.get(id)!.lowersTo !== undefined && [...upstream.get(id)!].every(source => lowered.has(source))) {
      lowered.add(id);
    }
  }
  let preview: readonly unknown[] | undefined;
  let loweredOrder: readonly string[] | undefined;
  if (lowered.size > 0) {
    const declared = new Set<Permission>();
    const graphNodes = nodes.filter(node => lowered.has(node.id)).map(node => {
      const entry = entries.get(node.id)!;
      for (const permission of entry.permissions) {
        if (permission === "drawing.read" || permission === "drawing.write") declared.add(permission);
      }
      const args: Plain = { ...node.params };
      for (const link of links) if (link.to === node.id) args[link.toPort] = { from: `${link.from}.${link.fromPort}` };
      return { id: node.id, op: entry.lowersTo!, args };
    });
    const checked = composeOperations(JSON.stringify({
      version: 1, host, units: "drawing",
      permissions: PERMISSION_ORDER.filter(permission => declared.has(permission)), nodes: graphNodes,
    }));
    if (!checked.valid) {
      return { ...reject(sdkPath(checked.path, lowered), checked.error), check: "sdk:compose" as const };
    }
    preview = checked.preview;
    loweredOrder = checked.order;
  }

  // 3. Union of permissions, strongest side effects, weakest undo, and the lock proposal.
  const all = [...chosen.values()];
  const permissions = new Set(all.flatMap(entry => entry.permissions));
  const undoMode = UNDO_RANK[Math.max(...all.map(entry => UNDO_RANK.indexOf(entry.undo.mode)))]!;
  const acting = all.filter(entry => entry.undo.mode !== "not-needed");
  const verified = VERIFIED_RANK[Math.min(...(acting.length > 0 ? acting : all)
    .map(entry => VERIFIED_RANK.indexOf(entry.undo.verified_on)))]!;
  const lockEntries: Record<string, { version: string; digest: string; visibility: string }> = {};
  for (const entry of [...all].sort((a, b) => (a.id < b.id ? -1 : a.id > b.id ? 1 : 0))) {
    // Compose sees only the visible set; the server's lock writer records the exact private scope.
    lockEntries[entry.id] = { version: entry.version, digest: entry.digest,
      visibility: entry.id.startsWith("leaf.") ? "public" : "private" };
  }
  const result: Record<string, unknown> = {
    valid: true, order,
    nodes: nodes.map(node => ({ id: node.id, ref: entries.get(node.id)!.ref, digest: entries.get(node.id)!.digest })),
    required_permissions: PERMISSION_ORDER.filter(permission => permissions.has(permission)),
    side_effects: {
      drawing: DRAWING_RANK[Math.max(...all.map(entry => DRAWING_RANK.indexOf(entry.drawing)))]!,
      files: FILE_RANK[Math.max(...all.map(entry => FILE_RANK.indexOf(entry.files)))]!,
      network: "none",
    },
    undo: { mode: undoMode, verified_on: verified },
    missing,
    lock_proposal: { entries: lockEntries },
    ...(loweredOrder !== undefined ? { lowered: loweredOrder } : {}),
    ...(preview !== undefined ? { preview } : {}),
  };
  const tail = { proposal_only: true, library_index: LIBRARY_INDEX_SHA256 };
  const omitted: string[] = [];
  for (const field of COMPOSE_DROP_ORDER) {
    if (jsonBytes({ ...result, ...(omitted.length > 0 ? { omitted } : {}), ...tail }) <= MAX_RESULT_BYTES) break;
    if (field in result) { delete result[field]; omitted.push(field); }
  }
  const final = { ...result, ...(omitted.length > 0 ? { omitted } : {}), ...tail };
  if (jsonBytes(final) > MAX_RESULT_BYTES) return reject("graph", "The composed result exceeds 8 KiB; split the graph.");
  return final as unknown as LibraryComposeResult;
}

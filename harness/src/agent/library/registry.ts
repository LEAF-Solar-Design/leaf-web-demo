/**
 * Library registry core (audit F061 slice 2, A06): Find and Inspect over the public index plus one tenant's
 * private entries.
 *
 * Contract:
 * - Scope is filtered first. `forScope` builds the visible arrays once; ranking, alias matching, totals, cursors
 *   and the choice of error only ever see them. No unfiltered list is reachable from a handle.
 * - An id the caller cannot see and an id that does not exist share one map-miss path and one frozen response.
 * - Integrity: every entry's digest is recomputed with the generator's canonical JSON (sorted keys, no digest,
 *   no lifecycle fields, no source revisions); a mismatch or a malformed record is excluded and counted for the
 *   server-only audit callback, never thrown and never exposed on the handle.
 * - Provenance: private entries arrive as a set the server loaded for `ownerTenantId`; a set owned by another
 *   tenant throws, and a firm entry is admitted only for its owning firm.
 * - Inputs are bounded (goal 256 chars, ref 96 chars, 4 typed inputs) and fail closed with a typed error;
 *   Find and Inspect results are capped at 8 KiB. Any tenant, scope or visibility key from the model is refused.
 */
import { createHash } from "node:crypto";
import { LIBRARY_INDEX, LIBRARY_INDEX_SHA256, type LibraryEntry, type LibraryHost } from "./index.generated.js";

/** Built by the server from the authenticated session, never from model arguments. */
export interface LibraryScope {
  readonly tenantId: string;
  readonly projectIds: readonly string[];
}

export type LibraryErrorCode =
  | "unavailable" | "stale_cursor" | "invalid_input" | "scope_not_allowed" | "revoked" | "version_unavailable";

export interface LibraryErrorResult {
  readonly error: LibraryErrorCode;
  readonly message: string;
  readonly ref?: string;
  readonly replaced_by?: string;
  readonly versions?: readonly string[];
}

/** Optional hit fields may be dropped (in FIND_DROP_ORDER, listed in the page's `omitted`) to hold the 8 KiB cap. */
export interface LibraryFindHit {
  readonly ref: string;
  readonly kind: LibraryEntry["kind"];
  readonly title?: string;
  readonly purpose?: string;
  readonly why?: readonly string[];
  readonly missing_inputs?: readonly string[];
  readonly limits?: string;
  readonly verified: LibraryEntry["verification"]["state"];
  readonly fast_path: boolean;
}

export interface LibraryFindPage {
  readonly results: readonly LibraryFindHit[];
  readonly total: number;
  readonly next_cursor?: string;
  readonly omitted?: readonly string[];
  readonly reference_only: true;
  readonly library_index: string;
}

export interface LibraryFindGap {
  readonly results: readonly never[];
  readonly gap: { readonly unmatched: readonly string[]; readonly next: "author_tool" };
  readonly reference_only: true;
  readonly library_index: string;
}

export type LibraryInspectView = Readonly<Record<string, unknown>> & { readonly ref: string; readonly digest: string };

/** Reachable from the handle, so it describes the visible set only. */
export interface LibraryScopeStats {
  /** Entries this scope can see. */
  readonly visible: number;
}

/**
 * Server-only admission counts, delivered to the loader's `audit` callback and never reachable from a handle,
 * a Find result or an Inspect result.
 */
export interface LibraryAdmissionCounts {
  /** Entries dropped because they were oversized, malformed or their digest did not match their content. */
  readonly excluded_integrity: number;
  /** Private entries outside this scope (another firm, an ungranted project, a public claim, a duplicate, overflow). */
  readonly excluded_scope: number;
}

/** The tenant's own firm and project records, loaded by the server for the tenant that owns them. */
export interface LibraryPrivateSet {
  readonly ownerTenantId: string;
  readonly entries: readonly unknown[];
}

export type LibraryScopeErrorCode = "library_scope_invalid" | "library_private_set_invalid" | "library_owner_mismatch";

/** Thrown by `forScope` for a malformed scope or a private set that does not belong to the scope's tenant. */
export class LibraryScopeError extends Error {
  readonly code: LibraryScopeErrorCode;
  constructor(code: LibraryScopeErrorCode) {
    super(code);
    this.name = "LibraryScopeError";
    this.code = code;
  }
}

export interface LibraryHandle {
  find(input: unknown): LibraryFindPage | LibraryFindGap | LibraryErrorResult;
  inspect(input: unknown): LibraryInspectView | LibraryErrorResult;
  projectStandard(goal: string, host: string): string | undefined;
  readonly stats: LibraryScopeStats;
}

const MAX_GOAL = 256;
const MAX_REF = 96;
const MAX_INPUTS = 4;
const PAGE = 5;
const MAX_PAGES = 4;
const MAX_CURSOR = 256;
const MAX_RESULT_BYTES = 8192;
const MAX_PRIVATE = 2048;
const MAX_ENTRY_BYTES = 64 * 1024;
const MAX_PROJECTS = 256;
const MAX_SCAN_NODES = 512;
const MAX_SCAN_DEPTH = 8;
const MAX_CANONICAL_DEPTH = 64;
const MAX_ENTRY_NODES = 4096;
const MAX_PERMISSIONS = 4;

const UNAVAILABLE: LibraryErrorResult = Object.freeze({
  error: "unavailable", message: "No accessible library entry matches that reference.",
});
const STALE_CURSOR: LibraryErrorResult = Object.freeze({
  error: "stale_cursor", message: "That cursor does not belong to this search; run the search again without it.",
});
const SCOPE_NOT_ALLOWED: LibraryErrorResult = Object.freeze({
  error: "scope_not_allowed",
  message: "Library scope comes from the signed-in session; remove tenant, scope and visibility.",
});

const LIFECYCLE_KEYS = new Set(["status", "replaced_by", "verification", "known_failures"]);
const SCOPE_KEYS = new Set(["tenant", "scope", "visibility"]);
const ENTRY_KEYS = new Set([
  "schema", "id", "version", "aliases", "keywords", "title", "purpose", "avoid_when", "guidance", "kind",
  "backlog_ids", "ports", "tolerances", "dependencies", "lowers_to", "hosts", "side_effects", "permissions", "undo",
  "cost", "sources", "license", "digest", "examples", "fixtures", "previews", "known_failures", "fast_path", "owner",
  "verification", "visibility", "status", "replaced_by",
]);
const HOSTS: ReadonlySet<string> = new Set(["autocad", "archicad", "revit", "studio"]);
const KINDS: ReadonlySet<string> = new Set(["ui", "geometry", "host-adapter", "calc", "asset", "data", "recipe"]);
const UNITS: ReadonlySet<string> = new Set([
  "none", "drawing", "drawing2", "mm", "cm", "m", "in", "ft", "deg", "mdeg", "m2", "m3", "W", "kW", "count",
]);
const STATUSES: ReadonlySet<string> = new Set(["active", "deprecated", "revoked"]);
const VERIFICATION_RANK: ReadonlyMap<string, number> = new Map([
  ["verified-native", 0], ["verified-emulator", 1], ["verified-unit-or-browser", 2],
  ["implemented-unverified", 3], ["partial", 4], ["not-started", 5],
]);
/** Same filler words as converseLoop's rankCatalog. */
const FILLER = new Set([
  "an", "and", "are", "can", "do", "find", "for", "from", "in", "is", "it", "me", "my",
  "of", "on", "or", "please", "search", "that", "the", "this", "to", "tool", "tools", "with",
]);
const INSPECT_DEFAULT = [
  "ports", "tolerances", "side_effects", "dependencies", "example", "avoid_when", "known_failures",
] as const;
const INSPECT_OPTIONAL = new Set<string>([
  ...INSPECT_DEFAULT, "title", "purpose", "aliases", "guidance", "fast_path", "cost", "license", "lowers_to", "status",
]);
/** Fixed order in which optional Inspect fields are dropped when a view exceeds MAX_RESULT_BYTES. */
const INSPECT_DROP_ORDER = [
  "guidance", "example", "known_failures", "dependencies", "tolerances", "avoid_when", "ports", "purpose", "title",
  "aliases", "license", "cost", "fast_path", "lowers_to", "side_effects", "status",
];
/** Fixed order in which optional hit fields are dropped from every Find hit when a page exceeds MAX_RESULT_BYTES. */
const FIND_DROP_ORDER = ["missing_inputs", "limits", "purpose", "why", "title"] as const;
const PERMISSIONS: ReadonlySet<string> = new Set(["drawing.read", "drawing.write", "file.read", "file.write"]);
const UNDO_MODES: ReadonlySet<string> = new Set(["not-needed", "host-transaction", "compensating", "unsupported"]);
const UNDO_VERIFIED: ReadonlySet<string> = new Set(["none", "unit", "emulator", "native"]);
const HOST_KEYS: ReadonlySet<string> = new Set(["host", "min", "max", "sdk", "status"]);
const HOST_STATUSES: ReadonlySet<string> = new Set(["implemented", "preview-only", "unrouted", "planned"]);
const MAX_VERSION = 32;

const ID = /^[a-z][a-z0-9-]*(?:\.[a-z0-9][a-z0-9-]*){1,5}$/;
const VERSION = /^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$/;
const REF = /^([a-z][a-z0-9.-]*)(?:@([0-9.]+))?$/;
const DIGEST = /^sha256:[0-9a-f]{64}$/;
const VISIBILITY =
  /^(?:public|firm:[a-z0-9][a-z0-9-]{0,39}|project:[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$/;
const PORT_TYPE = /^[A-Z][A-Za-z0-9]{0,31}(?:\[\])?$/;
const CONTROL = /[\u0000-\u001f]/;
const CURSOR = /^[A-Za-z0-9_-]{1,256}$/;
const SDK_RANGE = /^(?:=|\^|~|>=)[0-9]+\.[0-9]+\.[0-9]+(?: <[0-9]+\.[0-9]+\.[0-9]+)?$/;

type Plain = Record<string, unknown>;

function isPlain(value: unknown): value is Plain {
  if (typeof value !== "object" || value === null || Array.isArray(value)) return false;
  const proto = Object.getPrototypeOf(value);
  return proto === Object.prototype || proto === null;
}

/** Canonical JSON identical to Python json.dumps(sort_keys=True, separators=(",",":"), ensure_ascii=False). */
function canonicalJson(value: unknown, depth = 0): string {
  if (depth > MAX_CANONICAL_DEPTH) throw new RangeError("library_canonical_depth");
  if (value === null || typeof value === "boolean" || typeof value === "string") return JSON.stringify(value);
  if (typeof value === "number") {
    if (!Number.isFinite(value)) throw new RangeError("library_canonical_number");
    return JSON.stringify(value);
  }
  if (Array.isArray(value)) return "[" + value.map(item => canonicalJson(item, depth + 1)).join(",") + "]";
  if (isPlain(value)) {
    // Keys are emitted in sorted order directly; building a sorted object would let JS reorder integer-like keys.
    const keys = Object.keys(value).filter(key => value[key] !== undefined).sort();
    return "{" + keys.map(key => JSON.stringify(key) + ":" + canonicalJson(value[key], depth + 1)).join(",") + "}";
  }
  throw new TypeError("library_canonical_type");
}

function sha256Hex(text: string): string {
  return createHash("sha256").update(text, "utf8").digest("hex");
}

/** UTF-8 byte length of a result's JSON serialization (the 8 KiB result cap is in bytes). */
function jsonBytes(value: unknown): number {
  return Buffer.byteLength(JSON.stringify(value), "utf8");
}

function hex16(text: string): string {
  return sha256Hex(text).slice(0, 16);
}

/** The entry digest the Python generator writes: canonical JSON without digest, lifecycle and source revisions. */
export function canonicalDigest(entry: unknown): string {
  if (!isPlain(entry)) throw new TypeError("library_entry_not_object");
  const body: Plain = Object.create(null) as Plain;
  for (const key of Object.keys(entry)) {
    if (key !== "digest" && !LIFECYCLE_KEYS.has(key)) body[key] = entry[key];
  }
  if (Array.isArray(entry.sources)) {
    body.sources = entry.sources.map(source => {
      if (!isPlain(source)) return source;
      const copy: Plain = Object.create(null) as Plain;
      for (const key of Object.keys(source)) if (key !== "revision") copy[key] = source[key];
      return copy;
    });
  }
  return "sha256:" + sha256Hex(canonicalJson(body));
}

function text(value: unknown, max: number): value is string {
  return typeof value === "string" && value.length >= 1 && value.length <= max && !CONTROL.test(value);
}

function textList(value: unknown, min: number, maxItems: number, maxLength: number): boolean {
  return Array.isArray(value) && value.length >= min && value.length <= maxItems
    && value.every(item => text(item, maxLength));
}

function optional(entry: Plain, key: string, check: (value: unknown) => boolean): boolean {
  return entry[key] === undefined || check(entry[key]);
}

function portList(value: unknown): boolean {
  return Array.isArray(value) && value.length <= 32 && value.every(port => isPlain(port)
    && text(port.name, 40) && typeof port.type === "string" && PORT_TYPE.test(port.type)
    && typeof port.unit === "string" && UNITS.has(port.unit) && typeof port.frame === "string"
    && (port.optional === undefined || typeof port.optional === "boolean"));
}

/** `permissions`: unique schema enum values, at most MAX_PERMISSIONS. */
function permissionList(value: unknown): boolean {
  return Array.isArray(value) && value.length <= MAX_PERMISSIONS && new Set(value).size === value.length
    && value.every(item => typeof item === "string" && PERMISSIONS.has(item));
}

/** `undo`: exactly the schema's two fields, each from its enum. */
function undoRecord(value: unknown): boolean {
  if (!isPlain(value)) return false;
  const keys = Object.keys(value);
  return keys.length === 2 && keys.includes("mode") && keys.includes("verified_on")
    && typeof value.mode === "string" && UNDO_MODES.has(value.mode)
    && typeof value.verified_on === "string" && UNDO_VERIFIED.has(value.verified_on);
}

/** `hosts[]` item: only the schema's keys, a schema host and status, safe-integer min/max, sdk {name, range}. */
function hostRecord(value: unknown): boolean {
  if (!isPlain(value)) return false;
  for (const key of Object.keys(value)) if (!HOST_KEYS.has(key)) return false;
  const sdk = value.sdk;
  return typeof value.host === "string" && HOSTS.has(value.host)
    && typeof value.status === "string" && HOST_STATUSES.has(value.status)
    && (value.min === undefined || Number.isSafeInteger(value.min))
    && (value.max === undefined || Number.isSafeInteger(value.max))
    && (sdk === undefined || (isPlain(sdk) && Object.keys(sdk).length === 2 && text(sdk.name, 64)
      && typeof sdk.range === "string" && sdk.range.length <= 64 && SDK_RANGE.test(sdk.range)));
}

/** Structural check of the fields the registry reads; anything else malformed is caught by the digest. */
function wellFormed(entry: Plain): entry is Plain & LibraryEntry {
  for (const key of Object.keys(entry)) if (!ENTRY_KEYS.has(key)) return false;
  const ports = entry.ports;
  const verification = entry.verification;
  return entry.schema === "leaf.library-entry.v1"
    && typeof entry.id === "string" && entry.id.length <= MAX_REF && ID.test(entry.id)
    && typeof entry.version === "string" && entry.version.length <= MAX_VERSION && VERSION.test(entry.version)
    && text(entry.title, 64) && text(entry.purpose, 240)
    && textList(entry.avoid_when, 1, 6, 240)
    && optional(entry, "aliases", value => textList(value, 0, 8, 64))
    && optional(entry, "keywords", value => textList(value, 0, 24, 32))
    && optional(entry, "guidance", value => textList(value, 0, 4, 600))
    && typeof entry.kind === "string" && KINDS.has(entry.kind)
    && isPlain(ports) && portList(ports.inputs) && portList(ports.outputs)
    && Array.isArray(entry.hosts) && entry.hosts.length >= 1 && entry.hosts.length <= 4
    && entry.hosts.every(hostRecord)
    && isPlain(entry.side_effects) && permissionList(entry.permissions) && undoRecord(entry.undo) && isPlain(entry.cost)
    && Array.isArray(entry.sources) && entry.sources.length >= 1 && entry.sources.length <= 4
    && entry.sources.every(isPlain) && isPlain(entry.license)
    && typeof entry.digest === "string" && DIGEST.test(entry.digest)
    && optional(entry, "dependencies", value => Array.isArray(value) && value.length <= 16)
    && optional(entry, "examples", value => Array.isArray(value) && value.length <= 2)
    && optional(entry, "known_failures", value => Array.isArray(value) && value.length <= 16)
    && optional(entry, "fast_path", isPlain)
    && isPlain(verification) && typeof verification.state === "string" && VERIFICATION_RANK.has(verification.state)
    && typeof entry.visibility === "string" && VISIBILITY.test(entry.visibility)
    && typeof entry.status === "string" && STATUSES.has(entry.status)
    && optional(entry, "replaced_by", value => text(value, 120));
}

function deepFreeze(value: unknown): void {
  if (typeof value === "object" && value !== null) {
    for (const key of Object.keys(value)) deepFreeze((value as Plain)[key]);
    Object.freeze(value);
  }
}

/**
 * Bounded pre-serialisation walk: true only when `raw` is a tree of JSON values (plain objects, arrays, strings,
 * finite numbers, booleans, null) whose estimated serialised size stays within `maxBytes`. Stops at the first
 * node past the byte, node or depth budget, so an oversized record is refused before JSON.stringify runs.
 */
function withinSize(raw: unknown, maxBytes: number): boolean {
  const stack: { value: unknown; depth: number }[] = [{ value: raw, depth: 0 }];
  let bytes = 0;
  let nodes = 0;
  while (stack.length > 0) {
    const { value, depth } = stack.pop()!;
    if (++nodes > MAX_ENTRY_NODES || depth > MAX_CANONICAL_DEPTH) return false;
    if (value === null || value === undefined || typeof value === "boolean") bytes += 5;
    else if (typeof value === "number") {
      if (!Number.isFinite(value)) return false;
      bytes += 24;
    } else if (typeof value === "string") {
      bytes += value.length + 2;
    } else if (Array.isArray(value)) {
      bytes += value.length + 2;
      if (bytes > maxBytes) return false;
      for (const item of value) stack.push({ value: item, depth: depth + 1 });
    } else if (isPlain(value)) {
      const keys = Object.keys(value);
      bytes += keys.length + 2;
      if (bytes > maxBytes) return false;
      for (const key of keys) {
        bytes += key.length + 3;
        stack.push({ value: value[key], depth: depth + 1 });
      }
    } else {
      return false;
    }
    if (bytes > maxBytes) return false;
  }
  return true;
}

/** A detached, frozen, digest-checked copy, or undefined when the record is oversized, malformed or tampered. */
function admit(raw: unknown): LibraryEntry | undefined {
  let entry: LibraryEntry;
  try {
    if (!withinSize(raw, MAX_ENTRY_BYTES)) return undefined;
    const serialized = JSON.stringify(raw);
    if (typeof serialized !== "string" || serialized.length > MAX_ENTRY_BYTES) return undefined;
    const clone: unknown = JSON.parse(serialized);
    if (!isPlain(clone) || !wellFormed(clone) || canonicalDigest(clone) !== clone.digest) return undefined;
    entry = clone;
  } catch {
    return undefined;
  }
  deepFreeze(entry);
  return entry;
}

function versionKey(version: string): [number, number, number] {
  const match = VERSION.exec(version);
  return match ? [Number(match[1]), Number(match[2]), Number(match[3])] : [-1, -1, -1];
}

function compareVersionsDesc(a: LibraryEntry, b: LibraryEntry): number {
  const x = versionKey(a.version);
  const y = versionKey(b.version);
  return (y[0] - x[0]) || (y[1] - x[1]) || (y[2] - x[2]);
}

function words(value: string): string[] {
  return value.toLowerCase().split(/[^\p{L}\p{N}]+/u).filter(Boolean);
}

let publicCache: { readonly entries: readonly LibraryEntry[]; readonly excluded: number } | undefined;

/** Public index entries, digest-checked once per process. Only `visibility: "public"` is ever admitted here. */
export function standardTemplates() {
  return publicEntries().entries
    .filter(e => e.status === "active" && e.hosts.some(h => h.status === "implemented"))
    .map(e => ({ ref: e.id + "@" + e.version, title: e.title,
      hosts: e.hosts.filter(h => h.status === "implemented").map(h => h.host) }))
    .sort((a, b) => a.title.localeCompare(b.title));
}

function publicEntries(): { readonly entries: readonly LibraryEntry[]; readonly excluded: number } {
  if (publicCache) return publicCache;
  const entries: LibraryEntry[] = [];
  let excluded = 0;
  for (const raw of LIBRARY_INDEX.entries) {
    const entry = admit(raw);
    if (entry && entry.visibility === "public" && entry.id.startsWith("leaf.")) entries.push(entry);
    else excluded++;
  }
  publicCache = Object.freeze({ entries: Object.freeze(entries), excluded });
  return publicCache;
}

// Automatic suggestions are static documentation, never user text or private entries.
export function libraryHint(host: LibraryHost, task: string, surface: "prompt" | "search" = "prompt"): string {
  if (!task || task.length > (surface === "prompt" ? 4096 : 256)) return "";
  const terms = new Set(words(task));
  const cad = ["archicad", "autocad", "revit"];
  if (cad.some(name => terms.has(name) && name !== host)) return "";
  let contenders = 0;
  let best = 1;
  let winner: LibraryEntry | undefined;
  // A pinned older version remains inspectable, but cannot compete with its own upgrade.
  const compatible = new Map<string, LibraryEntry>();
  for (const entry of publicEntries().entries) {
    if (entry.status !== "active" ||
        !entry.hosts.some(h => h.host === host && h.status === "implemented")) continue;
    const prior = compatible.get(entry.id);
    if (!prior || compareVersionsDesc(entry, prior) < 0) compatible.set(entry.id, entry);
  }
  for (const entry of compatible.values()) {
    const hits = new Set(entry.keywords?.filter(k => terms.has(k) && !cad.includes(k) && !FILLER.has(k))).size;
    if (hits >= 2 && ++contenders > 1 && terms.has("or")) return "";
    if (hits > best) { best = hits; winner = entry; }
    else if (hits === best) winner = undefined;
  }
  // A native reference is useful for authoring even without a Studio
  // execution route. Never advertise it as an installed tool or change
  // eligibility for composition, search-only turns or project standards.
  if (!winner && !contenders && surface === "prompt" && host === "autocad" &&
      terms.has("csv") && (terms.has("block") || terms.has("blocks")) &&
      ["place", "insert", "placement", "placements"].some(word => terms.has(word)) &&
      !["or", "not", "never", "without", "avoid", "delete", "remove"].some(word => terms.has(word))) {
    const recipe = publicEntries().entries.find(e => e.id === "leaf.recipe.autocad.csv-placement" &&
      e.version === "1.1.0" && e.status === "active" && e.verification.state === "verified-native" &&
      e.hosts.some(h => h.host === host && h.status === "unrouted"));
    if (recipe) {
      const query = {ref: recipe.id + "@" + recipe.version, fields: ["guidance", "avoid_when", "known_failures"]};
      return "\n\nStudio reference only. No execution route. Test drawings only. Use Place blocks from CSV. Keep rows local.\ncatalog_search library:inspect:" +
        JSON.stringify(query);
    }
  }
  if (!winner) return "";
  const ref = winner.id + "@" + winner.version;
  if (surface === "search") {
    // Empty installed matches do not mean the public component is absent.
    const summary = "Public Studio library component found: " + ref + " (" + winner.title +
      "). The matches list only covers installed tools. Reference only.";
    const description = summary + " " + winner.purpose;
    return Buffer.byteLength(description) <= 512 ? description : Buffer.byteLength(summary) <= 512 ? summary : "";
  }
  const prefix = "\n\nSTUDIO LIBRARY (advisory only, " + host + ")\ncatalog_search library:inspect:" +
    JSON.stringify({ ref }) + "\n" + winner.title;
  const detail = prefix + "\n" + winner.purpose;
  return Buffer.byteLength(detail) <= 256 ? detail : Buffer.byteLength(prefix) <= 256 ? prefix : "";
}

function checkScope(scope: LibraryScope): { tenantId: string; projectIds: readonly string[] } {
  if (!isPlain(scope as unknown) || !text(scope.tenantId, 128) || !Array.isArray(scope.projectIds)
    || scope.projectIds.length > MAX_PROJECTS || !scope.projectIds.every(id => text(id, 64))) {
    throw new LibraryScopeError("library_scope_invalid");
  }
  return { tenantId: scope.tenantId, projectIds: [...new Set(scope.projectIds)].sort() };
}

/**
 * The private entries of a set the server loaded for `tenantId`. Fails closed (throws, nothing visible) when the
 * set is malformed or owned by any other tenant.
 */
function checkPrivateSet(privateSet: LibraryPrivateSet | undefined, tenantId: string): readonly unknown[] {
  if (privateSet === undefined) return [];
  if (!isPlain(privateSet as unknown) || typeof privateSet.ownerTenantId !== "string"
    || !Array.isArray(privateSet.entries)) {
    throw new LibraryScopeError("library_private_set_invalid");
  }
  if (privateSet.ownerTenantId !== tenantId) throw new LibraryScopeError("library_owner_mismatch");
  return privateSet.entries;
}

/**
 * A private entry is admitted only from its owner's set: `firm:<owner>` for the owning tenant, or a project the
 * scope grants (a project record is owned by the set's tenant by construction). Never public, never `leaf.*`.
 */
function privateVisible(entry: LibraryEntry, ownerTenantId: string, projects: ReadonlySet<string>): boolean {
  if (entry.id.startsWith("leaf.")) return false;
  if (entry.visibility === `firm:${ownerTenantId}`) return true;
  return entry.visibility.startsWith("project:") && projects.has(entry.visibility.slice("project:".length));
}

/** Refuses any tenant, scope or visibility key at any depth of model input. */
function scopeKeyIn(value: unknown): LibraryErrorResult | undefined {
  const stack: { value: unknown; depth: number }[] = [{ value, depth: 0 }];
  let seen = 0;
  while (stack.length > 0) {
    const { value: node, depth } = stack.pop()!;
    if (++seen > MAX_SCAN_NODES || depth > MAX_SCAN_DEPTH) return invalid("The request is nested too deeply.");
    if (Array.isArray(node)) {
      for (const item of node) stack.push({ value: item, depth: depth + 1 });
    } else if (typeof node === "object" && node !== null) {
      for (const key of Object.keys(node)) {
        if (SCOPE_KEYS.has(key.toLowerCase())) return SCOPE_NOT_ALLOWED;
        stack.push({ value: (node as Plain)[key], depth: depth + 1 });
      }
    }
  }
  return undefined;
}

function invalid(message: string): LibraryErrorResult {
  const error: LibraryErrorResult = { error: "invalid_input", message };
  return Object.freeze(error);
}

interface TypedPort { readonly type: string; readonly unit?: string }

interface FindQuery {
  readonly goal: string;
  readonly host?: LibraryHost;
  readonly inputs: readonly TypedPort[];
  readonly output?: TypedPort;
  readonly kind?: LibraryEntry["kind"];
  readonly cursor?: string;
}

function typedPort(value: unknown): TypedPort | undefined {
  if (!isPlain(value)) return undefined;
  for (const key of Object.keys(value)) if (key !== "type" && key !== "unit") return undefined;
  if (typeof value.type !== "string" || !PORT_TYPE.test(value.type)) return undefined;
  if (value.unit === undefined) return { type: value.type };
  if (typeof value.unit !== "string" || !UNITS.has(value.unit)) return undefined;
  return { type: value.type, unit: value.unit };
}

function parseFind(raw: unknown): FindQuery | LibraryErrorResult {
  if (!isPlain(raw)) return invalid("Find takes an object with a goal.");
  for (const key of Object.keys(raw)) {
    if (!["goal", "host", "inputs", "output", "kind", "cursor"].includes(key)) {
      return invalid("Find accepts only goal, host, inputs, output, kind and cursor.");
    }
  }
  const { goal, host, inputs, output, kind, cursor } = raw;
  if (typeof goal !== "string" || goal.length > MAX_GOAL || goal.trim().length === 0 || CONTROL.test(goal)) {
    return invalid(`goal must be 1 to ${MAX_GOAL} characters of plain text.`);
  }
  if (host !== undefined && (typeof host !== "string" || !HOSTS.has(host))) {
    return invalid("host must be autocad, archicad, revit or studio.");
  }
  if (kind !== undefined && (typeof kind !== "string" || !KINDS.has(kind))) return invalid("kind is not a library kind.");
  let typedInputs: TypedPort[] = [];
  if (inputs !== undefined) {
    if (!Array.isArray(inputs) || inputs.length > MAX_INPUTS) return invalid(`inputs takes at most ${MAX_INPUTS} items.`);
    const parsed = inputs.map(typedPort);
    if (parsed.some(item => item === undefined)) return invalid("Each input is {type, unit?} with a port type.");
    typedInputs = parsed as TypedPort[];
  }
  let typedOutput: TypedPort | undefined;
  if (output !== undefined) {
    typedOutput = typedPort(output);
    if (!typedOutput) return invalid("output is {type, unit?} with a port type.");
  }
  if (cursor !== undefined && (typeof cursor !== "string" || cursor.length > MAX_CURSOR)) return STALE_CURSOR;
  return {
    goal: goal.trim().toLowerCase().replace(/\s+/g, " "),
    ...(host !== undefined ? { host: host as LibraryHost } : {}),
    inputs: typedInputs,
    ...(typedOutput ? { output: typedOutput } : {}),
    ...(kind !== undefined ? { kind: kind as LibraryEntry["kind"] } : {}),
    ...(cursor !== undefined ? { cursor: cursor as string } : {}),
  };
}

function portMatches(port: LibraryEntry["ports"]["inputs"][number], want: TypedPort): boolean {
  return port.type === want.type && (want.unit === undefined || port.unit === want.unit);
}

interface Candidate {
  readonly entry: LibraryEntry;
  readonly names: ReadonlySet<string>;
  readonly words: ReadonlySet<string>;
  readonly labels: ReadonlySet<string>;
}

interface Ranked {
  readonly candidate: Candidate;
  readonly exact: boolean;
  readonly typed: boolean;
  readonly fast: boolean;
  readonly hits: number;
}

function describe(value: TypedPort): string {
  return value.unit === undefined ? value.type : `${value.type}/${value.unit}`;
}

/**
 * One handle per authenticated scope. `privateSet` is the tenant's own firm and project records, loaded by the
 * server for the tenant named in `ownerTenantId`; a set owned by another tenant throws `LibraryScopeError`.
 * Public entries come only from the generated index. `audit` (server-only) receives the admission counts, which
 * the handle never exposes.
 */
export function forScope(
  scope: LibraryScope,
  privateSet?: LibraryPrivateSet,
  audit?: (counts: LibraryAdmissionCounts) => void,
): LibraryHandle {
  const { tenantId, projectIds } = checkScope(scope);
  const supplied = checkPrivateSet(privateSet, tenantId);
  const ownerTenantId = tenantId;
  const projects = new Set(projectIds);
  const pub = publicEntries();
  let excludedIntegrity = pub.excluded;
  let excludedScope = 0;

  // The filtered set. Nothing outside it is kept anywhere the handle can reach.
  const visible: LibraryEntry[] = [...pub.entries];
  const labels = new Set(visible.map(entry => `${entry.id}@${entry.version}`));
  const privateDigests: string[] = [];
  supplied.forEach((raw, index) => {
    if (index >= MAX_PRIVATE) { excludedScope++; return; }
    const entry = admit(raw);
    if (!entry) { excludedIntegrity++; return; }
    const label = `${entry.id}@${entry.version}`;
    if (!privateVisible(entry, ownerTenantId, projects) || labels.has(label)) { excludedScope++; return; }
    labels.add(label);
    visible.push(entry);
    privateDigests.push(entry.digest);
  });

  const byId = new Map<string, LibraryEntry[]>();
  for (const entry of visible) {
    const versions = byId.get(entry.id);
    if (versions) versions.push(entry);
    else byId.set(entry.id, [entry]);
  }
  for (const versions of byId.values()) versions.sort(compareVersionsDesc);

  const candidates = new Map<LibraryEntry, Candidate>();
  for (const entry of visible) {
    const names = new Set([entry.id, ...(entry.aliases ?? [])].map(name => name.toLowerCase()));
    const labels = new Set([
      ...words(entry.title),
      ...(entry.aliases ?? []).flatMap(words), ...(entry.keywords ?? []).flatMap(words),
    ]);
    candidates.set(entry, { entry, names, labels, words: new Set([...labels, ...words(entry.purpose)]) });
  }

  const scopeDigest = hex16(canonicalJson({ p: projectIds, t: tenantId }));
  const indexDigest = hex16("rank2:" + LIBRARY_INDEX_SHA256 + ":" + [...privateDigests].sort().join(","));

  function mintCursor(offset: number, queryDigest: string): string {
    return Buffer.from(JSON.stringify({ o: offset, q: queryDigest, s: scopeDigest, i: indexDigest }), "utf8")
      .toString("base64url");
  }

  /** The offset a cursor carries, or undefined for any cursor not minted for this query, scope and index. */
  function readCursor(cursor: string, queryDigest: string): number | undefined {
    if (!CURSOR.test(cursor)) return undefined;
    let decoded: unknown;
    try { decoded = JSON.parse(Buffer.from(cursor, "base64url").toString("utf8")); } catch { return undefined; }
    if (!isPlain(decoded)) return undefined;
    const offset = decoded.o;
    if (typeof offset !== "number" || !Number.isInteger(offset) || offset < PAGE || offset >= PAGE * MAX_PAGES
      || offset % PAGE !== 0) return undefined;
    return cursor === mintCursor(offset, queryDigest) ? offset : undefined;
  }

  function choose(versions: readonly LibraryEntry[], query: FindQuery): LibraryEntry | undefined {
    const usable = versions.filter(entry => entry.status !== "revoked"
      && (query.host === undefined || entry.hosts.some(host => host.host === query.host))
      && (query.kind === undefined || entry.kind === query.kind));
    return usable.find(entry => entry.status === "active") ?? usable[0];
  }

  function rank(query: FindQuery, terms: readonly string[]): Ranked[] {
    const typedAsked = query.inputs.length > 0 || query.output !== undefined;
    const ranked: Ranked[] = [];
    for (const versions of byId.values()) {
      const entry = choose(versions, query);
      if (!entry) continue;
      const candidate = candidates.get(entry)!;
      const exact = candidate.names.has(query.goal);
      const typed = typedAsked
        && query.inputs.every(want => entry.ports.inputs.some(port => portMatches(port, want)))
        && (query.output === undefined || entry.ports.outputs.some(port => portMatches(port, query.output!)));
      const hits = terms.filter(term => candidate.words.has(term)).length;
      if (!exact && !typed && hits === 0) continue;
      ranked.push({ candidate, exact, typed, fast: entry.kind === "recipe" && entry.fast_path !== undefined, hits });
    }
    const verified = (entry: LibraryEntry) => VERIFICATION_RANK.get(entry.verification.state) ?? 9;
    // A lone word in prose ("ids" in a delete description, for example)
    // is weak evidence when another result matches several task terms.
    // Preserve exact references, labels, port queries and sparse searches.
    const strong = !typedAsked && ranked.some(row => row.hits >= 3);
    const relevant = strong ? ranked.filter(row => row.exact || row.hits > 1 ||
      row.candidate.entry.visibility !== "public" || !row.candidate.entry.id.startsWith("leaf.pieces.") ||
      terms.some(term => row.candidate.labels.has(term))) : ranked;
    return relevant.sort((a, b) =>
      Number(b.exact) - Number(a.exact) || Number(b.typed) - Number(a.typed) || Number(b.fast) - Number(a.fast)
      || b.hits - a.hits || verified(a.candidate.entry) - verified(b.candidate.entry)
      || (a.candidate.entry.id < b.candidate.entry.id ? -1 : a.candidate.entry.id > b.candidate.entry.id ? 1 : 0));
  }

  function hit(row: Ranked, query: FindQuery, termCount: number): LibraryFindHit {
    const entry = row.candidate.entry;
    const why: string[] = [];
    if (row.exact) why.push("exact id or alias");
    if (row.typed) why.push("inputs and output match");
    if (row.fast) why.push("exact-text fast path");
    if (row.hits > 0) why.push(`${row.hits} of ${termCount} goal words`);
    return {
      ref: `${entry.id}@${entry.version}`, kind: entry.kind, title: entry.title, purpose: entry.purpose, why,
      missing_inputs: entry.ports.inputs
        .filter(port => !port.optional && !query.inputs.some(want => portMatches(port, want)))
        .map(port => port.name),
      limits: entry.avoid_when[0] ?? "", verified: entry.verification.state, fast_path: entry.fast_path !== undefined,
    };
  }

  function find(input: unknown): LibraryFindPage | LibraryFindGap | LibraryErrorResult {
    const refused = scopeKeyIn(input);
    if (refused) return refused;
    const query = parseFind(input);
    if ("error" in query) return query;
    const queryDigest = hex16(canonicalJson({
      goal: query.goal, host: query.host ?? null, inputs: query.inputs, kind: query.kind ?? null,
      output: query.output ?? null,
    }));
    let offset = 0;
    if (query.cursor !== undefined) {
      const read = readCursor(query.cursor, queryDigest);
      if (read === undefined) return STALE_CURSOR;
      offset = read;
    }
    const terms = [...new Set(words(query.goal).filter(term => term.length > 1 && !FILLER.has(term)))];
    const ranked = rank(query, terms);
    if (ranked.length === 0) {
      // The gap names only which kinds of request went unmatched; it never echoes query text.
      const unmatched: string[] = ["goal"];
      for (const want of query.inputs) {
        if (!visible.some(entry => entry.ports.inputs.some(port => portMatches(port, want)))) {
          unmatched.push(`input:${describe(want)}`);
        }
      }
      if (query.output && !visible.some(entry => entry.ports.outputs.some(port => portMatches(port, query.output!)))) {
        unmatched.push(`output:${describe(query.output)}`);
      }
      return { results: [], gap: { unmatched, next: "author_tool" }, reference_only: true,
        library_index: LIBRARY_INDEX_SHA256 };
    }
    const results: { -readonly [K in keyof LibraryFindHit]: LibraryFindHit[K] }[] = ranked
      .slice(offset, offset + PAGE).map(row => ({ ...hit(row, query, terms.length) }));
    const next = offset + PAGE;
    const head = {
      results, total: ranked.length,
      ...(next < ranked.length && next < PAGE * MAX_PAGES ? { next_cursor: mintCursor(next, queryDigest) } : {}),
    };
    const tail = { reference_only: true as const, library_index: LIBRARY_INDEX_SHA256 };
    // Hold the 8 KiB cap: drop optional hit fields from every hit in a fixed order and name them in `omitted`.
    const omitted: string[] = [];
    for (const field of FIND_DROP_ORDER) {
      if (jsonBytes({ ...head, ...(omitted.length > 0 ? { omitted } : {}), ...tail }) <= MAX_RESULT_BYTES) {
        break;
      }
      for (const row of results) delete row[field];
      omitted.push(field);
    }
    return { ...head, ...(omitted.length > 0 ? { omitted } : {}), ...tail };
  }

  function inspect(input: unknown): LibraryInspectView | LibraryErrorResult {
    const refused = scopeKeyIn(input);
    if (refused) return refused;
    if (!isPlain(input)) return invalid("Inspect takes an object with a ref.");
    for (const key of Object.keys(input)) {
      if (key !== "ref" && key !== "fields") return invalid("Inspect accepts only ref and fields.");
    }
    const { ref, fields } = input;
    if (typeof ref !== "string" || ref.length === 0 || ref.length > MAX_REF) {
      return invalid(`ref must be an id or id@version of at most ${MAX_REF} characters.`);
    }
    const match = REF.exec(ref);
    if (!match || !ID.test(match[1]!) || (match[2] !== undefined && !VERSION.test(match[2]))) {
      return invalid("ref must be an id or id@version.");
    }
    let selected: readonly string[] = INSPECT_DEFAULT;
    if (fields !== undefined) {
      if (!Array.isArray(fields) || fields.length > INSPECT_OPTIONAL.size
        || !fields.every(field => typeof field === "string" && INSPECT_OPTIONAL.has(field))) {
        return invalid("fields lists Inspect field names only.");
      }
      selected = [...new Set(fields as string[])];
    }

    // One map-miss path for "not visible" and "does not exist": the map holds visible entries only.
    const versions = byId.get(match[1]!);
    if (versions === undefined) return UNAVAILABLE;
    const wanted = match[2];
    let entry: LibraryEntry | undefined;
    if (wanted !== undefined) {
      entry = versions.find(candidate => candidate.version === wanted);
      if (!entry) {
        const missing: LibraryErrorResult = { error: "version_unavailable", message: "That version is not available.",
          versions: versions.slice(0, 5).map(candidate => candidate.version) };
        return Object.freeze(missing);
      }
    } else {
      entry = versions.find(candidate => candidate.status === "active")
        ?? versions.find(candidate => candidate.status !== "revoked") ?? versions[0]!;
    }
    const label = `${entry.id}@${entry.version}`;
    if (entry.status === "revoked") {
      const revoked: LibraryErrorResult = { error: "revoked", message: "That library entry was revoked.", ref: label,
        ...(entry.replaced_by !== undefined ? { replaced_by: entry.replaced_by } : {}) };
      return Object.freeze(revoked);
    }

    const view: Plain = {
      ref: label, digest: entry.digest, kind: entry.kind, hosts: entry.hosts, permissions: entry.permissions,
      undo: entry.undo, verification: { state: entry.verification.state },
    };
    const source: Readonly<Record<string, unknown>> = {
      ports: entry.ports, tolerances: entry.tolerances, side_effects: entry.side_effects,
      dependencies: entry.dependencies, example: entry.examples?.[0], avoid_when: entry.avoid_when,
      known_failures: entry.known_failures?.slice(0, 3), title: entry.title, purpose: entry.purpose,
      aliases: entry.aliases, guidance: entry.guidance, fast_path: entry.fast_path, cost: entry.cost,
      license: entry.license, lowers_to: entry.lowers_to, status: entry.status,
    };
    for (const field of selected) if (source[field] !== undefined) view[field] = source[field];
    const tail = { reference_only: true, library_index: LIBRARY_INDEX_SHA256 };
    // Hold the 8 KiB cap on the full serialized result, `omitted` and trailer included.
    const omitted: string[] = [];
    for (const field of INSPECT_DROP_ORDER) {
      if (jsonBytes({ ...view, ...(omitted.length > 0 ? { omitted } : {}), ...tail }) <= MAX_RESULT_BYTES) {
        break;
      }
      if (field in view) { delete view[field]; omitted.push(field); }
    }
    if (omitted.length > 0) view.omitted = omitted;
    Object.assign(view, tail);
    return view as LibraryInspectView;
  }

  const stats: LibraryScopeStats = Object.freeze({ visible: visible.length });
  if (audit) audit(Object.freeze({ excluded_integrity: excludedIntegrity, excluded_scope: excludedScope }));
  // Only surface one unambiguous named standard. Never copy an arbitrary
  // private entry, source file, or executable example into a prompt.
  function projectStandard(goal: string, host: string): string | undefined {
    const phrase = " " + words(goal).join(" ") + " ";
    const matches = visible.filter(e => {
      if (!e.visibility.startsWith("project:") || !/^standard[.][a-f0-9]{24}$/.test(e.id) ||
          e.status !== "active" || e.kind !== "asset" || e.permissions.length ||
          !e.hosts.some(h => h.host === host && h.status === "implemented")) return false;
      const title = words(e.title);
      return new Set(title.filter(t => t.length > 1 && !FILLER.has(t))).size >= 2 &&
        phrase.includes(" " + title.join(" ") + " ");
    });
    if (matches.length !== 1) return;
    const entry = matches[0]!;
    const dep = entry.dependencies?.[0];
    if (!dep || entry.dependencies?.length !== 1) return;
    const component = dep.id + "@" + dep.range;
    if (!standardTemplates().some(t => t.ref === component &&
        (host === "studio" || t.hosts.some(h => h === host)))) return;
    return JSON.stringify({ref: entry.id + "@" + entry.version, component, rule: entry.purpose});
  }
  return Object.freeze({ find, inspect, stats, projectStandard });
}

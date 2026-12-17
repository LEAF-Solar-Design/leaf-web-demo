/** In-loop cad-tool-package v1 feedback. The server's S1 check is authoritative. */
import { validCapabilities } from "./toolPackageSchema.js";
import type { Capability } from "../ports/index.js";
import { snapshotUntrusted } from "../agent/captureGuards.js";

export type CadPackageTarget = "branch" | "archicad" | "revit";

export interface BranchToolProposal {
  name: string;
  version: string;
  description: string;
  params: Record<string, unknown>;
  returns: Record<string, unknown>;
  capabilities: Capability[];
  hosts: { min_release: number; min_host_api: number } | { archicad_min: 28 } | { revit_min: 2025 | 2026 | 2027 };
  timeout_ms: number;
  idempotent: boolean;
  main_csx: string;
  lib: Record<string, string>;
}

export interface BranchManifest extends Omit<BranchToolProposal, "main_csx" | "lib"> {
  entry: "main.csx";
  provenance: { author: "agent"; session: string; created: string; modified: string };
  review: { status: "unreviewed" };
}

export interface BranchDiagnostic { rule: string; path: string; message: string }
export interface PreparedBranchPackage {
  manifest: BranchManifest;
  /** Package-relative paths and exact UTF-8 file content. */
  files: Record<string, string>;
}

export class BranchPackageError extends Error {
  constructor(readonly diagnostics: BranchDiagnostic[]) {
    super(diagnostics.map(d => `${d.rule}: ${d.path}: ${d.message}`).join("; "));
    this.name = "BranchPackageError";
  }
}

const NAME = /^[a-z][a-z0-9]*(?:-[a-z0-9]+)*(?![\s\S])/;
const VERSION = /^(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)(?![\s\S])/;
const CSX = /^[a-z0-9][a-z0-9-]*\.csx(?![\s\S])/;
const CONTROLS = /[\x00-\x1f\x7f\u202a-\u202e\u2066-\u2069\ufeff]/u;
const FIELDS = ["name", "version", "description", "params", "returns", "capabilities",
  "hosts", "timeout_ms", "idempotent", "main_csx", "lib"];
const RULES: Record<string, string> = {
  name: "V3", version: "V4", description: "V5", entry: "V6", params: "V7",
  returns: "V7", capabilities: "V8", family: "V9", hosts: "V10",
  timeout_ms: "V11", idempotent: "V12", provenance: "V13", review: "V14",
};
const object = (v: unknown): v is Record<string, unknown> =>
  typeof v === "object" && v !== null && !Array.isArray(v);
const integer = (v: unknown): v is number => typeof v === "number" && Number.isSafeInteger(v);

/**
 * R2-11 pick inputs, mirroring PickSpec in Branch2025 PackageValidator.cs (Branch2025 #746).
 * PICK_MIN_HOST_API is the first plugin host API (HostApi.Version) that prompts for x-leaf-pick inputs.
 */
export const PICK_MIN_HOST_API = 2;
export const INTEGRATION_MIN_HOST_API = 3;
export const MAX_PICK_INPUTS = 8;
/** The DXF entity names a pick may name: PickSpec.KnownDxfNames, in the same order. */
export const PICK_DXF_NAMES: readonly string[] = Object.freeze(["LWPOLYLINE", "POLYLINE", "LINE", "ARC", "CIRCLE",
  "INSERT", "TEXT", "MTEXT", "HATCH", "POINT", "SPLINE", "ELLIPSE", "SOLID", "3DFACE", "3DSOLID", "REGION", "RAY",
  "XLINE", "DIMENSION", "LEADER", "MULTILEADER"]);
const PICK_KEYS = ["prompt", "dxf", "closed", "implied"];
// PickSpec.PrintablePrompt: 1..120 UTF-16 units, not all white space, and no control, format,
// line or paragraph separator, lone surrogate, unassigned or private-use character.
const PICK_PROMPT_REFUSED = /[\p{Cc}\p{Cf}\p{Zl}\p{Zp}\p{Cs}\p{Cn}\p{Co}]/u;
const printablePrompt = (v: unknown): boolean => typeof v === "string" && v.length >= 1 && v.length <= 120
  && v.trim().length > 0 && !PICK_PROMPT_REFUSED.test(v);

/** Check every x-leaf-pick declaration on params.properties against the R2-11 contract shape. */
export function pickDiagnostics(params: unknown, hosts?: unknown): BranchDiagnostic[] {
  if (!object(params) || !object(params.properties)) return [];
  const errors: BranchDiagnostic[] = [];
  let picks = 0;
  for (const [name, property] of Object.entries(params.properties)) {
    if (!object(property) || !Object.hasOwn(property, "x-leaf-pick")) continue;
    picks++;
    const path = `params.properties.${name}.x-leaf-pick`;
    const fail = (message: string) => errors.push({ rule: "V7", path, message });
    const pick = property["x-leaf-pick"];
    if (property.type !== "string") fail("x-leaf-pick is only valid on a \"type\": \"string\" property");
    if (!object(pick)) { fail("expected an object with prompt and dxf"); continue; }
    for (const key of Object.keys(pick)) if (!PICK_KEYS.includes(key)) fail(`unknown key ${key}; allowed: ${PICK_KEYS.join(", ")}`);
    if (!printablePrompt(pick.prompt)) fail("prompt must be 1..120 printable characters");
    if (!Array.isArray(pick.dxf) || pick.dxf.length < 1 || pick.dxf.length > 16
      || !pick.dxf.every(n => typeof n === "string" && PICK_DXF_NAMES.includes(n)) || new Set(pick.dxf).size !== pick.dxf.length) {
      fail(`dxf must list 1..16 distinct names from: ${PICK_DXF_NAMES.join(", ")}`);
    }
    for (const key of ["closed", "implied"]) {
      if (pick[key] !== undefined && typeof pick[key] !== "boolean") fail(`${key} must be a boolean`);
    }
  }
  if (picks > MAX_PICK_INPUTS) {
    errors.push({ rule: "V7", path: "params.properties", message: `at most ${MAX_PICK_INPUTS} x-leaf-pick inputs` });
  }
  const hostApi = object(hosts) ? hosts.min_host_api : undefined;
  if (picks > 0 && !(integer(hostApi) && hostApi >= PICK_MIN_HOST_API)) {
    errors.push({ rule: "V10", path: "hosts", message: `x-leaf-pick inputs need hosts.min_host_api >= ${PICK_MIN_HOST_API}` });
  }
  return errors;
}

/**
 * UI control catalog refusals (registry/ui-widget-catalog.json `refusals`). Twin of widget_failures in
 * server/branch_tools/package_check.py; keep rule ids and messages identical. Branch target only.
 * x-leaf-pick and x-leaf-point params are host inputs, never form controls.
 */
export const MAX_FORM_CONTROLS = 24;
export const SLIDER_MAX_SPAN = 10000;
export const RADIO_MAX_OPTIONS = 8;
export const LIST_MAX_OPTIONS = 200;
export const WIDGET_TYPES: Readonly<Record<string, readonly string[]>> = Object.freeze({
  text: ["string"], multiline: ["string"], number: ["number", "integer"], slider: ["number", "integer"],
  length: ["number"], angle: ["number"], checkbox: ["boolean"], radio: ["string", "integer"],
  dropdown: ["string", "integer"], multiselect: ["array"], color: ["integer"], layer: ["string"],
  linetype: ["string"], lineweight: ["integer"], path: ["string"],
});
export const LENGTH_UNITS: readonly string[] = Object.freeze(["drawing", "mm", "cm", "m", "in", "ft"]);
export const LINEWEIGHTS: readonly number[] = Object.freeze([-1, -2, -3, 0, 5, 9, 13, 15, 18, 20, 25, 30, 35, 40,
  50, 53, 60, 70, 80, 90, 100, 106, 120, 140, 158, 200, 211]);
export const PATH_MODES: readonly string[] = Object.freeze(["open", "save", "folder"]);
const WIDGET_NAMES = Object.keys(WIDGET_TYPES).join(", ");
const finite = (v: unknown): v is number => typeof v === "number" && Number.isFinite(v);

/** Inference without x-leaf-widget: the same table on every host (catalog `inference`). */
function inferredWidget(p: Record<string, unknown>): string {
  const items = object(p.items) ? p.items : undefined;
  if (p.type === "boolean") return "checkbox";
  if (Array.isArray(p.enum)) return "dropdown";
  if (p.type === "array" && items !== undefined && Array.isArray(items.enum)) return "multiselect";
  if (p.type === "number" || p.type === "integer") return "number";
  return "text";
}

/** Check x-leaf-widget declarations and params-level x-leaf-sections / x-leaf-order against the catalog. */
export function widgetDiagnostics(params: unknown): BranchDiagnostic[] {
  if (!object(params) || !object(params.properties)) return [];
  const errors: BranchDiagnostic[] = [];
  const names = new Set<string>();
  let controls = 0;
  for (const [name, property] of Object.entries(params.properties)) {
    names.add(name);
    if (!object(property) || Object.hasOwn(property, "x-leaf-pick") || Object.hasOwn(property, "x-leaf-point")) continue;
    controls++;
    const base = `params.properties.${name}`;
    const fail = (key: string, message: string) => errors.push({ rule: "V7", path: `${base}.${key}`, message });
    const requested = property["x-leaf-widget"];
    const fallback = property["x-leaf-widget-fallback"];
    let widget = inferredWidget(property);
    if (requested !== undefined) {
      if (typeof requested !== "string" || !Object.hasOwn(WIDGET_TYPES, requested)) {
        fail("x-leaf-widget", `unknown widget ${JSON.stringify(requested)}; use one of: ${WIDGET_NAMES}`);
      } else widget = requested;
    }
    if (fallback !== undefined && (typeof fallback !== "string" || !Object.hasOwn(WIDGET_TYPES, fallback))) {
      fail("x-leaf-widget-fallback", `unknown fallback widget ${JSON.stringify(fallback)}; use one of: ${WIDGET_NAMES}`);
    }
    const allowed = WIDGET_TYPES[widget];
    if (requested !== undefined && allowed !== undefined && !(typeof property.type === "string" && allowed.includes(property.type))) {
      fail("x-leaf-widget", `widget ${widget} needs "type" ${allowed.map(t => `"${t}"`).join(" or ")}, got ${JSON.stringify(property.type ?? null)}`);
    }
    const items = object(property.items) ? property.items : undefined;
    if (property["x-leaf-enum-names"] !== undefined) {
      const enumNames = property["x-leaf-enum-names"];
      if (!Array.isArray(property.enum)) fail("x-leaf-enum-names", "x-leaf-enum-names needs an enum on the same property");
      else if (!Array.isArray(enumNames) || enumNames.length !== property.enum.length || !enumNames.every(n => typeof n === "string")) {
        fail("x-leaf-enum-names", `x-leaf-enum-names must be a list of ${property.enum.length} strings, one per enum value`);
      }
    }
    if (widget === "slider") {
      const { minimum, maximum } = property;
      if (!finite(minimum) || !finite(maximum)) fail("x-leaf-widget", "a slider needs both minimum and maximum");
      else if (maximum - minimum <= 0 || maximum - minimum > SLIDER_MAX_SPAN) {
        fail("x-leaf-widget", `a slider needs maximum - minimum in 1..${SLIDER_MAX_SPAN}; use a number widget for wider ranges`);
      }
    } else if (widget === "radio" || widget === "dropdown") {
      const limit = widget === "radio" ? RADIO_MAX_OPTIONS : LIST_MAX_OPTIONS;
      if (!Array.isArray(property.enum) || property.enum.length === 0) fail("enum", `widget ${widget} needs a non-empty enum`);
      else if (property.enum.length > limit) {
        fail("enum", `widget ${widget} allows at most ${limit} options, got ${property.enum.length}${widget === "radio" ? "; use dropdown" : ""}`);
      }
    } else if (widget === "multiselect") {
      const options = items?.enum;
      if (!Array.isArray(options) || options.length === 0 || !options.every(o => typeof o === "string")) {
        fail("items", "multiselect needs items.enum, a non-empty list of strings");
      } else if (options.length > LIST_MAX_OPTIONS) {
        fail("items", `multiselect allows at most ${LIST_MAX_OPTIONS} options, got ${options.length}`);
      }
      if (property.uniqueItems !== true) fail("uniqueItems", "multiselect needs \"uniqueItems\": true");
    } else if (widget === "color") {
      const value = property.default;
      if (value !== undefined && !(typeof value === "number" && Number.isInteger(value) && value >= 0 && value <= 256)) {
        fail("default", "color default must be an integer in 0..256 (0 ByBlock, 256 ByLayer)");
      }
    } else if (widget === "lineweight") {
      const value = property.default;
      if (value !== undefined && !(typeof value === "number" && LINEWEIGHTS.includes(value))) {
        fail("default", `lineweight default must be one of: ${LINEWEIGHTS.join(", ")}`);
      }
    } else if (widget === "length") {
      const unit = property["x-leaf-unit"];
      if (unit !== undefined && !(typeof unit === "string" && LENGTH_UNITS.includes(unit))) {
        fail("x-leaf-unit", `length x-leaf-unit must be one of: ${LENGTH_UNITS.join(", ")}`);
      }
    } else if (widget === "path") {
      const spec = property["x-leaf-path"];
      if (spec !== undefined && !(object(spec) && typeof spec.mode === "string" && PATH_MODES.includes(spec.mode))) {
        fail("x-leaf-path", `x-leaf-path needs mode: one of ${PATH_MODES.join(", ")}`);
      }
    }
  }
  if (controls > MAX_FORM_CONTROLS) {
    errors.push({ rule: "V7", path: "params.properties",
      message: `at most ${MAX_FORM_CONTROLS} form controls (pick and point inputs excluded), got ${controls}; remove or merge inputs` });
  }
  const listed = new Set<string>();
  const checkNames = (path: string, value: unknown): void => {
    if (!Array.isArray(value) || !value.every(n => typeof n === "string")) {
      errors.push({ rule: "V7", path, message: "expected a list of param names" });
      return;
    }
    const seen = new Set<string>();
    for (const n of value) {
      if (!names.has(n)) errors.push({ rule: "V7", path, message: `names ${JSON.stringify(n)}, which is not a params property` });
      else if (seen.has(n)) errors.push({ rule: "V7", path, message: `lists ${JSON.stringify(n)} twice` });
      seen.add(n);
    }
  };
  if (params["x-leaf-order"] !== undefined) checkNames("params.x-leaf-order", params["x-leaf-order"]);
  const sections = params["x-leaf-sections"];
  if (sections !== undefined) {
    if (!Array.isArray(sections)) {
      errors.push({ rule: "V7", path: "params.x-leaf-sections", message: "expected a list of {\"title\": string, \"params\": [names]}" });
    } else sections.forEach((section, i) => {
      const path = `params.x-leaf-sections[${i}]`;
      if (!object(section) || typeof section.title !== "string" || section.title.trim() === "") {
        errors.push({ rule: "V7", path, message: "expected {\"title\": non-empty string, \"params\": [names]}" });
        return;
      }
      checkNames(`${path}.params`, section.params);
      if (Array.isArray(section.params)) for (const n of section.params) {
        if (typeof n !== "string" || !names.has(n)) continue;
        if (listed.has(n)) errors.push({ rule: "V7", path: `${path}.params`, message: `lists ${JSON.stringify(n)} twice (already in an earlier section)` });
        listed.add(n);
      }
    });
  }
  return errors;
}

/**
 * Interactive test inputs (Studio Test tool, leaf-studio slice 2). `x-leaf-point` on a
 * params.properties entry asks the host for a clicked world point ([x, y] or [x, y, z]);
 * `x-leaf-ui` on params declares the palette action button. Both are data only: every
 * host that does not know them still runs the tool with ordinary params. Twin of
 * interaction_failures in server/branch_tools/package_check.py.
 */
export const POINT_KEYWORD = "x-leaf-point";
export const UI_KEYWORD = "x-leaf-ui";
export const MAX_POINT_INPUTS = 8;
export const UI_MODES: readonly string[] = Object.freeze(["once", "toggle"]);
const POINT_KEYS = ["prompt"];
const UI_KEYS = ["action", "mode", "point_param", "pick_param"];
const printableLabel = (v: unknown, max: number): boolean => typeof v === "string" && v.length >= 1
  && v.length <= max && v.trim().length > 0 && !PICK_PROMPT_REFUSED.test(v);

/** Check every x-leaf-point property and the optional params-level x-leaf-ui block. */
export function interactionDiagnostics(params: unknown): BranchDiagnostic[] {
  if (!object(params)) return [];
  const errors: BranchDiagnostic[] = [];
  const properties = object(params.properties) ? params.properties : {};
  const points = new Set<string>();
  const picks = new Set<string>();
  for (const [name, property] of Object.entries(properties)) {
    if (!object(property)) continue;
    if (Object.hasOwn(property, "x-leaf-pick")) picks.add(name);
    if (!Object.hasOwn(property, POINT_KEYWORD)) continue;
    points.add(name);
    const path = `params.properties.${name}.${POINT_KEYWORD}`;
    const fail = (message: string) => errors.push({ rule: "V7", path, message });
    const point = property[POINT_KEYWORD];
    if (property.type !== "array" && property.type !== "object") {
      fail(`${POINT_KEYWORD} is only valid on a "type": "array" or "type": "object" property`);
    }
    if (Object.hasOwn(property, "x-leaf-pick")) fail(`${POINT_KEYWORD} and x-leaf-pick cannot share a property`);
    if (!object(point)) { fail("expected an object with prompt"); continue; }
    for (const key of Object.keys(point)) if (!POINT_KEYS.includes(key)) fail(`unknown key ${key}; allowed: ${POINT_KEYS.join(", ")}`);
    if (!printablePrompt(point.prompt)) fail("prompt must be 1..120 printable characters");
  }
  if (points.size > MAX_POINT_INPUTS) {
    errors.push({ rule: "V7", path: "params.properties", message: `at most ${MAX_POINT_INPUTS} ${POINT_KEYWORD} inputs` });
  }
  if (!Object.hasOwn(params, UI_KEYWORD)) return errors;
  const path = `params.${UI_KEYWORD}`;
  const fail = (message: string) => errors.push({ rule: "V7", path, message });
  const ui = params[UI_KEYWORD];
  if (!object(ui)) { fail("expected an object with action and optional mode"); return errors; }
  for (const key of Object.keys(ui)) if (!UI_KEYS.includes(key)) fail(`unknown key ${key}; allowed: ${UI_KEYS.join(", ")}`);
  if (!printableLabel(ui.action, 60)) fail("action must be 1..60 printable characters");
  if (Object.hasOwn(ui, "mode") && (typeof ui.mode !== "string" || !UI_MODES.includes(ui.mode))) {
    fail(`mode must be one of: ${UI_MODES.join(", ")}`);
  }
  if (ui.point_param !== undefined && (typeof ui.point_param !== "string" || !points.has(ui.point_param))) {
    fail(`point_param must name a params property that declares ${POINT_KEYWORD}`);
  }
  if (ui.pick_param !== undefined && (typeof ui.pick_param !== "string" || !picks.has(ui.pick_param))) {
    fail("pick_param must name a params property that declares x-leaf-pick");
  }
  if (ui.mode === "toggle" && ui.point_param === undefined && points.size === 0) {
    fail(`a toggle action requires a point input. Add an ${POINT_KEYWORD} input or use mode "once".`);
  }
  return errors;
}

/** Check common 2020-12 meta-schema constraints without interpreting user schemas. */
function schemaValid(v: unknown, depth = 0): boolean {
  if (depth > 100) return false;
  if (typeof v === "boolean") return true;
  if (!object(v)) return false;
  const types = ["null", "boolean", "object", "array", "number", "integer", "string"];
  if (v.type !== undefined && !(typeof v.type === "string" ? types.includes(v.type)
    : Array.isArray(v.type) && v.type.length > 0 && new Set(v.type).size === v.type.length
      && v.type.every(t => typeof t === "string" && types.includes(t)))) return false;
  for (const k of ["properties", "patternProperties", "$defs", "definitions", "dependentSchemas"]) {
    if (v[k] !== undefined && (!object(v[k]) || !Object.values(v[k]).every(s => schemaValid(s, depth + 1)))) return false;
  }
  for (const k of ["items", "additionalProperties", "unevaluatedProperties", "unevaluatedItems", "contains", "propertyNames", "not", "if", "then", "else"]) {
    if (v[k] !== undefined && !schemaValid(v[k], depth + 1)) return false;
  }
  for (const k of ["allOf", "anyOf", "oneOf", "prefixItems"]) {
    if (v[k] !== undefined && (!Array.isArray(v[k]) || v[k].length === 0 || !v[k].every(s => schemaValid(s, depth + 1)))) return false;
  }
  for (const k of ["required"]) {
    if (v[k] !== undefined && (!Array.isArray(v[k]) || !v[k].every(s => typeof s === "string") || new Set(v[k]).size !== v[k].length)) return false;
  }
  if (v.enum !== undefined && (!Array.isArray(v.enum) || v.enum.length === 0)) return false;
  for (const k of ["minLength", "maxLength", "minItems", "maxItems", "minProperties", "maxProperties", "minContains", "maxContains"]) {
    if (v[k] !== undefined && (!integer(v[k]) || v[k] < 0)) return false;
  }
  for (const k of ["minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum", "multipleOf"]) {
    if (v[k] !== undefined && (typeof v[k] !== "number" || !Number.isFinite(v[k]) || (k === "multipleOf" && v[k] <= 0))) return false;
  }
  for (const k of ["$id", "$ref", "$schema", "$anchor", "$dynamicRef", "$dynamicAnchor", "title", "description", "format", "pattern"]) {
    if (v[k] !== undefined && typeof v[k] !== "string") return false;
  }
  if (typeof v.pattern === "string") {
    try { new RegExp(v.pattern); } catch { return false; }
  }
  for (const k of ["uniqueItems", "readOnly", "writeOnly", "deprecated"]) {
    if (v[k] !== undefined && typeof v[k] !== "boolean") return false;
  }
  return true;
}

/** Validate the harness-generated manifest and layout against the V1..V17 rules. */
export function validateBranchPackage(
  manifest: unknown, files: Record<string, string>, packageName: string, target: CadPackageTarget = "branch",
): BranchDiagnostic[] {
  const errors: BranchDiagnostic[] = [];
  const fail = (rule: string, path: string, message: string) => errors.push({ rule, path, message });
  if (!object(manifest)) return [{ rule: "V1", path: "tool.json", message: "manifest must be an object" }];
  const required = [...FIELDS.filter(k => k !== "main_csx" && k !== "lib"), "entry", "provenance", "review"];
  for (const key of Object.keys(manifest)) {
    if (!required.includes(key) && key !== "family") fail("V2", key, "unknown manifest key");
  }
  for (const key of required) if (!(key in manifest)) fail(RULES[key] ?? "V2", key, "required field");
  if (typeof manifest.name !== "string" || !NAME.test(manifest.name) || manifest.name.length < 3 || manifest.name.length > 64 || manifest.name !== packageName) fail("V3", "name", "invalid package name");
  if (typeof manifest.version !== "string" || !VERSION.test(manifest.version)) fail("V4", "version", "expected X.Y.Z without leading zeros");
  if (typeof manifest.description !== "string" || [...manifest.description].length < 1 || [...manifest.description].length > 500) fail("V5", "description", "expected 1..500 characters");
  if (manifest.entry !== "main.csx" || !("main.csx" in files)) fail("V6", "entry", "main.csx is required");
  if (!object(manifest.params) || manifest.params.type !== "object" || !schemaValid(manifest.params)) fail("V7", "params", "expected an object JSON Schema");
  if (target === "branch") {
    errors.push(...pickDiagnostics(manifest.params, manifest.hosts));
    errors.push(...widgetDiagnostics(manifest.params));
  }
  errors.push(...interactionDiagnostics(manifest.params));
  if (!object(manifest.returns) || !schemaValid(manifest.returns)) fail("V7", "returns", "expected a JSON Schema object");
  if (!validCapabilities(manifest.capabilities, target === "branch")) {
    fail("V8", "capabilities", "invalid capabilities");
  } else if (manifest.capabilities.some(c => c.startsWith("integration.call:")) &&
      !(object(manifest.hosts) && integer(manifest.hosts.min_host_api) &&
        manifest.hosts.min_host_api >= INTEGRATION_MIN_HOST_API)) {
    fail("V10", "hosts", "integrations require host API 3");
  }
  if (manifest.family !== undefined && (typeof manifest.family !== "string" || !NAME.test(manifest.family) || manifest.family.length < 3 || manifest.family.length > 64)) fail("V9", "family", "invalid family");
  const hosts = manifest.hosts;
  if (target === "archicad") {
    if (!object(hosts) || Object.keys(hosts).length !== 1 || !Object.hasOwn(hosts, "archicad_min") || hosts.archicad_min !== 28) {
      fail("V10", "hosts", 'expected exactly {"archicad_min":28}');
    }
  } else if (target === "revit") {
    if (!object(hosts) || Object.keys(hosts).length !== 1 || !integer(hosts.revit_min) || hosts.revit_min < 2025 || hosts.revit_min > 2027) {
      fail("V10", "hosts", 'expected {"revit_min":2025..2027}');
    }
  } else if (!object(hosts) || Object.keys(hosts).some(k => k !== "min_release" && k !== "min_host_api") || !integer(hosts.min_release) || hosts.min_release < 2018 || hosts.min_release > 2030 || !integer(hosts.min_host_api) || hosts.min_host_api < 1) fail("V10", "hosts", "invalid host requirements");
  if (!integer(manifest.timeout_ms) || manifest.timeout_ms < 1 || manifest.timeout_ms > 600000) fail("V11", "timeout_ms", "expected an integer in 1..600000");
  if (typeof manifest.idempotent !== "boolean") fail("V12", "idempotent", "expected a boolean");
  const p = manifest.provenance;
  const stamp = /^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]+)?Z(?![\s\S])/;
  if (!object(p) || Object.keys(p).some(k => !["author", "session", "created", "modified"].includes(k)) || p.author !== "agent" || typeof p.session !== "string" || p.session.length < 1 || [...p.session].length > 200 || typeof p.created !== "string" || !stamp.test(p.created) || typeof p.modified !== "string" || !stamp.test(p.modified)) fail("V13", "provenance", "invalid harness provenance");
  if (!object(manifest.review) || Object.keys(manifest.review).length !== 1 || manifest.review.status !== "unreviewed") fail("V14", "review", "expected unreviewed");
  const walk = (v: unknown, field: string, depth = 0): void => {
    if (depth > 100) { fail("V1", field, "manifest nested too deeply"); return; }
    if (typeof v === "string" && CONTROLS.test(v)) fail(RULES[field] ?? "V2", field, "control character in manifest");
    if (typeof v === "number" && !integer(v)) fail("V15", field, "expected a safe integer");
    if (Array.isArray(v)) for (const item of v) walk(item, field, depth + 1);
    else if (object(v)) for (const [k, item] of Object.entries(v)) {
      if (target !== "branch" && field === "params" && k === "x-leaf-pick") {
        fail("V7", "params", `x-leaf-pick is unavailable for ${target === "revit" ? "Revit" : "Archicad"}`);
      }
      walk(k, field, depth + 1);
      walk(item, field, depth + 1);
    }
  };
  for (const [k, v] of Object.entries(manifest)) { walk(k, k); walk(v, k); }
  if (Object.keys(files).length > 64) fail("V16", "", "more than 64 files");
  if (Object.values(files).reduce((n, s) => n + Buffer.byteLength(s), 0) > 4 * 1024 * 1024) fail("V16", "", "package exceeds 4 MiB");
  if (!("tool.json" in files) || Buffer.byteLength(files["tool.json"]) > 256 * 1024) fail("V1", "tool.json", "manifest missing or exceeds 256 KiB");
  for (const [path, source] of Object.entries(files)) {
    if (path !== "tool.json" && path !== "main.csx" && !(path.startsWith("lib/") && CSX.test(path.slice(4)))) fail("V16", path, "disallowed file");
    if (!path.endsWith(".csx")) continue;
    if (/[\ufeff\u202a-\u202e\u2066-\u2069]/u.test(source) || Buffer.from(source).toString("utf8") !== source) fail("V17", path, "invalid Unicode, BOM or bidirectional control");
    for (const line of source.split(/\r\n|[\r\n\u0085\u2028\u2029]/u)) {
      const directive = /^[ \t\f\v]*#[ \t]*(r|load)(?![A-Za-z0-9_])/.exec(line);
      if (!directive) continue;
      const load = /^[ \t]*#load[ \t]+"(lib\/[a-z0-9][a-z0-9-]*\.csx)"[ \t]*(?![\s\S])/.exec(line);
      if (directive[1] === "r" || !load || !Object.hasOwn(files, load[1])) fail("V17", path, "#r is forbidden; #load must name an existing lib/<file>.csx");
    }
  }
  return errors;
}

export function prepareBranchPackage(value: unknown, session: string, now = new Date(), target: CadPackageTarget = "branch"): PreparedBranchPackage {
  const proposal = snapshotUntrusted(value);
  if (!object(proposal)) throw new BranchPackageError([{ rule: "V1", path: "", message: "proposal must be a JSON object" }]);
  const errors: BranchDiagnostic[] = [];
  // Inspect original own keys too: the generic snapshot deliberately drops
  // function properties, and assigning a JSON __proto__ key can alter its copy.
  for (const key of Object.getOwnPropertyNames(value)) if (!FIELDS.includes(key)) errors.push({ rule: "V2", path: key, message: "unknown proposal key" });
  for (const key of FIELDS) if (!Object.hasOwn(proposal, key)) errors.push({ rule: RULES[key] ?? "V16", path: key, message: "required proposal field" });
  if (typeof proposal.main_csx !== "string") errors.push({ rule: "V6", path: "main_csx", message: "expected source text" });
  if (!object(proposal.lib) || Object.entries(proposal.lib).some(([k, v]) => !CSX.test(k) || typeof v !== "string")) errors.push({ rule: "V16", path: "lib", message: "expected a map of <file>.csx to source text" });
  if (errors.length) throw new BranchPackageError(errors);
  const { main_csx, lib, ...metadata } = proposal;
  const timestamp = now.toISOString();
  const manifest = {
    ...metadata, entry: "main.csx",
    provenance: { author: "agent", session, created: timestamp, modified: timestamp },
    review: { status: "unreviewed" },
  } as BranchManifest;
  const files: Record<string, string> = Object.create(null);
  files["tool.json"] = JSON.stringify(manifest, null, 2) + "\n";
  files["main.csx"] = main_csx as string;
  for (const [name, source] of Object.entries(lib as Record<string, string>)) files[`lib/${name}`] = source;
  const diagnostics = validateBranchPackage(manifest, files, manifest.name, target);
  if (diagnostics.length) throw new BranchPackageError(diagnostics);
  return { manifest, files };
}

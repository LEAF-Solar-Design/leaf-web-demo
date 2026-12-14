import { isDeepStrictEqual } from "node:util";
import type { ReadonlyFsTenantRepoTool } from "../vendor/mushy-author/ports/index.js";
import clashes from "./revitClashes.json" with { type: "json" };
import entryBuilding from "./revitEntry.json" with { type: "json" };
import building from "./revitBuilding.json" with { type: "json" };
import storeys from "./revitStoreys.json" with { type: "json" };

// Only complete standalone requests qualify. Additional work, unsupported dimensions,
// revisions and other building types stay on the ordinary authoring path.
const plugin = /^(?:build|create|make) (?:me )?a (?:revit )?(?:tool|plugin) (?:to |that )/i;
const options = / with (?:configurable|adjustable) (?:floor|storey|story) heights$/i;
const storeysFirst = /^(?:create|build|make|generate|add)s? (?:two|2) (?:stories|storeys|levels) of floors and (?:(?:exterior|perimeter) )?walls from (?:a |the |my )?selected (?:rectangular )?footprint$/i;
const footprintFirst = /^turns? (?:a |the |my )?selected (?:rectangular )?footprint into (?:two|2) (?:stories|storeys|levels) of floors and (?:(?:exterior|perimeter) )?walls$/i;

// Require all four building components. A roof shape, door, or glazing instruction
// outside the fixed recipe must reach general authoring instead of being discarded.
function buildingKind(text: string): "entry" | "building" | false {
  const action = text.trim().replace(/\s+/g, " ").replace(plugin, "").replace(/[.!]$/, "");
  const match = /^turns? (?:a |the |my )?selected (?:rectangular )?footprint into a (?:two|2)[ -](?:story|storey) building with (.+)$/i.exec(action);
  if (!match) return false;
  const parts = match[1].toLowerCase().split(/, (?:and )?| and /).map(part =>
    part.replace(/^(?:a |an )/, "").replace(/^flat roof$/, "roof").replace(/^(?:perimeter|exterior) walls$/, "walls"));
  const required = ["floors", "walls", "windows", "roof"];
  if (!required.every(part => parts.includes(part))) return false;
  const entrance = parts.indexOf("single ground-floor entry door");
  if (entrance >= 0) parts.splice(entrance, 1);
  if (parts.length !== 4 && !(parts.length === 5 && parts.some(part => options.test(" with " + part)))) return false;
  return entrance >= 0 ? "entry" : "building";
}

// Only explicit lower and upper defaults in metres can change the two
// reviewed fallback literals. All other instructions stay with the author.
function buildingDefaults(text: string) {
  const normalized = text.trim().replace(/\s+/g, " ");
  const match = /^(.+[.!]) (?:set|default) (?:the )?lower (?:floor|storey|story)(?: height)? to ([1-9][0-9]{0,2}(?:\.[0-9]{1,3})?) ?m and (?:the )?upper (?:floor|storey|story)(?: height)? to ([1-9][0-9]{0,2}(?:\.[0-9]{1,3})?) ?m[.!]?$/i.exec(normalized);
  if (!match || !buildingKind(match[1])) return undefined;
  const lower = Number(match[2]), upper = Number(match[3]);
  if (lower < 2.4 || upper < 2.4 || lower > 100 || upper > 100) return undefined;
  return { lower, upper, entry: buildingKind(match[1]) === "entry" };
}

function literal(value: number) {
  return Number.isInteger(value) ? value.toFixed(1) : String(value);
}

export function isRevitStoreys(text?: string | null): boolean {
  if (!text) return false;
  const action = text.trim().replace(/\s+/g, " ").replace(plugin, "").replace(/[.!]$/, "").replace(options, "");
  return storeysFirst.test(action) || footprintFirst.test(action) || !!buildingKind(text) || !!buildingDefaults(text);
}

// Positive overlap of projected bounds is a candidate, never a solid collision.
export function isRevitClashPreview(text?: string | null): boolean {
  const action = text?.trim().replace(/\s+/g, " ").replace(plugin, "").replace(/[.!]$/, "");
  return !!action && /^(?:reports?|finds?|lists?|checks? for) (?:potential )?xy bounding[ -]box overlaps (?:between|among|for) (?:the |my )?selected closed (?:footprints|polylines)$/i.test(action);
}

export function revitProposal(description: string, name?: string) {
  if (isRevitClashPreview(description)) return {
    name: name ?? "footprint-clashes", version: "1.0.0",
    description: "Check up to 64 selected closed polylines for XY bounding box overlaps. Report the total and first 32 ID pairs. Touching edges are excluded. Check elevation and actual geometry before treating a pair as a clash.",
    params: { type: "object", properties: {}, additionalProperties: false },
    returns: { type: "object", required: ["selected", "skipped", "kind", "total", "truncated", "pairs"], properties: {
      selected: { type: "integer" }, skipped: { type: "integer" }, kind: { type: "string" },
      total: { type: "integer" }, truncated: { type: "boolean" },
      pairs: { type: "array", maxItems: 32, items: { type: "array", minItems: 2, maxItems: 2, items: { type: "string" } } },
    } },
    capabilities: ["drawing.read"], hosts: { revit_min: 2025 },
    timeout_ms: 60000, idempotent: true, lib: {}, main_csx: clashes.join("\n"),
  };
  if (!isRevitStoreys(description)) return undefined;
  const defaults = buildingDefaults(description);
  const envelope = !!defaults || !!buildingKind(description);
  const lower = defaults?.lower ?? 3.2, upper = defaults?.upper ?? 3;
  return storeyProposal(name, envelope, lower, upper, defaults?.entry ?? (buildingKind(description) === "entry"));
}

function storeyProposal(name: string | undefined, envelope: boolean, lower: number, upper: number, entry = false) {
  const source = (entry ? entryBuilding : envelope ? building : storeys).join("\n");
  const main = envelope ? source.replace(
    'Ctx.Args.Value<double?>("lowerHeight") ?? 3.2, Ctx.Args.Value<double?>("upperHeight") ?? 3.0',
    `Ctx.Args.Value<double?>("lowerHeight") ?? ${literal(lower)}, Ctx.Args.Value<double?>("upperHeight") ?? ${literal(upper)}`,
  ) : source;
  return {
    name: name ?? (entry ? "footprint-entry" : envelope ? "footprint-building" : "footprint-storeys"), version: "1.0.0",
    description: entry
      ? "Create two floors, exterior walls and a flat roof. A centered 900 x 2100 mm door replaces one lower window on the wall with the lowest midpoint Y, then X. Other walls each have a 1.2 m square window. Use edges of at least 2 m and heights from 2.4 to 100 m."
      : envelope
      ? "Create two floors, exterior walls, one centered 1.2 m square window per wall and a flat roof. Choose a test footprint in Studio. In Revit select a closed loop of horizontal model lines at least 2 m long. Set both heights from 2.4 to 100 m."
      : "Create two floors and perimeter walls. Set each storey height in metres. For a Studio test, select a rectangular footprint. In Revit, select four connected model lines forming a horizontal rectangle.",
    params: { type: "object", additionalProperties: false, properties: {
      lowerHeight: { type: "number", description: `Lower storey in metres. Defaults to ${lower}.`, exclusiveMinimum: 0 },
      upperHeight: { type: "number", description: `Upper storey in metres. Defaults to ${upper}.`, exclusiveMinimum: 0 },
    } },
    returns: { type: "object", required: ["footprint", "elements", "height"], properties: {
      footprint: { type: "string" }, elements: { type: "array", items: { type: "string" } }, height: { type: "number" },
    } },
    capabilities: ["drawing.read", "drawing.write"], hosts: { revit_min: 2025 },
    timeout_ms: 60000, idempotent: false, lib: {}, main_csx: main,
  };
}

export function matchStoreyEdit(text: string) {
  return /^(?:change|set) (?:the )?(lower|upper) (?:storey|story|floor)(?: height)? to ([1-9]\d{0,2}(?:\.\d{1,3})?) ?m[.!]?$/i.exec(text.trim().replace(/\s+/g, " "));
}

// Narrow edits can reuse the verified building script only when the complete
// package still matches the recipe, including any earlier height revisions.
export function revitHeightRevision(input: {
  target?: string; description: string; toolName?: string;
  revision?: { packagePath: string; version: string };
  fsTenantRepo: Pick<ReadonlyFsTenantRepoTool, "listDir" | "readFile">;
}) {
  if (input.target !== "revit" || !input.revision) return undefined;
  const { packagePath, version } = input.revision;
  const name = /^revit-tools\/([a-z0-9-]+)$/.exec(packagePath)?.[1];
  const match = matchStoreyEdit(input.description);
  if (!name || (input.toolName !== undefined && input.toolName !== name) || !match) return undefined;
  const height = Number(match[2]);
  if (height < 2.4 || height > 100) throw new Error("Use a storey height from 2.4 to 100 m.");
  const repo = input.fsTenantRepo;
  const source = repo.readFile(packagePath + "/main.csx");
  const values = /"lowerHeight"\) \?\? (\d+\.\d{1,3}), Ctx\.Args\.Value<double\?>\("upperHeight"\) \?\? (\d+\.\d{1,3})/.exec(source);
  if (!values) return undefined;
  const lower = Number(values[1]), upper = Number(values[2]);
  const entry = source.includes("Ctx.Rv.CreateDoors(");
  const { main_csx, lib, ...stock } = storeyProposal(name, true, lower, upper, entry);
  const { provenance, review, ...manifest } = JSON.parse(repo.readFile(packagePath + "/tool.json"));
  if (!isDeepStrictEqual(repo.listDir(packagePath).slice().sort(), ["main.csx", "tool.json"]) ||
      source !== main_csx || !isDeepStrictEqual(manifest, { ...stock, version, entry: "main.csx" }) ||
      !provenance?.session?.startsWith("revit-author:") || review?.status !== "unreviewed") return undefined;
  const changeLower = match[1].toLowerCase() === "lower";
  if (height === (changeLower ? lower : upper)) throw new Error("That storey already has this default height.");
  const next = storeyProposal(name, true, changeLower ? height : lower, changeLower ? upper : height, entry);
  return { ...next, version: version.replace(/\d+$/, patch => String(BigInt(patch) + 1n)) };
}

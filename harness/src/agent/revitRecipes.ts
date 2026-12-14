import clashes from "./revitClashes.json" with { type: "json" };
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
function wantsBuilding(text: string): boolean {
  const action = text.trim().replace(/\s+/g, " ").replace(plugin, "").replace(/[.!]$/, "");
  const match = /^turns? (?:a |the |my )?selected (?:rectangular )?footprint into a (?:two|2)[ -](?:story|storey) building with (.+)$/i.exec(action);
  if (!match) return false;
  const parts = match[1].toLowerCase().split(/, (?:and )?| and /).map(part =>
    part.replace(/^(?:a |an )/, "").replace(/^flat roof$/, "roof").replace(/^(?:perimeter|exterior) walls$/, "walls"));
  const required = ["floors", "walls", "windows", "roof"];
  if (!required.every(part => parts.includes(part))) return false;
  return parts.length === 4 || (parts.length === 5 && parts.some(part => options.test(" with " + part)));
}

// Only explicit lower and upper defaults in metres can change the two
// reviewed fallback literals. All other instructions stay with the author.
function buildingDefaults(text: string) {
  const normalized = text.trim().replace(/\s+/g, " ");
  const match = /^(.+[.!]) (?:set|default) (?:the )?lower (?:floor|storey|story)(?: height)? to ([1-9][0-9]{0,2}(?:\.[0-9]{1,3})?) ?m and (?:the )?upper (?:floor|storey|story)(?: height)? to ([1-9][0-9]{0,2}(?:\.[0-9]{1,3})?) ?m[.!]?$/i.exec(normalized);
  if (!match || !wantsBuilding(match[1])) return undefined;
  const lower = Number(match[2]), upper = Number(match[3]);
  if (lower < 2.4 || upper < 2.4 || lower > 100 || upper > 100) return undefined;
  return { lower, upper };
}

function literal(value: number) {
  return Number.isInteger(value) ? value.toFixed(1) : String(value);
}

export function isRevitStoreys(text?: string | null): boolean {
  if (!text) return false;
  const action = text.trim().replace(/\s+/g, " ").replace(plugin, "").replace(/[.!]$/, "").replace(options, "");
  return storeysFirst.test(action) || footprintFirst.test(action) || wantsBuilding(text) || !!buildingDefaults(text);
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
  const envelope = !!defaults || wantsBuilding(description);
  const lower = defaults?.lower ?? 3.2, upper = defaults?.upper ?? 3;
  const source = (envelope ? building : storeys).join("\n");
  const main = defaults ? source.replace(
    'Ctx.Args.Value<double?>("lowerHeight") ?? 3.2, Ctx.Args.Value<double?>("upperHeight") ?? 3.0',
    `Ctx.Args.Value<double?>("lowerHeight") ?? ${literal(lower)}, Ctx.Args.Value<double?>("upperHeight") ?? ${literal(upper)}`,
  ) : source;
  return {
    name: name ?? (envelope ? "footprint-building" : "footprint-storeys"), version: "1.0.0",
    description: envelope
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

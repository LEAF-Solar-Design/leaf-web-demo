import clashes from "./revitClashes.json" with { type: "json" };
import storeys from "./revitStoreys.json" with { type: "json" };

// Only complete standalone requests qualify. Additional work, custom dimensions,
// revisions and other building types stay on the ordinary authoring path.
const plugin = /^(?:build|create|make) (?:me )?a (?:revit )?(?:tool|plugin) (?:to |that )/i;
const options = / with (?:configurable|adjustable) (?:floor|storey|story) heights$/i;
const storeysFirst = /^(?:create|build|make|generate|add)s? (?:two|2) (?:stories|storeys|levels) of floors and (?:(?:exterior|perimeter) )?walls from (?:a |the |my )?selected (?:rectangular )?footprint$/i;
const footprintFirst = /^turns? (?:a |the |my )?selected (?:rectangular )?footprint into (?:two|2) (?:stories|storeys|levels) of floors and (?:(?:exterior|perimeter) )?walls$/i;

export function isRevitStoreys(text?: string | null): boolean {
  if (!text) return false;
  const action = text.trim().replace(/\s+/g, " ").replace(plugin, "").replace(/[.!]$/, "").replace(options, "");
  return storeysFirst.test(action) || footprintFirst.test(action);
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
  return {
    name: name ?? "footprint-storeys", version: "1.0.0",
    description: "Create two floors and perimeter walls. Set each storey height in metres. For a Studio test, select a rectangular footprint. In Revit, select four connected model lines forming a horizontal rectangle.",
    params: { type: "object", additionalProperties: false, properties: {
      lowerHeight: { type: "number", description: "Lower storey in metres. Defaults to 3.2.", exclusiveMinimum: 0 },
      upperHeight: { type: "number", description: "Upper storey in metres. Defaults to 3.", exclusiveMinimum: 0 },
    } },
    returns: { type: "object", required: ["footprint", "elements", "height"], properties: {
      footprint: { type: "string" }, elements: { type: "array", items: { type: "string" } }, height: { type: "number" },
    } },
    capabilities: ["drawing.read", "drawing.write"], hosts: { revit_min: 2025 },
    timeout_ms: 60000, idempotent: false, lib: {}, main_csx: storeys.join("\n"),
  };
}

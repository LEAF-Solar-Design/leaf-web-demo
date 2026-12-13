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

export function storeyProposal(description: string, name?: string) {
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

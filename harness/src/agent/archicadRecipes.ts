// Studio R01 v1.0.0, leaf-studio c72b327a. The source is a fixed package input.
// Never interpolate a customer's request, drawing data or tool name into C#.
import selection from "./selectionRecipe.json" with { type: "json" };

const countOnly = /^(?:(?:build|create|make) (?:me )?an? (?:read-only )?(?:archicad )?(?:tool|plugin) (?:to |that )?)?count(?:s)? (?:the )?(?:(?:currently )?selected (?:elements|objects)|(?:current )?selection) by (?:element )?type[.!]?$/i;

// Only restore an exact standalone request after the conversation model has
// chosen an ordinary new build. Never supply missing arguments or change target.
export function preserveSelectionRequest(
  args: Record<string, unknown>,
  turn: { studioDirect?: boolean; planMode: boolean; selectionRequest?: string },
) {
  const text = turn.selectionRequest?.trim().replace(/\s+/g, " ");
  if (!turn.studioDirect || turn.planMode || !text || !countOnly.test(text) ||
      args.target !== "archicad" || (args.mode !== undefined && args.mode !== "build") ||
      args.target_tool_name !== undefined || args.plan_confirmation_id !== undefined ||
      typeof args.description !== "string" || !args.description.trim()) return args;
  return { ...args, description: text };
}

export function selectionProposal(description: string, name?: string) {
  if (!countOnly.test(description.trim().replace(/\s+/g, " "))) return undefined;
  return {
    name: name ?? "selection-counts", version: selection.version,
    description: selection.description,
    params: { type: "object", properties: {}, additionalProperties: false },
    returns: { type: "object", properties: {
      selected: { type: "integer" }, skipped: { type: "integer" }, counts: { type: "object" },
    }, required: ["selected", "skipped", "counts"] },
    capabilities: ["drawing.read"], hosts: { archicad_min: 28 },
    timeout_ms: 30000, idempotent: true, lib: {}, main_csx: selection.source.join("\n"),
  };
}

// Only fixed instructions cross the system boundary. Preserve custom requests for the model.
export function archicadGuide(description: string): string {
  const hints: string[] = [];
  if (/\b(?:selected|selection)\b/i.test(description) && /\b(?:count|counts|report|quantity|summari[sz]e|group)\b/i.test(description)) {
    hints.push("For a selection report use Ctx.Ac.GetSelection().Distinct(), then Ctx.Ac.GetDetails in batches of 100. Check Ctx.Cancel between batches. Handle empty selection and missing details. Group by the requested field and report skipped entries. Counting needs only drawing.read.");
  }
  if (/\bslabs?\b/i.test(description) && /\b(?:array|grid|pitch|spacing)\b/i.test(description)) {
    hints.push("For slab grids, validate dimensions and bound total positions before allocation. Use metres and full footprints. An opening entirely inside a slab also intersects it. Respect the requested edge-contact rule. Compute preview and totals from the same accepted outlines. Only when creation is requested, pass closed rings to Ctx.Ac.CreateSlabs in a batch.");
  }
  const slabDetails = /\bslabs?\b/i.test(description) &&
    /\b(?:outlines?|geometry|area|perimeter|thickness|elevation|verify|readback|read back|inspect)\b/i.test(description);
  if (slabDetails) {
    hints.push('For Slab rows check row["type"] and row["error"] first. Read row["details"]?["polygonOutline"] as a closed ring of x,y objects. Do not count its repeated endpoint twice. Check details.holes before reporting net area. Use details.zCoordinate for elevation and details.thickness for thickness. Skip incomplete geometry with a reason.');
  }
  if (slabDetails || hints.length || /\b(?:GetDetails|GetDetailsOfElements|element details)\b/i.test(description)) {
    hints.push("Ctx.Ac.GetDetails returns System.Text.Json nodes. Project only requested, permitted fields into plain values or arrays before returning. Never return raw nodes or their Parent links. They can cause a serialization cycle. Do not repeat a write to fix a failed result. Read back existing elements first.");
  }
  return hints.length ? "\n\nStudio recipe guidance:\n" + hints.join("\n") : "";
}

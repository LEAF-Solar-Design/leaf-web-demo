import { angledDefaults, angledProposal } from "./archicadAngledSolar.js";
import { metricDescription } from "./metricDescription.js";
import { gridDefaults, gridProposal } from "./archicadGrid.js";
// Studio R01 v1.0.0, leaf-studio c72b327a. The source is a fixed package input.
// Never interpolate a customer's request, drawing data or tool name into C#.
import { constructionProposal, CLASH_REQUEST, GLASS_REQUEST, SLEEVE_REQUEST } from "./archicadConstruction.js";
import { routeProposal, routeDefaults } from "./archicadRoute.js";
import { solarProposal, solarDefaults } from "./archicadSolar.js";
import { wallProposal, wallDefaults } from "./archicadWalls.js";
import { slabProposal, slabDefaults } from "./archicadSlabs.js";
import selection from "./selectionRecipe.json" with { type: "json" };

const countOnly = /^(?:(?:build|create|make) (?:me )?an? (?:read-only )?(?:archicad )?(?:tool|plugin) (?:to |that )?)?count(?:s)? (?:the )?(?:(?:currently )?selected (?:elements|objects)|(?:current )?selection) by (?:element )?type[.!]?$/i;

const scheduleOnly = /^(?:(?:build|create|make|generate) (?:me )?an? )?(?:read-only )?(?:archicad )?(?:validated )?quantity schedule (?:of|for) (?:the )?(?:(?:currently )?selected (?:elements|objects)|(?:current )?selection) by (?:element )?type[.!]?$/i;

// Keep requests to inspect the current drawing distinct from requests to build
// a new tool. Only these two complete read-only construction recipes can unwrap.
function readOnlyConstruction(text:string) {
  const prefix=/^(?:build|create|make) (?:me )?an? (?:read-only )?(?:archicad )?(?:tool|plugin) to /i.exec(text);
  if (!prefix) return;
  const body=text.slice(prefix[0].length).toLowerCase();
  return [CLASH_REQUEST,GLASS_REQUEST].find(request=>request.toLowerCase()===body);
}

export function explicitSelectionBuild(text:string) {
  return /^(?:build|create|make) /i.test(text) && (countOnly.test(text) || !!readOnlyConstruction(text));
}

// Reuse the selection reader and batching policy. Only scalar type labels may
// enter the report. Never stringify nested properties from the details response.
function scheduleProposal(name?: string) {
  const body = selection.source.slice(0, -1);
  const label = body.indexOf('        var kind = row["type"]?.ToString();');
  if (label < 0 || selection.source.at(-1) !== "return new { selected = ids.Length, skipped, counts };") {
    throw new Error("Selection reader changed. Review the schedule projection.");
  }
  body.splice(label, 1,
    '        if (row["type"] is not System.Text.Json.Nodes.JsonValue label || !label.TryGetValue<string>(out var kind)) continue;',
    '        if (String.IsNullOrWhiteSpace(kind) || kind.Length > 128 || kind.Any(Char.IsControl)) continue;');
  return {
    name: name ?? "selection-schedule", version: "1.0.0",
    description: "Read the current selection and reconcile quantities by element type. Skip unavailable or invalid details. Exclude IDs and properties.",
    params: { type: "object", properties: {}, additionalProperties: false },
    returns: { type: "object", additionalProperties: false, required: ["selected", "skipped", "reported", "rows"],
      properties: { selected: { type: "integer" }, skipped: { type: "integer" }, reported: { type: "integer" },
        rows: { type: "array", items: { type: "object", additionalProperties: false,
          required: ["row_id", "element_type", "quantity"], properties: {
            row_id: { type: "string" }, element_type: { type: "string" }, quantity: { type: "integer" },
          } } } } },
    capabilities: ["drawing.read"], hosts: { archicad_min: 28 },
    timeout_ms: 30000, idempotent: true, lib: {},
    main_csx: [...body,
      'var rows = counts.Select(pair => new { row_id = "type:" + pair.Key, element_type = pair.Key, quantity = pair.Value }).ToArray();',
      'var reported = rows.Sum(row => row.quantity);',
      'if (reported + skipped != ids.Length) throw new InvalidOperationException("Selection totals do not reconcile.");',
      'return new { selected = ids.Length, skipped, reported, rows };',
    ].join("\n"),
  };
}

export function isArchicadGeometry(request?:string|null) {
  const text=request?.trim().replace(/\s+/g, " ");
  if(!text) return false;
  const metric=metricDescription(text) ?? text;
  return !!gridDefaults(metric) || !!routeDefaults(metric) || !!solarDefaults(text) || !!angledDefaults(text) ||
    !!wallDefaults(text) || !!slabDefaults(text);
}

export function isSelectionRecipe(request?: string | null): boolean {
  const text = request?.trim().replace(/\s+/g, " ");
  return !!text && (isArchicadGeometry(text) || explicitSelectionBuild(text) || countOnly.test(text) || scheduleOnly.test(text) ||
    [CLASH_REQUEST, GLASS_REQUEST, SLEEVE_REQUEST].some(request => text.toLowerCase() === request.toLowerCase()));
}

// Only restore an exact standalone request after the conversation model has
// chosen an ordinary new build. Never supply missing arguments or change target.
export function preserveSelectionRequest(
  args: Record<string, unknown>,
  turn: { studioDirect?: boolean; planMode: boolean; selectionRequest?: string },
) {
  const text = turn.selectionRequest?.trim().replace(/\s+/g, " ");
  if (!turn.studioDirect || turn.planMode || !isSelectionRecipe(text) ||
      args.target !== "archicad" || (args.mode !== undefined && args.mode !== "build") ||
      args.target_tool_name !== undefined || args.plan_confirmation_id !== undefined ||
      typeof args.description !== "string" || !args.description.trim()) return args;
  return { ...args, description: text };
}

function takeoffProposal(text:string, name?:string) {
  const metric=metricDescription(text) ?? text;
  return gridProposal(metric, name) ?? routeProposal(metric, name);
}

export function selectionProposal(description: string, name?: string) {
  const text = description.trim().replace(/\s+/g, " ");
  if (scheduleOnly.test(text)) return scheduleProposal(name);
  const fixed=readOnlyConstruction(text);
  if (fixed) return constructionProposal(fixed,name);
  if (!countOnly.test(text)) return takeoffProposal(text, name) ?? solarProposal(text, name) ?? angledProposal(text, name) ?? wallProposal(text, name) ?? slabProposal(text, name) ?? constructionProposal(text, name);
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
  if (/\b(?:sleeves?|risers?|panels?|glass|openings?|curtain\s*walls?)\b/i.test(description)) {
    hints.push("For a selection from the Archicad bridge use Ctx.Ac.GetReviewSelection() to expand selected curtain walls into panels, then Ctx.Ac.GetSelectionDetails(ids) in batches of up to 100. Read optional mark, properties, floorIndex, bounds3D and details. Units are metres. Use actual panel width and height from properties, never infer them from axis-aligned bounds. Report missing data, ambiguous matches and omitted objects. The preview selection can be partial. Reread the current model when run in Archicad. Default to read-only preview. Require explicit approval before drawing on a review copy.");
  }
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

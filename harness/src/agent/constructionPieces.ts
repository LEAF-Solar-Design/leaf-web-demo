import recipe from "./ductRecipe.json" with { type: "json" };
import { PANEL_PIECE, RISER_PIECE } from "./archicadConstruction.js";

// One geometry implementation serves both the stock command and model-authored
// scripts. Only the argument binding differs. No request text enters the library.
function ductLibrary(): string {
  const boundary = recipe.source.indexOf("JObject argsObj = Ctx.Args;");
  if (boundary < 0) throw new Error("Duct library needs the reviewed argument boundary");
  return [
    ...recipe.source.slice(0, boundary),
    `object Leaf_DraftDucts(double mainMm, bool seamsAtPorts, string axes, string sizes, string outlines, string tagsLayer, bool draw) {
    if (draw && !(Ctx.Args?["review_copy"] is JValue optIn && optIn.Value is bool approved && approved))
        throw new ArgumentException("Choose review_copy before drawing.");
    JObject argsObj = new JObject {
        ["main_width_mm"] = mainMm, ["fitting_seams"] = seamsAtPorts,
        ["centerline_layer"] = axes, ["size_tag_layer"] = sizes,
        ["duct_layer"] = outlines, ["tag_layer"] = tagsLayer, ["review_copy"] = draw
    };`,
    ...recipe.source.slice(boundary + 1), "}", "",
  ].join("\n");
}

const pieces = [
  { target: "branch", call: /\bLeaf_DraftDucts\s*\(/, file: "leaf-duct.csx", source: ductLibrary, write: true },
  { target: "archicad", call: /\bLeaf_PanelFaces\s*\(/, file: "leaf-panels.csx", source: () => PANEL_PIECE, write: false },
  { target: "archicad", call: /\bLeaf_RiserReview\s*\(/, file: "leaf-risers.csx", source: () => RISER_PIECE, write: true },
];

// Contribute only a referenced library. Retain the model's entry point,
// parameters, manifest and host. All package and host checks still run.
export function withConstructionPieces(proposal: Record<string, unknown>, target: string) {
  if (typeof proposal.main_csx !== "string" || !Array.isArray(proposal.capabilities) ||
      !proposal.lib || typeof proposal.lib !== "object" || Array.isArray(proposal.lib)) return proposal;
  let main = proposal.main_csx;
  const lib = { ...proposal.lib };
  let changed = false;
  for (const piece of pieces) {
    if (target !== piece.target || !piece.call.test(main)) continue;
    if (!proposal.capabilities.includes("drawing.read") || (piece.write && !proposal.capabilities.includes("drawing.write")))
      throw new Error("Construction call requires drawing.read" + (piece.write ? " and drawing.write" : ""));
    const path = "lib/" + piece.file;
    const load = '#load "' + path + '"';
    if (!main.split(/\r?\n/).some(line => line.trim() === load)) main = load + "\n" + main;
    Object.assign(lib, { [piece.file]: piece.source() });
    changed = true;
  }
  return changed ? { ...proposal, main_csx: main, lib } : proposal;
}

export function constructionGuide(target: string, description: string) {
  const hints = [];
  if (target === "branch" && /\b(?:ducts?|ductwork|ventilation)\b/i.test(description))
    hints.push(`object Leaf_DraftDucts(double mainMm, bool seamsAtPorts, string axes, string sizes, string outlines, string tagsLayer, bool draw) reads orthogonal polylines and branch size notes in mm on the supplied layers in a metre drawing. Does the full joined outline, tees, elbows, optional seams, boxed tags, leaders, obstacle avoidance and duplicate check. Returns counts, sizes, tags and changes. Supply the requested layers, main mm and seams setting. Return its result directly. No outer transaction.`);
  if (target === "archicad" && /\b(?:panels?|glass|curtain\s*walls?)\b/i.test(description))
    hints.push(`Leaf_PanelFaces(string className) returns IReadOnlyList<(string guid,string mark,double width_mm,double height_mm)> from selected walls or panels. It reads the selection, expands walls, batches details, filters visible panels by className, and measures polygon XY span and Z range in mm. Use its result with LINQ. Write the requested grouping and handling for empty marks. No Ctx.Ac or JSON parsing needed. Only drawing.read.`);
  if (target === "archicad" && /\b(?:sleeves?|risers?)\b/i.test(description))
    hints.push(`object Leaf_RiserReview(int toleranceMm, int reviewFloor, bool draw) matches selected S- and P- objects by numeric suffix and floor and reads their plan centres. It returns marks, positions, distances, flags, proposed scalloped clouds or idempotent writes on a confirmed review floor. Return its result directly. Use an integer review_floor input and tolerance_mm in mm.`);
  if (!hints.length) return "";
  return "\n\nConstruction library available for new plugins. Prefer these exact C# calls when applicable. Write your own main_csx, inputs and defaults for the user's request. Do not implement these functions. Submit lib:{} and Studio supplies #load and the reviewed code. For functions with draw, declare drawing.read and drawing.write and a boolean review_copy parameter default false. Pass draw only when review_copy is explicitly true.\n" + hints.join("\n");
}

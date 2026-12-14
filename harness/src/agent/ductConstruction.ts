import recipe from "./ductRecipe.json" with { type: "json" };

export const DUCT_REQUEST = "Turn orthogonal supply centerlines into double-line ductwork and tag the fittings.";
export function isDuctRequest(text: string) {
  return text.trim().replace(/\s+/g, " ").toLowerCase() === DUCT_REQUEST.toLowerCase();
}

// Custom requests and revisions continue through the ordinary author.
export function ductProposal(description: string, name?: string) {
  if (!isDuctRequest(description)) return undefined;
  return {
    name: name ?? "supply-duct-review", version: "3.1.1",
    description: "Use orthogonal supply lines in metres. Leave width_mm blank to read branch notes. Optional main_width_mm widens one continuous main through every tee. Enable fitting_seams for port lines. Preview before enabling review_copy. Use fresh layers for revisions.",
    params: recipe.params,
    returns: { type: "object" },
    capabilities: ["drawing.read", "drawing.write"],
    hosts: { min_release: 2023, min_host_api: 1 },
    timeout_ms: 30000, idempotent: false, lib: {},
    main_csx: recipe.source.join("\n") + "\n",
  };
}

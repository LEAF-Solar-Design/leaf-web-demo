import { createHash } from "node:crypto";
import { isDeepStrictEqual } from "node:util";
import type { ReadonlyFsTenantRepoTool } from "../vendor/mushy-author/ports/index.js";
import recipe from "./ductRecipe.json" with { type: "json" };

export const DUCT_REQUEST = "Turn orthogonal supply centerlines into double-line ductwork and tag the fittings.";
export function isDuctRequest(text: string) {
  return text.trim().replace(/\s+/g, " ").toLowerCase() === DUCT_REQUEST.toLowerCase();
}

// Custom requests continue through the ordinary author.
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

export const DUCT_UPGRADE_REQUEST = "Upgrade supply duct review to avoid room number blocks.";

// Only the shipped 3.1.0 recipe is replaceable. An ordinary revision may
// contain user edits, so never substitute a recipe on the basis of its name.
export function ductUpgradeProposal(input: {
  target?: string;
  description: string;
  toolName?: string;
  revision?: { packagePath: string; version: string };
  fsTenantRepo: Pick<ReadonlyFsTenantRepoTool, "listDir" | "readFile">;
}) {
  const name = "supply-duct-review";
  const path = "branch-tools/supply-duct-review";
  // For an unplanned Branch revision the server binds the target by package path.
  // A plan can also supply a name. It must agree with the bound path.
  if ((input.target ?? "branch") !== "branch" || input.description !== DUCT_UPGRADE_REQUEST ||
      (input.toolName !== undefined && input.toolName !== name) ||
      input.revision?.version !== "3.1.0" || input.revision.packagePath !== path)
    return undefined;

  const repo = input.fsTenantRepo;
  const digest = (file: string) => createHash("sha256").update(repo.readFile(path + "/" + file)).digest("hex");
  const proposal = ductProposal(DUCT_REQUEST, name)!;
  const { main_csx: _main, lib: _lib, ...manifest } = proposal;
  const refuse = () => { throw new Error("Duct review differs from the stock 3.1.0 package. Request a custom revision to preserve these edits."); };
  if (!isDeepStrictEqual(repo.listDir(path).slice().sort(), ["lib", "main.csx", "tool.json"]) ||
      !isDeepStrictEqual(repo.listDir(path + "/lib"), ["leaf-std.csx"]) ||
      digest("main.csx") !== "8176f46ae4e1c5b8338d74ed411d66d47b1ff30468860250be1e8d97ed1fed90" ||
      digest("lib/leaf-std.csx") !== "87f5edafa27642f3859a7f0b524c958043998ae2d3093eeea96cd996cb06218f")
    return refuse();

  const { provenance, ...prior } = JSON.parse(repo.readFile(path + "/tool.json"));
  if (!provenance || provenance.author !== "agent" || typeof provenance.session !== "string" ||
      !provenance.session.startsWith("branch-author:") ||
      typeof provenance.created !== "string" || typeof provenance.modified !== "string" ||
      !isDeepStrictEqual(Object.keys(provenance).sort(), ["author", "created", "modified", "session"]) ||
      !isDeepStrictEqual(prior, { ...manifest, version: "3.1.0", entry: "main.csx", review: { status: "unreviewed" } }))
    return refuse();
  return proposal;
}

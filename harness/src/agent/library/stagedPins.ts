import { CLASH_REQUEST, GLASS_REQUEST } from "../archicadConstruction.js";
import { selectionProposal } from "../archicadRecipes.js";
import { prepareBranchPackage } from "../../vendor/mushy-author/registry/branchPackageSchema.js";
import { branchPackageDigest, type BranchSubmissionResult } from "../../vendor/mushy-author/agent/tools/submitBranchToolProposal.js";
import { composeLibrary } from "./compose.js";
import { forScope } from "./registry.js";

const recipes = [
  ["selection-count", "Count selected elements by type."],
  ["selection-schedule", "Create a quantity schedule of selected elements by type."],
  ["clash-report", CLASH_REQUEST],
  ["glass-schedule", GLASS_REQUEST],
] as const;

// Keep provenance on the project revision, outside the validated package.
// A name or a model-supplied lock cannot establish a match.
export function stagedPins(tenantId:string, submission:Pick<BranchSubmissionResult,"manifest"|"contents"|"package_digest">):string {
  const {manifest, contents, package_digest} = submission;
  const {session, created} = manifest.provenance;
  for (const [suffix, request] of recipes) {
    const proposal = selectionProposal(request, manifest.name);
    if (!proposal || proposal.main_csx !== contents["main.csx"]) continue;
    const {files} = prepareBranchPackage(proposal,session,new Date(created),"archicad");
    if (Object.keys(files).length !== Object.keys(contents).length ||
        !Object.entries(files).every(([key,value])=>contents[key]===value) ||
        branchPackageDigest(files)!==package_digest) return "";
    const ref = "leaf.recipe.archicad."+suffix;
    const result = composeLibrary(forScope({tenantId, projectIds:[]}), {
      version:1,host:"archicad",nodes:[{id:"recipe",ref}],connections:[],
    },{requiredOnly:true});
    if (!("valid" in result) || !result.valid || !result.lock_proposal ||
        result.required_permissions.length!==1 || result.required_permissions[0]!=="drawing.read" ||
        manifest.capabilities.length!==1 || manifest.capabilities[0]!=="drawing.read") return "";
    const entries = result.lock_proposal.entries;
    if (!entries[ref] || Object.values(entries).some(e=>e.visibility!=="public")) return "";
    return "\n\nStudio-Package-SHA256: "+package_digest+"\nStudio-Library-Lock: "+JSON.stringify({entries});
  }
  return "";
}

import { solarBuildInput } from "./solarBuildInput.js";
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

// Recover only numeric parameters. Regeneration below must match every file byte.
function solarRequest(source:string) {
  if (!source?.startsWith("int w = ")) return;
  const header = source.slice(0, 2048).split("\n",3);
  const [w,h] = header[0].match(/\d+/g)?.map(Number) ?? [];
  const blocked = header[1]?.match(/\d+/g)?.map(Number) ?? [];
  const defaults = header[2]?.match(/\d+/g)?.map(Number);
  if (blocked.length>132 || blocked.length%4 || defaults?.length!==6) return;
  const exclusions = [];
  for (let i=0;i<blocked.length;i+=4) exclusions.push(blocked.slice(i,i+4).map(n=>n/1000));
  const [setback_mm,panel_width_mm,panel_depth_mm,gap_x_mm,gap_y_mm,watts] = defaults;
  return solarBuildInput({site_width_mm:w,site_depth_mm:h,exclusions,setback_mm,
    panel_width_mm,panel_depth_mm,gap_x_mm,gap_y_mm,watts})?.author_tool.description;
}

// Keep provenance on the project revision, outside the validated package.
// A name or a model-supplied lock cannot establish a match.
export function stagedPins(tenantId:string, submission:Pick<BranchSubmissionResult,"manifest"|"contents"|"package_digest">):string {
  const {manifest, contents, package_digest} = submission;
  const {session, created} = manifest.provenance;
  const solar = solarRequest(contents["main.csx"]);
  const candidates = solar ? [["solar-field",solar] as const] : recipes;
  for (const [suffix, request] of candidates) {
    const proposal = selectionProposal(request, manifest.name);
    if (!proposal || proposal.main_csx !== contents["main.csx"]) continue;
    const {files} = prepareBranchPackage(proposal,session,new Date(created),"archicad");
    if (Object.keys(files).length !== Object.keys(contents).length ||
        !Object.entries(files).every(([key,value])=>contents[key]===value) ||
        branchPackageDigest(files)!==package_digest) return "";
    const ref = "leaf.recipe.archicad."+suffix;
    const result = composeLibrary(forScope({tenantId, projectIds:[]}), {
      version:1,host:"archicad",nodes:[{id:"recipe",ref:solar ? ref+"@1.0.0" : ref}],connections:[],
    },{requiredOnly:true});
    if (!("valid" in result) || !result.valid || !result.lock_proposal ||
        (solar ? result.required_permissions.length!==0 || manifest.capabilities.length!==0 :
        result.required_permissions.length!==1 || result.required_permissions[0]!=="drawing.read" ||
        manifest.capabilities.length!==1 || manifest.capabilities[0]!=="drawing.read")) return "";
    const entries = result.lock_proposal.entries;
    if (!entries[ref] || Object.values(entries).some(e=>e.visibility!=="public")) return "";
    return "\n\nStudio-Package-SHA256: "+package_digest+"\nStudio-Library-Lock: "+JSON.stringify({entries});
  }
  return "";
}

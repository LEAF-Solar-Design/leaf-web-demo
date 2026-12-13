import { expect, it, vi } from "vitest";
import { archicadGuide, selectionProposal } from "../src/agent/archicadRecipes.js";
import { runBranchTargetSession, type BranchAuthorInput, type BranchAuthorSdk } from "../src/vendor/mushy-author/agent/branchTargetPrompt.js";
import { prepareBoundBranchPackage } from "../src/vendor/mushy-author/agent/tools/submitBranchToolProposal.js";

const description = "Build an Archicad tool that counts selected elements by type.";
const input: BranchAuthorInput = {
  target: "archicad", description, toolName: "selected-types", repoDir: process.cwd(), systemPrompt: "",
  grant: {kind:"api_key", apiKey:"unused"}, fsTenantRepo: {} as BranchAuthorInput["fsTenantRepo"],
  submitBranchToolProposal: vi.fn(),
};

it("uses the normal Archicad package validator and honors the approved name without calling a model", async () => {
  const submit = vi.fn();
  const sdkImport = vi.fn(async (): Promise<BranchAuthorSdk> => { throw Error("unexpected model call"); });
  const r = await runBranchTargetSession({...input,submitBranchToolProposal:submit},{sdkImport});
  expect(submit).toHaveBeenCalledTimes(1);
  expect(sdkImport).not.toHaveBeenCalled();
  expect(r.telemetry).toMatchObject({turns:0,output_tokens:0,input_tokens:0});
  const p=prepareBoundBranchPackage(submit.mock.calls[0][0],"selection-test",new Date(),input.toolName,"archicad");
  expect(p.manifest.capabilities).toEqual(["drawing.read"]);
  expect(p.files["main.csx"]).toContain("Ctx.Ac.GetSelection()");
  expect(p.files["main.csx"]).not.toMatch(/Ctx\.Ac\.(Delete|Move|Create)/);
});

it("does not report completion when the compile gate rejects", async () => {
  await expect(runBranchTargetSession({...input,submitBranchToolProposal:()=>{throw Error("compile refused");}},{})).rejects.toThrow(/compile refused/);
});

it("leaves edits, unsupported hosts, extra requirements and questions to the normal author",async()=>{
  for(const extra of [{target:"branch" as const},{target:"revit" as const},{revision:{version:"1.0.0",packagePath:"old"}},
    {description:"Count selected elements by type and export CSV"},{description:"Can you count selected elements by type?"}]){
    const sdkImport=vi.fn(async ():Promise<BranchAuthorSdk>=>{throw Error("general route");});
    await expect(runBranchTargetSession({...input,...extra},{sdkImport})).rejects.toThrow();
    expect(sdkImport).toHaveBeenCalledOnce();
  }
  expect(selectionProposal("Do not count selected elements by type")).toBeUndefined();
});

it("only retrieves relevant static guidance",()=>{
  expect(archicadGuide("Show walls on level 1")).toBe("");
  expect(archicadGuide("Count the selection grouped by layer MY_PRIVATE_LAYER")).not.toContain("MY_PRIVATE_LAYER");
  expect(archicadGuide("Count the selection grouped by layer")).toContain("GetDetails");
  expect(archicadGuide("Build a slab grid with a service opening")).toContain("full footprints");
});

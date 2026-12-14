import { execFileSync } from "node:child_process";
import { mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { Ajv } from "ajv";
import { expect, it, vi } from "vitest";
import { GLASS_REQUEST, SLEEVE_REQUEST } from "../src/agent/archicadConstruction.js";
import { preserveSelectionRequest } from "../src/agent/archicadRecipes.js";
import { runBranchTargetSession, type BranchAuthorInput } from "../src/vendor/mushy-author/agent/branchTargetPrompt.js";
import { branchCompileCheck } from "../src/vendor/mushy-author/agent/tools/branchCompileCheck.js";
import { submitBranchToolProposal } from "../src/vendor/mushy-author/agent/tools/submitBranchToolProposal.js";

const cases = [
  { description: GLASS_REQUEST, toolName: "selected-glass", capabilities: ["drawing.read"] },
  { description: SLEEVE_REQUEST, toolName: "review-sleeves", capabilities: ["drawing.read", "drawing.write"] },
];

it.each(cases)("submits and validates $toolName through Studio without a model", async ({ description, toolName, capabilities }) => {
  const repoDir = mkdtempSync(join(tmpdir(), "archicad-author-"));
  try {
    const restored = preserveSelectionRequest(
      { mode: "build", target: "archicad", description: "Inspect selection" },
      { studioDirect: true, planMode: false, selectionRequest: description },
    );
    expect(restored.description).toBe(description);
    const sdkImport = vi.fn(async () => { throw new Error("Unexpected model request"); });
    const submit = vi.fn((proposal: unknown) => submitBranchToolProposal(repoDir, proposal, {
      target: "archicad", toolName, session: "construction-test",
    }));
    const result = await runBranchTargetSession({
      target: "archicad", description: String(restored.description), toolName, repoDir, systemPrompt: "",
      grant: { kind: "api_key", apiKey: "unused" }, fsTenantRepo: {} as BranchAuthorInput["fsTenantRepo"],
      submitBranchToolProposal: submit,
    }, { sdkImport });
    expect(sdkImport).not.toHaveBeenCalled();
    expect(result.telemetry).toMatchObject({ turns: 0, input_tokens: 0, output_tokens: 0 });
    expect(submit).toHaveBeenCalledTimes(1);
    const pkg = submit.mock.results[0].value;
    expect(pkg.manifest).toMatchObject({ name: toolName, capabilities, hosts: { archicad_min: 28 } });
    expect(pkg.package_path).toBe("archicad-tools/" + toolName);
    const ajv = new Ajv();
    expect(ajv.compile(pkg.manifest.params)({})).toBe(true);
    const validate = ajv.compile(pkg.manifest.returns);

    // CI with the Archicad host installed also compiles the actual submitted bytes
    // and checks that populated return values conform to the published schema.
    const bin = process.env.LEAF_ARCHICAD_COMPILE_BIN;
    if (!bin) return;
    const compiled = await branchCompileCheck(toolName, pkg.contents, { host: "archicad", bin, timeoutMs: 30000 });
    expect(compiled).toMatchObject({ status: "accept", host: "archicad", summary: { errors: 0 } });
    const item = (id: number, type: string, mark: string, x: number) => ({
      elementId: { guid: "a2123456-7890-4000-8000-" + String(id).padStart(12, "0") },
      type, mark, floorIndex: 0, details: {}, properties: { width: 1.5, height: 3.6 },
      bounds3D: { xMin: x, xMax: x + 0.1, yMin: 0, yMax: 0.1, zMin: 0, zMax: 1 },
    });
    const elements = [item(1, "Opening", "S-1", 0), item(2, "Object", "P-1", 0.45),
      item(3, "CurtainWallPanel", "GL-1", 3)];
    const seed = join(repoDir, "selection.json");
    writeFileSync(seed, JSON.stringify({ archicad: { version: 1, elements,
      selectedIds: elements.map(e => e.elementId.guid), coveredTypes: elements.map(e => e.type) } }));
    const response = JSON.parse(execFileSync(bin, ["run", join(repoDir, pkg.package_path), "--emulate", "--seed", seed],
      { encoding: "utf8", timeout: 30000, windowsHide: true }));
    expect(response).toMatchObject({ ok: true, mode: "emulate", non_read_calls: 0 });
    expect(response.returned.rows).toHaveLength(1);
    expect(validate(response.returned), JSON.stringify(validate.errors)).toBe(true);
  } finally {
    rmSync(repoDir, { recursive: true, force: true });
  }
}, 65000);

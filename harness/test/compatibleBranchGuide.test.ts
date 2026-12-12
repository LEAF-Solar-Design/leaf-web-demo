import { expect, it } from "vitest";
import { runBranchTargetSession, type BranchAuthorInput, type BranchAuthorSdk } from "../src/vendor/mushy-author/agent/branchTargetPrompt.js";

async function capture(description: string, baseUrl?: string, target?: BranchAuthorInput["target"]) {
  let prompt: unknown;
  const sdk: BranchAuthorSdk = {
    tool: name => name,
    createSdkMcpServer: options => options,
    query({ options }) {
      prompt = options.systemPrompt;
      throw new Error("capture only");
    },
  };
  await expect(runBranchTargetSession({
    description, target, systemPrompt: "shared prefix", repoDir: process.cwd(),
    grant: { kind: "api_key", apiKey: "fake-key", baseUrl, model: "arbitrary-model" },
    fsTenantRepo: {} as BranchAuthorInput["fsTenantRepo"],
    submitBranchToolProposal() { throw new Error("unexpected submission"); },
  }, { sdkImport: async () => sdk })).rejects.toThrow();
  expect(typeof prompt).toBe("string");
  return prompt as string;
}

it("selects a static boundary example without copying tenant content", async () => {
  const prompt = await capture("tenant-private Polyline2d", "https://llm-mini.leafdesign.ai");
  expect(prompt).toMatch(/^shared prefix\s+Branch submission checklist/);
  expect(prompt).toContain("LegacyLength");
  expect(prompt).not.toMatch(/tenant-private|fake-key/);
  expect(await capture("report legacy polylines", "http://127.0.0.1:8080")).toBe(prompt);
});

it("omits geometry for unrelated requests and leaves the default route alone", async () => {
  const prompt = await capture("count blocks", "http://127.0.0.1:8080");
  expect(prompt).toContain("Branch submission checklist");
  expect(prompt).not.toContain("LegacyLength");
  expect(await capture("legacy polylines")).toBe("shared prefix");
});

it.each(["archicad", "revit"] as const)("leaves %s alone", async target => {
  expect(await capture("polylines", "http://127.0.0.1:8080", target)).not.toContain("Branch submission checklist");
});

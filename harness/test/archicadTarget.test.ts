import { execFileSync } from "node:child_process";
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import { afterEach, describe, expect, it, vi } from "vitest";
import { FakeAgentRunner } from "../src/ports/fakes/fakeAgentRunner.js";
import { FakeBrokerApsClient } from "../src/ports/fakes/fakeBrokerApsClient.js";
import type { HarnessPorts, StageCustomizationRequest } from "../src/ports/index.js";
import { AuthorLoop } from "../src/vendor/mushy-author/agent/authorLoop.js";
import {
  branchTargetPrompt, runBranchTargetSession, type BranchAuthorSdk,
} from "../src/vendor/mushy-author/agent/branchTargetPrompt.js";
import * as checker from "../src/vendor/mushy-author/agent/tools/branchCompileCheck.js";
import { FsTenantRepo } from "../src/vendor/mushy-author/agent/tools/fsTenantRepo.js";
import {
  prepareBranchPackage, validateBranchPackage, type BranchToolProposal,
} from "../src/vendor/mushy-author/registry/branchPackageSchema.js";

const proposal: BranchToolProposal = {
  name: "test-archicad",
  version: "1.0.0",
  description: "Test package",
  params: { type: "object" },
  returns: { type: "boolean" },
  capabilities: ["drawing.read"],
  hosts: { archicad_min: 28 },
  timeout_ms: 1000,
  idempotent: true,
  main_csx: '#load "lib/shared.csx"\nreturn 1 < 2;\n',
  lib: { "shared.csx": "int answer = 42;\n" },
};
const invalidSource = proposal.main_csx.replace("<", "&lt;");
const branchHosts = { min_release: 2025, min_host_api: 2 };
const fixture = fileURLToPath(new URL("./fixtures/archicad-check/check.mjs", import.meta.url));
const roots: string[] = [];

function tempRoot() {
  const root = mkdtempSync(join(tmpdir(), "archicad-target-"));
  roots.push(root);
  return root;
}

function configureChecker(): checker.BranchCompileOptions {
  if (process.platform === "win32") {
    // Windows needs the Node executable to run an .mjs fixture with shell:false.
    vi.stubEnv("LEAF_ARCHICAD_COMPILE_BIN", fixture);
    return { host: "archicad", command: [process.execPath, fixture] };
  }
  const executable = join(tempRoot(), "check.mjs");
  writeFileSync(executable, readFileSync(fixture), { mode: 0o700 });
  vi.stubEnv("LEAF_ARCHICAD_COMPILE_BIN", executable);
  return { host: "archicad" };
}

afterEach(() => {
  checker.setBranchCompileNet48CheckForTests(null);
  vi.restoreAllMocks();
  vi.unstubAllEnvs();
  for (const root of roots.splice(0)) rmSync(root, { recursive: true, force: true });
});

describe("Archicad authoring target", () => {
  it.each(["branch", "archicad"] as const)("selects the prompt and hosts schema for %s", async target => {
    const root = tempRoot();
    let prompt = "";
    const sdk: BranchAuthorSdk = {
      tool(name, _description, shape) {
        if (name === "submitBranchToolProposal") {
          const { hosts } = (shape as { shape: { hosts: { safeParse: (value: unknown) => { success: boolean } } } }).shape;
          expect(hosts.safeParse(proposal.hosts).success).toBe(target === "archicad");
          expect(hosts.safeParse(branchHosts).success).toBe(target === "branch");
        }
      },
      createSdkMcpServer: () => ({}),
      query(input) {
        prompt = input.prompt;
        return {
          close() {},
          async *[Symbol.asyncIterator]() { yield { type: "result", subtype: "success" }; },
        };
      },
    };
    await expect(runBranchTargetSession({
      description: "Build a tool",
      systemPrompt: branchTargetPrompt(),
      ...(target === "archicad" ? { target } : {}),
      repoDir: root,
      grant: { kind: "api_key", apiKey: "fixture" },
      fsTenantRepo: new FsTenantRepo(root),
      submitBranchToolProposal: () => { throw new Error("no submission requested"); },
    }, { sdkImport: async () => sdk })).rejects.toMatchObject({ reason: { code: "branch_author_no_submission" } });
    expect(prompt).toContain(target === "archicad" ? "Leaf's Archicad ScriptHost" : "Branch's ScriptHost");
    if (target === "archicad") expect(prompt).toContain("Ctx.Ac.CreateSlabs");
  });

  it("validates only the hosts and parameter features enabled for the trusted target", () => {
    const { manifest, files } = prepareBranchPackage(proposal, "fixture", undefined, "archicad");
    const validate = (changes: Record<string, unknown>) =>
      validateBranchPackage({ ...manifest, ...changes }, files, proposal.name, "archicad");
    expect(validate({})).toEqual([]);
    for (const hosts of [branchHosts, { ...branchHosts, archicad_min: 28 }, { archicad_min: 29 }]) {
      expect(validate({ hosts })).toEqual([expect.objectContaining({ rule: "V10", path: "hosts" })]);
    }
    const pick = { type: "string", "x-leaf-pick": { prompt: "Pick a line", dxf: ["LINE"] } };
    for (const params of [
      { type: "object", properties: { handle: pick } },
      { type: "object", properties: { hands: { type: "array", items: pick } } },
    ]) {
      expect(validate({ params })).toEqual([expect.objectContaining({ rule: "V7", path: "params" })]);
    }
    expect(prepareBranchPackage({
      ...proposal, hosts: branchHosts, params: { type: "object", properties: { handle: pick } },
    }, "fixture").manifest.hosts).toEqual(branchHosts);
    expect(() => prepareBranchPackage(proposal, "fixture")).toThrow("V10");
  });

  it("checks the package directory and maps the ScriptHost exit and JSON line", async () => {
    const options = configureChecker();
    const compile = (main_csx: string) => checker.branchCompileCheck(proposal.name,
      prepareBranchPackage({ ...proposal, main_csx }, "fixture", undefined, "archicad").files, options);
    await expect(compile(proposal.main_csx)).resolves.toMatchObject({
      status: "accept", host: "archicad", summary: { pass: true, decision: "accept", errors: 0 },
    });
    await expect(compile(invalidSource)).resolves.toMatchObject({
      status: "refused", summary: { pass: false, decision: "compile_failed", errors: 2 },
      structured: [
        { code: "CS1525", file: "main.csx", line: 2, column: 0, message: "Invalid expression term" },
        { code: "CS0103", file: "lib/shared.csx", line: 1, column: 0, message: "Unknown name" },
      ],
    });
    for (const source of ["malformed", "host error"]) {
      await expect(compile(source)).resolves.toMatchObject({ status: "unavailable", code: "bad_output" });
    }
    vi.stubEnv("LEAF_ARCHICAD_COMPILE_BIN", join(tempRoot(), "missing"));
    const files = prepareBranchPackage(proposal, "fixture", undefined, "archicad").files;
    await expect(checker.branchCompileCheck(proposal.name, files, { host: "archicad" }))
      .resolves.toMatchObject({ status: "unavailable", code: "spawn_failed" });
    vi.stubEnv("LEAF_ARCHICAD_COMPILE_BIN", undefined);
    await expect(compile(proposal.main_csx)).resolves.toMatchObject({ status: "unavailable", code: "not_configured" });
  });

  it("stages only compiled bytes under archicad-tools and binds resume to the target", async () => {
    const options = configureChecker();
    if (options.command) {
      const compile = checker.branchCompileCheck;
      vi.spyOn(checker, "branchCompileCheck").mockImplementation((name, files, opts) =>
        compile(name, files, opts?.host === "archicad" ? { ...opts, command: options.command } : opts));
    }
    vi.stubEnv("LEAF_BRANCH_COMPILE_CHECK", "off");
    const net48 = vi.fn<typeof checker.branchCompileCheck>();
    checker.setBranchCompileNet48CheckForTests(net48);
    const root = tempRoot();
    const git = (cwd: string, ...args: string[]) => execFileSync("git", args, { cwd, encoding: "utf8" });
    const seed = join(root, "seed");
    git(root, "init", "--initial-branch=main", seed);
    writeFileSync(join(seed, "registry.json"), "[]");
    writeFileSync(join(seed, ".gitattributes"), "archicad-tools/**/*.csx text eol=lf\n");
    git(seed, "add", "registry.json", ".gitattributes");
    git(seed, "-c", "user.name=Leaf test", "-c", "user.email=test@example.invalid", "commit", "-m", "seed");
    const bare = join(root, "tenant.git");
    git(root, "clone", "--bare", seed, bare);
    const authorizePublish = vi.fn(async () => {});
    const ports: HarnessPorts = {
      oauth: { getGrant: async () => ({ kind: "api_key", apiKey: "fixture" }) },
      tenantRepo: {
        checkout: async () => { throw new Error("unexpected live checkout"); },
        bare: async () => ({ dir: bare }),
        withTenantLease: async (_tenant, action) => action(async operation => operation()),
      },
      broker: new FakeBrokerApsClient(),
      agentRunner: new FakeAgentRunner(),
      customizationCoordination: { recordStaged: async () => {}, authorizePublish },
    };
    let runs = 0;
    let mainSource = proposal.main_csx;
    const loop = new AuthorLoop(ports, async ({ target, systemPrompt, submitBranchToolProposal }) => {
      runs++;
      expect(target).toBe("archicad");
      expect(systemPrompt).toContain("Leaf's Archicad ScriptHost");
      await expect(submitBranchToolProposal({ ...proposal, main_csx: invalidSource })).rejects.toMatchObject({
        compile: { summary: { decision: "compile_failed" } },
      });
      await submitBranchToolProposal({ ...proposal, main_csx: mainSource });
      return { preview: "Archicad fixture" };
    });
    const request: StageCustomizationRequest = {
      changeSetId: "e37919b5-5ccc-4731-8a1c-7f381d5d0954",
      expectedBaseSha: git(bare, "rev-parse", "main").trim(),
      platformRelease: "test",
      workspaceContractDigest: "test",
      idempotencyKey: "archicad-stage",
      target: "archicad",
      toolName: proposal.name,
    };
    const stage = (overrides: Partial<StageCustomizationRequest> = {}) =>
      loop.stage("fixture-tenant", "Build an Archicad tool", { ...request, ...overrides });
    await expect(stage({ targetToolName: proposal.name })).rejects.toMatchObject({ status: 422 });
    const { receipt, compile_attempts } = await stage();
    const path = `archicad-tools/${proposal.name}`;
    expect(receipt).toMatchObject({ target: "archicad", package_path: path,
      package_files: [`${path}/lib/shared.csx`, `${path}/main.csx`, `${path}/tool.json`] });
    expect(compile_attempts?.map(attempt => attempt.decision)).toEqual(["compile_failed", "accept"]);
    expect(git(bare, "show", `${receipt.staged_commit}:${path}/main.csx`)).toBe(proposal.main_csx);
    expect(git(bare, "show", `${receipt.staged_commit}:${path}/lib/shared.csx`)).toBe(proposal.lib["shared.csx"]);
    await expect(stage()).resolves.toEqual({ receipt });
    await expect(stage({ toolName: "other-tool" })).rejects.toMatchObject({ status: 409 });
    for (const target of ["branch", "studio"] as const) {
      await expect(stage({ target })).rejects.toMatchObject({ status: 409 });
    }
    await expect(loop.publish(receipt, request.expectedBaseSha)).rejects.toMatchObject({ status: 422 });
    await expect(loop.stageRemoval("fixture-tenant", {
      ...request, toolName: proposal.name, expectedCatalogDigest: receipt.catalog_digest,
    })).rejects.toMatchObject({ status: 409 });
    expect(authorizePublish).not.toHaveBeenCalled();
    expect(net48).not.toHaveBeenCalled();
    expect(runs).toBe(1);

    // The compiler accepts CRLF. Git normalizes it, so neither the initial
    // attempt nor a retry may expose the resulting commit as a staged package.
    mainSource = proposal.main_csx.replaceAll("\n", "\r\n");
    const changeSetId = "da555fde-8a6c-40d2-84c1-822d08e35498";
    for (const expectedRuns of [2, 3]) {
      await expect(stage({ changeSetId })).rejects.toMatchObject({
        status: 422, message: "committed Archicad package differs from compiled bytes",
      });
      expect(git(bare, "rev-parse", `refs/leaf/changes/${changeSetId}`).trim()).toBe(request.expectedBaseSha);
      expect(runs).toBe(expectedRuns);
    }
  });
});

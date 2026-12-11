import { execFileSync } from "node:child_process";
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import { afterEach, describe, expect, it, vi } from "vitest";
import { ConverseLoop, authorStageModelView, projectAuthorStageResult, type ConverseMessageInput, type ConversePorts } from "../src/agent/converseLoop.js";
import { BuildPlan } from "../src/agent/buildPlan.js";
import { FakeAgentRunner } from "../src/ports/fakes/fakeAgentRunner.js";
import { FakeBrokerApsClient } from "../src/ports/fakes/fakeBrokerApsClient.js";
import { FakeGateClient } from "../src/ports/fakes/fakeGateClient.js";
import { FakeSessionStore } from "../src/ports/fakes/fakeSessionStore.js";
import { HttpAppRunClient } from "../src/ports/impl/appRunClient.js";
import type { HarnessPorts, SpineToolResult, StageCustomizationRequest } from "../src/ports/index.js";
import { AuthorLoop } from "../src/vendor/mushy-author/agent/authorLoop.js";
import { revitTargetPrompt } from "../src/vendor/mushy-author/agent/revitTargetPrompt.js";
import {
  branchTargetPrompt, runBranchTargetSession, type BranchAuthorSdk,
} from "../src/vendor/mushy-author/agent/branchTargetPrompt.js";
import * as checker from "../src/vendor/mushy-author/agent/tools/branchCompileCheck.js";
import { FsTenantRepo } from "../src/vendor/mushy-author/agent/tools/fsTenantRepo.js";
import { submitBranchToolProposal } from "../src/vendor/mushy-author/agent/tools/submitBranchToolProposal.js";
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
const stageJob = {
  contract: "leaf.customization-stage-job.v1",
  change_set_id: "e37919b5-5ccc-4731-8a1c-7f381d5d0954",
  status: "queued",
  tool_target: "archicad",
};
const fixture = fileURLToPath(new URL("./fixtures/archicad-check/check.mjs", import.meta.url));
const roots: string[] = [];

function tempRoot() {
  const root = mkdtempSync(join(tmpdir(), "archicad-target-"));
  roots.push(root);
  return root;
}

function configureChecker() {
  const root = tempRoot();
  const executable = join(root, "check.mjs");
  writeFileSync(executable, readFileSync(fixture), { mode: 0o700 });
  vi.stubEnv("LEAF_ARCHICAD_COMPILE_BIN", executable);
  const options: checker.BranchCompileOptions = { host: "archicad" };
  if (process.platform === "win32") {
    // Windows needs the Node executable to run an .mjs fixture with shell:false.
    options.command = [process.execPath, executable];
  }
  return { options, witness: join(root, "checked-bytes.json") };
}

function submittingSdk(
  proposals: unknown[],
  inspectReply?: (reply: { isError?: boolean; content: Array<{ text: string }> }) => void,
): BranchAuthorSdk {
  let submit: ((proposal: unknown) => Promise<void>) | undefined;
  return {
    tool(name, _description, schema, handler) {
      if (name !== "submitBranchToolProposal") return;
      const parser = schema as { parse(value: unknown): Record<string, unknown> };
      submit = async proposal => {
        const reply = await handler(parser.parse(proposal));
        inspectReply?.(reply);
      };
    },
    createSdkMcpServer: () => ({}),
    query() {
      return {
        close() {},
        async *[Symbol.asyncIterator]() {
          for (const proposal of proposals) await submit!(proposal);
          yield { type: "result", subtype: "success" };
        },
      };
    },
  };
}

async function conversation(
  store: FakeSessionStore, gate: ConversePorts["gate"], runner: ConversePorts["runner"],
  fetchImpl: typeof fetch, planMode: boolean,
) {
  const tenantId = "fixture-tenant";
  const appRun = new HttpAppRunClient({ baseUrl: "https://app.example.invalid", dispatchSecret: "fixture-secret", fetchImpl });
  const loop = new ConverseLoop({ runner, appRun, store, gate });
  const session = await loop.createOrGetSession(tenantId, "rooftop_demo");
  return async (input: Pick<ConverseMessageInput, "text" | "confirm">) => {
    const { turnId, done } = await loop.handleMessage({
      ...input, sessionId: session.session_id, tenantId,
      contextPacket: { inline_authoring: { plan_mode: planMode } },
      authoritySessionId: "app-archicad-session",
      authorityTurnId: input.confirm ? "app-confirm-turn" : "app-propose-turn",
    });
    await done;
    return (await store.eventsAfter(session.session_id, 0)).filter(event => event.turn_id === turnId);
  };
}

afterEach(() => {
  checker.setBranchCompileNet48CheckForTests(null);
  vi.restoreAllMocks();
  vi.unstubAllEnvs();
  for (const root of roots.splice(0)) rmSync(root, { recursive: true, force: true });
});

describe("Revit target invariants", () => {
  const revitProposal = { ...proposal, hosts: { revit_min: 2025 as const } };

  it("validates Revit hosts and refuses picks", () => {
    const prepared = prepareBranchPackage(revitProposal, "fixture", undefined, "revit");
    expect(validateBranchPackage(prepared.manifest, prepared.files, proposal.name, "revit")).toEqual([]);
    for (const hosts of [{ revit_min: 2024 }, { revit_min: 2028 }, { revit_min: 2025, extra: 1 }, { archicad_min: 28 }]) {
      expect(() => prepareBranchPackage({ ...revitProposal, hosts: hosts as never }, "fixture", undefined, "revit")).toThrow("V10");
    }
    expect(() => prepareBranchPackage({ ...revitProposal, params: { type: "object", properties: { nested: {
      type: "array", items: { type: "string", "x-leaf-pick": {} },
    } } } }, "fixture", undefined, "revit")).toThrow("V7");
  });

  it("keeps Revit in the plan and stage projection", () => {
    const plan = { schema: "leaf.build-plan.v1", target: "revit", change_kind: "create", tool_name: "floor-bay",
      title: "Create floor", summary: "Create a floor", behavior: ["Create a floor"], inputs: [], output: "Floor",
      capabilities: ["drawing.write"], undo: "", assumptions: [], acceptance: [], answers: {} };
    expect(BuildPlan.safeParse(plan).success).toBe(true);
    expect(BuildPlan.safeParse({ ...plan, tool_name: "ab" }).success).toBe(false);
    expect(BuildPlan.safeParse({ ...plan, change_kind: "revise", target_tool_name: "floor-bay" }).success).toBe(false);
    expect(revitTargetPrompt()).toContain("Leaf's Revit ScriptHost");
    expect(revitTargetPrompt()).toContain("Ctx.Rv.CreateWalls");
    // Every worked example is a valid Revit package whose required inputs the build card can set.
    const examples = revitTargetPrompt().split("\n").filter(line => /^(tool\.json )?params: \{/.test(line))
      .map(line => JSON.parse(line.slice(line.indexOf("{"))) as { properties: Record<string, { type?: string }>; required?: string[] });
    expect(examples).toHaveLength(2);
    for (const params of examples) {
      expect(() => prepareBranchPackage({ ...revitProposal, params } as never, "fixture", undefined, "revit")).not.toThrow();
      for (const name of params.required ?? []) {
        expect(["string", "number", "integer", "boolean"]).toContain(params.properties[name]?.type);
      }
    }
    const job = { ...stageJob, tool_target: "revit" };
    expect(authorStageModelView(job, "revit")).toMatchObject({ target: "revit" });
    expect(projectAuthorStageResult(JSON.stringify(job))).toMatchObject({ target: "revit" });
  });

  it("routes Revit compile checks to the configured checker", async () => {
    const { options } = configureChecker();
    vi.stubEnv("LEAF_REVIT_COMPILE_BIN", process.env.LEAF_ARCHICAD_COMPILE_BIN);
    const files = prepareBranchPackage(revitProposal, "fixture", undefined, "revit").files;
    expect(await checker.branchCompileCheck(proposal.name, files, { ...options, host: "revit" }))
      .toMatchObject({ status: "accept", host: "revit" });
    vi.stubEnv("LEAF_REVIT_COMPILE_BIN", undefined);
    expect(await checker.branchCompileCheck(proposal.name, files, { host: "revit" }))
      .toMatchObject({ status: "unavailable", code: "not_configured" });
  });
});

describe("Archicad authoring target", () => {
  it("carries Archicad through plan-off confirmation and authorTool dispatch", async () => {
    const store = new FakeSessionStore();
    const gate = new FakeGateClient();
    const fetchImpl = vi.fn<typeof fetch>(async () => Response.json(stageJob));
    const args = { description: "Build an Archicad tool", mode: "build", target: "archicad" };
    const confirmationId = "archicad-confirmation";
    gate.nextConfirmationId = confirmationId;
    const send = await conversation(store, gate, {
      async *run({ tools }) {
        const confirmed = gate.checks.length > 0;
        await tools.execute("author_tool", { ...args, ...(confirmed ? { confirmation_id: confirmationId } : {}) });
        yield { type: "done", stopReason: "end_turn", sdkSessionId: null };
      },
    }, fetchImpl, false);

    const proposed = await send({ text: args.description });
    expect(proposed.find(event => event.type === "confirmation_required")?.data).toMatchObject({
      kind: "author_tool", confirmation_id: confirmationId, payload: args,
    });
    expect(fetchImpl).not.toHaveBeenCalled();
    gate.grant(confirmationId);
    await send({ confirm: { confirmationId, approved: true } });
    expect(gate.checks).toMatchObject([
      { action: "author_tool", args, decision: "awaiting_approval" },
      { action: "author_tool", args: { ...args, confirmation_id: confirmationId }, decision: "allow" },
    ]);
    expect(fetchImpl).toHaveBeenCalledExactlyOnceWith("https://app.example.invalid/api/author",
      expect.objectContaining({ method: "POST", body: JSON.stringify(args) }));
  });

  it("keeps a named Branch iteration in the gate, pending guidance, and tool result", async () => {
    const store = new FakeSessionStore();
    const check = vi.fn<ConversePorts["gate"]["check"]>(async () => ({ decision: "allow" }));
    const fetchImpl = vi.fn<typeof fetch>(async () => Response.json({
      ...stageJob, target: "branch", tool_target: "branch", tool_name: "draw-box",
    }));
    const args = { description: "Fix the box tool", mode: "build", target: "branch", target_tool_name: "draw-box" };
    const send = await conversation(store, { check }, {
      async *run({ tools }) {
        await tools.execute("author_tool", args);
        yield { type: "done", stopReason: "end_turn", sdkSessionId: null };
      },
    }, fetchImpl, false);

    const events = await send({ text: args.description });
    expect(check).toHaveBeenCalledWith("author_tool", args, expect.anything());
    expect(fetchImpl).toHaveBeenCalledExactlyOnceWith("https://app.example.invalid/api/author",
      expect.objectContaining({ method: "POST" }));
    expect(JSON.parse(String(fetchImpl.mock.calls[0]?.[1]?.body))).toEqual(args);
    expect(events.find(event => event.type === "tool_result")?.data.result).toMatchObject({
      tool_name: "draw-box", target: "branch",
    });
    expect(events.filter(event => event.type === "text_delta").map(event => event.data.text).join(""))
      .toContain("draw-box");
  });

  it("sends only the approved plan binding, rejects picks, and guides a queued Archicad build", async () => {
    const store = new FakeSessionStore();
    const confirmationId = "archicad-approved-plan";
    const plan = {
      schema: "leaf.build-plan.v1", target: "archicad", change_kind: "create", tool_name: proposal.name,
      title: "Archicad tally", summary: "Count the current selection", behavior: ["Read the current selection"],
      inputs: [], output: "Element count", capabilities: ["drawing.read"], undo: "", assumptions: [], acceptance: [], answers: {},
    };
    const pick = { name: "handle", type: "pick", default: null, description: "Line", prompt: "Pick a line", dxf: ["LINE"] };
    const check = vi.fn<ConversePorts["gate"]["check"]>(async action => action === "propose_build_plan"
      ? { decision: "awaiting_approval", confirmation_id: confirmationId }
      : { decision: "allow" });
    const fetchImpl = vi.fn<typeof fetch>(async (_url, init) => {
      const binding = JSON.parse(String(init?.body)) as { plan_confirmation_id: string };
      const record = await store.getConfirmation(binding.plan_confirmation_id);
      if (record?.status !== "approved") return Response.json({ error: "plan_not_approved" }, { status: 409 });
      const approved = JSON.parse(record.args_json) as { plan: { target: string } };
      return Response.json({ ...stageJob, tool_target: approved.plan.target });
    });
    const results: SpineToolResult[] = [];
    const send = await conversation(store, { check }, {
      async *run({ tools }) {
        if (results.length === 0) {
          results.push(await tools.execute("propose_plan", { plan: { ...plan, inputs: [pick] } }));
          results.push(await tools.execute("propose_plan", { plan }));
        } else {
          results.push(await tools.execute("author_tool", { plan_confirmation_id: confirmationId, target: "branch" }));
        }
        yield { type: "done", stopReason: "end_turn", sdkSessionId: null };
      },
    }, fetchImpl, true);

    const proposed = await send({ text: "Build an Archicad tally" });
    expect(results[0]).toMatchObject({ isError: true, content: expect.stringContaining("plan_invalid_field:inputs") });
    expect(proposed.find(event => event.type === "plan_proposed")?.data).toMatchObject({ confirmation_id: confirmationId, plan });
    expect(fetchImpl).not.toHaveBeenCalled();
    const approved = await send({ confirm: { confirmationId, approved: true } });
    const binding = { plan_confirmation_id: confirmationId, mode: "build" };
    expect(check.mock.calls.map(([action, args]) => [action, args])).toEqual([
      ["propose_build_plan", { plan }], ["author_tool", binding],
    ]);
    expect(fetchImpl).toHaveBeenCalledExactlyOnceWith("https://app.example.invalid/api/author",
      expect.objectContaining({
        method: "POST", body: JSON.stringify(binding),
        headers: expect.objectContaining({
          "x-authority-session-id": "app-archicad-session", "x-authority-turn-id": "app-confirm-turn",
        }),
      }));
    expect(JSON.parse(results[2].content)).toMatchObject({ target: "archicad", guidance: expect.stringContaining("download") });
    expect(approved.filter(event => event.type === "text_delta").map(event => event.data.text)).toEqual([
      expect.stringContaining("open it in the Archicad runner"),
    ]);
  });

  it.each(["queued", "running", "staged", "failed"])("uses tool_target for %s stage guidance without a plan", status => {
    const view = authorStageModelView({ ...stageJob, status, tool_name: "panel-gap-check" });
    expect(view).toMatchObject({ target: "archicad", guidance: expect.stringContaining("download") });
    expect(view.tool_name).toBe("panel-gap-check");
    expect(view.status).toBe(status === "staged" || status === "failed" ? status : undefined);
  });

  it.each(["branch", "archicad"] as const)("selects the prompt and hosts schema for %s", async target => {
    const root = tempRoot();
    let prompt = "";
    const sdk: BranchAuthorSdk = {
      tool(name, _description, shape) {
        if (name === "submitBranchToolProposal") {
          const { hosts } = (shape as { shape: { hosts: { safeParse: (value: unknown) => { success: boolean } } } }).shape;
          expect(hosts.safeParse(proposal.hosts).success).toBe(target === "archicad");
          expect(hosts.safeParse(branchHosts).success).toBe(true);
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

  it("returns V10 through the registered submission handler for malformed Archicad hosts", async () => {
    const malformed = [branchHosts, { archicad_min: "28" }].map(hosts => ({ ...proposal, hosts }));
    const sdk = submittingSdk(malformed, reply => {
      expect(reply.isError).toBe(true);
      expect(reply.content[0]?.text).toContain('V10: hosts: expected exactly {"archicad_min":28}');
    });
    const root = tempRoot();
    await expect(runBranchTargetSession({
      description: "Build a tool", systemPrompt: branchTargetPrompt(), target: "archicad",
      repoDir: root, grant: { kind: "api_key", apiKey: "fixture" },
      fsTenantRepo: new FsTenantRepo(root),
      submitBranchToolProposal: value => submitBranchToolProposal(root, value, { target: "archicad" }),
    }, { sdkImport: async () => sdk })).rejects.toMatchObject({ reason: { rule: "V10", submit_calls: 2 } });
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
    const { options } = configureChecker();
    const compile = (main_csx: string, timeoutMs?: number) => checker.branchCompileCheck(proposal.name,
      prepareBranchPackage({ ...proposal, main_csx }, "fixture", undefined, "archicad").files, { ...options, timeoutMs });
    await expect(compile(proposal.main_csx)).resolves.toMatchObject({
      status: "accept", host: "archicad", summary: { pass: true, decision: "accept", errors: 0 },
    });
    for (const source of [invalidSource, invalidSource + "// error"]) {
      await expect(compile(source)).resolves.toMatchObject({
        status: "refused", summary: { pass: false, decision: "compile_failed", errors: 2 },
        structured: [
          { code: "CS1525", file: "main.csx", line: 2, column: 0, message: "Invalid expression term" },
          { code: "CS0103", file: "lib/shared.csx", line: 1, column: 0, message: "Unknown name" },
        ],
      });
    }
    for (const source of ["malformed", "host error", "success with failing exit", "success with diagnostics", invalidSource + "// exit 0"]) {
      await expect(compile(source)).resolves.toMatchObject({ status: "unavailable", code: "bad_output" });
    }
    await expect(compile("timeout", 1000)).resolves.toMatchObject({ status: "unavailable", code: "timeout" });
    vi.stubEnv("LEAF_ARCHICAD_COMPILE_BIN", join(tempRoot(), "missing"));
    const files = prepareBranchPackage(proposal, "fixture", undefined, "archicad").files;
    await expect(checker.branchCompileCheck(proposal.name, files, { host: "archicad" }))
      .resolves.toMatchObject({ status: "unavailable", code: "spawn_failed" });
    vi.stubEnv("LEAF_ARCHICAD_COMPILE_BIN", undefined);
    await expect(compile(proposal.main_csx)).resolves.toMatchObject({ status: "unavailable", code: "not_configured" });
  });

  it("stages only compiled bytes under archicad-tools and binds resume to the target", async () => {
    const { options, witness } = configureChecker();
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
    const recordStaged = vi.fn(async () => {});
    const ports: HarnessPorts = {
      oauth: { getGrant: async () => ({ kind: "api_key", apiKey: "fixture" }) },
      tenantRepo: {
        checkout: async () => { throw new Error("unexpected live checkout"); },
        bare: async () => ({ dir: bare }),
        withTenantLease: async (_tenant, action) => action(async operation => operation()),
      },
      broker: new FakeBrokerApsClient(),
      agentRunner: new FakeAgentRunner(),
      customizationCoordination: { recordStaged, authorizePublish },
    };
    let runs = 0;
    let mainSource = proposal.main_csx;
    const loop = new AuthorLoop(ports, async ({ target, systemPrompt, submitBranchToolProposal }) => {
      runs++;
      expect(target).toBe("archicad");
      expect(systemPrompt).toContain("Leaf's Archicad ScriptHost");
      if (runs === 1) {
        await expect(submitBranchToolProposal({ ...proposal, main_csx: invalidSource })).rejects.toMatchObject({
          compile: { summary: { decision: "compile_failed" } },
        });
      }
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
    const expectCheckedBlobs = (commit: string) => {
      const checked = JSON.parse(readFileSync(witness, "utf8")) as Record<string, string>;
      expect(Object.keys(checked).sort()).toEqual(["lib/shared.csx", "main.csx", "tool.json"]);
      for (const [file, encoded] of Object.entries(checked)) {
        const blob = execFileSync("git", ["show", `${commit}:${path}/${file}`], { cwd: bare });
        expect(blob).toEqual(Buffer.from(encoded, "base64"));
      }
    };
    expectCheckedBlobs(receipt.staged_commit);
    await expect(stage()).resolves.toEqual({ receipt });
    await expect(stage({ toolName: "other-tool" })).rejects.toMatchObject({ status: 409 });
    for (const target of ["branch", "studio"] as const) {
      await expect(stage({ target })).rejects.toMatchObject({ status: 409 });
    }
    await expect(loop.publish(receipt, request.expectedBaseSha)).rejects.toMatchObject({ status: 422 });
    const { target: _target, ...unlabeled } = receipt;
    for (const candidate of [unlabeled, { ...unlabeled, target: "branch" as const }]) {
      await expect(loop.publish(candidate, request.expectedBaseSha)).rejects.toMatchObject({
        status: 422, message: "Archicad packages cannot be published",
      });
    }
    await expect(loop.stageRemoval("fixture-tenant", {
      ...request, toolName: proposal.name, expectedCatalogDigest: receipt.catalog_digest,
    })).rejects.toMatchObject({ status: 409 });
    expect(authorizePublish).not.toHaveBeenCalled();
    expect(net48).not.toHaveBeenCalled();
    expect(runs).toBe(1);

    // The checked CRLF bytes survive staging even under the repository's LF attributes.
    mainSource = proposal.main_csx.replaceAll("\n", "\r\n");
    const changeSetId = "da555fde-8a6c-40d2-84c1-822d08e35498";
    const crlfStage = await stage({ changeSetId });
    expectCheckedBlobs(crlfStage.receipt.staged_commit);
    expect(git(bare, "show", `${crlfStage.receipt.staged_commit}:${path}/main.csx`)).toBe(mainSource);
    await expect(stage({ changeSetId })).resolves.toEqual({ receipt: crlfStage.receipt });
    expect(runs).toBe(2);

    vi.stubEnv("LEAF_ARCHICAD_COMPILE_BIN", undefined);
    recordStaged.mockClear();
    const unavailableId = "a2ecaf01-83f9-4d52-b441-d6ad51aa1e44";
    const offlineLoop = new AuthorLoop(ports, input => runBranchTargetSession(input, {
      sdkImport: async () => submittingSdk([proposal]),
    }));
    await expect(offlineLoop.stage("fixture-tenant", "Build an Archicad tool", { ...request, changeSetId: unavailableId }))
      .rejects.toMatchObject({
        status: 422, reason: { rule: "V18" },
        compile: { summary: { decision: "unavailable" }, compile_attempts: [{ decision: "unavailable" }] },
      });
    expect(git(bare, "rev-parse", `refs/leaf/changes/${unavailableId}`).trim()).toBe(request.expectedBaseSha);
    expect(recordStaged).not.toHaveBeenCalled();
  });

  it("projects closed-enum target and bounded target_tool_name in projectAuthorStageResult without leaking raw prose or unknown keys", () => {
    const base = {
      contract: "leaf.customization-stage-job.v1",
      change_set_id: "df2f5428-1281-4d2a-bb76-181349d48c8c",
      plan_confirmation_id: "plan-1",
      summary: "raw prose that must never leak",
      extra_key: "must-not-leak",
    };

    expect(projectAuthorStageResult(JSON.stringify({ ...base, target: "branch", target_tool_name: "rect-placer" }))).toEqual({
      contract: "leaf.customization-stage-job.v1",
      change_set_id: base.change_set_id,
      plan_confirmation_id: "plan-1",
      target: "branch",
      target_tool_name: "rect-placer",
      tool_name: "rect-placer",
    });

    expect(projectAuthorStageResult(JSON.stringify({ ...base, target: "studio", tool_name: "panel-gap-check" }))).toEqual({
      contract: "leaf.customization-stage-job.v1",
      change_set_id: base.change_set_id,
      plan_confirmation_id: "plan-1",
      target: "studio",
      tool_name: "panel-gap-check",
    });

    expect(projectAuthorStageResult(JSON.stringify({ ...base, tool_target: "archicad" }))).toEqual({
      contract: "leaf.customization-stage-job.v1",
      change_set_id: base.change_set_id,
      plan_confirmation_id: "plan-1",
      target: "archicad",
    });

    expect(projectAuthorStageResult(JSON.stringify(base), "branch")).toEqual({
      contract: "leaf.customization-stage-job.v1",
      change_set_id: base.change_set_id,
      plan_confirmation_id: "plan-1",
      target: "branch",
    });

    const rejected = projectAuthorStageResult(JSON.stringify({
      ...base,
      target: "evil-arbitrary-target",
      tool_target: "x".repeat(256),
      target_tool_name: "bad tool name with spaces!",
      tool_name: "x".repeat(129),
    }));
    expect(rejected).toEqual({
      contract: "leaf.customization-stage-job.v1",
      change_set_id: base.change_set_id,
      plan_confirmation_id: "plan-1",
    });
    expect(rejected).not.toHaveProperty("target");
    expect(rejected).not.toHaveProperty("target_tool_name");
    expect(rejected).not.toHaveProperty("tool_name");
    expect(rejected).not.toHaveProperty("summary");
    expect(rejected).not.toHaveProperty("extra_key");
  });
});

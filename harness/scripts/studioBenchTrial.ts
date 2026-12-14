/**
 * One held-out benchmark trial per process (audit F062, slice R1). Forked from piecesAb.ts.
 *
 * Contract: this process reads one sealed PUBLIC task file and runs turn 1 through AuthorLoop.stage.
 * It never reads oracles: a task path naming an oracle segment is refused before any byte is read,
 * and there is no emulator run and no scoring here. Every input is bounded and fails closed.
 * Invocation: `node dist/scripts/studioBenchTrial.js <rowjson>` or `--self-test` (offline, no model).
 * Runtime modules from src load lazily so the self-test also runs under --experimental-strip-types.
 */
import { execFileSync } from "node:child_process";
import { createHash, randomUUID } from "node:crypto";
import { existsSync, mkdirSync, mkdtempSync, readFileSync, readdirSync, rmSync, statSync, writeFileSync } from "node:fs";
import { hostname, tmpdir } from "node:os";
import { dirname, isAbsolute, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import type { BranchAuthorRunner, BranchAuthorSdk } from "../src/vendor/mushy-author/agent/branchTargetPrompt.js";

type Row = Record<string, any>;
type AuthorLoopModule = typeof import("../src/vendor/mushy-author/agent/authorLoop.js");
type AuthorPorts = ConstructorParameters<AuthorLoopModule["AuthorLoop"]>[0];

const TASK_SCHEMA = "studio-bench-task-v1";
const MAX_TASK_BYTES = 1024 * 1024;
const MAX_JSON_DEPTH = 64;
const MAX_TURNS = 32;
const MAX_PACKAGE_FILES = 64;
const MAX_PACKAGE_BYTES = 4 * 1024 * 1024;
const FORBIDDEN_SEGMENTS = new Set(["oracles", "checks.json", "expected", "expected.json"]);
const SAFE_SEGMENT = /^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$/;
const HEX64 = /^[0-9a-f]{64}$/;
const hash = (data: string | Buffer) => createHash("sha256").update(data).digest("hex");

class Refusal extends Error {}
function refuse(message: string): never { throw new Refusal(message); }

/** Refuses any path that names an oracle segment, before the file is opened. */
export function assertTaskPath(taskPath: string) {
  if (typeof taskPath !== "string" || !taskPath || taskPath.length > 4096 || taskPath.includes("\0"))
    refuse("task path invalid");
  for (const segment of taskPath.split(/[\\/]+/))
    if (FORBIDDEN_SEGMENTS.has(segment.toLowerCase())) refuse("task path names an oracle segment");
}

/** Bracket depth over raw JSON text, skipping strings. Runs before JSON.parse so depth bombs never parse. */
function jsonDepth(text: string) {
  let depth = 0, max = 0, inString = false;
  for (let i = 0; i < text.length; i++) {
    const c = text.charCodeAt(i);
    if (inString) {
      if (c === 92) i++;
      else if (c === 34) inString = false;
    } else if (c === 34) inString = true;
    else if (c === 123 || c === 91) max = Math.max(max, ++depth);
    else if (c === 125 || c === 93) depth--;
  }
  return max;
}

const isObject = (v: unknown): v is Row => typeof v === "object" && v !== null && !Array.isArray(v);
const isPositiveInt = (v: unknown) => Number.isSafeInteger(v) && (v as number) > 0;

/** Validates the DESIGN section 2 task schema. Unknown top-level keys are refused. */
export function validateTask(task: unknown): Row {
  if (!isObject(task)) refuse("task must be an object");
  const keys = ["id", "schema", "size", "kind", "host", "probe", "starting_package", "drawing_seed", "permissions",
    "output_allowance", "turns", "context_packet"];
  for (const key of Object.keys(task)) if (!keys.includes(key)) refuse("task has unknown key " + key.slice(0, 40));
  if (task.schema !== TASK_SCHEMA) refuse("task schema mismatch");
  if (typeof task.id !== "string" || !/^[A-Z][0-9]{2}$/.test(task.id)) refuse("task id invalid");
  if (!["S", "M", "C"].includes(task.size)) refuse("task size invalid");
  if (!["create", "repair", "follow_up", "no_edit"].includes(task.kind)) refuse("task kind invalid");
  if (!["autocad", "archicad", "revit"].includes(task.host)) refuse("task host invalid");
  if (!(task.probe === null || ["paraphrase", "negation", "absent"].includes(task.probe))) refuse("task probe invalid");
  if (!(task.starting_package === null || isObject(task.starting_package))) refuse("starting_package invalid");
  if (!isObject(task.drawing_seed)) refuse("drawing_seed invalid");
  const p = task.permissions;
  if (!isObject(p) || !Array.isArray(p.capabilities) || !p.capabilities.every((c: unknown) => typeof c === "string") ||
      typeof p.network !== "boolean" || !["preview_only", "apply_on_confirm"].includes(p.host_writes))
    refuse("permissions invalid");
  const o = task.output_allowance;
  if (!isObject(o) || !isPositiveInt(o.max_output_tokens) || !isPositiveInt(o.max_attempts) || !isPositiveInt(o.wall_cap_s))
    refuse("output_allowance invalid");
  if (!Array.isArray(task.turns) || task.turns.length < 1 || task.turns.length > MAX_TURNS) refuse("turns invalid");
  for (const turn of task.turns)
    if (!isObject(turn) || typeof turn.text !== "string" || !turn.text.trim() || turn.text.length > 20000 ||
        !(turn.confirm === null || turn.confirm === undefined || ["approve", "cancel"].includes(turn.confirm)) ||
        !(turn.between_turns === null || turn.between_turns === undefined || isObject(turn.between_turns)))
      refuse("turn invalid");
  if (!isObject(task.context_packet)) refuse("context_packet invalid");
  return task;
}

/** Reads a task file under every bound: path, size, sha256, depth, schema. Returns the parsed task. */
export function loadTask(taskPath: string, expectedSha: string): Row {
  assertTaskPath(taskPath);
  if (typeof expectedSha !== "string" || !HEX64.test(expectedSha)) refuse("task_sha256 invalid");
  const info = statSync(taskPath);
  if (!info.isFile()) refuse("task path is not a file");
  if (info.size > MAX_TASK_BYTES) refuse("task file over 1 MiB");
  const bytes = readFileSync(taskPath);
  if (bytes.length > MAX_TASK_BYTES) refuse("task file over 1 MiB");
  if (hash(bytes) !== expectedSha) refuse("task hash mismatch");
  const text = bytes.toString("utf8");
  if (jsonDepth(text) > MAX_JSON_DEPTH) refuse("task JSON depth over 64");
  return validateTask(JSON.parse(text));
}

function safeRelative(path: string) {
  const parts = path.split("/");
  if (!path || path.length > 512 || isAbsolute(path) || path.includes("\\") || !parts.every(s => SAFE_SEGMENT.test(s)))
    refuse("package path invalid");
  return parts;
}

/** Starting package files with each file's bytes checked against its sha256. Bounded like the output. */
export function startingFiles(pkg: Row): Map<string, Buffer> {
  if (!isObject(pkg.files)) refuse("starting_package.files invalid");
  const fileHashes: Row = isObject(pkg.sha256) ? pkg.sha256 : {};
  const out = new Map<string, Buffer>();
  let total = 0;
  for (const [path, entry] of Object.entries(pkg.files)) {
    safeRelative(path);
    const content = typeof entry === "string" ? entry : isObject(entry) ? entry.content : undefined;
    const expected = isObject(entry) ? entry.sha256 : fileHashes[path];
    if (typeof content !== "string" || typeof expected !== "string" || !HEX64.test(expected))
      refuse("starting_package file lacks content or sha256");
    const bytes = Buffer.from(content, "utf8");
    if (hash(bytes) !== expected) refuse("starting_package file hash mismatch");
    total += bytes.length;
    if (out.size >= MAX_PACKAGE_FILES || total > MAX_PACKAGE_BYTES) refuse("starting_package over bounds");
    out.set(path, bytes);
  }
  if (!out.size) refuse("starting_package is empty");
  // A string package hash covers the sorted {path: file sha256} map, so a dropped or added file is caught.
  if (typeof pkg.sha256 === "string") {
    const manifest = Object.fromEntries([...out].sort(([a], [b]) => a < b ? -1 : 1).map(([k, v]) => [k, hash(v)]));
    if (pkg.sha256 !== hash(JSON.stringify(manifest))) refuse("starting_package hash mismatch");
  }
  return out;
}

function toolNameOf(task: Row, files: Map<string, Buffer> | null) {
  const manifest = files?.get("tool.json");
  if (manifest) {
    try {
      const name = JSON.parse(manifest.toString("utf8")).name;
      if (typeof name === "string" && /^[a-z][a-z0-9-]{1,62}$/.test(name)) return name;
    } catch { /* fall through to the derived name */ }
  }
  return "bench-" + task.id.toLowerCase();
}

const COMMIT = ["-c", "user.name=Benchmark", "-c", "user.email=bench@example.invalid", "-c", "commit.gpgsign=false"];

/** Throwaway tenant repo as in piecesAb.ts, with the starting package committed on top when present. */
export function tenantRepo(root: string, task: Row) {
  const git = (...args: string[]) => execFileSync("git", args, { cwd: root, encoding: "utf8", maxBuffer: 16 << 20 });
  git("init", "-q", "-b", "main");
  writeFileSync(join(root, "registry.json"), '{"version":1,"tools":[]}\n');
  git("add", "registry.json");
  git(...COMMIT, "commit", "-qm", "baseline");
  const files = task.starting_package ? startingFiles(task.starting_package) : null;
  const toolName = toolNameOf(task, files);
  if (files) {
    for (const [path, bytes] of files) {
      const target = join(root, "branch-tools", toolName, ...safeRelative(path));
      mkdirSync(dirname(target), { recursive: true });
      writeFileSync(target, bytes);
    }
    git("add", "--", "branch-tools/" + toolName);
    git(...COMMIT, "commit", "-qm", "starting package");
  }
  const base = git("rev-parse", "HEAD").trim();
  const dir = join(root, "tenant.git");
  git("clone", "-q", "--bare", ".", dir);
  return { git, base, dir, toolName };
}

/** Reads the staged package tree back from the bare repo, bounded to 64 files and 4 MiB. */
function readPackage(dir: string, commit: string, toolName: string) {
  const git = (...args: string[]) => execFileSync("git", ["-C", dir, ...args], { encoding: "buffer", maxBuffer: 16 << 20 });
  const tree = commit + ":branch-tools/" + toolName;
  const names = git("ls-tree", "-rz", "--name-only", tree).toString("utf8").split("\0").filter(Boolean);
  if (names.length > MAX_PACKAGE_FILES) refuse("staged package over 64 files");
  const bytes = new Map<string, Buffer>();
  let total = 0;
  for (const name of names) {
    safeRelative(name);
    const data = git("show", tree + "/" + name);
    total += data.length;
    if (total > MAX_PACKAGE_BYTES) refuse("staged package over 4 MiB");
    bytes.set(name, data);
  }
  return bytes;
}

/** Writes one turn's package under <out_dir>/<run_id>/turn-<n>/. Refuses to overwrite an existing turn. */
function writeTurn(outDir: string, runId: string, turn: number, files: Map<string, Buffer>) {
  const folder = join(resolve(outDir), runId, "turn-" + turn);
  if (existsSync(folder)) refuse("turn output already exists");
  for (const [name, data] of files) {
    const target = join(folder, ...safeRelative(name));
    mkdirSync(dirname(target), { recursive: true });
    writeFileSync(target, data, { flag: "wx" });
  }
  mkdirSync(folder, { recursive: true });
  return folder;
}

/** Stub package: tool.json fields plus a main.csx that does nothing. Plumbing proof only. */
function stubProposal(toolName: string) {
  return { name: toolName, version: "1.0.0", description: "Benchmark stub that changes nothing.",
    params: { type: "object", properties: {}, required: [], additionalProperties: false },
    returns: { type: "object", properties: { ok: { type: "boolean" } }, required: ["ok"] },
    capabilities: ["drawing.read"], hosts: { min_release: 2023, min_host_api: 1 },
    timeout_ms: 30000, idempotent: true, main_csx: "return new { ok = true };", lib: {} };
}

function redactProvider(text: string) {
  return text.replace(/sk-ant-[A-Za-z0-9_-]+/g, "sk-ant-***");
}

function observeSdk(sdk: BranchAuthorSdk, row: Row, endpoint: string, apiKey: string): BranchAuthorSdk {
  return { ...sdk, query(input) {
    const env = input.options.env as NodeJS.ProcessEnv;
    let stderr = "", diagnostic = "";
    function capture(message = "") {
      if (message && !diagnostic) diagnostic = redactProvider(message);
      const detail = redactProvider(stderr).trim();
      if (diagnostic || detail)
        row.provider_error = [diagnostic.slice(0, detail ? 360 : 500), detail && "stderr: " + detail]
          .filter(Boolean).join("\n").slice(0, 500);
    }
    if ((env.ANTHROPIC_BASE_URL ?? "https://api.anthropic.com") !== endpoint ||
        input.options.model !== row.model_requested) throw Error("provider mismatch");
    row.endpoint = endpoint;
    if (row.provider === "claude") {
      if (env.ANTHROPIC_API_KEY !== apiKey ||
          Object.keys(env).filter(k => k.toUpperCase() === "ANTHROPIC_API_KEY").length !== 1) {
        row.failure_class = "credential_delivery";
        throw Error("SDK grant mismatch");
      }
      row.sdk_grant_verified = true;
      env.CLAUDE_CODE_MAX_RETRIES = "0";
      input.options.persistSession = false;
      input.options.stderr = (chunk: string) => {
        // Reassemble before redaction because the pipe can split a key.
        stderr += chunk;
        capture();
      };
    }
    const query = sdk.query(input);
    return new Proxy(query, { get(target, prop) {
      if (prop === Symbol.asyncIterator) return async function* () {
        for await (const item of target) {
          const m = item as Row;
          if (row.provider === "claude") {
            if (m.type === "system" && m.subtype === "init")
              row.sdk_api_key_source = m.apiKeySource === "ANTHROPIC_API_KEY" ? "ANTHROPIC_API_KEY" : "other_or_unknown";
            if (m.message?.model === "<synthetic>" || m.error || m.message?.error || m.is_error || m.errors?.length) {
              const content = m.message?.content;
              const message = Array.isArray(content) ? content.map(part => part.text).filter(Boolean).join(" ") : content;
              capture([message, m.error, m.message?.error, m.errors, m.is_error ? m.result : null]
                .filter(Boolean).map(v => typeof v === "string" ? v : JSON.stringify(v)).join(" "));
            }
          }
          if (row.provider === "claude" && (
            (m.type === "rate_limit_event" && m.rate_limit_info?.status === "rejected") ||
            /\b(429|529)\b|rate.limit|overload/i.test(JSON.stringify([m.error, m.errors,
              m.is_error && m.result, m.message?.error, (m.error || m.message?.model === "<synthetic>") && m.message?.content])))) {
            row.failure_class = "rate_limited";
            throw Error("rate_limited");
          }
          if (m.type === "assistant") {
            row.author_turns++;
            const model = m.message?.model;
            if (typeof model === "string") {
              row.model_observed = model;
              if (model !== row.model_requested) {
                row.provider_mismatch = true;
                throw Error("provider mismatch");
              }
            }
          }
          if (m.type === "result") {
            const usage = m.usage ?? {};
            row.input_tokens = usage.input_tokens ?? null;
            row.output_tokens = usage.output_tokens ?? null;
            row.cache_read_tokens = usage.cache_read_input_tokens ?? null;
            row.cache_write_tokens = usage.cache_creation_input_tokens ?? null;
            row.usage_incomplete = !m.usage;
            row.cost_usd = m.total_cost_usd ?? null;
            if (Object.keys(m.modelUsage ?? {}).some(name => name !== row.model_requested))
              row.provider_mismatch = true;
          }
          yield item;
        }
      };
      const value = Reflect.get(target, prop);
      return typeof value === "function" ? value.bind(target) : value;
    } });
  } };
}

interface StageInput { row: Row; text: string; repo: ReturnType<typeof tenantRepo>; apiKey: string; endpoint: string }
interface StageOutcome { stagedCommit: string; compileAttempts: unknown; telemetry?: Row }
type Stager = (input: StageInput) => Promise<StageOutcome>;

/** The product path: AuthorLoop.stage with deny-all ports, exactly as piecesAb.ts wires it. */
const authorLoopStager: Stager = async ({ row, text, repo, apiKey, endpoint }) => {
  const { AuthorLoop } = await import("../src/vendor/mushy-author/agent/authorLoop.js");
  const { runBranchTargetSession } = await import("../src/vendor/mushy-author/agent/branchTargetPrompt.js");
  const stub = row.provider === "stub", mini = row.provider === "qwen4";
  const deny = () => { throw Error("forbidden benchmark operation"); };
  const ports = {
    tenantRepo: { bare: async () => ({ dir: repo.dir }), withTenantLease: async (_: string, action: Function) =>
      action(async (fn: Function) => fn()) },
    broker: { runTool: deny }, customizationCoordination: { recordStaged: async () => {}, authorizePublish: deny },
  } as unknown as AuthorPorts;
  const runner: BranchAuthorRunner = async input => {
    row.prompt_sha256 = hash(input.systemPrompt);
    row.pieces_prompt = input.systemPrompt.includes("=== Leaf pieces ===");
    if (row.pieces_prompt !== row.pieces || !input.systemPrompt.includes("Rule for EVERY Branch tool") ||
        !input.systemPrompt.includes("Pinned API allowlist"))
      throw Error("prompt mismatch");
    const submit: typeof input.submitBranchToolProposal = async p => {
      row.submit_attempts++;
      try { return await input.submitBranchToolProposal(p); }
      catch (err) {
        const e = err as Row;
        row.refusals.push({ rule: e.diagnostics?.[0]?.rule ?? null, decision: e.compile?.summary?.decision,
          codes: e.compile?.diagnostics?.map((d: Row) => d.code) });
        if (stub) row.stub_error = e.diagnostics?.[0]?.message?.slice(0, 400);
        throw err;
      }
    };
    if (stub) {
      // AuthorLoop writes new Date() into tool.json. Freeze it for this isolated stub submission only.
      const clock = globalThis.Date;
      globalThis.Date = new Proxy(clock, {
        construct: (target, args) => Reflect.construct(target, args.length ? args : ["2026-12-14T00:00:00Z"]),
      });
      try { await submit(stubProposal(repo.toolName)); }
      finally { globalThis.Date = clock; }
      delete row.stub_error;
      row.author_turns = 1;
      row.model_observed = "stub";
      return { preview: row.task_id };
    }
    return runBranchTargetSession({ ...input, submitBranchToolProposal: submit }, {
      timeoutMs: row.author_timeout * 1000,
      sdkImport: async () => observeSdk(await import(["@anthropic-ai", "claude-agent-sdk"].join("/")), row, endpoint, apiKey),
    });
  };
  const loop = new AuthorLoop(ports, runner);
  const request = {
    changeSetId: stub ? "00000000-0000-4000-8000-000000000001" : randomUUID(),
    expectedBaseSha: repo.base, platformRelease: "benchmark",
    workspaceContractDigest: hash("studio-bench-v1"), idempotencyKey: randomUUID(),
    target: "branch" as const, toolName: repo.toolName,
    credentialGrant: { kind: "api_key" as const, apiKey, model: row.model_requested, ...(mini ? { baseUrl: endpoint } : {}) },
    ...(row.provider === "claude" ? { budgetUsd: row.budget } : {}),
  };
  try {
    const staged = await loop.stage("studio-bench", text, request);
    return { stagedCommit: staged.receipt.staged_commit, compileAttempts: staged.compile_attempts,
      telemetry: staged.telemetry as Row | undefined };
  } catch (err) {
    const { authorCostOf } = await import("../src/vendor/mushy-author/agent/authorLoop.js");
    row.cost_usd = authorCostOf(err) ?? row.cost_usd;
    throw err;
  }
};

/** Self-test only: commits the stub package straight into the bare repo so plumbing is provable offline. */
const offlineStubStager: Stager = async ({ row, repo }) => {
  const manifest: Row = { ...stubProposal(repo.toolName) };
  const main_csx = manifest.main_csx;
  delete manifest.main_csx;
  delete manifest.lib;
  const folder = join(dirname(repo.dir), "stage-" + row.run_id);
  execFileSync("git", ["clone", "-q", repo.dir, folder]);
  const target = join(folder, "branch-tools", repo.toolName);
  mkdirSync(target, { recursive: true });
  writeFileSync(join(target, "tool.json"), JSON.stringify(manifest, null, 2) + "\n");
  writeFileSync(join(target, "main.csx"), main_csx + "\n");
  const git = (...args: string[]) => execFileSync("git", args, { cwd: folder, encoding: "utf8" });
  git("add", "--", "branch-tools/" + repo.toolName);
  git(...COMMIT, "commit", "-qm", "stub stage");
  git("push", "-q", "origin", "HEAD:refs/heads/stage-" + row.run_id);
  row.submit_attempts++;
  row.author_turns = 1;
  row.model_observed = "stub";
  row.stager = "offline-self-test";
  return { stagedCommit: git("rev-parse", "HEAD").trim(), compileAttempts: [] };
};

/** One trial: task bounds, tenant repo, turn 1, package readback. Never reads oracles, never scores. */
export async function trial(row: Row, root: string, stage: Stager) {
  const task = loadTask(row.task_path, row.task_sha256);
  row.task_id = task.id;
  row.turns_run = 0;
  row.turns_unsupported = task.turns.length;
  if (task.id !== row.request_id) refuse("task id differs from request_id");
  if (task.host !== "autocad") {
    // R1 drives the Branch (AutoCAD) author path only. Never fabricate another host's turn.
    row.failure_class = "unsupported_host";
    return;
  }
  const stub = row.provider === "stub", mini = row.provider === "qwen4";
  const endpoint = mini ? "http://127.0.0.1:8080" : "https://api.anthropic.com";
  const apiKey = stub ? "stub-no-network" : mini
    ? readFileSync(process.env.PIECES_MINI_KEY_FILE!, "utf8").trim() : readFileSync(0, "utf8").trim();
  if (!stub && !mini && !/^sk-ant-api[\w-]+$/.test(apiKey)) {
    row.failure_class = "credential_delivery";
    return;
  }
  if (!apiKey || (!stub && !mini && !(row.budget > 0))) throw Error("grant unavailable");
  const repo = tenantRepo(root, task);
  row.tool_name = repo.toolName;
  row.base_sha = repo.base;
  row.starting_package = !!task.starting_package;
  console.info = console.error = (s: unknown) => {
    const line = String(s);
    const stageName = / stage=(\w+) /.exec(line)?.[1];
    if (stageName) row.events.push(stageName);
    if (stageName === "compile") row.compile_attempts++;
    if (stageName === "source_decoded") row.source_decoded++;
    const decision = /branch (compile|net48) check: decision=(\S+)/.exec(line);
    if (decision?.[1] === "compile") row.compile_decisions.push(decision[2]);
    if (decision?.[1] === "net48") row.net48_decision = decision[2];
  };
  const start = performance.now();
  let staged: StageOutcome | undefined;
  try {
    staged = await stage({ row, text: task.turns[0].text, repo, apiKey, endpoint });
  } catch (err) {
    const e = err as Row;
    row.author_turns = e.reason?.turns ?? row.author_turns;
    row.failure_reason = e.reason?.code ?? null;
    row.compile_history = e.compile?.compile_attempts ?? [];
    row.failure_rule = row.refusals.at(-1)?.rule ?? null;
    if (stub) row.stage_error = String(e.message ?? err).slice(0, 400);
    if (row.provider === "claude" && !row.provider_error && !row.model_observed)
      row.provider_error = redactProvider(String(e.message ?? err)).slice(0, 500);
    row.turns_run = 1;
    row.turns_unsupported = task.turns.length - 1;
    if (row.failure_class === "credential_delivery") return;
    const unavailable = row.compile_decisions.some((s: string) => s.includes("unavailable"));
    if (row.failure_class === "rate_limited" || e.status === 429 || e.status === 529 ||
        /rate.limit|overload|\b(429|529)\b/i.test(String(e.message))) row.failure_class = "rate_limited";
    else if (e.status === 402) row.failure_class = "budget_exhausted";
    else if (performance.now() - start >= row.author_timeout * 1000) row.failure_class = "author_timeout";
    else if (!e.reason?.code || unavailable || row.provider_mismatch || !row.model_observed || !row.events.includes("model"))
      row.failure_class = "infrastructure";
    else {
      row.decision = "refuse";
      row.failure_class = row.refusals.at(-1)?.decision ?? "author_refusal";
    }
    return;
  } finally { row.build_ms = performance.now() - start; }
  if (!staged) throw Error("stage returned nothing");
  row.turns_run = 1;
  // Multi-turn is slice R2. Record what was not run; never fabricate a later turn.
  row.turns_unsupported = task.turns.length - 1;
  row.compile_history = staged.compileAttempts;
  const t = staged.telemetry;
  if (t) Object.assign(row, {
    author_turns: t.turns, input_tokens: t.input_tokens, output_tokens: t.output_tokens,
    cache_read_tokens: t.cache_read_input_tokens, cache_write_tokens: t.cache_creation_input_tokens,
    usage_incomplete: "usage_incomplete" in t && t.usage_incomplete === true, cost_usd: t.total_cost_usd ?? row.cost_usd,
  });
  if (row.provider_mismatch || row.model_observed !== row.model_requested ||
      (!stub && !row.compile_attempts) || row.compile_decisions.some((s: string) => s.startsWith("unavailable")))
    throw Error("unverified build");
  const bytes = readPackage(repo.dir, staged.stagedCommit, repo.toolName);
  const files = Object.fromEntries([...bytes].map(([name, data]) => [name, data.toString("utf8")]));
  row.accepted = true;
  row.decision = "accept";
  row.package_sha256 = hash(JSON.stringify(files));
  row.package_files_count = bytes.size;
  row.pieces_injected = Object.hasOwn(files, "lib/leaf-std.csx");
  row.pieces_used = [...bytes.keys()].some(n => n.endsWith(".csx") && n !== "lib/leaf-std.csx" &&
    /\bLeaf_\w+\s*\(/.test(files[n]));
  row.turn_dirs = [writeTurn(row.out_dir, row.run_id, 1, bytes)];
}

const ARMS: Record<string, boolean> = { baseline: false, assisted: true };

/** Identity checks as piecesAb.ts:322-334. The task hash replaces the fixture hash; stub runs on any host. */
export function checkIdentity(row: Row) {
  const laptops = new Map([["zachs-laptop", "zwlaptop"], ["kevs-laptop", "kevs-laptop"]]);
  const allowed = row.provider === "stub" || (process.platform === "darwin"
    ? row.host === "mac-mini" && execFileSync("scutil", ["--get", "LocalHostName"], {encoding:"utf8"}).trim().toLowerCase() === "evans-mac-mini"
    : process.platform === "win32" && laptops.get(row.host) === hostname().toLowerCase() && row.provider !== "qwen4");
  if (!allowed || typeof row.pieces !== "boolean" || !Object.hasOwn(ARMS, row.arm) || ARMS[row.arm] !== row.pieces ||
      (row.provider === "claude" && (row.model_requested !== "claude-sonnet-5-5" || !(row.budget > 0 && row.budget <= 50))) ||
      (row.provider === "stub" && (row.model_requested !== "stub" || row.rep !== 1)))
    throw Error("trial host or selection mismatch");
  if ((row.pieces ? "on" : "off") !== process.env.LEAF_BRANCH_PIECES ||
      !["stub", "claude", "qwen4"].includes(row.provider) || row.dry_run !== (row.provider === "stub") ||
      typeof row.run_id !== "string" || !SAFE_SEGMENT.test(row.run_id) || typeof row.out_dir !== "string" || !row.out_dir ||
      !(row.author_timeout > 0))
    throw Error("trial identity mismatch");
  assertTaskPath(row.task_path);
}

async function runRow(row: Row, stage: Stager) {
  const root = mkdtempSync(join(tmpdir(), "studio-bench-"));
  const start = performance.now();
  try {
    checkIdentity(row);
    await trial(row, root, stage);
  } catch (err) {
    row.failure_class = err instanceof Refusal ? "task_refused" : "infrastructure";
    row.refusal = err instanceof Refusal ? err.message : undefined;
    if (row.dry_run) row.debug = String(err).slice(0, 400);
  } finally {
    row.total_ms = performance.now() - start;
    row.compile_retries = Math.max(0, row.compile_attempts - 1);
    rmSync(root, { recursive: true, force: true });
  }
  return row;
}

const SAMPLE_TASK = {
  schema: TASK_SCHEMA, id: "X00", size: "S", kind: "create", host: "autocad", probe: null, starting_package: null,
  drawing_seed: { polylines: [{ layer: "0", closed: true, points: [[0, 0], [1000, 0], [1000, 500], [0, 500]] }] },
  permissions: { capabilities: ["drawing.read", "drawing.write"], network: false, host_writes: "apply_on_confirm" },
  output_allowance: { max_output_tokens: 8192, max_attempts: 3, wall_cap_s: 300 },
  turns: [{ text: "Public sample only, not a benchmark task: draw a circle of radius 100 at each corner of the picked rectangle.",
    confirm: null, between_turns: null }],
  context_packet: { studio_direct: true },
};

/** The public sample task: the worktree's .pair-ref copy when present, else the embedded public copy. */
function sampleTaskBytes() {
  const here = dirname(fileURLToPath(import.meta.url));
  for (const candidate of [join(process.cwd(), ".pair-ref/sample-task.json"), join(here, "../../.pair-ref/sample-task.json"),
    join(here, "../../../.pair-ref/sample-task.json")])
    if (existsSync(candidate)) return { bytes: readFileSync(candidate), source: candidate };
  return { bytes: Buffer.from(JSON.stringify(SAMPLE_TASK)), source: "embedded" };
}

/** Offline self-test: refusals, starting-package commit and one stub trial. Exit 0 only if all pass. */
async function selfTest() {
  const scratch = mkdtempSync(join(tmpdir(), "studio-bench-selftest-"));
  const results: [string, boolean][] = [];
  const refuses = (name: string, fn: () => unknown, pattern: RegExp) => {
    try { fn(); results.push([name, false]); }
    catch (err) { results.push([name, err instanceof Refusal && pattern.test(err.message)]); }
  };
  try {
    const sample = sampleTaskBytes();
    const sampleSha = hash(sample.bytes);
    const okPath = join(scratch, "tasks", "X00.json");
    mkdirSync(dirname(okPath), { recursive: true });
    writeFileSync(okPath, sample.bytes);
    results.push(["sample task loads", loadTask(okPath, sampleSha).id === "X00"]);

    const oracleDir = join(scratch, "oracles");
    mkdirSync(oracleDir);
    writeFileSync(join(oracleDir, "X00.json"), sample.bytes);
    refuses("oracle segment refused", () => loadTask(join(oracleDir, "X00.json"), sampleSha), /oracle/);
    refuses("checks.json refused", () => loadTask(join(scratch, "tasks", "checks.json"), sampleSha), /oracle/);
    refuses("expected refused", () => loadTask(join(scratch, "expected"), sampleSha), /oracle/);

    const big = join(scratch, "big.json");
    writeFileSync(big, Buffer.alloc(MAX_TASK_BYTES + 1, 32));
    refuses("oversize refused", () => loadTask(big, hash(readFileSync(big))), /over 1 MiB/);
    const deep = join(scratch, "deep.json");
    writeFileSync(deep, "[".repeat(65) + "]".repeat(65));
    refuses("depth refused", () => loadTask(deep, hash(readFileSync(deep))), /depth/);
    refuses("hash mismatch refused", () => loadTask(okPath, "0".repeat(64)), /hash mismatch/);

    const csx = "return new { ok = false };\n";
    const toolJson = JSON.stringify({ name: "seeded-repair", version: "1.0.0" }) + "\n";
    const files = { "tool.json": { content: toolJson, sha256: hash(toolJson) }, "main.csx": { content: csx, sha256: hash(csx) } };
    const seeded = { ...SAMPLE_TASK, id: "X01", kind: "repair", starting_package: { files } };
    const repoRoot = mkdtempSync(join(scratch, "repo-"));
    const repo = tenantRepo(repoRoot, validateTask(seeded));
    const show = (path: string) => execFileSync("git", ["-C", repo.dir, "show", repo.base + ":" + path], { encoding: "utf8" });
    results.push(["starting package committed", repo.toolName === "seeded-repair" &&
      show("branch-tools/seeded-repair/main.csx") === csx &&
      execFileSync("git", ["-C", repo.dir, "log", "-1", "--format=%s", repo.base], { encoding: "utf8" }).trim() === "starting package"]);
    refuses("starting package hash refused", () => tenantRepo(mkdtempSync(join(scratch, "repo-")), validateTask({
      ...seeded, starting_package: { files: { "main.csx": { content: csx, sha256: "1".repeat(64) } } } })), /hash mismatch/);

    const previous = process.env.LEAF_BRANCH_PIECES;
    process.env.LEAF_BRANCH_PIECES = "off";
    try {
      const outDir = join(scratch, "out");
      const row = await runRow({
        schema: "studio-bench-v1", run_id: "X00-stub-baseline-r01", request_id: "X00", rep: 1, provider: "stub",
        model_requested: "stub", pieces: false, arm: "baseline", host: "self-test", git_sha: "self-test", dry_run: true,
        author_timeout: 60, task_path: okPath, task_sha256: sampleSha, out_dir: outDir,
        events: [], refusals: [], compile_history: [], compile_decisions: [], submit_attempts: 0, compile_attempts: 0,
        source_decoded: 0, accepted: false, author_turns: 0, cost_usd: 0, usage_incomplete: false,
      }, offlineStubStager);
      const turn = join(outDir, row.run_id, "turn-1");
      const written = existsSync(turn) ? readdirSync(turn).sort() : [];
      results.push(["stub trial writes turn-1", row.decision === "accept" && row.turns_run === 1 &&
        row.turns_unsupported === 0 && row.task_id === "X00" && HEX64.test(row.package_sha256 ?? "") &&
        written.join(",") === "main.csx,tool.json" && !row.failure_class]);
      if (row.debug) console.log("stub debug: " + row.debug);
    } finally {
      if (previous === undefined) delete process.env.LEAF_BRANCH_PIECES;
      else process.env.LEAF_BRANCH_PIECES = previous;
    }
    console.log("sample source: " + (sample.source === "embedded" ? "embedded" : "pair-ref"));
  } finally {
    rmSync(scratch, { recursive: true, force: true });
  }
  for (const [name, ok] of results) console.log((ok ? "PASS " : "FAIL ") + name);
  const failed = results.filter(([, ok]) => !ok).length;
  console.log(failed ? `self-test FAILED ${failed}/${results.length}` : `self-test PASS ${results.length}/${results.length}`);
  return failed ? 1 : 0;
}

if (process.argv[2] === "--self-test") {
  process.exitCode = await selfTest();
} else {
  const row: Row = JSON.parse(process.argv[2]);
  await runRow(row, authorLoopStager);
  process.stdout.write(redactProvider(JSON.stringify(row)) + "\n");
}

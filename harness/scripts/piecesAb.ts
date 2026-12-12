/** One process per Branch trial. The launcher sets the arm before ES modules load. */
import { execFileSync } from "node:child_process";
import { createHash, randomUUID } from "node:crypto";
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { hostname, tmpdir } from "node:os";
import { join } from "node:path";
import { AuthorLoop, authorCostOf } from "../src/vendor/mushy-author/agent/authorLoop.js";
import { branchTargetPrompt, runBranchTargetSession, type BranchAuthorRunner,
  type BranchAuthorSdk } from "../src/vendor/mushy-author/agent/branchTargetPrompt.js";
import { LEAF_STD_CSX, withLeafStdProposal } from "../src/vendor/mushy-author/agent/leafStd.js";
import { runHostRun } from "../src/hostRun/archicadHostRun.js";

type Row = Record<string, any>;
type Point = [number, number];
const hash = (data: string | Buffer) => createHash("sha256").update(data).digest("hex");
const same = (a: unknown, b: number) => typeof a === "number" && Math.abs(a - b) <= 1e-6;
const point = (a: Point, b: Point) => a?.length === 2 && same(a[0], b[0]) && same(a[1], b[1]);

function rectangle(e: Row, expected: Point[]) {
  const p: Point[] = e.points ?? [];
  if (e.type !== "Polyline" || !e.closed || p.length !== 4) return false;
  return p.some((_, i) => [1, -1].some(dir =>
    expected.every((v, j) => point(p[(i + dir * j + 4) % 4], v))));
}

function check(f: Row, doc: Row, manifest: Row) {
  const failures: string[] = [];
  let total = 0;
  function expect(name: string, ok: boolean) {
    total++;
    if (!ok) failures.push(name);
  }
  const { returns, geometry: g, sliders } = Object.assign({}, ...f.assertions);
  const result = doc.returned;
  if (typeof returns === "number") {
    const values = result && typeof result === "object" ? Object.values(result) : [result];
    expect("returned value", values.length === 1 && same(values[0], returns));
  } else {
    for (const [key, value] of Object.entries(returns)) {
      if (key === "counts") {
        const counts = result?.counts ?? result?.byLayer ?? result;
        for (const [layer, n] of Object.entries(value as Record<string, number>))
          expect(layer, same(counts?.[layer], n));
      } else expect(key, same(result?.[key], value as number));
    }
  }
  for (const [name, bounds] of Object.entries(sliders ?? {}) as [string, Point][]) {
    const control = manifest.params?.properties?.[name];
    expect(name, control?.["x-leaf-widget"] === "slider" &&
      same(control.minimum, bounds[0]) && same(control.maximum, bounds[1]));
  }
  const elements: Row[] = [...doc.elements];
  const delta = doc.delta;
  const updates: Row[] = g.updates ?? [];
  expect("mutation delta", delta.erased.length === 0 && delta.updated.length === updates.length &&
    updates.every(u => delta.updated.includes(u.handle)) && delta.created.length === elements.length - updates.length);
  function take(name: string, matches: (e: Row) => boolean) {
    const i = elements.findIndex(matches);
    expect(name, i >= 0);
    if (i >= 0) elements.splice(i, 1);
  }
  for (const u of updates)
    take(u.handle, e => e.handle === u.handle && e.layer === u.layer && rectangle(e, u.points));
  for (const c of g.circles ?? [])
    take("circle", e => e.type === "Circle" && e.layer === c.layer && point(e.center, c.center) && same(e.radius, c.radius));
  for (const l of g.lines ?? [])
    take("line", e => e.type === "Line" && e.layer === l.layer && e.points?.length === 2 &&
      [0, 1].some(i => point(e.points[i], l.start) && point(e.points[1-i], l.end)));
  if (g.grid) {
    const [layer, x0, y0, cols, rows, w, h, dx, dy] = g.grid;
    for (let i = 0; i < rows * cols; i++) {
      const x = x0 + i % cols * dx, y = y0 + Math.floor(i / cols) * dy;
      take("outline " + i, e => e.layer === layer &&
        rectangle(e, [[x,y], [x+w,y], [x+w,y+h], [x,y+h]]));
    }
    if (g.labels) {
      const [labelLayer, prefix, n] = g.labels;
      for (let i = 0; i < n; i++) {
        const text = prefix + String(i+1).padStart(2, "0");
        const center: Point = [x0 + i % cols * dx + w/2, y0 + Math.floor(i / cols) * dy + h/2];
        take(text, e => ["DBText", "MText"].includes(e.type) && e.layer === labelLayer && e.text === text &&
          (prefix === "M" ? e.attachment === "MiddleCenter" ? point(e.position, center) :
            e.type === "DBText" && e.attachment === "BaseLeft" && Array.isArray(e.estimatedCenter) &&
            Math.hypot(e.estimatedCenter[0] - center[0], e.estimatedCenter[1] - center[1]) <= 0.25 * e.height
            : Math.abs(e.position[1] - (y0 + i * dy + h/2)) <= dy/2));
      }
    }
  }
  expect("no extra entities", elements.length === 0);
  return { assertions_total: total, assertions_passed: total - failures.length, failures, semantic_ok: !failures.length };
}

function proposal(f: Row, pieces: boolean) {
  const names = ["rows", "cols", "width", "height", "gap"];
  const properties = Object.fromEntries(names.map(name => [name, { type: "integer" }]));
  const read = names.map(name => pieces ? `int ${name} = Leaf_Int("${name}", 0);`
    : `int ${name} = Ctx.Args.Value<int>("${name}");`).join("\n");
  const main_csx = `using Autodesk.AutoCAD.DatabaseServices;
using Autodesk.AutoCAD.Geometry;
using Newtonsoft.Json.Linq;
object Run() {
  ${read}
  int count = 0;
  using (var tr = ${pieces ? "Leaf_Begin()" : "Ctx.Db.TransactionManager.StartTransaction()"}) {
    ${pieces ? "var ms = Leaf_ModelSpace(tr, true);" : `
    var bt = (BlockTable)tr.GetObject(Ctx.Db.BlockTableId, OpenMode.ForRead);
    var ms = (BlockTableRecord)tr.GetObject(bt[BlockTableRecord.ModelSpace], OpenMode.ForWrite);
    var layers = (LayerTable)tr.GetObject(Ctx.Db.LayerTableId, OpenMode.ForWrite);
    foreach (var name in new[] { "PV-MODULES", "PV-LABELS" }) {
      if (!layers.Has(name)) {
        var layer = new LayerTableRecord();
        layer.Name = name;
        layers.Add(layer);
        tr.AddNewlyCreatedDBObject(layer, true);
      }
    }`}
    for (int r=0; r<rows; r++) for (int c=0; c<cols; c++) {
      double x = c*(width+gap), y = r*(height+gap);
      string label = "M" + (++count).ToString("00");
      ${pieces ? `
      Leaf_Add(tr, ms, Leaf_Rect(x,y,width,height), "PV-MODULES");
      Leaf_LabelCell(tr, ms, "M", count, x, y, width, height, 1, "PV-LABELS");` : `
      var p = new Polyline();
      p.AddVertexAt(0,new Point2d(x,y),0,0,0);
      p.AddVertexAt(1,new Point2d(x+width,y),0,0,0);
      p.AddVertexAt(2,new Point2d(x+width,y+height),0,0,0);
      p.AddVertexAt(3,new Point2d(x,y+height),0,0,0);
      p.Closed = true;
      p.Layer = "PV-MODULES";
      ms.AppendEntity(p);
      tr.AddNewlyCreatedDBObject(p,true);
      var t = new DBText();
      t.Position = new Point3d(x+width/2.0-label.Length*0.6/2, y+height/2.0-0.5, 0);
      t.TextString = label;
      t.Height = 1;
      t.Layer = "PV-LABELS";
      ms.AppendEntity(t);
      tr.AddNewlyCreatedDBObject(t,true);`}
    }
    tr.Commit();
  }
  return new { count };
}
return Run();`;
  return { name: f.tool_name, version: "1.0.0", description: "Draw and label a module grid.",
    params: { type: "object", properties, required: names, additionalProperties: false },
    returns: { type: "object", properties: { count: { type: "integer" } }, required: ["count"] },
    capabilities: ["drawing.read", "drawing.write"], hosts: { min_release: 2023, min_host_api: 1 },
    timeout_ms: 30000, idempotent: false, main_csx, lib: {} };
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

async function trial(row: Row, f: Row, root: string) {
  const stub = row.provider === "stub", mini = row.provider === "qwen4";
  const endpoint = mini ? "http://127.0.0.1:8080" : "https://api.anthropic.com";
  const apiKey = stub ? "stub-no-network" : mini
    ? readFileSync(process.env.PIECES_MINI_KEY_FILE!, "utf8").trim() : readFileSync(0, "utf8").trim();
  if (!stub && !mini && !/^sk-ant-api[\w-]+$/.test(apiKey)) {
    row.failure_class = "credential_delivery";
    return;
  }
  if (!apiKey || (!stub && !mini && !(row.budget > 0))) throw Error("grant unavailable");
  const git = (...args: string[]) => execFileSync("git", args, { cwd: root, encoding: "utf8" });
  git("init", "-q", "-b", "main");
  writeFileSync(join(root, "registry.json"), '{"version":1,"tools":[]}\n');
  git("add", "registry.json");
  git("-c", "user.name=Benchmark", "-c", "user.email=bench@example.invalid", "-c", "commit.gpgsign=false",
    "commit", "-qm", "baseline");
  const base = git("rev-parse", "HEAD").trim();
  const dir = join(root, "tenant.git");
  git("clone", "-q", "--bare", ".", dir);
  const deny = () => { throw Error("forbidden benchmark operation"); };
  const ports = {
    tenantRepo: { bare: async () => ({ dir }), withTenantLease: async (_: string, action: Function) =>
      action(async (fn: Function) => fn()) },
    broker: { runTool: deny }, customizationCoordination: { recordStaged: async () => {}, authorizePublish: deny },
  } as unknown as ConstructorParameters<typeof AuthorLoop>[0];
  const runner: BranchAuthorRunner = async input => {
    row.prompt_sha256 = hash(input.systemPrompt);
    row.pieces_prompt = input.systemPrompt.includes("=== Leaf pieces ===");
    if (row.pieces_prompt !== row.pieces || input.systemPrompt.includes("Worked example grid-rects") !== row.pieces ||
        input.systemPrompt.includes("lib/leaf-std.csx") !== row.pieces ||
        !input.systemPrompt.includes("Rule for EVERY Branch tool") || !input.systemPrompt.includes("Pinned API allowlist"))
      throw Error("prompt mismatch");
    const submit: typeof input.submitBranchToolProposal = async p => {
      row.submit_attempts++;
      if (mini) (row.submissions ??= []).push({ main_csx: (p as Row)?.main_csx, lib: (p as Row)?.lib });
      try { return await input.submitBranchToolProposal(p); }
      catch (err) {
        const e = err as Row;
        if (mini) row.submissions.at(-1).diagnostics = e.compile?.diagnostics ?? e.diagnostics;
        row.refusals.push({ rule: e.diagnostics?.[0]?.rule ?? null, decision: e.compile?.summary?.decision,
          codes: e.compile?.diagnostics?.map((d: Row) => d.code) });
        if (stub) row.stub_error = e.diagnostics?.[0]?.message?.slice(0, 400);
        throw err;
      }
    };
    if (stub) {
      const valid = proposal(f, row.pieces);
      if (row.pieces) {
        const on = JSON.stringify(withLeafStdProposal(valid));
        delete process.env.LEAF_BRANCH_PIECES;
        try {
          row.default_identical = branchTargetPrompt() === input.systemPrompt &&
            JSON.stringify(withLeafStdProposal(valid)) === on;
        } finally { process.env.LEAF_BRANCH_PIECES = "on"; }
      }
      try { await submit({ ...valid, main_csx: "return MissingBenchmarkSymbol();" }); }
      catch (err) { if (row.refusals[0]?.rule !== "V18") throw err; }
      // AuthorLoop writes new Date() and changeSetId into tool.json. Freeze only
      // this isolated stub submission so the full staged bytes can be compared.
      const clock = globalThis.Date;
      globalThis.Date = new Proxy(clock, {
        construct: (target, args) => Reflect.construct(target, args.length ? args : ["2026-12-12T00:00:00Z"]),
      });
      try { await submit(valid); }
      finally { globalThis.Date = clock; }
      delete row.stub_error;
      row.author_turns = 2;
      row.model_observed = "stub";
      return { preview: "P01" };
    }
    return runBranchTargetSession({ ...input, submitBranchToolProposal: submit }, {
      timeoutMs: row.author_timeout * 1000,
      sdkImport: async () => observeSdk(await import(["@anthropic-ai", "claude-agent-sdk"].join("/")), row, endpoint, apiKey),
    });
  };
  const loop = new AuthorLoop(ports, runner);
  console.info = console.error = (s: unknown) => {
    const line = String(s);
    const stage = / stage=(\w+) /.exec(line)?.[1];
    if (stage) row.events.push(stage);
    if (stage === "compile") row.compile_attempts++;
    if (stage === "source_decoded") row.source_decoded++;
    const decision = /branch (compile|net48) check: decision=(\S+)/.exec(line);
    if (decision?.[1] === "compile") row.compile_decisions.push(decision[2]);
    if (decision?.[1] === "net48") row.net48_decision = decision[2];
  };
  const request = {
    changeSetId: stub ? "00000000-0000-4000-8000-000000000001" : randomUUID(),
    expectedBaseSha: base, platformRelease: "benchmark",
    workspaceContractDigest: hash("pieces-ab-v1"), idempotencyKey: randomUUID(),
    target: "branch" as const, toolName: f.tool_name,
    credentialGrant: { kind: "api_key" as const, apiKey, model: row.model_requested, ...(mini ? { baseUrl: endpoint } : {}) },
    ...(row.provider === "claude" ? { budgetUsd: row.budget } : {}),
  };
  const start = performance.now();
  let staged;
  try {
    staged = await loop.stage("pieces-ab", f.request, request);
  } catch (err) {
    const e = err as Row;
    row.cost_usd = authorCostOf(err) ?? row.cost_usd;
    row.author_turns = e.reason?.turns ?? row.author_turns;
    row.failure_reason = e.reason?.code ?? null;
    row.compile_history = e.compile?.compile_attempts ?? [];
    row.failure_rule = row.refusals.at(-1)?.rule ?? null;
    if (stub) row.stage_error = e.message?.slice(0, 400);
    if (row.provider === "claude" && !row.provider_error && !row.model_observed)
      row.provider_error = redactProvider(String(e.message ?? err)).slice(0, 500);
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
  row.compile_history = staged.compile_attempts;
  const t = staged.telemetry;
  if (t) Object.assign(row, {
    author_turns: t.turns, input_tokens: t.input_tokens, output_tokens: t.output_tokens,
    cache_read_tokens: t.cache_read_input_tokens, cache_write_tokens: t.cache_creation_input_tokens,
    usage_incomplete: "usage_incomplete" in t && t.usage_incomplete === true, cost_usd: t.total_cost_usd ?? row.cost_usd,
  });
  if (row.provider_mismatch || row.model_observed !== row.model_requested || !row.compile_attempts ||
      row.compile_decisions.some((s: string) => s.startsWith("unavailable")))
    throw Error("unverified build");
  row.accepted = true;
  row.decision = "accept";
  const tree = staged.receipt.staged_commit + ":branch-tools/" + f.tool_name;
  const names = git("-C", dir, "ls-tree", "-rz", "--name-only", tree).split("\0").filter(Boolean);
  const files = Object.fromEntries(names.map(n => [n, git("-C", dir, "show", tree + "/" + n)]));
  if (mini) row.package_files = files;
  row.package_sha256 = hash(JSON.stringify(files));
  row.pieces_injected = Object.hasOwn(files, "lib/leaf-std.csx");
  row.pieces_load = /^\s*#load\s+"lib\/leaf-std\.csx"/m.test(files["main.csx"]);
  row.pieces_used = names.some(n => n.endsWith(".csx") && n !== "lib/leaf-std.csx" && /\bLeaf_\w+\s*\(/.test(files[n]));
  row.contaminated = !row.pieces && (row.pieces_injected || Object.values(files).some(s =>
    s.includes(LEAF_STD_CSX.trim()) || /\bTransaction\s+Leaf_Begin\s*\(/.test(s)));
  const before = performance.now();
  const outcome = await runHostRun({ target: "branch", files, args: f.args, drawing_seed: f.seed },
    { timeoutMs: 60000, warm: false });
  row.emulate_ms = performance.now() - before;
  if (outcome.status !== 200) {
    row.emulator_error = outcome.code;
    row.failure_class = "infrastructure";
    return;
  }
  const doc = JSON.parse(outcome.body.toString());
  if (mini) row.emulator_result = doc;
  row.first_run_ok = doc.mode === "emulate" && doc.ok === true;
  row.semantic_ok = false;
  if (row.first_run_ok) Object.assign(row, check(f, doc, JSON.parse(files["tool.json"])));
  else row.emulator_error = doc.error?.code ?? doc.error ?? doc.reason ?? "script_exception";
  if (stub && !row.semantic_ok) row.debug = { log: doc.log, returned: doc.returned, element: doc.elements?.[0], error: doc.error };
}

const row: Row = JSON.parse(process.argv[2]);
const laptops = new Map([["zachs-laptop", "zwlaptop"], ["kevs-laptop", "kevs-laptop"]]);
const allowed = process.platform === "darwin"
  ? row.host === "mac-mini" && execFileSync("scutil", ["--get", "LocalHostName"], {encoding:"utf8"}).trim().toLowerCase() === "evans-mac-mini"
  : process.platform === "win32" && laptops.get(row.host) === hostname().toLowerCase() && row.provider !== "qwen4";
if (!allowed || typeof row.pieces !== "boolean" ||
    (row.provider === "claude" && (row.model_requested !== "claude-sonnet-5-5" || !(row.budget > 0 && row.budget <= 50))) ||
    (row.provider === "stub" && (row.model_requested !== "stub" || row.request_id !== "P01" || row.rep !== 1)))
  throw Error("trial host or selection mismatch");
const fixture = readFileSync("scripts/piecesAb.fixtures.json");
if (hash(fixture) !== row.fixture_sha256 || (row.pieces ? "on" : "off") !== process.env.LEAF_BRANCH_PIECES ||
    !["stub", "claude", "qwen4"].includes(row.provider) || row.dry_run !== (row.provider === "stub"))
  throw Error("trial identity mismatch");
const f = JSON.parse(fixture.toString()).requests.find((r: Row) => r.id === row.request_id);
const root = mkdtempSync(join(tmpdir(), "pieces-ab-"));
const start = performance.now();
try { await trial(row, f, root); }
catch (err) {
  row.failure_class = "infrastructure";
  if (row.dry_run) row.debug = String(err).slice(0, 400);
} finally {
  row.total_ms = performance.now() - start;
  row.compile_retries = Math.max(0, row.compile_attempts - 1);
  rmSync(root, {recursive: true, force: true});
  process.stdout.write(redactProvider(JSON.stringify(row)) + "\n");
}

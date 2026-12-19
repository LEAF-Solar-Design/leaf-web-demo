import { spawn } from "node:child_process";
import { mkdir, mkdtemp, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";
import { crc32 } from "node:zlib";
import { z } from "zod";

export interface BranchCompileDiagnostic {
  file: string;
  line: number;
  column: number;
  code: string;
  message: string;
}
export interface BranchCompileSummary {
  pass: boolean;
  decision: "accept" | "malformed" | "compile_failed" | "unavailable";
  errors: number;
}
type UnavailableCode = "not_configured" | "timeout" | "spawn_failed" | "bad_output" | "busy";
export type BranchCompileOutcome = (
  | { status: "accept"; allowlistSha256: string }
  | { status: "accept"; host: "archicad" | "revit"; allowlistSha256?: never }
  | { status: "refused"; decision: "malformed" | "compile_failed"; diagnostics: string[]; structured: BranchCompileDiagnostic[] }
  | { status: "unavailable"; code: UnavailableCode }
) & { ms: number; summary: BranchCompileSummary };

export interface BranchCompileOptions {
  host?: "archicad" | "revit";
  target?: "net8" | "net48";
  bin?: string;
  refs?: string;
  timeoutMs?: number;
  command?: string[];
}

export function branchCompileDisabled(env: NodeJS.ProcessEnv = process.env): boolean {
  return env.LEAF_BRANCH_COMPILE_CHECK === "off";
}

let testCheck: typeof branchCompileCheck | null = null;
let testNet48Check: typeof branchCompileCheck | null = null;
export function setBranchCompileCheckForTests(fn: typeof branchCompileCheck | null): void {
  testCheck = fn;
}

export function setBranchCompileNet48CheckForTests(fn: typeof branchCompileCheck | null): void {
  testNet48Check = fn;
}

export function branchHostFloor(outcome: BranchCompileOutcome): 2023 | 2025 | null {
  if (outcome.status === "accept") return 2023;
  if (outcome.status === "unavailable" && outcome.code === "not_configured") return null;
  return 2025;
}

export function branchCompileDecision(outcome: BranchCompileOutcome): string {
  return outcome.status === "unavailable" ? `unavailable:${outcome.code}` : outcome.summary.decision;
}

// ZIP32 with stored UTF-8 entries. The package validator bounds sizes and count.
function storedZip(packageName: string, files: Record<string, string>): Buffer {
  const records: Buffer[] = [];
  const directory: Buffer[] = [];
  let offset = 0;
  const paths = Object.keys(files).sort();
  for (const path of paths) {
    const name = Buffer.from(`${packageName}/${path}`);
    const content = Buffer.from(files[path]);
    const local = Buffer.alloc(30);
    local.writeUInt32LE(0x04034b50, 0);
    local.writeUInt16LE(20, 4);
    local.writeUInt16LE(0x800, 6);
    local.writeUInt16LE(0x21, 12); // 1980-01-01, earliest DOS date
    local.writeUInt32LE(crc32(content), 14);
    local.writeUInt32LE(content.length, 18);
    local.writeUInt32LE(content.length, 22);
    local.writeUInt16LE(name.length, 26);
    records.push(local, name, content);

    const central = Buffer.alloc(46);
    central.writeUInt32LE(0x02014b50, 0);
    central.writeUInt16LE(20, 4);
    local.copy(central, 6, 4, 30);
    central.writeUInt32LE(offset, 42);
    directory.push(central, name);
    offset += local.length + name.length + content.length;
  }
  const index = Buffer.concat(directory);
  const end = Buffer.alloc(22);
  end.writeUInt32LE(0x06054b50, 0);
  end.writeUInt16LE(paths.length, 8);
  end.writeUInt16LE(paths.length, 10);
  end.writeUInt32LE(index.length, 12);
  end.writeUInt32LE(offset, 16);
  return Buffer.concat([...records, index, end]);
}

let running = 0;
const waiters = new Set<() => boolean>();
function acquire(deadline: number): Promise<boolean> {
  if (running < 2) {
    running++;
    return Promise.resolve(true);
  }
  return new Promise(resolve => {
    const take = () => {
      clearTimeout(timer);
      waiters.delete(take);
      const ready = performance.now() < deadline;
      resolve(ready);
      return ready;
    };
    const timer = setTimeout(() => {
      waiters.delete(take);
      resolve(false);
    }, Math.max(0, deadline - performance.now()));
    waiters.add(take);
  });
}
function release(): void {
  for (const take of waiters) if (take()) return;
  running--;
}

const hash = z.string().regex(/^[0-9a-f]{64}(?![\s\S])/i).nullable();
const report = z.strictObject({
  schema: z.literal("leaf.tool-check.v1"),
  ok: z.boolean(),
  decision: z.enum(["accept", "malformed", "compile_failed"]),
  diagnostics: z.array(z.string()).max(50),
  package_digest: hash,
  allowlist_sha256: hash,
  framework: z.string(),
});

const archicadReport = z.object({
  mode: z.literal("check"),
  tool: z.string(),
  version: z.string(),
  ok: z.boolean(),
  decision: z.enum(["compiled", "compile_failed"]),
  diagnostics: z.array(z.object({
    code: z.string().min(1),
    file: z.string(),
    line: z.number().int().nonnegative(),
    message: z.string().min(1),
  })),
  error: z.string().optional(),
});

function diagnostic(text: string): BranchCompileDiagnostic {
  const match = /^([A-Za-z0-9_./-]{1,200})\((\d{1,6}),(\d{1,6})\): (CS\d{4}|scan|V19-\d{2}): (.{1,500})$/.exec(text);
  if (!match) return { file: "", line: 0, column: 0, code: "unparsed", message: text.slice(0, 500) };
  return { file: match[1], line: Number(match[2]), column: Number(match[3]), code: match[4], message: match[5] };
}
function unavailable(code: UnavailableCode, ms: number): BranchCompileOutcome {
  return { status: "unavailable", code, ms, summary: { pass: false, decision: "unavailable", errors: 0 } };
}

function parseJsonLine(stdout: Buffer): unknown {
  const line = new TextDecoder("utf-8", { fatal: true, ignoreBOM: true }).decode(stdout).replace(/\r?\n$/, "");
  if (/[\r\n]/.test(line)) throw new Error("expected one JSON line");
  return JSON.parse(line);
}

function parseOutput(stdout: Buffer, exit: number | null, ms: number): BranchCompileOutcome {
  try {
    const doc = report.parse(parseJsonLine(stdout));
    const { decision, diagnostics } = doc;
    if (exit === 0 && doc.ok && decision === "accept" && doc.allowlist_sha256) {
      return { status: "accept", allowlistSha256: doc.allowlist_sha256, ms, summary: { pass: true, decision, errors: 0 } };
    }
    if (exit === 1 && !doc.ok && decision !== "accept") {
      return { status: "refused", decision, diagnostics, structured: diagnostics.map(diagnostic), ms,
        summary: { pass: false, decision, errors: diagnostics.length } };
    }
  } catch { /* Malformed UTF-8, JSON and schema violations all fail closed. */ }
  return unavailable("bad_output", ms);
}

function parseArchicadOutput(
  stdout: Buffer, exit: number | null, ms: number, packageName: string, files: Record<string, string>, host: "archicad" | "revit",
): BranchCompileOutcome {
  try {
    const doc = archicadReport.parse(parseJsonLine(stdout));
    const { version } = JSON.parse(files["tool.json"]) as { version: string };
    if (doc.tool !== packageName || doc.version !== version) return unavailable("bad_output", ms);
    if (exit === 0 && doc.ok && doc.decision === "compiled" && doc.diagnostics.length === 0 && doc.error === undefined) {
      return { status: "accept", host, ms, summary: { pass: true, decision: "accept", errors: 0 } };
    }
    if (exit === 1 && !doc.ok && doc.decision === "compile_failed") {
      const structured = doc.diagnostics.map(d => ({
        ...d, file: !Object.hasOwn(files, d.file) && Object.hasOwn(files, `lib/${d.file}`) ? `lib/${d.file}` : d.file,
        column: 0,
      }));
      const diagnostics = structured.map(d => `${d.file}(${d.line},0): ${d.code}: ${d.message}`);
      return { status: "refused", decision: "compile_failed", diagnostics, structured, ms,
        summary: { pass: false, decision: "compile_failed", errors: diagnostics.length } };
    }
  } catch { /* Invalid host output fails closed. */ }
  return unavailable("bad_output", ms);
}

async function runChecker(
  command: string[], argv: string[], dir: string, refs: string | undefined, start: number, deadline: number,
  parse: typeof parseOutput,
): Promise<BranchCompileOutcome> {
  const elapsed = () => Math.round(performance.now() - start);
  const remaining = deadline - performance.now();
  if (remaining <= 0) return unavailable("timeout", elapsed());
  const env: NodeJS.ProcessEnv = {
    PATH: process.env.PATH ?? "", HOME: dir, NUGET_PACKAGES: refs,
    DOTNET_CLI_TELEMETRY_OPTOUT: "1", DOTNET_NOLOGO: "1", DOTNET_gcServer: "0",
  };
  // Node otherwise copies its coverage destination from the parent even with
  // an explicit env. An undefined own property suppresses that implicit copy.
  Object.defineProperty(env, "NODE_V8_COVERAGE", { value: undefined });
  const child = spawn(command[0], [...command.slice(1), ...argv], {
    cwd: dir, windowsHide: true, shell: false, stdio: ["ignore", "pipe", "ignore"],
    env,
  });
  return new Promise(resolve => {
    const chunks: Buffer[] = [];
    let size = 0;
    let failure: UnavailableCode | undefined;
    const stop = (code: UnavailableCode) => {
      if (failure) return;
      failure = code;
      child.kill("SIGKILL");
    };
    const timer = setTimeout(() => stop("timeout"), remaining);
    child.stdout.on("data", (chunk: Buffer) => {
      size += chunk.length;
      if (size > 1024 * 1024) stop("bad_output");
      else chunks.push(chunk);
    });
    child.stdout.on("error", () => stop("bad_output"));
    child.on("error", () => { failure ??= "spawn_failed"; });
    child.once("close", (exit, signal) => {
      clearTimeout(timer);
      if (performance.now() >= deadline) failure ??= "timeout";
      resolve(failure || signal ? unavailable(failure ?? "bad_output", elapsed())
        : parse(Buffer.concat(chunks), exit, elapsed()));
    });
  });
}

export async function branchCompileCheck(packageName: string, files: Record<string, string>, opts: BranchCompileOptions = {}): Promise<BranchCompileOutcome> {
  const scriptHost = opts.host === "archicad" || opts.host === "revit" ? opts.host : null;
  const check = scriptHost ? null : opts.target === "net48" ? testNet48Check : testCheck;
  if (check) {
    try { return await check(packageName, files, opts); }
    catch (error) {
      if (opts.target !== "net48") throw error;
      return unavailable("spawn_failed", 0);
    }
  }
  const start = performance.now();
  const deadline = start + (opts.timeoutMs ?? 30_000);
  const bin = opts.bin ?? (scriptHost === "archicad" ? process.env.LEAF_ARCHICAD_COMPILE_BIN
    : scriptHost === "revit" ? process.env.LEAF_REVIT_COMPILE_BIN
    : opts.target === "net48" ? process.env.LEAF_BRANCH_COMPILE_NET48_BIN : process.env.LEAF_BRANCH_COMPILE_BIN);
  const refs = scriptHost ? undefined : opts.refs ?? process.env.LEAF_BRANCH_COMPILE_REFS;
  if (!bin || (!scriptHost && !refs)) return unavailable("not_configured", 0);
  if (!await acquire(deadline)) return unavailable("busy", Math.round(performance.now() - start));
  try {
    const dir = await mkdtemp(join(tmpdir(), scriptHost ? `${scriptHost}-compile-` : "branch-compile-"));
    try {
      if (scriptHost) {
        const entries = Object.entries(files);
        if (entries.some(([path]) => path !== "main.csx" && path !== "tool.json" && !/^lib\/[a-z0-9][a-z0-9-]*\.csx(?![\s\S])/.test(path))) {
          return unavailable("bad_output", Math.round(performance.now() - start));
        }
        if (entries.some(([path]) => path.startsWith("lib/"))) await mkdir(join(dir, "lib"));
        for (const [path, source] of entries) await writeFile(join(dir, path), source, "utf8");
        return await runChecker(opts.command ?? [resolve(bin)], ["check", resolve(dir)], dir, refs, start, deadline,
          (stdout, exit, ms) => parseArchicadOutput(stdout, exit, ms, packageName, files, scriptHost));
      }
      await writeFile(join(dir, "package.zip"), storedZip(packageName, files));
      return await runChecker(opts.command ?? [bin], ["--package", join(dir, "package.zip")], dir, refs, start, deadline, parseOutput);
    } finally {
      await rm(dir, { recursive: true, force: true, maxRetries: 3 });
    }
  } catch {
    return unavailable("spawn_failed", Math.round(performance.now() - start));
  } finally {
    release();
  }
}

export interface BranchMathEvalRequest {
  code: string;
  entry_expression: string;
  libs?: Record<string, string>;
}

export type BranchMathEvalDecision = "scan_failed" | "compile_failed" | "runtime_error" | "timeout" | "malformed" | "crashed";

export type BranchMathEvalOutcome = (
  | { status: "ok"; result: unknown; stdout: string }
  | { status: "failed"; decision: BranchMathEvalDecision; diagnostics: string[] }
  | { status: "unavailable"; code: UnavailableCode }
) & { ms: number };

export interface BranchMathEvalOptions {
  bin?: string;
  timeoutMs?: number;
  command?: string[];
}

let testMathEval: typeof branchMathEval | null = null;
export function setBranchMathEvalForTests(fn: typeof branchMathEval | null): void {
  testMathEval = fn;
}

const mathEvalOkReport = z.strictObject({
  schema: z.literal("leaf.eval-math.v1"),
  ok: z.literal(true),
  result: z.unknown(),
  stdout: z.string(),
  ms: z.number().int().nonnegative(),
});

const mathEvalFailReport = z.strictObject({
  schema: z.literal("leaf.eval-math.v1"),
  ok: z.literal(false),
  decision: z.enum(["scan_failed", "compile_failed", "runtime_error", "timeout", "malformed"]),
  diagnostics: z.array(z.string()).max(25),
  ms: z.number().int().nonnegative(),
});

const MAX_MATH_EVAL_STDOUT_BYTES = 8 * 1024;
const MAX_MATH_EVAL_TIMEOUT_MS = 5_000;

function parseMathEvalOutput(stdout: Buffer, exit: number | null, ms: number): BranchMathEvalOutcome {
  try {
    const raw = parseJsonLine(stdout);
    if (exit === 0) {
      const ok = mathEvalOkReport.safeParse(raw);
      if (ok.success) return { status: "ok", result: ok.data.result, stdout: ok.data.stdout, ms };
    }
    if (exit === 1) {
      const fail = mathEvalFailReport.safeParse(raw);
      if (fail.success) return { status: "failed", decision: fail.data.decision, diagnostics: fail.data.diagnostics, ms };
    }
  } catch { /* Malformed output fails closed. */ }
  return { status: "failed", decision: "crashed", diagnostics: ["math self-test returned invalid output or aborted"], ms };
}

/**
 * Sandboxed host-free pure-math C# evaluator using ToolCheckPortable --eval-math.
 * Enforces a strict Roslyn allowlist inside the child process, scrubbed environment,
 * hard <=5s wall timeout, and hard 8 KiB stdout cap.
 */
export async function branchMathEval(
  req: BranchMathEvalRequest,
  opts: BranchMathEvalOptions = {},
): Promise<BranchMathEvalOutcome> {
  if (testMathEval) return testMathEval(req, opts);
  const start = performance.now();
  const timeoutMs = Math.min(Math.max(100, opts.timeoutMs ?? MAX_MATH_EVAL_TIMEOUT_MS), MAX_MATH_EVAL_TIMEOUT_MS);
  const deadline = start + timeoutMs;
  const bin = opts.bin ?? process.env.LEAF_BRANCH_COMPILE_BIN;
  if (!bin && !opts.command) return { status: "unavailable", code: "not_configured", ms: 0 };
  if (!await acquire(deadline)) return { status: "unavailable", code: "busy", ms: Math.round(performance.now() - start) };
  try {
    const dir = await mkdtemp(join(tmpdir(), "branch-math-"));
    try {
      const reqPath = join(dir, "request.json");
      await writeFile(reqPath, JSON.stringify({
        code: req.code,
        entry_expression: req.entry_expression,
        libs: req.libs ?? {},
      }), "utf8");
      const elapsed = () => Math.round(performance.now() - start);
      const remaining = deadline - performance.now();
      if (remaining <= 0) return { status: "unavailable", code: "timeout", ms: elapsed() };
      const env: NodeJS.ProcessEnv = {
        PATH: process.env.PATH ?? "", HOME: dir,
        DOTNET_CLI_TELEMETRY_OPTOUT: "1", DOTNET_NOLOGO: "1", DOTNET_gcServer: "0",
        DOTNET_GCHeapHardLimit: "0x10000000", DOTNET_EnableDiagnostics: "0",
      };
      Object.defineProperty(env, "NODE_V8_COVERAGE", { value: undefined });
      const command = opts.command ?? [bin!];
      const child = spawn(command[0], [...command.slice(1), "--eval-math", reqPath], {
        cwd: dir, windowsHide: true, shell: false, stdio: ["ignore", "pipe", "ignore"], env,
      });
      return await new Promise<BranchMathEvalOutcome>(resolve => {
        const chunks: Buffer[] = [];
        let size = 0;
        let failure: UnavailableCode | undefined;
        const stop = (code: UnavailableCode) => {
          if (failure) return;
          failure = code;
          child.kill("SIGKILL");
        };
        const timer = setTimeout(() => stop("timeout"), remaining);
        child.stdout.on("data", (chunk: Buffer) => {
          size += chunk.length;
          if (size > MAX_MATH_EVAL_STDOUT_BYTES) stop("bad_output");
          else chunks.push(chunk);
        });
        child.stdout.on("error", () => stop("bad_output"));
        child.on("error", () => { failure ??= "spawn_failed"; });
        child.once("close", (exit, signal) => {
          clearTimeout(timer);
          if (performance.now() >= deadline) failure ??= "timeout";
          if (failure === "timeout") {
            resolve({ status: "failed", decision: "timeout", diagnostics: ["math self-test exceeded 5s timeout"], ms: elapsed() });
            return;
          }
          if (failure === "bad_output" || signal) {
            resolve({ status: "failed", decision: "crashed", diagnostics: ["math self-test aborted or exceeded 8 KiB output cap"], ms: elapsed() });
            return;
          }
          resolve(failure
            ? { status: "unavailable", code: failure, ms: elapsed() }
            : parseMathEvalOutput(Buffer.concat(chunks), exit, elapsed()));
        });
      });
    } finally {
      await rm(dir, { recursive: true, force: true, maxRetries: 3 });
    }
  } catch {
    return { status: "unavailable", code: "spawn_failed", ms: Math.round(performance.now() - start) };
  } finally {
    release();
  }
}

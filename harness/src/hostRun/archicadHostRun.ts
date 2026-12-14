/**
 * POST /internal/host-run (contract leaf.host-run/v1, section 2).
 *
 * Runs an authored CAD package against its host emulator:
 * `<bin> run <tmpdir> <tmpdir>/_args.json [--seed <tmpdir>/_seed.json] --emulate`, where the
 * binary comes from the target: archicad -> LEAF_ARCHICAD_COMPILE_BIN, branch (AutoCAD) ->
 * LEAF_BRANCH_EMULATE_BIN, revit -> LEAF_REVIT_COMPILE_BIN. A target whose binary is not
 * configured answers 503 host_emulator_unavailable.
 * The spawn gate, minimal env and one-JSON-line parsing follow
 * vendor/mushy-author/agent/tools/branchCompileCheck.ts `runChecker`.
 *
 * Hardening contract: fails closed on any malformed request or host output.
 * Every input is bounded before anything touches the disk (<= 64 files,
 * <= 1 MiB of UTF-8 file text, <= 64 KiB of args JSON, <= 1 MiB of drawing_seed JSON), every path is
 * validated as a plain relative path under a fresh temp dir, at most two
 * emulator processes run at once, each run has a 60 s deadline (queue wait
 * included) and its stdout is capped at 4 MiB.
 */
import { spawn, type ChildProcessByStdio } from "node:child_process";
import { mkdtempSync } from "node:fs";
import { mkdir, mkdtemp, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { dirname, join, relative, resolve, sep } from "node:path";
import type { Readable, Writable } from "node:stream";

export const HOST_RUN_PATH = "/internal/host-run";
export const HOST_RUN_MAX_FILES = 64;
export const HOST_RUN_MAX_FILE_BYTES = 1024 * 1024;
export const HOST_RUN_MAX_ARGS_BYTES = 64 * 1024;
export const HOST_RUN_MAX_SEED_BYTES = 1024 * 1024;
export const HOST_RUN_TIMEOUT_MS = 60_000;
export const HOST_RUN_STDOUT_CAP = 4 * 1024 * 1024;
/**
 * Wire ceiling for the JSON body. File text is bounded at 1 MiB decoded, but
 * JSON escaping can inflate it (a control character is six bytes on the wire),
 * so the wire cap is the decoded cap times six plus room for args and framing.
 */
export const HOST_RUN_MAX_BODY_BYTES =
  6 * HOST_RUN_MAX_FILE_BYTES + 2 * HOST_RUN_MAX_ARGS_BYTES + 2 * HOST_RUN_MAX_SEED_BYTES;

const MAX_PATH_CHARS = 256;
const MAX_PATH_DEPTH = 8;
const MAX_CONCURRENT = 2;
const ARGS_FILE = "_args.json";
const SEED_FILE = "_seed.json";
export type HostRunTarget = "archicad" | "branch" | "revit";
/** Target -> the env var naming its emulator binary, read per call. */
export const HOST_RUN_BIN_ENV: Readonly<Record<HostRunTarget, string>> = Object.freeze({
  archicad: "LEAF_ARCHICAD_COMPILE_BIN",
  branch: "LEAF_BRANCH_EMULATE_BIN",
  revit: "LEAF_REVIT_COMPILE_BIN",
});
const TARGETS = new Set<string>(Object.keys(HOST_RUN_BIN_ENV));
const BODY_KEYS = new Set(["target", "files", "args", "drawing_seed"]);
const SEGMENT = /^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$/;
const WINDOWS_DEVICE = /^(con|prn|aux|nul|com\d|lpt\d)(\.|$)/i;

export type HostRunErrorCode =
  | "invalid_request" | "unknown_target" | "host_emulator_unavailable" | "host_emulator_busy"
  | "host_run_timeout" | "host_run_bad_output";

export type HostRunOutcome =
  | { status: 200; body: Buffer }
  | { status: 400 | 404 | 502 | 503 | 504; code: HostRunErrorCode };

export interface HostRunOptions {
  /** Overrides the per-target binary (HOST_RUN_BIN_ENV), read per call. */
  bin?: string;
  /** Replaces `[resolve(bin)]` as the spawned command (tests run an .mjs through node). */
  command?: string[];
  /** Defaults to HOST_RUN_TIMEOUT_MS. */
  timeoutMs?: number;
  /** Aborting kills the emulator (the caller went away). */
  signal?: AbortSignal;
  /** Reuse a warm --server worker per target. */
  warm?: boolean;
}

interface HostRunRequest {
  target: HostRunTarget;
  files: Array<[string, string]>;
  argsJson: string;
  /** Present only when the caller sent a drawing_seed object. */
  seedJson?: string;
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function fail(status: 400 | 404 | 502 | 503 | 504, code: HostRunErrorCode): HostRunOutcome {
  return { status, code };
}

/** A relative package path: forward slashes, plain segments, no `..`, no drive or root. */
export function validHostRunPath(path: string): boolean {
  if (path.length === 0 || path.length > MAX_PATH_CHARS) return false;
  const segments = path.split("/");
  if (segments.length > MAX_PATH_DEPTH) return false;
  return segments.every(segment => SEGMENT.test(segment) && !segment.endsWith(".") && !WINDOWS_DEVICE.test(segment));
}

/** Validates the whole request before any disk write. Fails closed. */
export function parseHostRunRequest(body: unknown):
  { ok: true; request: HostRunRequest } | { ok: false; outcome: HostRunOutcome } {
  const invalid = { ok: false as const, outcome: fail(400, "invalid_request") };
  if (!isRecord(body)) return invalid;
  const keys = Object.keys(body);
  if (keys.some(key => !BODY_KEYS.has(key))) return invalid;
  const { target, files, args } = body;
  if (typeof target !== "string" || target.length === 0 || target.length > 64) return invalid;
  if (!TARGETS.has(target)) return { ok: false, outcome: fail(404, "unknown_target") };

  if (!isRecord(files)) return invalid;
  const entries = Object.entries(files);
  if (entries.length === 0 || entries.length > HOST_RUN_MAX_FILES) return invalid;
  let total = 0;
  const seen = new Set<string>();
  const directories = new Set<string>();
  for (const [path, text] of entries) {
    if (typeof text !== "string" || !validHostRunPath(path)) return invalid;
    const folded = path.toLowerCase();
    if (folded === ARGS_FILE || folded === SEED_FILE || seen.has(folded)) return invalid;
    seen.add(folded);
    const bytes = Buffer.byteLength(text, "utf8");
    total += bytes;
    if (total > HOST_RUN_MAX_FILE_BYTES) return invalid;
    // A lone surrogate would be written as U+FFFD: the emulator would run bytes the caller never sent.
    if (Buffer.from(text, "utf8").toString("utf8") !== text) return invalid;
    const segments = folded.split("/");
    for (let i = 1; i < segments.length; i++) directories.add(segments.slice(0, i).join("/"));
  }
  // A file may not also be a directory of another file ("lib" next to "lib/x.csx").
  for (const path of seen) if (directories.has(path)) return invalid;

  if (!isRecord(args)) return invalid;
  let argsJson: string;
  try {
    argsJson = JSON.stringify(args);
  } catch {
    return invalid;
  }
  if (Buffer.byteLength(argsJson, "utf8") > HOST_RUN_MAX_ARGS_BYTES) return invalid;
  let seedJson: string | undefined;
  if (Object.hasOwn(body, "drawing_seed")) {
    if (!isRecord(body.drawing_seed)) return invalid;
    try {
      seedJson = JSON.stringify(body.drawing_seed);
    } catch {
      return invalid;
    }
    if (Buffer.byteLength(seedJson, "utf8") > HOST_RUN_MAX_SEED_BYTES) return invalid;
  }
  return {
    ok: true,
    request: {
      target: target as HostRunTarget, files: entries as Array<[string, string]>, argsJson,
      ...(seedJson === undefined ? {} : { seedJson }),
    },
  };
}

let running = 0;
const waiters = new Set<() => boolean>();
function acquire(deadline: number): Promise<boolean> {
  if (running < MAX_CONCURRENT) {
    running++;
    return Promise.resolve(true);
  }
  return new Promise(resolveSlot => {
    const take = () => {
      clearTimeout(timer);
      waiters.delete(take);
      const ready = performance.now() < deadline;
      resolveSlot(ready);
      return ready;
    };
    const timer = setTimeout(() => {
      waiters.delete(take);
      resolveSlot(false);
    }, Math.max(0, deadline - performance.now()));
    waiters.add(take);
  });
}
function release(): void {
  for (const take of waiters) if (take()) return;
  running--;
}

/** Exactly one JSON object line (one trailing newline allowed), strict UTF-8. Returns the line bytes. */
function parseEmulatorOutput(stdout: Buffer, exit: number | null): HostRunOutcome {
  try {
    const line = new TextDecoder("utf-8", { fatal: true, ignoreBOM: true }).decode(stdout).replace(/\r?\n$/, "");
    if (/[\r\n]/.test(line)) throw new Error("expected one JSON line");
    const doc: unknown = JSON.parse(line);
    if (!isRecord(doc) || typeof doc.ok !== "boolean") throw new Error("expected a result object");
    if (doc.ok && exit === 0 && doc.mode === "emulate") return { status: 200, body: Buffer.from(line, "utf8") };
    if (!doc.ok && (exit === 0 || exit === 1)) return { status: 200, body: Buffer.from(line, "utf8") };
  } catch { /* Malformed UTF-8, JSON and shape violations all fail closed. */ }
  return fail(502, "host_run_bad_output");
}

interface WarmWorker {
  child: ChildProcessByStdio<Writable, Readable, null>;
  commandKey: string;
  workDir: string;
  state: "starting" | "idle" | "busy";
  retireAfterRun: boolean;
  closed: boolean;
  buffer: Buffer;
  received: number;
  onLine?: (line: Buffer) => void;
  onFailure?: (kind: "close" | "error", exit?: number | null) => void;
}
const warmWorkers = new Map<HostRunTarget, WarmWorker>();
const noServerCommands = new Set<string>();
function childEnv(home: string): NodeJS.ProcessEnv {
  const env: NodeJS.ProcessEnv = {
    PATH: process.env.PATH ?? "", HOME: home,
    DOTNET_CLI_TELEMETRY_OPTOUT: "1", DOTNET_NOLOGO: "1", DOTNET_gcServer: "0",
  };
  Object.defineProperty(env, "NODE_V8_COVERAGE", { value: undefined });
  return env;
}
function retire(host: HostRunTarget, worker: WarmWorker): void {
  if (warmWorkers.get(host) === worker) warmWorkers.delete(host);
  worker.child.kill("SIGKILL");
}
/** Kill every idle or in-flight warm emulator worker and clear pool state. */
export function closeHostRunWorkers(): void {
  for (const [host, worker] of warmWorkers) retire(host, worker);
  warmWorkers.clear();
  noServerCommands.clear();
}
process.once("exit", () => closeHostRunWorkers());

function parseWarmOutput(line: Buffer): HostRunOutcome {
  return parseEmulatorOutput(line, 0);
}

async function spawnWarm(host: HostRunTarget, command: string[], commandKey: string, deadline: number,
  signal: AbortSignal | undefined): Promise<WarmWorker | HostRunOutcome | "unsupported"> {
  if (deadline <= performance.now()) return fail(504, "host_run_timeout");
  let workDir: string;
  try { workDir = mkdtempSync(join(tmpdir(), `${host}-host-worker-`)); }
  catch { return fail(503, "host_emulator_unavailable"); }
  const child = spawn(command[0], [...command.slice(1), "--server"], {
    cwd: workDir, windowsHide: true, shell: false, stdio: ["pipe", "pipe", "ignore"], env: childEnv(workDir),
  });
  const worker: WarmWorker = { child, commandKey, workDir, state: "starting", retireAfterRun: false,
    closed: false, buffer: Buffer.alloc(0), received: 0 };
  warmWorkers.set(host, worker);
  child.once("close", (exit) => {
    worker.closed = true;
    if (warmWorkers.get(host) === worker) warmWorkers.delete(host);
    void rm(workDir, { recursive: true, force: true, maxRetries: 3 }).catch(() => {});
    worker.onFailure?.("close", exit);
  });
  child.on("error", () => worker.onFailure?.("error"));
  child.stdout.on("error", () => worker.onFailure?.("error"));
  child.stdout.on("data", (chunk: Buffer) => {
    if (worker.closed) return;
    if (worker.state === "idle" || !worker.onLine) { retire(host, worker); return; }
    worker.received += chunk.length;
    worker.buffer = Buffer.concat([worker.buffer, chunk]);
    if (worker.buffer.length > HOST_RUN_STDOUT_CAP) { worker.onFailure?.("error"); retire(host, worker); return; }
    const end = worker.buffer.indexOf(0x0a);
    if (end < 0) return;
    const line = worker.buffer.subarray(0, end);
    const trailing = worker.buffer.subarray(end + 1);
    worker.buffer = Buffer.alloc(0);
    if (trailing.length > 0) { worker.onFailure?.("error"); retire(host, worker); return; }
    worker.onLine(line.length > 0 && line[line.length - 1] === 0x0d ? line.subarray(0, -1) : line);
  });
  return await new Promise(resolveStart => {
    let done = false;
    const finish = (value: WarmWorker | HostRunOutcome | "unsupported") => {
      if (done) return;
      done = true;
      clearTimeout(timer);
      signal?.removeEventListener("abort", onAbort);
      worker.onLine = undefined; worker.onFailure = undefined;
      resolveStart(value);
    };
    const onAbort = () => { retire(host, worker); finish(fail(502, "host_run_bad_output")); };
    const timer = setTimeout(() => { retire(host, worker); finish(fail(504, "host_run_timeout")); },
      Math.max(0, deadline - performance.now()));
    signal?.addEventListener("abort", onAbort, { once: true });
    worker.onLine = line => {
      try {
        const doc: unknown = JSON.parse(new TextDecoder("utf-8", { fatal: true, ignoreBOM: true }).decode(line));
        if (!isRecord(doc) || doc.ready !== true || doc.protocol !== 1 || Object.keys(doc).length !== 2) throw new Error();
        worker.state = "idle";
        finish(worker);
      } catch { retire(host, worker); finish(fail(502, "host_run_bad_output")); }
    };
    worker.onFailure = (kind, exit) => {
      if (kind === "close" && exit === 2 && worker.received === 0) {
        noServerCommands.add(commandKey);
        if (noServerCommands.size > 64) noServerCommands.delete(noServerCommands.values().next().value!);
        finish("unsupported");
      } else finish(fail(kind === "error" ? 503 : 502, kind === "error" ? "host_emulator_unavailable" : "host_run_bad_output"));
    };
    if (signal?.aborted) onAbort();
  });
}

async function warmRequest(host: HostRunTarget, worker: WarmWorker, request: string, deadline: number,
  signal: AbortSignal | undefined): Promise<{ outcome: HostRunOutcome; retry: boolean }> {
  worker.state = "busy";
  worker.received = 0; worker.buffer = Buffer.alloc(0);
  return await new Promise(resolveRun => {
    let done = false;
    const finish = (outcome: HostRunOutcome, retry = false) => {
      if (done) return;
      done = true;
      clearTimeout(timer);
      signal?.removeEventListener("abort", onAbort);
      worker.onLine = undefined; worker.onFailure = undefined;
      resolveRun({ outcome, retry });
    };
    const onAbort = () => { retire(host, worker); finish(fail(502, "host_run_bad_output")); };
    const timer = setTimeout(() => { retire(host, worker); finish(fail(504, "host_run_timeout")); },
      Math.max(0, deadline - performance.now()));
    signal?.addEventListener("abort", onAbort, { once: true });
    worker.onLine = line => {
      const outcome = parseWarmOutput(line);
      if (outcome.status !== 200) { retire(host, worker); finish(outcome); return; }
      const doc = JSON.parse(outcome.body.toString("utf8")) as { ok: boolean; error?: string };
      if (!doc.ok && ["emulator_cap_exceeded", "timeout", "host_error"].includes(doc.error ?? "")) retire(host, worker);
      else if (worker.retireAfterRun) retire(host, worker);
      else worker.state = "idle";
      finish(outcome);
    };
    worker.onFailure = (kind, exit) => {
      const retry = kind === "close" && exit === 0 && worker.received === 0;
      retire(host, worker);
      finish(fail(502, "host_run_bad_output"), retry);
    };
    if (signal?.aborted) { onAbort(); return; }
    worker.child.stdin.write(request, error => {
      if (error && !done) { retire(host, worker); finish(fail(502, "host_run_bad_output"), worker.closed); }
    });
  });
}

async function runWarm(host: HostRunTarget, command: string[], argv: string[], dir: string, argsPath: string,
  seedPath: string | undefined, deadline: number, signal: AbortSignal | undefined): Promise<HostRunOutcome> {
  const key = JSON.stringify(command);
  if (noServerCommands.has(key)) return runEmulator(command, argv, dir, deadline, signal);
  let worker = warmWorkers.get(host);
  if (worker && worker.commandKey !== key) {
    if (worker.state === "idle") retire(host, worker);
    else { worker.retireAfterRun = true; return runEmulator(command, argv, dir, deadline, signal); }
    worker = undefined;
  }
  if (worker && worker.state !== "idle") return runEmulator(command, argv, dir, deadline, signal);
  const reused = !!worker;
  if (!worker) {
    const started = await spawnWarm(host, command, key, deadline, signal);
    if (started === "unsupported") return runEmulator(command, argv, dir, deadline, signal);
    if (!("child" in started)) return started;
    worker = started;
  }
  const request = JSON.stringify({ dir, argsPath, ...(seedPath ? { seedPath } : {}) }) + "\n";
  const first = await warmRequest(host, worker, request, deadline, signal);
  if (reused && first.retry && deadline > performance.now()) {
    const started = await spawnWarm(host, command, key, deadline, signal);
    if (started === "unsupported") return runEmulator(command, argv, dir, deadline, signal);
    if (!("child" in started)) return started;
    return (await warmRequest(host, started, request, deadline, signal)).outcome;
  }
  return first.outcome;
}

type SpawnFailure = "timeout" | "spawn_failed" | "bad_output";

function runEmulator(
  command: string[], argv: string[], dir: string, deadline: number, signal: AbortSignal | undefined,
): Promise<HostRunOutcome> {
  const remaining = deadline - performance.now();
  if (remaining <= 0) return Promise.resolve(fail(504, "host_run_timeout"));
  const env = childEnv(dir);
  const child = spawn(command[0], [...command.slice(1), ...argv], {
    cwd: dir, windowsHide: true, shell: false, stdio: ["ignore", "pipe", "ignore"], env,
  });
  return new Promise(resolveRun => {
    const chunks: Buffer[] = [];
    let size = 0;
    let failure: SpawnFailure | undefined;
    const stop = (code: SpawnFailure) => {
      if (failure) return;
      failure = code;
      child.kill("SIGKILL");
    };
    const onAbort = () => stop("bad_output");
    signal?.addEventListener("abort", onAbort, { once: true });
    if (signal?.aborted) stop("bad_output");
    const timer = setTimeout(() => stop("timeout"), remaining);
    child.stdout.on("data", (chunk: Buffer) => {
      size += chunk.length;
      if (size > HOST_RUN_STDOUT_CAP) stop("bad_output");
      else if (!failure) chunks.push(chunk);
    });
    child.stdout.on("error", () => stop("bad_output"));
    child.on("error", () => { failure ??= "spawn_failed"; });
    child.once("close", (exit, sig) => {
      clearTimeout(timer);
      signal?.removeEventListener("abort", onAbort);
      if (performance.now() >= deadline) failure ??= "timeout";
      if (failure === "timeout") return resolveRun(fail(504, "host_run_timeout"));
      if (failure === "spawn_failed") return resolveRun(fail(503, "host_emulator_unavailable"));
      if (failure || sig) return resolveRun(fail(502, "host_run_bad_output"));
      resolveRun(parseEmulatorOutput(Buffer.concat(chunks), exit));
    });
  });
}

/** Validate, materialize into a fresh temp dir, run the target's emulator once, clean up. */
export async function runHostRun(body: unknown, opts: HostRunOptions = {}): Promise<HostRunOutcome> {
  const parsed = parseHostRunRequest(body);
  if (!parsed.ok) return parsed.outcome;
  const { target: host, files, argsJson, seedJson } = parsed.request;
  const bin = opts.bin ?? process.env[HOST_RUN_BIN_ENV[host]];
  if (!bin || !bin.trim()) return fail(503, "host_emulator_unavailable");
  const start = performance.now();
  const deadline = start + Math.max(0, opts.timeoutMs ?? HOST_RUN_TIMEOUT_MS);
  if (!await acquire(deadline)) return fail(503, "host_emulator_busy");
  try {
    const dir = resolve(await mkdtemp(join(tmpdir(), `${host}-host-run-`)));
    try {
      for (const [path, text] of files) {
        const target = resolve(dir, ...path.split("/"));
        const rel = relative(dir, target);
        // Defense in depth behind validHostRunPath: never write outside the package root.
        if (!rel || rel.startsWith("..") || rel.split(sep).length !== path.split("/").length) {
          return fail(400, "invalid_request");
        }
        await mkdir(dirname(target), { recursive: true });
        await writeFile(target, text, { encoding: "utf8", flag: "wx" });
      }
      const argsPath = join(dir, ARGS_FILE);
      await writeFile(argsPath, argsJson, { encoding: "utf8", flag: "wx" });
      const argv = ["run", dir, argsPath];
      let seedPath: string | undefined;
      if (seedJson !== undefined) {
        seedPath = join(dir, SEED_FILE);
        await writeFile(seedPath, seedJson, { encoding: "utf8", flag: "wx" });
        argv.push("--seed", seedPath);
      }
      argv.push("--emulate");
      const command = opts.command ?? [resolve(bin)];
      // revit-check supports check and run only. Its --server usage error is not a worker handshake.
      return await (host === "revit" || opts.warm === false || process.env.LEAF_HOST_RUN_WARM === "0"
        ? runEmulator(command, argv, dir, deadline, opts.signal)
        : runWarm(host, command, argv, dir, argsPath, seedPath, deadline, opts.signal));
    } finally {
      await rm(dir, { recursive: true, force: true, maxRetries: 3 });
    }
  } catch {
    return fail(503, "host_emulator_unavailable");
  } finally {
    release();
  }
}

/** The original Archicad-only name; server.ts and older callers keep using it. */
export const runArchicadHostRun = runHostRun;

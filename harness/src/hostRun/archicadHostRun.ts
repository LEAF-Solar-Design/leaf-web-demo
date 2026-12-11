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
import { spawn } from "node:child_process";
import { mkdir, mkdtemp, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { dirname, join, relative, resolve, sep } from "node:path";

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

type SpawnFailure = "timeout" | "spawn_failed" | "bad_output";

function runEmulator(
  command: string[], argv: string[], dir: string, deadline: number, signal: AbortSignal | undefined,
): Promise<HostRunOutcome> {
  const remaining = deadline - performance.now();
  if (remaining <= 0) return Promise.resolve(fail(504, "host_run_timeout"));
  const env: NodeJS.ProcessEnv = {
    PATH: process.env.PATH ?? "", HOME: dir,
    DOTNET_CLI_TELEMETRY_OPTOUT: "1", DOTNET_NOLOGO: "1", DOTNET_gcServer: "0",
  };
  // Node otherwise copies its coverage destination from the parent even with
  // an explicit env. An undefined own property suppresses that implicit copy.
  Object.defineProperty(env, "NODE_V8_COVERAGE", { value: undefined });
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
      if (seedJson !== undefined) {
        const seedPath = join(dir, SEED_FILE);
        await writeFile(seedPath, seedJson, { encoding: "utf8", flag: "wx" });
        argv.push("--seed", seedPath);
      }
      argv.push("--emulate");
      return await runEmulator(opts.command ?? [resolve(bin)], argv, dir, deadline, opts.signal);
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

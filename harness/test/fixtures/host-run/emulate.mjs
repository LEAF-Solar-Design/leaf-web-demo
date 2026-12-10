#!/usr/bin/env node
// Fake `archicad-check run <dir> <dir>/_args.json --emulate` for harness/test/hostRun.test.ts.
// Behaviour is keyed on main.csx so each test drives one branch.
import { readdirSync, readFileSync, realpathSync, statSync } from "node:fs";
import { isAbsolute, join } from "node:path";

const args = process.argv.slice(2);
const [mode, dir, argsPath, flag] = args;
if (args.length !== 4 || mode !== "run" || flag !== "--emulate" || !isAbsolute(dir) ||
    realpathSync(dir) !== realpathSync(process.cwd()) || argsPath !== join(dir, "_args.json")) process.exit(2);

function listing(root, prefix = "") {
  const out = {};
  for (const name of readdirSync(join(root, prefix)).sort()) {
    const rel = prefix ? `${prefix}/${name}` : name;
    if (statSync(join(root, rel)).isDirectory()) Object.assign(out, listing(root, rel));
    else out[rel] = readFileSync(join(root, rel), "utf8");
  }
  return out;
}

const manifest = JSON.parse(readFileSync(join(dir, "tool.json"), "utf8"));
const main = readFileSync(join(dir, "main.csx"), "utf8");
const toolArgs = JSON.parse(readFileSync(argsPath, "utf8"));

if (main === "timeout") {
  setTimeout(() => console.log("{}"), 60_000);
} else if (main === "malformed") {
  console.log("{");
} else if (main === "two lines") {
  console.log(JSON.stringify({ ok: true, mode: "emulate" }));
  console.log(JSON.stringify({ ok: true, mode: "emulate" }));
} else if (main === "cap") {
  console.log(JSON.stringify({ ok: false, error: "emulator_cap_exceeded" }));
  process.exitCode = 1;
} else if (main === "success with failing exit") {
  console.log(JSON.stringify({ ok: true, mode: "emulate" }));
  process.exitCode = 3;
} else {
  console.log(JSON.stringify({
    ok: true, mode: "emulate", tool: manifest.name, version: manifest.version, decision: "compiled",
    diagnostics: [], ms: 5, archicad_calls: 1,
    returned: { args: toolArgs, files: listing(dir), env_keys: Object.keys(process.env).sort() },
    elements: [{ guid: "00000000-0000-4000-8000-000000000001", type: "Wall",
      outline: [[0, -0.15], [4, -0.15], [4, 0.15], [0, 0.15]], begin: [0, 0], end: [4, 0],
      thickness: 0.3, height: 0.6, level: 0 }],
    fidelity: [{ code: "emulated_host", message: "Ran against the Studio Archicad emulator, not Archicad." }],
    log: [],
  }));
}

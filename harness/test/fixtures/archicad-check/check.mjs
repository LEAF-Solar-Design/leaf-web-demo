#!/usr/bin/env node
import { readFileSync, realpathSync } from "node:fs";
import { isAbsolute, join } from "node:path";

const args = process.argv.slice(2);
const [mode, dir] = args;
if (args.length !== 2 || mode !== "check" || !isAbsolute(dir) || realpathSync(dir) !== realpathSync(process.cwd())) process.exit(2);

const manifest = JSON.parse(readFileSync(join(dir, "tool.json"), "utf8"));
const main = readFileSync(join(dir, "main.csx"), "utf8");
const lib = readFileSync(join(dir, "lib", "shared.csx"), "utf8");
if (manifest.entry !== "main.csx" || manifest.hosts.archicad_min !== 28 || lib !== "int answer = 42;\n") process.exit(2);

const report = { mode, tool: manifest.name, version: manifest.version };
if (main === "malformed") {
  console.log("{");
} else if (main === "host error") {
  console.log(JSON.stringify({ ...report, ok: false, error: "fixture host error" }));
  process.exitCode = 1;
} else if (main === '#load "lib/shared.csx"\nreturn 1 &lt; 2;\n') {
  const diagnostics = [{ code: "CS1525", file: "main.csx", line: 2, message: "Invalid expression term" },
    { code: "CS0103", file: "shared.csx", line: 1, message: "Unknown name" }];
  console.log(JSON.stringify({ ...report, ok: false, decision: "compile_failed", diagnostics }));
  process.exitCode = 1;
} else if (main === '#load "lib/shared.csx"\nreturn 1 < 2;\n' ||
           main === '#load "lib/shared.csx"\r\nreturn 1 < 2;\r\n') {
  console.log(JSON.stringify({ ...report, ok: true, decision: "compiled", diagnostics: [] }));
} else {
  process.exitCode = 2;
}

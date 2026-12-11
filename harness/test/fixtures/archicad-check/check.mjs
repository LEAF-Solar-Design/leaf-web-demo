#!/usr/bin/env node
import { readFileSync, realpathSync, writeFileSync } from "node:fs";
import { isAbsolute, join } from "node:path";

const args = process.argv.slice(2);
const [mode, dir] = args;
if (args.length !== 2 || mode !== "check" || !isAbsolute(dir) || realpathSync(dir) !== realpathSync(process.cwd())) process.exit(2);

const files = Object.fromEntries(["tool.json", "main.csx", "lib/shared.csx"]
  .map(path => [path, readFileSync(join(dir, path))]));
const manifest = JSON.parse(files["tool.json"].toString("utf8"));
const main = files["main.csx"].toString("utf8");
if (manifest.entry !== "main.csx" || !(manifest.hosts.archicad_min === 28 ||
    (Number.isInteger(manifest.hosts.revit_min) && manifest.hosts.revit_min >= 2025 && manifest.hosts.revit_min <= 2027)) ||
    files["lib/shared.csx"].toString("utf8") !== "int answer = 42;\n") process.exit(2);

const report = { mode, tool: manifest.name, version: manifest.version };
const compiled = { ...report, ok: true, decision: "compiled", diagnostics: [] };
if (main === "malformed") {
  console.log("{");
} else if (main === "host error") {
  console.log(JSON.stringify({ ...report, ok: false, diagnostics: [], error: "fixture host error" }));
  process.exitCode = 1;
} else if (main === "timeout") {
  setTimeout(() => console.log(JSON.stringify(compiled)), 60_000);
} else if (main === "success with failing exit") {
  console.log(JSON.stringify(compiled));
  process.exitCode = 1;
} else if (main === "success with diagnostics") {
  console.log(JSON.stringify({ ...compiled, diagnostics: [{ code: "CS1525", file: "main.csx", line: 2, message: "Invalid expression term" }] }));
} else if (main.startsWith('#load "lib/shared.csx"\nreturn 1 &lt; 2;\n')) {
  const diagnostics = [{ code: "CS1525", file: "main.csx", line: 2, message: "Invalid expression term" },
    { code: "CS0103", file: "shared.csx", line: 1, message: "Unknown name" }];
  const error = main.endsWith("// error") ? { error: "fixture compile error" } : {};
  console.log(JSON.stringify({ ...report, ok: false, decision: "compile_failed", diagnostics, ...error }));
  process.exitCode = main.endsWith("// exit 0") ? 0 : 1;
} else if (main === '#load "lib/shared.csx"\nreturn 1 < 2;\n' ||
           main === '#load "lib/shared.csx"\r\nreturn 1 < 2;\r\n') {
  // The test runs an isolated copy of this executable and reads its witness.
  writeFileSync(new URL("checked-bytes.json", import.meta.url), JSON.stringify(Object.fromEntries(
    Object.entries(files).map(([path, bytes]) => [path, bytes.toString("base64")]),
  )));
  console.log(JSON.stringify(compiled));
} else {
  process.exitCode = 2;
}

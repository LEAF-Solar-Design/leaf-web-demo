import { expect, it, vi } from "vitest";
import { runHostRun } from "../src/hostRun/archicadHostRun.js";

it("runs the single-use Revit checker with the selected drawing even when workers are enabled", async () => {
  // revit-check rejects --server with a JSON usage message and exit code 2.
  const checker = `
    const [verb, dir, args, seedFlag, seed, emulate] = process.argv.slice(1);
    if (verb !== "run") {
      console.log(JSON.stringify({ok: false, error: "usage: check | run"}));
      process.exit(2);
    }
    const read = file => JSON.parse(require("node:fs").readFileSync(file, "utf8"));
    console.log(JSON.stringify({
      ok: seedFlag === "--seed" && emulate === "--emulate",
      mode: "emulate", height: read(args).lowerHeight, ids: read(seed).selectedIds
    }));
  `;
  vi.stubEnv("LEAF_HOST_RUN_WARM", "1");
  try {
    const result = await runHostRun({
      target: "revit", files: { "main.csx": "return 1;", "tool.json": "{}" },
      args: { lowerHeight: 3.8 }, drawing_seed: { selectedIds: ["A"] },
    }, { bin: process.execPath, command: [process.execPath, "-e", checker, "--"] });
    expect(result.status).toBe(200);
    if (result.status === 200) {
      expect(JSON.parse(result.body.toString())).toEqual({ ok: true, mode: "emulate", height: 3.8, ids: ["A"] });
    }
  } finally {
    vi.unstubAllEnvs();
  }
});

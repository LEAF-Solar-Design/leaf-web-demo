import { it, expect } from "vitest";
import { mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { execFileSync } from "node:child_process";
import { selectionProposal } from "../src/agent/archicadRecipes.js";

it.skipIf(!process.env.LEAF_ARCHICAD_COMPILE_BIN)("R05 reconciles selected quantities without returning identifiers or properties", () => {
  const proposal = selectionProposal("Create a quantity schedule of selected elements by type.")!;
  const {main_csx, lib, ...manifest} = proposal;
  expect(lib).toEqual({});
  expect(manifest.capabilities).toEqual(["drawing.read"]);
  const elements = Array.from({length: 103}, (_, i) => ({
    elementId: {guid: "aa123456-7890-4000-8000-" + String(i + 1).padStart(12, "0")},
    type: i % 2 ? "Slab" : "Wall", mark: "private mark", details: {owner: "private name"},
  }));
  const dir = mkdtempSync(join(tmpdir(), "studio-schedule-"));
  try {
    function put(name: string, data: unknown) {
      const path = join(dir, name);
      writeFileSync(path, typeof data === "string" ? data : JSON.stringify(data));
      return path;
    }
    put("main.csx", main_csx);
    put("tool.json", manifest);
    const seed = put("seed.json", {archicad: {version: 1, elements, coveredTypes: ["Slab","Wall"],
      selectedIds: elements.slice(0,101).map(e => e.elementId.guid).reverse()}});
    const result = JSON.parse(execFileSync(process.env.LEAF_ARCHICAD_COMPILE_BIN!,
      ["run", dir, put("args.json", {}), "--seed", seed, "--emulate"],
      {encoding:"utf8", windowsHide:true, timeout:30000}));
    expect(result).toMatchObject({ok:true, decision:"compiled", mode:"emulate", non_read_calls:0});
    expect(result.returned).toEqual({selected:101, reported:101, skipped:0, rows:[
      {row_id:"type:Slab", element_type:"Slab", quantity:50},
      {row_id:"type:Wall", element_type:"Wall", quantity:51},
    ]});
  } finally {
    rmSync(dir, {recursive:true, force:true});
  }
}, 35000);

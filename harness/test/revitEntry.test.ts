import { readFileSync } from "node:fs";
import { expect, it } from "vitest";
import { revitHeightRevision, revitProposal } from "../src/agent/revitRecipes.js";

const prompt = "Build me a Revit plugin that turns a selected footprint into a two-story building with configurable floor heights, exterior walls, windows, floors, a single ground-floor entry door and a roof.";
const source = readFileSync(new URL("../revit-compile/fixtures/footprint-entry/main.csx", import.meta.url), "utf8").replace(/\r\n/g, "\n");

it("uses the verified script only for the fixed entrance request", () => {
  expect(revitProposal(prompt)).toMatchObject({ name: "footprint-entry", main_csx: source });
  for (const other of ["doors", "two entry doors", "a single ground-floor entry door and a porch"]) {
    expect(revitProposal(prompt.replace("a single ground-floor entry door", other))).toBeUndefined();
  }
  expect(revitProposal(prompt.replace(" a single ground-floor entry door and", " and"))?.main_csx).not.toContain("CreateDoors");
});

it("preserves the door and lower default across a named upper-storey revision", () => {
  const { main_csx, lib, ...stock } = revitProposal(prompt + " Set the lower floor to 3.8 m and the upper floor to 3 m.")!;
  expect(main_csx).toBe(source.replace("?? 3.2,", "?? 3.8,"));
  const manifest = { ...stock, entry: "main.csx", review: { status: "unreviewed" }, provenance: { session: "revit-author:test" } };
  const revise = (script: string) => revitHeightRevision({
    target: "revit", toolName: stock.name, description: "Change the upper floor height to 4 m.",
    revision: { packagePath: "revit-tools/" + stock.name, version: stock.version },
    fsTenantRepo: { listDir: () => ["main.csx", "tool.json"], readFile: path => path.endsWith(".csx") ? script : JSON.stringify(manifest) },
  });
  expect(revise(main_csx)).toMatchObject({ version: "1.0.1", main_csx: main_csx.replace("?? 3.0 }", "?? 4.0 }") });
  expect(revise(main_csx.replace("0.9, 2.1", "1.0, 2.1"))).toBeUndefined();
});

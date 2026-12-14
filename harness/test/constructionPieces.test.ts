import { expect, test } from "vitest";
import { constructionGuide, withConstructionPieces } from "../src/agent/constructionPieces.js";

const make = (main_csx: string, write = false) => ({
  name: "project-check", main_csx, lib: { "notes.csx": "// user logic" },
  capabilities: write ? ["drawing.read", "drawing.write"] : ["drawing.read"],
});

test("a free-form request alone cannot choose or replace an entry point", () => {
  expect(constructionGuide("branch", "Draft the ductwork with our fittings")).toContain("Leaf_DraftDucts");
  expect(constructionGuide("archicad", "Schedule glass panels")).toContain("Leaf_PanelFaces");
  expect(constructionGuide("archicad", "Check risers")).toContain("Leaf_RiserReview");
  expect(constructionGuide("revit", "Schedule glass panels")).toBe("");
  const ordinary = make("return 42;");
  expect(withConstructionPieces(ordinary, "branch")).toBe(ordinary);
  const foreign = make('return Leaf_PanelFaces("A");');
  expect(withConstructionPieces(foreign, "branch")).toBe(foreign);
});

test("link one reviewed library while retaining the model's code and unrelated libraries", () => {
  const src = 'return Leaf_PanelFaces("Clear").Count;';
  const p = make(src);
  const linked = withConstructionPieces(p, "archicad");
  expect(linked).toMatchObject({ ...p, main_csx: '#load "lib/leaf-panels.csx"\n' + src });
  expect(withConstructionPieces(linked, "archicad")).toEqual(linked);
  expect(Object.keys(linked.lib as object).sort()).toEqual(["leaf-panels.csx", "notes.csx"]);
});

test.each([
  ["branch", "Leaf_DraftDucts", "leaf-duct.csx"],
  ["archicad", "Leaf_RiserReview", "leaf-risers.csx"],
])("do not grant write access when linking %s functions", (host, name, file) => {
  const src = "return " + name + "();";
  expect(() => withConstructionPieces(make(src), host)).toThrow("drawing.write");
  const p = make(src, true);
  const linked = withConstructionPieces({ ...p, lib: { [file]: "// untrusted" } }, host);
  const body = (linked.lib as Record<string, string>)[file];
  expect(body).toContain("object " + name + "(");
  expect(body).toContain('["review_copy"]');
  expect(body).not.toContain("// untrusted");
  expect(linked.capabilities).toEqual(p.capabilities);
});

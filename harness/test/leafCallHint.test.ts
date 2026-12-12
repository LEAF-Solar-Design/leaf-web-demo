import { afterEach, expect, it, vi } from "vitest";
import { leafCallHint } from "../src/agent/leafCallHint.js";

afterEach(() => vi.unstubAllEnvs());

it.each([
  ["CS1501: No overload for method 'Leaf_Area' takes 2 arguments", "double Leaf_Area(Polyline p)"],
  ["CS1739: The best overload for 'Leaf_Label' does not have a parameter named 'centre'", "bool center = false)"],
  ["CS7036: There is no argument given that corresponds to the required parameter 'p' of 'Leaf_Area(Polyline)'", "double Leaf_Area(Polyline p)"],
  ["CS0411: The type arguments for method 'Script.Leaf_Each<T>(Transaction, BlockTableRecord, string)' cannot be inferred", "List<T> Leaf_Each<T>"],
])("grounds %s in the shipped signature", (error, signature) => {
  vi.stubEnv("LEAF_BRANCH_PIECES", "on");
  const hint = leafCallHint(["main.csx(4,9): " + error]);
  expect(hint).toContain(signature);
  expect(hint.length).toBeLessThan(450);
});

it("keeps unrelated and invented names out of repair feedback and respects the off switch", () => {
  vi.stubEnv("LEAF_BRANCH_PIECES", "on");
  expect(leafCallHint(["CS1501: No overload for method 'Leaf_Area2' takes 1 arguments", "CS0103: 'Leaf_Area'"])).toBe("");
  vi.stubEnv("LEAF_BRANCH_PIECES", "off");
  expect(leafCallHint(["CS1501: No overload for method 'Leaf_Area' takes 2 arguments"])).toBe("");
});

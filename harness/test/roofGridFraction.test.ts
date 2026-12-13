import { expect, it, vi } from "vitest";
import { roofProposal } from "../src/agent/roofGrid.js";
import { withLeafStdProposal } from "../src/vendor/mushy-author/agent/leafStd.js";
import { prepareBranchPackage } from "../src/vendor/mushy-author/registry/branchPackageSchema.js";

it("preserves exact script fallbacks and all representable catalog defaults regardless of which dimension is fractional", () => {
  vi.stubEnv("LEAF_BRANCH_PIECES", "on");
  try {
    for (const [width, height, setback, visible] of [
      [2.5, 3, 0.75, { height: 3 }],
      [2, 3.5, 1, { width: 2, setback: 1 }],
      [4, 2, 0, { width: 4, height: 2, setback: 0 }],
      [1.25, 2.75, 0.5, {}],
    ] as const) {
      const text = "Place " + width + " by " + height + " solar modules inside the single closed axis-aligned rectangular ROOF outline. "
        + "Leave a setback of " + setback + " drawing units on every side. Draw the modules on PV from the lower left in rows. "
        + "Label each module in placement order starting at 1 and report the count.";
      const proposal = roofProposal(text, "roof-label-grid", process.env);
      expect(proposal).toBeDefined();
      const { files } = prepareBranchPackage(withLeafStdProposal(proposal), "test");
      const params = JSON.parse(files["tool.json"]).params;
      expect(params.required).toEqual([]);
      const defaults: Record<string, unknown> = {};
      for (const [key, value] of Object.entries({ width, height, setback })) {
        const property = params.properties[key];
        expect(property.type).toBe("number");
        if ("default" in property) defaults[key] = property.default;
        expect(files["main.csx"]).toContain('Leaf_Num("' + key + '", ' + value + 'd)');
      }
      expect(defaults).toEqual(visible);
    }
  } finally {
    vi.unstubAllEnvs();
  }
});

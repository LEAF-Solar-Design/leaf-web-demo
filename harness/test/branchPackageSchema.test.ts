/**
 * x-leaf-point / x-leaf-ui: the interactive Test tool inputs a cad-tool-package may declare.
 * Twin of interaction_failures in server/branch_tools/package_check.py.
 */
import { describe, expect, it } from "vitest";

import {
  BranchPackageError, interactionDiagnostics, prepareBranchPackage,
} from "../src/vendor/mushy-author/registry/branchPackageSchema.js";

const RECT_PARAMS = {
  type: "object",
  required: ["width", "height", "point"],
  properties: {
    width: { type: "integer", minimum: 1, default: 10 },
    height: { type: "integer", minimum: 1, default: 5 },
    layer: { type: "string", default: "RECTANGLES" },
    point: {
      type: "array", items: { type: "number" }, minItems: 2, maxItems: 3,
      "x-leaf-point": { prompt: "Click rectangle corner" },
    },
  },
  "x-leaf-ui": { action: "Place Rectangle", mode: "toggle", point_param: "point" },
};

function proposal(params: unknown) {
  return {
    name: "rect-placer", version: "1.0.0", description: "Place rectangles where you click.",
    params, returns: { type: "object" }, capabilities: ["drawing.write"],
    hosts: { min_release: 2023, min_host_api: 1 }, timeout_ms: 10000, idempotent: false,
    main_csx: "return null;\n", lib: {},
  };
}

describe("interactive test inputs", () => {
  it("accepts the rectangle placer on both CAD targets", () => {
    expect(interactionDiagnostics(RECT_PARAMS)).toEqual([]);
    const prepared = prepareBranchPackage(proposal(RECT_PARAMS), "s1", new Date("2026-12-10T00:00:00Z"));
    expect(prepared.manifest.params).toEqual(RECT_PARAMS);
    const archicad = { ...proposal(RECT_PARAMS), hosts: { archicad_min: 28 } };
    expect(() => prepareBranchPackage(archicad, "s1", new Date(), "archicad")).not.toThrow();
  });

  it("refuses malformed declarations", () => {
    const bad = (params: Record<string, unknown>) => interactionDiagnostics({ ...RECT_PARAMS, ...params })
      .map(d => d.path);
    const props = RECT_PARAMS.properties;
    expect(bad({ properties: { ...props, point: { type: "string", "x-leaf-point": { prompt: "p" } } } }))
      .toContain("params.properties.point.x-leaf-point");
    expect(bad({ properties: { ...props, point: { type: "array", "x-leaf-point": { prompt: "" } } } }))
      .toContain("params.properties.point.x-leaf-point");
    expect(bad({ properties: { ...props, point: { type: "array", "x-leaf-point": { prompt: "p", snap: 1 } } } }))
      .toContain("params.properties.point.x-leaf-point");
    expect(bad({ "x-leaf-ui": { action: "Go", mode: "always", point_param: "point" } })).toEqual(["params.x-leaf-ui"]);
    expect(bad({ "x-leaf-ui": { action: "Go", mode: "toggle", point_param: "width" } })).toEqual(["params.x-leaf-ui"]);
    expect(bad({ "x-leaf-ui": { action: "Go", mode: "toggle" } })).toEqual(["params.x-leaf-ui"]);
    expect(bad({ "x-leaf-ui": { action: "a".repeat(61), mode: "once" } })).toEqual(["params.x-leaf-ui"]);
    expect(bad({ "x-leaf-ui": "toggle" })).toEqual(["params.x-leaf-ui"]);
    expect(() => prepareBranchPackage(proposal({ ...RECT_PARAMS, "x-leaf-ui": { mode: "toggle" } }), "s1"))
      .toThrow(BranchPackageError);
  });

  it("leaves params without the keywords untouched", () => {
    expect(interactionDiagnostics({ type: "object", properties: { width: { type: "integer" } } })).toEqual([]);
    expect(interactionDiagnostics(undefined)).toEqual([]);
  });
});

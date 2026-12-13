import { expect, it } from "vitest";
import { scorePackage } from "../scripts/piecesScore.js";
import fixtures from "../scripts/piecesAb.fixtures.json";

const grid = fixtures.requests.find(f => f.id === "P01")!;
function render({ rows, cols, width, height, gap }: Record<string, number>) {
  const elements = [];
  for (let i = 0; i < rows * cols; i++) {
    const x = (i % cols) * (width + gap), y = Math.floor(i / cols) * (height + gap);
    elements.push({ type: "Polyline", closed: true, layer: "PV-MODULES",
      points: [[x,y], [x+width,y], [x+width,y+height], [x,y+height]] },
    { type: "DBText", layer: "PV-LABELS", text: "M" + String(i+1).padStart(2,"0"),
      attachment: "MiddleCenter", position: [x+width/2,y+height/2] });
  }
  return { mode: "emulate", ok: true, returned: rows * cols, elements,
    delta: { created: elements.map((_,i) => String(i)), updated: [], erased: [] } };
}

it("scores both sets of inputs against the same generated tool", async () => {
  const row = {};
  await scorePackage(row, grid, {}, async args => render(args));
  expect(row).toMatchObject({ first_run_ok: true, semantic_ok: true, assertions_passed: 42, assertions_total: 42 });
});

it.each(["rows","cols","width","height","gap"])("detects a hard-coded %s", async key => {
  const row = {};
  await scorePackage(row, grid, {}, async args => render({ ...args, [key]: Reflect.get(grid.args, key) }));
  expect(row).toMatchObject({ first_run_ok: true, semantic_ok: false,
    failures: expect.arrayContaining([expect.stringMatching(/^replay 1:/)]) });
});

it("cannot report success if the second emulator invocation fails", async () => {
  const row = {};
  await expect(scorePackage(row, grid, {}, async args => {
    if (args !== grid.args) throw Error("offline");
    return render(args);
  })).rejects.toThrow("offline");
  expect(row).toMatchObject({ first_run_ok: true, semantic_ok: null });
});

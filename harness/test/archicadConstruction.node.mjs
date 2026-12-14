// Set LEAF_ARCHICAD_COMPILE_BIN to archicad-check, then from harness run
// node --experimental-strip-types --test test/archicadConstruction.node.mjs
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import test from "node:test";
import { constructionProposal, CLASH_REQUEST, GLASS_REQUEST, SLEEVE_REQUEST } from "../src/agent/archicadConstruction.ts";

const guid = i => "aa123456-7890-4000-8000-" + String(i).padStart(12, "0");
const row = (i, type, fields) => ({ elementId: { guid: guid(i) }, type, details: {}, ...fields });
const bounds = x => ({ xMin: x - 0.05, xMax: x + 0.05, yMin: 1.95, yMax: 2.05, zMin: 0, zMax: 1 });
const opening = (i, x) => row(i, "Opening", { mark: "S-" + i, floorIndex: 0, bounds3D: bounds(x) });
const pipe = (i, x) => row(i, "Object", { mark: "P-" + i, floorIndex: 0, bounds3D: bounds(x) });

function execute(request, selection, args = {}, others = [], ok = true) {
  const { main_csx, lib, ...manifest } = constructionProposal(request);
  assert.deepEqual(lib, {});
  const elements = [...selection, ...others];
  const seed = { archicad: { version: 1, elements, selectedIds: selection.map(e => e.elementId.guid).reverse(),
    coveredTypes: [...new Set(["PolyLine", ...elements.map(e => e.type)])] } };
  const dir = mkdtempSync(join(tmpdir(), "studio-construction-"));
  try {
    const put = (file, value) => {
      const path = join(dir, file);
      writeFileSync(path, typeof value === "string" ? value : JSON.stringify(value));
      return path;
    };
    put("main.csx", main_csx);
    put("tool.json", manifest);
    const run = spawnSync(process.env.LEAF_ARCHICAD_COMPILE_BIN ?? "archicad-check",
      ["run", dir, put("args.json", args), "--seed", put("seed.json", seed), "--emulate"],
      { encoding: "utf8", timeout: 30000, windowsHide: true });
    assert.ifError(run.error);
    assert.equal(run.status, ok ? 0 : 1, run.stdout + run.stderr);
    const doc = JSON.parse(run.stdout);
    assert.equal(doc.ok, ok);
    assert.equal(doc.decision, "compiled");
    assert.deepEqual(doc.diagnostics, []);
    assert.equal(doc.mode, "emulate");
    return doc;
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
}

test("only the complete requests use these packages", () => {
  for (const prompt of [CLASH_REQUEST, GLASS_REQUEST, SLEEVE_REQUEST]) {
    const first = constructionProposal(prompt);
    const named = constructionProposal(prompt, "project-check");
    assert.equal(named.name, "project-check");
    assert.equal(first.main_csx, named.main_csx);
    assert.equal(constructionProposal("Do not " + prompt), undefined);
    assert.equal(constructionProposal(prompt + " Also move them."), undefined);
  }
  assert.deepEqual(constructionProposal(GLASS_REQUEST).capabilities, ["drawing.read"]);
  assert.equal(constructionProposal(SLEEVE_REQUEST).params.properties.draw_on_review_copy.default, false);
});


test("selection clashes exclude touches, reconcile skips and never edit or return marks", () => {
  const rows = [opening(1, 0), pipe(2, 0), pipe(3, 0.1), row(4, "Wall", {}),
    row(5, "Wall", { bounds3D: { ...bounds(0), zMin: 1, zMax: 2 } })];
  const doc = execute(CLASH_REQUEST, rows, {}, [pipe(7, 0)]);
  assert.equal(doc.non_read_calls, 0);
  assert.equal(doc.returned.total, 1);
  assert.equal(doc.returned.skipped, 1);
  assert.equal(doc.returned.inspected, 4);
  assert.deepEqual(doc.returned.pairs, [{ first_id: guid(1), second_id: guid(2) }]);
  assert.equal(JSON.stringify(doc.returned).includes("S-1"), false);
});

test("dense selection pages stay distinct and stable across batches", () => {
  const rows = Array.from({ length: 101 }, (_,i) => pipe(i+1, 0));
  const first = execute(CLASH_REQUEST, rows).returned;
  const next = execute(CLASH_REQUEST, rows.reverse(), { offset: 100 }).returned;
  assert.equal(first.total, 5050);
  assert.equal(next.total, 5050);
  assert.equal(first.more, true);
  assert.equal(new Set([...first.pairs,...next.pairs].map(p => JSON.stringify(p))).size, 200);
});

test("panel groups span batches, preserve IDs across revisions and exclude unselected controls", () => {
  const selected = Array.from({ length: 144 }, (_, i) => row(i + 1, "CurtainWallPanel", {
    mark: i < 96 ? "GL-04" : "SP-02", properties: { width: 1.5, height: 3.6 }, bounds3D: bounds(i),
  }));
  selected[1].properties.width = 1.5000000000000002;
  const west = row(145, "CurtainWallPanel", { mark: "West", properties: { width: 1.5, height: 3.6 } });
  const issued = execute(GLASS_REQUEST, selected, {}, [west]);
  assert.equal(issued.archicad_calls, 3);
  assert.equal(issued.non_read_calls, 0);
  assert.deepEqual(issued.returned.rows.map(r => [r.mark, r.quantity, r.width_mm, r.height_mm]),
    [["GL-04", 96, 1500, 3600], ["SP-02", 48, 1500, 3600]]);
  selected[67].mark = "SP-02";
  const revised = execute(GLASS_REQUEST, selected, {}, [west]);
  assert.equal(revised.non_read_calls, 0);
  assert.equal(revised.returned.reported, 144);
  assert.deepEqual(revised.returned.rows.map(r => r.quantity), [95, 49]);
  const before = issued.returned.rows[1].panel_ids;
  assert.deepEqual(revised.returned.rows[1].panel_ids.filter(id => !before.includes(id)), [guid(68)]);
});

test("custom fields distinguish sizes and surface a missing mark or missing face dimensions", () => {
  const panel = (i, properties) => row(i, "CurtainWallPanel", { properties, bounds3D: bounds(i) });
  const result = execute(GLASS_REQUEST, [
    panel(1, { Code: "A", W: 1200, H: 3000 }), panel(2, { Code: "A", W: 1300, H: 3000 }),
    panel(3, { W: 1200, H: 3000 }), panel(4, { Code: "B" }), row(5, "CurtainWallFrame"),
  ], { width_property: "W", height_property: "H", dimension_unit: "mm", mark_property: "Code" });
  assert.deepEqual(result.returned.rows.map(r => r.width_mm), [1200, 1300]);
  assert.deepEqual(result.returned.issues.map(r => r.id), [guid(3), guid(4), guid(5)]);
  assert.equal(result.returned.status, "partial");
});

test("default sleeve comparison uses bounds directly and reports only offsets strictly above tolerance", () => {
  const result = execute(SLEEVE_REQUEST, [opening(17, 0.84), pipe(14, 1.29), opening(18, 3), pipe(15, 3.025)]);
  assert.equal(result.non_read_calls, 0);
  assert.equal(result.returned.preview, true);
  assert.deepEqual(result.returned.rows.map(r => [r.sleeve_id, r.riser_id, r.offset_mm, r.flagged]),
    [[guid(17), guid(14), 450, true], [guid(18), guid(15), 25, false]]);
  assert.equal(result.returned.flagged, 1);
  const preview = result.returned.rows[0].preview_cloud_mm;
  assert.equal(preview.length, 85);
  assert.deepEqual(preview[0], preview.at(-1));
  assert.deepEqual(result.returned.rows[1].preview_cloud_mm, []);
});

test("ambiguous, missing, other-story, other-frame and disjoint elevation inputs never become pairs", () => {
  const result = execute(SLEEVE_REQUEST, [
    opening(1, 0), opening(2, 0.1), pipe(3, 0.25),
    opening(4, 3), { ...pipe(5, 3), floorIndex: 1 },
    opening(6, 6), { ...pipe(7, 6), properties: { coordinateFrame: "elsewhere" } },
    opening(8, 9), { ...pipe(9, 9), bounds3D: { ...bounds(9), zMin: 2, zMax: 3 } },
    { ...pipe(10, 12), bounds3D: undefined }, { ...pipe(11, 15), mark: "Desk" },
    opening(12, 18), pipe(13, 18.1), pipe(14, 18.2),
  ], { draw_on_review_copy: true, review_floor: 0 });
  assert.equal(result.returned.matched, 0);
  assert.equal(result.returned.skipped, 14);
  assert.equal(result.returned.issues.filter(r => r.reason.includes("Ambiguous")).length, 6);
  assert.equal(result.non_read_calls, 0);
  assert.equal(execute(SLEEVE_REQUEST, [opening(1, 0)]).returned.status, "missing_risers");
  assert.equal(execute(SLEEVE_REQUEST, []).returned.status, "empty_selection");
});

test("drawing requires a confirmed story and creates one closed review cloud without duplicates", () => {
  const selected = [opening(17, 0.84), pipe(14, 1.29)];
  const args = { draw_on_review_copy: true, review_floor: 0 };
  const refused = execute(SLEEVE_REQUEST, selected, { ...args, review_floor: 1 }, [], false);
  assert.match(refused.error, /active review copy story/);
  assert.equal(refused.non_read_calls, 0);
  const drawn = execute(SLEEVE_REQUEST, selected, args);
  assert.equal(drawn.non_read_calls, 1);
  assert.equal(drawn.elements.length, 1);
  const [cloud] = drawn.elements;
  assert.equal(cloud.closed, true);
  assert.deepEqual(cloud.points[0], cloud.points.at(-1));
  const preview = execute(SLEEVE_REQUEST, selected).returned.rows[0].preview_cloud_mm;
  assert.deepEqual(cloud.points.map(pt => pt.map(c => Math.round(c * 1e6) / 1000)), preview);
  assert.equal(drawn.returned.rows[0].cloud_id, cloud.guid);
  const prior = row(20, "PolyLine", { floorIndex: 0, details: { coordinates: cloud.points.map(([x, y]) => ({ x, y })) } });
  const repeat = execute(SLEEVE_REQUEST, selected, args, [prior]);
  assert.equal(repeat.non_read_calls, 0);
  assert.equal(repeat.returned.rows[0].cloud_id, guid(20));
});

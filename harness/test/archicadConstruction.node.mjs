// Set LEAF_ARCHICAD_COMPILE_BIN to archicad-check, then from harness run
// node --experimental-strip-types --test test/archicadConstruction.node.mjs
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import test from "node:test";
import { constructionProposal, CLASH_REQUEST, GLASS_REQUEST, SLEEVE_REQUEST, PANEL_PIECE, RISER_PIECE } from "../src/agent/archicadConstruction.ts";

const guid = i => "aa123456-7890-4000-8000-" + String(i).padStart(12, "0");
const row = (i, type, fields) => ({ elementId: { guid: guid(i) }, type, details: {}, ...fields });
const bounds = x => ({ xMin: x - 0.05, xMax: x + 0.05, yMin: 1.95, yMax: 2.05, zMin: 0, zMax: 1 });
const opening = (i, x) => row(i, "Opening", { mark: "S-" + i, floorIndex: 0, bounds3D: bounds(x) });
const pipe = (i, x) => row(i, "Object", { mark: "P-" + i, floorIndex: 0, bounds3D: bounds(x) });

function execute(request, selection, args = {}, others = [], ok = true) {
  const { main_csx, lib, ...manifest } = typeof request === "string" ? constructionProposal(request) : request;
  if (typeof request === "string") assert.deepEqual(lib, {});
  const elements = [...selection, ...others];
  const seed = { archicad: { version: 1, elements, selectedIds: selection.map(e => e.elementId.guid).reverse(),
    coveredTypes: [...new Set(["PolyLine", ...(request?.name === "slab-array" ? ["Slab"] : []), ...(request?.name === "wall-run" ? ["Wall"] : []), ...elements.map(e => e.type)])] } };
  const dir = mkdtempSync(join(tmpdir(), "studio-construction-"));
  try {
    const put = (file, value) => {
      const path = join(dir, file);
      writeFileSync(path, typeof value === "string" ? value : JSON.stringify(value));
      return path;
    };
    put("main.csx", main_csx);
    if (Object.keys(lib).length) {
      mkdirSync(join(dir, "lib"));
      for (const [file, source] of Object.entries(lib)) put(join("lib", file), source);
    }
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

function withPiece(request, source, call, properties = {}) {
  return {
    ...constructionProposal(request, "selection-probe"),
    params: { type: "object", properties, additionalProperties: false },
    returns: { type: "object" },
    lib: { "review.csx": source },
    main_csx: '#load "lib/review.csx"\n' + call,
  };
}

test("a custom panel report can measure rotated visible glass and retain missing marks", () => {
  const tool = withPiece(GLASS_REQUEST, PANEL_PIECE, `
    var items = Leaf_PanelFaces("Glass").Select(f => new { f.guid, f.mark, f.width_mm, f.height_mm });
    return new { rows = items.ToArray() };`);
  const ring = [{ x: 0, y: 0, z: 1 }, { x: 0, y: 0, z: 3 },
    { x: 3, y: 4, z: 3 }, { x: 3, y: 4, z: 1 }];
  const panel = (i, patch, mark) => row(i, "CurtainWallPanel", { mark, details: {
    className: "Glass", isHidden: false, polygonCoordinates: ring, ...patch,
  } });
  const result = execute(tool, [
    panel(1, {}, "G-42"), panel(2, { isHidden: true }), panel(3, { className: "Blind" }),
    panel(4, { polygonCoordinates: [...ring, {}] }), panel(5, {}), panel(6, { isHidden: undefined }),
    panel(7, { polygonCoordinates: [ring[0], ring[2], ring[0]] }),
  ]);
  assert.equal(result.non_read_calls, 0);
  assert.deepEqual(result.returned.rows, [
    { guid: guid(1), mark: "G-42", width_mm: 5000, height_mm: 2000 },
    { guid: guid(5), mark: "", width_mm: 5000, height_mm: 2000 },
  ]);
});

test("the riser helper checks exact numbers and user opt-in even when the caller requests a write", () => {
  const tool = withPiece(SLEEVE_REQUEST, RISER_PIECE, "return Leaf_RiserReview(2, 0, true);",
    { review_copy: { type: "boolean" } });
  const selected = [opening(1, 1), { ...pipe(2, 1.04), mark: "P-1" }, pipe(3, 1.02)];
  const result = execute(tool, [...selected,
    { ...opening(4, 2), mark: "S-A" }, { ...pipe(5, 2.08), mark: "P-A" },
    { ...opening(6, 3), mark: "S-" }, { ...pipe(7, 3.08), mark: "P-" },
    opening(8, 4), { ...pipe(9, 4.04), mark: "P-8", floorIndex: 1 },
  ]);
  assert.equal(result.non_read_calls, 0);
  assert.equal(result.returned.matched, 1);
  assert.equal(result.returned.rows[0].offset_mm, 40);
  assert.equal(result.returned.preview, true);
  const drawn = execute(tool, selected.slice(0, 2), { review_copy: true });
  assert.equal(drawn.returned.created, 1);
  assert.equal(drawn.elements[0].closed, true);
  const prior = row(10, "PolyLine", { floorIndex: 0,
    details: { coordinates: drawn.elements[0].points.map(([x, y]) => ({ x, y })) } });
  const repeat = execute(tool, selected.slice(0, 2), { review_copy: true }, [prior]);
  assert.equal(repeat.non_read_calls, 0);
  assert.equal(repeat.returned.rows[0].cloud_id, guid(10));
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
import { slabProposal } from "../src/agent/archicadSlabs.ts";
const brief = "Build an editable Archicad slab array tool using Studio R02 v1. All dimensions are in metres. Boundary from (0,0) to (12,8). Start each slab at its lower left, beginning at (1,1). Size 2 by 1, pitch X 3, pitch Y 2, thickness 0.2, level 0. Keep full footprints inside the boundary. Enumerate rows then columns in increasing Y then X. Skip positive-area overlap with opening [left,bottom,right,top] [4.5,3.25,5.5,3.75]. Edge contact is allowed. Check the defaults against 15 slabs, 1 skipped and 30 square metres before writing. Use Leaf.Archicad.Pt and CreateSlabs(outlines, level, thickness) with closed outlines. Preview first. Require approval before changes.";
test("R02 verifies the full brief and binds approval to the preview dimensions", () => {
  for (const bad of [brief+" Also draw walls.", brief.replace("15 slabs","16 slabs"), brief.replace("30 square","31 square"), brief.replace("pitch X 3","pitch X 0")])
    assert.equal(slabProposal(bad), undefined);
  const pkg = slabProposal(brief);
  const preview = execute(pkg, []);
  assert.equal(preview.non_read_calls, 0);
  const plan = preview.returned.plan;
  assert.deepEqual(preview.returned, { slabs:15, skipped:1, area_m2:30, volume_m3:6, created:0, plan });
  const draw = { draw_on_review_copy:true, approved_plan:plan };
  assert.equal(execute(pkg, [], {pitchX_mm:4000}).returned.slabs, 11);
  assert.equal(execute(pkg, [], {...draw,pitchX_mm:4000}, [], false).non_read_calls, 0);
  assert.equal(execute(pkg, [], draw, [row(1,"Slab",{})], false).non_read_calls, 0);
  assert.equal(execute(pkg, [], draw).returned.created, 15);
});

import { wallProposal } from "../src/agent/archicadWalls.ts";
const wallText = "Build an editable Archicad wall run using Studio R04 v1. All dimensions are in metres. Open path. Leave the ends separate. Ordered XY points [[0,0],[3,0],[3,4],[0,4]]. Height 3, thickness 0.2. Preview 3 straight walls. Require explicit approval before calling CreateWalls on a review copy.";
test("R04 validates path topology and the full request", () => {
  for (const bad of [wallText+" Also add windows.",wallText.replace("3 straight","4 straight"),
      wallText.replace("[3,0],[3,4]", "[3,4],[3,0]"),wallText.replace("[3,4]", "[1,0]"),
      wallText.replace("0.2.", "0."),wallText.replace("[3,4]","[3,4.0001]")])
    assert.equal(wallProposal(bad), undefined);
});
test("R04 binds review to the exact path and metric edits", () => {
  const pkg = wallProposal(wallText);
  const preview = execute(pkg, []);
  assert.equal(preview.non_read_calls, 0);
  const plan = preview.returned.plan;
  assert.deepEqual(preview.returned, {walls:3,length_m:10,created:0,plan});
  const draw = {draw_on_review_copy:true,approved_plan:plan};
  assert.equal(execute(pkg, [], draw).returned.created, 3);
  const mirror = wallProposal(wallText.replaceAll("[3,", "[-3,"));
  assert.equal(execute(mirror, [], draw, [], false).non_read_calls,0);
  assert.equal(execute(pkg, [], {...draw,height_mm:3200}, [], false).non_read_calls,0);
  assert.equal(execute(pkg, [], draw, [row(1,"Wall",{})], false).non_read_calls,0);
  const closed = wallProposal(wallText.replace("Open path. Leave the ends separate.",
    "Closed outline. Join the last point to the first.").replace("3 straight","4 straight"));
  const edited = execute(closed, [], {thickness_mm:250}).returned;
  assert.equal(edited.length_m,14);
  assert.equal(execute(closed, [], {...draw,thickness_mm:250,approved_plan:edited.plan}).returned.created,4);
});

import { solarProposal } from "../src/agent/archicadSolar.ts";
const solarText = "Build an editable Archicad solar panel layout tool using Studio R06 v1. Metres, origin at lower left. Site 8 by 6, all edge setbacks 1. Panel footprint 1 by 2, clear gaps X 0 and Y 0, 425 W DC each. Start at the inset lower left. Fill rows in increasing Y, then columns in increasing X. Keep full panels inside the inset. Skip positive-area overlap with any [left,bottom,right,top] exclusion [[2,0,3,6],[2,1,4,3],[3.1,1.1,3.2,1.2]]. Allow edge contact. Check 9 panels, 3 skipped, 3.825 kW DC. Preview only. Do not change the drawing.";
test("R06 accepts only reconciled preview requests", () => {
  for (const bad of [solarText+" Create walls.",solarText.replace("9 panels","10 panels"),
      solarText.replace("3.825","3.8"),solarText.replace("3 skipped","4 skipped"),
      solarText.replace("[2,0,3,6]","[2,0,3,7]"),solarText.replace("1 by 2","0 by 2")])
    assert.equal(solarProposal(bad),undefined);
});
test("R06 returns footprints and recomputes edited capacity without host access", () => {
  const pkg=solarProposal(solarText);
  assert.deepEqual(pkg.capabilities,[]);
  const preview=execute(pkg,[]);
  assert.equal(preview.archicad_calls,0);
  assert.equal(preview.returned.panels,9);
  assert.equal(preview.returned.skipped,3);
  assert.equal(preview.returned.capacity_kw_dc,3.825);
  assert.deepEqual(preview.returned.boxes_m[1],[4,1,5,3]);
  const edit=execute(pkg,[],{watts:500,gap_x_mm:1000});
  assert.equal(edit.archicad_calls,0);
  assert.equal(edit.returned.panels,5);
  assert.equal(edit.returned.capacity_kw_dc,2.5);
  assert.equal(execute(pkg,[],{panel_width_mm:1,panel_depth_mm:1},[],false).non_read_calls,0);
});

const natural = "Build an Archicad plugin to preview a solar panel layout on a 20 m by 12 m site with 1 m setbacks, 1 m by 2 m panels rated at 450 W, 50 mm column gaps and 500 mm row gaps.";
test("R06 complete metric descriptions preserve every input and stay preview-only", () => {
  const pkg=solarProposal(natural);
  assert.deepEqual(pkg.capabilities,[]);
  const run=execute(pkg,[]);
  assert.equal(run.archicad_calls,0);
  assert.equal(run.returned.panels,68);
  assert.equal(run.returned.capacity_kw_dc,30.6);
  assert.deepEqual(run.returned.boxes_m.at(-1),[17.8,8.5,18.8,10.5]);
  const mixed="Create a tool to preview a PV array for a 2000cm x 12m site using 50cm row gaps, 5cm column gaps, 1m x 2000mm panels at 450 watts each, and a 100cm edge setback.";
  assert.deepEqual(solarProposal(mixed),pkg);
  const aisle=solarProposal(natural.slice(0,-1)+", and a 2m wide full-depth aisle starting at X=9m.");
  const result=execute(aisle,[]).returned;
  assert.equal(result.panels,56);
  assert.ok(result.boxes_m.every(([l,,r])=>r<=9||l>=11));
});
test("R06 leaves missing, ambiguous, unsafe and additional instructions to the model",()=>{
  for(const bad of [natural+" Draw everything.",natural.replace("preview","install"),
    natural.replace("20 m","20"),natural.replace("1 m setbacks, ",""),natural.replace("50 mm","0.1 mm"),
    natural.replace("50 mm","50 ft"),natural.replace("50 mm","0.0001m"),natural.replace("1 m setbacks","2 m setbacks, 1 m setbacks"),
    natural.replace("500 mm row gaps","500 mm column gaps"),natural.replace("450 W","450 kW"),
    natural.replace("1 m setbacks","1 m setbacks, a 2m full-depth aisle starting at x=19m")])
    assert.equal(solarProposal(bad),undefined,bad);
});

import { routeProposal } from "../src/agent/archicadRoute.ts";

const route = "Build an Archicad plugin to measure a route through [[-1,2],[3,2],[3,5]] in metres with markers every 1.5 m and count 3 m stock lengths per segment.";
test("G08 measures through a bend and counts unshared cuts",()=>{
  const pkg=routeProposal(route);
  assert.deepEqual(pkg.capabilities,[]);
  const run=execute(pkg,[]);
  assert.equal(run.archicad_calls,0);
  assert.deepEqual(run.returned,{length_m:7,segment_count:2,stock_lengths:3,
    stations_m:[[-1,2],[.5,2],[2,2],[3,2.5],[3,4],[3,5]]});
  const edit=execute(pkg,[],{step_mm:4000,stock_mm:2000});
  assert.equal(edit.returned.stock_lengths,4);
  assert.deepEqual(edit.returned.stations_m,[[-1,2],[3,2],[3,5]]);
  assert.equal(execute(pkg,[],{step_mm:1},[],false).archicad_calls,0);
});
test("G08 closes the loop once and skips ambiguous requests",()=>{
  const text="Create a read-only Archicad tool for a route along [[0,0],[3,0],[3,4],[0,0]] in meters, stations every 3000 mm.";
  const result=execute(routeProposal(text),[]);
  assert.equal(result.returned.length_m,12);
  assert.equal(result.returned.stations_m.length,4);
  assert.equal(result.returned.stock_lengths,undefined);
  for(const bad of [text+" Draw it.",text.replace("mm","ft"),text.replace("3000","0.2"),
    text.replace("3000","1"),text.replace("[3,4]","[3,0]"),text.replace("[3,0]","[3,0,1]"),
    text.replace("[0,0]","[0,0.0001]"),text.replace("[0,0]","[10001,0]")])
    assert.equal(routeProposal(bad),undefined,bad);
});

import { gridProposal } from "../src/agent/archicadGrid.ts";
const gridText="Build an Archicad plugin to preview a 7 m by 5 m grid with 2 m by 1 m tiles, 0.5 m margins, 0 mm gaps, stagger alternate rows by 1 m, exclude [[0.5,0.5,1,1],[0.6,0.6,1,1]], add 10% spare.";
test("G04 counts overlapping exclusions once, shifts rows and rounds spare up",()=>{
  const pkg=gridProposal(gridText);
  const run=execute(pkg,[]);
  assert.equal(run.archicad_calls,0);
  assert.deepEqual(run.returned,{pieces:9,skipped:1,area_m2:18,order_quantity:10,boxes_m:[
    [2.5,.5,4.5,1.5],[4.5,.5,6.5,1.5],
    [1.5,1.5,3.5,2.5],[3.5,1.5,5.5,2.5],
    [.5,2.5,2.5,3.5],[2.5,2.5,4.5,3.5],[4.5,2.5,6.5,3.5],
    [1.5,3.5,3.5,4.5],[3.5,3.5,5.5,4.5],
  ]});
  const edit=execute(pkg,[],{gap_mm:500,shift_mm:0,spare_percent:0});
  assert.equal(edit.returned.order_quantity,5);
  for(const bad of [{shift_mm:2000},{margin_mm:3000},{width_mm:1,depth_mm:1,shift_mm:0},{gap_mm:-1}])
    assert.equal(execute(pkg,[],bad,[],false).archicad_calls,0);
});
test("G04 permits edge contact and rejects extra instructions and invalid geometry",()=>{
  const simple="Create an Archicad tool to preview a 3 m by 1 m grid with 1 m by 1 m tiles, 0 m margins, 0 mm gaps";
  const run=execute(gridProposal(simple+", exclude [[1,0,2,1]]"),[]);
  assert.deepEqual(run.returned.boxes_m,[[0,0,1,1],[2,0,3,1]]);
  for(const bad of [simple+". Draw it.",simple+", exclude [[0,0,4,1]]",simple+", add 101% spare",
    simple.replace("3 m","3000 m"),simple.replace("0 mm","0.1 mm"),simple+", stagger alternate rows by 1 m"])
    assert.equal(gridProposal(bad),undefined,bad);
});
import {angledProposal} from "../src/agent/archicadAngledSolar.ts";
const angledText="Build an editable Archicad solar preview. Fixed even-odd inset rings in mm [[[1000,1000],[19000,1000],[19000,11000],[1000,11000]],[[4000,3000],[4000,7000],[9000,7000],[9000,3000]]]. Panel width, depth, column gap, row gap in mm, watts and counterclockwise millidegrees [1000,2000,50,500,450,37000]. Fit whole panels from the rotated lower left. Read only.";
test("G07 fits complete angled panels, respects holes and recomputes after edits",()=>{
  const pkg=angledProposal(angledText);
  assert.deepEqual(pkg.capabilities,[]);
  const preview=execute(pkg,[]);
  assert.equal(preview.archicad_calls,0);
  assert.equal(preview.returned.panels,33);
  assert.equal(preview.returned.capacity_kw_dc,14.85);
  assert.equal(preview.returned.area_m2,66);
  const edited=execute(pkg,[],{angle_mdeg:0,watts:500});
  assert.equal(edited.returned.panels,56);
  assert.equal(edited.returned.capacity_kw_dc,28);
  assert.equal(execute(pkg,[],{panel_width_mm:1,gap_x_mm:0},[],false).non_read_calls,0);
  for(const bad of [angledText+" Draw them.",angledText.replace("450","-450"),
    angledText.replace("4000,3000","0,3000"),angledText.replace("37000","37000.5")])
    assert.equal(angledProposal(bad),undefined);
});

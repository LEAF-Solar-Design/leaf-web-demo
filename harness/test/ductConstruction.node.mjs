// Set LEAF_BRANCH_EMULATE_BIN to branch-emulate, then from harness run
// node --experimental-strip-types --test test/ductConstruction.node.mjs
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import test from "node:test";
import { ductProposal, ductUpgradeProposal, DUCT_REQUEST, DUCT_UPGRADE_REQUEST } from "../src/agent/ductConstruction.ts";

const review = { width_mm: 400, review_copy: true };
const centerline = points => ({ layer: "A-CL", closed: false, points });
const drawing = () => ({
  layers: [{ name: "A-CL" }, { name: "WALL" }],
  polylines: [
    centerline([[0,5], [4,5], [9,5], [14,5], [18,5], [18,2]]),
    centerline([[4,5], [4,8], [2,8]]),
    centerline([[9,5], [9,2], [11,2]]),
    centerline([[14,5], [14,8], [16,8]]),
    { layer: "WALL", closed: true, points: [[-2,-1], [23,-1], [23,11], [-2,11], [-2,-1]] },
  ],
});

function execute(seed, args, ok = true) {
  const { main_csx, lib, ...manifest } = ductProposal(DUCT_REQUEST);
  assert.deepEqual(lib, {});
  const dir = mkdtempSync(join(tmpdir(), "studio-duct-"));
  try {
    const put = (file, value) => {
      const path = join(dir, file);
      writeFileSync(path, typeof value === "string" ? value : JSON.stringify(value));
      return path;
    };
    // The package validator permits only tool files. Keep drawing and arguments outside it.
    const tool = mkdtempSync(join(dir, "tool-"));
    writeFileSync(join(tool, "main.csx"), main_csx);
    writeFileSync(join(tool, "tool.json"), JSON.stringify({
      ...manifest, entry: "main.csx",
      provenance: { author: "human", session: "leaf-construction-reference",
        created: "2026-12-13T00:00:00Z", modified: "2026-12-13T20:32:00Z" },
      review: { status: "unreviewed" },
    }));
    const run = spawnSync(process.env.LEAF_BRANCH_EMULATE_BIN ?? "branch-emulate",
      ["run", tool, put("args.json", args), "--seed", put("seed.json", seed), "--emulate"],
      { encoding: "utf8", timeout: 30000, windowsHide: true });
    assert.ifError(run.error);
    assert.equal(run.status, ok ? 0 : 1, run.stdout + run.stderr);
    const doc = JSON.parse(run.stdout);
    assert.equal(doc.mode, "emulate");
    assert.equal(doc.ok, ok);
    assert.equal(doc.decision, "compiled");
    assert.deepEqual(doc.diagnostics, []);
    assert.deepEqual(doc.delta.updated, []);
    assert.deepEqual(doc.delta.erased, []);
    if (!ok) assert.equal(doc.error, "script_error");
    return doc;
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
}

function unchanged(doc) {
  assert.deepEqual(doc.delta.created, []);
  assert.deepEqual(doc.elements, []);
  assert.deepEqual(doc.plan_lines, []);
}

function fittings(result) {
  assert.equal(result.fittings, 7);
  assert.equal(result.tees, 3);
  assert.equal(result.elbows, 4);
}

function perimeter(edges) {
  // A connected, trimmed outline has two distinct incident edges at every corner.
  const neighbors = new Map();
  for (const { points } of edges) {
    assert.equal(points.length, 2);
    const [a, b] = points.map(p => p.join(","));
    assert.notEqual(a, b);
    for (const [from, to] of [[a, b], [b, a]]) {
      if (!neighbors.has(from)) neighbors.set(from, new Set());
      neighbors.get(from).add(to);
    }
  }
  for (const ends of neighbors.values()) assert.equal(ends.size, 2);
  const reachable = new Set([neighbors.keys().next().value]);
  for (const point of reachable) for (const other of neighbors.get(point)) reachable.add(other);
  assert.equal(reachable.size, edges.length);
}

test("default preview reports the fittings without drawing or erasing", () => {
  const doc = execute(drawing(), {});
  fittings(doc.returned);
  assert.equal(doc.returned.preview, true);
  assert.equal(doc.returned.review_copy, false);
  assert.equal(doc.returned.width_mm, 400);
  assert.equal(doc.returned.width_source, "default");
  assert.equal(doc.returned.added, 0);
  unchanged(doc);
});

test("400 mm review draws a connected perimeter, reuses exact output and protects edits", () => {
  const seed = drawing();
  seed.layers.push({ name: "A-DUCT" });
  seed.polylines.push({ layer: "A-DUCT", closed: false, points: [[20,3], [21,3]] });
  const first = execute(seed, review);
  fittings(first.returned);
  assert.equal(first.returned.preview, false);
  assert.equal(first.returned.review_copy, true);
  assert.equal(first.returned.width_source, "explicit");
  assert.equal(first.returned.width_mm, 400);
  assert.equal(first.returned.reused_existing, false);
  const edges = first.elements.filter(e => e.type === "Polyline" && e.layer === "A-DUCT");
  const tags = first.elements.filter(e => e.type === "DBText" && e.layer === "A-TAG");
  assert.equal(edges.length, 24);
  assert.equal(tags.length, 8);
  assert.equal(first.returned.added, edges.length + tags.length + 14);
  assert.equal(first.elements.length, first.returned.added);
  assert.deepEqual(first.delta.created.toSorted(), first.elements.map(e => e.handle).sort());
  perimeter(edges);
  assert.ok(edges.some(e => e.points.every(([x]) => x === 0) &&
    e.points.map(([,y]) => y).sort().join(",") === "4.8,5.2"));
  assert.deepEqual(tags.map(e => e.text).sort(), ["400 mm", "E-01", "E-02", "E-03", "E-04", "T-01", "T-02", "T-03"]);
  assert.ok(tags.every(t => t.height > 0 && Number.isFinite(t.height)));

  // Use actual host output, including text heights. Invented or default heights invalidate reuse.
  seed.layers.push({ name: "A-TAG" });
  seed.polylines.push(...first.elements.filter(e => e.type === "Polyline").map(({ layer, points, closed }) => ({ layer, points, closed: !!closed })));
  seed.texts = tags.map(({ layer, position, text, height }) => ({ layer, position, text, height }));
  const repeat = execute(seed, review);
  unchanged(repeat);
  assert.equal(repeat.returned.reused_existing, true);
  assert.equal(repeat.returned.added, 0);

  seed.polylines[1].points[2][0] = 1;
  unchanged(execute(seed, review, false));
  const revised = execute(seed, { ...review, width_mm: 600, duct_layer: "REV-DUCT", tag_layer: "REV-TAG" });
  fittings(revised.returned);
  assert.equal(revised.returned.width_mm, 600);
  assert.ok(revised.elements.every(e => e.layer === "REV-DUCT" || e.layer === "REV-TAG"));
  assert.ok(revised.elements.some(e => e.layer === "REV-TAG" && e.text === "600 mm"));
  assert.ok(revised.elements.some(e => e.layer === "REV-DUCT" &&
    e.points.every(([x]) => x === 1) && e.points.map(([,y]) => y).sort().join(",") === "7.7,8.3"));
});

test("adjacent duplicate vertices do not make extra fittings or zero-length edges", () => {
  const seed = drawing();
  seed.polylines[0].points.splice(2, 0, [4,5]);
  seed.polylines[3].points.unshift([14,5]);
  const doc = execute(seed, review);
  fittings(doc.returned);
  const edges = doc.elements.filter(e => e.type === "Polyline" && e.layer === "A-DUCT");
  assert.equal(edges.length, 24);
  perimeter(edges);
});

test("reads the drawing width and draws seven boxed labels with leaders", () => {
  const seed = drawing();
  seed.layers.push({ name: "A-SIZE" });
  const note = width => ({ layer: "A-SIZE", position: [0.8, 5.58], height: 0.2, text: width + " mm" });
  for (const width of [400, 600]) {
    seed.texts = [note(width)];
    const doc = execute(seed, { review_copy: true });
    assert.equal(doc.returned.width_source, "inferred");
    assert.equal(doc.returned.width_mm, width);
    assert.equal(doc.returned.added, 45);
    const tags = doc.elements.filter(e => e.layer === "A-TAG");
    assert.equal(tags.filter(t => t.type === "DBText").length, 7);
    assert.equal(tags.filter(t => t.closed && t.points.length === 4).length, 7);
    assert.equal(tags.filter(t => !t.closed && t.points?.length === 2).length, 7);
    const half = width / 2000;
    assert.ok(doc.elements.some(e => e.layer === "A-DUCT" && e.points.every(([x,y]) =>
      x === 0 && Math.abs(Math.abs(y - 5) - half) < 0.000001)));
  }
  seed.texts = [note(400), { ...note(600), position: [1.9, 5.58] }];
  unchanged(execute(seed, { review_copy: true }, false));
});

test("main follows tee through-ports, seams span the local width, and repeat protects every port", () => {
  const seed = drawing();
  seed.layers.push({ name: "A-SIZE" });
  seed.texts = [{ layer: "A-SIZE", position: [0.8, 5.58], height: 0.2, text: "400 mm" }];
  const opts = { main_width_mm: 600, fitting_seams: true };
  const preview = execute(seed, opts);
  unchanged(preview);
  assert.equal(preview.returned.seams, 17);
  const args = { ...opts, review_copy: true };
  const first = execute(seed, args);
  const result = first.returned;
  fittings(result);
  assert.equal(result.width_source, "inferred");
  assert.equal(result.width_mm, 400);
  assert.equal(result.main_width_mm, 600);
  assert.equal(result.main_segments, 5);
  assert.equal(result.edges, 24);
  assert.equal(result.seams, 3 * result.tees + 2 * result.elbows);
  assert.equal(result.added, 62);
  const duct = first.elements.filter(e => e.layer === "A-DUCT");
  const outline = duct.slice(0, result.edges);
  const seams = duct.slice(result.edges);
  perimeter(outline);
  // Through the final elbow the main stays 600 mm. All three takeoffs stay 400 mm.
  for (const p of [[[0,4.7],[0,5.3]], [[17.7,2],[18.3,2]],
    [[2,7.8],[2,8.2]], [[11,1.8],[11,2.2]], [[16,7.8],[16,8.2]]])
    assert.ok(outline.some(e => JSON.stringify(e.points) === JSON.stringify(p)));
  const touches = ([x,y], [[a,b],[c,d]]) =>
    x >= Math.min(a,c) && x <= Math.max(a,c) && y >= Math.min(b,d) && y <= Math.max(b,d);
  const widths = [];
  for (const { points: [a,b] } of seams) {
    const dx = b[0] - a[0], dy = b[1] - a[1];
    assert.equal(dx * dy, 0);
    for (const end of [a,b]) {
      const contacts = outline.filter(e => touches(end, e.points));
      assert.equal(contacts.length, 1);
      const [p,q] = contacts[0].points;
      assert.equal(dx * (q[0]-p[0]) + dy * (q[1]-p[1]), 0);
    }
    widths.push(Math.round(Math.hypot(dx,dy) * 1000));
  }
  assert.deepEqual(widths.sort(), [...Array(9).fill(400), ...Array(8).fill(600)]);
  const labels = first.elements.filter(e => e.layer === "A-TAG");
  assert.equal(labels.filter(e => e.closed).length, 7);
  const leaders = labels.filter(e => e.points?.length === 2);
  assert.equal(leaders.length, 7);
  assert.ok(leaders.every(e => outline.some(p => touches(e.points[0], p.points))));
  assert.deepEqual(labels.filter(e => e.type === "DBText").map(t => t.text).sort(),
    ["E-01","E-02","E-03","E-04","T-01","T-02","T-03"]);

  seed.layers.push({ name: "A-DUCT" }, { name: "A-TAG" });
  for (const { type, layer, points, closed, position, text, height } of first.elements) {
    if (type === "DBText") seed.texts.push({ layer, position, text, height });
    else seed.polylines.push({ layer, points, closed: !!closed });
  }
  const second = execute(seed, args);
  assert.equal(second.returned.reused_existing, true);
  unchanged(second);
  seams[0].points[0][0] += 0.05;
  unchanged(execute(seed, args, false));
});

test("refuses an ambiguous main or insufficient seam clearance before writing", () => {
  const nested = drawing();
  nested.polylines.push(centerline([[4,6.5],[6,6.5]]));
  unchanged(execute(nested, { ...review, main_width_mm: 600 }, false));
  const short = drawing();
  short.polylines[1].points[2] = [3.75,8];
  unchanged(execute(short, { ...review, fitting_seams: true }, false));
});

test("room number inserts protect fitting frames and leaders on a translated floor plan", () => {
  const seed = drawing();
  for (const p of seed.polylines) p.points = p.points.map(([x,y]) => [x + 65.75, y + 34.31]);
  seed.layers.push({ name: "A-SIZE" });
  seed.texts = [{ layer: "A-SIZE", position: [70.15,40.43], text: "400 mm", height: 0.2 }];
  const args = { review_copy: true, size_tag_layer: "A-SIZE", main_width_mm: 600, fitting_seams: true };
  const clear = execute(seed, args);
  const tee = doc => doc.elements.find(e => e.text === "T-03").position;
  // The emulator returns point extents for inserts. Exercise the visible
  // attribute fallback at the native room and at the emulator's preferred tag.
  const rooms = [[77.55,38.10], tee(clear)];
  seed.inserts = rooms.map(position => ({ name: "RMNUM", layer: "0", position,
    attribs: [{ tag: "NUMBER", text: "1290", height: 0.34, position }] }));
  seed.inserts.push({ name: "EMPTY", layer: "0", position: [79.51,37.19] });
  const shifted = execute(seed, args);
  assert.notDeepEqual(tee(shifted), tee(clear));
  const duct = doc => doc.elements.filter(e => e.layer === "A-DUCT").map(e => e.points);
  assert.deepEqual(duct(shifted), duct(clear));
  assert.equal(shifted.returned.added, 62);
  const shapes = shifted.elements.filter(e => e.layer === "A-TAG" && e.points);
  assert.equal(shapes.length, 14);
  for (const [x,y] of rooms) {
    for (const { points } of shapes) {
      assert.ok(points.every(([a]) => a < x) || points.every(([a]) => a > x + 0.88) ||
        points.every(([,b]) => b < y) || points.every(([,b]) => b > y + 0.34));
    }
  }
});

test("stock upgrade is bound to the Branch recipe and refuses customized source or files", () => {
  const revision = { packagePath: "branch-tools/supply-duct-review", version: "3.1.0" };
  const fsTenantRepo = {
    listDir() { assert.fail("Unrelated revisions must not read a tenant package"); },
    readFile() { assert.fail("Unrelated revisions must not read a tenant package"); },
  };
  const request = {
    target: "branch", toolName: "supply-duct-review", description: DUCT_UPGRADE_REQUEST,
    revision, fsTenantRepo,
  };
  for (const override of [
    { target: "archicad" }, { target: "revit" }, { toolName: "other" },
    { revision: undefined }, { revision: { ...revision, version: "3.1.1" } },
    { revision: { ...revision, packagePath: "branch-tools/other" } },
    { description: DUCT_REQUEST }, { description: DUCT_UPGRADE_REQUEST + " Change the labels." },
  ]) assert.equal(ductUpgradeProposal({ ...request, ...override }), undefined);

  for (const extra of ["custom.csx", undefined]) {
    const repo = {
      listDir(path) {
        if (path === revision.packagePath) return ["tool.json", "lib", "main.csx"];
        assert.equal(path, revision.packagePath + "/lib");
        return extra ? [extra, "leaf-std.csx"] : ["leaf-std.csx"];
      },
      readFile(path) {
        assert.equal(extra, undefined);
        assert.equal(path, revision.packagePath + "/main.csx");
        return "// user-edited main";
      },
    };
    assert.throws(() => ductUpgradeProposal({ ...request, fsTenantRepo: repo }), /custom revision/);
    assert.throws(() => ductUpgradeProposal({ ...request, toolName: undefined, fsTenantRepo: repo }), /custom revision/);
  }
});

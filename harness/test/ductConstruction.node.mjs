// Set LEAF_BRANCH_EMULATE_BIN to branch-emulate, then from harness run
// node --experimental-strip-types --test test/ductConstruction.node.mjs
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import test from "node:test";
import { ductProposal, DUCT_REQUEST } from "../src/agent/ductConstruction.ts";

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

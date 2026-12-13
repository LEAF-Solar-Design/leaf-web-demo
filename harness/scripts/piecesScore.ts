type Row = Record<string, any>;
type Point = [number, number];
const same = (a: unknown, b: number) => typeof a === "number" && Math.abs(a - b) <= 1e-6;
const point = (a: Point, b: Point) => a?.length === 2 && same(a[0], b[0]) && same(a[1], b[1]);

function rectangle(e: Row, expected: Point[]) {
  const p: Point[] = e.points ?? [];
  if (e.type !== "Polyline" || !e.closed || p.length !== 4) return false;
  return p.some((_, i) => [1, -1].some(dir =>
    expected.every((v, j) => point(p[(i + dir * j + 4) % 4], v))));
}

function check(f: Row, doc: Row, manifest: Row) {
  const failures: string[] = [];
  let total = 0;
  function expect(name: string, ok: boolean) {
    total++;
    if (!ok) failures.push(name);
  }
  const { returns, geometry: g, sliders } = Object.assign({}, ...f.assertions);
  const result = doc.returned;
  if (typeof returns === "number") {
    const values = result && typeof result === "object" ? Object.values(result) : [result];
    expect("returned value", values.length === 1 && same(values[0], returns));
  } else {
    for (const [key, value] of Object.entries(returns)) {
      if (key === "counts") {
        const counts = result?.counts ?? result?.byLayer ?? result;
        for (const [layer, n] of Object.entries(value as Record<string, number>))
          expect(layer, same(counts?.[layer], n));
      } else expect(key, same(result?.[key], value as number));
    }
  }
  for (const [name, bounds] of Object.entries(sliders ?? {}) as [string, Point][]) {
    const control = manifest.params?.properties?.[name];
    expect(name, control?.["x-leaf-widget"] === "slider" &&
      same(control.minimum, bounds[0]) && same(control.maximum, bounds[1]));
  }
  const elements: Row[] = [...doc.elements];
  const delta = doc.delta;
  const updates: Row[] = g.updates ?? [];
  expect("mutation delta", delta.erased.length === 0 && delta.updated.length === updates.length &&
    updates.every(u => delta.updated.includes(u.handle)) && delta.created.length === elements.length - updates.length);
  function take(name: string, matches: (e: Row) => boolean) {
    const i = elements.findIndex(matches);
    expect(name, i >= 0);
    if (i >= 0) elements.splice(i, 1);
  }
  for (const u of updates)
    take(u.handle, e => e.handle === u.handle && e.layer === u.layer && rectangle(e, u.points));
  for (const c of g.circles ?? [])
    take("circle", e => e.type === "Circle" && e.layer === c.layer && point(e.center, c.center) && same(e.radius, c.radius));
  for (const l of g.lines ?? [])
    take("line", e => e.type === "Line" && e.layer === l.layer && e.points?.length === 2 &&
      [0, 1].some(i => point(e.points[i], l.start) && point(e.points[1-i], l.end)));
  if (g.grid) {
    const [layer, x0, y0, cols, rows, w, h, dx, dy] = g.grid;
    for (let i = 0; i < rows * cols; i++) {
      const x = x0 + i % cols * dx, y = y0 + Math.floor(i / cols) * dy;
      take("outline " + i, e => e.layer === layer &&
        rectangle(e, [[x,y], [x+w,y], [x+w,y+h], [x,y+h]]));
    }
    if (g.labels) {
      const [labelLayer, prefix, n] = g.labels;
      for (let i = 0; i < n; i++) {
        const text = prefix + String(i+1).padStart(2, "0");
        const center: Point = [x0 + i % cols * dx + w/2, y0 + Math.floor(i / cols) * dy + h/2];
        take(text, e => ["DBText", "MText"].includes(e.type) && e.layer === labelLayer && e.text === text &&
          (prefix === "M" ? e.attachment === "MiddleCenter" ? point(e.position, center) :
            e.type === "DBText" && e.attachment === "BaseLeft" && Array.isArray(e.estimatedCenter) &&
            Math.hypot(e.estimatedCenter[0] - center[0], e.estimatedCenter[1] - center[1]) <= 0.25 * e.height
            : Math.abs(e.position[1] - (y0 + i * dy + h/2)) <= dy/2));
      }
    }
  }
  expect("no extra entities", elements.length === 0);
  return { assertions_total: total, assertions_passed: total - failures.length, failures, semantic_ok: !failures.length };
}

// Reuse the same submitted package, changing only the inputs. Preserve first-run metrics.
export async function scorePackage(row: Row, fixture: Row, manifest: Row,
    run: (args: Row) => Promise<Row | undefined>) {
  for (const [index, sample] of [fixture, ...(fixture.replays ?? [])].entries()) {
    if (index) row.semantic_ok = null;
    const doc = await run(sample.args);
    if (!doc) return;
    const ok = doc.mode === "emulate" && doc.ok === true;
    if (!index) {
      if (row.provider === "qwen4") row.emulator_result = doc;
      row.first_run_ok = ok;
    }
    if (!ok) {
      row.semantic_ok = false;
      row.emulator_error = doc.error?.code ?? doc.error ?? doc.reason ?? "script_exception";
    } else {
      const score = check(sample, doc, manifest);
      if (!index) Object.assign(row, score);
      else {
        row.assertions_total += score.assertions_total;
        row.assertions_passed += score.assertions_passed;
        row.failures.push(...score.failures.map(f => "replay " + index + ": " + f));
        row.semantic_ok = score.semantic_ok;
      }
    }
    if (!row.semantic_ok) {
      if (row.provider === "stub") row.debug = { log: doc.log, returned: doc.returned, element: doc.elements?.[0], error: doc.error };
      return;
    }
  }
}

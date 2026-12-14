import { leafPiecesEnabled } from "../vendor/mushy-author/agent/leafStd.js";

// Consume the entire request. Extra constraints (orientation, explicit counts,
// keepouts, units, revisions) belong to the general author, never a partial fit.
export function roofGrid(text: string) {
  if (text.length > 1200) return;
  const request = text.trim().replace(/\s+/g, " ")
    .replace(/^(?:build|create|make) (?:a )?(?:reusable )?(?:AutoCAD )?(?:C# )?tool(?: to|[.:]) /i, "");
  const clauses = request.split(/[.,;]\s+/).map(s => s.replace(/\.$/, ""));
  const layout = clauses.shift()?.match(/^(?:place|fit|lay out) (\d+(?:\.\d+)?)\s*(?:by|x|\u00d7)\s*(\d+(?:\.\d+)?) (?:solar |PV )?(?:modules|panels) (?:in a rectangular (?:rooftop )?array )?(?:inside|within|on) (?:the |a )?(?:single )?(?:closed )?(?:axis-aligned )?(?:rectangular )?ROOF (?:outline|rectangle)$/i);
  if (!layout) return;
  const width = Number(layout[1]), height = Number(layout[2]);
  let setback: number | undefined;
  let gap: number | undefined;
  let output = false, labels = false;
  for (const clause of clauses) {
    const offset = /^(?:leave |with |use )?(?:a )?setback (?:of )?(\d+(?:\.\d+)?)(?: drawing units)?(?: on every side)?$/i.exec(clause);
    const spacing = /^(?:leave |with |use )?(?:a )?(?:uniform )?gap (?:of )?(\d+(?:\.\d+)?)(?: drawing units)?(?: between (?:modules|panels))?$/i.exec(clause);
    if (offset && setback === undefined) setback = Number(offset[1]);
    else if (spacing && gap === undefined) gap = Number(spacing[1]);
    else if (/^(?:draw|place) (?:the )?(?:modules|panels) on PV(?: from the lower left in rows)?$/i.test(clause)) output = true;
    else if (/^(?:label|number) (?:each (?:module|panel)|the (?:modules|panels))(?: in placement order)?(?: starting at 1)?(?: and report the count)?$/i.test(clause)) labels = true;
    else if (!/^(?:leave the source outline unchanged|report the count)$/i.test(clause)) return;
  }
  if (!output || !labels || setback === undefined || !(width > 0 && height > 0)
      || ![width, height, setback, gap ?? 0].every(Number.isFinite)) return;
  return { width, height, setback, gap };
}

// A returned area is a value, not permission to annotate the drawing.
// Match complete clauses only. Labels, other layers and other constraints
// need the general author rather than a lossy partial interpretation.
export function roofSetback(text: string) {
  if (text.length > 1200) return;
  const clauses = text.trim().replace(/\s+/g, " ")
    .replace(/^(?:build|create|make) (?:a )?(?:reusable )?(?:AutoCAD )?(?:C# )?tool(?: to|[.:]) /i, "")
    .replace(/\.$/, "").split(/[.;] /);
  const action = clauses.shift()?.match(/^(?:find (?:the )?(?:single |one )?closed roof (?:outline|boundary) on ROOF and draw its inward setback|draw (?:an |the )?inward setback (?:for|inside) (?:the |a )?(?:single |one )?closed roof (?:outline|boundary) on ROOF) on PV-SETBACK(?: without changing the original)?$/i);
  if (!action) return;
  let distance: number | undefined;
  let area = false;
  for (const clause of clauses) {
    if (/^(?:return|report) (?:the )?(?:total )?(?:setback )?area$/i.test(clause)) {
      area = true;
    } else if (/^(?:use (?:the )?(?:vetted )?Leaf_Setback helper inside one transaction|let the helper validate the distance and geometry, including zero|support concave roofs and split results|leave the original unchanged)$/i.test(clause)) {
      continue;
    } else {
      const input = /^(?:(?:give me|use|add) (?:one |an? )?(?:editable )?(?:numeric )?input (?:named |called )?setback with (?:a )?default(?: of)?|(?:use|set) (?:an? )?(?:editable )?setback (?:of|to)) (\d+(?:\.\d+)?)(?: drawing units)?$/i.exec(clause);
      if (!input || distance !== undefined) return;
      distance = Number(input[1]);
    }
  }
  if (area && distance && Number.isSafeInteger(distance)) return distance;
}

function setbackProposal(name: string, distance: number) {
  return {
    name, version: "1.0.0",
    description: "Draw the inward setback from one closed ROOF outline on PV-SETBACK and return the total area.",
    params: { type: "object", properties: {
      setback: { type: "number", title: "Setback", default: distance, description: "Inward distance in drawing units. Use a value greater than zero." },
    }, required: [], additionalProperties: false },
    returns: { type: "object", properties: { area: { type: "number" } }, required: ["area"] },
    capabilities: ["drawing.read", "drawing.write"],
    hosts: { min_release: 2023, min_host_api: 1 }, timeout_ms: 30000, idempotent: false, lib: {},
    main_csx: [
      "using System.Collections.Generic;",
      "Dictionary<string, object> Run() {",
      '    var distance = Leaf_Num("setback", ' + distance + 'd);',
      "    using (var tr = Leaf_Begin()) {",
      "        var ms = Leaf_ModelSpace(tr, true);",
      '        var area = Leaf_Setback(tr, ms, "ROOF", distance, "PV-SETBACK");',
      "        tr.Commit();",
      '        return new Dictionary<string, object> { ["area"] = area };',
      "    }", "}", "return Run();",
    ].join("\n"),
  };
}

export function roofProposal(text: string, name: string | undefined, env: NodeJS.ProcessEnv) {
  if (!leafPiecesEnabled(env)) return;
  const distance = roofSetback(text);
  if (distance) return setbackProposal(name ?? "roof-setback-area", distance);
  const grid = roofGrid(text);
  if (!grid) return;
  const { width, height, setback, gap } = grid;
  // Signed manifests only carry integer numeric defaults. Show the Leaf_Num fallback in the palette.
  const number = (title: string, value: number, positive = false) => ({
    type: "number", title, minimum: 0,
    ...(positive ? { exclusiveMinimum: 0 } : {}),
    ...(Number.isSafeInteger(value) ? { default: value } : { description: `Leave blank to use ${value}.` }),
  });
  return {
    name: name ?? "roof-module-grid", version: "1.0.0",
    description: "Fit whole modules inside one rectangular ROOF outline and number them on PV in row order.",
    params: { type: "object", properties: {
      width: number("Module width", width, true), height: number("Module height", height, true),
      setback: number("Setback", setback),
      ...(gap === undefined ? {} : { gap: number("Gap between modules", gap) }),
    }, required: [], additionalProperties: false },
    returns: { type: "object", properties: { placed: { type: "integer" } }, required: ["placed"] },
    capabilities: ["drawing.read", "drawing.write"],
    hosts: { min_release: 2023, min_host_api: 1 }, timeout_ms: 30000, idempotent: false, lib: {},
    main_csx: [
      "using System;",
      "using System.Collections.Generic;",
      "using Autodesk.AutoCAD.DatabaseServices;",
      "using Autodesk.AutoCAD.Geometry;",
      "Dictionary<string, object> Run() {",
      'var width = Leaf_Num("width", ' + width + 'd);',
      'var height = Leaf_Num("height", ' + height + 'd);',
      'var inset = Leaf_Num("setback", ' + setback + 'd);',
      ...(gap === undefined ? [] : ['var gap = Leaf_Num("gap", ' + gap + 'd);']),
      "using (var tr = Leaf_Begin()) {",
      "    var ms = Leaf_ModelSpace(tr, true);",
      '    var cells = Leaf_RectGrid(tr, ms, "ROOF", inset, width, height, 1000' + (gap === undefined ? "" : ", gap") + ');',
      "    for (int i = 0; i < cells.Count; i++) {",
      "        Ctx.Cancel.ThrowIfCancellationRequested();",
      "        var p = cells[i];",
      '        Leaf_Add(tr, ms, Leaf_Rect(p.X, p.Y, width, height), "PV", 0);',
      '        Leaf_LabelCell(tr, ms, "", i + 1, p.X, p.Y, width, height, Math.Min(width, height) / 5, "PV", 2, 0);',
      "    }",
      "    tr.Commit();",
      '    return new Dictionary<string, object> { ["placed"] = cells.Count };',
      "}", "}", "return Run();",
    ].join("\n"),
  };
}

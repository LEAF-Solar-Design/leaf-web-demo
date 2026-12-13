import { leafPiecesEnabled } from "../vendor/mushy-author/agent/leafStd.js";

// Consume the entire request. Extra constraints (orientation, explicit counts,
// keepouts, units, revisions) belong to the general author, never a partial fit.
export function roofGrid(text: string) {
  if (text.length > 1200) return;
  const request = text.trim().replace(/\s+/g, " ")
    .replace(/^(?:build|create|make) (?:a )?(?:reusable )?(?:AutoCAD )?(?:C# )?tool(?: to|[.:]) /i, "");
  const clauses = request.split(/[.,;]\s+/).map(s => s.replace(/\.$/, ""));
  const layout = clauses.shift()?.match(/^(?:place|fit|lay out) (\d+(?:\.\d+)?)\s*(?:by|x|×)\s*(\d+(?:\.\d+)?) (?:solar |PV )?(?:modules|panels) (?:in a rectangular (?:rooftop )?array )?(?:inside|within|on) (?:the |a )?(?:single )?(?:closed )?(?:axis-aligned )?(?:rectangular )?ROOF (?:outline|rectangle)$/i);
  if (!layout) return;
  const width = Number(layout[1]), height = Number(layout[2]);
  let setback: number | undefined;
  let output = false, labels = false;
  for (const clause of clauses) {
    const offset = /^(?:leave |with |use )?(?:a )?setback (?:of )?(\d+(?:\.\d+)?)(?: drawing units)?(?: on every side)?$/i.exec(clause);
    if (offset && setback === undefined) setback = Number(offset[1]);
    else if (/^(?:draw|place) (?:the )?(?:modules|panels) on PV(?: from the lower left in rows)?$/i.test(clause)) output = true;
    else if (/^(?:label|number) (?:each (?:module|panel)|the (?:modules|panels))(?: in placement order)?(?: starting at 1)?(?: and report the count)?$/i.test(clause)) labels = true;
    else if (!/^(?:leave the source outline unchanged|report the count)$/i.test(clause)) return;
  }
  if (!output || !labels || setback === undefined || !(width > 0 && height > 0)
      || ![width, height, setback].every(Number.isFinite)) return;
  return { width, height, setback };
}

export function roofProposal(text: string, name: string, env: NodeJS.ProcessEnv) {
  const grid = roofGrid(text);
  if (!grid || !leafPiecesEnabled(env)) return;
  const { width, height, setback } = grid;
  const number = (title: string, value: number) => Number.isSafeInteger(value) ? { type: "number", title, default: value } : { type: "number", title };
  return {
    name, version: "1.0.0",
    description: "Fit whole modules inside one rectangular ROOF outline and number them on PV in row order.",
    params: { type: "object", properties: {
      width: number("Module width", width), height: number("Module height", height),
      setback: number("Setback", setback),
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
      "using (var tr = Leaf_Begin()) {",
      "    var ms = Leaf_ModelSpace(tr, true);",
      '    var cells = Leaf_RectGrid(tr, ms, "ROOF", inset, width, height, 1000);',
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

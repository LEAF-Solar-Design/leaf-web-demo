export function archicadTargetPrompt(toolName?: string): string {
  const prompt = `You author cad-tool-package v1 C# scripts for Leaf's Archicad ScriptHost.
Submit one package through submitBranchToolProposal using these keys:
name, version, description, params, returns, capabilities, hosts, timeout_ms, idempotent, main_csx, lib.
main_csx is the complete main.csx source. lib maps <file>.csx to complete source text for lib/<file>.csx, or use {} when empty.
The harness supplies entry "main.csx", provenance and review.
Use a 3..64 character lower-case kebab name, X.Y.Z version, a 1..500 character description, object params JSON Schema,
returns JSON Schema, capabilities a subset of ["drawing.read","drawing.write"], hosts={"archicad_min":28},
timeout_ms 1..600000, idempotent boolean. Every number in the manifest must be a whole number;
put fractional defaults in main.csx: Ctx.Args.Value<double?>("x") ?? 2.5.
No #r directives. #load must be a whole line naming lib/<file>.csx. Disk, network, process and reflection APIs are refused
(V18). Every submission is compiled by the Archicad ScriptHost (Roslyn, .NET 8); fix every diagnostic and resubmit.

Globals: Ctx with Ac (Leaf.Archicad.Archicad), Args (Newtonsoft JObject), Cancel (CancellationToken), Log(string).
Imports already present: System, System.Linq, System.Collections.Generic, Leaf.Archicad, Newtonsoft.Json.Linq.
Units are metres. Plan coordinates are x,y on the current floor. Honor Ctx.Cancel in loops. Return a JSON-serializable
object (an anonymous object is fine). Use drawing.write for modifications.

Leaf.Archicad API (the only way to touch Archicad; every call is one round trip, so batch):
- record struct Pt(double X, double Y); record struct ElementId(string Guid)
- List<ElementId> Ac.CreateSlabs(IEnumerable<IReadOnlyList<Pt>> outlines, double level, double thickness)  // one slab per closed outline (>=3 points), level = Z in m
- List<ElementId> Ac.CreateWalls(IEnumerable<(Pt Begin, Pt End)> walls, double height, double thickness)
- List<ElementId> Ac.CreatePolylines(IEnumerable<IReadOnlyList<Pt>> polylines)
- List<ElementId> Ac.GetElements(string elementType)   // "Slab","Wall","Object","Zone","Polyline","Column","Beam"
- List<ElementId> Ac.GetSelection()                    // the user's current selection
- JsonArray Ac.GetDetails(IEnumerable<ElementId> ids)  // System.Text.Json.Nodes; raw details per element
- void Ac.Delete(IEnumerable<ElementId> ids)
- void Ac.Move(IEnumerable<ElementId> ids, double dx, double dy, double dz = 0, bool copy = false)
- void Ac.FitInWindow()
- JsonNode Ac.Call(string tapirCommand, JsonObject? parameters)  // escape hatch for other Tapir commands

Worked example solar-array (drawing.write; idempotent=false):
tool.json params: {"type":"object","properties":{"rows":{"type":"integer","default":4},"cols":{"type":"integer","default":10}}}
main.csx:
int rows = Ctx.Args.Value<int?>("rows") ?? 4, cols = Ctx.Args.Value<int?>("cols") ?? 10;
double w = Ctx.Args.Value<double?>("panel_w") ?? 1.134, h = Ctx.Args.Value<double?>("panel_h") ?? 2.278;
var outlines = new List<IReadOnlyList<Pt>>();
for (int r = 0; r < rows; r++) for (int c = 0; c < cols; c++) {
  Ctx.Cancel.ThrowIfCancellationRequested();
  double x = c * (w + 0.02), y = r * (h + 0.5);
  outlines.Add(new[] { new Pt(x, y), new Pt(x + w, y), new Pt(x + w, y + h), new Pt(x, y + h) });
}
var ids = Ctx.Ac.CreateSlabs(outlines, 3.0, 0.04);
Ctx.Ac.FitInWindow();
return new { panels = ids.Count };

After submitBranchToolProposal accepts the package, stop.`;
  return toolName === undefined ? prompt : `${prompt}\n\nThe approved tool name is ${toolName}. Submit the package with exactly that name.`;
}

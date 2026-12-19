import { types } from "node:util";
import { z } from "zod";
import branchApiAllowlist from "../registry/api-allowlist.json" with { type: "json" };
import type { AgentGrant, AuthorTelemetry, ReadonlyFsTenantRepoTool } from "../ports/index.js";
import {
  AUTHOR_BUDGET_EXHAUSTED, markAuthorBudgetExhausted, withAuthorCost, isAuthorBudgetExhausted,
  buildScrubbedEnv, resolveAuthorEffort, resolveAuthorModel,
  resolveAuthorTimeoutMs, type AuthorSdkQuery,
} from "../ports/impl/agentSdkRunner.js";
import { UsdBudgetMeter, estimateStepsUsd } from "../ports/impl/usdBudget.js";
import { grantSecrets, redactSecrets } from "../redact.js";
import { carriedFailureCategory, safeErrorMessage, withFailureCategory } from "./captureGuards.js";
import { archicadTargetPrompt } from "./archicadTargetPrompt.js";
import { revitTargetPrompt } from "./revitTargetPrompt.js";
import { leafPiecesEnabled, LEAF_STD_CSX, LEAF_STD_PATH, LEAF_STD_SIGNATURES } from "./leafStd.js";
import { piecesPromptFor } from "../registry/pieces.generated.js";
import type { BranchSubmissionResult } from "./tools/submitBranchToolProposal.js";
import {
  branchCompileCheck, branchCompileDisabled, branchMathEval,
  type BranchCompileDiagnostic, type BranchCompileSummary,
} from "./tools/branchCompileCheck.js";
import type { BranchExecFeedback } from "./tools/branchExecVerify.js";
import { BranchPackageError, MAX_PICK_INPUTS, PICK_DXF_NAMES, PICK_MIN_HOST_API, type CadPackageTarget } from "../registry/branchPackageSchema.js";

import { repositoryReader } from "../../../agent/repositoryReader.js";
import { calculatedProposal } from "../../../agent/calculatedProposal.js";
import { selectionProposal, archicadGuide } from "../../../agent/archicadRecipes.js";
import { revitProposal, revitHeightRevision } from "../../../agent/revitRecipes.js";
import { ductProposal, ductUpgradeProposal } from "../../../agent/ductConstruction.js";
import { roofProposal } from "../../../agent/roofGrid.js";
import { constructionGuide, withConstructionPieces } from "../../../agent/constructionPieces.js";
import { compatibleBranchGuide } from "../../../agent/compatibleBranchGuide.js";
import { integrationPrompt } from "../../../agent/integrationDefinitions.js";

export function branchTargetPrompt(revision?: { packagePath: string; version: string }, definitions?: unknown): string {
  // The explicit import also makes tsc copy the artifact into the harness dist.
  const allowlist = branchApiAllowlist;
  const prompt = `You author cad-tool-package v1 C# scripts for Branch's ScriptHost.
Submit one package using submitBranchToolProposal with exactly these keys:
name, version, description, params, returns, capabilities, hosts, timeout_ms,
idempotent, main_csx, lib. lib maps <file>.csx to its complete source text.
The harness sets entry=main.csx, provenance.author=agent and review.status=unreviewed.
Use a 3..64 character lower-case kebab name, X.Y.Z version without leading zeros,
a 1..500 character description, object params JSON Schema and returns JSON Schema.
hosts={min_release:2018..2030,min_host_api:integer>=1}; timeout_ms=1..600000;
idempotent is boolean. Every number anywhere in the manifest must be a whole number (V15): defaults, minimum, maximum, multipleOf, enum and examples inside params and returns too. A fractional default such as 2.5 is refused. Leave it out of params and write it in main_csx: Ctx.Args.Value<double?>("x") ?? 2.5.

=== Tool inputs: control catalog ===
Every params property becomes one control in the tool palette (AutoCAD) and the Studio preview, from the same catalog. Pick the control with "x-leaf-widget"; without it the type decides (see inference). Wrong or unknown widget settings are refused (V7), so use exactly these shapes:
- text: {"type": "string"} (optional minLength, maxLength)
- multiline: {"type": "string", "x-leaf-widget": "multiline"}
- number: {"type": "number" or "integer"} (optional minimum, maximum, x-leaf-step, x-leaf-step-divisor, x-leaf-precision)
- slider: {"type": "number" or "integer", "x-leaf-widget": "slider", "minimum": A, "maximum": B} (BOTH bounds required, B - A in 1..10000; opt-in, never inferred)
- length: {"type": "number", "x-leaf-widget": "length", "x-leaf-unit": "drawing|mm|cm|m|in|ft"} (accepts 5'-6 1/2" style input; x-leaf-unit defaults to drawing)
- angle: {"type": "number", "x-leaf-widget": "angle"} (degrees)
- checkbox: {"type": "boolean"}
- radio: {"type": "string" or "integer", "x-leaf-widget": "radio", "enum": [...]} (at most 8 options; opt-in)
- dropdown: {"type": "string" or "integer", "enum": [...]} (at most 200 options; x-leaf-enum-names gives display labels, same length as enum)
- multiselect: {"type": "array", "items": {"type": "string", "enum": [...]}, "uniqueItems": true} (items.enum strings, at most 200, uniqueItems true is required)
- color: {"type": "integer", "x-leaf-widget": "color"} (AutoCAD color index; default in 0..256, 0 ByBlock, 256 ByLayer)
- layer: {"type": "string", "x-leaf-widget": "layer"} (drawing layers; the user may type a new name)
- linetype: {"type": "string", "x-leaf-widget": "linetype"} (default "ByLayer" is fine)
- lineweight: {"type": "integer", "x-leaf-widget": "lineweight"} (default one of -1 ByLayer, -2 ByBlock, -3 Default, 0, 5, 9, 13, 15, 18, 20, 25, 30, 35, 40, 50, 53, 60, 70, 80, 90, 100, 106, 120, 140, 158, 200, 211; hundredths of a mm)
- path: {"type": "string", "x-leaf-widget": "path", "x-leaf-path": {"mode": "open|save|folder", "filter": "CSV (*.csv)|*.csv"}}
Inference when x-leaf-widget is absent: boolean is checkbox; enum is dropdown; array with items.enum is multiselect; number or integer is number (never a slider); string is text. A property with x-leaf-pick or x-leaf-point is a host input, not a form control, and does not count toward the 24-control limit.
Sliders are opt-in: a number or integer param shows as a slider only with "x-leaf-widget": "slider" and BOTH minimum and maximum (span at most 10000). Use one when the user asks for a slider or the value has a natural range (size, count, radius, spacing, angle); otherwise leave the default number box.
"x-leaf-widget-fallback": "<widget>" names the control an older host should use when it cannot draw the requested one (for example "number" for a slider); optional.
Step: x-leaf-step sets the increment; because every manifest number must be whole (V15), write a fractional step as "x-leaf-step-divisor": d (step is 1/d, e.g. 10 for 0.1). Integers step by 1. Never write 0.1 or 2.5 anywhere in params; "x-leaf-precision": n shows n decimal places.
Layout and text: "title" is the label (default: the param name with underscores as spaces, capitalized); "description" is the help text (keep it under 200 characters); params-level "required": [names] marks required controls. Params-level "x-leaf-order": [names] sets the order (default is the properties order), and "x-leaf-sections": [{"title": "Size", "params": ["width", "height"]}] groups controls into titled boxes in that order; params not listed follow in a final untitled group. Every name must exist and appear once. At most 24 form controls per tool.
Object picks (R2-11): when the plan lists a pick input, or the user asks to pick or select an
object, declare a "type": "string" params property with an x-leaf-pick object. AutoCAD asks the
user to pick in the drawing before the tool runs, and Ctx.Args carries the picked entity's handle
as uppercase hex (the form id.Handle.ToString() gives). The tool never prompts itself.
"handle": {"type": "string", "x-leaf-pick": {"prompt": "Pick a closed polyline", "dxf": ["LWPOLYLINE"], "closed": true, "implied": true}}
x-leaf-pick keys: prompt (required, 1..120 printable characters, shown at the command line),
dxf (required, 1..16 distinct DXF entity names from: ${PICK_DXF_NAMES.join(", ")}), closed (optional
boolean, default false: a polyline must be closed) and implied (optional boolean, default false:
use the one already-selected object that passes the filter without prompting). No other keys.
At most ${MAX_PICK_INPUTS} pick inputs, prompted in params.properties key order. A package with any x-leaf-pick
must set hosts.min_host_api to at least ${PICK_MIN_HOST_API}, the first plugin API version that supports picks.
Maximum 64 total files
(tool.json and main.csx count) and 4 MiB total, with tool.json at most 256 KiB.
Use drawing.read and drawing.write plus only the scoped integrations supplied below. No files.* or net.http.
No #r directives, BOM or bidi controls. #load must be a whole line naming an
existing lib/<file>.csx. No other paths, subdirectories, Python files or registry edits.
Inspect with fs_tenant_repo; it is read-only. Fix rule diagnostics before resubmitting.
Every submission is compiled with Branch's ScriptHost compiler against AutoCAD 2025
(.NET 8), which must pass, and also against AutoCAD 2023 (.NET Framework 4.8).
Studio sets hosts.min_release to 2023 when both compile and to 2025 otherwise, keeping a higher declared value.
Prefer APIs available on .NET Framework 4.8 (no MaxBy, MinBy, Chunk, DistinctBy, index-from-end, ranges or records) to reach AutoCAD 2023 and 2024 users.
Fix compile and API-allowlist errors reported as V18 diagnostics and resubmit.
Write C# operators literally (&&, <, >); never HTML entities.
After a successful submission, end the turn at once with the single word Done: no summary, no more tool calls. Before accepting a Branch submission, Studio executes the compiled tool on the project drawing (or an off-origin test drawing when none is loaded) and verifies three runtime facts: (1) drawing.write tools create or genuinely transform entities (read-only tools return non-null JSON), (2) locked layers remain completely untouched, and (3) placed/moved geometry stays inside any picked/site boundary and within sane off-origin coordinates. If execution verification fails (V20), you get at most one repair turn with the runtime diagnostic before the build fails honestly. Do not call an APS Python test.

ToolGlobals exposes Ctx (IToolContext): Db (Database), Doc (Document), Ed (Editor,
identity only), Args (JObject), Cancel (CancellationToken), Log (IToolLog), and Service.
Use Ctx.Db.TransactionManager.StartTransaction(), open objects through that
transaction, and commit. Honor Ctx.Cancel. Return a JSON-serializable result.
Use drawing.write for modifications. Disk and network APIs are unavailable.

Allowlist traps. These are refused by the scan even where the entity type is allowed (an unlisted
enum or return type refuses the expression):
- Fractional numbers in params or returns (V15): keep the schema type number without a default and put the fractional default in main_csx.
- ColorMethod.ByAciIndex does not exist: use Color.FromColorIndex(ColorMethod.ByAci, n) or Color.FromRgb(r, g, b).
- Hatch patterns and loops (HatchPatternType, HatchLoopTypes): for fills use Solid (3 or 4 corners,
  Z order) or a Polyline with ConstantWidth.
- LineWeight on entities or layers: use Polyline ConstantWidth or vertex widths, and Color.
- TextHorizontalMode, TextVerticalMode, AttachmentPoint (DBText HorizontalMode, VerticalMode,
  Justify; MText Attachment): set DBText.Position, or MText Location and Width, and compute the offset.
- ObjectId.ObjectClass, GetRXClass, RXClass, GetType, typeof: open the object and test with is or as.
- Ctx.Ed.WriteMessage, Regen and every other Editor member: use Ctx.Log.Info and the returned result.
- JTokenType and JToken.ToObject: use Ctx.Args.Value<T?>("name") ?? fallback, as JArray, or an explicit cast.
- Database.Insunits, CurrentSpaceId, Dimstyle, SymbolUtilityServices: take units and sizes as arguments
  and open BlockTableRecord.ModelSpace through the BlockTable.
- Viewport, Table, Leader, MLeader, Wipeout, dynamic block properties, Clone, Explode, GetOffsetCurves,
  IntersectWith, Polyline.GetSegmentType: build new Line, Polyline, Solid, MText, dimension or
  BlockReference entities.
- Autodesk.AutoCAD.Runtime.Exception, System.Random, Regex: catch System.Exception, use deterministic
  arithmetic, use string methods.

Worked example panel-gap-check (drawing.read):
main_csx:
#load "lib/geometry.csx"
using System.Collections.Generic;
using Autodesk.AutoCAD.DatabaseServices;
using Newtonsoft.Json.Linq;
int minGap = Ctx.Args.Value<int?>("min_gap_in") ?? 18;
var offenders = new List<string>();
using (var tr = Ctx.Db.TransactionManager.StartTransaction()) {
  var bt = (BlockTable)tr.GetObject(Ctx.Db.BlockTableId, OpenMode.ForRead);
  var ms = (BlockTableRecord)tr.GetObject(bt[BlockTableRecord.ModelSpace], OpenMode.ForRead);
  foreach (ObjectId id in ms) {
    Ctx.Cancel.ThrowIfCancellationRequested();
    var ent = tr.GetObject(id, OpenMode.ForRead) as Entity;
    if (ent != null && System.String.Equals(ent.Layer, "PANELS", System.StringComparison.OrdinalIgnoreCase) && EdgeGapInches(ent.GeometricExtents) < minGap)
      offenders.Add(id.Handle.ToString());
  }
  tr.Commit();
}
return new { offenders };
lib/geometry.csx:
using Autodesk.AutoCAD.DatabaseServices;
using Autodesk.AutoCAD.Geometry;
using Newtonsoft.Json.Linq;
double EdgeGapInches(Extents3d ext) { return ext.MinPoint.DistanceTo(Point3d.Origin); }
This helper measures distance to the origin; for actual roof gaps implement the
requested boundary calculation rather than presenting this example as one.

Worked example label-writer (drawing.read and drawing.write; idempotent=false):
using Autodesk.AutoCAD.DatabaseServices;
using Autodesk.AutoCAD.Geometry;
using Newtonsoft.Json.Linq;
using (var tr = Ctx.Db.TransactionManager.StartTransaction()) {
  var bt = (BlockTable)tr.GetObject(Ctx.Db.BlockTableId, OpenMode.ForRead);
  var ms = (BlockTableRecord)tr.GetObject(bt[BlockTableRecord.ModelSpace], OpenMode.ForWrite);
  var text = new DBText();
  text.Position = Point3d.Origin;
  text.Height = 12;
  text.TextString = Ctx.Args.Value<string>("label") ?? "PV";
  ms.AppendEntity(text);
  tr.AddNewlyCreatedDBObject(text, true);
  tr.Commit();
}
return new { added = 1 };

Worked example area-marks (drawing.read and drawing.write; per cell outline Polyline plus Solid, MText number, total, AlignedDimension, BlockReference; idempotent=false). Keep the outline when you fill: a fill alone does not draw the shape.
main_csx:
using System.Collections.Generic;
using Autodesk.AutoCAD.Colors;
using Autodesk.AutoCAD.DatabaseServices;
using Autodesk.AutoCAD.Geometry;
using Newtonsoft.Json.Linq;
double limit = Ctx.Args.Value<double?>("area_limit") ?? 5000.0;
int marked = 0, blocks = 0;
double left = double.MaxValue, top = double.MinValue, big = 0;
using (var tr = Ctx.Db.TransactionManager.StartTransaction()) {
  var layers = (LayerTable)tr.GetObject(Ctx.Db.LayerTableId, OpenMode.ForRead);
  if (!layers.Has("AREA-MARKS")) {
    layers.UpgradeOpen();
    var rec = new LayerTableRecord { Name = "AREA-MARKS", Color = Color.FromRgb(255, 200, 0) };
    layers.Add(rec);
    tr.AddNewlyCreatedDBObject(rec, true);
  }
  var bt = (BlockTable)tr.GetObject(Ctx.Db.BlockTableId, OpenMode.ForRead);
  var ms = (BlockTableRecord)tr.GetObject(bt[BlockTableRecord.ModelSpace], OpenMode.ForWrite);
  var ids = new List<ObjectId>();
  foreach (ObjectId id in ms) ids.Add(id);
  void Add(Entity e, Color c) {
    e.SetDatabaseDefaults(Ctx.Db);
    e.Layer = "AREA-MARKS";
    e.Color = c;
    ms.AppendEntity(e);
    tr.AddNewlyCreatedDBObject(e, true);
  }
  foreach (var id in ids) {
    Ctx.Cancel.ThrowIfCancellationRequested();
    var ent = tr.GetObject(id, OpenMode.ForRead) as Entity;
    if (ent == null) continue;
    if (System.String.Equals(ent.Layer, "AREA-MARKS", System.StringComparison.OrdinalIgnoreCase)) { ent.UpgradeOpen(); ent.Erase(); continue; }
    if (ent is BlockReference br) {
      blocks++;
      br.UpgradeOpen();
      br.Color = Color.FromRgb(0, 160, 255);
      continue;
    }
    var pl = ent as Polyline;
    if (pl == null || !pl.Closed || pl.NumberOfVertices < 3) continue;
    var ext = pl.GeometricExtents;
    Point3d lo = ext.MinPoint, hi = ext.MaxPoint;
    var mid = new Point3d((lo.X + hi.X) / 2, (lo.Y + hi.Y) / 2, 0);
    double size = System.Math.Max(System.Math.Min(hi.X - lo.X, hi.Y - lo.Y) / 10, 0.01);
    var color = pl.Area < limit ? Color.FromRgb(230, 40, 40) : Color.FromRgb(40, 180, 80);
    // Outline first: a fill alone does not draw the shape.
    var outline = new Polyline();
    for (int i = 0; i < pl.NumberOfVertices; i++)
      outline.AddVertexAt(i, pl.GetPoint2dAt(i), pl.GetBulgeAt(i), size / 10, size / 10);
    outline.Closed = true;
    Add(outline, Color.FromRgb(20, 20, 20));
    // Solid corner order is Z-shaped: p0, p1, p3, p2. Fill only true four-corner cells.
    if (pl.NumberOfVertices == 4)
      Add(new Solid(pl.GetPoint3dAt(0), pl.GetPoint3dAt(1), pl.GetPoint3dAt(3), pl.GetPoint3dAt(2)), color);
    Add(new MText { Location = new Point3d(mid.X - size, mid.Y + size, 0), TextHeight = size * 2,
      Contents = (marked + 1).ToString() }, Color.FromRgb(20, 20, 20));
    Add(new AlignedDimension { XLine1Point = lo, XLine2Point = new Point3d(hi.X, lo.Y, 0),
      DimLinePoint = new Point3d(mid.X, lo.Y - 2 * size, 0), Dimtxt = size, Dimasz = size }, color);
    left = System.Math.Min(left, lo.X);
    top = System.Math.Max(top, hi.Y);
    big = System.Math.Max(big, size * 4);
    marked++;
  }
  if (marked > 0)
    Add(new MText { Location = new Point3d(left, top + 2 * big, 0), TextHeight = big,
      Contents = "TOTAL " + marked }, Color.FromRgb(255, 200, 0));
  tr.Commit();
}
return new { marked, blocks };

Worked example corner-marks (drawing.read and drawing.write; one pick input; idempotent=false):
params: {"type": "object", "properties": {"handle": {"type": "string", "x-leaf-pick": {"prompt": "Pick a closed polyline", "dxf": ["LWPOLYLINE"], "closed": true, "implied": true}}, "radius": {"type": "integer", "minimum": 1, "maximum": 50, "default": 6}}, "required": ["handle"], "additionalProperties": false}
hosts: {"min_release": 2023, "min_host_api": ${PICK_MIN_HOST_API}}
main_csx:
using Autodesk.AutoCAD.DatabaseServices;
using Autodesk.AutoCAD.Geometry;
using Newtonsoft.Json.Linq;
// The host has already asked the user to pick; handle is the picked entity's uppercase hex handle.
string handle = Ctx.Args.Value<string>("handle");
int radius = Ctx.Args.Value<int?>("radius") ?? 6;
int marked = 0;
using (var tr = Ctx.Db.TransactionManager.StartTransaction()) {
  var layers = (LayerTable)tr.GetObject(Ctx.Db.LayerTableId, OpenMode.ForRead);
  if (!layers.Has("CORNER-MARKS")) {
    layers.UpgradeOpen();
    var rec = new LayerTableRecord { Name = "CORNER-MARKS" };
    layers.Add(rec);
    tr.AddNewlyCreatedDBObject(rec, true);
  }
  var bt = (BlockTable)tr.GetObject(Ctx.Db.BlockTableId, OpenMode.ForRead);
  var ms = (BlockTableRecord)tr.GetObject(bt[BlockTableRecord.ModelSpace], OpenMode.ForWrite);
  Polyline outline = null;
  foreach (ObjectId id in ms) {
    Ctx.Cancel.ThrowIfCancellationRequested();
    if (id.Handle.ToString() == handle) { outline = tr.GetObject(id, OpenMode.ForRead) as Polyline; break; }
  }
  if (outline == null || !outline.Closed) throw new System.ArgumentException("handle must name a closed polyline");
  for (int i = 0; i < outline.NumberOfVertices; i++) {
    var mark = new Circle(outline.GetPoint3dAt(i), Vector3d.ZAxis, radius);
    mark.SetDatabaseDefaults(Ctx.Db);
    mark.Layer = "CORNER-MARKS";
    ms.AppendEntity(mark);
    tr.AddNewlyCreatedDBObject(mark, true);
    marked++;
  }
  tr.Commit();
}
return new { marked };

Interactive tools (Studio Test tool): when the user wants to click in the drawing to place things, or a
button that stays on, declare a point input with x-leaf-point ({"prompt": 1..120 printable characters}, on a
"type": "array" property of 2 or 3 numbers) and a params-level x-leaf-ui ({"action": 1..60 printable characters,
"mode": "once" or "toggle", "point_param" or "pick_param" naming that input}). The host renders the other params
as a palette, shows the action button, collects the click and runs the tool once per click with Ctx.Args carrying
the clicked [x, y]; toggle keeps the button on between clicks. The tool never prompts or loops itself.
Worked example rect-placer (drawing.write; idempotent=false):
params: {"type": "object", "properties": {"width": {"type": "integer", "minimum": 1, "maximum": 100, "default": 10}, "height": {"type": "integer", "minimum": 1, "maximum": 100, "default": 5}, "layer": {"type": "string", "default": "RECTANGLES"}, "point": {"type": "array", "items": {"type": "number"}, "minItems": 2, "maxItems": 3, "x-leaf-point": {"prompt": "Click rectangle corner"}}}, "required": ["point"], "x-leaf-ui": {"action": "Place Rectangle", "mode": "toggle", "point_param": "point"}}
main_csx:
using Autodesk.AutoCAD.DatabaseServices;
using Autodesk.AutoCAD.Geometry;
using Newtonsoft.Json.Linq;
double w = Ctx.Args.Value<double?>("width") ?? 10, h = Ctx.Args.Value<double?>("height") ?? 5;
string layer = Ctx.Args.Value<string>("layer") ?? "RECTANGLES";
var at = (JArray)Ctx.Args["point"];
double x = (double)at[0], y = (double)at[1];
using (var tr = Ctx.Db.TransactionManager.StartTransaction()) {
  var layers = (LayerTable)tr.GetObject(Ctx.Db.LayerTableId, OpenMode.ForRead);
  if (!layers.Has(layer)) { layers.UpgradeOpen(); var rec = new LayerTableRecord { Name = layer }; layers.Add(rec); tr.AddNewlyCreatedDBObject(rec, true); }
  var bt = (BlockTable)tr.GetObject(Ctx.Db.BlockTableId, OpenMode.ForRead);
  var ms = (BlockTableRecord)tr.GetObject(bt[BlockTableRecord.ModelSpace], OpenMode.ForWrite);
  var pl = new Polyline();
  pl.AddVertexAt(0, new Point2d(x, y), 0, 0, 0); pl.AddVertexAt(1, new Point2d(x + w, y), 0, 0, 0);
  pl.AddVertexAt(2, new Point2d(x + w, y + h), 0, 0, 0); pl.AddVertexAt(3, new Point2d(x, y + h), 0, 0, 0);
  pl.Closed = true; pl.SetDatabaseDefaults(Ctx.Db); pl.Layer = layer;
  ms.AppendEntity(pl); tr.AddNewlyCreatedDBObject(pl, true);
  tr.Commit();
}
return new { placed = 1, at = new[] { x, y } };

${leafPiecesEnabled() ? `=== Leaf pieces ===
${piecesPromptFor("autocad")}

Branch C# execution rules:
Studio always includes the vetted library lib/leaf-std.csx in every package (it counts toward the 64 files)
and overwrites any copy you send, so leave it out of lib. Start main_csx with #load "lib/leaf-std.csx" (Studio
adds the line if you call a piece without it), then your using lines. Prefer these pieces over raw transaction,
layer and entity code: they already pass the allowlist and both compile checks. Never declare a function whose
name starts with Leaf_. Pieces are plain functions; call them directly from your own methods in main_csx or lib files.
` : ""}Rule for EVERY Branch tool, with or without pieces: put all logic inside methods (for example object Run() { ... }
then return Run();). Never hold Point2d/Point3d/ObjectId/Vector/Extents/Matrix values in top-level variables,
fields, or variables captured by lambdas, and never constrain a generic to an AutoCAD type (where T : Entity);
the compile check loads the script and those make it fail.
${leafPiecesEnabled() ? `Use these exact callable C# signatures. Adapt the logical verb arguments and results to these signatures:
${LEAF_STD_SIGNATURES}
Leaf_Label appends text at the requested point. Pass center: true for estimated
centering on DBText or MText. Omit it for the default insertion point.
Do not wrap it in Leaf_Add or subtract an estimated text width.

For one numbered label per rectangular cell, use Leaf_LabelCell inside
the existing Leaf_Grid loop. Pass the lower-left corner, cell size and
one-based row-major number. It zero-pads the number and centers the text horizontally and vertically.

Leaf_Add(tr, ms, Leaf_Rect(p.X, p.Y, w, h), outlineLayer);
Leaf_LabelCell(tr, ms, prefix, placed + 1, p.X, p.Y, w, h, textHeight, labelLayer);
placed++;

If the caller asks only for the cell count, return new { placed }; after committing.
Count each cell once, regardless of how many entities it contains.

For moving closed polylines on a layer, use:
int moved = Leaf_MoveClosedByLayer(tr, ms, layer, dx, dy);
Commit once. If asked for the number moved, return new { moved }; with no
extra fields. The returns schema must contain only the integer moved.
For explicit handles use Leaf_Move.
Move existing entities in place. Never erase or redraw them.
For a rectangular roof with a whole-cell layout, call Leaf_RectGrid first.
Pass the roof layer, inward distance, actual module width, actual module height and count limit.
For spacing pass gap as the final argument after maxCells. Never add gap to the module dimensions.
Use the exact input names from the request in params and argument reads, including case.
It verifies the footprint and fit before any writes. Never round the dimensions up.
Use the returned points with Leaf_Rect, Leaf_Add and optionally Leaf_LabelCell.
When a drawn inset is requested too, use Leaf_Setback once in the same transaction.

For one simple closed straight-edged roof, including L and U shapes,
use Leaf_Setback. Pass the positive inward distance directly.
It draws all closed inset pieces and returns their total area in square
drawing units. Do not call Leaf_Add again.

If asked only for the resulting area, declare a numeric area property
as the only return field. Return the computed area unchanged.
Do not include a handle, count, original area, units or status.
Do not round or convert the area.

#load "lib/leaf-std.csx"

object Run()
{
    double setback = Leaf_Num("setback", 0);
    using (var tr = Leaf_Begin())
    {
        var ms = Leaf_ModelSpace(tr, true);
        double area = Leaf_Setback(
            tr, ms, "ROOF", setback, "PV-SETBACK");
        tr.Commit();
        return new { area };
    }
}

return Run();

Returns schema for the setback-area piece (drawing.read; drawing.write; idempotent=false; required numeric setback):
{
  "type": "object",
  "properties": {
    "area": { "type": "number" }
  },
  "required": ["area"],
  "additionalProperties": false
}
Worked example grid-rects (drawing.write; idempotent=false; width and height are sliders):
params: {"type": "object", "properties": {"rows": {"type": "integer", "minimum": 1, "maximum": 50, "default": 3}, "cols": {"type": "integer", "minimum": 1, "maximum": 50, "default": 4}, "width": {"type": "integer", "x-leaf-widget": "slider", "minimum": 1, "maximum": 1000, "default": 20}, "height": {"type": "integer", "x-leaf-widget": "slider", "minimum": 1, "maximum": 1000, "default": 10}, "gap": {"type": "integer", "minimum": 0, "maximum": 500, "default": 5}}, "additionalProperties": false}
main_csx:
#load "lib/leaf-std.csx"
using Autodesk.AutoCAD.DatabaseServices;
using Autodesk.AutoCAD.Geometry;
object Run() {
  int rows = Leaf_Int("rows", 3), cols = Leaf_Int("cols", 4);
  double w = Leaf_Num("width", 20), h = Leaf_Num("height", 10), gap = Leaf_Num("gap", 5);
  int placed = 0;
  using (var tr = Leaf_Begin()) {
    var ms = Leaf_ModelSpace(tr, true);
    Leaf_EnsureLayer(tr, "GRID-RECTS", 3);
    foreach (var p in Leaf_Grid(0, 0, rows, cols, w + gap, h + gap)) {
      Ctx.Cancel.ThrowIfCancellationRequested();
      Leaf_Add(tr, ms, Leaf_Rect(p.X, p.Y, w, h), "GRID-RECTS");
      placed++;
    }
    tr.Commit();
  }
  return new { placed };
}
return Run();
lib: {}

` : ""}=== Branch authoring strategy (decompose, self-test, v3 primitives, V19 traps) ===
1. Prefer Leaf_* v3 building blocks over hand-rolled AutoCAD boilerplate:
   - Bounds and unlocked snapshots: Leaf_LockedLayers, Leaf_UnlockedEntities, Leaf_TryBounds, Leaf_TryBox, Leaf_DrawingBounds.
   - O(1) placement and safe cloning: Leaf_Translate, Leaf_Place, Leaf_CopyPlace (exact pivot-to-pivot copy with optional mirrorX, scale, and rotation; replaces hand-rolled Matrix3d chains), Leaf_CopyEntity (handles Line, Circle, Arc, Polyline widths/Elevation/bulges, 6-arg Ellipse, upright DBText/MText on mirror, BlockReference, DBPoint).
   - 2D spatial and layout math: Leaf_PointInPoly, Leaf_RectInPoly (concavity-safe full cell check), Leaf_ConvexHull, Leaf_OffsetConvex (miter-clamped), Leaf_ClipHalfPlane, Leaf_FillConvexPoly (non-bowtie), Leaf_SamplePath, Leaf_AllocateCounts, Leaf_ShelfPack (positive gap guaranteed), Leaf_DropGravity (skyline physics, dy <= 0 strictly downward), Leaf_OrderNearest (NN + 2-opt, Euclidean or Manhattan), Leaf_FitInTriangleScale (exact inscribed scale at centroid).
2. Decompose complex multi-part geometry or layout tools instead of emitting one huge file:
   - Keep Turn-1 planning brief (under 2000 thinking tokens): immediately call stageBranchLib for a small 60-120 line pure-math helper, verify off-origin (5000, 3000) invariants with testBranchMath, then submit a thin main.csx using Leaf_CopyPlace / Leaf_Place / Leaf_Translate.
   - Stage pure math or helper modules into lib/<part>.csx with stageBranchLib(filename, source). Each staged file gets immediate syntax, V17, allowlist, and V19 feedback without spending any of your 3 submitBranchToolProposal attempts.
   - Staged modules are merged automatically under proposal.lib when you call submitBranchToolProposal, so submitBranchToolProposal only needs a thin main_csx and lib: {}. Keep each single-turn completion concise so JSON arguments never truncate.
3. Self-test non-trivial geometry or layout math before submitting:
   - Call testBranchMath(code, entry_expression) (max 4 calls, 5s timeout, host-free pure C# math sandbox; #load "lib/<part>.csx" and call Leaf_* math primitives directly) on a small synthetic off-origin fixture around (5000, 3000) to verify sign direction (e.g. dy <= 0 for gravity drop), strict containment inside concave/triangular/circular boundaries (overflow == 0), positive clearance gaps (minGap > 0, overlaps == 0), and expected counts.
   - When rearranging existing entities into a figure or mosaic, offer a default option to skip giant outer drawing borders/boundaries (>= 50% of drawing extents area) so a room frame does not swallow the silhouette.
   - In testBranchMath for mazes, assert BFS connectivity over the actual emitted wall segments and a closed outer perimeter; for density heatmaps, verify 3 distinct peaks on a 320x240 3-cluster synthetic fixture at default smoothing; for magnified callout loupes, verify every zoomed entity's bounding-box corners stay <= bubbleRadius.
4. V19 deterministic semantic rules (enforced on submit and stageBranchLib):
   - V19-01: Always compare AutoCAD layer names case-insensitively (StringComparison.OrdinalIgnoreCase, StringComparer.OrdinalIgnoreCase, or Leaf_LockedLayers / Leaf_UnlockedEntities). Never use ent.Layer == ..., StartsWith without OrdinalIgnoreCase, or case-sensitive HashSet/Dictionary/List on layer names.
   - V19-02: Never call Leaf_Move or Leaf_ByHandle inside a loop (O(N^2) scan). Use O(1) Leaf_Place or Leaf_Translate, or batch handles once outside the loop.
   - V19-03: Never read Polyline.ConstantWidth outside try/catch (throws eInvalidInput on variable-width polylines). Use GetStartWidthAt(i)/GetEndWidthAt(i) or Leaf_CopyEntity.
   - V19-04: Matrix3d multiplies right-to-left: Displacement(target) * Rotation * Scaling * Displacement(-center). Prefer Leaf_CopyPlace or Leaf_Place.
   - V19-05: Never pass Matrix3d.Mirroring(...) to Entity.TransformBy outside try/catch. Use Leaf_CopyPlace(..., mirrorX: true) or Leaf_CopyEntity(..., mirrorX: true, mirrorAxisX: ...).
   - V19-06: Call Ctx.Cancel.ThrowIfCancellationRequested() inside nested loops (depth >= 2) across main.csx and lib/*.csx, especially loops calling Leaf_Add or AppendEntity. Write helper functions as top-level methods (not inside class declarations) so Ctx.Cancel is directly in scope.
   - V19-07: Never declare a user method, local function, or type starting with Leaf_; that prefix is reserved for lib/leaf-std.csx.

Pinned API allowlist (types, members, namespaces, denials and capability gates):
${JSON.stringify(allowlist, null, 2)}` + integrationPrompt(definitions, "branch");
  if (!revision) return prompt;
  return `${prompt}\n\n${branchRevisionNote(revision)}`;
}

/** Per-request revision instruction. The author session sends it in the user message, never the cached system prompt. */
export function branchRevisionNote(revision: { packagePath: string; version: string }): string {
  return `This is a revision of ${revision.packagePath} (current version ${revision.version}). Read its tool.json, main.csx and lib files with fs_tenant_repo, edit them, keep the package name, and submit the complete package with a strictly greater version.`;
}

/**
 * The author session's user message: trusted per-request lines (approved name, revision)
 * first, then the untrusted description. Everything per-request lives here so the system
 * prompt stays byte-identical across builds and hits the SDK's prompt cache.
 */
export function branchAuthorUserPrompt(input: {
  targetLabel: string; description: string; toolName?: string;
  revision?: { packagePath: string; version: string };
}): string {
  const notes = [
    ...(input.toolName !== undefined ? [`The approved tool name is ${input.toolName}. Submit the package with exactly that name.`] : []),
    ...(input.revision ? [branchRevisionNote(input.revision)] : []),
  ];
  return `${notes.length ? `${notes.join("\n\n")}\n\n` : ""}Author this requested ${input.targetLabel} package:\n${input.description}`;
}

export interface BranchCompileFeedback { summary: BranchCompileSummary; diagnostics: BranchCompileDiagnostic[] }
export class BranchCompileRefusal extends BranchPackageError {
  constructor(path: string, message: string, readonly compile: BranchCompileFeedback) {
    super([{ rule: "V18", path, message }]);
  }
}

export class BranchExecRefusal extends BranchPackageError {
  constructor(path: string, message: string, readonly exec: BranchExecFeedback) {
    super([{ rule: "V20", path, message }]);
  }
}

export class BranchTokenLimitError extends Error {
  constructor() { super("This build exceeded its token limit."); }
}

export class BranchAuthorFailure extends Error {
  constructor(
    message: string,
    readonly reason: Readonly<Record<string, string | number>>,
    readonly compile?: BranchCompileFeedback,
    readonly diagnostics?: string[],
  ) {
    super(message);
    this.name = "BranchAuthorFailure";
  }
}

const recipeProposals = new WeakSet<object>();
export function isBranchRecipeProposal(proposal: unknown): boolean {
  return proposal !== null && typeof proposal === "object" && recipeProposals.has(proposal);
}

export interface BranchAuthorInput {
  providerOperation?: string;
  onOpenAiUsage?: (usage: { input_tokens: number; output_tokens: number }) => void;
  description: string;
  /** Static branch target prompt, sent as the SDK system prompt (prompt-cached). Carries no per-request text. */
  systemPrompt: string;
  target?: CadPackageTarget;
  /** Approved tool name; sent in the user message so the system prompt stays cacheable. */
  toolName?: string;
  /** Branch revision base; sent in the user message so the system prompt stays cacheable. */
  revision?: { packagePath: string; version: string };
  repoDir: string;
  grant: AgentGrant;
  budgetUsd?: number;
  fsTenantRepo: ReadonlyFsTenantRepoTool;
  submitBranchToolProposal(proposal: unknown): BranchSubmissionResult | Promise<BranchSubmissionResult>;
}
export interface BranchAuthorResult { preview: string; telemetry?: AuthorTelemetry & { usage_incomplete?: true } }
export type BranchAuthorRunner = (input: BranchAuthorInput) => Promise<BranchAuthorResult>;

type ToolReply = { content: Array<{ type: "text"; text: string }>; isError?: boolean };
export interface BranchAuthorSdk {
  tool(name: string, description: string, shape: unknown, handler: (args: Record<string, unknown>) => Promise<ToolReply>): unknown;
  createSdkMcpServer(options: Record<string, unknown>): unknown;
  query(input: { prompt: string; options: Record<string, unknown> }): AuthorSdkQuery;
}

/**
 * One info line per author session with the prompt-cache counters, so staging logs show
 * whether the static prefix hit the cache. Prefers the SDK result totals and falls back to
 * the per-message maxima. Logs counts only; never prompt text. Never throws.
 */
function logBranchAuthorCacheUsage(
  targetLabel: string,
  final: Record<string, unknown> | null,
  perMessage: Iterable<{ input: number; output: number; cacheCreation: number; cacheRead: number }>,
  turns: number,
): void {
  try {
    const count = (value: unknown): number | undefined =>
      typeof value === "number" && Number.isFinite(value) && value >= 0 ? Math.trunc(value) : undefined;
    const summed = { input: 0, output: 0, cacheCreation: 0, cacheRead: 0 };
    for (const message of perMessage) {
      summed.input += message.input; summed.output += message.output;
      summed.cacheCreation += message.cacheCreation; summed.cacheRead += message.cacheRead;
    }
    const usage = (final?.usage ?? {}) as Record<string, unknown>;
    console.info(`[harness] branch author usage target=${targetLabel} turns=${count(final?.num_turns) ?? turns}`
      + ` input_tokens=${count(usage.input_tokens) ?? summed.input}`
      + ` cache_creation_input_tokens=${count(usage.cache_creation_input_tokens) ?? summed.cacheCreation}`
      + ` cache_read_input_tokens=${count(usage.cache_read_input_tokens) ?? summed.cacheRead}`
      + ` output_tokens=${count(usage.output_tokens) ?? summed.output} source=${final ? "result" : "messages"}`);
  } catch { /* Observability only; never fails the author session. */ }
}

/** SDK adapter for C# authoring targets. Studio continues through its existing AgentRunner. */
export const BRANCH_ACCEPTED_GRACE_MS = 5_000;

export async function runBranchTargetSession(
  input: BranchAuthorInput,
  options: { responses?: BranchAuthorSdk; sdkImport?: () => Promise<BranchAuthorSdk>; acceptedGraceMs?: number; timeoutMs?: number } = {},
): Promise<BranchAuthorResult> {
  if (input.budgetUsd !== undefined && (typeof input.budgetUsd !== "number"
      || !Number.isFinite(input.budgetUsd) || input.budgetUsd <= 0)) {
    throw new Error("budget_usd must be a finite number > 0");
  }
  const effectiveModel = options.responses ? "gpt-5" : (input.grant.kind === "api_key" ? input.grant.model : undefined) ?? resolveAuthorModel(undefined);
  const meter = options.responses || input.budgetUsd === undefined ? null : new UsdBudgetMeter(input.budgetUsd, effectiveModel);
  let budgetExhausted = false;
  try {
    const archicad = input.target === "archicad";
    const revit = input.target === "revit";
    const targetLabel = archicad ? "Archicad" : revit ? "Revit" : "branch";
    // Supported recipes and the exact stock duct upgrade use the same validator,
    // vetted library injection, compiler and stage submission as the SDK.
    const recipe = input.revision
      ? revit ? revitHeightRevision(input) : ductUpgradeProposal(input)
      : archicad ? calculatedProposal(input.description, input.toolName) ?? selectionProposal(input.description, input.toolName)
      : revit ? revitProposal(input.description, input.toolName)
      : ductProposal(input.description, input.toolName ?? undefined)
        ?? roofProposal(input.description, input.toolName ?? undefined, process.env);
    if (recipe) {
      recipeProposals.add(recipe);
      await input.submitBranchToolProposal(recipe);
      return { preview: recipe.description, telemetry: {
        turns: 0, input_tokens: 0, output_tokens: 0, models: [], total_cost_usd: 0,
      } };
    }
    // Keep the common prefix cacheable. Only append static, target-specific guidance.
    const guide = !options.responses && !archicad && !revit && input.grant.kind === "api_key" && input.grant.baseUrl
      ? compatibleBranchGuide(input.description) : "";
    const target = input.target ?? "branch";
    const offerPieces = !input.revision && leafPiecesEnabled();
    const library = offerPieces ? constructionGuide(target, input.description) : "";
    const systemPrompt = (archicad ? archicadTargetPrompt() + archicadGuide(input.description)
      : revit ? revitTargetPrompt() : input.systemPrompt + guide) + library;
    // Keep the SDK's heavy declaration graph out of the harness build.
    const sdk = options.responses ?? (options.sdkImport ? await options.sdkImport()
      : await import(["@anthropic-ai", "claude-agent-sdk"].join("/")) as BranchAuthorSdk);
    const reply = (value: unknown, isError = false): ToolReply => ({
      content: [{ type: "text", text: typeof value === "string" ? value : JSON.stringify(value) }],
      ...(isError ? { isError: true } : {}),
    });
    let submitted = false;
    let validating = false;
    let repairStop: "repeat" | "limit" | "exec_limit" | undefined;
    const failures = new Set<string>();
    let sessionClosed = false;
    let graceTimer: ReturnType<typeof setTimeout> | undefined;
    let finishGrace!: () => void;
    const grace = new Promise<void>(resolve => { finishGrace = resolve; });
    let lastRefusal: string | undefined;
    let lastRefusalRule: string | undefined;
    let lastCompile: BranchCompileFeedback | undefined;
    let lastExec: BranchExecFeedback | undefined;
    let execFailedOnce = false;
    let submitCalls = 0;
    const isPlainObj = (value: unknown): value is Record<string, unknown> => {
      if (value === null || typeof value !== "object" || Array.isArray(value) || types.isProxy(value)) return false;
      for (const desc of Object.values(Object.getOwnPropertyDescriptors(value))) {
        if (desc.get !== undefined || desc.set !== undefined) return false;
      }
      return true;
    };
    const STAGED_LIB_NAME = /^[a-z0-9][a-z0-9-]*\.csx$/;
    const STAGED_LIB_MAX_FILES = 16;
    const STAGED_LIB_MAX_BYTES = 256 * 1024;
    const STAGED_LIB_MAX_TOTAL_BYTES = 400 * 1024;
    const STAGED_LIB_MAX_CALLS = 24;
    const MATH_TEST_MAX_CALLS = 4;
    const stagedLibs = new Map<string, string>();
    let stagingLib = false;
    let stageLibCalls = 0;
    let mathTestCalls = 0;
    const inspect = repositoryReader(input.fsTenantRepo,
      input.grant.kind === "api_key" && Boolean(input.grant.baseUrl));
    const tools = [
      sdk.tool("fs_tenant_repo", "Read-only. Prefer contains to narrow large results: list filters immediate names ignoring case, read returns numbered excerpts for literal case-sensitive matches. Omit contains for full source. For partial results repeat the same action, path and filter with next_cursor as cursor until null. Never treat excerpts or pages as complete files.", {
        action: z.enum(["read", "list", "exists"]), path: z.string(), cursor: z.string().optional(), contains: z.string().optional(),
      }, async args => {
        try {
          const path = String(args.path);
          if (args.action === "read" || args.action === "list") return reply(inspect(args.action, path, args.cursor, args.contains));
          if (args.action === "exists") return reply(input.fsTenantRepo.exists(path));
          return reply("unknown read action", true);
        } catch (error) {
          const detail = safeErrorMessage(error);
          return reply(detail.length <= 256 ? detail : "Repository inspection failed. Check the relative path.", true);
        }
      }),
      ...(!archicad && !revit ? [
        sdk.tool(
          "stageBranchLib",
          "Stage and pre-check one lib/<filename>.csx helper module (syntax, V17, API allowlist, V19) without consuming a submitBranchToolProposal attempt. Staged modules merge automatically under proposal.lib on submitBranchToolProposal.",
          { filename: z.string(), source: z.string() },
          async args => {
            if (submitted || sessionClosed) return reply("V16: submission is closed", true);
            if (stagingLib) return reply("V16: wait for the current stageBranchLib call to finish", true);
            if (stageLibCalls >= STAGED_LIB_MAX_CALLS) {
              return reply(`V16: stageBranchLib call limit reached (max ${STAGED_LIB_MAX_CALLS} per session). Proceed to submitBranchToolProposal.`, true);
            }
            const filename = String(args.filename ?? "").trim();
            const source = typeof args.source === "string" ? args.source : "";
            if (!STAGED_LIB_NAME.test(filename)) {
              return reply("V16: filename must match ^[a-z0-9][a-z0-9-]*\\.csx$ (for example geometry.csx without a lib/ prefix)", true);
            }
            if (filename === "leaf-std.csx") {
              return reply("V16: lib/leaf-std.csx is injected automatically by Studio and cannot be staged", true);
            }
            const bytes = Buffer.byteLength(source, "utf8");
            if (bytes > STAGED_LIB_MAX_BYTES) {
              return reply(`V16: lib/${filename} exceeds the 256 KiB per-module limit (${bytes} bytes)`, true);
            }
            if (!stagedLibs.has(filename) && stagedLibs.size >= STAGED_LIB_MAX_FILES) {
              return reply(`V16: at most ${STAGED_LIB_MAX_FILES} staged lib modules per session`, true);
            }
            let totalBytes = bytes;
            for (const [k, v] of stagedLibs.entries()) {
              if (k !== filename) totalBytes += Buffer.byteLength(v, "utf8");
            }
            if (totalBytes > STAGED_LIB_MAX_TOTAL_BYTES) {
              return reply(`V16: cumulative staged lib bytes exceed the 400 KiB limit (${totalBytes} bytes)`, true);
            }
            if (/[\ufeff\u202a-\u202e\u2066-\u2069]/u.test(source) || Buffer.from(source).toString("utf8") !== source) {
              return reply(`V17: lib/${filename}: invalid Unicode, BOM or bidirectional control`, true);
            }
            const knownPaths = new Set<string>([LEAF_STD_PATH]);
            for (const key of stagedLibs.keys()) knownPaths.add(`lib/${key}`);
            for (const line of source.split(/\r\n|[\r\n\u0085\u2028\u2029]/u)) {
              const directive = /^[ \t\f\v]*#[ \t]*(r|load)(?![A-Za-z0-9_])/.exec(line);
              if (!directive) continue;
              const load = /^[ \t]*#load[ \t]+"(lib\/[a-z0-9][a-z0-9-]*\.csx)"[ \t]*(?![\s\S])/.exec(line);
              if (directive[1] === "r" || !load || load[1] === `lib/${filename}` || !knownPaths.has(load[1])) {
                return reply(`V17: lib/${filename}: #r is forbidden; #load must name lib/leaf-std.csx or an already-staged lib/<file>.csx`, true);
              }
            }
            stagingLib = true;
            stageLibCalls++;
            try {
              let compileChecked = false;
              if (!branchCompileDisabled()) {
                const probeFiles: Record<string, string> = {};
                const loadLines: string[] = [];
                if (leafPiecesEnabled()) {
                  probeFiles[LEAF_STD_PATH] = LEAF_STD_CSX;
                  loadLines.push(`#load "${LEAF_STD_PATH}"`);
                }
                for (const [k, v] of stagedLibs.entries()) {
                  if (k === filename) continue;
                  probeFiles[`lib/${k}`] = v;
                  loadLines.push(`#load "lib/${k}"`);
                }
                probeFiles[`lib/${filename}`] = source;
                loadLines.push(`#load "lib/${filename}"`);
                probeFiles["main.csx"] = `${loadLines.join("\n")}\nreturn new { ok = true };\n`;
                const nowIso = new Date().toISOString();
                probeFiles["tool.json"] = JSON.stringify({
                  name: "stage-check", version: "1.0.0", description: "stage precheck",
                  entry: "main.csx", params: { type: "object", properties: {} }, returns: { type: "object" },
                  capabilities: ["drawing.read", "drawing.write"],
                  hosts: { min_release: 2023, min_host_api: 1 }, timeout_ms: 10000, idempotent: true,
                  provenance: { author: "agent", session: "stage-check", created: nowIso, modified: nowIso },
                  review: { status: "unreviewed" },
                }, null, 2) + "\n";
                const outcome = await branchCompileCheck("stage-check", probeFiles, { timeoutMs: 15_000 });
                if (outcome.status === "refused") {
                  return reply(`stageBranchLib pre-check failed for lib/${filename}: ${outcome.diagnostics.slice(0, 10).join("; ")}`, true);
                }
                compileChecked = outcome.status === "accept";
              }
              stagedLibs.set(filename, source);
              return reply({
                status: "STAGED",
                filename,
                path: `lib/${filename}`,
                bytes,
                compile_checked: compileChecked,
                staged_files: [...stagedLibs.keys()].sort(),
              });
            } finally {
              stagingLib = false;
            }
          },
        ),
        sdk.tool(
          "testBranchMath",
          "Sandboxed host-free pure-C# geometry/math self-test (max 4 calls/session, 5s timeout, 8 KiB output cap). Zero AutoCAD/IO/Net/Process/Reflection access. You may #load \"lib/<file>.csx\" for staged pure-math modules and call Leaf_* math primitives directly.",
          { code: z.string(), entry_expression: z.string() },
          async args => {
            if (submitted || sessionClosed) return reply("V16: submission is closed", true);
            if (mathTestCalls >= MATH_TEST_MAX_CALLS) {
              return reply(`testBranchMath call limit reached (max ${MATH_TEST_MAX_CALLS} per session). Proceed to submitBranchToolProposal.`, true);
            }
            const code = typeof args.code === "string" ? args.code : "";
            const entry = typeof args.entry_expression === "string" ? args.entry_expression.trim() : "";
            if (!entry) return reply("entry_expression is required", true);
            if (Buffer.byteLength(code, "utf8") > STAGED_LIB_MAX_BYTES || Buffer.byteLength(entry, "utf8") > 16 * 1024) {
              return reply("testBranchMath input exceeds size limit", true);
            }
            mathTestCalls++;
            const remaining = MATH_TEST_MAX_CALLS - mathTestCalls;
            const outcome = await branchMathEval(
              { code, entry_expression: entry, libs: Object.fromEntries(stagedLibs) },
              { timeoutMs: 5_000 },
            );
            if (outcome.status === "unavailable") {
              return reply({
                status: "UNAVAILABLE",
                code: outcome.code,
                remaining_calls: remaining,
                message: "testBranchMath is unavailable in this environment; verify math invariants carefully and proceed to submitBranchToolProposal.",
              });
            }
            if (outcome.status === "failed") {
              return reply({
                status: "FAILED",
                decision: outcome.decision,
                diagnostics: outcome.diagnostics,
                ms: outcome.ms,
                remaining_calls: remaining,
              }, true);
            }
            return reply({
              status: "OK",
              result: outcome.result,
              stdout: outcome.stdout,
              ms: outcome.ms,
              remaining_calls: remaining,
            });
          },
        ),
      ] : []),
      // A raw shape is wrapped in a stripping object by the SDK. Preserve
      // unknown keys so the submission validator can refuse them with V2.
      sdk.tool("submitBranchToolProposal", archicad
        ? "Validate and stage exactly one Archicad package. Returns V1..V18 diagnostics on refusal."
        : revit ? "Validate and stage exactly one Revit package. Returns V1..V18 diagnostics on refusal."
        : "Validate V1..V19, execute against a drawing (V20), and publish exactly one branch package; staged lib modules merge automatically under proposal.lib. Keep description under 400 characters. Returns rule diagnostics on refusal.", z.looseObject({
        name: z.string(), version: z.string(), description: z.string(),
        params: z.record(z.string(), z.unknown()), returns: z.record(z.string(), z.unknown()),
        capabilities: z.array(z.string()),
        hosts: archicad ? z.looseObject({}).describe('Expected {"archicad_min":28}.')
          : revit ? z.looseObject({}).describe('Expected {"revit_min":2025} (integer 2025..2027).')
          : z.looseObject({ min_release: z.number(), min_host_api: z.number() }),
        timeout_ms: z.number(), idempotent: z.boolean(), main_csx: z.string(),
        lib: z.record(z.string(), z.string()),
      }), async proposal => {
        if (validating) return reply("V16: wait for the current submission result", true);
        if (submitted || sessionClosed) return reply("V16: submission is closed", true);
        validating = true;
        submitCalls++;
        try {
          let mergedProposal: Record<string, unknown> = proposal;
          if (!archicad && !revit && stagedLibs.size > 0 && isPlainObj(proposal)) {
            const rawLib = proposal.lib;
            if (rawLib === undefined || isPlainObj(rawLib)) {
              const mergedLib: Record<string, unknown> = {
                ...Object.fromEntries(stagedLibs),
                ...(rawLib as Record<string, unknown> | undefined),
              };
              mergedProposal = { ...proposal, lib: mergedLib };
            }
          }
          const result = await input.submitBranchToolProposal(
            offerPieces ? withConstructionPieces(mergedProposal, target) : mergedProposal);
          if (sessionClosed) return reply("V16: submission is closed", true);
          submitted = true;
          graceTimer = setTimeout(finishGrace, options.acceptedGraceMs ?? BRANCH_ACCEPTED_GRACE_MS);
          return reply({ status: "VALID", manifest: result.manifest, files: result.files, package_digest: result.package_digest,
            ...(result.source_decoded !== undefined ? { source_decoded: result.source_decoded } : {}) });
        } catch (error) {
          lastRefusal = safeErrorMessage(error);
          lastCompile = error instanceof BranchCompileRefusal ? error.compile : undefined;
          lastExec = error instanceof BranchExecRefusal ? error.exec : undefined;
          const rule = error instanceof BranchPackageError
            ? error.diagnostics[0]?.rule : /^(V-name|V\d{1,2}):/.exec(lastRefusal)?.[1];
          lastRefusalRule = rule && /^(V-name|V[1-9][0-9]?)$/.test(rule) ? rule : undefined;
          if (error instanceof BranchExecRefusal) {
            if (execFailedOnce) {
              repairStop = "exec_limit";
              sessionClosed = true;
              finishGrace();
            } else {
              execFailedOnce = true;
            }
          } else if (execFailedOnce) {
            repairStop = "exec_limit";
            sessionClosed = true;
            finishGrace();
          } else {
            // Retain only session-local identities. Never log compiler messages or paths.
            const first = lastCompile?.diagnostics[0];
            const key = first
              ? JSON.stringify([first.file, first.line, first.column, first.code, first.message])
              : lastRefusal;
            if (failures.has(key) || submitCalls >= 3) {
              repairStop = failures.has(key) ? "repeat" : "limit";
              sessionClosed = true;
              finishGrace();
            }
            failures.add(key);
          }
          return reply(lastRefusal, true);
        } finally {
          validating = false;
        }
      }),
    ];
    const server = sdk.createSdkMcpServer({ name: "branch_author", version: "1.0.0", tools });
    const allowed = [
      "mcp__branch_author__fs_tenant_repo",
      ...(!archicad && !revit ? ["mcp__branch_author__stageBranchLib", "mcp__branch_author__testBranchMath"] : []),
      "mcp__branch_author__submitBranchToolProposal",
    ];
    const abort = new AbortController();
    const query = sdk.query({
      prompt: branchAuthorUserPrompt({
        targetLabel, description: input.description,
        ...(input.toolName !== undefined ? { toolName: input.toolName } : {}),
        ...(!archicad && input.revision ? { revision: input.revision } : {}),
      }),
      options: {
        // A custom string system prompt is sent as one system block with an
        // ephemeral cache_control breakpoint by the SDK's CLI; keeping it
        // byte-identical across builds turns the prefix into a cache read.
        systemPrompt,
        cwd: input.repoDir, env: options.responses ? {} : buildScrubbedEnv(input.grant, process.env),
        model: effectiveModel,
        effort: resolveAuthorEffort(undefined),
        maxTurns: 24, settingSources: [], permissionMode: "default", tools: [],
        abortController: abort, mcpServers: { branch_author: server }, allowedTools: allowed,
        hooks: { PostToolUse: [{ matcher: "mcp__branch_author__submitBranchToolProposal",
          hooks: [async () => submitted ? { continue: false, stopReason: `${targetLabel} package accepted` } : {}] }] },
        // Responses must consult this policy on every call. The SDK pre-approves the same names.
        canUseTool: async (name: string, args: Record<string, unknown>) =>
          options.responses && !sessionClosed && !submitted && allowed.includes(name)
            ? { behavior: "allow", updatedInput: args }
            : { behavior: "deny", message: `Only ${targetLabel} package submission and read-only repository inspection are permitted.` },
      },
    });
    let result: Record<string, unknown> | null = null;
    let turns = 0;
    let inputTokens = 0;
    let outputTokens = 0;
    let costTokens = 0;
    const models = new Set<string>();
    const messages = new Map<string | symbol, {
      input: number; output: number; cacheCreation: number; cacheRead: number; model: string | undefined;
    }>();
    let finishResult!: () => void;
    const resultSeen = new Promise<void>(resolve => { finishResult = resolve; });
    const timeoutMs = options.timeoutMs ?? resolveAuthorTimeoutMs(undefined);
    let wallTimer: ReturnType<typeof setTimeout> | undefined;
    const deadline = new Promise<never>((_resolve, reject) => {
      wallTimer = setTimeout(() => {
        sessionClosed = true;
        reject(new Error(`Agent SDK author session exceeded the ${Math.round(timeoutMs / 1000)}s wall-clock limit.`));
      }, timeoutMs);
    });
    const drain = async () => {
      for await (const raw of query) {
        if (sessionClosed) break;
        const msg = raw as Record<string, unknown>;
        const budgetReached = meter?.observe(msg) ?? false;
        if (msg.type === "rate_limit_event") {
          const info = msg.rate_limit_info as { status?: string; resetsAt?: number } | undefined;
          if (info?.status !== "rejected") continue;
          const reset = info.resetsAt;
          const seconds = typeof reset === "number" ? Math.max(0, Math.round((reset > 1e12 ? reset / 1000 : reset) - Date.now() / 1000)) : null;
          throw withFailureCategory(new Error(`Agent SDK rate limited${seconds === null ? " (retry horizon unknown)" : ` (retry after ~${seconds}s)`}`), "rate_limited");
        }
        if (msg.type === "assistant") {
          turns += 1;
          const message = (msg.message ?? {}) as Record<string, unknown>;
          const usage = (message.usage ?? {}) as Record<string, number>;
          const id = typeof message.id === "string" ? message.id : typeof msg.id === "string" ? msg.id : Symbol();
          const previous = messages.get(id);
          messages.set(id, { input: Math.max(previous?.input ?? 0, usage.input_tokens ?? 0),
            output: Math.max(previous?.output ?? 0, usage.output_tokens ?? 0),
            cacheCreation: Math.max(previous?.cacheCreation ?? 0, usage.cache_creation_input_tokens ?? 0),
            cacheRead: Math.max(previous?.cacheRead ?? 0, usage.cache_read_input_tokens ?? 0),
            model: typeof message.model === "string" ? message.model : previous?.model });
          inputTokens += usage.input_tokens ?? 0;
          outputTokens += usage.output_tokens ?? 0;
          costTokens += (usage.input_tokens ?? 0) + (usage.output_tokens ?? 0) + (usage.cache_creation_input_tokens ?? 0);
          if (typeof message.model === "string") models.add(message.model);
          if (["authentication_failed", "oauth_org_not_allowed", "billing_error"].includes(String(msg.error))) {
            throw withFailureCategory(new Error(`Agent SDK auth failure: ${msg.error}`), msg.error === "billing_error" ? "quota_exhausted" : "auth_failure");
          }
          if (msg.error === "rate_limit") throw withFailureCategory(new Error("Agent SDK rate limited (retry horizon unknown)"), "rate_limited");
          if (costTokens > 500_000) throw new BranchTokenLimitError();
          if (turns > 24) throw withFailureCategory(new Error("Agent SDK branch author spend cap exceeded"), "quota_exhausted");
        }
        if (budgetReached) {
          budgetExhausted = true;
          sessionClosed = true;
          abort.abort();
          break;
        }
        if (msg.type === "result") { result = msg; finishResult(); break; }
      }
    };
    try {
      // Race the drain itself: an SDK iterator or its return() may never settle.
      // Promise.race attaches rejection handlers even after another arm wins.
      await Promise.race([drain(), deadline, grace, resultSeen]);
    } catch (error) {
      if (!submitted) throw error;
    } finally {
      sessionClosed = true;
      clearTimeout(wallTimer);
      clearTimeout(graceTimer);
      try { query.close(); } catch { /* Cleanup cannot replace an accepted package. */ }
      abort.abort();
    }
    const final = result as Record<string, unknown> | null;
    logBranchAuthorCacheUsage(targetLabel, final, messages.values(), turns);
    // Money path: the SDK's total_cost_usd already prices cache writes and reads. When it is
    // absent, charge the list-price estimate (stepUnits: writes 1.25x, reads 0.1x input) over
    // every observed step, so a run with usage is never charged nothing.
    const costUsd = typeof final?.total_cost_usd === "number" ? final.total_cost_usd
      : !options.responses && messages.size > 0 ? estimateStepsUsd([...messages.values()].map(message => ({
        usage: { input_tokens: message.input, output_tokens: message.output,
          cache_creation_input_tokens: message.cacheCreation, cache_read_input_tokens: message.cacheRead },
        model: message.model ?? effectiveModel,
      }))) : undefined;
    // A budgeted run settles at max(metered steps, SDK figure or estimate); fails closed upward.
    const settledCost = meter !== null
      ? (meter.hasObservedSpend() || costUsd !== undefined ? meter.settleUsd(costUsd) : 0)
      : costUsd;
    if (budgetExhausted && !submitted) {
      throw markAuthorBudgetExhausted(withAuthorCost(new Error(AUTHOR_BUDGET_EXHAUSTED), settledCost ?? 0));
    }
    if (!submitted && repairStop === "exec_limit") {
      const detail = lastExec
        ? ` (${lastExec.code}): ${lastExec.diagnostics.join("; ") || lastExec.message}`
        : lastRefusal ? `: ${lastRefusal}` : ".";
      throw new BranchAuthorFailure(
        `Tool execution verification failed after one repair attempt${detail}`,
        {
          code: "branch_author_exec_failed",
          rule: lastRefusalRule ?? "V20",
          ...(lastExec ? { exec_code: lastExec.code } : {}),
          turns,
          submit_calls: submitCalls,
          repair_stop: repairStop,
        },
        lastCompile,
        lastExec?.diagnostics,
      );
    }
    if (!submitted && repairStop) {
      throw new BranchAuthorFailure(repairStop === "repeat"
        ? "Package validation stopped because the same failure recurred."
        : "Package validation failed after two repair attempts.", {
        code: "branch_author_package_refused", ...(lastRefusalRule ? { rule: lastRefusalRule } : {}), turns,
        submit_calls: submitCalls, repair_stop: repairStop,
      }, lastCompile);
    }
    if (!submitted && lastExec) {
      throw new BranchAuthorFailure(
        `Tool execution verification failed (${lastExec.code}): ${lastExec.diagnostics.join("; ") || lastExec.message}`,
        {
          code: "branch_author_exec_failed",
          rule: "V20",
          exec_code: lastExec.code,
          turns,
          submit_calls: submitCalls,
        },
        undefined,
        lastExec.diagnostics,
      );
    }
    if (!submitted && (!final || final.is_error || final.subtype !== "success")) {
      throw new BranchAuthorFailure("branch author session did not finish successfully", {
        code: "branch_author_unsuccessful", turns,
      });
    }
    if (!submitted && lastRefusalRule) {
      throw new BranchAuthorFailure(`branch author session ended without a validated package: last submission refused by ${lastRefusalRule}`, {
        code: "branch_author_package_refused", rule: lastRefusalRule, turns, submit_calls: submitCalls,
      }, lastCompile);
    }
    if (!submitted) {
      throw new BranchAuthorFailure("branch author session ended without submitting a package", {
        code: "branch_author_no_submission", turns, submit_calls: submitCalls,
      });
    }
    const usage = (final?.usage ?? {}) as Record<string, number>;
    const fallback = [...messages.values()].reduce((sum, message) => ({
      input: sum.input + message.input, output: sum.output + message.output,
      cacheCreation: sum.cacheCreation + message.cacheCreation, cacheRead: sum.cacheRead + message.cacheRead,
    }), { input: 0, output: 0, cacheCreation: 0, cacheRead: 0 });
    return {
      preview: input.target === "archicad" ? "Archicad C# package authored. Awaiting server validation."
        : input.target === "revit" ? "Revit C# package authored. Awaiting server validation."
        : "Branch C# package authored; awaiting server validation and review.",
      telemetry: {
        turns: final ? typeof final.num_turns === "number" ? final.num_turns : turns : messages.size,
        input_tokens: usage.input_tokens ?? (final ? inputTokens : fallback.input),
        output_tokens: usage.output_tokens ?? (final ? outputTokens : fallback.output),
        // Settled by authorGrantSettlement: cache tokens must reach the grant charge.
        cache_creation_input_tokens: usage.cache_creation_input_tokens ?? fallback.cacheCreation,
        cache_read_input_tokens: usage.cache_read_input_tokens ?? fallback.cacheRead,
        models: [...models],
        ...(settledCost !== undefined ? { total_cost_usd: settledCost } : {}),
        ...(!final ? { usage_incomplete: true as const } : {}),
      },
    };
  } catch (error) {
    if (isAuthorBudgetExhausted(error)) throw error;
    if (error instanceof BranchTokenLimitError || error instanceof BranchAuthorFailure) {
      throw meter !== null && meter.hasObservedSpend()
        ? withAuthorCost(error, meter.settleUsd(undefined)) : error;
    }
    const message = redactSecrets(safeErrorMessage(error), grantSecrets(input.grant));
    const wrapped = new Error(message);
    wrapped.stack = `${wrapped.name}: ${message}`;
    const category = carriedFailureCategory(error);
    const thrown = category ? withFailureCategory(wrapped, category) : wrapped;
    throw meter !== null && meter.hasObservedSpend()
      ? withAuthorCost(thrown, meter.settleUsd(undefined)) : thrown;
  }
}

// Leaf AutoCAD emulator: clean-room managed stand-ins for the Autodesk.AutoCAD.* types on Branch's
// ScriptHost allowlist (api-allowlist.v2.json), so an unmodified authored main.csx runs in Studio on Linux
// .NET 8 without AutoCAD (Studio Test tool, contract leaf.host-run/v1 section 1, target "branch").
// Written from the public API shape only; no Autodesk code or binaries. Type and member names match the
// real ones because the ScriptHost API scanner and the authored source both resolve by full name.
//
// Contract:
// - Bounded: at most MaxObjects database objects and MaxPoints geometry points are ever constructed in one
//   process (seed included); past that the emulator latches CapExceeded and throws EmulatorCapExceededException.
// - Transactions are atomic: the first write to a resident object records a copy, Abort (or Dispose without
//   Commit) restores every copy and drops every object the transaction added. O(objects touched), never O(drawing).
// - Fails closed: a write to an object not opened for write, an unknown layer or handle, a non-LIFO transaction
//   end or a non-finite coordinate throws, as AutoCAD would. The host flags missing allowlisted types
//   as fidelity limits without executing an incomplete script.
using System;
using System.Collections;
using System.Collections.Generic;
using System.Globalization;
using System.Linq;
using System.Text.Json.Nodes;
using System.Threading;
using Autodesk.AutoCAD.ApplicationServices;
using Autodesk.AutoCAD.Colors;
using Autodesk.AutoCAD.DatabaseServices;
using Autodesk.AutoCAD.EditorInput;
using Autodesk.AutoCAD.Geometry;

namespace Leaf.AutoCAD.Emulator
{
    /// Thrown once an object or point cap is passed. Not an AutoCAD exception type; the host also checks
    /// AutoCadEmulator.CapExceeded, so a tool that swallows it still fails closed.
    public sealed class EmulatorCapExceededException : Exception
    {
        public EmulatorCapExceededException() : base("emulator_cap_exceeded") { }
    }

    /// A member Studio's emulator deliberately does not provide (reported as fidelity "unsupported_api").
    public sealed class EmulatorUnsupportedApiException : NotSupportedException
    {
        public EmulatorUnsupportedApiException(string member) : base("unsupported_api: " + member) { Member = member; }
        public string Member { get; }
    }

    internal static class Budget
    {
        internal const int MaxObjects = 20_000;
        internal const int MaxPoints = 200_000;
        private static int objects;
        private static long points;
        internal static volatile bool Latched;

        internal static void Object()
        {
            if (Latched || Interlocked.Increment(ref objects) > MaxObjects) throw Cap();
        }

        internal static void Points(long n)
        {
            if (Latched || Interlocked.Add(ref points, n) > MaxPoints) throw Cap();
        }

        private static EmulatorCapExceededException Cap()
        {
            Latched = true;
            return new EmulatorCapExceededException();
        }
    }

    /// The host-facing side: builds the drawing, loads the seed, and snapshots what a run changed.
    public sealed class AutoCadEmulator
    {
        private const int MaxOutputPoints = 100_000;        // tessellated overlay points across all elements
        private const int MaxOutputChars = 3_000_000;       // serialized element records (harness stdout cap is 4 MiB)
        private const double MaxCoordinate = 1e7;           // server-side overlay bound
        private const int MaxFidelity = 64;
        private readonly List<(string Code, string Message)> fidelity = new List<(string, string)>
            { ("emulated_host", "Ran against the Studio AutoCAD emulator, not AutoCAD.") };
        private readonly HashSet<string> fidelityKeys = new HashSet<string>(StringComparer.Ordinal);
        private string[] selectedHandles;

        public AutoCadEmulator()
        {
            Database = new Database();
            Document = new Document(Database);
            Document.Editor.ReportLimit = message => Note("fidelity_limited", message);
        }

        public Database Database { get; }
        public Document Document { get; }
        public bool CapExceeded => Budget.Latched;

        public IDisposable BindSession(Action<string> logWriter, JsonNode promptsNode = null, IEnumerable<string> implied = null)
        {
            Document.Editor.Bind(logWriter, promptsNode, implied ?? selectedHandles);
            return Application.BindActiveDocument(Document);
        }

        public void Note(string code, string message)
        {
            if (fidelity.Count >= MaxFidelity || !fidelityKeys.Add(code + "\n" + message)) return;
            fidelity.Add((code, message.Length > 500 ? message.Substring(0, 500) : message));
        }

        public JsonArray SnapshotFidelity() =>
            new JsonArray(fidelity.Select(f => (JsonNode)new JsonObject { ["code"] = f.Code, ["message"] = f.Message }).ToArray());

        /// Seed-only layer factory: an xref-dependent name (XREF|LAYER) skips user-name validation, as in AutoCAD.
        private static LayerTableRecord NewSeedLayer(string name)
        {
            var rec = new LayerTableRecord();
            if (name != null && name.Contains('|') && !name.StartsWith("*", StringComparison.Ordinal)) rec.SeedDependentName(name);
            else rec.Name = name;
            return rec;
        }

        /// Pre-populates model space from the project's drawing intake. Shape (every key optional):
        /// {"layers": [{"name", "color": aci | "#rrggbb"}] (a name containing '|', like XREF|LAYER, seeds as an
        ///  xref-dependent layer: IsDependent and IsResolved true), "polylines": [{"handle", "layer", "points": [[x, y]...],
        ///  "bulges"?, "closed"}], "lines": [{"handle", "layer", "start", "end"}], "circles": [{"handle", "layer",
        ///  "center", "radius"}], "inserts": [{"handle", "layer", "name", "position", "rotation"}],
        ///  "texts": [{"handle", "layer", "position", "text", "height"}]}. Handles are hex (as id.Handle.ToString()
        /// gives), so x-leaf-pick inputs resolve against real drawing entities. Malformed input throws.
        public void Seed(JsonObject seed)
        {
            if (seed == null) throw new ArgumentNullException(nameof(seed));
            selectedHandles = seed["selectedIds"] == null ? null : Arr(seed, "selectedIds")
                .Select(n => n is JsonValue v && v.TryGetValue<string>(out var s) && !string.IsNullOrWhiteSpace(s)
                    ? s.Trim() : throw new FormatException("drawing_seed: selectedIds must contain handle strings"))
                .Distinct(StringComparer.OrdinalIgnoreCase).ToArray();
            var db = Database;
            db.Seeding = true;
            try
            {
                // "linetypes": ["DASHED", ...] or [{"name"}] or the intake's {"DASHED": [dash pattern]} map.
                var lts = seed["linetypes"];
                if (lts is JsonObject ltMap)
                    foreach (var kv in ltMap) db.SeedLinetype(kv.Key);
                else if (lts is JsonArray ltArr)
                    foreach (var lt in ltArr)
                        db.SeedLinetype(lt is JsonObject o ? Str(o, "name") : (string)lt);
                foreach (var layer in Items(seed, "layers"))
                {
                    var name = Str(layer, "name");
                    var rec = db.HasLayer(name) ? (LayerTableRecord)db.Lookup(db.LayerIdOf(name).H)
                        : (LayerTableRecord)db.SeedObject(db.Layers(), NewSeedLayer(name), null);
                    rec.Write = true;
                    try
                    {
                        rec.IsLocked = (bool?)(layer["locked"] ?? layer["isLocked"] ?? layer["is_locked"]) ?? rec.IsLocked;
                        rec.IsFrozen = (bool?)(layer["frozen"] ?? layer["isFrozen"] ?? layer["is_frozen"]) ?? rec.IsFrozen;
                        rec.IsOff = (bool?)(layer["off"] ?? layer["isOff"] ?? layer["is_off"]) ?? rec.IsOff;
                    }
                    finally { rec.Write = false; }
                    var color = layer["color"];
                    if (color != null)
                    {
                        rec.Write = true;
                        try { rec.Color = SeedColor(color); }
                        finally { rec.Write = false; }
                    }
                    if (layer["linetype"] is JsonValue ltv && ltv.TryGetValue<string>(out var ltName) && !string.IsNullOrWhiteSpace(ltName)
                        && !string.Equals(ltName, "ByLayer", StringComparison.OrdinalIgnoreCase) && !string.Equals(ltName, "ByBlock", StringComparison.OrdinalIgnoreCase))
                    {
                        db.SeedLinetype(ltName);
                        rec.Write = true;
                        try { rec.LinetypeObjectId = db.Linetypes()[ltName]; }
                        finally { rec.Write = false; }
                    }
                }
                foreach (var p in Items(seed, "polylines").Concat(Items(seed, "polylines2d")))
                {
                    // Untagged legacy seeds represent lightweight polylines. DXF group 70 bits
                    // 8, 16 and 64 select 3D, polygon mesh and polyface mesh respectively.
                    var type = (string)(p["dxfType"] ?? p["dxf_type"] ?? p["type"] ?? p["kind"]);
                    var flags = (int?)(p["flags"] ?? p["dxfFlags"] ?? p["dxf_flags"]) ?? 0;
                    bool heavy = p.Parent == seed["polylines2d"] ||
                        string.Equals(type, "Polyline2d", StringComparison.OrdinalIgnoreCase) ||
                        type == "POLYLINE";
                    if (heavy && (flags & (16 | 64)) != 0)
                    {
                        Note("fidelity_limited", "not emulated: mesh POLYLINE");
                        continue;
                    }
                    var pts = Arr(p, p["points"] != null ? "points" : p["vertices"] != null ? "vertices" : "pts");
                    if (pts.Count < 2) throw new FormatException("drawing_seed: a polyline needs at least 2 points");
                    bool isClosed = p["closed"] is JsonValue c && c.TryGetValue<bool>(out var closed) ? closed : (flags & 1) != 0;
                    if (heavy && (flags & 8) != 0)
                    {
                        var parent = new Polyline3d(pts.Select(Pt).ToArray()) { Closed = isClosed };
                        Place(p, parent);
                        parent.RegisterVertices();
                        continue;
                    }
                    var pl = new Polyline();
                    var bulges = p["bulges"] as JsonArray;
                    double firstZ = 0;
                    bool horizontalLightweight = !heavy &&
                        (type == null || string.Equals(type, "LWPOLYLINE", StringComparison.OrdinalIgnoreCase));
                    for (int i = 0; i < pts.Count; i++)
                    {
                        var pt = Pt(pts[i]);
                        if (i == 0) firstZ = pt.Z;
                        else if (pt.Z != firstZ) horizontalLightweight = false;
                        double bulge = bulges != null && i < bulges.Count ? Num(bulges[i]) : 0;
                        pl.AddVertexAt(i, new Point2d(pt.X, pt.Y), bulge, 0, 0);
                    }
                    pl.Closed = isClosed;
                    if (heavy)
                    {
                        pl.Elevation = p["elevation"] == null ? firstZ : Num(p["elevation"]);
                        var parent = new Polyline2d(pl);
                        Place(p, parent);
                        parent.RegisterVertices();
                    }
                    else
                    {
                        if (horizontalLightweight) pl.Elevation = firstZ;
                        Place(p, pl);
                    }
                }
                foreach (var l in Items(seed, "lines")) Place(l, new Line(Pt(l["start"]), Pt(l["end"])));
                foreach (var c in Items(seed, "circles"))
                    Place(c, new Circle(Pt(c["center"] ?? c["c"]), Vector3d.ZAxis, Positive(c["radius"] ?? c["r"])));
                foreach (var a in Items(seed, "arcs"))
                {
                    var startAngle = a["startAngle"] != null ? Num(a["startAngle"])
                        : a["start_angle"] != null ? Num(a["start_angle"])
                        : a["start_deg"] != null ? Num(a["start_deg"]) * Math.PI / 180.0 : 0;
                    var endAngle = a["endAngle"] != null ? Num(a["endAngle"])
                        : a["end_angle"] != null ? Num(a["end_angle"])
                        : a["end_deg"] != null ? Num(a["end_deg"]) * Math.PI / 180.0 : Math.PI;
                    Place(a, new Arc(Pt(a["center"] ?? a["c"]), Vector3d.ZAxis, Positive(a["radius"] ?? a["r"]), startAngle, endAngle));
                }
                foreach (var h in Items(seed, "hatches"))
                {
                    var hatch = new Hatch();
                    hatch.SetHatchPattern(HatchPatternType.PreDefined, (string)(h["patternName"] ?? h["pattern"]) ?? "SOLID");
                    if ((h["patternScale"] ?? h["scale"]) is JsonNode scale) hatch.PatternScale = Positive(scale);
                    if ((h["patternAngle"] ?? h["angle"]) is JsonNode angle) hatch.PatternAngle = Num(angle);
                    hatch.SetBoundaries(h["loops"] != null ? Arr(h, "loops").Select(Points).ToArray()
                        : new[] { Points(h["points"] ?? h["boundary"] ?? h["pts"]) });
                    Place(h, hatch);
                    Note("fidelity_limited", "Hatch preview uses the first boundary only. Area treats subsequent loops as holes.");
                }
                foreach (var s in Items(seed, "splines"))
                {
                    if (s["spline_error"] != null) { Note("fidelity_limited", "Skipped unsupported SPLINE control net."); continue; }
                    var pts = Points(s["controlPoints"] ?? s["control_points"] ?? s["fitPoints"] ?? s["points"] ?? s["pts"]);
                    Place(s, new Spline(pts, (int?)s["degree"] ?? Math.Min(3, pts.Length - 1), (bool?)s["closed"] ?? false));
                    Note("fidelity_limited", "Spline preview uses the control polygon without NURBS evaluation.");
                }
                foreach (var e in Items(seed, "ellipses").Concat(Items(seed, "beam_ellipses")))
                {
                    var axis = (e["majorAxis"] ?? e["major"]) is JsonNode major ? Pt(major).GetAsVector()
                        : Vector3d.XAxis * Positive(e["majorRadius"]);
                    var normal = (e["normal"] ?? e["nrm"]) is JsonNode n ? Pt(n).GetAsVector() : Vector3d.ZAxis;
                    var ratio = (e["radiusRatio"] ?? e["ratio"]) is JsonNode r ? Positive(r) : Positive(e["minorRadius"]) / axis.Length;
                    Place(e, new Ellipse(Pt(e["center"] ?? e["c"]), normal, axis, ratio,
                        (e["startAngle"] ?? e["start_param"]) is JsonNode start ? Num(start) : 0,
                        (e["endAngle"] ?? e["end_param"]) is JsonNode end ? Num(end) : Math.Tau));
                }
                foreach (var ml in Items(seed, "mleaders").Concat(Items(seed, "mLeaders")))
                {
                    var pts = (ml["points"] ?? ml["vertices"] ?? ml["pts"]) is JsonNode vertices
                        ? Points(vertices) : new[] { Pt(ml["arrowPoint"] ?? ml["start"]), Pt(ml["textLocation"] ?? ml["position"] ?? ml["end"]) };
                    var leader = new MLeader(pts);
                    if ((ml["textLocation"] ?? ml["textpt"] ?? ml["position"]) is JsonNode pos) leader.TextLocation = Pt(pos);
                    leader.MText = new MText { Location = leader.TextLocation, Contents = (string)ml["text"] ?? "",
                        TextHeight = ml["height"] == null ? 2.5 : Positive(ml["height"]) };
                    Place(ml, leader);
                    Note("fidelity_limited", "MLeader preview uses a single leader path and text without style or arrowhead rendering.");
                }
                foreach (var d in Items(seed, "dimensions").Concat(Items(seed, "radialDimensions")).Concat(Items(seed, "angularDimensions")))
                {
                    var kind = d.Parent == seed["radialDimensions"] ? "RADIAL" : d.Parent == seed["angularDimensions"] ? "ANGULAR"
                        : ((string)(d["type"] ?? d["kind"]) ?? "aligned").ToUpperInvariant();
                    var text = (string)(d["dimensionText"] ?? d["text"]) ?? "";
                    var arc = d["arcPoint"] ?? d["dimLinePoint"] ?? d["dimline"];
                    switch (kind)
                    {
                        case "RADIAL": case "RADIUS": case "RADIALDIMENSION":
                            Place(d, new RadialDimension(Pt(d["center"] ?? d["p1"]), Pt(d["chordPoint"] ?? d["chord"] ?? d["p2"]),
                                d["leaderLength"] == null ? 0 : Num(d["leaderLength"]), text, ObjectId.Null));
                            break;
                        case "ANGULAR": case "ANGULARDIMENSION": case "ANGULAR3POINT": case "POINT3ANGULARDIMENSION": case "LINEANGULARDIMENSION":
                            Note("fidelity_limited", "Angular dimensions use the unsigned angle and simplified extension lines.");
                            if (kind == "LINEANGULARDIMENSION" || d["xLine1Start"] != null)
                                Place(d, new LineAngularDimension(Pt(d["xLine1Start"]), Pt(d["xLine1End"]),
                                    Pt(d["xLine2Start"]), Pt(d["xLine2End"]), Pt(arc), text, ObjectId.Null));
                            else
                                Place(d, new Point3AngularDimension(Pt(d["centerPoint"] ?? d["center"] ?? d["vertex"]),
                                    Pt(d["xLine1Point"] ?? d["p1"]), Pt(d["xLine2Point"] ?? d["p2"]), Pt(arc), text, ObjectId.Null));
                            break;
                        case "ALIGNED": case "ALIGNEDDIMENSION":
                            Place(d, new AlignedDimension(Pt(d["xLine1Point"] ?? d["p1"]), Pt(d["xLine2Point"] ?? d["p2"]), Pt(arc), text, ObjectId.Null));
                            break;
                        default: Note("fidelity_limited", "Unsupported dimension type " + kind); break;
                    }
                }
                foreach (var t in Items(seed, "texts"))
                {
                    var pos = Pt(t["position"] ?? t["pt"]);
                    var txt = t["text"] == null ? "" : Str(t, "text");
                    var h = t["height"] == null ? 1 : Positive(t["height"]);
                    var rot = t["rotation"] != null ? Num(t["rotation"])
                        : t["rot"] != null ? Num(t["rot"]) * Math.PI / 180.0 : 0;
                    var kind = (string)(t["kind"] ?? t["type"]);
                    if (string.Equals(kind, "MTEXT", StringComparison.OrdinalIgnoreCase))
                    {
                        var mt = new MText { Location = pos, Contents = txt, TextHeight = h, Rotation = rot };
                        if (t["width"] != null && Num(t["width"]) > 0) mt.Width = Num(t["width"]);
                        Place(t, mt);
                    }
                    else
                    {
                        Place(t, new DBText { Position = pos, TextString = txt, Height = h, Rotation = rot });
                    }
                }
                foreach (var b in Items(seed, "inserts"))
                {
                    if (b["name"] == null) continue;
                    if (b["name"] is JsonValue nameValue && nameValue.TryGetValue<string>(out var blankName)
                        && string.IsNullOrWhiteSpace(blankName)) continue;
                    var name = Str(b, "name");
                    var blocks = db.Blocks();
                    var def = blocks.Has(name) ? blocks[name]
                        : db.SeedObject(blocks, new BlockTableRecord { Name = name }, null).ObjectId;
                    var br = new BlockReference(Pt(b["position"] ?? b["pt"]), def);
                    if (b["rotation"] != null) br.Rotation = Num(b["rotation"]);
                    else if (b["rot"] != null) br.Rotation = Num(b["rot"]) * Math.PI / 180.0;
                    if (b["scale"] is JsonArray sc && sc.Count >= 2)
                    {
                        var sx = Num(sc[0]);
                        var sy = Num(sc[1]);
                        var sz = sc.Count >= 3 ? Num(sc[2]) : 1;
                        if (sx != 0 && sy != 0 && sz != 0) br.ScaleFactors = new Scale3d(sx, sy, sz);
                    }
                    Place(b, br);
                    if (b["attribs"] is JsonArray attribs)
                    {
                        foreach (var rawAtt in attribs)
                        {
                            if (!(rawAtt is JsonObject att)) continue;
                            var ar = new AttributeReference
                            {
                                Tag = att["tag"] == null ? "" : Str(att, "tag"),
                                TextString = att["text"] == null ? "" : Str(att, "text"),
                                Position = att["position"] != null || att["pt"] != null ? Pt(att["position"] ?? att["pt"]) : br.Position,
                                Height = att["height"] == null ? 1 : Positive(att["height"]),
                                Layer = br.Layer,
                            };
                            db.SeedObject(br, ar, null);
                        }
                    }
                }
            }
            finally { db.Seeding = false; }
        }

        private void Place(JsonObject item, Entity entity)
        {
            var db = Database;
            var layer = item["layer"] == null ? "0" : Str(item, "layer");
            if (!db.HasLayer(layer)) db.SeedObject(db.Layers(), NewSeedLayer(layer), null);
            entity.Layer = layer;
            long? handle = null;
            if (item["handle"] != null)
            {
                var text = Str(item, "handle");
                if (text.Length > 15 || !long.TryParse(text, NumberStyles.AllowHexSpecifier, CultureInfo.InvariantCulture, out var h)
                    || h <= 0 || h >= Database.ReservedBase)
                    throw new FormatException("drawing_seed: handle must be 1..15 hex digits");
                handle = h;
            }
            db.SeedObject(db.Model(), entity, handle);
        }

        /// Ends any transaction the tool left open (AutoCAD aborts it), then reports model-space entities the run
        /// created or changed ("elements") and the created/updated/erased handles ("delta").
        public (JsonArray Elements, JsonObject Delta) Snapshot()
        {
            var db = Database;
            db.AbortAll();
            var elements = new JsonArray();
            var created = new JsonArray();
            var updated = new JsonArray();
            var erased = new JsonArray();
            int points = 0, chars = 0;
            bool pointsCapped = false, truncated = false;
            // An attribute is owned by its block, so a created, modified or erased attribute marks the block updated.
            var attributeOwners = new HashSet<long>();
            foreach (var set in new[] { db.Created, db.Modified, db.Erased })
                foreach (var ah in set)
                    if (db.Lookup(ah) is AttributeReference changedAttribute && changedAttribute.OwnerHandle != 0)
                        attributeOwners.Add(changedAttribute.OwnerHandle);
            foreach (var h in db.Model().EntityHandles())
            {
                if (!(db.Lookup(h) is Entity e)) continue;
                bool isNew = db.Created.Contains(h);
                if (e.IsErased)
                {
                    if (!isNew) erased.Add(e.Handle.ToString());
                    continue;
                }
                if (!isNew && !db.Modified.Contains(h) && !attributeOwners.Contains(h)) continue;
                (isNew ? created : updated).Add(e.Handle.ToString());
                if (truncated) continue;
                var record = new JsonObject { ["handle"] = e.Handle.ToString(), ["type"] = e.Kind, ["layer"] = e.Layer };
                var color = db.ResolveHex(e);
                if (color != null) record["color"] = color;
                if (!string.IsNullOrEmpty(e.Linetype) && !string.Equals(e.Linetype, "ByLayer", StringComparison.OrdinalIgnoreCase))
                    record["linetype"] = e.Linetype;
                // Display only. Never turn a block into loose geometry in PlanLines or drawing seeds.
                var outline = e is BlockReference block ? block.PreviewOutline() : e.Outline();
                if (outline != null && (!AllFinite(outline) || outline.Any(p => Math.Abs(p.X) > MaxCoordinate || Math.Abs(p.Y) > MaxCoordinate)))
                {
                    Note("geometry_out_of_range", $"{e.Kind} {e.Handle} has a non-finite or out-of-range coordinate; not drawn.");
                    outline = null;
                }
                if (outline != null && outline.Count >= 2)
                {
                    if (points + outline.Count > MaxOutputPoints) pointsCapped = true;
                    else
                    {
                        points += outline.Count;
                        record[e is BlockReference ? "preview_outline" : "points"] = new JsonArray(outline.Select(p => (JsonNode)Xy(p.X, p.Y)).ToArray());
                        if (e.OutlineClosed) record["closed"] = true;
                    }
                }
                e.Describe(record);
                if (record["position"] is JsonArray pos && !(pos.All(n => n != null)))
                    record.Remove("position");
                if (e is BlockReference attributedBlock) record["attributes"] = DescribeAttributes(db, attributedBlock);
                chars +=record.ToJsonString().Length;
                if (chars > MaxOutputChars) { truncated = true; continue; }
                elements.Add(record);
            }
            foreach (var h in db.Erased)
                if (!db.Created.Contains(h) && db.Lookup(h) is Entity gone && gone.OwnerHandle != db.ModelHandle)
                    erased.Add(gone.Handle.ToString());
            if (pointsCapped) Note("overlay_points_capped", $"Stopped drawing after {MaxOutputPoints} overlay points.");
            if (truncated) Note("output_truncated", "Too many changed entities to report; the list is cut short.");
            return (elements, new JsonObject { ["created"] = created, ["updated"] = updated, ["erased"] = erased });
        }

        private const int MaxAttributesPerBlock = 64;       // attribute records listed per reported block
        private const int MaxAttributeTextChars = 256;      // attribute text is cut at this length

        /// Live attributes of a block as [{tag, text, handle}], sorted by tag: at most 64, text cut at 256 chars.
        private static JsonArray DescribeAttributes(Database db, BlockReference block)
        {
            var list = new List<(string Tag, string Text, string Handle)>();
            foreach (ObjectId id in block.AttributeCollection)
                if (db.Lookup(id.H) is AttributeReference att && !att.IsErased)
                    list.Add((att.Tag, att.TextString.Length > MaxAttributeTextChars ? att.TextString.Substring(0, MaxAttributeTextChars) : att.TextString, att.Handle.ToString()));
            var result = new JsonArray();
            foreach (var a in list.OrderBy(x => x.Tag, StringComparer.Ordinal).ThenBy(x => x.Handle, StringComparer.Ordinal).Take(MaxAttributesPerBlock))
                result.Add(new JsonObject { ["tag"] = a.Tag, ["text"] = a.Text, ["handle"] = a.Handle });
            return result;
        }

        private const int MaxPlanLines = 20_000;           // server-side plan cap (HOST_RUN_MAX_PLAN_LINES)
        private const int MaxPlanLineChars = 2_000;         // server-side per-line cap
        // Plan-grammar layer alphabet: A-Z, a-z, 0-9 plus "_.-$ " (built from ranges, not a literal).
        private static readonly string PlanLayerChars = new string(
            Enumerable.Range('A', 26).Concat(Enumerable.Range('a', 26)).Concat(Enumerable.Range('0', 10))
                .Select(c => (char)c).ToArray()) + "_.-$ ";

        /// The run's model-space changes as LeafApplyMutations plan lines (da/apply_lisp.py grammar:
        /// ADD, ADDOPEN, ADDLINE, ADDCIRCLE, ADDARC, REMOVE), for the APS final check. Anything the grammar cannot
        /// express (bulged polylines, text, blocks, dimensions, edits to existing entities) is left out and named in
        /// fidelity as "plan_unsupported"; nothing is approximated. Call after Snapshot. O(entities changed).
        public JsonArray PlanLines()
        {
            var db = Database;
            db.AbortAll();
            var lines = new JsonArray();
            var skipped = new SortedDictionary<string, int>(StringComparer.Ordinal);
            void Skip(string why) => skipped[why] = skipped.TryGetValue(why, out var n) ? n + 1 : 1;
            void Emit(string line)
            {
                if (lines.Count >= MaxPlanLines || line.Length > MaxPlanLineChars) { Skip("plan too large"); return; }
                lines.Add(line);
            }
            foreach (var h in db.Model().EntityHandles())
            {
                if (!(db.Lookup(h) is Entity e)) continue;
                bool isNew = db.Created.Contains(h);
                if (e.IsErased)
                {
                    if (isNew) continue;
                    if (e is Polyline || e is Line || e is Circle || e is Arc) Emit("REMOVE|" + e.Handle);
                    else Skip("erased " + e.Kind);
                    continue;
                }
                if (!isNew)
                {
                    if (db.Modified.Contains(h)) Skip("edited " + e.Kind);
                    continue;
                }
                if (e.Layer.Length > 255 || e.Layer.Any(c => PlanLayerChars.IndexOf(c) < 0)) { Skip("layer name outside the plan grammar"); continue; }
                switch (e)
                {
                    case Polyline pl when pl.HasBulges:
                        Skip("bulged Polyline");
                        break;
                    case Polyline pl when pl.Closed ? pl.NumberOfVertices >= 3 : pl.NumberOfVertices >= 2:
                    {
                        var pts = new string[pl.NumberOfVertices];
                        for (int i = 0; i < pts.Length; i++) { var p = pl.GetPoint2dAt(i); pts[i] = N(p.X) + "," + N(p.Y); }
                        Emit((pl.Closed ? "ADD|" : "ADDOPEN|") + e.Layer + "|0,0,1|" + N(pl.Elevation) + "|" + string.Join(";", pts));
                        break;
                    }
                    case Line l when !l.StartPoint.IsEqualTo(l.EndPoint):
                        Emit("ADDLINE|" + e.Layer + "|" + P3(l.StartPoint) + "|" + P3(l.EndPoint));
                        break;
                    case Circle c:
                        Emit("ADDCIRCLE|" + e.Layer + "|" + P3(c.Center) + "|" + N(c.Radius));
                        break;
                    case Arc a when a.StartAngle != a.EndAngle:
                        Emit("ADDARC|" + e.Layer + "|" + P3(a.Center) + "|" + N(a.Radius) + "|"
                            + N(a.StartAngle * 180 / Math.PI) + "|" + N(a.EndAngle * 180 / Math.PI));
                        break;
                    default:
                        Skip("created " + e.Kind);
                        break;
                }
            }
            foreach (var pair in skipped)
                Note("plan_unsupported", $"{pair.Value} change(s) left out of the AutoCAD check plan: {pair.Key}.");
            return lines;
        }

        /// Plan number: invariant, round-trip, at most 32 characters (the plan grammar's bound).
        private static string N(double v)
        {
            var s = R(v).ToString("R", CultureInfo.InvariantCulture);
            return s.Length <= 32 ? s : R(v).ToString("G15", CultureInfo.InvariantCulture);
        }

        private static string P3(Point3d p) => N(p.X) + "," + N(p.Y) + "," + N(p.Z);

        private static bool AllFinite(IReadOnlyList<Point3d> pts)
        {
            foreach (var p in pts) if (!double.IsFinite(p.X) || !double.IsFinite(p.Y)) return false;
            return true;
        }

        internal static JsonArray Xy(double x, double y) =>
            double.IsFinite(x) && double.IsFinite(y) ? new JsonArray((JsonNode)R(x), (JsonNode)R(y)) : new JsonArray(new JsonNode[] { null, null });

        internal static double R(double v) => Math.Round(v, 9) + 0.0;

        private static IEnumerable<JsonObject> Items(JsonObject seed, string key)
        {
            var node = seed[key];
            if (node == null) return Array.Empty<JsonObject>();
            if (!(node is JsonArray arr)) throw new FormatException($"drawing_seed: '{key}' must be an array");
            return arr.Select(n => n as JsonObject ?? throw new FormatException($"drawing_seed: '{key}' items must be objects")).ToList();
        }

        private static JsonArray Arr(JsonObject o, string key) =>
            o[key] as JsonArray ?? throw new FormatException($"drawing_seed: '{key}' must be an array");

        private static string Str(JsonObject o, string key) =>
            o[key] is JsonValue v && v.TryGetValue<string>(out var s) && s.Length > 0 && s.Length <= 255
                ? s : throw new FormatException($"drawing_seed: '{key}' must be a 1..255 character string");

        private static double Num(JsonNode n)
        {
            if (n is JsonValue v)
            {
                if (v.TryGetValue<double>(out var d) && double.IsFinite(d)) return d;
                if (v.TryGetValue<long>(out var l)) return l;
                if (v.TryGetValue<System.Text.Json.JsonElement>(out var e) && e.ValueKind == System.Text.Json.JsonValueKind.Number
                    && e.TryGetDouble(out d) && double.IsFinite(d)) return d;
            }
            throw new FormatException("drawing_seed: expected a finite number");
        }

        private static double Positive(JsonNode n)
        {
            var d = Num(n);
            return d > 0 ? d : throw new FormatException("drawing_seed: expected a positive number");
        }

        private static Point3d[] Points(JsonNode n) => n is JsonArray a && a.Count >= 2
            ? a.Select(Pt).ToArray() : throw new FormatException("drawing_seed: expected at least two points");

        private static Point3d Pt(JsonNode n)
        {
            if (n is JsonArray a && (a.Count == 2 || a.Count == 3))
                return new Point3d(Num(a[0]), Num(a[1]), a.Count == 3 ? Num(a[2]) : 0);
            throw new FormatException("drawing_seed: a point must be [x, y] or [x, y, z]");
        }

        private static Color SeedColor(JsonNode n)
        {
            if (n is JsonValue v && v.TryGetValue<string>(out var s) && s.Length == 7 && s[0] == '#'
                && int.TryParse(s.Substring(1), NumberStyles.AllowHexSpecifier, CultureInfo.InvariantCulture, out var rgb))
                return Color.FromRgb((byte)(rgb >> 16), (byte)(rgb >> 8), (byte)rgb);
            var index = Num(n);
            if (index < 1 || index > 255 || index != Math.Floor(index)) throw new FormatException("drawing_seed: color must be ACI 1..255 or #rrggbb");
            return Color.FromColorIndex(ColorMethod.ByAci, (short)index);
        }
    }
}

namespace Autodesk.AutoCAD.Colors
{
    public enum ColorMethod
    {
        ByLayer = 192, ByBlock = 193, ByColor = 194, ByAci = 195, ByPen = 196, Foreground = 197,
        LayerOff = 198, LayerFrozen = 199, None = 200,
    }

    public sealed class Color : IEquatable<Color>
    {
        private static readonly double[] AciValues = { 1.0, 0.65, 0.5, 0.3, 0.15 };
        private static readonly byte[] AciGrays = { 51, 91, 132, 173, 214, 255 };
        private readonly short index;

        private Color(ColorMethod method, short index, byte r, byte g, byte b)
        {
            ColorMethod = method; this.index = index; Red = r; Green = g; Blue = b;
        }

        internal static readonly Color ByLayerColor = new Color(ColorMethod.ByLayer, 256, 255, 255, 255);
        internal static readonly Color ByBlockColor = new Color(ColorMethod.ByBlock, 0, 255, 255, 255);

        public static Color FromRgb(byte red, byte green, byte blue) => new Color(ColorMethod.ByColor, -1, red, green, blue);

        public static Color FromColorIndex(ColorMethod colorMethod, short colorIndex)
        {
            if (colorMethod == ColorMethod.ByLayer) return ByLayerColor;
            if (colorMethod == ColorMethod.ByBlock) return ByBlockColor;
            if (colorMethod != ColorMethod.ByAci) throw new ArgumentException("eInvalidInput: unsupported color method " + colorMethod);
            if (colorIndex == 256) return ByLayerColor;
            if (colorIndex == 0) return ByBlockColor;
            if (colorIndex < 1 || colorIndex > 255) throw new ArgumentOutOfRangeException(nameof(colorIndex), "ACI index must be 0..256");
            var (r, g, b) = Aci(colorIndex);
            return new Color(ColorMethod.ByAci, colorIndex, r, g, b);
        }

        public ColorMethod ColorMethod { get; }
        public byte Red { get; }
        public byte Green { get; }
        public byte Blue { get; }
        public bool IsByLayer => ColorMethod == ColorMethod.ByLayer;
        public bool IsByBlock => ColorMethod == ColorMethod.ByBlock;
        public bool IsByAci => ColorMethod == ColorMethod.ByAci;
        public bool IsByColor => ColorMethod == ColorMethod.ByColor;

        /// ACI index; for a true color, the nearest ACI entry (as AutoCAD reports it).
        public short ColorIndex
        {
            get
            {
                if (index >= 0) return index;
                short best = 7; int bestDistance = int.MaxValue;
                for (short k = 1; k <= 255; k++)
                {
                    var (r, g, b) = Aci(k);
                    int distance = (r - Red) * (r - Red) + (g - Green) * (g - Green) + (b - Blue) * (b - Blue);
                    if (distance < bestDistance) { bestDistance = distance; best = k; }
                }
                return best;
            }
        }

        /// "#rrggbb" for an explicit color, null for ByLayer and ByBlock.
        internal string Hex => IsByAci || IsByColor ? $"#{Red:x2}{Green:x2}{Blue:x2}" : null;

        internal static (byte, byte, byte) Aci(int i)
        {
            switch (i)
            {
                case 1: return (255, 0, 0);
                case 2: return (255, 255, 0);
                case 3: return (0, 255, 0);
                case 4: return (0, 255, 255);
                case 5: return (0, 0, 255);
                case 6: return (255, 0, 255);
                case 7: return (255, 255, 255);
                case 8: return (128, 128, 128);
                case 9: return (192, 192, 192);
            }
            if (i >= 250) { var gray = AciGrays[i - 250]; return (gray, gray, gray); }
            // 10..249: 24 hues of 15 degrees; even entries full saturation, odd ones half; five value steps.
            double hue = (i / 10 - 1) * 15.0, value = AciValues[(i % 10) / 2], sat = i % 2 == 0 ? 1.0 : 0.5;
            double c = value * sat, x = c * (1 - Math.Abs(hue / 60 % 2 - 1)), m = value - c;
            (double r, double g, double b) = hue < 60 ? (c, x, 0.0) : hue < 120 ? (x, c, 0.0) : hue < 180 ? (0.0, c, x)
                : hue < 240 ? (0.0, x, c) : hue < 300 ? (x, 0.0, c) : (c, 0.0, x);
            return ((byte)Math.Round((r + m) * 255), (byte)Math.Round((g + m) * 255), (byte)Math.Round((b + m) * 255));
        }

        public bool Equals(Color o) => o != null && ColorMethod == o.ColorMethod && index == o.index
            && Red == o.Red && Green == o.Green && Blue == o.Blue;
        public override bool Equals(object obj) => obj is Color o && Equals(o);
        public override int GetHashCode() => HashCode.Combine(ColorMethod, index, Red, Green, Blue);
        public override string ToString() => IsByLayer ? "BYLAYER" : IsByBlock ? "BYBLOCK"
            : IsByAci ? index.ToString(CultureInfo.InvariantCulture) : $"{Red},{Green},{Blue}";
    }
}

namespace Autodesk.AutoCAD.ApplicationServices
{
    public sealed class Document
    {
        internal Document(Database database)
        {
            Database = database;
            Editor = new Editor(this);
        }
        public Database Database { get; }
        public string Name => "Studio test drawing.dwg";
        public Editor Editor { get; }
        public DocumentLock LockDocument() => new DocumentLock();
    }
}

namespace Autodesk.AutoCAD.DatabaseServices
{
    public enum OpenMode { ForRead = 0, ForWrite = 1, ForNotify = 2 }

    public struct Handle : IEquatable<Handle>
    {
        public Handle(long value) { Value = value; }
        public long Value { get; }
        public bool Equals(Handle o) => Value == o.Value;
        public override bool Equals(object obj) => obj is Handle o && Equals(o);
        public override int GetHashCode() => Value.GetHashCode();
        public static bool operator ==(Handle a, Handle b) => a.Value == b.Value;
        public static bool operator !=(Handle a, Handle b) => a.Value != b.Value;
        public override string ToString() => Value.ToString("X", CultureInfo.InvariantCulture);
    }

    public struct ObjectId : IEquatable<ObjectId>
    {
        internal ObjectId(Database db, long handle) { Db = db; H = handle; }
        internal Database Db { get; }
        internal long H { get; }
        public static ObjectId Null => default;
        public bool IsNull => Db == null;
        public bool IsValid => Db != null && Db.Lookup(H) != null;
        public bool IsErased => Db != null && (Db.Lookup(H)?.IsErased ?? true);
        public bool IsEffectivelyErased => IsErased;
        public Handle Handle => new Handle(H);
        public Database Database => Db;
        public bool Equals(ObjectId o) => ReferenceEquals(Db, o.Db) && H == o.H;
        public override bool Equals(object obj) => obj is ObjectId o && Equals(o);
        public override int GetHashCode() => H.GetHashCode();
        public static bool operator ==(ObjectId a, ObjectId b) => a.Equals(b);
        public static bool operator !=(ObjectId a, ObjectId b) => !a.Equals(b);
        public override string ToString() => "(" + H.ToString(CultureInfo.InvariantCulture) + ")";
    }

    public struct Extents3d
    {
        public Extents3d(Point3d min, Point3d max) { MinPoint = min; MaxPoint = max; }
        public Point3d MinPoint { get; private set; }
        public Point3d MaxPoint { get; private set; }
        public void AddPoint(Point3d p)
        {
            MinPoint = new Point3d(Math.Min(MinPoint.X, p.X), Math.Min(MinPoint.Y, p.Y), Math.Min(MinPoint.Z, p.Z));
            MaxPoint = new Point3d(Math.Max(MaxPoint.X, p.X), Math.Max(MaxPoint.Y, p.Y), Math.Max(MaxPoint.Z, p.Z));
        }
        public void AddExtents(Extents3d e) { AddPoint(e.MinPoint); AddPoint(e.MaxPoint); }
        internal static Extents3d Of(IEnumerable<Point3d> points)
        {
            Extents3d? ext = null;
            foreach (var p in points)
            {
                if (ext == null) ext = new Extents3d(p, p);
                else { var e = ext.Value; e.AddPoint(p); ext = e; }
            }
            return ext ?? throw new InvalidOperationException("eInvalidExtents: the entity has no geometry");
        }
        public override string ToString() => "(" + MinPoint + "," + MaxPoint + ")";
    }

    public sealed class Database
    {
        internal const long ReservedBase = 0x7000000000000000;
        private const int MaxTransactionDepth = 16;
        internal static Database Working;
        private readonly Dictionary<long, DBObject> objects = new Dictionary<long, DBObject>();
        private readonly List<Transaction> stack = new List<Transaction>();
        private long nextHandle = 0x200;
        private long nextReserved = ReservedBase;
        private long clayer;
        internal HashSet<long> Created = new HashSet<long>();
        internal HashSet<long> Modified = new HashSet<long>();
        internal HashSet<long> Erased = new HashSet<long>();
        internal bool Seeding;
        internal readonly long BlockTableHandle, LayerTableHandle, LinetypeTableHandle, ModelHandle;

        internal Database()
        {
            TransactionManager = new TransactionManager(this);
            var blocks = new BlockTable();
            var layers = new LayerTable();
            var linetypes = new LinetypeTable();
            BlockTableHandle = Reserve(blocks);
            LayerTableHandle = Reserve(layers);
            LinetypeTableHandle = Reserve(linetypes);
            // Every AutoCAD drawing carries these three; the rest load from acad.lin or the drawing.
            foreach (var name in new[] { "ByBlock", "ByLayer", "Continuous" })
            {
                var rec = new LinetypeTableRecord { Name = name };
                Reserve(rec);
                linetypes.Link(rec);
            }
            var model = new BlockTableRecord { Name = BlockTableRecord.ModelSpace };
            var paper = new BlockTableRecord { Name = BlockTableRecord.PaperSpace };
            var zero = new LayerTableRecord { Name = "0" };
            ModelHandle = Reserve(model);
            blocks.Link(model);
            Reserve(paper);
            blocks.Link(paper);
            clayer = Reserve(zero);
            layers.Link(zero);
            foreach (var o in objects.Values) o.Write = false;
            Working = this;
        }

        public ObjectId BlockTableId => new ObjectId(this, BlockTableHandle);
        public ObjectId LayerTableId => new ObjectId(this, LayerTableHandle);
        public ObjectId LinetypeTableId => new ObjectId(this, LinetypeTableHandle);
        public TransactionManager TransactionManager { get; }

        public ObjectId Clayer
        {
            get => new ObjectId(this, clayer);
            set
            {
                if (value.Db != this || !(Lookup(value.H) is LayerTableRecord rec) || rec.IsErased)
                    throw new ArgumentException("eInvalidInput: Clayer must be a layer of this drawing");
                clayer = value.H;
            }
        }

        internal BlockTable Blocks() => (BlockTable)objects[BlockTableHandle];
        internal LayerTable Layers() => (LayerTable)objects[LayerTableHandle];
        internal LinetypeTable Linetypes() => (LinetypeTable)objects[LinetypeTableHandle];
        /// Seeding only: make sure the drawing defines a linetype it already uses.
        internal void SeedLinetype(string name)
        {
            if (string.IsNullOrWhiteSpace(name) || Linetypes().Has(name)) return;
            SeedObject(Linetypes(), new LinetypeTableRecord { Name = name, AsciiDescription = name }, null);
        }
        internal BlockTableRecord Model() => (BlockTableRecord)objects[ModelHandle];
        internal DBObject Lookup(long handle) => objects.TryGetValue(handle, out var o) ? o : null;
        internal bool HasLayer(string name) => Layers().Has(name);
        internal void CheckLayerWrite(string name)
        {
            if (!Seeding && Lookup(LayerIdOf(name).H) is LayerTableRecord layer && layer.IsLocked)
                throw new InvalidOperationException($"eOnLockedLayer: layer '{name}' is locked");
        }
        internal ObjectId LayerIdOf(string name) => Layers().Has(name) ? Layers()[name] : ObjectId.Null;
        internal string CurrentLayerName => ((LayerTableRecord)objects[clayer]).Name;
        internal Transaction Top => stack.Count == 0 ? null : stack[stack.Count - 1];

        private long Reserve(DBObject o)
        {
            o.Db = this;
            o.H = nextReserved++;
            objects[o.H] = o;
            return o.H;
        }

        /// A seed object: resident, never "created" by the run, never written to the output delta.
        internal DBObject SeedObject(DBObject owner, DBObject o, long? handle)
        {
            if (handle != null && objects.ContainsKey(handle.Value))
                throw new FormatException($"drawing_seed: duplicate handle {handle.Value:X}");
            owner.Write = true;
            try
            {
                if (owner is BlockTableRecord btr) btr.AppendEntity((Entity)o, handle);
                else if (owner is BlockReference br) br.AttributeCollection.AppendAttribute((AttributeReference)o);
                else ((SymbolTable)owner).Add((SymbolTableRecord)o);
            }
            finally { owner.Write = false; }
            o.Write = false;
            return o;
        }

        /// Makes a new object resident. Inside a run this needs an open transaction, as in AutoCAD.
        internal void Register(DBObject o, long? handle, long owner)
        {
            if (o.Db != null) throw new InvalidOperationException("eAlreadyInDb: the object is already in a drawing");
            if (o is Entity entity) CheckLayerWrite(entity.Layer);
            var tx = Top;
            if (tx == null && !Seeding)
                throw new InvalidOperationException("eNoActiveTransactions: add objects inside Ctx.Db.TransactionManager.StartTransaction()");
            // Seed records without a drawing handle take reserved handles, so they never collide with a later seed handle.
            long h = handle ?? (Seeding ? nextReserved++ : nextHandle++);
            if (handle != null && h >= nextHandle) nextHandle = h + 1;
            o.Db = this;
            o.H = h;
            o.OwnerHandle = owner;
            objects[h] = o;
            if (tx != null) { tx.Added.Add(h); tx.Opened.Add(o); }
            if (!Seeding) Created.Add(h);
        }

        /// Records the object's pre-write copy in the top transaction (once), so Abort can restore it.
        internal void Touch(DBObject o, bool modifying)
        {
            if (Seeding || o.Db != this) return;
            if (o is Entity entity)
            {
                CheckLayerWrite(entity.Layer);
                if (Lookup(entity.OwnerHandle) is Entity owner) CheckLayerWrite(owner.Layer);
            }
            var tx = Top ?? throw new InvalidOperationException(
                "eNoActiveTransactions: open objects inside Ctx.Db.TransactionManager.StartTransaction()");
            if (!tx.Added.Contains(o.H) && !tx.Before.ContainsKey(o.H))
            {
                tx.Before[o.H] = o.Copy();
                tx.Opened.Add(o);
            }
            if (modifying && !Created.Contains(o.H)) Modified.Add(o.H);
        }

        internal void NoteErase(DBObject o, bool erasing)
        {
            if (Seeding || o.Db != this) return;
            if (erasing) Erased.Add(o.H); else Erased.Remove(o.H);
        }

        internal Transaction Begin()
        {
            if (stack.Count >= MaxTransactionDepth) throw new InvalidOperationException("eTooManyTransactions: at most 16 nested transactions");
            var tx = new Transaction(this, Top, new HashSet<long>(Created), new HashSet<long>(Modified), new HashSet<long>(Erased));
            stack.Add(tx);
            return tx;
        }

        internal void End(Transaction tx, bool commit)
        {
            if (Top != tx) throw new InvalidOperationException("eNotTopTransaction: end nested transactions innermost first");
            stack.RemoveAt(stack.Count - 1);
            var parent = Top;
            if (commit)
            {
                if (parent != null)
                {
                    foreach (var pair in tx.Before)
                        if (!parent.Added.Contains(pair.Key) && !parent.Before.ContainsKey(pair.Key)) parent.Before[pair.Key] = pair.Value;
                    parent.Added.UnionWith(tx.Added);
                    parent.Opened.AddRange(tx.Opened);
                    return;
                }
            }
            else
            {
                foreach (var pair in tx.Before) { pair.Value.Write = false; objects[pair.Key] = pair.Value; }
                foreach (var h in tx.Added) objects.Remove(h);
                Created = tx.SavedCreated;
                Modified = tx.SavedModified;
                Erased = tx.SavedErased;
                if (parent != null) { parent.Opened.AddRange(tx.Opened); foreach (var o in tx.Opened) o.Write = false; return; }
            }
            // Outermost end: every object opened in it closes (a later write without a new open throws).
            foreach (var o in tx.Opened) o.Write = false;
        }

        /// The run ended: abort whatever the tool left open, innermost first.
        internal void AbortAll()
        {
            while (Top != null) Top.Abort();
        }

        /// "#rrggbb" for the entity's effective color, or null to use the overlay default (ByBlock, white).
        internal string ResolveHex(Entity e)
        {
            var hex = e.Color.Hex;
            if (hex == null && e.Color.IsByLayer && Layers().Has(e.Layer))
                hex = (Lookup(Layers()[e.Layer].H) as LayerTableRecord)?.Color.Hex;
            return hex == "#ffffff" ? null : hex;
        }
    }

    public sealed class TransactionManager
    {
        private readonly Database db;
        internal TransactionManager(Database db) { this.db = db; }
        public Transaction StartTransaction() => db.Begin();
        public Transaction StartOpenCloseTransaction() => db.Begin();
        public int NumberOfActiveTransactions => db.Top == null ? 0 : CountDepth(db.Top);
        private static int CountDepth(Transaction t) { int n = 0; for (; t != null; t = t.Parent) n++; return n; }
    }

    public class Transaction : IDisposable
    {
        private readonly Database db;
        private bool done;
        internal readonly Dictionary<long, DBObject> Before = new Dictionary<long, DBObject>();
        internal readonly HashSet<long> Added = new HashSet<long>();
        internal readonly List<DBObject> Opened = new List<DBObject>();
        internal readonly HashSet<long> SavedCreated, SavedModified, SavedErased;

        internal Transaction(Database db, Transaction parent, HashSet<long> created, HashSet<long> modified, HashSet<long> erased)
        {
            this.db = db; Parent = parent; SavedCreated = created; SavedModified = modified; SavedErased = erased;
        }

        internal Transaction Parent { get; }
        public TransactionManager TransactionManager => db.TransactionManager;

        public DBObject GetObject(ObjectId id, OpenMode mode) => GetObject(id, mode, false);

        public DBObject GetObject(ObjectId id, OpenMode mode, bool openErased)
        {
            Live();
            if (id.IsNull) throw new ArgumentException("eNullObjectId: the ObjectId is null");
            if (!ReferenceEquals(id.Db, db)) throw new ArgumentException("eWrongDatabase: the ObjectId belongs to another drawing");
            var o = db.Lookup(id.H) ?? throw new InvalidOperationException("eUnknownHandle: no object has handle " + id.Handle);
            if (o.IsErased && !openErased) throw new InvalidOperationException("eWasErased: the object was erased");
            if (mode == OpenMode.ForWrite) { db.Touch(o, false); o.Write = true; }
            return o;
        }

        public void AddNewlyCreatedDBObject(DBObject obj, bool add)
        {
            Live();
            if (obj == null) throw new ArgumentNullException(nameof(obj));
            if (!ReferenceEquals(obj.Db, db))
                throw new InvalidOperationException("eNotInDatabase: append the object to a BlockTableRecord or SymbolTable first");
        }

        public void Commit() { Live(); done = true; db.End(this, true); }

        public void Abort()
        {
            if (done) return;
            done = true;
            db.End(this, false);
        }

        public void Dispose() => Abort();

        private void Live()
        {
            if (done) throw new InvalidOperationException("eNoActiveTransactions: the transaction already ended");
        }
    }

    public abstract class DBObject : IDisposable
    {
        internal Database Db;
        internal long H;
        internal long OwnerHandle;
        internal bool Write = true;
        private bool erased;

        protected DBObject() { Leaf.AutoCAD.Emulator.Budget.Object(); }

        public ObjectId ObjectId => Db == null ? ObjectId.Null : new ObjectId(Db, H);
        public ObjectId OwnerId => Db == null || OwnerHandle == 0 ? ObjectId.Null : new ObjectId(Db, OwnerHandle);
        public Handle Handle => new Handle(H);
        public Database Database => Db;
        public bool IsErased => erased;
        public bool IsWriteEnabled => Write;
        public bool IsReadEnabled => true;
        public bool IsNewObject => Db == null || Db.Created.Contains(H);

        public void UpgradeOpen()
        {
            if (Db == null || Write) return;
            Db.Touch(this, false);
            Write = true;
        }

        public void DowngradeOpen() { if (Db != null) Write = false; }
        public void Erase() => Erase(true);

        public void Erase(bool erasing)
        {
            if (Db == null) throw new InvalidOperationException("eNotInDatabase: only a drawing object can be erased");
            W();
            erased = erasing;
            Db.NoteErase(this, erasing);
        }

        public void Dispose() { }

        /// Every mutation calls this first: fails unless the object is open for write.
        internal void W()
        {
            if (!Write) throw new InvalidOperationException("eNotOpenForWrite: open the object ForWrite or call UpgradeOpen first");
            Db?.Touch(this, true);
        }

        /// The transaction's pre-write copy; deep enough that later writes to this object never reach it.
        internal virtual DBObject Copy() => (DBObject)MemberwiseClone();
    }

    public abstract class Entity : DBObject
    {
        private string layer = "0";
        private Color color = Color.ByLayerColor;
        private bool visible = true;
        private string linetype = "ByLayer";
        private double linetypeScale = 1;

        public string Layer
        {
            get => layer;
            set
            {
                if (string.IsNullOrEmpty(value)) throw new ArgumentException("eInvalidInput: layer name is empty");
                var db = Db ?? Database.Working;
                if (db != null && !db.HasLayer(value)) throw new InvalidOperationException($"eKeyNotFound: layer '{value}' does not exist");
                db?.CheckLayerWrite(value);
                W();
                layer = db?.Layers()[value] is ObjectId id && db.Lookup(id.H) is LayerTableRecord rec ? rec.Name : value;
            }
        }

        public ObjectId LayerId => Db?.LayerIdOf(layer) ?? ObjectId.Null;
        public Color Color { get => color; set { W(); color = value ?? throw new ArgumentNullException(nameof(value)); } }
        public short ColorIndex { get => color.ColorIndex; set { W(); color = Color.FromColorIndex(ColorMethod.ByAci, value); } }
        public bool Visible { get => visible; set { W(); visible = value; } }
        public string Linetype { get => linetype; set { W(); linetype = value ?? "ByLayer"; } }
        public double LinetypeScale { get => linetypeScale; set { W(); linetypeScale = value; } }
        public ObjectId BlockId => OwnerId;

        public void SetDatabaseDefaults() => SetDatabaseDefaults(Db ?? Database.Working);

        public void SetDatabaseDefaults(Database db)
        {
            W();
            if (db == null) throw new ArgumentNullException(nameof(db));
            db.CheckLayerWrite(db.CurrentLayerName);
            layer = db.CurrentLayerName;
            color = Color.ByLayerColor;
            linetype = "ByLayer";
            linetypeScale = 1;
        }

        public virtual Extents3d GeometricExtents => Extents3d.Of(Outline() ?? new List<Point3d> { Anchor });

        public void TransformBy(Matrix3d transform) { W(); Transform(transform); }

        internal abstract string Kind { get; }
        internal abstract void Transform(Matrix3d m);
        /// Overlay geometry in world XY (tessellated), or null for point-like entities.
        internal virtual IReadOnlyList<Point3d> Outline() => null;
        internal virtual bool OutlineClosed => false;
        internal virtual Point3d Anchor => Point3d.Origin;
        internal virtual void Describe(JsonObject record) { }
        internal static JsonArray Xy(Point3d p) => Leaf.AutoCAD.Emulator.AutoCadEmulator.Xy(p.X, p.Y);
        internal static double R(double v) => Leaf.AutoCAD.Emulator.AutoCadEmulator.R(v);

        internal static void Finite(Point3d p)
        {
            if (!double.IsFinite(p.X) || !double.IsFinite(p.Y) || !double.IsFinite(p.Z))
                throw new ArgumentException("eInvalidInput: coordinates must be finite numbers");
        }

        internal static void Finite(double v, string what)
        {
            if (!double.IsFinite(v)) throw new ArgumentException($"eInvalidInput: {what} must be a finite number");
        }

        internal static List<Point3d> ArcPoints(Point3d center, double radius, double start, double sweep, int segments)
        {
            var pts = new List<Point3d>(segments + 1);
            for (int k = 0; k <= segments; k++)
            {
                var t = start + sweep * k / segments;
                pts.Add(new Point3d(center.X + radius * Math.Cos(t), center.Y + radius * Math.Sin(t), center.Z));
            }
            return pts;
        }
    }

    public abstract class Curve : Entity
    {
        public virtual Point3d StartPoint { get => Point3d.Origin; set => throw new Leaf.AutoCAD.Emulator.EmulatorUnsupportedApiException(Kind + ".StartPoint"); }
        public virtual Point3d EndPoint { get => Point3d.Origin; set => throw new Leaf.AutoCAD.Emulator.EmulatorUnsupportedApiException(Kind + ".EndPoint"); }
        public bool Closed => IsClosedCore;
        public virtual double Area => 0;
        internal virtual bool IsClosedCore => false;
        internal override Point3d Anchor => StartPoint;
    }

    // Heavy and lightweight polylines are sibling curves. Share the geometry implementation
    // without letting a heavy entity match "is Polyline".
    public class Polyline2d : Curve, IEnumerable
    {
        internal Polyline Shape;
        private long[] handles = Array.Empty<long>();

        public Polyline2d() : this(new Polyline()) { }
        internal Polyline2d(Polyline shape) { Shape = shape; }
        internal void RegisterVertices()
        {
            handles = new long[Shape.NumberOfVertices];
            for (int i = 0; i < handles.Length; i++)
            {
                var vertex = new Vertex2d(i) { Layer = Layer };
                Db.Register(vertex, null, H);
                vertex.Write = false;
                handles[i] = vertex.H;
            }
        }

        public IEnumerator GetEnumerator() => new BlockTableRecordEnumerator(Db, handles);
        public new bool Closed { get => Shape.Closed; set { W(); Shape.Closed = value; } }
        public double Elevation { get => Shape.Elevation; set { W(); Shape.Elevation = value; } }
        public override double Area => Shape.Area;
        public override Point3d StartPoint { get => Shape.StartPoint; set { W(); Shape.StartPoint = value; } }
        public override Point3d EndPoint { get => Shape.EndPoint; set { W(); Shape.EndPoint = value; } }
        internal override string Kind => "Polyline2d";
        internal override bool IsClosedCore => Closed;
        internal override bool OutlineClosed => Closed;
        internal override IReadOnlyList<Point3d> Outline() => Shape.Outline();
        internal override void Transform(Matrix3d m) => Shape.Transform(m);
        internal override DBObject Copy()
        {
            var copy = (Polyline2d)base.Copy();
            copy.Shape = (Polyline)Shape.Copy();
            return copy;
        }
    }

    public class Vertex2d : Entity
    {
        private readonly int index;
        internal Vertex2d(int index) { this.index = index; }
        // Resolve through the database so a transaction rollback also restores the vertex view.
        private Polyline Shape => ((Polyline2d)Db.Lookup(OwnerHandle)).Shape;
        public Point3d Position => Shape.GetPoint3dAt(index);
        public double Bulge => Shape.GetBulgeAt(index);
        internal override Point3d Anchor => Position;
        internal override string Kind => "Vertex2d";
        internal override void Transform(Matrix3d m) =>
            throw new Leaf.AutoCAD.Emulator.EmulatorUnsupportedApiException("Vertex2d.TransformBy");
    }

    public class Polyline3d : Curve, IEnumerable
    {
        private Point3d[] points;
        private long[] handles = Array.Empty<long>();
        private bool closed;

        public Polyline3d() : this(Array.Empty<Point3d>()) { }
        internal Polyline3d(Point3d[] points) { this.points = points; }
        internal void RegisterVertices()
        {
            handles = new long[points.Length];
            for (int i = 0; i < handles.Length; i++)
            {
                var vertex = new PolylineVertex3d(i) { Layer = Layer };
                Db.Register(vertex, null, H);
                vertex.Write = false;
                handles[i] = vertex.H;
            }
        }

        public IEnumerator GetEnumerator() => new BlockTableRecordEnumerator(Db, handles);
        internal Point3d VertexAt(int index) => points[index];
        public new bool Closed { get => closed; set { W(); closed = value; } }
        public override Point3d StartPoint
        {
            get => points.Length == 0 ? Point3d.Origin : points[0];
            set { W(); points[0] = value; }
        }
        public override Point3d EndPoint
        {
            get => closed || points.Length == 0 ? StartPoint : points[^1];
            set { W(); points[^1] = value; }
        }

        public double StartParam => 0;
        public double EndParam => closed ? points.Length : Math.Max(0, points.Length - 1);
        public double Length => GetDistanceAtParameter(EndParam);
        public double GetDistanceAtParameter(double value)
        {
            if (!double.IsFinite(value) || value < 0 || value > EndParam)
                throw new ArgumentException("eInvalidInput: parameter outside the polyline");
            // Each straight segment spans one parameter unit, including the closing edge.
            double distance = 0;
            for (int i = 0; i < value; i++)
                distance += points[i].DistanceTo(points[(i + 1) % points.Length]) * Math.Min(1, value - i);
            return distance;
        }

        public override double Area
        {
            get
            {
                // Sum oriented triangles in the curve's own plane. Use the largest triangle
                // for the plane test so cancelling signed areas cannot mask a twisted loop.
                Vector3d sum = default, normal = default;
                for (int i = 2; i < points.Length; i++)
                {
                    var cross = (points[i - 1] - points[0]).CrossProduct(points[i] - points[0]);
                    sum += cross;
                    if (cross.Length > normal.Length) normal = cross;
                }
                foreach (var point in points)
                    if (Math.Abs(normal.DotProduct(point - points[0])) > Tolerance.Global.EqualPoint * normal.Length)
                        throw new ArgumentException("eInvalidInput: non-planar Polyline3d has no area");
                return sum.Length / 2;
            }
        }

        internal override string Kind => "Polyline3d";
        internal override bool IsClosedCore => closed;
        internal override bool OutlineClosed => closed;
        internal override IReadOnlyList<Point3d> Outline() => points;
        internal override void Transform(Matrix3d m)
        {
            for (int i = 0; i < points.Length; i++) points[i] = m * points[i];
        }
        internal override DBObject Copy()
        {
            var copy = (Polyline3d)base.Copy();
            copy.points = (Point3d[])points.Clone();
            return copy;
        }
    }

    public class PolylineVertex3d : Entity
    {
        private readonly int index;
        internal PolylineVertex3d(int index) { this.index = index; }
        public Point3d Position => ((Polyline3d)Db.Lookup(OwnerHandle)).VertexAt(index);
        internal override Point3d Anchor => Position;
        internal override string Kind => "PolylineVertex3d";
        internal override void Transform(Matrix3d m) =>
            throw new Leaf.AutoCAD.Emulator.EmulatorUnsupportedApiException("PolylineVertex3d.TransformBy");
    }

    public class Polyline : Curve
    {
        private struct Vertex
        {
            public Point2d Point; public double Bulge, StartWidth, EndWidth;
        }

        private List<Vertex> vertices = new List<Vertex>();
        private bool closed;
        private double elevation;
        private Vector3d normal = Vector3d.ZAxis;

        public Polyline() { }
        public Polyline(int vertices) { if (vertices < 0) throw new ArgumentOutOfRangeException(nameof(vertices)); }

        public int NumberOfVertices => vertices.Count;
        public new bool Closed { get => closed; set { W(); closed = value; } }
        public double Elevation { get => elevation; set { W(); Finite(value, "Elevation"); elevation = value; } }
        public Vector3d Normal { get => normal; set { W(); Finite(new Point3d(value.X, value.Y, value.Z)); normal = value.GetNormal(); } }
        public bool HasBulges => vertices.Any(v => v.Bulge != 0);

        public double ConstantWidth
        {
            get => vertices.Count == 0 ? 0 : vertices[0].StartWidth;
            set
            {
                W();
                Finite(value, "ConstantWidth");
                for (int i = 0; i < vertices.Count; i++) { var v = vertices[i]; v.StartWidth = v.EndWidth = value; vertices[i] = v; }
            }
        }

        public void AddVertexAt(int index, Point2d pt, double bulge, double startWidth, double endWidth)
        {
            W();
            if (index < 0 || index > vertices.Count) throw new ArgumentOutOfRangeException(nameof(index), "eInvalidIndex");
            Finite(new Point3d(pt.X, pt.Y, 0));
            Finite(bulge, "bulge");
            Leaf.AutoCAD.Emulator.Budget.Points(1);
            vertices.Insert(index, new Vertex { Point = pt, Bulge = bulge, StartWidth = startWidth, EndWidth = endWidth });
        }

        public void RemoveVertexAt(int index) { W(); Check(index); vertices.RemoveAt(index); }
        public Point2d GetPoint2dAt(int index) { Check(index); return vertices[index].Point; }
        public Point3d GetPoint3dAt(int index) { Check(index); var p = vertices[index].Point; return new Point3d(p.X, p.Y, elevation); }
        public double GetBulgeAt(int index) { Check(index); return vertices[index].Bulge; }
        public double GetStartWidthAt(int index) { Check(index); return vertices[index].StartWidth; }
        public double GetEndWidthAt(int index) { Check(index); return vertices[index].EndWidth; }
        public void SetPointAt(int index, Point2d pt) { W(); Check(index); Finite(new Point3d(pt.X, pt.Y, 0)); var v = vertices[index]; v.Point = pt; vertices[index] = v; }
        public void SetBulgeAt(int index, double bulge) { W(); Check(index); Finite(bulge, "bulge"); var v = vertices[index]; v.Bulge = bulge; vertices[index] = v; }
        public void SetStartWidthAt(int index, double width) { W(); Check(index); var v = vertices[index]; v.StartWidth = width; vertices[index] = v; }
        public void SetEndWidthAt(int index, double width) { W(); Check(index); var v = vertices[index]; v.EndWidth = width; vertices[index] = v; }

        public override Point3d StartPoint { get => vertices.Count == 0 ? Point3d.Origin : GetPoint3dAt(0); set => SetPointAt(0, new Point2d(value.X, value.Y)); }
        public override Point3d EndPoint
        {
            get => vertices.Count == 0 ? Point3d.Origin : closed ? GetPoint3dAt(0) : GetPoint3dAt(vertices.Count - 1);
            set => SetPointAt(vertices.Count - 1, new Point2d(value.X, value.Y));
        }

        public double Length
        {
            get
            {
                double total = 0;
                int n = vertices.Count, segments = closed ? n : n - 1;
                for (int i = 0; i < segments; i++)
                {
                    var a = vertices[i]; var b = vertices[(i + 1) % n];
                    double chord = a.Point.GetDistanceTo(b.Point);
                    if (a.Bulge == 0 || chord == 0) { total += chord; continue; }
                    double theta = 4 * Math.Atan(Math.Abs(a.Bulge));
                    total += chord / (2 * Math.Sin(theta / 2)) * theta;
                }
                return total;
            }
        }

        /// Shoelace over the vertices plus each bulge's circular segment (signed by the bulge).
        public override double Area
        {
            get
            {
                int n = vertices.Count;
                if (n < 3 && !HasBulges) return 0;
                double twice = 0, segmentArea = 0;
                for (int i = 0; i < n; i++)
                {
                    var a = vertices[i]; var b = vertices[(i + 1) % n];
                    twice += a.Point.X * b.Point.Y - b.Point.X * a.Point.Y;
                    if (a.Bulge != 0)
                    {
                        double chord = a.Point.GetDistanceTo(b.Point), theta = 4 * Math.Atan(a.Bulge);
                        double r = chord / (2 * Math.Sin(Math.Abs(theta) / 2));
                        segmentArea += Math.Sign(theta) * r * r / 2 * (Math.Abs(theta) - Math.Sin(Math.Abs(theta)));
                    }
                }
                return Math.Abs(twice / 2 + segmentArea);
            }
        }

        internal override bool IsClosedCore => closed;
        internal override string Kind => "Polyline";
        internal override bool OutlineClosed => closed;

        internal override IReadOnlyList<Point3d> Outline()
        {
            int n = vertices.Count;
            if (n == 0) return null;
            var pts = new List<Point3d>(n);
            int segments = closed ? n : n - 1;
            pts.Add(GetPoint3dAt(0));
            for (int i = 0; i < segments; i++)
            {
                var a = vertices[i]; var b = vertices[(i + 1) % n];
                if (a.Bulge != 0 && a.Point != b.Point)
                {
                    // Bulge = tan(sweep / 4); tessellate the arc in 8 steps.
                    double sweep = 4 * Math.Atan(a.Bulge), chord = a.Point.GetDistanceTo(b.Point);
                    double r = chord / (2 * Math.Sin(Math.Abs(sweep) / 2));
                    double mx = (a.Point.X + b.Point.X) / 2, my = (a.Point.Y + b.Point.Y) / 2;
                    double d = Math.Sqrt(Math.Max(0, r * r - chord * chord / 4)) * (Math.Abs(sweep) > Math.PI ? -1 : 1);
                    double ux = (b.Point.X - a.Point.X) / chord, uy = (b.Point.Y - a.Point.Y) / chord;
                    double sign = Math.Sign(sweep);
                    var center = new Point3d(mx - uy * d * sign, my + ux * d * sign, elevation);
                    double start = Math.Atan2(a.Point.Y - center.Y, a.Point.X - center.X);
                    var arc = ArcPoints(center, r, start, sweep, 8);
                    for (int k = 1; k < arc.Count; k++) pts.Add(arc[k]);
                }
                else if (i + 1 < n) pts.Add(GetPoint3dAt(i + 1));
            }
            if (closed && pts.Count > 1 && pts[pts.Count - 1].IsEqualTo(pts[0])) pts.RemoveAt(pts.Count - 1);
            return pts;
        }

        internal override void Transform(Matrix3d m)
        {
            for (int i = 0; i < vertices.Count; i++)
            {
                var v = vertices[i];
                var p = m * (new Point3d(v.Point.X, v.Point.Y, elevation));
                v.Point = new Point2d(p.X, p.Y);
                vertices[i] = v;
            }
            elevation = (m * new Point3d(0, 0, elevation)).Z;
        }

        internal override DBObject Copy()
        {
            var copy = (Polyline)base.Copy();
            copy.vertices = new List<Vertex>(vertices);
            return copy;
        }

        private void Check(int index)
        {
            if (index < 0 || index >= vertices.Count) throw new ArgumentOutOfRangeException(nameof(index), "eInvalidIndex");
        }
    }

    public class Line : Curve
    {
        private Point3d start, end;
        public Line() { Leaf.AutoCAD.Emulator.Budget.Points(2); }
        public Line(Point3d pointer1, Point3d pointer2) : this() { Finite(pointer1); Finite(pointer2); start = pointer1; end = pointer2; }
        public override Point3d StartPoint { get => start; set { W(); Finite(value); start = value; } }
        public override Point3d EndPoint { get => end; set { W(); Finite(value); end = value; } }
        public double Length => start.DistanceTo(end);
        public Vector3d Delta => end - start;
        public double Angle { get { var a = Math.Atan2(end.Y - start.Y, end.X - start.X); return a < 0 ? a + 2 * Math.PI : a; } }
        internal override string Kind => "Line";
        internal override IReadOnlyList<Point3d> Outline() => new[] { start, end };
        internal override void Transform(Matrix3d m) { start = m * (start); end = m * (end); }
    }

    public class Circle : Curve
    {
        private Point3d center;
        private double radius;
        public Circle() { Leaf.AutoCAD.Emulator.Budget.Points(1); }
        public Circle(Point3d center, Vector3d normal, double radius) : this() { Center = center; Radius = radius; }
        public Point3d Center { get => center; set { W(); Finite(value); center = value; } }
        public double Radius { get => radius; set { W(); if (!(value > 0) || !double.IsFinite(value)) throw new ArgumentException("eInvalidInput: radius must be positive"); radius = value; } }
        public double Diameter { get => 2 * radius; set => Radius = value / 2; }
        public double Circumference => 2 * Math.PI * radius;
        public Vector3d Normal => Vector3d.ZAxis;
        public override double Area => Math.PI * radius * radius;
        public override Point3d StartPoint { get => new Point3d(center.X + radius, center.Y, center.Z); }
        public override Point3d EndPoint { get => StartPoint; }
        public override Extents3d GeometricExtents =>
            new Extents3d(new Point3d(center.X - radius, center.Y - radius, center.Z), new Point3d(center.X + radius, center.Y + radius, center.Z));
        internal override bool IsClosedCore => true;
        internal override string Kind => "Circle";
        internal override bool OutlineClosed => true;
        internal override IReadOnlyList<Point3d> Outline() { var p = ArcPoints(center, radius, 0, 2 * Math.PI, 48); p.RemoveAt(48); return p; }
        internal override void Describe(JsonObject record) { record["center"] = Xy(center); record["radius"] = R(radius); }
        internal override void Transform(Matrix3d m) { center = m * (center); radius *= m.ScaleXY; }
    }

    public class Arc : Curve
    {
        private Point3d center;
        private double radius, startAngle, endAngle;
        public Arc() { Leaf.AutoCAD.Emulator.Budget.Points(2); }
        public Arc(Point3d center, double radius, double startAngle, double endAngle) : this()
        {
            Center = center; Radius = radius; StartAngle = startAngle; EndAngle = endAngle;
        }
        public Arc(Point3d center, Vector3d normal, double radius, double startAngle, double endAngle) : this(center, radius, startAngle, endAngle) { }
        public Point3d Center { get => center; set { W(); Finite(value); center = value; } }
        public double Radius { get => radius; set { W(); if (!(value > 0) || !double.IsFinite(value)) throw new ArgumentException("eInvalidInput: radius must be positive"); radius = value; } }
        public double StartAngle { get => startAngle; set { W(); Finite(value, "StartAngle"); startAngle = Norm(value); } }
        public double EndAngle { get => endAngle; set { W(); Finite(value, "EndAngle"); endAngle = Norm(value); } }
        public double TotalAngle { get { var t = endAngle - startAngle; return t <= 0 ? t + 2 * Math.PI : t; } }
        public double Length => radius * TotalAngle;
        public Vector3d Normal => Vector3d.ZAxis;
        public override Point3d StartPoint { get => At(startAngle); }
        public override Point3d EndPoint { get => At(endAngle); }
        internal override string Kind => "Arc";
        internal override IReadOnlyList<Point3d> Outline() => ArcPoints(center, radius, startAngle, TotalAngle, 24);
        internal override void Describe(JsonObject record)
        {
            record["center"] = Xy(center); record["radius"] = R(radius);
            record["start_angle"] = R(startAngle); record["end_angle"] = R(endAngle);
        }
        internal override void Transform(Matrix3d m)
        {
            center = m * (center); radius *= m.ScaleXY;
            startAngle = Norm(startAngle + m.RotationZ); endAngle = Norm(endAngle + m.RotationZ);
        }
        private Point3d At(double a) => new Point3d(center.X + radius * Math.Cos(a), center.Y + radius * Math.Sin(a), center.Z);
        private static double Norm(double a) { a %= 2 * Math.PI; return a < 0 ? a + 2 * Math.PI : a; }
    }

    public enum HatchPatternType { UserDefined, PreDefined, CustomDefined }

    public class Hatch : Entity
    {
        private Point3d[][] loops = Array.Empty<Point3d[]>();
        private double scale = 1, angle;
        public string PatternName { get; private set; } = "SOLID";
        public HatchPatternType PatternType { get; private set; } = HatchPatternType.PreDefined;
        public double PatternScale { get => scale; set { W(); Finite(value, "PatternScale"); if (value <= 0) throw new ArgumentOutOfRangeException(nameof(value)); scale = value; } }
        public double PatternAngle { get => angle; set { W(); Finite(value, "PatternAngle"); angle = value; } }
        public int NumberOfLoops => loops.Length;
        public void SetHatchPattern(HatchPatternType patternType, string patternName)
        {
            W();
            if (string.IsNullOrWhiteSpace(patternName)) throw new ArgumentException("eInvalidInput: missing hatch pattern");
            PatternType = patternType;
            PatternName = patternName;
        }
        internal void SetBoundaries(Point3d[][] boundaries)
        {
            if (boundaries.Length == 0 || boundaries.Any(loop => loop.Length < 3))
                throw new ArgumentException("eInvalidInput: hatch boundary needs three points");
            Leaf.AutoCAD.Emulator.Budget.Points(boundaries.Sum(loop => loop.Length));
            loops = boundaries;
        }
        private static double LoopArea(Point3d[] loop)
        {
            double twice = 0;
            for (int i = 0; i < loop.Length; ++i)
            {
                var a = loop[i];
                var b = loop[(i + 1) % loop.Length];
                twice += a.X * b.Y - a.Y * b.X;
            }
            return Math.Abs(twice) / 2;
        }
        public double Area => loops.Length == 0 ? 0 : LoopArea(loops[0]) - loops.Skip(1).Sum(LoopArea);
        internal override string Kind => "Hatch";
        internal override IReadOnlyList<Point3d> Outline() => loops.FirstOrDefault();
        internal override bool OutlineClosed => true;
        internal override void Transform(Matrix3d m) => loops = loops.Select(loop => loop.Select(p => m * p).ToArray()).ToArray();
        internal override void Describe(JsonObject record) => record["pattern"] = DBText.Clip(PatternName);
    }

    public class Spline : Curve
    {
        private Point3d[] points;
        public Spline() : this(Array.Empty<Point3d>(), 3, false) { }
        internal Spline(Point3d[] points, int degree, bool closed)
        {
            if (degree < 1) throw new ArgumentOutOfRangeException(nameof(degree));
            Leaf.AutoCAD.Emulator.Budget.Points(points.Length);
            this.points = points;
            Degree = degree;
            IsClosedCore = closed;
        }
        public int Degree { get; }
        public int NumControlPoints => points.Length;
        public Point3d GetControlPointAt(int index) => points[index];
        public void SetControlPointAt(int index, Point3d point) { W(); Finite(point); points[index] = point; }
        public override Point3d StartPoint => points.FirstOrDefault();
        public override Point3d EndPoint => Closed ? StartPoint : points.LastOrDefault();
        internal override bool IsClosedCore { get; }
        internal override string Kind => "Spline";
        internal override bool OutlineClosed => Closed;
        internal override IReadOnlyList<Point3d> Outline() => points;
        internal override void Transform(Matrix3d m) => points = points.Select(p => m * p).ToArray();
        internal override DBObject Copy()
        {
            var copy = (Spline)base.Copy();
            copy.points = (Point3d[])points.Clone();
            return copy;
        }
        internal override void Describe(JsonObject record) => record["degree"] = Degree;
    }

    public class Ellipse : Curve
    {
        private Point3d center;
        private double ratio, start, end;
        public Ellipse() : this(Point3d.Origin, Vector3d.ZAxis, Vector3d.XAxis, 1, 0, Math.Tau) { }
        public Ellipse(Point3d center, Vector3d normal, Vector3d majorAxis, double radiusRatio, double startAngle, double endAngle)
        {
            Leaf.AutoCAD.Emulator.Budget.Points(2);
            Center = center;
            Normal = normal.GetNormal();
            Finite(majorAxis.Length, "MajorAxis");
            if (majorAxis.Length == 0 || Normal.CrossProduct(majorAxis).Length == 0)
                throw new ArgumentException("eInvalidInput: invalid ellipse axis");
            MajorAxis = majorAxis;
            RadiusRatio = radiusRatio;
            StartAngle = startAngle;
            EndAngle = endAngle;
        }
        public Point3d Center { get => center; set { W(); Finite(value); center = value; } }
        public Vector3d Normal { get; private set; }
        public Vector3d MajorAxis { get; private set; }
        public Vector3d MinorAxis => Normal.CrossProduct(MajorAxis).GetNormal() * MinorRadius;
        public double MajorRadius => MajorAxis.Length;
        public double MinorRadius => MajorRadius * ratio;
        public double RadiusRatio { get => ratio; set { W(); if (!(value > 0 && value <= 1)) throw new ArgumentOutOfRangeException(nameof(value)); ratio = value; } }
        public double StartAngle { get => start; set { W(); Finite(value, "StartAngle"); start = value; } }
        public double EndAngle { get => end; set { W(); Finite(value, "EndAngle"); end = value; } }
        private double Sweep => end < start ? end - start + Math.Tau : end - start;
        private Point3d At(double t) => center + MajorAxis * Math.Cos(t) + MinorAxis * Math.Sin(t);
        public override Point3d StartPoint => At(start);
        public override Point3d EndPoint => At(end);
        public override double Area => MajorRadius * MinorRadius * (Sweep - Math.Sin(Sweep)) / 2;
        internal override bool IsClosedCore => Math.Abs(Sweep - Math.Tau) < 1e-9;
        internal override bool OutlineClosed => Closed;
        internal override string Kind => "Ellipse";
        internal override IReadOnlyList<Point3d> Outline() => Enumerable.Range(0, Closed ? 64 : 65).Select(i => At(start + Sweep * i / 64)).ToArray();
        internal override void Transform(Matrix3d m) { center = m * center; MajorAxis = m * MajorAxis; Normal = (m * Normal).GetNormal(); }
        internal override void Describe(JsonObject record) { record["center"] = Xy(center); record["ratio"] = R(ratio); }
    }

    public class Solid : Entity
    {
        private Point3d[] corners = new Point3d[4];
        public Solid() { Leaf.AutoCAD.Emulator.Budget.Points(4); }
        public Solid(Point3d pointer1, Point3d pointer2, Point3d pointer3) : this(pointer1, pointer2, pointer3, pointer3) { }
        public Solid(Point3d pointer1, Point3d pointer2, Point3d pointer3, Point3d pointer4) : this()
        {
            foreach (var p in new[] { pointer1, pointer2, pointer3, pointer4 }) Finite(p);
            corners = new[] { pointer1, pointer2, pointer3, pointer4 };
        }
        public Point3d GetPointAt(short index) { Check(index); return corners[index]; }
        public void SetPointAt(short index, Point3d point) { W(); Check(index); Finite(point); corners[index] = point; }
        internal override string Kind => "Solid";
        internal override bool OutlineClosed => true;
        /// Corner order is Z-shaped (p0, p1, p3, p2) for the fill; the outline walks the ring.
        internal override IReadOnlyList<Point3d> Outline() =>
            corners[2] == corners[3] ? new[] { corners[0], corners[1], corners[2] } : new[] { corners[0], corners[1], corners[3], corners[2] };
        internal override void Transform(Matrix3d m) { for (int i = 0; i < 4; i++) corners[i] = m * (corners[i]); }
        internal override DBObject Copy() { var c = (Solid)base.Copy(); c.corners = (Point3d[])corners.Clone(); return c; }
        private static void Check(short index) { if (index < 0 || index > 3) throw new ArgumentOutOfRangeException(nameof(index), "eInvalidIndex"); }
    }

    public class Face : Entity
    {
        private Point3d[] corners = new Point3d[4];
        public Face() { Leaf.AutoCAD.Emulator.Budget.Points(4); }
        public Face(Point3d pt0, Point3d pt1, Point3d pt2, Point3d pt3, bool e0, bool e1, bool e2, bool e3) : this()
        {
            foreach (var p in new[] { pt0, pt1, pt2, pt3 }) Finite(p);
            corners = new[] { pt0, pt1, pt2, pt3 };
        }
        public Point3d GetVertexAt(short index) { if (index < 0 || index > 3) throw new ArgumentOutOfRangeException(nameof(index), "eInvalidIndex"); return corners[index]; }
        public void SetVertexAt(short index, Point3d point) { W(); if (index < 0 || index > 3) throw new ArgumentOutOfRangeException(nameof(index), "eInvalidIndex"); Finite(point); corners[index] = point; }
        internal override string Kind => "Face";
        internal override bool OutlineClosed => true;
        internal override IReadOnlyList<Point3d> Outline() => corners[2] == corners[3] ? new[] { corners[0], corners[1], corners[2] } : corners;
        internal override void Transform(Matrix3d m) { for (int i = 0; i < 4; i++) corners[i] = m * corners[i]; }
        internal override DBObject Copy() { var c = (Face)base.Copy(); c.corners = (Point3d[])corners.Clone(); return c; }
    }

    public class Region : Entity
    {
        public double Area => 0;
        internal override string Kind => "Region";
        internal override void Transform(Matrix3d m) { }
    }

    public enum AttachmentPoint
    {
        TopLeft = 1, TopCenter, TopRight,
        MiddleLeft, MiddleCenter, MiddleRight,
        BottomLeft, BottomCenter, BottomRight,
        BaseLeft, BaseCenter, BaseRight
    }

    public class DBText : Entity
    {
        private Point3d position, alignment;
        private AttachmentPoint justify = AttachmentPoint.BaseLeft;
        public AttachmentPoint Justify { get => justify; set { W(); justify = value; } }
        private double height = 2.5, rotation, widthFactor = 1, oblique;
        private string text = "";
        public DBText() { Leaf.AutoCAD.Emulator.Budget.Points(1); }
        public Point3d Position { get => position; set { W(); Finite(value); position = value; } }
        public Point3d AlignmentPoint { get => alignment; set { W(); Finite(value); alignment = value; } }
        public double Height { get => height; set { W(); if (!(value > 0) || !double.IsFinite(value)) throw new ArgumentException("eInvalidInput: Height must be positive"); height = value; } }
        public double Rotation { get => rotation; set { W(); Finite(value, "Rotation"); rotation = value; } }
        public double WidthFactor { get => widthFactor; set { W(); Finite(value, "WidthFactor"); widthFactor = value; } }
        public double Oblique { get => oblique; set { W(); Finite(value, "Oblique"); oblique = value; } }
        public string TextString { get => text; set { W(); text = value ?? ""; } }
        internal override string Kind => "DBText";
        internal override Point3d Anchor => justify == AttachmentPoint.BaseLeft ? position : alignment;
        internal override void Describe(JsonObject record)
        {
            record["position"] = Xy(Anchor);
            record["attachment"] = justify.ToString();
            if (justify == AttachmentPoint.BaseLeft)
                record["estimatedCenter"] = Xy(new Point3d(position.X + text.Length * height * 0.6 / 2,
                    position.Y + height / 2, position.Z));
            record["text"] = Clip(text);
            record["height"] = R(height);
            if (rotation != 0) record["rotation"] = R(rotation);
        }
        internal override void Transform(Matrix3d m) { position = m * (position); alignment = m * (alignment); height *= m.ScaleXY; rotation += m.RotationZ; }
        internal static string Clip(string s) => s.Length > 500 ? s.Substring(0, 500) : s;
    }

    public class MText : Entity
    {
        private Point3d location;
        private double textHeight = 2.5, width, rotation;
        private string contents = "";
        private AttachmentPoint attachment = AttachmentPoint.TopLeft;
        public AttachmentPoint Attachment { get => attachment; set { W(); attachment = value; } }
        public MText() { Leaf.AutoCAD.Emulator.Budget.Points(1); }
        public Point3d Location { get => location; set { W(); Finite(value); location = value; } }
        public double TextHeight { get => textHeight; set { W(); if (!(value > 0) || !double.IsFinite(value)) throw new ArgumentException("eInvalidInput: TextHeight must be positive"); textHeight = value; } }
        public double Width { get => width; set { W(); Finite(value, "Width"); width = value; } }
        public double Rotation { get => rotation; set { W(); Finite(value, "Rotation"); rotation = value; } }
        public string Contents { get => contents; set { W(); contents = value ?? ""; } }
        /// Contents without inline format codes (the common \P paragraph break becomes a newline).
        public string Text => contents.Replace("\\P", "\n");
        internal override string Kind => "MText";
        internal override Point3d Anchor => location;
        internal override void Describe(JsonObject record)
        {
            record["position"] = Xy(Anchor);
            record["attachment"] = attachment.ToString();
            record["text"] = DBText.Clip(Text);
            record["height"] = R(textHeight);
            if (rotation != 0) record["rotation"] = R(rotation);
            if (width > 0) record["width"] = R(width);
        }
        internal override void Transform(Matrix3d m) { location = m * (location); textHeight *= m.ScaleXY; rotation += m.RotationZ; }
    }

    public class DBPoint : Entity
    {
        private Point3d position;
        public DBPoint() { Leaf.AutoCAD.Emulator.Budget.Points(1); }
        public DBPoint(Point3d position) : this() { Finite(position); this.position = position; }
        public Point3d Position { get => position; set { W(); Finite(value); position = value; } }
        internal override string Kind => "DBPoint";
        internal override Point3d Anchor => position;
        internal override void Describe(JsonObject record) => record["position"] = Xy(position);
        internal override void Transform(Matrix3d m) => position = m * (position);
    }

    public class BlockReference : Entity
    {
        private Point3d position;
        private double rotation;
        private Scale3d scale = new Scale3d(1);
        private Vector3d normal = Vector3d.ZAxis;
        private readonly long block;
        public AttributeCollection AttributeCollection { get; private set; }
        internal override DBObject Copy()
        {
            var copy = (BlockReference)base.Copy();
            copy.AttributeCollection = new AttributeCollection(copy, AttributeCollection);
            return copy;
        }
        public BlockReference(Point3d position, ObjectId blockTableRecord)
        {
            Leaf.AutoCAD.Emulator.Budget.Points(1);
            Finite(position);
            // Fully qualified: this class also has a BlockTableRecord property (as AutoCAD's does).
            if (blockTableRecord.IsNull
                || !(blockTableRecord.Db.Lookup(blockTableRecord.H) is Autodesk.AutoCAD.DatabaseServices.BlockTableRecord))
                throw new ArgumentException("eInvalidInput: blockTableRecord must name a block definition");
            this.position = position;
            block = blockTableRecord.H;
            Definition = blockTableRecord.Db;
            AttributeCollection = new AttributeCollection(this);
        }
        private Database Definition { get; }
        public Point3d Position { get => position; set { W(); Finite(value); position = value; } }
        public double Rotation { get => rotation; set { W(); Finite(value, "Rotation"); rotation = value; } }
        public Scale3d ScaleFactors { get => scale; set { W(); scale = value; } }
        public Vector3d Normal { get => normal; set { W(); Finite(new Point3d(value.X, value.Y, value.Z)); normal = value.GetNormal(); } }
        public ObjectId BlockTableRecord => new ObjectId(Definition, block);
        public string Name => (Definition.Lookup(block) as Autodesk.AutoCAD.DatabaseServices.BlockTableRecord)?.Name ?? "";
        // A single flat, closed centreline can be projected exactly without exploding a definition.
        // Bound work per insert even when many references share one large definition.
        internal IReadOnlyList<Point3d> PreviewOutline()
        {
            if (!(Definition.Lookup(block) is BlockTableRecord def) || def.IsLayout || def.IsErased) return null;
            var children = def.EntityHandles().Take(2).ToArray();
            if (children.Length != 1 || !(Definition.Lookup(children[0]) is Polyline path) ||
                path.IsErased || !path.Closed || path.NumberOfVertices < 3 || path.NumberOfVertices > 256 ||
                path.HasBulges) return null;
            var points = new Point3d[path.NumberOfVertices];
            double c = Math.Cos(rotation), s = Math.Sin(rotation);
            for (int i = 0; i < points.Length; i++)
            {
                if (path.GetStartWidthAt(i) != 0 || path.GetEndWidthAt(i) != 0) return null;
                var p = path.GetPoint3dAt(i);
                double x = (p.X - def.Origin.X) * scale.X, y = (p.Y - def.Origin.Y) * scale.Y;
                points[i] = new Point3d(position.X + c * x - s * y, position.Y + s * x + c * y,
                    position.Z + (p.Z - def.Origin.Z) * scale.Z);
            }
            return points;
        }
        internal override string Kind => "BlockReference";
        internal override Point3d Anchor => position;
        internal override void Describe(JsonObject record)
        {
            record["position"] = Xy(position);
            record["name"] = Name;
            record["rotation"] = R(rotation);
            if (scale.X != 1 || scale.Y != 1 || scale.Z != 1)
                record["scale"] = new JsonArray(R(scale.X), R(scale.Y), R(scale.Z));
        }
        internal override void Transform(Matrix3d m) { position = m * (position); rotation += m.RotationZ; }
    }

    public class AttributeReference : DBText
    {
        private bool invisible;
        public bool Invisible { get => invisible; set { W(); invisible = value; } }
        private string tag = "";
        public string Tag { get => tag; set { W(); tag = value ?? ""; } }
        internal override string Kind => "AttributeReference";
    }

    public sealed class AttributeCollection : IEnumerable<ObjectId>
    {
        private readonly BlockReference owner;
        internal AttributeCollection(BlockReference owner, AttributeCollection source = null)
        {
            this.owner = owner;
            if (source != null) ids.AddRange(source.ids);
        }
        private readonly List<ObjectId> ids = new List<ObjectId>();
        public int Count => ids.Count;
        public ObjectId this[int index] => ids[index];
        public ObjectId AppendAttribute(AttributeReference att)
        {
            if (att == null) throw new ArgumentNullException(nameof(att));
            if (owner.Db == null || !ReferenceEquals(owner.Db.Lookup(owner.H), owner) || owner.IsErased)
                throw new InvalidOperationException("Append the attribute to a live block reference.");
            if (att.Db != null) throw new InvalidOperationException("eAlreadyInDb: attribute already belongs to a drawing");
            owner.W();
            owner.Db.Register(att, null, owner.H);
            ids.Add(att.ObjectId);
            return att.ObjectId;
        }
        public IEnumerator<ObjectId> GetEnumerator() => ids.GetEnumerator();
        IEnumerator IEnumerable.GetEnumerator() => GetEnumerator();
    }

    public class MLeader : Entity
    {
        private Point3d[] vertices;
        private Point3d location;
        private string contents = "";
        private double height = 2.5;
        public MLeader() : this(Array.Empty<Point3d>()) { }
        internal MLeader(Point3d[] points)
        {
            Leaf.AutoCAD.Emulator.Budget.Points(points.Length + 1);
            vertices = points;
            location = points.LastOrDefault();
        }
        public int NumLeaders => vertices.Length == 0 ? 0 : 1;
        public int NumLeaderLines => NumLeaders;
        public Point3d TextLocation { get => location; set { W(); Finite(value); location = value; } }
        public double TextHeight { get => height; set { W(); Finite(value, "TextHeight"); if (value <= 0) throw new ArgumentOutOfRangeException(nameof(value)); height = value; } }
        public MText MText
        {
            get => new MText { Location = location, Contents = contents, TextHeight = height };
            set
            {
                W();
                if (value == null) throw new ArgumentNullException(nameof(value));
                contents = value.Contents;
                height = value.TextHeight;
                location = value.Location;
            }
        }
        public int VerticesCount(int leaderLineIndex) => leaderLineIndex == 0 && NumLeaders > 0
            ? vertices.Length : throw new ArgumentOutOfRangeException(nameof(leaderLineIndex));
        public Point3d GetVertex(int leaderLineIndex, int index)
        {
            VerticesCount(leaderLineIndex);
            return vertices[index];
        }
        public Point3d GetFirstVertex(int leaderLineIndex) => GetVertex(leaderLineIndex, 0);
        public Point3d GetLastVertex(int leaderLineIndex) => GetVertex(leaderLineIndex, vertices.Length - 1);
        internal override string Kind => "MLeader";
        internal override IReadOnlyList<Point3d> Outline() => vertices;
        internal override void Transform(Matrix3d m)
        {
            vertices = vertices.Select(p => m * p).ToArray();
            location = m * location;
            height *= m.ScaleXY;
        }
        internal override void Describe(JsonObject record)
        {
            record["position"] = Xy(location);
            record["text"] = DBText.Clip(contents);
            record["height"] = R(height);
        }
    }

    public abstract class Dimension : Entity
    {
        private string text = "";
        private double dimtxt = 2.5, dimasz = 2.5;
        public string DimensionText { get => text; set { W(); text = value ?? ""; } }
        public double Dimtxt { get => dimtxt; set { W(); Finite(value, "Dimtxt"); dimtxt = value; } }
        public double Dimasz { get => dimasz; set { W(); Finite(value, "Dimasz"); dimasz = value; } }
        public abstract double Measurement { get; }
        internal override void Describe(JsonObject record) => record["text"] = DimensionText.Length > 0
            ? DBText.Clip(DimensionText) : R(Measurement).ToString("0.###", CultureInfo.InvariantCulture);
    }

    public class RadialDimension : Dimension
    {
        private Point3d center, chord;
        private double length;
        public RadialDimension() { Leaf.AutoCAD.Emulator.Budget.Points(2); }
        public RadialDimension(Point3d center, Point3d chordPoint, double leaderLength, string dimensionText, ObjectId dimensionStyle) : this()
        {
            Center = center; ChordPoint = chordPoint; LeaderLength = leaderLength; DimensionText = dimensionText;
        }
        public Point3d Center { get => center; set { W(); Finite(value); center = value; } }
        public Point3d ChordPoint { get => chord; set { W(); Finite(value); chord = value; } }
        public double LeaderLength { get => length; set { W(); Finite(value, "LeaderLength"); length = value; } }
        public override double Measurement => center.DistanceTo(chord);
        internal override string Kind => "RadialDimension";
        internal override IReadOnlyList<Point3d> Outline() => new[] { center, chord };
        internal override void Transform(Matrix3d m) { center = m * center; chord = m * chord; length *= m.ScaleXY; }
    }

    public class Point3AngularDimension : Dimension
    {
        private Point3d center, x1, x2, arc;
        public Point3AngularDimension() { Leaf.AutoCAD.Emulator.Budget.Points(4); }
        public Point3AngularDimension(Point3d centerPoint, Point3d xLine1Point, Point3d xLine2Point, Point3d arcPoint,
            string dimensionText, ObjectId dimensionStyle) : this()
        {
            CenterPoint = centerPoint; XLine1Point = xLine1Point; XLine2Point = xLine2Point; ArcPoint = arcPoint; DimensionText = dimensionText;
        }
        public Point3d CenterPoint { get => center; set { W(); Finite(value); center = value; } }
        public Point3d XLine1Point { get => x1; set { W(); Finite(value); x1 = value; } }
        public Point3d XLine2Point { get => x2; set { W(); Finite(value); x2 = value; } }
        public Point3d ArcPoint { get => arc; set { W(); Finite(value); arc = value; } }
        public override double Measurement => (x1 - center).GetAngleTo(x2 - center);
        internal override string Kind => "Point3AngularDimension";
        internal override IReadOnlyList<Point3d> Outline() => new[] { x1, center, x2 };
        internal override void Transform(Matrix3d m) { center = m * center; x1 = m * x1; x2 = m * x2; arc = m * arc; }
    }

    public class LineAngularDimension : Dimension
    {
        private Point3d a, b, c, d, arc;
        public LineAngularDimension() { Leaf.AutoCAD.Emulator.Budget.Points(5); }
        public LineAngularDimension(Point3d xLine1Start, Point3d xLine1End, Point3d xLine2Start, Point3d xLine2End,
            Point3d arcPoint, string dimensionText, ObjectId dimensionStyle) : this()
        {
            XLine1Start = xLine1Start; XLine1End = xLine1End; XLine2Start = xLine2Start; XLine2End = xLine2End;
            ArcPoint = arcPoint; DimensionText = dimensionText;
        }
        public Point3d XLine1Start { get => a; set { W(); Finite(value); a = value; } }
        public Point3d XLine1End { get => b; set { W(); Finite(value); b = value; } }
        public Point3d XLine2Start { get => c; set { W(); Finite(value); c = value; } }
        public Point3d XLine2End { get => d; set { W(); Finite(value); d = value; } }
        public Point3d ArcPoint { get => arc; set { W(); Finite(value); arc = value; } }
        public override double Measurement => (b - a).GetAngleTo(d - c);
        internal override string Kind => "LineAngularDimension";
        internal override IReadOnlyList<Point3d> Outline() => new[] { a, b, arc, d, c };
        internal override void Transform(Matrix3d m) { a = m * a; b = m * b; c = m * c; d = m * d; arc = m * arc; }
    }

    public class AlignedDimension : Dimension
    {
        private Point3d x1, x2, dimLine;
        public AlignedDimension() { Leaf.AutoCAD.Emulator.Budget.Points(4); }
        public AlignedDimension(Point3d xLine1Point, Point3d xLine2Point, Point3d dimensionLinePoint, string dimensionText, ObjectId dimensionStyle) : this()
        {
            Finite(xLine1Point); Finite(xLine2Point); Finite(dimensionLinePoint);
            x1 = xLine1Point; x2 = xLine2Point; dimLine = dimensionLinePoint; DimensionText = dimensionText;
        }
        public Point3d XLine1Point { get => x1; set { W(); Finite(value); x1 = value; } }
        public Point3d XLine2Point { get => x2; set { W(); Finite(value); x2 = value; } }
        public Point3d DimLinePoint { get => dimLine; set { W(); Finite(value); dimLine = value; } }
        public override double Measurement => x1.DistanceTo(x2);
        internal override string Kind => "AlignedDimension";
        /// Extension line, dimension line, extension line: the dimension line runs through DimLinePoint parallel to x1-x2.
        internal override IReadOnlyList<Point3d> Outline()
        {
            var along = (x2 - x1).GetNormal();
            var offset = (dimLine - x1) - along * (dimLine - x1).DotProduct(along);
            return new[] { x1, x1 + offset, x2 + offset, x2 };
        }
        internal override void Transform(Matrix3d m) { x1 = m * (x1); x2 = m * (x2); dimLine = m * (dimLine); }
    }

    public abstract class SymbolTableRecord : DBObject
    {
        private string name = "";
        private bool dependent;
        /// True for an xref-dependent record (name like XREF|LAYER). Get-only for code under test; only Seed sets it.
        public bool IsDependent => dependent;
        /// Seeded xref records are always resolved (the emulator has no unresolved xrefs).
        public bool IsResolved => dependent;
        /// Seed only: names a record as xref-dependent. The public Name setter still rejects '|'.
        internal void SeedDependentName(string value)
        {
            if (string.IsNullOrWhiteSpace(value) || value.Length > 255 || value.IndexOfAny(new[] { '<', '>', '/', '\\', '"', ':', ';', '?', '*', ',', '=', '`' }) >= 0
                || value.IndexOf('|') < 1 || value.IndexOf('|') == value.Length - 1)
                throw new FormatException("drawing_seed: invalid xref-dependent layer name '" + value + "'");
            name = value;
            dependent = true;
        }
        public string Name
        {
            get => name;
            set
            {
                W();
                if (string.IsNullOrWhiteSpace(value) || value.Length > 255 || value.IndexOfAny(new[] { '<', '>', '/', '\\', '"', ':', ';', '?', '*', '|', ',', '=', '`' }) >= 0
                    && !value.StartsWith("*", StringComparison.Ordinal))
                    throw new ArgumentException("eInvalidSymbolTableName: '" + value + "'");
                if (Db != null && OwnerHandle != 0 && Db.Lookup(OwnerHandle) is SymbolTable table) table.Rename(this, value);
                name = value;
            }
        }
    }

    public class LayerTableRecord : SymbolTableRecord
    {
        private Color color = Color.FromColorIndex(ColorMethod.ByAci, 7);
        private bool frozen, off, locked, plottable = true;
        private string description = "";
        public Color Color
        {
            get => color;
            set { W(); if (value == null || value.IsByLayer || value.IsByBlock) throw new ArgumentException("eInvalidInput: a layer color must be ACI or RGB"); color = value; }
        }
        public bool IsFrozen { get => frozen; set { W(); frozen = value; } }
        public bool IsOff { get => off; set { W(); off = value; } }
        public bool IsLocked { get => locked; set { W(); locked = value; } }
        public bool IsPlottable { get => plottable; set { W(); plottable = value; } }
        public string Description { get => description; set { W(); description = value ?? ""; } }
        private long linetype;
        /// The layer's linetype; defaults to Continuous. Must be a linetype of the same drawing.
        public ObjectId LinetypeObjectId
        {
            get => Db == null ? ObjectId.Null : new ObjectId(Db, linetype != 0 ? linetype : Db.Linetypes()["Continuous"].H);
            set
            {
                W();
                if (value.IsNull || value.Db != Db || !(Db.Lookup(value.H) is LinetypeTableRecord rec) || rec.IsErased)
                    throw new ArgumentException("eInvalidInput: LinetypeObjectId must be a linetype of this drawing");
                linetype = value.H;
            }
        }
    }

    public class LinetypeTableRecord : SymbolTableRecord
    {
        private string description = "";
        private double patternLength;
        private int numDashes;
        public string AsciiDescription { get => description; set { W(); description = value ?? ""; } }
        public string Comments { get => description; set { W(); description = value ?? ""; } }
        public double PatternLength { get => patternLength; set { W(); patternLength = value; } }
        public int NumDashes { get => numDashes; set { W(); numDashes = value; } }
        public bool IsScaledToFit { get; set; }
    }

    public sealed class BlockTableRecordEnumerator : IEnumerator
    {
        private readonly Database db;
        private readonly long[] handles;
        private int at = -1;
        internal BlockTableRecordEnumerator(Database db, long[] handles) { this.db = db; this.handles = handles; }
        public ObjectId Current => at >= 0 && at < handles.Length ? new ObjectId(db, handles[at]) : throw new InvalidOperationException();
        object IEnumerator.Current => Current;
        public bool MoveNext()
        {
            // Erased entities are skipped, as AutoCAD's default enumeration does.
            while (++at < handles.Length)
                if (db.Lookup(handles[at]) is DBObject o && !o.IsErased) return true;
            return false;
        }
        public void Reset() => at = -1;
    }

    public class BlockTableRecord : SymbolTableRecord, IEnumerable
    {
        public const string ModelSpace = "*Model_Space";
        public const string PaperSpace = "*Paper_Space";
        private List<long> entities = new List<long>();
        private Point3d origin;

        public Point3d Origin { get => origin; set { W(); Finite(value); origin = value; } }
        public bool IsLayout => Name.StartsWith("*", StringComparison.Ordinal);
        public bool HasAttributeDefinitions => false;

        public ObjectId AppendEntity(Entity entity) => AppendEntity(entity, null);

        internal ObjectId AppendEntity(Entity entity, long? handle)
        {
            if (entity == null) throw new ArgumentNullException(nameof(entity));
            if (Db == null) throw new InvalidOperationException("eNotInDatabase: the block is not in a drawing");
            W();
            if (!Db.HasLayer(entity.Layer)) throw new InvalidOperationException($"eKeyNotFound: layer '{entity.Layer}' does not exist");
            Db.Register(entity, handle, H);
            entities.Add(entity.H);
            return entity.ObjectId;
        }

        public BlockTableRecordEnumerator GetEnumerator() => new BlockTableRecordEnumerator(Db, entities.ToArray());
        IEnumerator IEnumerable.GetEnumerator() => GetEnumerator();
        internal IEnumerable<long> EntityHandles() => entities;

        internal override DBObject Copy()
        {
            var copy = (BlockTableRecord)base.Copy();
            copy.entities = new List<long>(entities);
            return copy;
        }

        internal static void Finite(Point3d p) => Entity.Finite(p);
    }

    public sealed class SymbolTableEnumerator : IEnumerator
    {
        private readonly Database db;
        private readonly long[] handles;
        private int at = -1;
        internal SymbolTableEnumerator(Database db, long[] handles) { this.db = db; this.handles = handles; }
        public ObjectId Current => at >= 0 && at < handles.Length ? new ObjectId(db, handles[at]) : throw new InvalidOperationException();
        object IEnumerator.Current => Current;
        public bool MoveNext()
        {
            while (++at < handles.Length)
                if (db.Lookup(handles[at]) is DBObject o && !o.IsErased) return true;
            return false;
        }
        public void Reset() => at = -1;
    }

    public abstract class SymbolTable : DBObject, IEnumerable
    {
        private Dictionary<string, long> names = new Dictionary<string, long>(StringComparer.OrdinalIgnoreCase);
        private List<long> order = new List<long>();

        public bool Has(string key) => key != null && names.TryGetValue(key, out var h) && !(Db?.Lookup(h)?.IsErased ?? false);
        public bool Has(ObjectId id) => !id.IsNull && order.Contains(id.H);

        public ObjectId this[string key] =>
            key != null && names.TryGetValue(key, out var h) ? new ObjectId(Db, h) : throw new ArgumentException($"eKeyNotFound: '{key}'");

        public ObjectId Add(SymbolTableRecord value)
        {
            if (value == null) throw new ArgumentNullException(nameof(value));
            if (Db == null) throw new InvalidOperationException("eNotInDatabase: the table is not in a drawing");
            W();
            if (string.IsNullOrEmpty(value.Name)) throw new ArgumentException("eInvalidInput: set Name before adding the record");
            if (names.ContainsKey(value.Name)) throw new ArgumentException("eDuplicateRecordName: '" + value.Name + "'");
            Db.Register(value, null, H);
            names[value.Name] = value.H;
            order.Add(value.H);
            return value.ObjectId;
        }

        /// Database construction only: links a reserved record without a transaction.
        internal void Link(SymbolTableRecord value)
        {
            value.OwnerHandle = H;
            names[value.Name] = value.H;
            order.Add(value.H);
        }

        internal void Rename(SymbolTableRecord record, string newName)
        {
            if (string.Equals(record.Name, newName, StringComparison.Ordinal)) return;
            if (names.ContainsKey(newName) && names[newName] != record.H) throw new ArgumentException("eDuplicateRecordName: '" + newName + "'");
            W();
            names.Remove(record.Name);
            names[newName] = record.H;
        }

        public SymbolTableEnumerator GetEnumerator() => new SymbolTableEnumerator(Db, order.ToArray());
        IEnumerator IEnumerable.GetEnumerator() => GetEnumerator();

        internal override DBObject Copy()
        {
            var copy = (SymbolTable)base.Copy();
            copy.names = new Dictionary<string, long>(names, StringComparer.OrdinalIgnoreCase);
            copy.order = new List<long>(order);
            return copy;
        }
    }

    public sealed class BlockTable : SymbolTable { }

    public sealed class LayerTable : SymbolTable { }

    public sealed class LinetypeTable : SymbolTable { }
}

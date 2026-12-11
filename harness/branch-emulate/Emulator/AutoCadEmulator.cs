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
//   end or a non-finite coordinate throws, as AutoCAD would. An allowlisted type or member this file does not
//   implement does not compile here, and the host reports it as "unsupported_api" (never faked).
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

        public AutoCadEmulator()
        {
            Database = new Database();
            Document = new Document(Database);
        }

        public Database Database { get; }
        public Document Document { get; }
        public bool CapExceeded => Budget.Latched;

        public void Note(string code, string message)
        {
            if (fidelity.Count >= MaxFidelity || !fidelityKeys.Add(code + "\n" + message)) return;
            fidelity.Add((code, message.Length > 500 ? message.Substring(0, 500) : message));
        }

        public JsonArray SnapshotFidelity() =>
            new JsonArray(fidelity.Select(f => (JsonNode)new JsonObject { ["code"] = f.Code, ["message"] = f.Message }).ToArray());

        /// Pre-populates model space from the project's drawing intake. Shape (every key optional):
        /// {"layers": [{"name", "color": aci | "#rrggbb"}], "polylines": [{"handle", "layer", "points": [[x, y]...],
        ///  "bulges"?, "closed"}], "lines": [{"handle", "layer", "start", "end"}], "circles": [{"handle", "layer",
        ///  "center", "radius"}], "inserts": [{"handle", "layer", "name", "position", "rotation"}],
        ///  "texts": [{"handle", "layer", "position", "text", "height"}]}. Handles are hex (as id.Handle.ToString()
        /// gives), so x-leaf-pick inputs resolve against real drawing entities. Malformed input throws.
        public void Seed(JsonObject seed)
        {
            if (seed == null) throw new ArgumentNullException(nameof(seed));
            var db = Database;
            db.Seeding = true;
            try
            {
                foreach (var layer in Items(seed, "layers"))
                {
                    var name = Str(layer, "name");
                    var rec = db.HasLayer(name) ? (LayerTableRecord)db.Lookup(db.LayerIdOf(name).H)
                        : (LayerTableRecord)db.SeedObject(db.Layers(), new LayerTableRecord { Name = name }, null);
                    var color = layer["color"];
                    if (color != null)
                    {
                        rec.Write = true;
                        try { rec.Color = SeedColor(color); }
                        finally { rec.Write = false; }
                    }
                }
                foreach (var p in Items(seed, "polylines"))
                {
                    var pl = new Polyline();
                    var pts = Arr(p, "points");
                    var bulges = p["bulges"] as JsonArray;
                    if (pts.Count < 2) throw new FormatException("drawing_seed: a polyline needs at least 2 points");
                    for (int i = 0; i < pts.Count; i++)
                    {
                        var pt = Pt(pts[i]);
                        double bulge = bulges != null && i < bulges.Count ? Num(bulges[i]) : 0;
                        pl.AddVertexAt(i, new Point2d(pt.X, pt.Y), bulge, 0, 0);
                    }
                    pl.Closed = p["closed"] is JsonValue c && c.TryGetValue<bool>(out var closed) && closed;
                    Place(p, pl);
                }
                foreach (var l in Items(seed, "lines")) Place(l, new Line(Pt(l["start"]), Pt(l["end"])));
                foreach (var c in Items(seed, "circles"))
                    Place(c, new Circle(Pt(c["center"]), Vector3d.ZAxis, Positive(c["radius"])));
                foreach (var t in Items(seed, "texts"))
                    Place(t, new DBText { Position = Pt(t["position"]), TextString = Str(t, "text"),
                        Height = t["height"] == null ? 1 : Positive(t["height"]) });
                foreach (var b in Items(seed, "inserts"))
                {
                    var name = Str(b, "name");
                    var blocks = db.Blocks();
                    var def = blocks.Has(name) ? blocks[name]
                        : db.SeedObject(blocks, new BlockTableRecord { Name = name }, null).ObjectId;
                    var br = new BlockReference(Pt(b["position"]), def);
                    if (b["rotation"] != null) br.Rotation = Num(b["rotation"]);
                    Place(b, br);
                }
            }
            finally { db.Seeding = false; }
        }

        private void Place(JsonObject item, Entity entity)
        {
            var db = Database;
            var layer = item["layer"] == null ? "0" : Str(item, "layer");
            if (!db.HasLayer(layer)) db.SeedObject(db.Layers(), new LayerTableRecord { Name = layer }, null);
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
            foreach (var h in db.Model().EntityHandles())
            {
                if (!(db.Lookup(h) is Entity e)) continue;
                bool isNew = db.Created.Contains(h);
                if (e.IsErased)
                {
                    if (!isNew) erased.Add(e.Handle.ToString());
                    continue;
                }
                if (!isNew && !db.Modified.Contains(h)) continue;
                (isNew ? created : updated).Add(e.Handle.ToString());
                if (truncated) continue;
                var record = new JsonObject { ["handle"] = e.Handle.ToString(), ["type"] = e.Kind, ["layer"] = e.Layer };
                var color = db.ResolveHex(e);
                if (color != null) record["color"] = color;
                var outline = e.Outline();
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
                        record["points"] = new JsonArray(outline.Select(p => (JsonNode)Xy(p.X, p.Y)).ToArray());
                        if (e.OutlineClosed) record["closed"] = true;
                    }
                }
                e.Describe(record);
                if (record["position"] is JsonArray pos && !(pos.All(n => n != null)))
                    record.Remove("position");
                chars += record.ToJsonString().Length;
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

        private const int MaxPlanLines = 20_000;            // server-side plan cap (HOST_RUN_MAX_PLAN_LINES)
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

namespace Autodesk.AutoCAD.Geometry
{
    public struct Vector2d : IEquatable<Vector2d>
    {
        public Vector2d(double x, double y) { X = x; Y = y; }
        public double X { get; }
        public double Y { get; }
        public static Vector2d XAxis => new Vector2d(1, 0);
        public static Vector2d YAxis => new Vector2d(0, 1);
        public double Length => Math.Sqrt(X * X + Y * Y);
        public double Angle { get { var a = Math.Atan2(Y, X); return a < 0 ? a + 2 * Math.PI : a; } }
        public Vector2d GetNormal() { var l = Length; return l == 0 ? this : new Vector2d(X / l, Y / l); }
        public Vector2d GetPerpendicularVector() => new Vector2d(-Y, X);
        public Vector2d MultiplyBy(double s) => new Vector2d(X * s, Y * s);
        public Vector2d Negate() => new Vector2d(-X, -Y);
        public double DotProduct(Vector2d v) => X * v.X + Y * v.Y;
        public Vector2d RotateBy(double angle) =>
            new Vector2d(X * Math.Cos(angle) - Y * Math.Sin(angle), X * Math.Sin(angle) + Y * Math.Cos(angle));
        public static Vector2d operator +(Vector2d a, Vector2d b) => new Vector2d(a.X + b.X, a.Y + b.Y);
        public static Vector2d operator -(Vector2d a, Vector2d b) => new Vector2d(a.X - b.X, a.Y - b.Y);
        public static Vector2d operator -(Vector2d a) => a.Negate();
        public static Vector2d operator *(Vector2d a, double s) => a.MultiplyBy(s);
        public static Vector2d operator *(double s, Vector2d a) => a.MultiplyBy(s);
        public static Vector2d operator /(Vector2d a, double s) => new Vector2d(a.X / s, a.Y / s);
        public static bool operator ==(Vector2d a, Vector2d b) => a.Equals(b);
        public static bool operator !=(Vector2d a, Vector2d b) => !a.Equals(b);
        public bool Equals(Vector2d o) => X == o.X && Y == o.Y;
        public override bool Equals(object obj) => obj is Vector2d o && Equals(o);
        public override int GetHashCode() => HashCode.Combine(X, Y);
        public override string ToString() => Point3d.Format(X, Y);
    }

    public struct Point2d : IEquatable<Point2d>
    {
        public Point2d(double x, double y) { X = x; Y = y; }
        public double X { get; }
        public double Y { get; }
        public static Point2d Origin => new Point2d(0, 0);
        public double GetDistanceTo(Point2d p) => Math.Sqrt((p.X - X) * (p.X - X) + (p.Y - Y) * (p.Y - Y));
        public Vector2d GetVectorTo(Point2d p) => new Vector2d(p.X - X, p.Y - Y);
        public Point2d Add(Vector2d v) => new Point2d(X + v.X, Y + v.Y);
        public Point2d Subtract(Vector2d v) => new Point2d(X - v.X, Y - v.Y);
        public bool IsEqualTo(Point2d p) => GetDistanceTo(p) <= 1e-10;
        public static Point2d operator +(Point2d p, Vector2d v) => p.Add(v);
        public static Point2d operator -(Point2d p, Vector2d v) => p.Subtract(v);
        public static Vector2d operator -(Point2d a, Point2d b) => new Vector2d(a.X - b.X, a.Y - b.Y);
        public static bool operator ==(Point2d a, Point2d b) => a.Equals(b);
        public static bool operator !=(Point2d a, Point2d b) => !a.Equals(b);
        public bool Equals(Point2d o) => X == o.X && Y == o.Y;
        public override bool Equals(object obj) => obj is Point2d o && Equals(o);
        public override int GetHashCode() => HashCode.Combine(X, Y);
        public override string ToString() => Point3d.Format(X, Y);
    }

    public struct Vector3d : IEquatable<Vector3d>
    {
        public Vector3d(double x, double y, double z) { X = x; Y = y; Z = z; }
        public double X { get; }
        public double Y { get; }
        public double Z { get; }
        public static Vector3d XAxis => new Vector3d(1, 0, 0);
        public static Vector3d YAxis => new Vector3d(0, 1, 0);
        public static Vector3d ZAxis => new Vector3d(0, 0, 1);
        public double Length => Math.Sqrt(LengthSqrd);
        public double LengthSqrd => X * X + Y * Y + Z * Z;
        public bool IsZeroLength() => Length <= 1e-10;
        public Vector3d GetNormal() { var l = Length; return l == 0 ? this : new Vector3d(X / l, Y / l, Z / l); }
        public Vector3d Negate() => new Vector3d(-X, -Y, -Z);
        public Vector3d MultiplyBy(double s) => new Vector3d(X * s, Y * s, Z * s);
        public Vector3d DivideBy(double s) => new Vector3d(X / s, Y / s, Z / s);
        public double DotProduct(Vector3d v) => X * v.X + Y * v.Y + Z * v.Z;
        public Vector3d CrossProduct(Vector3d v) => new Vector3d(Y * v.Z - Z * v.Y, Z * v.X - X * v.Z, X * v.Y - Y * v.X);
        public double GetAngleTo(Vector3d v)
        {
            var d = Length * v.Length;
            return d == 0 ? 0 : Math.Acos(Math.Max(-1, Math.Min(1, DotProduct(v) / d)));
        }
        public Vector3d GetPerpendicularVector() => Math.Abs(X) < 0.9 ? CrossProduct(XAxis).GetNormal() : CrossProduct(YAxis).GetNormal();
        public Vector3d RotateBy(double angle, Vector3d axis) => Matrix3d.Rotation(angle, axis, Point3d.Origin).Apply(this);
        public Vector3d TransformBy(Matrix3d m) => m.Apply(this);
        public static Vector3d operator +(Vector3d a, Vector3d b) => new Vector3d(a.X + b.X, a.Y + b.Y, a.Z + b.Z);
        public static Vector3d operator -(Vector3d a, Vector3d b) => new Vector3d(a.X - b.X, a.Y - b.Y, a.Z - b.Z);
        public static Vector3d operator -(Vector3d a) => a.Negate();
        public static Vector3d operator *(Vector3d a, double s) => a.MultiplyBy(s);
        public static Vector3d operator *(double s, Vector3d a) => a.MultiplyBy(s);
        public static Vector3d operator /(Vector3d a, double s) => a.DivideBy(s);
        public static bool operator ==(Vector3d a, Vector3d b) => a.Equals(b);
        public static bool operator !=(Vector3d a, Vector3d b) => !a.Equals(b);
        public bool Equals(Vector3d o) => X == o.X && Y == o.Y && Z == o.Z;
        public override bool Equals(object obj) => obj is Vector3d o && Equals(o);
        public override int GetHashCode() => HashCode.Combine(X, Y, Z);
        public override string ToString() => Point3d.Format(X, Y, Z);
    }

    public struct Point3d : IEquatable<Point3d>
    {
        public Point3d(double x, double y, double z) { X = x; Y = y; Z = z; }
        public double X { get; }
        public double Y { get; }
        public double Z { get; }
        public static Point3d Origin => new Point3d(0, 0, 0);
        public double DistanceTo(Point3d p) => (p - this).Length;
        public Vector3d GetVectorTo(Point3d p) => p - this;
        public Vector3d GetAsVector() => new Vector3d(X, Y, Z);
        public Point3d Add(Vector3d v) => new Point3d(X + v.X, Y + v.Y, Z + v.Z);
        public Point3d Subtract(Vector3d v) => new Point3d(X - v.X, Y - v.Y, Z - v.Z);
        public Point3d MultiplyBy(double s) => new Point3d(X * s, Y * s, Z * s);
        public Point3d DivideBy(double s) => new Point3d(X / s, Y / s, Z / s);
        public bool IsEqualTo(Point3d p) => DistanceTo(p) <= 1e-10;
        public Point3d TransformBy(Matrix3d m) => m.Apply(this);
        public static Point3d operator +(Point3d p, Vector3d v) => p.Add(v);
        public static Point3d operator -(Point3d p, Vector3d v) => p.Subtract(v);
        public static Vector3d operator -(Point3d a, Point3d b) => new Vector3d(a.X - b.X, a.Y - b.Y, a.Z - b.Z);
        public static Point3d operator *(Matrix3d m, Point3d p) => m.Apply(p);
        public static bool operator ==(Point3d a, Point3d b) => a.Equals(b);
        public static bool operator !=(Point3d a, Point3d b) => !a.Equals(b);
        public bool Equals(Point3d o) => X == o.X && Y == o.Y && Z == o.Z;
        public override bool Equals(object obj) => obj is Point3d o && Equals(o);
        public override int GetHashCode() => HashCode.Combine(X, Y, Z);
        public override string ToString() => Format(X, Y, Z);
        internal static string Format(params double[] v) =>
            "(" + string.Join(",", v.Select(d => d.ToString("R", CultureInfo.InvariantCulture))) + ")";
    }

    public struct Scale3d
    {
        public Scale3d(double factor) : this(factor, factor, factor) { }
        public Scale3d(double x, double y, double z) { X = x; Y = y; Z = z; }
        public double X { get; }
        public double Y { get; }
        public double Z { get; }
    }

    /// Affine 3D transform stored as a 3x4 matrix (rows of [rotation/scale | translation]).
    public struct Matrix3d
    {
        private readonly double a, b, c, d, e, f, g, h, i, tx, ty, tz;
        private Matrix3d(double a, double b, double c, double tx, double d, double e, double f, double ty,
                         double g, double h, double i, double tz)
        {
            this.a = a; this.b = b; this.c = c; this.tx = tx; this.d = d; this.e = e; this.f = f; this.ty = ty;
            this.g = g; this.h = h; this.i = i; this.tz = tz;
        }
        public static Matrix3d Identity => new Matrix3d(1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0);
        public static Matrix3d Displacement(Vector3d v) => new Matrix3d(1, 0, 0, v.X, 0, 1, 0, v.Y, 0, 0, 1, v.Z);
        public static Matrix3d Scaling(double s, Point3d center) =>
            new Matrix3d(s, 0, 0, center.X * (1 - s), 0, s, 0, center.Y * (1 - s), 0, 0, s, center.Z * (1 - s));
        /// Rodrigues rotation about an axis through center (right-handed, radians).
        public static Matrix3d Rotation(double angle, Vector3d axis, Point3d center)
        {
            var n = axis.GetNormal();
            double cs = Math.Cos(angle), sn = Math.Sin(angle), t = 1 - cs, x = n.X, y = n.Y, z = n.Z;
            var r = new Matrix3d(t * x * x + cs, t * x * y - sn * z, t * x * z + sn * y, 0,
                                 t * x * y + sn * z, t * y * y + cs, t * y * z - sn * x, 0,
                                 t * x * z - sn * y, t * y * z + sn * x, t * z * z + cs, 0);
            return Displacement(center.GetAsVector()) * r * Displacement(center.GetAsVector().Negate());
        }
        public static Matrix3d Mirroring(Point3d p) => Scaling(-1, p);
        public Matrix3d PreMultiplyBy(Matrix3d left) => left * this;
        public Matrix3d PostMultiplyBy(Matrix3d right) => this * right;
        public static Matrix3d operator *(Matrix3d l, Matrix3d r) => new Matrix3d(
            l.a * r.a + l.b * r.d + l.c * r.g, l.a * r.b + l.b * r.e + l.c * r.h, l.a * r.c + l.b * r.f + l.c * r.i,
            l.a * r.tx + l.b * r.ty + l.c * r.tz + l.tx,
            l.d * r.a + l.e * r.d + l.f * r.g, l.d * r.b + l.e * r.e + l.f * r.h, l.d * r.c + l.e * r.f + l.f * r.i,
            l.d * r.tx + l.e * r.ty + l.f * r.tz + l.ty,
            l.g * r.a + l.h * r.d + l.i * r.g, l.g * r.b + l.h * r.e + l.i * r.h, l.g * r.c + l.h * r.f + l.i * r.i,
            l.g * r.tx + l.h * r.ty + l.i * r.tz + l.tz);
        internal Point3d Apply(Point3d p) =>
            new Point3d(a * p.X + b * p.Y + c * p.Z + tx, d * p.X + e * p.Y + f * p.Z + ty, g * p.X + h * p.Y + i * p.Z + tz);
        internal Vector3d Apply(Vector3d v) =>
            new Vector3d(a * v.X + b * v.Y + c * v.Z, d * v.X + e * v.Y + f * v.Z, g * v.X + h * v.Y + i * v.Z);
        /// Uniform XY scale factor (used for radii and text heights under TransformBy).
        internal double ScaleXY => Math.Sqrt(Math.Abs(a * e - b * d));
        internal double RotationZ => Math.Atan2(d, a);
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
    }
}

namespace Autodesk.AutoCAD.EditorInput
{
    /// Identity only: Branch's allowlist permits no Editor member, so the emulator provides none.
    public sealed class Editor
    {
        internal Editor(Document document) { Owner = document; }
        internal Document Owner { get; }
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
        internal readonly long BlockTableHandle, LayerTableHandle, ModelHandle;

        internal Database()
        {
            TransactionManager = new TransactionManager(this);
            var blocks = new BlockTable();
            var layers = new LayerTable();
            BlockTableHandle = Reserve(blocks);
            LayerTableHandle = Reserve(layers);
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
        internal BlockTableRecord Model() => (BlockTableRecord)objects[ModelHandle];
        internal DBObject Lookup(long handle) => objects.TryGetValue(handle, out var o) ? o : null;
        internal bool HasLayer(string name) => Layers().Has(name);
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
            if (mode == OpenMode.ForWrite) { o.Write = true; db.Touch(o, false); }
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
            Write = true;
            Db.Touch(this, false);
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
                W();
                if (string.IsNullOrEmpty(value)) throw new ArgumentException("eInvalidInput: layer name is empty");
                var db = Db ?? Database.Working;
                if (db != null && !db.HasLayer(value)) throw new InvalidOperationException($"eKeyNotFound: layer '{value}' does not exist");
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

    public class Polyline : Curve
    {
        private struct Vertex
        {
            public Point2d Point; public double Bulge, StartWidth, EndWidth;
        }

        private List<Vertex> vertices = new List<Vertex>();
        private bool closed;
        private double elevation;

        public Polyline() { }
        public Polyline(int vertices) { if (vertices < 0) throw new ArgumentOutOfRangeException(nameof(vertices)); }

        public int NumberOfVertices => vertices.Count;
        public new bool Closed { get => closed; set { W(); closed = value; } }
        public double Elevation { get => elevation; set { W(); Finite(value, "Elevation"); elevation = value; } }
        public Vector3d Normal => Vector3d.ZAxis;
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
                var p = m.Apply(new Point3d(v.Point.X, v.Point.Y, elevation));
                v.Point = new Point2d(p.X, p.Y);
                vertices[i] = v;
            }
            elevation = m.Apply(new Point3d(0, 0, elevation)).Z;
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
        internal override void Transform(Matrix3d m) { start = m.Apply(start); end = m.Apply(end); }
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
        internal override void Transform(Matrix3d m) { center = m.Apply(center); radius *= m.ScaleXY; }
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
            center = m.Apply(center); radius *= m.ScaleXY;
            startAngle = Norm(startAngle + m.RotationZ); endAngle = Norm(endAngle + m.RotationZ);
        }
        private Point3d At(double a) => new Point3d(center.X + radius * Math.Cos(a), center.Y + radius * Math.Sin(a), center.Z);
        private static double Norm(double a) { a %= 2 * Math.PI; return a < 0 ? a + 2 * Math.PI : a; }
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
        internal override void Transform(Matrix3d m) { for (int i = 0; i < 4; i++) corners[i] = m.Apply(corners[i]); }
        internal override DBObject Copy() { var c = (Solid)base.Copy(); c.corners = (Point3d[])corners.Clone(); return c; }
        private static void Check(short index) { if (index < 0 || index > 3) throw new ArgumentOutOfRangeException(nameof(index), "eInvalidIndex"); }
    }

    public class DBText : Entity
    {
        private Point3d position, alignment;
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
        internal override Point3d Anchor => position;
        internal override void Describe(JsonObject record) { record["position"] = Xy(position); record["text"] = Clip(text); record["height"] = R(height); }
        internal override void Transform(Matrix3d m) { position = m.Apply(position); alignment = m.Apply(alignment); height *= m.ScaleXY; rotation += m.RotationZ; }
        internal static string Clip(string s) => s.Length > 500 ? s.Substring(0, 500) : s;
    }

    public class MText : Entity
    {
        private Point3d location;
        private double textHeight = 2.5, width, rotation;
        private string contents = "";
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
        internal override void Describe(JsonObject record) { record["position"] = Xy(location); record["text"] = DBText.Clip(Text); record["height"] = R(textHeight); }
        internal override void Transform(Matrix3d m) { location = m.Apply(location); textHeight *= m.ScaleXY; rotation += m.RotationZ; }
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
        internal override void Transform(Matrix3d m) => position = m.Apply(position);
    }

    public class BlockReference : Entity
    {
        private Point3d position;
        private double rotation;
        private Scale3d scale = new Scale3d(1);
        private readonly long block;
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
        }
        private Database Definition { get; }
        public Point3d Position { get => position; set { W(); Finite(value); position = value; } }
        public double Rotation { get => rotation; set { W(); Finite(value, "Rotation"); rotation = value; } }
        public Scale3d ScaleFactors { get => scale; set { W(); scale = value; } }
        public ObjectId BlockTableRecord => new ObjectId(Definition, block);
        public string Name => (Definition.Lookup(block) as Autodesk.AutoCAD.DatabaseServices.BlockTableRecord)?.Name ?? "";
        internal override string Kind => "BlockReference";
        internal override Point3d Anchor => position;
        internal override void Describe(JsonObject record) { record["position"] = Xy(position); record["name"] = Name; record["rotation"] = R(rotation); }
        internal override void Transform(Matrix3d m) { position = m.Apply(position); rotation += m.RotationZ; }
    }

    public abstract class Dimension : Entity
    {
        private string text = "";
        private double dimtxt = 2.5, dimasz = 2.5;
        public string DimensionText { get => text; set { W(); text = value ?? ""; } }
        public double Dimtxt { get => dimtxt; set { W(); Finite(value, "Dimtxt"); dimtxt = value; } }
        public double Dimasz { get => dimasz; set { W(); Finite(value, "Dimasz"); dimasz = value; } }
        public abstract double Measurement { get; }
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
        internal override void Describe(JsonObject record) => record["text"] = DimensionText.Length > 0 ? DBText.Clip(DimensionText) : R(Measurement).ToString("0.###", CultureInfo.InvariantCulture);
        internal override void Transform(Matrix3d m) { x1 = m.Apply(x1); x2 = m.Apply(x2); dimLine = m.Apply(dimLine); }
    }

    public abstract class SymbolTableRecord : DBObject
    {
        private string name = "";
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
}

using System.Text.Json.Nodes;
using static Leaf.Revit.Leaf;

namespace Leaf.Revit;

public readonly record struct LeafPoint(double X, double Y, double Z = 0);
public sealed record LeafPolyline(IReadOnlyList<LeafPoint> Points, bool Closed = false);
public sealed record LeafLayer(string Name, bool Created);
public sealed record LeafEntity(string Id, string Kind, string Layer, int Color, IReadOnlyDictionary<string, object?> Props);
public sealed record LeafRegion(string Id, IReadOnlyList<string> FillIds);

public sealed class LeafPieceException(string code, string message, string? arg = null, Exception? inner = null)
    : Exception(message, inner)
{
    public string Code { get; } = code;
    public string Detail { get; } = message;
    public string? Arg { get; } = arg;
}

public sealed class Leaf
{
    public LeafLayerVerbs Layer { get; } = new();
    public LeafDrawVerbs Draw { get; }
    public LeafPlaceVerbs Place { get; } = new();
    public LeafSelectVerbs Select { get; }
    public LeafEntityVerbs Entity { get; }
    public LeafGeomVerbs Geom { get; }
    public LeafRevitVerbs Revit { get; }
    private readonly Revit rv;
    private readonly CancellationToken cancel;

    public Leaf(Revit rv, CancellationToken cancel = default)
    {
        this.rv = rv ?? throw Bad("leaf", "rv", "Revit is required.");
        this.cancel = cancel;
        Draw = new(this);
        Select = new(this);
        Entity = new(this);
        Geom = new(cancel);
        Revit = new(this);
    }

    internal static LeafPieceException Bad(string verb, string arg, string message) =>
        new("bad_arg", $"{verb}: {message}", arg);
    internal static LeafPieceException Unsupported(string arg, string message) =>
        new("verb_not_supported_on_host", message, arg);
    internal static LeafPieceException Degenerate(string arg) =>
        new("degenerate_geometry", $"Degenerate geometry in {arg}.", arg);
    internal static LeafPieceException Missing(string id) => new("not_found", $"Element not found: {id}", "id");
    internal static void Check(CancellationToken token)
    {
        if (token.IsCancellationRequested) throw new LeafPieceException("cancelled", "Execution cancelled.");
    }

    internal T Host<T>(Func<Revit, T> action)
    {
        Check(cancel);
        try { return action(rv); }
        catch (LeafPieceException) { throw; }
        catch (EmulatorCapExceededException) { throw; }
        catch (OperationCanceledException ex) { throw new LeafPieceException("cancelled", ex.Message, inner: ex); }
        catch (Exception ex) { throw new LeafPieceException("host_error", ex.Message, inner: ex); }
    }

    internal static void Style(string? layer, int color = 256)
    {
        if (layer != null) throw Unsupported("layer", "Revit line styles are unavailable.");
        if (color != 256) throw Unsupported("color", "Revit line colors are unavailable.");
    }

    internal static void Positive(string arg, double value)
    {
        if (!double.IsFinite(value) || value <= 0) throw Bad("leaf", arg, "Expected a positive finite number.");
    }

    internal List<string> Create(IEnumerable<IReadOnlyList<LeafPoint>> chains, bool closed, string kind,
        double thickness = 0, double level = 0)
    {
        var batch = new List<IReadOnlyList<Pt>>();
        if (chains == null) throw Bad(kind, "chains", "Missing input.");
        foreach (var chain in chains)
        {
            Check(cancel);
            if (chain == null) throw Bad(kind, "points", "Missing points.");
            var points = new List<Pt>();
            foreach (var p in chain)
            {
                Check(cancel);
                Finite(kind, "points", p);
                if (p.Z != chain[0].Z) throw Bad(kind, "points", "Expected equal Z coordinates.");
                var point = new Pt(p.X, p.Y, p.Z);
                if (points.Count == 0 || points[^1] != point) points.Add(point);
            }
            if (points.Count < 2) throw Degenerate("points");
            if (closed || points[0] == points[^1])
            {
                Geom.Area(chain);
                if (points[0] == points[^1]) points.RemoveAt(points.Count - 1);
                if (kind != "Floor") points.Add(points[0]);
            }
            batch.Add(points);
        }
        return Host(r =>
        {
            var ids = kind == "Floor" ? r.CreateFloors(batch, level, thickness) : r.CreateModelLines(batch, level, kind);
            if (ids.Count != batch.Count || ids.Distinct().Count() != ids.Count || ids.Any(i => string.IsNullOrWhiteSpace(i.UniqueId)))
                throw new RevitException("Invalid creation result.");
            return ids.Select(i => i.UniqueId).ToList();
        });
    }

    internal List<ElementId> Ids(IEnumerable<string> ids)
    {
        if (ids == null) throw Bad("entity", "ids", "Missing IDs.");
        var seen = new HashSet<string>();
        var result = new List<ElementId>();
        foreach (var id in ids)
        {
            Check(cancel);
            if (string.IsNullOrWhiteSpace(id)) throw Bad("entity", "id", "Expected a nonempty ID.");
            if (seen.Add(id)) result.Add(new(id));
        }
        return result;
    }

    internal List<LeafEntity> Details(List<ElementId> ids) => Host(r =>
    {
        var entities = new List<LeafEntity>();
        if (ids.Count == 0) return entities;
        var rows = r.GetDetails(ids);
        if (rows.Count != ids.Count) throw new RevitException("Invalid details count.");
        for (int i = 0; i < rows.Count; i++)
        {
            Check(cancel);
            var row = rows[i]!;
            var id = ids[i].UniqueId;
            if (row["error"]?["message"]?.GetValue<string>() == $"element not found: {id}") throw Missing(id);
            if (string.IsNullOrWhiteSpace(id) || row["elementId"]!["uniqueId"]!.GetValue<string>() != id)
                throw new RevitException("Invalid details ID.");
            var type = row["type"]!.GetValue<string>();
            var data = row["details"]!;
            LeafPoint Point(JsonNode? p) => new(p![0]!.GetValue<double>(), p[1]!.GetValue<double>(), p[2]!.GetValue<double>());
            var points = data["points"]!.AsArray().Select(Point).ToList();
            var kind = type == "ModelLine" ? data["leafKind"]?.GetValue<string>() ??
                (points.Count == 2 ? "line" : "lwpolyline") : type;
            var props = new Dictionary<string, object?>
            {
                ["points"] = points, ["closed"] = data["closed"]!.GetValue<bool>(),
                ["level"] = row["level"]!.GetValue<double>(), ["type"] = type, ["styleAvailable"] = false
            };
            foreach (var key in new[] { "height", "thickness", "diameter" })
                if (data[key] != null) props[key] = data[key]!.GetValue<double>();
            foreach (var key in new[] { "begin", "end" })
                if (data[key] != null) props[key] = Point(data[key]);
            entities.Add(new(id, kind, "", 256, props));
        }
        return entities;
    });

    internal const int MaxItems = 100_000;
    internal static double Finite(string verb, string arg, double value) =>
        double.IsFinite(value) ? value : throw Bad(verb, arg, $"'{arg}' must be a finite number");

    internal static LeafPoint Finite(string verb, string arg, LeafPoint p) =>
        double.IsFinite(p.X) && double.IsFinite(p.Y) && double.IsFinite(p.Z)
            ? p : throw Bad(verb, arg, $"'{arg}' must have finite x, y and z");
}

public sealed class LeafLayerVerbs
{
    public LeafLayer Ensure(string name, int color = 7) =>
        throw Unsupported("name", "Revit line styles are unavailable.");
}

public sealed class LeafDrawVerbs
{
    private readonly Leaf leaf;
    internal LeafDrawVerbs(Leaf leaf) => this.leaf = leaf;

    public string LwPolyline(IReadOnlyList<LeafPoint> points, bool closed = false, string? layer = null, int color = 256) =>
        LwPolylines([points], closed, layer, color)[0];

    public List<string> LwPolylines(IEnumerable<IReadOnlyList<LeafPoint>> polylines, bool closed = false,
        string? layer = null, int color = 256)
    {
        Style(layer, color);
        return leaf.Create(polylines, closed, "lwpolyline");
    }

    public string Line(LeafPoint start, LeafPoint end, string? layer = null, int color = 256)
    {
        Style(layer, color);
        return leaf.Create([[start, end]], false, "line")[0];
    }

    public string Circle(LeafPoint center, double radius, string? layer = null, int color = 256)
    {
        Style(layer, color);
        return Curve(center, radius, 0, 360, true);
    }

    public string Arc(LeafPoint center, double radius, double startAngle, double endAngle,
        string? layer = null, int color = 256)
    {
        Style(layer, color);
        var start = Finite("draw.arc", "startAngle", startAngle) % 360;
        var end = Finite("draw.arc", "endAngle", endAngle) % 360;
        var sweep = (end - start) % 360;
        if (sweep < 0) sweep += 360;
        if (sweep is 0 or 360)
            throw new LeafPieceException("degenerate_geometry", "Use Circle for a full turn.", "endAngle");
        return Curve(center, radius, start, sweep, false);
    }

    private string Curve(LeafPoint center, double radius, double start, double sweep, bool circle)
    {
        Positive("radius", radius);
        Finite("draw", "center", center);
        int segments = (int)Math.Ceiling(sweep / 5.625);
        var points = new List<LeafPoint>();
        for (int i = 0; i < segments + (circle ? 0 : 1); i++)
        {
            var angle = (start + sweep * i / segments) * Math.PI / 180;
            points.Add(new(center.X + radius * Math.Cos(angle), center.Y + radius * Math.Sin(angle), center.Z));
        }
        return leaf.Create([points], circle, circle ? "circle" : "arc")[0];
    }

    public string Text(string text, LeafPoint at, double height, double width = 0, double rotation = 0,
        string? layer = null, int color = 256) => throw Unsupported("text", "TextNote requires an active view.");

    public LeafRegion Region(IReadOnlyList<LeafPoint> outline, bool fill = false, string? layer = null, int color = 256)
    {
        if (fill) throw Unsupported("fill", "Filled regions require an active view.");
        return new(LwPolyline(outline, true, layer, color), []);
    }
}

public sealed class LeafPlaceVerbs
{
    public string Insert(string block, LeafPoint at, double scale = 1, double rotation = 0,
        string? layer = null, int color = 256) =>
        throw Unsupported("block", "Blocks are unavailable. Family placement is reserved under revit.family.place.");
}

public sealed class LeafSelectVerbs
{
    private readonly Leaf leaf;
    internal LeafSelectVerbs(Leaf leaf) => this.leaf = leaf;

    public List<string> ByLayer(string layer, string? kind = null) =>
        throw Unsupported("layer", "Revit line styles are unavailable.");

    private static void Validate(string kind)
    {
        if (kind is "line" or "lwpolyline" or "circle" or "arc") return;
        if (kind is "text" or "mtext" or "insert" or "solid" or "hatch")
            throw Unsupported("kind", $"Selection by {kind} is unavailable.");
        throw Bad("select", "kind", "Unknown entity kind.");
    }

    private List<string> Filter(List<ElementId> ids, string kind) =>
        leaf.Details(ids).Where(e => e.Kind == kind).Select(e => e.Id).ToList();

    public List<string> ByKind(string kind, string? layer = null)
    {
        Style(layer);
        Validate(kind);
        return Filter(leaf.Host(r => r.GetElements("ModelLine")), kind);
    }

    public List<string> Picked(string? kind = null)
    {
        if (kind != null) Validate(kind);
        var ids = leaf.Host(r => r.GetSelection());
        return kind == null ? ids.Select(i => i.UniqueId).ToList() : Filter(ids, kind);
    }
}

public sealed class LeafEntityVerbs
{
    private readonly Leaf leaf;
    internal LeafEntityVerbs(Leaf leaf) => this.leaf = leaf;
    public LeafEntity Props(string id) => leaf.Details(leaf.Ids([id]))[0];
    public bool Set(string id, string? layer = null, int? color = null) =>
        throw Unsupported(layer != null || color == null ? "layer" : "color", "Style changes are unavailable.");

    public List<string> Move(IEnumerable<string> ids, double dx, double dy, double dz = 0, bool copy = false)
    {
        if (copy) throw Unsupported("copy", "Revit does not return copied IDs.");
        Finite("entity.move", "dx", dx);
        Finite("entity.move", "dy", dy);
        Finite("entity.move", "dz", dz);
        var targets = leaf.Ids(ids);
        var results = leaf.Host(r => r.MoveChecked(targets, dx, dy, dz));
        for (int i = 0; i < results.Count; i++)
            if (!results[i]) throw Missing(targets[i].UniqueId);
        return targets.Select(i => i.UniqueId).ToList();
    }

    public int Delete(IEnumerable<string> ids)
    {
        var targets = leaf.Ids(ids);
        return leaf.Host(r => r.DeleteChecked(targets).Count(success => success));
    }
}

public sealed class LeafRevitVerbs
{
    internal LeafRevitVerbs(Leaf leaf) => Floor = new(leaf);
    public LeafRevitFloorVerbs Floor { get; }
    public LeafRevitFamilyVerbs Family { get; } = new();
}

public sealed class LeafRevitFloorVerbs
{
    private readonly Leaf leaf;
    internal LeafRevitFloorVerbs(Leaf leaf) => this.leaf = leaf;
    public string Create(IReadOnlyList<LeafPoint> outline, double thickness, double level = 0) =>
        CreateMany([outline], thickness, level)[0];

    public List<string> CreateMany(IEnumerable<IReadOnlyList<LeafPoint>> outlines, double thickness, double level = 0)
    {
        Positive("thickness", thickness);
        Finite("revit.floor.create", "level", level);
        return leaf.Create(outlines, true, "Floor", thickness, level);
    }
}

public sealed class LeafRevitFamilyVerbs
{
    public string Place(string family, string type, LeafPoint at, double level = 0, double rotation = 0) =>
        throw Unsupported("family", "Family placement requires native Revit support.");
}

public sealed class LeafGeomVerbs
{
    private readonly CancellationToken cancel;
    internal LeafGeomVerbs(CancellationToken cancel) => this.cancel = cancel;

    /// geom.grid: rows x cols points from origin, row-major (row 0 first, x varies fastest); z = origin.Z.
    public List<LeafPoint> Grid(LeafPoint origin, int rows, int cols, double dx, double dy)
    {
        Check(cancel);
        const string verb = "geom.grid";
        Leaf.Finite(verb, "origin", origin);
        if (rows is < 1 or > 1000) throw Leaf.Bad(verb, "rows", "'rows' must be 1..1000");
        if (cols is < 1 or > 1000) throw Leaf.Bad(verb, "cols", "'cols' must be 1..1000");
        Leaf.Finite(verb, "dx", dx); Leaf.Finite(verb, "dy", dy);
        var pts = new List<LeafPoint>(rows * cols);
        for (int r = 0; r < rows; r++)
        {
            Check(cancel);
            for (int c = 0; c < cols; c++)
                pts.Add(Finite(verb, "origin", new LeafPoint(origin.X + c * dx, origin.Y + r * dy, origin.Z)));
        }
        return pts;
    }

    /// geom.offset: a closed polygon offset by distance with mitred corners. Positive grows it (outward), negative
    /// shrinks it (inward), whatever the outline's winding; the result keeps the input winding. An inward offset that
    /// collapses the polygon raises a geometry error. An open polyline fails (only closed outlines are offset in v1).
    public List<LeafPolyline> Offset(LeafPolyline polyline, double distance)
    {
        Check(cancel);
        const string verb = "geom.offset";
        Leaf.Finite(verb, "distance", distance);
        var pts = Ring(verb, polyline);
        LeafPoint head = polyline.Points[0], tail = polyline.Points[polyline.Points.Count - 1];
        if (!polyline.Closed && !(head.X == tail.X && head.Y == tail.Y))
            throw Leaf.Bad(verb, "polyline", "'polyline' must be closed (closed: true or first point repeated)");
        double signed = SignedArea(pts);
        RequireSimple(pts);
        if (distance == 0) return new() { new LeafPolyline(pts, true) };
        double orient = signed > 0 ? 1 : -1;   // CCW: outward normal of edge (ex, ey) is (ey, -ex)
        int n = pts.Count;
        var result = new LeafPoint[n];
        for (int i = 0; i < n; i++)
        {
            Check(cancel);
            LeafPoint prev = pts[(i - 1 + n) % n], cur = pts[i], next = pts[(i + 1) % n];
            double e1x = cur.X - prev.X, e1y = cur.Y - prev.Y, e2x = next.X - cur.X, e2y = next.Y - cur.Y;
            double l1 = Math.Sqrt(e1x * e1x + e1y * e1y), l2 = Math.Sqrt(e2x * e2x + e2y * e2y);
            double n1x = orient * e1y / l1 * distance, n1y = -orient * e1x / l1 * distance;
            double n2x = orient * e2y / l2 * distance, n2y = -orient * e2x / l2 * distance;
            double cross = e1x * e2y - e1y * e2x;
            if (Math.Abs(cross) <= 1e-12 * l1 * l2)
            {
                result[i] = new LeafPoint(cur.X + n2x, cur.Y + n2y, cur.Z);   // collinear corner: plain shift
                continue;
            }
            // Intersect the shifted previous edge (cur + n1 + t*e1) with the shifted next edge (cur + n2 + s*e2).
            double t = ((n2x - n1x) * e2y - (n2y - n1y) * e2x) / cross;
            result[i] = new LeafPoint(cur.X + n1x + t * e1x, cur.Y + n1y + t * e1y, cur.Z);
        }
        // A large inset can reverse both axes while preserving the winding.
        for (int i = 0; i < n; i++)
        {
            Check(cancel);
            int j = (i + 1) % n;
            double dot = (pts[j].X - pts[i].X) * (result[j].X - result[i].X)
                       + (pts[j].Y - pts[i].Y) * (result[j].Y - result[i].Y);
            if (dot <= 0) throw Degenerate("polyline");
        }
        RequireSimple(result);
        double after = SignedArea(result);
        if (!double.IsFinite(after) || Math.Sign(after) != Math.Sign(signed)) throw Degenerate("polyline");
        if (distance < 0 && Math.Abs(after) >= Math.Abs(signed)) throw Degenerate("polyline");   // inward offset turned inside out
        return new() { new LeafPolyline(result, true) };
    }

    /// geom.area: enclosed plan area (shoelace), always positive; an open polyline is measured as if closed.
    public double Area(LeafPolyline polyline) => Math.Abs(SignedArea(Ring("geom.area", polyline)));

    /// geom.area over a bare point list (same rule as the polyline form).
    public double Area(IReadOnlyList<LeafPoint> points) => Area(new LeafPolyline(points, true));

    /// geom.center: centre of the points' bounding box (x, y and z).
    public LeafPoint Center(IEnumerable<LeafPoint> points)
    {
        Check(cancel);
        const string verb = "geom.center";
        if (points is null) throw Leaf.Bad(verb, "points", "'points' is required");
        double minX = double.PositiveInfinity, minY = double.PositiveInfinity, minZ = double.PositiveInfinity;
        double maxX = double.NegativeInfinity, maxY = double.NegativeInfinity, maxZ = double.NegativeInfinity;
        int count = 0;
        foreach (var p in points)
        {
            if (++count > Leaf.MaxItems) throw Leaf.Bad(verb, "points", $"at most {Leaf.MaxItems} points");
            Check(cancel);
            Leaf.Finite(verb, "points", p);
            minX = Math.Min(minX, p.X); minY = Math.Min(minY, p.Y); minZ = Math.Min(minZ, p.Z);
            maxX = Math.Max(maxX, p.X); maxY = Math.Max(maxY, p.Y); maxZ = Math.Max(maxZ, p.Z);
        }
        if (count == 0) throw Leaf.Bad(verb, "points", "'points' needs at least one point");
        return new LeafPoint((minX + maxX) / 2, (minY + maxY) / 2, (minZ + maxZ) / 2);
    }

    /// Validated vertices with consecutive duplicates and a repeated closing point removed.
    private List<LeafPoint> Ring(string verb, LeafPolyline? polyline)
    {
        if (polyline?.Points is null) throw Leaf.Bad(verb, "polyline", "'polyline' is required");
        var src = polyline.Points;
        if (src.Count < 3) throw Degenerate("polyline");
        if (src.Count > Leaf.MaxItems) throw Leaf.Bad(verb, "polyline", $"'polyline' needs 3..{Leaf.MaxItems} points");
        var pts = new List<LeafPoint>(src.Count);
        foreach (var p in src)
        {
            Check(cancel);
            Leaf.Finite(verb, "polyline", p);
            if (p.Z != src[0].Z) throw Bad(verb, "polyline", "Expected equal Z coordinates.");
            if (pts.Count == 0 || pts[^1].X != p.X || pts[^1].Y != p.Y) pts.Add(p);
        }
        if (pts.Count > 1 && pts[0].X == pts[^1].X && pts[0].Y == pts[^1].Y) pts.RemoveAt(pts.Count - 1);
        return pts;
    }

    // An offset may split a concave ring. Reject crossings instead of returning a false outline.
    private void RequireSimple(IReadOnlyList<LeafPoint> ring)
    {
        static double Side(LeafPoint a, LeafPoint b, LeafPoint p) =>
            (b.X - a.X) * (p.Y - a.Y) - (b.Y - a.Y) * (p.X - a.X);
        static bool Overlap(double a, double b, double c, double d) =>
            Math.Max(a, b) >= Math.Min(c, d) && Math.Max(c, d) >= Math.Min(a, b);

        var edges = ring.Select((a, i) => (a, b: ring[(i + 1) % ring.Count], i))
            .OrderBy(e => Math.Min(e.a.X, e.b.X)).ToArray();
        for (int i = 0; i < edges.Length; i++)
        {
            Check(cancel);
            var (a, b, first) = edges[i];
            for (int j = i + 1; j < edges.Length; j++)
            {
                Check(cancel);
                var (c, d, second) = edges[j];
                if (Math.Min(c.X, d.X) > Math.Max(a.X, b.X)) break;
                int gap = Math.Abs(first - second);
                if (gap == 1 || gap == edges.Length - 1 || !Overlap(a.Y, b.Y, c.Y, d.Y)) continue;
                if (Side(a, b, c) * Side(a, b, d) <= 0 && Side(c, d, a) * Side(c, d, b) <= 0)
                    throw Degenerate("polyline");
            }
        }
    }

    private double SignedArea(IReadOnlyList<LeafPoint> pts)
    {
        double sum = 0;
        for (int i = 0, n = pts.Count; i < n; i++)
        {
            Check(cancel);
            LeafPoint a = pts[i], b = pts[(i + 1) % n];
            sum += a.X * b.Y - b.X * a.Y;
        }
        if (sum == 0 || !double.IsFinite(sum)) throw Degenerate("polyline");
        return sum / 2;
    }
}

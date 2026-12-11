// Leaf Pieces v1 verbs on Archicad (design: plans/leaf-pieces-api-20261211.md; registry: pieces-registry.json).
// A tool reaches them as Ctx.Leaf.<Domain>.<Verb>(...), e.g. Ctx.Leaf.Draw.LwPolyline(points, closed: true).
// Contract:
// - Plain values only: LeafPoint / LeafPolyline records, string ids (Archicad GUIDs), doubles. No Tapir JSON or
//   Archicad SDK type crosses the verb boundary.
// - Units are metres (Archicad model units); angles are degrees; z is ignored by the 2D verbs.
// - One Tapir command per verb call (the plural forms batch many elements into one command). Archicad has no
//   transaction across commands: a run is "batched, fail loudly", never rolled back.
// - Every failure is a LeafPieceException carrying {code, message, arg}; a verb Archicad cannot do cleanly
//   throws code "verb_not_supported_on_host" instead of guessing.
// - Inputs are validated before any host call (finite numbers, bounded counts), so a bad argument changes nothing.
// Note: inside scripts the bare name "Leaf" resolves to the namespace; always go through Ctx.Leaf.
using System.Text.Json;
using System.Text.Json.Nodes;

namespace Leaf.Archicad;

/// A point in metres. Z defaults to 0 and is ignored by the 2D drawing verbs.
public readonly record struct LeafPoint(double X, double Y, double Z = 0);

/// Vertices in order, in metres; Closed joins the last point back to the first.
public sealed record LeafPolyline(IReadOnlyList<LeafPoint> Points, bool Closed = false);

/// layer.ensure result: the layer name and whether this call created it.
public sealed record LeafLayer(string Name, bool Created);

/// entity.props result: Kind uses ezdxf names where one fits ("lwpolyline", "circle", "arc", "text", "insert",
/// "hatch"), else the lower-case Archicad type ("slab", "wall", "zone"); Props is the raw Tapir details as plain
/// values (Dictionary / List / string / double / bool / null), lengths in metres.
public sealed record LeafEntity(string Id, string Kind, IReadOnlyDictionary<string, object?> Props);

/// The one structured error of the pieces verbs. Message is the JSON {"code","message","arg"} so the authoring loop
/// can repair from it; Code, Detail and Arg carry the same fields.
public sealed class LeafPieceException(string code, string message, string? arg = null, Exception? inner = null)
    : Exception(Format(code, message, arg), inner)
{
    public const string VerbNotSupportedOnHost = "verb_not_supported_on_host";
    public const string InvalidArgument = "invalid_argument";
    public const string NotFound = "not_found";
    public const string HostError = "host_error";

    public string Code { get; } = code;
    public string Detail { get; } = message;
    public string? Arg { get; } = arg;

    private static string Format(string code, string message, string? arg) =>
        new JsonObject { ["code"] = code, ["message"] = message, ["arg"] = arg }.ToJsonString();
}

/// Ctx.Leaf: the v1 pieces verbs implemented over the Tapir commands of one Archicad connection.
public sealed class LeafPieces
{
    internal const int MaxItems = 100_000;     // points per element, elements per batch, ids per call
    internal const int MaxNameChars = 255;
    internal const int MaxIdChars = 64;
    private readonly Archicad _ac;
    private readonly Dictionary<string, int> _layers = new(StringComparer.OrdinalIgnoreCase);

    public LeafPieces(Archicad ac)
    {
        _ac = ac ?? throw new ArgumentNullException(nameof(ac));
        Layer = new LeafLayerVerbs(this);
        Draw = new LeafDrawVerbs(this);
        Place = new LeafPlaceVerbs();
        Select = new LeafSelectVerbs(this);
        Entity = new LeafEntityVerbs(this);
        Geom = new LeafGeomVerbs();
    }

    public LeafLayerVerbs Layer { get; }
    public LeafDrawVerbs Draw { get; }
    public LeafPlaceVerbs Place { get; }
    public LeafSelectVerbs Select { get; }
    public LeafEntityVerbs Entity { get; }
    public LeafGeomVerbs Geom { get; }

    // ---- host plumbing (one Tapir command per call; Tapir failures become host_error) ------------------------

    internal JsonObject Call(string verb, string command, JsonObject parameters)
    {
        try
        {
            return _ac.Call(command, parameters) as JsonObject
                   ?? throw new LeafPieceException(LeafPieceException.HostError, $"{verb}: {command} returned no object");
        }
        catch (ArchicadException ex)
        {
            throw new LeafPieceException(LeafPieceException.HostError, $"{verb}: {ex.Message}", null, ex);
        }
    }

    /// The guids of an ElementIdsOrErrors / Elements answer; any error item fails the verb.
    internal static List<string> ElementIds(string verb, JsonObject res, int? expected = null)
    {
        var arr = res["elements"] as JsonArray
                  ?? throw new LeafPieceException(LeafPieceException.HostError, $"{verb}: answer has no 'elements' array");
        var ids = new List<string>(arr.Count);
        foreach (var item in arr)
        {
            var guid = Str(((item as JsonObject)?["elementId"] as JsonObject)?["guid"]);
            if (guid is null)
                throw new LeafPieceException(LeafPieceException.HostError, $"{verb}: {item?.ToJsonString() ?? "null element"}");
            ids.Add(guid);
        }
        if (expected is int n && ids.Count != n)
            throw new LeafPieceException(LeafPieceException.HostError, $"{verb}: expected {n} element(s), Archicad answered {ids.Count}");
        return ids;
    }

    /// Layer index for an optional layer name; null keeps the tool default layer. Unknown names fail (call Layer.Ensure).
    internal int? LayerIndex(string verb, string? layer)
    {
        if (layer is null) return null;
        Name(layer, "layer", verb);
        if (_layers.TryGetValue(layer, out var index)) return index;
        RefreshLayers(verb);
        return _layers.TryGetValue(layer, out index)
            ? index
            : throw new LeafPieceException(LeafPieceException.NotFound, $"{verb}: layer '{layer}' does not exist; call Ctx.Leaf.Layer.Ensure first", "layer");
    }

    internal bool HasLayer(string verb, string name)
    {
        if (_layers.ContainsKey(name)) return true;
        RefreshLayers(verb);
        return _layers.ContainsKey(name);
    }

    /// Reads every layer header (GetAttributesByType Layer) into the name -> index cache.
    internal void RefreshLayers(string verb)
    {
        var res = Call(verb, "GetAttributesByType", new JsonObject { ["attributeType"] = "Layer" });
        var arr = res["attributes"] as JsonArray
                  ?? throw new LeafPieceException(LeafPieceException.HostError, $"{verb}: GetAttributesByType answered no 'attributes' array");
        foreach (var item in arr)
        {
            var header = (item as JsonObject)?["attribute"] as JsonObject ?? item as JsonObject;
            var name = Str(header?["name"]);
            var index = Int(header?["index"]);
            if (name is not null && index is int i) _layers[name] = i;
        }
    }

    // ---- argument validation (fails closed before any host call) ---------------------------------------------

    internal static LeafPieceException Bad(string verb, string arg, string message) =>
        new(LeafPieceException.InvalidArgument, $"{verb}: {message}", arg);

    internal static LeafPieceException NotSupported(string verb, string why, string? arg = null) =>
        new(LeafPieceException.VerbNotSupportedOnHost, $"{verb} is not supported on Archicad: {why}", arg);

    internal static void Name(string? value, string arg, string verb = "leaf")
    {
        if (string.IsNullOrWhiteSpace(value) || value.Length > MaxNameChars)
            throw Bad(verb, arg, $"'{arg}' must be a non-empty string of at most {MaxNameChars} characters");
    }

    internal static void Color(string verb, int color)
    {
        if (color is < 0 or > 256) throw Bad(verb, "color", "'color' must be an ACI index 0..256");
    }

    internal static double Finite(string verb, string arg, double value) =>
        double.IsFinite(value) ? value : throw Bad(verb, arg, $"'{arg}' must be a finite number");

    internal static LeafPoint Finite(string verb, string arg, LeafPoint p) =>
        double.IsFinite(p.X) && double.IsFinite(p.Y) && double.IsFinite(p.Z)
            ? p : throw Bad(verb, arg, $"'{arg}' must have finite x, y and z");

    internal static JsonObject XY(LeafPoint p) => new() { ["x"] = p.X, ["y"] = p.Y };

    /// Validated plan coordinates; a closed outline gets its first point repeated at the end (Tapir's closed form).
    internal static JsonArray Coords(string verb, string arg, IReadOnlyList<LeafPoint>? points, int min, bool close)
    {
        if (points is null) throw Bad(verb, arg, $"'{arg}' is required");
        if (points.Count < min || points.Count > MaxItems) throw Bad(verb, arg, $"'{arg}' needs {min}..{MaxItems} points");
        var arr = new JsonArray();
        foreach (var p in points) arr.Add(XY(Finite(verb, arg, p)));
        var last = points[points.Count - 1];
        if (close && (points[0].X != last.X || points[0].Y != last.Y)) arr.Add(XY(points[0]));
        return arr;
    }

    internal static List<string> IdList(string verb, IEnumerable<string>? ids)
    {
        if (ids is null) throw Bad(verb, "ids", "'ids' is required");
        var list = new List<string>();
        foreach (var id in ids)
        {
            if (list.Count >= MaxItems) throw Bad(verb, "ids", $"at most {MaxItems} ids per call");
            if (string.IsNullOrWhiteSpace(id) || id.Length > MaxIdChars) throw Bad(verb, "ids", "every id must be a non-empty string of at most 64 characters");
            list.Add(id);
        }
        if (list.Count == 0) throw Bad(verb, "ids", "'ids' needs at least one id");
        return list;
    }

    internal static JsonArray IdArray(IEnumerable<string> ids) =>
        new(ids.Select(i => (JsonNode)new JsonObject { ["elementId"] = new JsonObject { ["guid"] = i } }).ToArray());

    /// ezdxf kind (or an Archicad host kind) -> Tapir ElementType; an unmapped kind fails as not supported.
    internal static string HostType(string verb, string? kind) => kind switch
    {
        "lwpolyline" or "line" => "PolyLine",
        "circle" => "Circle",
        "arc" => "Arc",
        "text" or "mtext" => "Text",
        "insert" or "object" => "Object",
        "hatch" => "Hatch",
        "slab" => "Slab",
        "wall" => "Wall",
        "zone" => "Zone",
        null or "" => throw Bad(verb, "kind", "'kind' is required"),
        _ => throw NotSupported(verb, $"kind '{kind}' has no Archicad element type", "kind"),
    };

    /// Tapir ElementType -> the kind entity.props reports.
    internal static string KindOf(string type) => type switch
    {
        "PolyLine" => "lwpolyline",
        "Circle" => "circle",
        "Arc" => "arc",
        "Text" => "text",
        "Object" => "insert",
        "Hatch" => "hatch",
        _ => type.ToLowerInvariant(),
    };

    internal static string? Str(JsonNode? n) => n is JsonValue v && v.TryGetValue<string>(out var s) ? s : null;

    internal static int? Int(JsonNode? n)
    {
        if (n is not JsonValue v) return null;
        if (v.TryGetValue<int>(out var i)) return i;
        if (v.TryGetValue<long>(out var l) && l >= int.MinValue && l <= int.MaxValue) return (int)l;
        if (v.TryGetValue<double>(out var d) && d == Math.Floor(d) && d >= int.MinValue && d <= int.MaxValue) return (int)d;
        if (v.TryGetValue<string>(out var s) && int.TryParse(s, out i)) return i;
        if (v.TryGetValue<JsonElement>(out var e) && e.ValueKind == JsonValueKind.Number && e.TryGetInt32(out i)) return i;
        return null;
    }

    /// Any Tapir JSON as plain .NET values (Dictionary / List / string / double / bool / null).
    internal static object? Plain(JsonNode? node)
    {
        if (node is null) return null;
        using var doc = JsonDocument.Parse(node.ToJsonString());
        return PlainOf(doc.RootElement);
    }

    private static object? PlainOf(JsonElement e) => e.ValueKind switch
    {
        JsonValueKind.Object => (object?)e.EnumerateObject().Aggregate(new Dictionary<string, object?>(StringComparer.Ordinal),
            (d, p) => { d[p.Name] = PlainOf(p.Value); return d; }),
        JsonValueKind.Array => e.EnumerateArray().Select(x => PlainOf(x)).ToList(),
        JsonValueKind.String => e.GetString(),
        JsonValueKind.Number => e.GetDouble(),
        JsonValueKind.True => true,
        JsonValueKind.False => false,
        _ => null,
    };
}

/// layer.ensure over Tapir GetAttributesByType + CreateLayers.
public sealed class LeafLayerVerbs
{
    private readonly LeafPieces _leaf;
    internal LeafLayerVerbs(LeafPieces leaf) => _leaf = leaf;

    /// Creates the layer unless one with that name (case-insensitive) exists. Archicad layers carry no colour, so
    /// color is validated (ACI 0..256) and otherwise ignored; element colour comes from Archicad pens.
    public LeafLayer Ensure(string name, int color = 7)
    {
        const string verb = "layer.ensure";
        LeafPieces.Name(name, "name", verb);
        LeafPieces.Color(verb, color);
        if (_leaf.HasLayer(verb, name)) return new LeafLayer(name, false);
        var res = _leaf.Call(verb, "CreateLayers", new JsonObject
        {
            ["layerDataArray"] = new JsonArray(new JsonObject { ["name"] = name }),
            ["overwriteExisting"] = false,
        });
        var first = (res["attributeIds"] as JsonArray)?.FirstOrDefault() as JsonObject;
        if (first is null || first["error"] is not null)
            throw new LeafPieceException(LeafPieceException.HostError, $"{verb}: CreateLayers {first?.ToJsonString() ?? "answered nothing"}", "name");
        if (!_leaf.HasLayer(verb, name))
            throw new LeafPieceException(LeafPieceException.HostError, $"{verb}: layer '{name}' missing on read-back", "name");
        return new LeafLayer(name, true);
    }
}

/// draw.* over Tapir CreatePolylines / CreateCircles / CreateArcs / CreateSlabs / CreateZones. Metres, degrees.
/// color is validated (ACI 0..256) and ignored: Archicad draws with pens, not ACI colours.
public sealed class LeafDrawVerbs
{
    private readonly LeafPieces _leaf;
    internal LeafDrawVerbs(LeafPieces leaf) => _leaf = leaf;

    /// draw.lwpolyline: one 2D polyline (CreatePolylines). closed repeats the first point at the end.
    public string LwPolyline(IReadOnlyList<LeafPoint> points, bool closed = false, string? layer = null, int color = 256) =>
        LwPolylines(new[] { points }, closed, layer, color)[0];

    /// draw.lwpolyline batched: every polyline in one CreatePolylines command; ids in input order.
    public List<string> LwPolylines(IEnumerable<IReadOnlyList<LeafPoint>> polylines, bool closed = false, string? layer = null, int color = 256)
    {
        const string verb = "draw.lwpolyline";
        if (polylines is null) throw LeafPieces.Bad(verb, "points", "'points' is required");
        LeafPieces.Color(verb, color);
        var data = new JsonArray();
        foreach (var pts in polylines)
        {
            if (data.Count >= LeafPieces.MaxItems) throw LeafPieces.Bad(verb, "points", $"at most {LeafPieces.MaxItems} polylines per call");
            data.Add(new JsonObject { ["coordinates"] = LeafPieces.Coords(verb, "points", pts, closed ? 3 : 2, closed) });
        }
        return Create(verb, "CreatePolylines", "polylinesData", data, layer);
    }

    /// draw.line: a two-point polyline (Archicad has no separate line verb in Tapir 2.2's SDK wrapper).
    public string Line(LeafPoint start, LeafPoint end, string? layer = null, int color = 256)
    {
        const string verb = "draw.line";
        LeafPieces.Color(verb, color);
        LeafPieces.Finite(verb, "start", start);
        LeafPieces.Finite(verb, "end", end);
        if (start.X == end.X && start.Y == end.Y) throw LeafPieces.Bad(verb, "end", "'start' and 'end' must differ in plan");
        var data = new JsonArray(new JsonObject { ["coordinates"] = new JsonArray(LeafPieces.XY(start), LeafPieces.XY(end)) });
        return Create(verb, "CreatePolylines", "polylinesData", data, layer)[0];
    }

    /// draw.circle: a native Archicad Circle (Tapir CreateCircles), radius in metres.
    public string Circle(LeafPoint center, double radius, string? layer = null, int color = 256)
    {
        const string verb = "draw.circle";
        LeafPieces.Color(verb, color);
        LeafPieces.Finite(verb, "center", center);
        if (!(LeafPieces.Finite(verb, "radius", radius) > 0)) throw LeafPieces.Bad(verb, "radius", "'radius' must be positive");
        var data = new JsonArray(new JsonObject { ["origin"] = LeafPieces.XY(center), ["radius"] = radius });
        return Create(verb, "CreateCircles", "circlesData", data, layer)[0];
    }

    /// draw.arc: a native Archicad Arc (Tapir CreateArcs), counter-clockwise from start_angle to end_angle in degrees
    /// (sent to Tapir in radians).
    public string Arc(LeafPoint center, double radius, double startAngle, double endAngle, string? layer = null, int color = 256)
    {
        const string verb = "draw.arc";
        LeafPieces.Color(verb, color);
        LeafPieces.Finite(verb, "center", center);
        if (!(LeafPieces.Finite(verb, "radius", radius) > 0)) throw LeafPieces.Bad(verb, "radius", "'radius' must be positive");
        if (Math.Abs(LeafPieces.Finite(verb, "start_angle", startAngle)) > 360) throw LeafPieces.Bad(verb, "start_angle", "'start_angle' must be within -360..360 degrees");
        if (Math.Abs(LeafPieces.Finite(verb, "end_angle", endAngle)) > 360) throw LeafPieces.Bad(verb, "end_angle", "'end_angle' must be within -360..360 degrees");
        if (startAngle == endAngle) throw LeafPieces.Bad(verb, "end_angle", "'start_angle' and 'end_angle' must differ");
        var data = new JsonArray(new JsonObject
        {
            ["origin"] = LeafPieces.XY(center), ["radius"] = radius,
            ["begAngle"] = startAngle * Math.PI / 180, ["endAngle"] = endAngle * Math.PI / 180,
        });
        return Create(verb, "CreateArcs", "arcsData", data, layer)[0];
    }

    /// draw.text: not on Archicad in v1 (Tapir text height is paper millimetres, not model metres).
    public string Text(string text, LeafPoint at, double height, double width = 0, double rotation = 0, string? layer = null, int color = 256) =>
        throw LeafPieces.NotSupported("draw.text", "Archicad text height is in paper millimetres; no model-unit mapping in v1");

    /// draw.region: a closed area, made as the host element named by @as, which is required (never implicit):
    /// "slab" -> CreateSlabs (thickness > 0 in metres, level = Z of the reference plane in metres);
    /// "zone" -> CreateZones (name, numbered in call order; thickness and level unused). Returns the element id.
    public string Region(IReadOnlyList<LeafPoint> outline, string @as, double thickness = 0, double level = 0, string? layer = null, string? name = null) =>
        Regions(new[] { outline }, @as, thickness, level, layer, name)[0];

    /// draw.region batched: every outline in one CreateSlabs or CreateZones command; ids in input order.
    public List<string> Regions(IEnumerable<IReadOnlyList<LeafPoint>> outlines, string @as, double thickness = 0, double level = 0, string? layer = null, string? name = null)
    {
        const string verb = "draw.region";
        if (outlines is null) throw LeafPieces.Bad(verb, "outline", "'outline' is required");
        if (@as is not ("slab" or "zone")) throw LeafPieces.Bad(verb, "as", "'as' must be \"slab\" or \"zone\" (Archicad needs the region's element type)");
        LeafPieces.Finite(verb, "level", level);
        LeafPieces.Finite(verb, "thickness", thickness);
        if (@as == "slab" && !(thickness > 0)) throw LeafPieces.Bad(verb, "thickness", "a slab region needs 'thickness' > 0 (metres)");
        if (name is not null) LeafPieces.Name(name, "name", verb);
        var data = new JsonArray();
        foreach (var outline in outlines)
        {
            if (data.Count >= LeafPieces.MaxItems) throw LeafPieces.Bad(verb, "outline", $"at most {LeafPieces.MaxItems} regions per call");
            var coords = LeafPieces.Coords(verb, "outline", outline, 3, close: @as == "zone");
            data.Add(@as == "slab"
                ? new JsonObject { ["level"] = level, ["thickness"] = thickness, ["polygonCoordinates"] = coords }
                : new JsonObject
                {
                    ["name"] = name ?? "Zone", ["numberStr"] = (data.Count + 1).ToString(System.Globalization.CultureInfo.InvariantCulture),
                    ["geometry"] = new JsonObject { ["polygonCoordinates"] = coords },
                });
        }
        return @as == "slab"
            ? Create(verb, "CreateSlabs", "slabsData", data, layer)
            : Create(verb, "CreateZones", "zonesData", data, layer);
    }

    private List<string> Create(string verb, string command, string key, JsonArray data, string? layer)
    {
        var index = _leaf.LayerIndex(verb, layer);
        if (data.Count == 0) return new();
        if (index is int li)
            foreach (var item in data) item!["layerIndex"] = li;
        return LeafPieces.ElementIds(verb, _leaf.Call(verb, command, new JsonObject { [key] = data }), data.Count);
    }
}

/// place.*: object placement is not mapped on Archicad in v1.
public sealed class LeafPlaceVerbs
{
    internal LeafPlaceVerbs() { }

    /// place.insert: not on Archicad in v1 (library part names and GDL sizes do not map to AutoCAD blocks).
    public string Insert(string block, LeafPoint at, double scale = 1, double rotation = 0, string? layer = null, int color = 256) =>
        throw LeafPieces.NotSupported("place.insert", "Archicad library-part placement is not mapped in v1", "block");
}

/// select.* over Tapir GetElementsByType / GetSelectedElements.
public sealed class LeafSelectVerbs
{
    private readonly LeafPieces _leaf;
    internal LeafSelectVerbs(LeafPieces leaf) => _leaf = leaf;

    /// select.by_layer: not on Archicad in v1 (Tapir details do not report a layer this SDK can match by name).
    public List<string> ByLayer(string layer, string? kind = null) =>
        throw LeafPieces.NotSupported("select.by_layer", "element layers are not readable by name through Tapir in v1", "layer");

    /// select.by_kind: every element of a kind, in Archicad order. kind is an ezdxf name ("lwpolyline" and "line"
    /// both mean Archicad PolyLine; "circle", "arc", "text", "insert", "hatch") or an Archicad kind ("slab", "wall",
    /// "zone", "object"). The layer filter is not supported on Archicad.
    public List<string> ByKind(string kind, string? layer = null)
    {
        const string verb = "select.by_kind";
        var type = LeafPieces.HostType(verb, kind);
        if (layer is not null) throw LeafPieces.NotSupported(verb, "the layer filter needs element layers, which v1 cannot read", "layer");
        return LeafPieces.ElementIds(verb, _leaf.Call(verb, "GetElementsByType", new JsonObject { ["elementType"] = type }));
    }

    /// select.picked: the user's current Archicad selection, optionally only one kind (read with GetDetailsOfElements).
    public List<string> Picked(string? kind = null)
    {
        const string verb = "select.picked";
        var type = kind is null ? null : LeafPieces.HostType(verb, kind);
        var ids = LeafPieces.ElementIds(verb, _leaf.Call(verb, "GetSelectedElements", new JsonObject()));
        if (type is null || ids.Count == 0) return ids;
        var details = _leaf.Call(verb, "GetDetailsOfElements", new JsonObject { ["elements"] = LeafPieces.IdArray(ids) })["detailsOfElements"] as JsonArray
                      ?? throw new LeafPieceException(LeafPieceException.HostError, $"{verb}: answer has no 'detailsOfElements' array");
        var picked = new List<string>(ids.Count);
        for (int i = 0; i < ids.Count && i < details.Count; i++)
            if (LeafPieces.Str((details[i] as JsonObject)?["type"]) == type) picked.Add(ids[i]);
        return picked;
    }
}

/// entity.* over Tapir GetDetailsOfElements / MoveElements / DeleteElements.
public sealed class LeafEntityVerbs
{
    private readonly LeafPieces _leaf;
    internal LeafEntityVerbs(LeafPieces leaf) => _leaf = leaf;

    /// entity.props: one element's kind and raw Tapir details as plain values. An unknown id fails with not_found.
    public LeafEntity Props(string id)
    {
        const string verb = "entity.props";
        var ids = LeafPieces.IdList(verb, new[] { id });
        var res = _leaf.Call(verb, "GetDetailsOfElements", new JsonObject { ["elements"] = LeafPieces.IdArray(ids) });
        var entry = (res["detailsOfElements"] as JsonArray)?.FirstOrDefault() as JsonObject;
        if (entry is null || entry["error"] is not null)
            throw new LeafPieceException(LeafPieceException.NotFound, $"{verb}: element '{id}' not found", "id");
        var type = LeafPieces.Str(entry["type"]) ?? "";
        var props = LeafPieces.Plain(entry) as Dictionary<string, object?> ?? new Dictionary<string, object?>();
        return new LeafEntity(id, LeafPieces.KindOf(type), props);
    }

    /// entity.set: not on Archicad in v1 (layer and colour changes through SetDetailsOfElements are unverified).
    public bool Set(string id, string? layer = null, int? color = null) =>
        throw LeafPieces.NotSupported("entity.set", "layer and colour edits are not mapped in v1", layer is null ? "color" : "layer");

    /// entity.move: moves elements by (dx, dy, dz) metres in one MoveElements command and returns the same ids.
    /// copy is not supported (Tapir MoveElements does not answer the copies' ids). Any missing element fails.
    public List<string> Move(IEnumerable<string> ids, double dx, double dy, double dz = 0, bool copy = false)
    {
        const string verb = "entity.move";
        if (copy) throw LeafPieces.NotSupported(verb, "Tapir MoveElements does not return the ids of copies", "copy");
        var list = LeafPieces.IdList(verb, ids);
        LeafPieces.Finite(verb, "dx", dx); LeafPieces.Finite(verb, "dy", dy); LeafPieces.Finite(verb, "dz", dz);
        var res = _leaf.Call(verb, "MoveElements", new JsonObject
        {
            ["elementsWithMoveVectors"] = new JsonArray(list.Select(i => (JsonNode)new JsonObject
            {
                ["elementId"] = new JsonObject { ["guid"] = i },
                ["moveVector"] = new JsonObject { ["x"] = dx, ["y"] = dy, ["z"] = dz },
                ["copy"] = false,
            }).ToArray()),
        });
        if (res["executionResults"] is JsonArray results)
            for (int i = 0; i < results.Count; i++)
                if ((results[i] as JsonObject)?["success"] is JsonValue ok && ok.TryGetValue<bool>(out var s) && !s)
                    throw new LeafPieceException(LeafPieceException.NotFound, $"{verb}: element '{(i < list.Count ? list[i] : "?")}' could not be moved: {results[i]!.ToJsonString()}", "ids");
        return list;
    }

    /// entity.delete: deletes in one DeleteElements command; returns how many Archicad reported deleted.
    public int Delete(IEnumerable<string> ids)
    {
        const string verb = "entity.delete";
        var list = LeafPieces.IdList(verb, ids);
        var res = _leaf.Call(verb, "DeleteElements", new JsonObject { ["elements"] = LeafPieces.IdArray(list) });
        if (res["executionResults"] is not JsonArray results) return list.Count;
        return results.Count(r => (r as JsonObject)?["success"] is JsonValue ok && ok.TryGetValue<bool>(out var s) && s);
    }
}

/// geom.*: pure C#, no host calls; the same math as AutoCAD's leaf-std. Lengths in metres.
public sealed class LeafGeomVerbs
{
    internal LeafGeomVerbs() { }

    /// geom.grid: rows x cols points from origin, row-major (row 0 first, x varies fastest); z = origin.Z.
    public List<LeafPoint> Grid(LeafPoint origin, int rows, int cols, double dx, double dy)
    {
        const string verb = "geom.grid";
        LeafPieces.Finite(verb, "origin", origin);
        if (rows is < 1 or > 1000) throw LeafPieces.Bad(verb, "rows", "'rows' must be 1..1000");
        if (cols is < 1 or > 1000) throw LeafPieces.Bad(verb, "cols", "'cols' must be 1..1000");
        LeafPieces.Finite(verb, "dx", dx); LeafPieces.Finite(verb, "dy", dy);
        var pts = new List<LeafPoint>(rows * cols);
        for (int r = 0; r < rows; r++)
            for (int c = 0; c < cols; c++)
                pts.Add(new LeafPoint(origin.X + c * dx, origin.Y + r * dy, origin.Z));
        return pts;
    }

    /// geom.offset: a closed polygon offset by distance with mitred corners. Positive grows it (outward), negative
    /// shrinks it (inward), whatever the outline's winding; the result keeps the input winding. An inward offset that
    /// collapses the polygon returns an empty list. An open polyline fails (only closed outlines are offset in v1).
    public List<LeafPolyline> Offset(LeafPolyline polyline, double distance)
    {
        const string verb = "geom.offset";
        LeafPieces.Finite(verb, "distance", distance);
        var pts = Ring(verb, polyline);
        LeafPoint head = polyline.Points[0], tail = polyline.Points[polyline.Points.Count - 1];
        if (!polyline.Closed && !(head.X == tail.X && head.Y == tail.Y))
            throw LeafPieces.Bad(verb, "polyline", "'polyline' must be closed (closed: true or first point repeated)");
        if (pts.Count < 3) throw LeafPieces.Bad(verb, "polyline", "'polyline' needs at least 3 distinct points");
        double signed = SignedArea(pts);
        if (signed == 0) throw LeafPieces.Bad(verb, "polyline", "'polyline' encloses no area");
        if (distance == 0) return new() { new LeafPolyline(pts, true) };
        double orient = signed > 0 ? 1 : -1;   // CCW: outward normal of edge (ex, ey) is (ey, -ex)
        int n = pts.Count;
        var result = new LeafPoint[n];
        for (int i = 0; i < n; i++)
        {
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
        double after = SignedArea(result);
        if (!double.IsFinite(after) || Math.Sign(after) != Math.Sign(signed)) return new();
        if (distance < 0 && Math.Abs(after) >= Math.Abs(signed)) return new();   // inward offset turned inside out
        return new() { new LeafPolyline(result, true) };
    }

    /// geom.area: enclosed plan area (shoelace), always positive; an open polyline is measured as if closed.
    public double Area(LeafPolyline polyline) => Math.Abs(SignedArea(Ring("geom.area", polyline)));

    /// geom.area over a bare point list (same rule as the polyline form).
    public double Area(IReadOnlyList<LeafPoint> points) => Area(new LeafPolyline(points, true));

    /// geom.center: centre of the points' bounding box (x, y and z).
    public LeafPoint Center(IEnumerable<LeafPoint> points)
    {
        const string verb = "geom.center";
        if (points is null) throw LeafPieces.Bad(verb, "points", "'points' is required");
        double minX = double.PositiveInfinity, minY = double.PositiveInfinity, minZ = double.PositiveInfinity;
        double maxX = double.NegativeInfinity, maxY = double.NegativeInfinity, maxZ = double.NegativeInfinity;
        int count = 0;
        foreach (var p in points)
        {
            if (++count > LeafPieces.MaxItems) throw LeafPieces.Bad(verb, "points", $"at most {LeafPieces.MaxItems} points");
            LeafPieces.Finite(verb, "points", p);
            minX = Math.Min(minX, p.X); minY = Math.Min(minY, p.Y); minZ = Math.Min(minZ, p.Z);
            maxX = Math.Max(maxX, p.X); maxY = Math.Max(maxY, p.Y); maxZ = Math.Max(maxZ, p.Z);
        }
        if (count == 0) throw LeafPieces.Bad(verb, "points", "'points' needs at least one point");
        return new LeafPoint((minX + maxX) / 2, (minY + maxY) / 2, (minZ + maxZ) / 2);
    }

    /// Validated vertices with consecutive duplicates and a repeated closing point removed.
    private static List<LeafPoint> Ring(string verb, LeafPolyline? polyline)
    {
        if (polyline?.Points is null) throw LeafPieces.Bad(verb, "polyline", "'polyline' is required");
        var src = polyline.Points;
        if (src.Count < 2 || src.Count > LeafPieces.MaxItems) throw LeafPieces.Bad(verb, "polyline", $"'polyline' needs 2..{LeafPieces.MaxItems} points");
        var pts = new List<LeafPoint>(src.Count);
        foreach (var p in src)
        {
            LeafPieces.Finite(verb, "polyline", p);
            if (pts.Count == 0 || pts[^1].X != p.X || pts[^1].Y != p.Y) pts.Add(p);
        }
        if (pts.Count > 1 && pts[0].X == pts[^1].X && pts[0].Y == pts[^1].Y) pts.RemoveAt(pts.Count - 1);
        return pts;
    }

    private static double SignedArea(IReadOnlyList<LeafPoint> pts)
    {
        double sum = 0;
        for (int i = 0, n = pts.Count; i < n; i++)
        {
            LeafPoint a = pts[i], b = pts[(i + 1) % n];
            sum += a.X * b.Y - b.X * a.Y;
        }
        return sum / 2;
    }
}

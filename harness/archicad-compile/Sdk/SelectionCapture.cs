using System.Text.Json;
using System.Text.Json.Nodes;
using ArchicadHost = Leaf.Archicad.Archicad;

namespace Leaf.Archicad.Bridge;

internal static class SelectionCapture
{
    // Use the same metre precision as CADbridge without a WPF dependency.
    private readonly record struct Point3D(double X, double Y, double Z)
    {
        public double Length => Math.Sqrt(X * X + Y * Y + Z * Z);
        public static Point3D operator -(Point3D a, Point3D b) => new(a.X - b.X, a.Y - b.Y, a.Z - b.Z);
    }

    internal const int MaxBytes = 440 * 1024;
    private const string MarkProperty = "General_ElementID";

    internal static List<ElementId> ReviewSelection(ArchicadHost ac, CancellationToken ct) =>
        ReviewItems(ac, ct).Select(item => item.Id).ToList();

    // Archicad can select a whole curtain wall while leaving its panels unselectable.
    // Keep the original details for ordinary items. Only child panels need another read.
    private static IEnumerable<(ElementId Id, JsonObject? Details)> ReviewItems(ArchicadHost ac, CancellationToken ct)
    {
        ct.ThrowIfCancellationRequested();
        List<ElementId> ids;
        try { ids = ac.GetSelection(); }
        catch (NullReferenceException ex)
        {
            // The SDK expects every selected item to contain elementId.guid.
            throw new InvalidOperationException("Archicad returned incomplete selection identifiers.", ex);
        }
        if (ids.Count == 0) throw new InvalidOperationException("Select elements in Archicad before capturing.");
        ValidateIds(ids);
        var seen = ids.Select(id => Guid.Parse(id.Guid)).ToHashSet();
        foreach (var batch in ids.Chunk(100))
        {
            ct.ThrowIfCancellationRequested();
            var details = ac.GetDetails(batch);
            if (details.Count != batch.Length) throw Incomplete();
            var rows = batch.Select((id, i) => CheckedRow(details[i], Guid.Parse(id.Guid))).ToArray();
            var walls = batch.Where((id, i) => Text(rows[i]["type"]) == "CurtainWall").ToArray();
            JsonArray? children = null;
            if (walls.Length > 0)
            {
                ct.ThrowIfCancellationRequested();
                var result = ac.Call("GetSubelementsOfHierarchicalElements", new JsonObject { ["elements"] = ElementIds(walls) });
                children = result["subelements"] as JsonArray;
                if (children == null || children.Count != walls.Length) throw Incomplete();
            }
            var wall = 0;
            for (var i = 0; i < batch.Length; ++i)
            {
                ct.ThrowIfCancellationRequested();
                var type = Text(rows[i]["type"]);
                if (string.IsNullOrWhiteSpace(type) || type != type.Trim()) throw Incomplete();
                if (type != "CurtainWall")
                {
                    yield return (batch[i], rows[i]);
                    continue;
                }
                var group = CheckedRow(children![wall++], Guid.Parse(batch[i].Guid));
                if (group["cWallPanels"] is not JsonArray { Count: > 0 } panels) throw Incomplete();
                foreach (var panel in panels)
                {
                    if (panel is not JsonObject item || item["error"] != null || item["elementId"] is not JsonObject id ||
                        Text(id["guid"]) is not { Length: 36 } value || !Guid.TryParseExact(value, "D", out var guid) ||
                        guid == Guid.Empty || !seen.Add(guid)) throw Incomplete();
                    yield return (new ElementId(value), null);
                }
            }
        }
    }

    internal static JsonObject Capture(ArchicadHost ac, CancellationToken ct)
    {
        var elements = new JsonArray();
        var selected = new JsonArray();
        var types = new JsonArray();
        var seenTypes = new HashSet<string>(StringComparer.Ordinal);
        var snapshot = new JsonObject
        {
            ["version"] = 1, ["elements"] = elements, ["selectedIds"] = selected, ["coveredTypes"] = types
        };
        foreach (var items in ReviewItems(ac, ct).Chunk(100))
        {
            ct.ThrowIfCancellationRequested();
            var batch = items.Select(item => item.Id).ToArray();
            var panels = items.Where(item => item.Details == null).Select(item => item.Id).ToArray();
            var data = panels.Length == 0 ? new JsonArray() : ac.GetDetails(panels);
            if (data.Count != panels.Length) throw Incomplete();
            var details = new JsonArray();
            var index = 0;
            foreach (var item in items)
            {
                var detail = item.Details ?? CheckedRow(data[index++], Guid.Parse(item.Id.Guid));
                if (item.Details == null && Text(detail["type"]) != "CurtainWallPanel") throw Incomplete();
                details.Add(detail.DeepClone());
            }
            var rows = Enrich(ac, batch, details, ct);
            foreach (var item in rows)
            {
                var row = item!.AsObject();
                var kind = row["type"]!.GetValue<string>();
                if (seenTypes.Add(kind)) types.Add(kind);
                selected.Add(row["elementId"]!["guid"]!.GetValue<string>());
                elements.Add(row.DeepClone());
            }
            // Count escaped UTF-8 JSON including IDs and type coverage. Never truncate the selection.
            if (JsonSerializer.SerializeToUtf8Bytes(snapshot).Length > MaxBytes)
                throw new InvalidOperationException($"The selection exceeds {MaxBytes / 1024} KiB. Select fewer elements in Archicad.");
        }
        ct.ThrowIfCancellationRequested();
        return snapshot;
    }

    // The caller supplies the existing session and its GetDetailsOfElements result. The additional
    // reads below never request details recursively or expand the request to unselected elements.
    internal static JsonArray Enrich(ArchicadHost ac, IReadOnlyList<ElementId> ids, JsonArray details, CancellationToken ct)
    {
        ct.ThrowIfCancellationRequested();
        if (ids.Count == 0 || details.Count != ids.Count) throw Incomplete();
        ValidateIds(ids);
        var rows = new JsonArray();
        var openings = new List<int>();
        for (var i = 0; i < ids.Count; ++i)
        {
            var guid = Guid.Parse(ids[i].Guid);
            var item = CheckedRow(details[i], guid);
            var kind = Text(item["type"]);
            if (string.IsNullOrWhiteSpace(kind) || kind != kind.Trim()) throw Incomplete();
            var row = new JsonObject
            {
                ["elementId"] = new JsonObject { ["guid"] = guid.ToString("D") },
                ["type"] = kind == "Polyline" ? "PolyLine" : kind
            };
            var body = item["details"] as JsonObject;
            if (body == null || body.Count == 0 || body["error"] != null ||
                body["typeSpecificDetails"] is JsonObject nested && nested["error"] != null)
            {
                // Tapir directs Opening reads to GetOpeningDetails on Archicad 29 and later.
                if (kind != "Opening") throw Incomplete();
                openings.Add(i);
            }
            else
            {
                row["details"] = body.DeepClone();
                if (kind == "CurtainWallPanel") AddPanelDimensions(body, row);
            }
            foreach (var field in new[] { "floorIndex", "layerIndex" })
            {
                var index = item[field] ?? body?[field];
                if (index == null) continue;
                if (index is not JsonValue value || !value.TryGetValue<int>(out var number)) throw Incomplete();
                row[field] = number;
            }
            if (Text(item["id"]) is { Length: > 0 } id) row["mark"] = id;
            rows.Add(row);
        }

        if (openings.Count > 0)
        {
            ct.ThrowIfCancellationRequested();
            var request = new JsonObject { ["elements"] = ElementIds(openings.Select(i => ids[i])) };
            var result = ac.Call("GetOpeningDetails", request);
            if (result["openings"] is not JsonArray data || data.Count != openings.Count) throw Incomplete();
            for (var i = 0; i < data.Count; ++i)
            {
                var index = openings[i];
                var opening = CheckedRow(data[i], Guid.Parse(ids[index].Guid));
                if (opening["exists"]?.GetValue<bool>() != true || opening["geometry"] is not JsonObject { Count: > 0 })
                    throw Incomplete();
                rows[index]!["details"] = opening.DeepClone();
            }
        }
        AddBounds(ac, ids, rows, ct);
        AddMarks(ac, ids, rows, ct);
        ct.ThrowIfCancellationRequested();
        return rows;
    }

    private static void ValidateIds(IReadOnlyList<ElementId> ids)
    {
        var seen = new HashSet<Guid>();
        foreach (var id in ids)
            if (id.Guid?.Length != 36 || !Guid.TryParseExact(id.Guid, "D", out var guid) ||
                guid == Guid.Empty || !seen.Add(guid))
                throw new InvalidOperationException("Archicad returned an invalid or duplicate element ID.");
    }

    // Explicit Tapir element batches use positional results. Some versions also echo the GUID.
    private static JsonObject CheckedRow(JsonNode? node, Guid expected)
    {
        if (node is not JsonObject row || row["error"] != null) throw Incomplete();
        if (row.ContainsKey("elementId") && (row["elementId"] is not JsonObject id ||
            !Guid.TryParseExact(Text(id["guid"]), "D", out var guid) || guid != expected)) throw Incomplete();
        return row;
    }

    private static InvalidOperationException Incomplete() =>
        new("Archicad returned incomplete or mismatched element details. Select supported elements and try again.");

    private static string? Text(JsonNode? node) =>
        node is JsonValue value && value.TryGetValue<string>(out var text) ? text : null;

    private static JsonArray ElementIds(IEnumerable<ElementId> ids) =>
        new(ids.Select(id => (JsonNode)new JsonObject { ["elementId"] = new JsonObject { ["guid"] = id.Guid } }).ToArray());

    // Measure only upright rectangular faces, in metres, at any plan bearing. A world-aligned
    // bounding box is not a panel width. Leave irregular or tilted faces for manual review.
    private static void AddPanelDimensions(JsonObject body, JsonObject row)
    {
        const double tolerance = 1e-7;
        var shape = body["typeSpecificDetails"] as JsonObject ?? body;
        if (shape["polygonCoordinates"] is not JsonArray { Count: 4 or 5 } polygon ||
            shape["holes"] is JsonArray { Count: > 0 } || shape["arcs"] is JsonArray { Count: > 0 } ||
            shape["isDegenerate"]?.GetValue<bool>() == true) return;
        var points = new Point3D[polygon.Count];
        for (var i = 0; i < points.Length; ++i)
        {
            if (polygon[i] is not JsonObject point || Number(point["x"]) is not double x ||
                Number(point["y"]) is not double y || Number(point["z"]) is not double z) return;
            points[i] = new Point3D(x, y, z);
        }
        if (points.Length == 5 && (points[4] - points[0]).Length > tolerance) return;
        var width = points[1] - points[0];
        var height = points[3] - points[0];
        if (Math.Abs(width.Z) > tolerance) (width, height) = (height, width);
        if (!double.IsFinite(width.Length) || !double.IsFinite(height.Length) ||
            width.Length <= tolerance || Math.Abs(height.Z) <= tolerance ||
            Math.Abs(width.Z) > tolerance || Math.Abs(height.X) > tolerance || Math.Abs(height.Y) > tolerance ||
            (points[2] - points[0] - width - height).Length > tolerance) return;
        row["properties"] = new JsonObject { ["width"] = width.Length, ["height"] = height.Length };
    }

    private static double? Number(JsonNode? node)
    {
        if (node is not JsonValue value) return null;
        if (value.TryGetValue<double>(out var number) && double.IsFinite(number)) return number;
        return value.TryGetValue<int>(out var integer) ? integer : null;
    }

    // Graphisoft returns one result or error per input, in request order. A short result cannot
    // safely be matched by position. Optional fields stay absent on unsupported hosts or elements.
    private static JsonArray? Optional(ArchicadHost ac, string command, JsonObject parameters,
        string key, int count, CancellationToken ct)
    {
        ct.ThrowIfCancellationRequested();
        try
        {
            var response = ac.Call(command, parameters);
            return response is JsonObject obj && obj[key] is JsonArray items && items.Count == count ? items : null;
        }
        catch (Exception ex) when (ex is ArchicadException or NotSupportedException or HttpRequestException)
        {
            return null;
        }
    }

    private static void AddBounds(ArchicadHost ac, IReadOnlyList<ElementId> ids, JsonArray rows, CancellationToken ct)
    {
        var boxes = Optional(ac, "API.Get3DBoundingBoxes", new JsonObject { ["elements"] = ElementIds(ids) },
            "boundingBoxes3D", ids.Count, ct);
        if (boxes == null) return;
        for (var i = 0; i < boxes.Count; i++)
        {
            if (boxes[i] is not JsonObject item || item["error"] != null || item["boundingBox3D"] is not JsonObject box)
                continue;
            var bounds = new JsonObject();
            foreach (var axis in new[] { "x", "y", "z" })
            {
                var min = axis + "Min";
                var max = axis + "Max";
                if (Number(box[min]) is not double a || Number(box[max]) is not double b || a > b) break;
                bounds[min] = a;
                bounds[max] = b;
            }
            if (bounds.Count == 6) rows[i]!["bounds3D"] = bounds;
        }
    }

    private static void AddMarks(ArchicadHost ac, IReadOnlyList<ElementId> ids, JsonArray rows, CancellationToken ct)
    {
        var property = new JsonObject { ["type"] = "BuiltIn", ["nonLocalizedName"] = MarkProperty };
        var names = Optional(ac, "API.GetPropertyIds", new JsonObject { ["properties"] = new JsonArray(property) },
            "properties", 1, ct);
        if (names?[0] is not JsonObject item || item["error"] != null || item["propertyId"] is not JsonObject id ||
            !Guid.TryParseExact(Text(id["guid"]), "D", out var guid) || guid == Guid.Empty) return;
        var request = new JsonObject
        {
            ["elements"] = ElementIds(ids),
            ["properties"] = new JsonArray(new JsonObject { ["propertyId"] = new JsonObject { ["guid"] = guid.ToString("D") } })
        };
        var values = Optional(ac, "API.GetPropertyValuesOfElements", request, "propertyValuesForElements", ids.Count, ct);
        if (values == null) return;
        for (var i = 0; i < values.Count; i++)
        {
            if (values[i] is not JsonObject entry || entry["error"] != null ||
                entry["propertyValues"] is not JsonArray { Count: 1 } list ||
                list[0] is not JsonObject result || result["error"] != null ||
                result["propertyValue"] is not JsonObject value || Text(value["status"]) != "normal" ||
                Text(value["type"]) != "string" || Text(value["value"]) is not { } mark) continue;
            rows[i]!["mark"] = mark;
            var properties = rows[i]!["properties"] ??= new JsonObject();
            properties[MarkProperty] = mark;
        }
    }
}

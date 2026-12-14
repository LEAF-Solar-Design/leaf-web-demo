using System.Text.Json;
using System.Text.Json.Nodes;

namespace Leaf.Archicad;

public sealed partial class ArchicadEmulator
{
    // The host accepts 1 MiB of seed JSON. A character can expand to six characters
    // when System.Text.Json escapes the row. Bound repeated detail reads as well.
    private const int MaxCaptureSize = 6 * (1 << 20);
    private const string CaptureCommand = "drawing_seed.archicad";
    private sealed record CapturedRow(JsonObject Row, int Points, int Size);
    private sealed record SelectionCapture(List<string> Selected, HashSet<string> CoveredTypes);
    private SelectionCapture? _capture;
    private readonly HashSet<string> _legacyTypes = new(StringComparer.Ordinal);

    // Validate the full snapshot before Seed commits any of its rows. These are the
    // native GetDetailsOfElements records, not outlines reconstructed for display.
    private SelectionCapture ReadCapture(JsonNode? node, Action<Element> push)
    {
        const string cmd = CaptureCommand;
        if (_capture is not null) throw Bad(cmd, "an Archicad selection is already loaded");
        if (node is not JsonObject capture || Integer(capture, "version") != 1)
            throw Bad(cmd, "expected a version 1 Archicad selection");
        var rows = Arr(cmd, capture, "elements");
        var ids = Arr(cmd, capture, "selectedIds");
        var types = Arr(cmd, capture, "coveredTypes");
        if (rows.Count > MaxElements || ids.Count > MaxElements) throw Cap();
        var covered = new HashSet<string>(StringComparer.Ordinal);
        foreach (var item in types)
        {
            if (item is not JsonValue v || !v.TryGetValue<string>(out var type) || !ValidElementTypes.Contains(type))
                throw Bad(cmd, "'coveredTypes' must contain only Tapir element types");
            if (!covered.Add(type)) throw Bad(cmd, "duplicate element type in 'coveredTypes'");
        }
        var byId = new Dictionary<string, string>(StringComparer.OrdinalIgnoreCase);
        long size = 0;
        foreach (var item in rows)
        {
            if (item is not JsonObject row || row["details"] is not JsonObject)
                throw Bad(cmd, "each captured element needs a 'details' object");
            var guid = CaptureGuid((row["elementId"] as JsonObject)?["guid"]);
            if (!byId.TryAdd(guid, guid)) throw Bad(cmd, "duplicate element guid");
            var type = Str(cmd, row, "type");
            if (!ValidElementTypes.Contains(type)) throw Bad(cmd, "invalid Tapir element type");
            if (row.ContainsKey("floorIndex")) Integer(row, "floorIndex");
            if (row.ContainsKey("layerIndex")) Integer(row, "layerIndex");
            if (row.ContainsKey("mark") && row["mark"] is not JsonValue)
                throw Bad(cmd, "'mark' must be a primitive value");
            if (row.ContainsKey("properties") && (row["properties"] is not JsonObject properties
                || properties.Any(pair => string.IsNullOrWhiteSpace(pair.Key) || pair.Value is not JsonValue)))
                throw Bad(cmd, "'properties' must map names to primitive values");
            if (row.ContainsKey("bounds3D"))
            {
                var bounds = row["bounds3D"];
                foreach (var axis in "xyz")
                    if (Num(cmd, bounds, axis + "Min") > Num(cmd, bounds, axis + "Max"))
                        throw Bad(cmd, "'bounds3D' minimum exceeds maximum");
            }
            int points = CountCapturedPoints(row);
            int length = row.ToJsonString().Length;
            if ((size += length) > MaxCaptureSize) throw Cap();
            push(new Element { Guid = guid, Type = type, Capture = new CapturedRow(row.DeepClone().AsObject(), points, length) });
        }

        var selected = new List<string>(ids.Count);
        var seen = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
        foreach (var item in ids)
        {
            var guid = CaptureGuid(item);
            if (!byId.TryGetValue(guid, out var original)) throw Bad(cmd, "unknown element guid in 'selectedIds'");
            if (!seen.Add(guid)) throw Bad(cmd, "duplicate element guid in 'selectedIds'");
            selected.Add(original);
        }
        return new SelectionCapture(selected, covered);
    }

    private static int Integer(JsonObject row, string key) =>
        row[key] is JsonValue value && value.TryGetValue<int>(out var i)
            ? i : throw Bad(CaptureCommand, $"'{key}' must be an integer");

    private static string CaptureGuid(JsonNode? node) =>
        node is JsonValue value && value.TryGetValue<string>(out var text)
            && Guid.TryParseExact(text, "D", out var id) && id != Guid.Empty
            && string.Equals(text, id.ToString("D"), StringComparison.OrdinalIgnoreCase)
            ? text : throw Bad(CaptureCommand, "expected a nonempty UUID in elementId.guid or selectedIds");

    // Count native {x,y[,z]} coordinates and array pairs/triples, including hole
    // rings. Preserve every nested field and its original precision in the row.
    private int CountCapturedPoints(JsonNode? node, int depth = 0)
    {
        if (depth > 64) throw Cap();
        int points = 0;
        if (node is JsonObject obj)
        {
            if (obj.ContainsKey("x") && obj.ContainsKey("y")) points++;
            foreach (var pair in obj)
                if ((points += CountCapturedPoints(pair.Value, depth + 1)) > MaxPoints) throw Cap();
        }
        else if (node is JsonArray arr)
        {
            if (arr.Count is 2 or 3 && arr.All(v => v?.GetValueKind() == JsonValueKind.Number)) points++;
            foreach (var child in arr)
                if ((points += CountCapturedPoints(child, depth + 1)) > MaxPoints) throw Cap();
        }
        else if (node is JsonValue n && n.GetValueKind() == JsonValueKind.Number
                 && (!TryDouble(n, out var number) || !double.IsFinite(number)))
            throw Bad(CaptureCommand, "captured numbers must be finite");
        return points;
    }

    private void RequireEditable(string cmd, Element? target)
    {
        if (target?.Capture is null) return;
        const string message = "Captured Archicad elements are read-only in the preview.";
        Note("archicad_read_only", message);
        throw Bad(cmd, message);
    }

    private void NoteLegacyGaps(JsonObject seed)
    {
        foreach (var (key, value) in seed)
        {
            if (key == "archicad") continue;
            var type = key switch { "slabs" => "Slab", "walls" => "Wall", "polylines" => "PolyLine", _ => null };
            if (type is null || value is not JsonArray items)
            {
                Ignored("", key);
                continue;
            }
            _legacyTypes.Add(type);
            foreach (var row in items.OfType<JsonObject>())
                foreach (var field in row)
                    if (field.Key != "guid" && !(key switch
                    {
                        "slabs" => field.Key is "outline" or "thickness" or "level",
                        "walls" => field.Key is "begin" or "end" or "thickness" or "height",
                        _ => field.Key is "points" or "closed",
                    })) Ignored(key + "[].", field.Key);
        }

        void Ignored(string prefix, string name) =>
            Note("unsupported_seed_field", $"Ignored drawing_seed.{prefix}{name[..Math.Min(name.Length, MaxCommandChars)]}. Use drawing_seed.archicad for native selection details.");
    }
}

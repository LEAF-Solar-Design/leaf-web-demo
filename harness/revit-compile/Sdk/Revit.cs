using System.Text.Json;
using System.Text.Json.Nodes;

namespace Leaf.Revit;

public readonly record struct Pt(double X, double Y, double Z = 0);
public readonly record struct ElementId(string UniqueId);
public sealed record EquipmentInfo(ElementId Id, string Name, string Family, string Type, string Category, double Level);
public sealed record TypeInfo(string Category, string Family, string Type);
public sealed record ParameterRow(ElementId Id, IReadOnlyDictionary<string, object?> Values);

public sealed class RevitException(string message) : Exception(message)
{
    public static RevitException ForResponse(string command, JsonNode response) => new($"{command}: {response.ToJsonString()}");
    internal static RevitException BadArgument(string command, string message) => ForResponse(command,
        new JsonObject { ["succeeded"] = false, ["error"] = new JsonObject { ["code"] = -2, ["message"] = message } });
}

public interface ITransport
{
    JsonNode Execute(string command, JsonObject parameters);
}

public sealed class UnconnectedRevitTransport : ITransport
{
    public JsonNode Execute(string command, JsonObject parameters) => throw RevitException.ForResponse(command,
        new JsonObject { ["succeeded"] = false, ["error"] = new JsonObject { ["code"] = -1,
            ["message"] = "Revit host transport is only available inside Revit; pass --emulate to run in Studio." } });
}

public sealed class Revit : IDisposable
{
    private readonly ITransport _transport;
    private readonly List<string> _log = new();
    public IReadOnlyList<string> LogLines => _log;
    public int Calls { get; private set; }
    public Revit() : this(new UnconnectedRevitTransport()) { }
    public Revit(ITransport transport) => _transport = transport ?? throw new ArgumentNullException(nameof(transport));
    public void Log(string line) => _log.Add(line);
    public JsonNode Call(string command, JsonObject? parameters = null)
    {
        Calls++;
        return _transport.Execute(command, parameters ?? new JsonObject());
    }
    private static JsonObject Coord(Pt p) => new() { ["x"] = p.X, ["y"] = p.Y, ["z"] = p.Z };
    private static JsonArray Coords(IEnumerable<Pt> points) => new(points.Select(p => (JsonNode)Coord(p)).ToArray());
    private static JsonObject Id(ElementId id) => new() { ["elementId"] = new JsonObject { ["uniqueId"] = id.UniqueId } };
    private static JsonArray IdsArg(IEnumerable<ElementId> ids) => new(ids.Select(i => (JsonNode)Id(i)).ToArray());
    private static List<ElementId> Ids(JsonNode response) => response["elements"]!.AsArray()
        .Select(item => new ElementId(item!["elementId"]!["uniqueId"]!.GetValue<string>())).ToList();

    public List<ElementId> CreateWalls(IEnumerable<(Pt Begin, Pt End)> walls, double height, double thickness, double level = 0)
    {
        var data = new JsonArray(walls.Select(w => (JsonNode)new JsonObject { ["begin"] = Coord(w.Begin),
            ["end"] = Coord(w.End), ["height"] = height, ["thickness"] = thickness, ["level"] = level }).ToArray());
        return data.Count == 0 ? new() : Ids(Call("CreateWalls", new JsonObject { ["wallsData"] = data }));
    }
    public List<ElementId> CreateFloors(IEnumerable<IReadOnlyList<Pt>> outlines, double level = 0, double thickness = 0.2)
    {
        var data = new JsonArray(outlines.Select(o => (JsonNode)new JsonObject { ["level"] = level,
            ["thickness"] = thickness, ["outline"] = Coords(o) }).ToArray());
        return data.Count == 0 ? new() : Ids(Call("CreateFloors", new JsonObject { ["floorsData"] = data }));
    }
    public List<ElementId> CreateFlatRoofs(IEnumerable<IReadOnlyList<Pt>> outlines, double level, double thickness = 0.2)
    {
        var data = new JsonArray(outlines.Select(o => (JsonNode)new JsonObject { ["level"] = level,
            ["thickness"] = thickness, ["outline"] = Coords(o) }).ToArray());
        return data.Count == 0 ? new() : Ids(Call("CreateFlatRoofs", new JsonObject { ["roofsData"] = data }));
    }
    public List<ElementId> CreateDoors(IEnumerable<ElementId> walls, double width, double height)
    {
        var data = new JsonArray(walls.Select(w => (JsonNode)new JsonObject { ["hostId"] = w.UniqueId,
            ["width"] = width, ["height"] = height }).ToArray());
        return data.Count == 0 ? new() : Ids(Call("CreateDoors", new JsonObject { ["doorsData"] = data }));
    }
    public List<ElementId> CreateWindows(IEnumerable<ElementId> walls, double width, double height, double sill)
    {
        var data = new JsonArray(walls.Select(w => (JsonNode)new JsonObject { ["hostId"] = w.UniqueId,
            ["width"] = width, ["height"] = height, ["sill"] = sill }).ToArray());
        return data.Count == 0 ? new() : Ids(Call("CreateWindows", new JsonObject { ["windowsData"] = data }));
    }
    public List<ElementId> CreateConduits(IEnumerable<(Pt Begin, Pt End)> runs, double diameter = 0.025, double level = 0)
    {
        var data = new JsonArray(runs.Select(r => (JsonNode)new JsonObject { ["begin"] = Coord(r.Begin),
            ["end"] = Coord(r.End), ["diameter"] = diameter, ["level"] = level }).ToArray());
        return data.Count == 0 ? new() : Ids(Call("CreateConduits", new JsonObject { ["conduitsData"] = data }));
    }
    public IReadOnlyList<EquipmentInfo> GetEquipment(IEnumerable<ElementId> ids)
    {
        var elements = IdsArg(ids);
        if (elements.Count == 0) return [];
        var response = Call("GetEquipment", new JsonObject { ["elements"] = elements });
        if (response["equipment"] is not JsonArray rows || rows.Count != elements.Count)
            throw new RevitException("Malformed GetEquipment response.");
        var result = new List<EquipmentInfo>(rows.Count);
        foreach (var row in rows)
        {
            var id = new ElementId(row!["elementId"]!["uniqueId"]!.GetValue<string>());
            result.Add(new EquipmentInfo(id, row["name"]!.GetValue<string>(), row["family"]!.GetValue<string>(),
                row["type"]!.GetValue<string>(), row["category"]!.GetValue<string>(), row["level"]!.Deserialize<double>()));
        }
        return result;
    }
    public IReadOnlyList<TypeInfo> ListTypes(string category)
    {
        var response = Call("ListTypes", new JsonObject { ["category"] = category });
        if (response["types"] is not JsonArray rows)
            throw new RevitException("Malformed ListTypes response.");
        var result = new List<TypeInfo>(rows.Count);
        foreach (var row in rows)
            result.Add(new TypeInfo(row!["category"]!.GetValue<string>(), row["family"]!.GetValue<string>(),
                row["type"]!.GetValue<string>()));
        return result;
    }
    public void ChangeType(IEnumerable<(ElementId Id, string Family, string Type)> items)
    {
        var data = new JsonArray();
        foreach (var (id, family, type) in items)
        {
            var entry = Id(id);
            entry["family"] = family; entry["type"] = type;
            data.Add(entry);
        }
        ExecuteBatch("ChangeType", "typeData", data, false);
    }
    public IReadOnlyList<IReadOnlyDictionary<string, object?>> GetSpecTable()
    {
        var response = Call("GetSpecTable");
        if (response["columns"] is not JsonArray cols || response["rows"] is not JsonArray rows)
            throw new RevitException("Malformed GetSpecTable response.");
        var keys = cols.Select(c => c!.GetValue<string>()).ToArray();
        var result = new List<IReadOnlyDictionary<string, object?>>(rows.Count);
        foreach (var row in rows)
        {
            var fields = row!.AsObject();
            var values = new Dictionary<string, object?>(keys.Length);
            foreach (var key in keys)
            {
                var value = fields[key];
                values[key] = value?.GetValueKind() switch
                {
                    null or JsonValueKind.Null => null,
                    JsonValueKind.Number => value.Deserialize<double>(),
                    JsonValueKind.String => value.GetValue<string>(),
                    JsonValueKind.True or JsonValueKind.False => value.GetValue<bool>(),
                    _ => throw new RevitException("Malformed GetSpecTable value."),
                };
            }
            result.Add(values);
        }
        return result;
    }
    public void SetParameters(IEnumerable<(ElementId Id, IReadOnlyDictionary<string, object> Values)> items)
    {
        var data = new JsonArray();
        foreach (var (id, values) in items)
        {
            if (values is null) throw RevitException.BadArgument("SetParameters", "values must be an object");
            var entry = Id(id);
            var fields = new JsonObject();
            foreach (var (name, value) in values)
                fields[name] = value switch
                {
                    string s => JsonValue.Create(s),
                    bool b => JsonValue.Create(b),
                    byte or sbyte or short or ushort or int or uint or long or ulong or float or double or decimal
                        => JsonValue.Create(Convert.ToDouble(value)),
                    _ => throw RevitException.BadArgument("SetParameters", "expected a number, string or boolean"),
                };
            entry["values"] = fields;
            data.Add(entry);
        }
        ExecuteBatch("SetParameters", "parameterData", data, false);
    }
    public IReadOnlyList<ParameterRow> GetParameters(IEnumerable<ElementId> ids, IEnumerable<string> names)
    {
        var elements = IdsArg(ids);
        if (elements.Count == 0) return [];
        var keys = names.ToArray();
        if (keys.Length == 0) return [];
        var response = Call("GetParameters", new JsonObject { ["elements"] = elements,
            ["names"] = new JsonArray(keys.Select(k => (JsonNode?)k).ToArray()) });
        if (response["parameters"] is not JsonArray rows || rows.Count != elements.Count)
            throw new RevitException("Malformed GetParameters response.");
        var result = new List<ParameterRow>(rows.Count);
        foreach (var row in rows)
        {
            var id = new ElementId(row!["elementId"]!["uniqueId"]!.GetValue<string>());
            var fields = row["values"]!.AsObject();
            var values = new Dictionary<string, object?>();
            foreach (var key in keys)
            {
                var value = fields[key];
                values[key] = value?.GetValueKind() switch
                {
                    null => null,
                    JsonValueKind.Number => value.Deserialize<double>(),
                    JsonValueKind.String => value.GetValue<string>(),
                    JsonValueKind.True or JsonValueKind.False => value.GetValue<bool>(),
                    _ => throw new RevitException("Malformed GetParameters value."),
                };
            }
            result.Add(new ParameterRow(id, values));
        }
        return result;
    }
    public void ColorElements(IEnumerable<(ElementId Id, int R, int G, int B)> items)
    {
        var data = new JsonArray();
        foreach (var (id, r, g, b) in items)
        {
            var entry = Id(id);
            entry["r"] = r; entry["g"] = g; entry["b"] = b;
            data.Add(entry);
        }
        ExecuteBatch("ColorElements", "colorData", data, false);
    }
    public List<ElementId> CreateTextNotes(IEnumerable<(Pt At, string Text)> notes, double level = 0)
    {
        var data = new JsonArray();
        foreach (var (at, text) in notes)
        {
            var entry = Coord(at);
            entry["text"] = text; entry["level"] = level;
            data.Add(entry);
        }
        return data.Count == 0 ? new() : Ids(Call("CreateTextNotes", new JsonObject { ["notesData"] = data }));
    }
    public List<ElementId> CreateModelLines(IEnumerable<IReadOnlyList<Pt>> lines, double level = 0) =>
        CreateModelLines(lines, level, null);

    internal List<ElementId> CreateModelLines(IEnumerable<IReadOnlyList<Pt>> lines, double level, string? leafKind)
    {
        var data = new JsonArray();
        foreach (var line in lines)
        {
            var entry = new JsonObject { ["coordinates"] = Coords(line), ["level"] = level };
            if (leafKind != null) entry["leafKind"] = leafKind;
            data.Add(entry);
        }
        return data.Count == 0 ? new() : Ids(Call("CreateModelLines", new JsonObject { ["linesData"] = data }));
    }
    public List<ElementId> GetElements(string elementType) => Ids(Call("GetElementsByType", new JsonObject { ["elementType"] = elementType }));
    public List<ElementId> GetSelection() => Ids(Call("GetSelectedElements"));
    public JsonArray GetDetails(IEnumerable<ElementId> ids) => Call("GetDetailsOfElements", new JsonObject { ["elements"] = IdsArg(ids) })["detailsOfElements"]?.AsArray() ?? new JsonArray();
    private IReadOnlyList<bool> ExecuteBatch(string command, string key, JsonArray data, bool check)
    {
        if (data.Count == 0) return [];
        var response = Call(command, new JsonObject { [key] = data });
        if (!check) return [];
        if (response["executionResults"] is not JsonArray results || results.Count != data.Count)
            throw new RevitException($"Malformed {command} response.");
        return results.Select(item => item?["success"]?.GetValue<bool>()
            ?? throw new RevitException($"Missing {command} result.")).ToArray();
    }

    public void Delete(IEnumerable<ElementId> ids) =>
        ExecuteBatch("DeleteElements", "elements", IdsArg(ids), false);

    internal IReadOnlyList<bool> DeleteChecked(IEnumerable<ElementId> ids) =>
        ExecuteBatch("DeleteElements", "elements", IdsArg(ids.Distinct()), true);

    public void Move(IEnumerable<ElementId> ids, double dx, double dy, double dz = 0, bool copy = false) =>
        MoveBatch(ids, dx, dy, dz, copy, false);

    internal IReadOnlyList<bool> MoveChecked(IEnumerable<ElementId> ids, double dx, double dy, double dz = 0, bool copy = false) =>
        MoveBatch(ids.Distinct(), dx, dy, dz, copy, true);

    private IReadOnlyList<bool> MoveBatch(IEnumerable<ElementId> ids, double dx, double dy, double dz, bool copy, bool check)
    {
        var data = new JsonArray(ids.Select(id => (JsonNode)new JsonObject { ["elementId"] = Id(id)["elementId"]?.DeepClone(),
            ["moveVector"] = Coord(new Pt(dx, dy, dz)), ["copy"] = copy }).ToArray());
        return ExecuteBatch("MoveElements", "elementsWithMoveVectors", data, check);
    }
    public void ZoomToFit() => Call("ZoomToFit");
    public void Dispose() => (_transport as IDisposable)?.Dispose();
}

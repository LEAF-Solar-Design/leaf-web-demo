// Leaf Archicad SDK: the API surface an authored tool may use. Every call goes through one ITransport:
// by default one JSON POST to the Tapir add-on (localhost:19723); ArchicadEmulator answers in memory.
// Units are metres. Fails loudly on any Archicad error.
using System.Net.Http.Json;
using System.Text.Json.Nodes;

namespace Leaf.Archicad;

public readonly record struct Pt(double X, double Y);
public readonly record struct ElementId(string Guid);

public sealed class ArchicadException(string message) : Exception(message)
{
    /// The one error shape for a failed command: "<command>: <response json>", from Tapir or the emulator.
    public static ArchicadException ForResponse(string command, JsonNode response) =>
        new($"{command}: {response.ToJsonString()}");
}

/// Carries one Tapir add-on command and returns its addOnCommandResponse, or throws ArchicadException.
public interface ITransport
{
    JsonNode Execute(string command, JsonObject parameters);
}

/// The real host: one JSON POST per command to the Tapir add-on on localhost.
public sealed class TapirHttpTransport : ITransport, IDisposable
{
    private readonly HttpClient _http;

    public TapirHttpTransport(int port = 19723) : this(port, TimeSpan.FromSeconds(120)) { }

    internal TapirHttpTransport(int port, TimeSpan timeout) =>
        _http = new HttpClient { BaseAddress = new Uri($"http://127.0.0.1:{port}"), Timeout = timeout };

    public JsonNode Execute(string command, JsonObject parameters)
    {
        // Product information belongs to Archicad itself, not the Tapir add-on.
        var productInfo = command == "GetProductInfo";
        var modelRead = command is "API.Get3DBoundingBoxes" or "API.GetPropertyIds" or "API.GetPropertyValuesOfElements";
        var body = modelRead ? new JsonObject { ["command"] = command, ["parameters"] = parameters } : productInfo ? new JsonObject { ["command"] = "API.GetProductInfo" } : new JsonObject
        {
            ["command"] = "API.ExecuteAddOnCommand",
            ["parameters"] = new JsonObject
            {
                ["addOnCommandId"] = new JsonObject { ["commandNamespace"] = "TapirCommand", ["commandName"] = command },
                ["addOnCommandParameters"] = parameters,
            },
        };
        using var resp = _http.PostAsJsonAsync("", body).GetAwaiter().GetResult();
        resp.EnsureSuccessStatusCode();
        var node = JsonNode.Parse(resp.Content.ReadAsStringAsync().GetAwaiter().GetResult())
                   ?? throw new ArchicadException($"{command}: empty response");
        if (node["succeeded"]?.GetValue<bool>() != true)
            throw ArchicadException.ForResponse(command, node);
        if (productInfo || modelRead) return node["result"] ?? new JsonObject();
        return node["result"]?["addOnCommandResponse"] ?? new JsonObject();
    }

    public void Dispose() => _http.Dispose();
}

public sealed class Archicad : IDisposable
{
    private readonly ITransport _transport;
    private readonly List<string> _log = new();
    public IReadOnlyList<string> LogLines => _log;
    public int Calls { get; private set; }

    /// Default: HTTP to Tapir on localhost:port (unchanged behaviour).
    public Archicad(int port = 19723) : this(new TapirHttpTransport(port)) { }

    /// Any transport, e.g. ArchicadEmulator for an in-memory run.
    public Archicad(ITransport transport) => _transport = transport ?? throw new ArgumentNullException(nameof(transport));

    public void Log(string line) => _log.Add(line);

    /// Raw Tapir command (namespace TapirCommand). Prefer the typed helpers below.
    public JsonNode Call(string command, JsonObject? parameters = null)
    {
        Calls++;
        return _transport.Execute(command, parameters ?? new JsonObject());
    }

    private static JsonArray Coords(IEnumerable<Pt> pts) =>
        new(pts.Select(p => (JsonNode)new JsonObject { ["x"] = p.X, ["y"] = p.Y }).ToArray());

    private static List<ElementId> Ids(JsonNode res, string key = "elements") =>
        res[key]!.AsArray().Select(e => new ElementId(e!["elementId"]!["guid"]!.GetValue<string>())).ToList();

    private static JsonArray IdArray(IEnumerable<ElementId> ids) =>
        new(ids.Select(i => (JsonNode)new JsonObject { ["elementId"] = new JsonObject { ["guid"] = i.Guid } }).ToArray());

    /// One slab per outline (closed polygon, >= 3 points). level = Z of the reference plane, thickness in metres.
    public List<ElementId> CreateSlabs(IEnumerable<IReadOnlyList<Pt>> outlines, double level, double thickness)
    {
        var data = new JsonArray(outlines.Select(o => (JsonNode)new JsonObject
        {
            ["level"] = level, ["thickness"] = thickness, ["polygonCoordinates"] = Coords(o),
        }).ToArray());
        return data.Count == 0 ? new() : Ids(Call("CreateSlabs", new JsonObject { ["slabsData"] = data }));
    }

    /// Straight walls from begin to end. height and thickness in metres.
    public List<ElementId> CreateWalls(IEnumerable<(Pt Begin, Pt End)> walls, double height, double thickness)
    {
        var data = new JsonArray(walls.Select(w => (JsonNode)new JsonObject
        {
            ["begCoordinate"] = new JsonObject { ["x"] = w.Begin.X, ["y"] = w.Begin.Y },
            ["endCoordinate"] = new JsonObject { ["x"] = w.End.X, ["y"] = w.End.Y },
            ["height"] = height, ["begThickness"] = thickness, ["endThickness"] = thickness,
        }).ToArray());
        return data.Count == 0 ? new() : Ids(Call("CreateWalls", new JsonObject { ["wallsData"] = data }));
    }

    /// 2D polylines on the current floor.
    public List<ElementId> CreatePolylines(IEnumerable<IReadOnlyList<Pt>> polylines)
    {
        var data = new JsonArray(polylines.Select(p => (JsonNode)new JsonObject { ["coordinates"] = Coords(p) }).ToArray());
        return data.Count == 0 ? new() : Ids(Call("CreatePolylines", new JsonObject { ["polylinesData"] = data }));
    }

    /// Every element of a type on the plan, e.g. "Slab", "Wall", "Object", "Zone", "Polyline".
    public List<ElementId> GetElements(string elementType) =>
        Ids(Call("GetElementsByType", new JsonObject { ["elementType"] = elementType }));

    /// The user's current selection in Archicad.
    public List<ElementId> GetSelection() => Ids(Call("GetSelectedElements"));

    /// Match the selection export. A selected curtain wall contributes its individual panels.
    public List<ElementId> GetReviewSelection() => _transport is TapirHttpTransport
        ? Bridge.SelectionCapture.ReviewSelection(this, CancellationToken.None)
        : GetSelection(); // The captured preview already expanded the selected walls.

    /// Read native marks, properties and bounds in addition to geometry, in selection order.
    public JsonArray GetSelectionDetails(IEnumerable<ElementId> ids)
    {
        var batch = ids.Take(101).ToArray();
        if (batch.Length > 100) throw new ArgumentException("Read at most 100 elements per batch.");
        if (batch.Length == 0) return new JsonArray();
        var details = GetDetails(batch);
        return _transport is TapirHttpTransport
            ? Bridge.SelectionCapture.Enrich(this, batch, details, CancellationToken.None)
            : details;
    }

    /// Raw details (type, floor, geometry fields) for elements.
    public JsonArray GetDetails(IEnumerable<ElementId> ids) =>
        Call("GetDetailsOfElements", new JsonObject { ["elements"] = IdArray(ids) })["detailsOfElements"]?.AsArray() ?? new JsonArray();

    public void Delete(IEnumerable<ElementId> ids)
    {
        var arr = IdArray(ids);
        if (arr.Count > 0) Call("DeleteElements", new JsonObject { ["elements"] = arr });
    }

    /// Move (or copy) elements by a vector in metres.
    public void Move(IEnumerable<ElementId> ids, double dx, double dy, double dz = 0, bool copy = false) =>
        Call("MoveElements", new JsonObject
        {
            ["elementsWithMoveVectors"] = new JsonArray(ids.Select(i => (JsonNode)new JsonObject
            {
                ["elementId"] = new JsonObject { ["guid"] = i.Guid },
                ["moveVector"] = new JsonObject { ["x"] = dx, ["y"] = dy, ["z"] = dz },
                ["copy"] = copy,
            }).ToArray()),
        });

    public void FitInWindow() => Call("FitInWindow");

    public void Dispose() => (_transport as IDisposable)?.Dispose();
}

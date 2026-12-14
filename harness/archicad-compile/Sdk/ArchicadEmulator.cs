// Leaf Archicad emulator: an in-memory ITransport that answers every Tapir command the SDK sends, so an
// authored tool runs in Studio without Archicad (contract leaf.host-run/v1 section 1).
// Contract: bounded (MaxElements elements, MaxPoints stored geometry points; past that the emulator latches
// CapExceeded and every later call throws), fails closed (an unimplemented command or a malformed parameter
// fails the call with the Tapir error shape, and an unimplemented command is also recorded in Fidelity).
// A create, delete or move validates its whole batch before it touches the store, so a failed call changes nothing.
using System.Text.Json;
using System.Text.Json.Nodes;

namespace Leaf.Archicad;

/// Thrown once the emulator's element or point cap is passed. Deliberately not an ArchicadException, so a tool
/// that catches Archicad errors cannot swallow it; the host also checks ArchicadEmulator.CapExceeded.
public sealed class EmulatorCapExceededException() : Exception("emulator_cap_exceeded");

public sealed partial class ArchicadEmulator : ITransport
{
    public const int MaxElements = 20_000;
    public const int MaxPoints = 200_000;
    private const int MaxFidelity = 64;
    private const int MaxCommandChars = 128;
    private const int WallOutlinePoints = 4;
    private const int MaxLayers = 1024;
    private const int MaxLayerNameChars = 255;
    private const int CurveSegmentsPerTurn = 64;   // arcs and circles are stored (and previewed) as polylines
    // Tapir 2.2 / Archicad 30 ElementType JSON schema enum (case-sensitive; note "PolyLine", not "Polyline").
    private static readonly HashSet<string> ValidElementTypes = new(StringComparer.Ordinal)
    {
        "Wall", "Column", "Beam", "Window", "Door", "Object", "Lamp", "Slab", "Roof", "Mesh",
        "Dimension", "RadialDimension", "LevelDimension", "AngleDimension", "Text", "Label",
        "Zone", "Hatch", "Line", "PolyLine", "Arc", "Circle", "Spline", "Hotspot", "CutPlane",
        "Camera", "CamSet", "Group", "SectElem", "Drawing", "Picture", "Detail", "Elevation",
        "InteriorElevation", "Worksheet", "Hotlink", "CurtainWall", "CurtainWallSegment",
        "CurtainWallFrame", "CurtainWallPanel", "CurtainWallJunction", "CurtainWallAccessory",
        "Shell", "Skylight", "Morph", "ChangeMarker", "Stair", "Riser", "Tread", "StairStructure",
        "Railing", "RailingToprail", "RailingHandrail", "RailingRail", "RailingPost",
        "RailingInnerPost", "RailingBaluster", "RailingPanel", "RailingSegment", "RailingNode",
        "RailingBalusterSet", "RailingPattern", "RailingToprailEnd", "RailingHandrailEnd",
        "RailingRailEnd", "RailingToprailConnection", "RailingHandrailConnection",
        "RailingRailConnection", "RailingEndFinish", "BeamSegment", "ColumnSegment",
        "Opening", "SymbolLabel",
    };

    private sealed class Element
    {
        public required string Guid { get; init; }
        public required string Type { get; init; }
        public Pt[] Points { get; set; } = [];       // slab outline (closed ring, first not repeated), polyline points, or curve tessellation
        public Pt Begin { get; set; }                // wall begin, or the origin of a circle or arc
        public Pt End { get; set; }
        public double Thickness { get; init; }
        public double Height { get; init; }
        public double Level { get; set; }
        public bool Closed { get; init; }
        public double Radius { get; init; }
        public double BegAngle { get; init; }        // radians, counter-clockwise
        public double EndAngle { get; init; }
        public int? LayerIndex { get; init; }
        /// Legacy seed geometry can move. A native selection is read-only and never enters the preview delta.
        public bool Seeded { get; set; }
        public CapturedRow? Capture { get; init; }
        public int PointCount => Capture?.Points ?? (Type == "Wall" ? WallOutlinePoints : Points.Length);

        public Element Translated(string guid, double dx, double dy, double dz) => new()
        {
            Guid = guid, Type = Type, Thickness = Thickness, Height = Height, Closed = Closed,
            Radius = Radius, BegAngle = BegAngle, EndAngle = EndAngle, LayerIndex = LayerIndex,
            Points = Points.Select(p => new Pt(p.X + dx, p.Y + dy)).ToArray(),
            Begin = new Pt(Begin.X + dx, Begin.Y + dy), End = new Pt(End.X + dx, End.Y + dy), Level = Level + dz,
        };
    }

    private readonly object _gate = new();
    private readonly List<Element> _order = new();                                    // insertion order
    private readonly Dictionary<string, Element> _byGuid = new(StringComparer.OrdinalIgnoreCase);
    private readonly List<(string Code, string Message)> _fidelity = new() { ("emulated_host", "Ran against the Studio Archicad emulator, not Archicad.") };
    private readonly HashSet<string> _fidelityKeys = new(StringComparer.Ordinal);
    // Layer attributes: index 1 is Archicad's built-in layer; CreateLayers appends (bounded by MaxLayers).
    private readonly List<(int Index, string Guid, string Name)> _layers = new() { (1, "00000000-0000-0000-0000-000000000001", "Archicad Layer") };
    private long _points;

    /// Latched once a cap is passed; the run must then fail closed with "emulator_cap_exceeded".
    public bool CapExceeded { get; private set; }

    public JsonNode Execute(string command, JsonObject parameters)
    {
        if (string.IsNullOrEmpty(command)) throw Bad("(empty)", "command name is required");
        parameters ??= new JsonObject();
        lock (_gate)
        {
            if (CapExceeded) throw new EmulatorCapExceededException();
            return command switch
            {
                "CreateSlabs" => CreateSlabs(command, parameters),
                "CreateWalls" => CreateWalls(command, parameters),
                "CreatePolylines" => CreatePolylines(command, parameters),
                "CreateCircles" => CreateCurves(command, parameters, arc: false),
                "CreateArcs" => CreateCurves(command, parameters, arc: true),
                "CreateLayers" => CreateLayers(command, parameters),
                "GetAttributesByType" => GetAttributesByType(command, parameters),
                "GetElementsByType" => GetElementsByType(command, parameters),
                "GetSelectedElements" => GetSelectedElements(),
                "GetDetailsOfElements" => GetDetails(command, parameters),
                "DeleteElements" => DeleteElements(command, parameters),
                "MoveElements" => MoveElements(command, parameters),
                "FitInWindow" => new JsonObject(),
                _ => Unsupported(command),
            };
        }
    }

    // ---- results the host prints -------------------------------------------------------------------------

    /// Every stored element in creation order, in the contract shape (metres; outlines are closed rings).
    public JsonArray SnapshotElements()
    {
        lock (_gate)
        {
            var arr = new JsonArray();
            foreach (var e in _order)
            {
                if (e.Seeded) continue;   // the project drawing already shows it
                switch (e.Type)
                {
                    case "Wall":
                        arr.Add(new JsonObject
                        {
                            ["guid"] = e.Guid, ["type"] = "Wall", ["outline"] = PtArr(WallOutline(e)),
                            ["begin"] = PtNode(e.Begin), ["end"] = PtNode(e.End),
                            ["thickness"] = R(e.Thickness), ["height"] = R(e.Height), ["level"] = R(e.Level),
                        });
                        break;
                    case "Slab":
                        arr.Add(new JsonObject
                        {
                            ["guid"] = e.Guid, ["type"] = "Slab", ["outline"] = PtArr(e.Points),
                            ["thickness"] = R(e.Thickness), ["level"] = R(e.Level),
                        });
                        break;
                    default:
                        arr.Add(new JsonObject
                        {
                            ["guid"] = e.Guid, ["type"] = "Polyline", ["points"] = PtArr(e.Points), ["closed"] = e.Closed,
                        });
                        break;
                }
            }
            return arr;
        }
    }

    /// Fidelity notes, "emulated_host" first, then one per distinct gap in the order met (bounded).
    public JsonArray SnapshotFidelity()
    {
        lock (_gate)
            return new JsonArray(_fidelity.Select(f => (JsonNode)new JsonObject { ["code"] = f.Code, ["message"] = f.Message }).ToArray());
    }

    /// Pre-populates the model from the project's drawing intake before the tool runs (Studio Test tool).
    /// Shape: {"slabs": [{"guid"?, "outline": [[x, y]...], "thickness", "level"?}],
    ///         "walls": [{"guid"?, "begin": [x, y], "end": [x, y], "thickness", "height"}],
    ///         "polylines": [{"guid"?, "points": [[x, y]...], "closed"?}],
    ///         "archicad": {"version":1, "elements":[Tapir details rows], "selectedIds":[guid], "coveredTypes":[type]}}.
    /// Bounded by the same caps as tool-created elements; a malformed entry fails the whole seed (nothing loaded).
    public void Seed(JsonObject seed)
    {
        ArgumentNullException.ThrowIfNull(seed);
        lock (_gate)
        {
            const string cmd = "drawing_seed";
            var pending = new List<Element>();
            long pts = 0;
            void Push(Element e)
            {
                if (_order.Count + pending.Count >= MaxElements || _points + pts + e.PointCount > MaxPoints) throw Cap();
                e.Seeded = true;
                pending.Add(e);
                pts += e.PointCount;
            }
            string Id(JsonNode? item)
            {
                var g = (item as JsonObject)?["guid"];
                return g is null ? NewGuid() : Str(cmd, item, "guid");
            }
            Pt[] Ring(JsonNode? item, string key, int min)
            {
                var raw = Arr(cmd, item, key);
                if (raw.Count > MaxPoints) throw Cap();
                var points = raw.Select(XYPair).ToArray();
                if (points.Length < min) throw Bad(cmd, $"'{key}' needs at least {min} points");
                return points;
            }
            Pt XYPair(JsonNode? n) => n is JsonArray a && a.Count is 2 or 3 && a[0] is JsonValue x && a[1] is JsonValue y
                && TryDouble(x, out var dx) && TryDouble(y, out var dy) && double.IsFinite(dx) && double.IsFinite(dy)
                ? new Pt(dx, dy) : throw Bad(cmd, "a point must be [x, y] with finite numbers");
            if (seed["slabs"] is JsonArray slabs)
                foreach (var s in slabs)
                {
                    var outline = Ring(s, "outline", 3);
                    if (outline.Length > 3 && outline[0] == outline[^1]) outline = outline[..^1];
                    var thickness = Num(cmd, s, "thickness");
                    if (thickness <= 0) throw Bad(cmd, "'thickness' must be positive");
                    var level = (s as JsonObject)?["level"] is null ? 0 : Num(cmd, s, "level");
                    Push(new Element { Guid = Id(s), Type = "Slab", Points = outline, Thickness = thickness, Level = level });
                }
            if (seed["walls"] is JsonArray walls)
                foreach (var w in walls)
                {
                    var begin = XYPair((w as JsonObject)?["begin"]);
                    var end = XYPair((w as JsonObject)?["end"]);
                    if (begin == end) throw Bad(cmd, "a wall needs distinct begin and end points");
                    var thickness = Num(cmd, w, "thickness");
                    var height = Num(cmd, w, "height");
                    if (thickness <= 0 || height <= 0) throw Bad(cmd, "'thickness' and 'height' must be positive");
                    Push(new Element { Guid = Id(w), Type = "Wall", Begin = begin, End = end, Thickness = thickness, Height = height });
                }
            if (seed["polylines"] is JsonArray polylines)
                foreach (var p in polylines)
                {
                    var points = Ring(p, "points", 2);
                    var closed = (p as JsonObject)?["closed"] is JsonValue c && c.TryGetValue<bool>(out var b) && b;
                    Push(new Element { Guid = Id(p), Type = "PolyLine", Points = points, Closed = closed });
                }
            var capture = seed.ContainsKey("archicad") ? ReadCapture(seed["archicad"], Push) : null;
            if (pending.Select(e => e.Guid).Concat(_byGuid.Keys).Distinct(StringComparer.OrdinalIgnoreCase).Count()
                != pending.Count + _byGuid.Count)
                throw Bad(cmd, "duplicate element guid in the drawing seed");
            foreach (var e in pending) Add(e);
            if (capture is not null)
            {
                _capture = capture;
                Note("archicad_selection_snapshot", "Read-only Archicad selection. Counts cover the captured selection and preview geometry only.");
            }
            NoteLegacyGaps(seed);
        }
    }

    // ---- commands ----------------------------------------------------------------------------------------

    private JsonNode CreateSlabs(string cmd, JsonObject p)
    {
        var data = Arr(cmd, p, "slabsData");
        var pending = new List<Element>(Math.Min(data.Count, MaxElements));
        long pts = 0;
        foreach (var item in data)
        {
            if (_order.Count + pending.Count >= MaxElements) throw Cap();
            var poly = Arr(cmd, item, "polygonCoordinates");
            if (_points + pts + poly.Count > MaxPoints) throw Cap();
            var outline = poly.Select(c => Coord(cmd, c)).ToArray();
            if (outline.Length > 1 && outline[0] == outline[^1]) outline = outline[..^1];   // closed ring, first not repeated
            if (outline.Length < 3) throw Bad(cmd, "a slab polygon needs at least 3 distinct points");
            var thickness = Num(cmd, item, "thickness");
            if (thickness <= 0) throw Bad(cmd, "'thickness' must be positive");
            pending.Add(new Element { Guid = NewGuid(), Type = "Slab", Points = outline, Thickness = thickness, Level = Num(cmd, item, "level"), LayerIndex = LayerOf(cmd, item) });
            pts += outline.Length;
        }
        return Commit(pending);
    }

    private JsonNode CreateWalls(string cmd, JsonObject p)
    {
        var data = Arr(cmd, p, "wallsData");
        var pending = new List<Element>(Math.Min(data.Count, MaxElements));
        foreach (var item in data)
        {
            if (_order.Count + pending.Count >= MaxElements || _points + (long)(pending.Count + 1) * WallOutlinePoints > MaxPoints) throw Cap();
            var begin = Coord(cmd, (item as JsonObject)?["begCoordinate"]);
            var end = Coord(cmd, (item as JsonObject)?["endCoordinate"]);
            if (begin == end) throw Bad(cmd, "a wall needs distinct begin and end points");
            var height = Num(cmd, item, "height");
            var beg = Num(cmd, item, "begThickness");
            var endT = Num(cmd, item, "endThickness");
            if (height <= 0 || beg <= 0) throw Bad(cmd, "'height' and 'begThickness' must be positive");
            if (beg != endT) throw Bad(cmd, "tapered walls (begThickness != endThickness) are not emulated");
            pending.Add(new Element { Guid = NewGuid(), Type = "Wall", Begin = begin, End = end, Thickness = beg, Height = height, Level = 0 });
        }
        return Commit(pending);
    }

    private JsonNode CreatePolylines(string cmd, JsonObject p)
    {
        var data = Arr(cmd, p, "polylinesData");
        var pending = new List<Element>(Math.Min(data.Count, MaxElements));
        long pts = 0;
        foreach (var item in data)
        {
            if (_order.Count + pending.Count >= MaxElements) throw Cap();
            var coords = Arr(cmd, item, "coordinates");
            if (_points + pts + coords.Count > MaxPoints) throw Cap();
            if (coords.Count < 2) throw Bad(cmd, "a polyline needs at least 2 points");
            var points = coords.Select(c => Coord(cmd, c)).ToArray();
            pending.Add(new Element { Guid = NewGuid(), Type = "PolyLine", Points = points, Closed = points.Length >= 3 && points[0] == points[^1], LayerIndex = LayerOf(cmd, item) });
            pts += points.Length;
        }
        return Commit(pending);
    }

    /// CreateCircles / CreateArcs: origin {x, y}, radius > 0, arcs also begAngle and endAngle in radians
    /// (counter-clockwise). Stored as their tessellation so the preview and the point cap see real geometry.
    private JsonNode CreateCurves(string cmd, JsonObject p, bool arc)
    {
        var data = Arr(cmd, p, arc ? "arcsData" : "circlesData");
        var pending = new List<Element>(Math.Min(data.Count, MaxElements));
        long pts = 0;
        foreach (var item in data)
        {
            if (_order.Count + pending.Count >= MaxElements) throw Cap();
            var origin = Coord(cmd, (item as JsonObject)?["origin"]);
            var radius = Num(cmd, item, "radius");
            if (radius <= 0) throw Bad(cmd, "'radius' must be positive");
            double beg = 0, end = 2 * Math.PI;
            if (arc)
            {
                beg = Num(cmd, item, "begAngle");
                end = Num(cmd, item, "endAngle");
                if (beg == end) throw Bad(cmd, "'begAngle' and 'endAngle' must differ");
            }
            var layer = LayerOf(cmd, item);
            var points = Tessellate(origin, radius, beg, end, closed: !arc);
            if (_points + pts + points.Length > MaxPoints) throw Cap();
            pending.Add(new Element
            {
                Guid = NewGuid(), Type = arc ? "Arc" : "Circle", Begin = origin, Radius = radius,
                BegAngle = beg, EndAngle = end, Points = points, Closed = !arc, LayerIndex = layer,
            });
            pts += points.Length;
        }
        if (pending.Count > 0) Note("emulated_curve", "Arcs and circles are previewed as polylines (64 segments per full turn).");
        return Commit(pending);
    }

    /// GetAttributesByType: only "Layer" is emulated; answers {attributes: [{attributeId, index, name}]}.
    private JsonNode GetAttributesByType(string cmd, JsonObject p)
    {
        var type = Str(cmd, p, "attributeType");
        if (!string.Equals(type, "Layer", StringComparison.Ordinal))
        {
            Note("unsupported_attribute_type", type);
            throw Bad(cmd, $"attributeType '{type}' is not emulated (only 'Layer')");
        }
        return new JsonObject
        {
            ["attributes"] = new JsonArray(_layers.Select(l => (JsonNode)new JsonObject
            {
                ["attributeId"] = new JsonObject { ["guid"] = l.Guid }, ["index"] = l.Index, ["name"] = l.Name,
            }).ToArray()),
        };
    }

    /// CreateLayers: one attributeId (or error item) per layerDataArray entry, in order. An existing name
    /// (case-insensitive) is an error item unless overwriteExisting is true, which answers the existing layer.
    private JsonNode CreateLayers(string cmd, JsonObject p)
    {
        var data = Arr(cmd, p, "layerDataArray");
        var overwrite = p["overwriteExisting"] is JsonNode o
            ? (o is JsonValue ov && ov.TryGetValue<bool>(out var b) ? b : throw Bad(cmd, "'overwriteExisting' must be a boolean"))
            : false;
        var names = new List<string>(Math.Min(data.Count, MaxLayers));
        foreach (var item in data)
        {
            if (names.Count >= MaxLayers) throw Bad(cmd, $"at most {MaxLayers} layers per call");
            names.Add((item as JsonObject)?["name"] is JsonValue v && v.TryGetValue<string>(out var s)
                      && !string.IsNullOrWhiteSpace(s) && s.Length <= MaxLayerNameChars
                ? s : throw Bad(cmd, $"'name' must be a non-empty string of at most {MaxLayerNameChars} characters"));
        }
        var fresh = names.Distinct(StringComparer.OrdinalIgnoreCase)
            .Count(n => !_layers.Any(l => string.Equals(l.Name, n, StringComparison.OrdinalIgnoreCase)));
        if (_layers.Count + fresh > MaxLayers) throw Bad(cmd, $"the emulator holds at most {MaxLayers} layers");
        var results = new JsonArray();
        foreach (var name in names)
        {
            var existing = _layers.FindIndex(l => string.Equals(l.Name, name, StringComparison.OrdinalIgnoreCase));
            if (existing >= 0 && !overwrite)
            {
                results.Add(new JsonObject { ["error"] = new JsonObject { ["code"] = -1, ["message"] = $"layer already exists: {name}" } });
                continue;
            }
            if (existing < 0)
            {
                _layers.Add((_layers[^1].Index + 1, NewGuid(), name));
                existing = _layers.Count - 1;
            }
            results.Add(new JsonObject { ["attributeId"] = new JsonObject { ["guid"] = _layers[existing].Guid } });
        }
        return new JsonObject { ["attributeIds"] = results };
    }

    private JsonNode GetElementsByType(string cmd, JsonObject p)
    {
        var type = Str(cmd, p, "elementType");
        if (!ValidElementTypes.Contains(type))
        {
            Note("unsupported_element_type", $"'{type}' is not a Tapir element type.");
            var hint = string.Equals(type, "Polyline", StringComparison.Ordinal) ? " (use 'PolyLine')" : "";
            throw Bad(cmd, $"schema enum error: 'elementType' value '{type}' is not in the Tapir ElementType enum{hint}");
        }
        if (!(_capture?.CoveredTypes ?? _legacyTypes).Contains(type))
            Note("archicad_type_not_captured", $"{type} was not covered by the drawing seed. Preview counts cannot establish its absence in Archicad.");
        return IdsNode(_order.Where(e => string.Equals(e.Type, type, StringComparison.Ordinal)).Select(e => e.Guid));
    }

    private JsonNode GetSelectedElements()
    {
        if (_capture is not null) return IdsNode(_capture.Selected);
        Note("emulated_selection", "GetSelectedElements: the emulator has no user selection, so it returned none.");
        return IdsNode([]);
    }

    private JsonNode GetDetails(string cmd, JsonObject p)
    {
        var details = new JsonArray();
        var ids = Arr(cmd, p, "elements");
        if (ids.Count > MaxElements) throw Cap();
        long captureSize = 0;
        foreach (var guid in Guids(cmd, ids))
        {
            if (!_byGuid.TryGetValue(guid, out var e))
            {
                details.Add(new JsonObject { ["error"] = new JsonObject { ["code"] = -1, ["message"] = $"element not found: {guid}" } });
                continue;
            }
            if (e.Capture is { } capture)
            {
                // Repeating an id must not expand one large captured record without bound.
                if ((captureSize += capture.Size) > MaxCaptureSize) throw Cap();
                details.Add(capture.Row.DeepClone());
                continue;
            }
            JsonObject body = e.Type switch
            {
                "Wall" => new JsonObject
                {
                    ["geometryType"] = "Straight",
                    ["begCoordinate"] = XY(e.Begin), ["endCoordinate"] = XY(e.End),
                    ["height"] = R(e.Height), ["bottomOffset"] = R(e.Level),
                    ["begThickness"] = R(e.Thickness), ["endThickness"] = R(e.Thickness),
                },
                "Slab" => new JsonObject
                {
                    ["thickness"] = R(e.Thickness), ["level"] = 0.0, ["zCoordinate"] = R(e.Level),
                    ["polygonOutline"] = ClosedOutline(e.Points), ["holes"] = new JsonArray(),
                },
                "Circle" or "Arc" => new JsonObject
                {
                    ["origin"] = XY(e.Begin), ["radius"] = R(e.Radius), ["begAngle"] = R(e.BegAngle), ["endAngle"] = R(e.EndAngle),
                },
                _ => new JsonObject
                {
                    ["coordinates"] = new JsonArray(e.Points.Select(pt => (JsonNode)XY(pt)).ToArray()), ["arcs"] = new JsonArray(),
                },
            };
            var entry = new JsonObject
            {
                ["elementId"] = new JsonObject { ["guid"] = e.Guid }, ["type"] = e.Type, ["floorIndex"] = 0, ["details"] = body,
            };
            if (e.LayerIndex is int layerIndex) entry["layerIndex"] = layerIndex;   // only for elements placed on a named layer
            details.Add(entry);
        }
        return new JsonObject { ["detailsOfElements"] = details };
    }

    private JsonNode DeleteElements(string cmd, JsonObject p)
    {
        var guids = Guids(cmd, Arr(cmd, p, "elements"));
        var doomed = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
        var results = new JsonArray();
        foreach (var g in guids)
        {
            var found = _byGuid.TryGetValue(g, out var target);
            RequireEditable(cmd, target);
            if (found) doomed.Add(g);
            results.Add(found ? Ok() : NotFound(g));
        }
        if (doomed.Count > 0)
        {
            foreach (var g in doomed) { _points -= _byGuid[g].PointCount; _byGuid.Remove(g); }
            _order.RemoveAll(e => doomed.Contains(e.Guid));   // one O(n) pass per call, never per element
        }
        return new JsonObject { ["executionResults"] = results };
    }

    private JsonNode MoveElements(string cmd, JsonObject p)
    {
        var items = Arr(cmd, p, "elementsWithMoveVectors");
        var plan = new List<(Element? Target, double Dx, double Dy, double Dz, bool Copy)>(Math.Min(items.Count, MaxElements));
        long newElements = 0, newPoints = 0;
        foreach (var item in items)
        {
            var guid = GuidOf(cmd, item);
            var v = (item as JsonObject)?["moveVector"];
            var dx = Num(cmd, v, "x"); var dy = Num(cmd, v, "y");
            var dz = (v as JsonObject)?["z"] is null ? 0 : Num(cmd, v, "z");
            var copy = (item as JsonObject)?["copy"] is JsonNode c
                ? (c is JsonValue cv && cv.TryGetValue<bool>(out var b) ? b : throw Bad(cmd, "'copy' must be a boolean"))
                : false;
            _byGuid.TryGetValue(guid, out var target);
            RequireEditable(cmd, target);
            if (copy && target is not null)
            {
                newElements++; newPoints += target.PointCount;
                if (_order.Count + newElements > MaxElements || _points + newPoints > MaxPoints) throw Cap();
            }
            plan.Add((target, dx, dy, dz, copy));
        }
        var results = new JsonArray();
        foreach (var (target, dx, dy, dz, copy) in plan)
        {
            if (target is null) { results.Add(new JsonObject { ["success"] = false, ["error"] = new JsonObject { ["code"] = -1, ["message"] = "element not found" } }); continue; }
            var moved = target.Translated(copy ? NewGuid() : target.Guid, dx, dy, dz);
            if (copy) { Add(moved); }
            else { target.Points = moved.Points; target.Begin = moved.Begin; target.End = moved.End; target.Level = moved.Level; target.Seeded = false; }
            results.Add(Ok());
        }
        return new JsonObject { ["executionResults"] = results };
    }

    private JsonNode Unsupported(string command)
    {
        var name = command.Length > MaxCommandChars ? command[..MaxCommandChars] : command;
        Note("unsupported_command", name);
        throw ArchicadException.ForResponse(name, Failure(-1, $"'{name}' is not implemented by the Studio Archicad emulator"));
    }

    // ---- store and helpers -------------------------------------------------------------------------------

    /// Called only after the whole batch validated and passed the caps; Add keeps the point total.
    private JsonNode Commit(List<Element> pending)
    {
        foreach (var e in pending) Add(e);
        return IdsNode(pending.Select(e => e.Guid));
    }

    private void Add(Element e)
    {
        _order.Add(e); _byGuid[e.Guid] = e; _points += e.PointCount;
    }

    private void Note(string code, string message)
    {
        if (_fidelity.Count >= MaxFidelity || !_fidelityKeys.Add(code + "\n" + message)) return;
        _fidelity.Add((code, message));
    }

    private EmulatorCapExceededException Cap()
    {
        CapExceeded = true;
        return new EmulatorCapExceededException();
    }

    private static string NewGuid() => Guid.NewGuid().ToString().ToUpperInvariant();

    private static JsonObject Failure(int code, string message) =>
        new() { ["succeeded"] = false, ["error"] = new JsonObject { ["code"] = code, ["message"] = message } };

    private static ArchicadException Bad(string cmd, string message) => ArchicadException.ForResponse(cmd, Failure(-2, message));

    private static JsonObject Ok() => new() { ["success"] = true };

    private static JsonObject NotFound(string guid) =>
        new() { ["success"] = false, ["error"] = new JsonObject { ["code"] = -1, ["message"] = $"element not found: {guid}" } };

    private static JsonObject IdsNode(IEnumerable<string> guids) => new()
    {
        ["elements"] = new JsonArray(guids.Select(g => (JsonNode)new JsonObject { ["elementId"] = new JsonObject { ["guid"] = g } }).ToArray()),
    };

    private static JsonArray Arr(string cmd, JsonNode? n, string key) =>
        (n as JsonObject)?[key] as JsonArray ?? throw Bad(cmd, $"'{key}' must be an array");

    private static string Str(string cmd, JsonNode? n, string key) =>
        (n as JsonObject)?[key] is JsonValue v && v.TryGetValue<string>(out var s) && s.Length > 0 && s.Length <= MaxCommandChars
            ? s : throw Bad(cmd, $"'{key}' must be a non-empty string");

    private static double Num(string cmd, JsonNode? n, string key) =>
        (n as JsonObject)?[key] is JsonValue v && TryDouble(v, out var d) && double.IsFinite(d)
            ? d : throw Bad(cmd, $"'{key}' must be a finite number");

    private static bool TryDouble(JsonValue v, out double d)
    {
        if (v.TryGetValue<double>(out d)) return true;
        if (v.TryGetValue<int>(out var i)) { d = i; return true; }
        if (v.TryGetValue<long>(out var l)) { d = l; return true; }
        if (v.TryGetValue<float>(out var f)) { d = f; return true; }
        if (v.TryGetValue<decimal>(out var m)) { d = (double)m; return true; }
        if (v.TryGetValue<JsonElement>(out var e) && e.ValueKind == JsonValueKind.Number && e.TryGetDouble(out d)) return true;
        d = 0;
        return false;
    }

    private static Pt Coord(string cmd, JsonNode? n) => new(Num(cmd, n, "x"), Num(cmd, n, "y"));

    /// Optional "layerIndex" of a create item: absent -> null (tool default layer); present -> an existing layer index.
    private int? LayerOf(string cmd, JsonNode? item)
    {
        if ((item as JsonObject)?["layerIndex"] is null) return null;
        var d = Num(cmd, item, "layerIndex");
        if (d != Math.Floor(d) || d < 1 || d > int.MaxValue || !_layers.Any(l => l.Index == (int)d))
            throw Bad(cmd, $"'layerIndex' {d} is not an existing layer");
        return (int)d;
    }

    /// Counter-clockwise points from beg to end (radians); a full turn when closed (closing point not repeated).
    private static Pt[] Tessellate(Pt origin, double radius, double beg, double end, bool closed)
    {
        const double turn = 2 * Math.PI;
        double sweep = closed ? turn : end - beg;
        if (!closed)
        {
            sweep -= turn * Math.Floor(sweep / turn);
            if (sweep == 0) sweep = turn;
        }
        int segments = Math.Max(2, (int)Math.Ceiling(sweep / turn * CurveSegmentsPerTurn));
        int count = closed ? segments : segments + 1;
        var pts = new Pt[count];
        for (int i = 0; i < count; i++)
        {
            double a = beg + sweep * i / segments;
            pts[i] = new Pt(origin.X + radius * Math.Cos(a), origin.Y + radius * Math.Sin(a));
        }
        return pts;
    }

    private static string GuidOf(string cmd, JsonNode? item) => Str(cmd, (item as JsonObject)?["elementId"], "guid");

    private static List<string> Guids(string cmd, JsonArray arr) => arr.Select(item => GuidOf(cmd, item)).ToList();

    /// Centreline offset by thickness/2 on both sides: a closed 4-point ring, first point not repeated.
    private static Pt[] WallOutline(Element w)
    {
        double dx = w.End.X - w.Begin.X, dy = w.End.Y - w.Begin.Y, len = Math.Sqrt(dx * dx + dy * dy);
        double h = w.Thickness / 2, nx = -dy / len * h, ny = dx / len * h;
        return
        [
            new Pt(w.Begin.X + nx, w.Begin.Y + ny), new Pt(w.End.X + nx, w.End.Y + ny),
            new Pt(w.End.X - nx, w.End.Y - ny), new Pt(w.Begin.X - nx, w.Begin.Y - ny),
        ];
    }

    /// Output rounding: 1e-9 m clears float noise; "+ 0.0" turns -0 into 0.
    private static double R(double v) => Math.Round(v, 9) + 0.0;

    private static JsonArray PtNode(Pt p) => new((JsonNode)R(p.X), (JsonNode)R(p.Y));

    private static JsonArray PtArr(IEnumerable<Pt> pts) => new(pts.Select(p => (JsonNode)PtNode(p)).ToArray());

    private static JsonObject XY(Pt p) => new() { ["x"] = R(p.X), ["y"] = R(p.Y) };

    /// Tapir 2.2 GetDetailsOfElements slab outline: closed ring with the closing point repeated.
    private static JsonArray ClosedOutline(Pt[] pts)
    {
        var arr = new JsonArray(pts.Select(pt => (JsonNode)XY(pt)).ToArray());
        if (pts.Length > 0 && pts[0] != pts[^1]) arr.Add(XY(pts[0]));
        return arr;
    }
}

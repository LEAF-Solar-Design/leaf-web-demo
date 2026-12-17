using System.Text.Json;
using System.Text.Json.Nodes;
using System.Text.RegularExpressions;

namespace Leaf.Revit;

public sealed class EmulatorCapExceededException() : Exception("emulator_cap_exceeded");

public sealed class RevitEmulator : ITransport
{
    public const int MaxElements = 20_000;
    public const int MaxPoints = 200_000;
    public const int MaxFidelity = 64;
    public const int MaxCommandChars = 128;
    public const int WallOutlinePoints = 4;

    private sealed class Element
    {
        public required string UniqueId { get; init; }
        public required string Type { get; init; }
        public string? LeafKind { get; init; }
        public Pt[] Points { get; set; } = [];
        public Pt Begin { get; set; }
        public Pt End { get; set; }
        public double Thickness { get; init; }
        public double Height { get; init; }
        public string? HostId { get; init; }
        public double Width { get; init; }
        public string? Name { get; init; }
        public string? Family { get; set; }
        public string? TypeName { get; set; }
        public string? Text { get; init; }
        public Dictionary<string, object>? Parameters { get; set; }
        public (int R, int G, int B)? Color { get; set; }
        public double Diameter { get; init; }
        public double Level { get; set; }
        public bool Closed { get; init; }
        public bool Seeded { get; set; }
        public bool WasSeeded { get; init; }
        public int PointCount => Type is "Wall" or "Window" or "Door" ? WallOutlinePoints : Points.Length;
        public Element Translated(string id, double dx, double dy, double dz) => new()
        {
            UniqueId = id, Type = Type, LeafKind = LeafKind, Thickness = Thickness, Height = Height, Diameter = Diameter,
            Width = Width, Name = Name, Family = Family, TypeName = TypeName, Text = Text, Color = Color,
            Parameters = Parameters is null ? null : new(Parameters),
            Closed = Closed, WasSeeded = id == UniqueId && WasSeeded,
            Begin = new Pt(Begin.X + dx, Begin.Y + dy, Begin.Z + dz),
            End = new Pt(End.X + dx, End.Y + dy, End.Z + dz),
            Points = Points.Select(p => new Pt(p.X + dx, p.Y + dy, p.Z + dz)).ToArray(), Level = Level + dz,
        };
    }

    private readonly object _gate = new();
    private readonly List<Element> _order = new();
    private readonly Dictionary<string, Element> _byId = new(StringComparer.OrdinalIgnoreCase);
    private readonly HashSet<string> _openingHosts = new(StringComparer.OrdinalIgnoreCase);
    private readonly List<(string Category, string Family, string Type)> _loadedTypes = new();
    private readonly HashSet<(string Category, string Family, string Type)> _loadedTypeSet = new();
    private string[] _specColumns = [];
    private readonly List<Dictionary<string, object?>> _specRows = new();
    private List<string>? _selectedIds;
    private readonly List<string> _createdIds = new(), _updatedIds = new(), _erasedIds = new();
    private readonly List<(string Code, string Message)> _fidelity = new() { ("emulated_host", "Ran against the Studio Revit emulator, not Revit.") };
    private readonly HashSet<string> _fidelityKeys = new(StringComparer.Ordinal);
    private long _points;
    public bool CapExceeded { get; private set; }

    public JsonNode Execute(string command, JsonObject parameters)
    {
        if (string.IsNullOrEmpty(command)) throw Bad("(empty)", "command name is required");
        lock (_gate)
        {
            if (CapExceeded) throw new EmulatorCapExceededException();
            return command switch
            {
                "CreateWalls" => Create(command, parameters, "wallsData", "Wall"),
                "CreateFloors" => Create(command, parameters, "floorsData", "Floor"),
                "CreateFlatRoofs" => Create(command, parameters, "roofsData", "Roof"),
                "CreateDoors" => Create(command, parameters, "doorsData", "Door"),
                "CreateWindows" => Create(command, parameters, "windowsData", "Window"),
                "CreateConduits" => Create(command, parameters, "conduitsData", "Conduit"),
                "CreateModelLines" => Create(command, parameters, "linesData", "ModelLine"),
                "GetEquipment" => GetEquipment(command, parameters),
                "ListTypes" => ListTypes(command, parameters),
                "ChangeType" => ChangeType(command, parameters),
                "GetSpecTable" => GetSpecTable(command, parameters),
                "SetParameters" => SetParameters(command, parameters),
                "GetParameters" => GetParameters(command, parameters),
                "ColorElements" => ColorElements(command, parameters),
                "CreateTextNotes" => Create(command, parameters, "notesData", "TextNote"),
                "GetElementsByType" => Ids(_order.Where(e => e.Type == Str(command, parameters, "elementType")).Select(e => e.UniqueId)),
                "GetSelectedElements" => Selection(),
                "GetDetailsOfElements" => Details(command, parameters),
                "DeleteElements" => Delete(command, parameters),
                "MoveElements" => Move(command, parameters),
                "ZoomToFit" => new JsonObject(),
                _ => Unsupported(command),
            };
        }
    }

    public void Seed(JsonObject seed)
    {
        ArgumentNullException.ThrowIfNull(seed);
        lock (_gate)
        {
            const string cmd = "drawing_seed";
            var pending = new List<Element>();
            long points = 0;
            foreach (var (key, type) in new[] { ("floors", "Floor"), ("slabs", "Floor"), ("walls", "Wall"),
                ("conduits", "Conduit"), ("modelLines", "ModelLine"), ("polylines", "ModelLine"),
                ("equipment", "ElectricalEquipment") })
            {
                if (seed[key] is not JsonArray entries) continue;
                foreach (var item in entries)
                {
                    if (item is not JsonObject obj) throw Bad(cmd, "seed entries must be objects");
                    string id = (obj["uniqueId"] ?? obj["guid"] ?? obj["handle"]) is JsonNode raw
                        ? Text(cmd, raw) : NewId();
                    var element = ParseElement(cmd, obj, type, id, true);
                    if (_order.Count + pending.Count + 1 > MaxElements || _points + points + element.PointCount > MaxPoints) throw Cap();
                    pending.Add(element); points += element.PointCount;
                }
            }
            var known = new HashSet<string>(_byId.Keys, _byId.Comparer);
            foreach (var e in pending)
                if (!known.Add(e.UniqueId)) throw Bad(cmd, "duplicate element id in drawing seed");

            var pendingTypes = new List<(string Category, string Family, string Type)>();
            if (seed.ContainsKey("loadedTypes"))
            {
                var entries = Arr(cmd, seed, "loadedTypes");
                if (entries.Count > MaxElements) throw Cap();
                foreach (var item in entries)
                {
                    if (item is not JsonObject obj) throw Bad(cmd, "loadedTypes entries must be objects");
                    pendingTypes.Add((Str(cmd, obj, "category"), Str(cmd, obj, "family"), Str(cmd, obj, "type")));
                }
            }

            string[]? pendingSpecColumns = null;
            List<Dictionary<string, object?>>? pendingSpecRows = null;
            if (seed.ContainsKey("specTable"))
            {
                if (seed["specTable"] is not JsonObject tableObj) throw Bad(cmd, "specTable must be an object");
                var colsArr = Arr(cmd, tableObj, "columns");
                var rowsArr = Arr(cmd, tableObj, "rows");
                if (colsArr.Count > 64) throw Bad(cmd, "specTable has at most 64 columns");
                if (rowsArr.Count > 5000) throw Bad(cmd, "specTable has at most 5000 rows");
                var colNames = new string[colsArr.Count];
                var colSeen = new HashSet<string>(StringComparer.Ordinal);
                for (int i = 0; i < colsArr.Count; i++)
                {
                    var name = Text(cmd, colsArr[i]);
                    if (!colSeen.Add(name)) throw Bad(cmd, "duplicate column in specTable");
                    colNames[i] = name;
                }
                var parsedRows = new List<Dictionary<string, object?>>(rowsArr.Count);
                foreach (var item in rowsArr)
                {
                    if (item is not JsonObject rowObj) throw Bad(cmd, "specTable rows must be objects");
                    var dict = new Dictionary<string, object?>(colNames.Length);
                    foreach (var col in colNames)
                    {
                        var cell = rowObj[col];
                        if (cell is null) { dict[col] = null; continue; }
                        if (cell is not JsonValue v) throw Bad(cmd, "specTable cells must be number, string, boolean or null");
                        if (v.TryGetValue<string>(out var s)) dict[col] = s;
                        else if (v.TryGetValue<bool>(out var b)) dict[col] = b;
                        else dict[col] = Num(cmd, rowObj, col);
                    }
                    parsedRows.Add(dict);
                }
                pendingSpecColumns = colNames;
                pendingSpecRows = parsedRows;
            }

            // Validate against the complete seed before publishing any geometry or selection.
            List<string>? pendingSelected = null;
            if (seed.ContainsKey("selectedIds"))
            {
                var ids = Arr(cmd, seed, "selectedIds");
                if (ids.Count > MaxElements) throw Cap();
                var selected = new List<string>(ids.Count);
                var seen = new HashSet<string>(_byId.Comparer);
                foreach (var item in ids)
                {
                    var id = Text(cmd, item);
                    if (string.IsNullOrWhiteSpace(id) || !known.TryGetValue(id, out var canonical))
                        throw Bad(cmd, "selectedIds references an unknown element");
                    if (!seen.Add(canonical)) throw Bad(cmd, "duplicate element in selectedIds");
                    selected.Add(canonical);
                }
                pendingSelected = selected;
            }
            if (pendingSelected != null) _selectedIds = pendingSelected;
            foreach (var t in pendingTypes)
                if (_loadedTypeSet.Add(t)) _loadedTypes.Add(t);
            if (pendingSpecColumns != null && pendingSpecRows != null)
            {
                _specColumns = pendingSpecColumns;
                _specRows.Clear();
                _specRows.AddRange(pendingSpecRows);
            }
            foreach (var e in pending) Add(e, false);
        }
    }

    public JsonArray SnapshotElements()
    {
        lock (_gate) return new JsonArray(_order.Where(e => !e.Seeded).Select(e => (JsonNode)Snapshot(e)).ToArray());
    }
    public JsonObject SnapshotDelta()
    {
        lock (_gate) return new JsonObject
        {
            ["created"] = new JsonArray(_createdIds.Where(_byId.ContainsKey).Select(id => (JsonNode)Snapshot(_byId[id])).ToArray()),
            ["updated"] = new JsonArray(_updatedIds.Where(_byId.ContainsKey).Select(id => (JsonNode)Snapshot(_byId[id])).ToArray()),
            ["erased"] = new JsonArray(_erasedIds.Select(id => (JsonNode)JsonValue.Create(id)!).ToArray()),
        };
    }
    public JsonArray SnapshotFidelity()
    {
        lock (_gate) return new JsonArray(_fidelity.Select(f => (JsonNode)new JsonObject { ["code"] = f.Code, ["message"] = f.Message }).ToArray());
    }

    private JsonNode Create(string cmd, JsonObject p, string key, string type)
    {
        var data = Arr(cmd, p, key);
        if (type == "TextNote" && data.Count > 500) throw Bad(cmd, "at most 500 notes per call");
        var newHosts = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
        var pending = new List<Element>();
        long points = 0;
        foreach (var item in data)
        {
            if (item is not JsonObject obj) throw Bad(cmd, "data entries must be objects");
            var e = type is "Window" or "Door" ? ParseOpening(cmd, obj, type) : ParseElement(cmd, obj, type, NewId(), false);
            if (e.HostId is { } host && (_openingHosts.Contains(host) || !newHosts.Add(host)))
                throw Bad(cmd, "only one centred opening per wall is supported");
            if (_order.Count + pending.Count + 1 > MaxElements || _points + points + e.PointCount > MaxPoints) throw Cap();
            pending.Add(e); points += e.PointCount;
        }
        foreach (var e in pending) Add(e, true);
        return Ids(pending.Select(e => e.UniqueId));
    }

    private Element ParseOpening(string cmd, JsonObject obj, string type)
    {
        if (!_byId.TryGetValue(Str(cmd, obj, "hostId"), out var wall) || wall.Type != "Wall")
            throw Bad(cmd, "opening host must be an existing wall");
        var width = Num(cmd, obj, "width");
        var height = Num(cmd, obj, "height");
        var sill = type == "Door" ? 0 : Num(cmd, obj, "sill");
        var level = wall.Level + sill;
        var dx = wall.End.X - wall.Begin.X;
        var dy = wall.End.Y - wall.Begin.Y;
        var length = double.Hypot(dx, dy);
        if (width <= 0 || height <= 0 || (type == "Window" && sill <= 0) || !double.IsFinite(length) || !double.IsFinite(level) ||
            width >= length || sill + height >= wall.Height)
            throw Bad(cmd, "opening must fit inside the host wall");
        var midX = wall.Begin.X + dx / 2;
        var midY = wall.Begin.Y + dy / 2;
        var halfX = dx / length * (width / 2);
        var halfY = dy / length * (width / 2);
        return new Element { UniqueId = NewId(), Type = type, HostId = wall.UniqueId,
            Width = width, Height = height, Thickness = wall.Thickness, Level = level, Closed = true,
            Begin = new Pt(midX - halfX, midY - halfY, level), End = new Pt(midX + halfX, midY + halfY, level) };
    }

    private Element ParseElement(string cmd, JsonObject obj, string type, string id, bool seeded)
    {
        double level = obj["level"] is null ? 0 : Num(cmd, obj, "level");
        if (type == "ElectricalEquipment")
        {
            var name = Text(cmd, obj["name"], 64);
            var family = Text(cmd, obj["family"]);
            var typeName = Text(cmd, obj["type"]);
            var rawPts = Arr(cmd, obj, "points");
            if (rawPts.Count > MaxPoints) throw Cap();
            var eqPts = rawPts.Select(node => Coord(cmd, node)).ToArray();
            if (eqPts.Length > 1 && eqPts[0] == eqPts[^1]) eqPts = eqPts[..^1];
            if (eqPts.Length < 3 || eqPts.Distinct().Count() < 3)
                throw Bad(cmd, "insufficient distinct points");
            var height = Num(cmd, obj, "height");
            if (height <= 0) throw Bad(cmd, "height must be positive");
            var eqParams = new Dictionary<string, object>();
            if (obj["parameters"] is JsonNode pNode)
            {
                if (pNode is not JsonObject fields) throw Bad(cmd, "parameters must be an object");
                ApplyParameters(cmd, fields, eqParams);
            }
            return new Element { UniqueId = id, Type = type, Name = name, Family = family, TypeName = typeName,
                Height = height, Level = level, Closed = true, Points = eqPts, Parameters = eqParams,
                Seeded = seeded, WasSeeded = seeded };
        }
        if (type == "TextNote")
            return new Element { UniqueId = id, Type = type, Text = Text(cmd, obj["text"], 256),
                Level = level, Points = [Coord(cmd, obj)] };
        if (type == "Wall" || type == "Conduit")
        {
            var begin = Coord(cmd, obj["begin"]);
            var end = Coord(cmd, obj["end"]);
            if (type == "Wall" ? begin.X == end.X && begin.Y == end.Y : begin == end)
                throw Bad(cmd, "begin and end must differ");
            double thickness = type == "Wall" ? Num(cmd, obj, "thickness") : 0;
            double height = type == "Wall" ? Num(cmd, obj, "height") : 0;
            double diameter = type == "Conduit" ? Num(cmd, obj, "diameter") : 0;
            if (type == "Wall" && (thickness <= 0 || height <= 0) || type == "Conduit" && diameter <= 0)
                throw Bad(cmd, "dimensions must be positive");
            return new Element { UniqueId = id, Type = type, Begin = begin, End = end,
                Points = type == "Conduit" ? [begin, end] : [], Thickness = thickness, Height = height,
                Diameter = diameter, Level = level, Seeded = seeded, WasSeeded = seeded };
        }
        var slab = type is "Floor" or "Roof";
        var raw = Arr(cmd, obj, slab ? "outline" : obj.ContainsKey("coordinates") ? "coordinates" : "points");
        if (raw.Count > MaxPoints) throw Cap();
        var pts = raw.Select(node => Coord(cmd, node)).ToArray();
        if (slab && pts.Length > 1 && pts[0] == pts[^1]) pts = pts[..^1];
        if (pts.Length < (slab ? 3 : 2) || slab && pts.Distinct().Count() < 3)
            throw Bad(cmd, "insufficient distinct points");
        var t = slab ? Num(cmd, obj, "thickness") : 0;
        if (slab && t <= 0) throw Bad(cmd, "thickness must be positive");
        string? kind = null;
        if (type == "ModelLine")
        {
            kind = obj.ContainsKey("leafKind") ? obj["leafKind"]?.ToString()
                : pts.Length == 2 ? "line" : "lwpolyline";
            if (kind is not ("line" or "lwpolyline" or "circle" or "arc"))
                throw Bad(cmd, "invalid leafKind");
        }
        return new Element { UniqueId = id, Type = type, Points = pts, LeafKind = kind, Thickness = t, Level = level,
            Closed = slab || pts.Length >= 3 && pts[0].X == pts[^1].X && pts[0].Y == pts[^1].Y,
            Seeded = seeded, WasSeeded = seeded };
    }

    private Element Target(string cmd, JsonNode? item)
    {
        var id = IdOf(cmd, item);
        return _byId.TryGetValue(id, out var e) ? e : throw Bad(cmd, $"element not found: {id}");
    }
    private void MarkUpdated(Element e)
    {
        if (e.Seeded) _updatedIds.Add(e.UniqueId);
        e.Seeded = false;
    }
    private static string ParameterName(string cmd, string name) =>
        Regex.IsMatch(name, @"\A[A-Za-z][A-Za-z0-9 _-]{0,63}\z") ? name : throw Bad(cmd, "invalid parameter name");

    private static void ApplyParameters(string cmd, JsonObject fields, Dictionary<string, object> values)
    {
        foreach (var (name, node) in fields)
        {
            ParameterName(cmd, name);
            if (node is not JsonValue v) throw Bad(cmd, "expected a number, string or boolean");
            object value;
            if (v.TryGetValue<string>(out var s))
                value = s.Length <= 256 ? s : throw Bad(cmd, "parameter text exceeds 256 characters");
            else if (v.TryGetValue<bool>(out var b)) value = b;
            else value = Num(cmd, fields, name);
            if (values.TryGetValue(name, out var prior) && prior.GetType() != value.GetType())
                throw Bad(cmd, "parameter value kind cannot change");
            values[name] = value;
            if (values.Count > 32) throw Bad(cmd, "at most 32 parameters per element");
        }
    }

    private JsonNode GetEquipment(string cmd, JsonObject p)
    {
        var elements = Arr(cmd, p, "elements");
        if (elements.Count > 2000) throw Bad(cmd, "at most 2000 elements per call");
        var rows = new JsonArray();
        foreach (var item in elements)
        {
            var e = Target(cmd, item);
            if (e.Type != "ElectricalEquipment") throw Bad(cmd, $"element is not electrical equipment: {e.UniqueId}");
            rows.Add(new JsonObject
            {
                ["elementId"] = Id(e.UniqueId),
                ["name"] = e.Name ?? "",
                ["family"] = e.Family ?? "",
                ["type"] = e.TypeName ?? "",
                ["category"] = e.Type,
                ["level"] = R(e.Level),
            });
        }
        return new JsonObject { ["equipment"] = rows };
    }
    private JsonNode ListTypes(string cmd, JsonObject p)
    {
        var category = Str(cmd, p, "category");
        var rows = new JsonArray();
        foreach (var t in _loadedTypes)
            if (t.Category == category)
                rows.Add(new JsonObject { ["category"] = t.Category, ["family"] = t.Family, ["type"] = t.Type });
        return new JsonObject { ["types"] = rows };
    }
    private JsonNode ChangeType(string cmd, JsonObject p)
    {
        var data = Arr(cmd, p, "typeData");
        if (data.Count > 2000) throw Bad(cmd, "at most 2000 items per call");
        var pending = new List<(Element Element, string Family, string Type)>(data.Count);
        foreach (var item in data)
        {
            var e = Target(cmd, item);
            var family = Str(cmd, item, "family");
            var type = Str(cmd, item, "type");
            if (!_loadedTypeSet.Contains((e.Type, family, type)))
                throw Bad(cmd, $"type '{family}: {type}' is not loaded for category '{e.Type}'");
            pending.Add((e, family, type));
        }
        foreach (var (e, family, type) in pending)
        {
            e.Family = family;
            e.TypeName = type;
            MarkUpdated(e);
        }
        return new JsonObject();
    }
    private JsonNode GetSpecTable(string cmd, JsonObject p) => new JsonObject
    {
        ["columns"] = new JsonArray(_specColumns.Select(c => (JsonNode)JsonValue.Create(c)!).ToArray()),
        ["rows"] = new JsonArray(_specRows.Select(r => JsonSerializer.SerializeToNode(r)!).ToArray()),
    };

    private JsonNode SetParameters(string cmd, JsonObject p)
    {
        var data = Arr(cmd, p, "parameterData");
        if (data.Count > 2000) throw Bad(cmd, "at most 2000 parameter items per call");
        // Stage by element so repeated IDs share the same name limit and value kinds.
        var pending = new Dictionary<Element, Dictionary<string, object>>();
        foreach (var item in data)
        {
            var e = Target(cmd, item);
            if (item!["values"] is not JsonObject fields) throw Bad(cmd, "values must be an object");
            if (fields.Count == 0) continue;
            if (!pending.TryGetValue(e, out var values))
                pending[e] = values = e.Parameters is null ? new() : new(e.Parameters);
            ApplyParameters(cmd, fields, values);
        }
        foreach (var (e, values) in pending)
        {
            e.Parameters = values;
            MarkUpdated(e);
        }
        return new JsonObject();
    }
    private JsonNode GetParameters(string cmd, JsonObject p)
    {
        var elements = Arr(cmd, p, "elements");
        var names = Arr(cmd, p, "names");
        if (elements.Count > 2000 || names.Count > 32) throw Bad(cmd, "at most 2000 elements and 32 names per call");
        var keys = names.Select(n => ParameterName(cmd, Text(cmd, n))).ToArray();
        var rows = new JsonArray();
        foreach (var item in elements)
        {
            var e = Target(cmd, item);
            var values = new Dictionary<string, object?>(keys.Length);
            foreach (var name in keys) values[name] = e.Parameters?.GetValueOrDefault(name);
            rows.Add(new JsonObject { ["elementId"] = Id(e.UniqueId), ["values"] = JsonSerializer.SerializeToNode(values) });
        }
        return new JsonObject { ["parameters"] = rows };
    }
    private JsonNode ColorElements(string cmd, JsonObject p)
    {
        int Channel(JsonNode? item, string key)
        {
            var value = Num(cmd, item, key);
            return value is >= 0 and <= 255 && double.IsInteger(value) ? (int)value
                : throw Bad(cmd, "color channels must be integers from 0 to 255");
        }
        var pending = new Dictionary<Element, (int R, int G, int B)>();
        foreach (var item in Arr(cmd, p, "colorData"))
            pending[Target(cmd, item)] = (Channel(item, "r"), Channel(item, "g"), Channel(item, "b"));
        foreach (var (e, color) in pending)
        {
            e.Color = color;
            MarkUpdated(e);
        }
        return new JsonObject();
    }

    private JsonNode Selection()
    {
        if (_selectedIds != null) return Ids(_selectedIds);
        Note("emulated_selection", "GetSelectedElements: the emulator has no user selection, so it returned none.");
        return Ids([]);
    }
    private JsonNode Details(string cmd, JsonObject p)
    {
        var details = new JsonArray();
        foreach (var id in ReadIds(cmd, Arr(cmd, p, "elements")))
        {
            if (!_byId.TryGetValue(id, out var e))
            {
                details.Add(new JsonObject { ["error"] = new JsonObject { ["code"] = -1, ["message"] = $"element not found: {id}" } });
                continue;
            }
            var snapshot = Snapshot(e, xyz: true);
            if (e.LeafKind != null) snapshot["leafKind"] = e.LeafKind;
            details.Add(new JsonObject { ["elementId"] = Id(e.UniqueId), ["type"] = e.Type, ["level"] = R(e.Level),
                ["details"] = snapshot });
        }
        return new JsonObject { ["detailsOfElements"] = details };
    }
    private JsonNode Delete(string cmd, JsonObject p)
    {
        var ids = ReadIds(cmd, Arr(cmd, p, "elements"));
        var doomed = ids.Where(_byId.ContainsKey).ToHashSet(StringComparer.OrdinalIgnoreCase);
        if (_order.Any(e => e.HostId is { } host && doomed.Contains(host) && !doomed.Contains(e.UniqueId)))
            throw Bad(cmd, "delete hosted openings together with their walls");
        foreach (var id in doomed)
        {
            var e = _byId[id]; _points -= e.PointCount; _byId.Remove(id);
            if (e.HostId != null) _openingHosts.Remove(e.HostId);
            _createdIds.Remove(e.UniqueId); _updatedIds.Remove(e.UniqueId);
            if (e.WasSeeded && !_erasedIds.Contains(id)) _erasedIds.Add(id);
        }
        _order.RemoveAll(e => doomed.Contains(e.UniqueId));
        _selectedIds?.RemoveAll(doomed.Contains);
        return new JsonObject { ["executionResults"] = new JsonArray(ids.Select(id => (JsonNode)new JsonObject { ["success"] = doomed.Contains(id) }).ToArray()) };
    }
    private JsonNode Move(string cmd, JsonObject p)
    {
        var plan = new List<(Element? Element, double X, double Y, double Z, bool Copy)>();
        long newElements = 0, newPoints = 0;
        foreach (var item in Arr(cmd, p, "elementsWithMoveVectors"))
        {
            var id = IdOf(cmd, item);
            var v = (item as JsonObject)?["moveVector"];
            double dx = Num(cmd, v, "x"), dy = Num(cmd, v, "y"), dz = (v as JsonObject)?["z"] is null ? 0 : Num(cmd, v, "z");
            var copyNode = (item as JsonObject)?["copy"];
            bool copy = copyNode is null ? false : copyNode is JsonValue cv && cv.TryGetValue<bool>(out var b)
                ? b : throw Bad(cmd, "copy must be boolean");
            _byId.TryGetValue(id, out var target);
            if (target?.HostId != null || _openingHosts.Contains(id))
                throw Bad(cmd, "moving or copying hosted openings and their walls is not supported");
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
            if (target is null) { results.Add(new JsonObject { ["success"] = false }); continue; }
            var moved = target.Translated(copy ? NewId() : target.UniqueId, dx, dy, dz);
            if (copy) Add(moved, true);
            else
            {
                target.Points = moved.Points; target.Begin = moved.Begin; target.End = moved.End;
                target.Level = moved.Level;
                MarkUpdated(target);
            }
            results.Add(new JsonObject { ["success"] = true });
        }
        return new JsonObject { ["executionResults"] = results };
    }
    private JsonNode Unsupported(string command)
    {
        var name = command.Length > MaxCommandChars ? command[..MaxCommandChars] : command;
        Note("unsupported_command", name);
        throw RevitException.ForResponse(name, Failure(-1, $"'{name}' is not implemented by the Studio Revit emulator"));
    }

    // Overlay snapshots project to XY [x,y]; element details (xyz) keep elevation as [x,y,z].
    private JsonObject Snapshot(Element e, bool xyz = false)
    {
        Pt[] pts = e.Type is "Wall" or "Window" or "Door" ? WallOutline(e) : e.Points;
        Func<Pt, JsonArray> coord = xyz ? Triple : Pair;
        var obj = new JsonObject { ["uniqueId"] = e.UniqueId, ["type"] = e.Type,
            ["points"] = new JsonArray(pts.Select(p => (JsonNode)coord(p)).ToArray()),
            ["closed"] = e.Type is "Wall" or "Floor" || e.Closed, ["level"] = R(e.Level) };
        if (e.Type == "Wall") { obj["begin"] = coord(e.Begin); obj["end"] = coord(e.End); obj["thickness"] = R(e.Thickness); obj["height"] = R(e.Height); }
        if (e.Type is "Window" or "Door")
        {
            obj["hostId"] = e.HostId; obj["width"] = R(e.Width); obj["height"] = R(e.Height);
        }
        if (e.Type is "Floor" or "Roof") obj["thickness"] = R(e.Thickness);
        if (e.Type == "Conduit") obj["diameter"] = R(e.Diameter);
        if (e.Type == "ElectricalEquipment")
        {
            obj["name"] = e.Name; obj["family"] = e.Family; obj["typeName"] = e.TypeName; obj["height"] = R(e.Height);
        }
        if (e.Type == "TextNote") obj["text"] = e.Text;
        if (e.Parameters != null) obj["parameters"] = JsonSerializer.SerializeToNode(e.Parameters);
        if (e.Color is { } color) obj["color"] = new JsonArray(color.R, color.G, color.B);
        return obj;
    }
    private void Add(Element e, bool created)
    {
        _order.Add(e); _byId.Add(e.UniqueId, e); _points += e.PointCount;
        if (e.HostId != null) _openingHosts.Add(e.HostId);
        if (created) _createdIds.Add(e.UniqueId);
    }
    private void Note(string code, string message)
    {
        if (_fidelity.Count < MaxFidelity && _fidelityKeys.Add(code + "\n" + message)) _fidelity.Add((code, message));
    }
    private EmulatorCapExceededException Cap() { CapExceeded = true; return new(); }
    private static string NewId() => Guid.NewGuid().ToString().ToUpperInvariant();
    private static JsonObject Failure(int code, string message) => new() { ["succeeded"] = false,
        ["error"] = new JsonObject { ["code"] = code, ["message"] = message } };
    private static RevitException Bad(string cmd, string message) => RevitException.BadArgument(cmd, message);
    private static JsonObject Id(string id) => new() { ["uniqueId"] = id };
    private static JsonObject Ids(IEnumerable<string> ids) => new() { ["elements"] = new JsonArray(ids.Select(id => (JsonNode)new JsonObject { ["elementId"] = Id(id) }).ToArray()) };
    private static JsonArray Arr(string cmd, JsonNode? obj, string key) => (obj as JsonObject)?[key] as JsonArray ?? throw Bad(cmd, $"{key} must be an array");
    private static string Text(string cmd, JsonNode? n, int max = MaxCommandChars) => n is JsonValue v && v.TryGetValue<string>(out var s) && s.Length > 0 && s.Length <= max
        ? s : throw Bad(cmd, "expected nonempty string");
    private static string Str(string cmd, JsonNode? obj, string key) => Text(cmd, (obj as JsonObject)?[key]);
    private static double Num(string cmd, JsonNode? obj, string key)
    {
        var n = (obj as JsonObject)?[key];
        if (n is JsonValue v)
        {
            if (v.TryGetValue<double>(out var d) && double.IsFinite(d)) return d;
            if (v.TryGetValue<int>(out var i)) return i;
            if (v.TryGetValue<long>(out var l)) return l;
            if (v.TryGetValue<float>(out var f) && double.IsFinite(f)) return f;
            if (v.TryGetValue<decimal>(out var m)) return (double)m;
            if (v.TryGetValue<JsonElement>(out var e) && e.ValueKind == JsonValueKind.Number
                && e.TryGetDouble(out d) && double.IsFinite(d)) return d;
        }
        throw Bad(cmd, $"{key} must be a finite number");
    }
    private static Pt Coord(string cmd, JsonNode? node)
    {
        if (node is JsonArray arr && arr.Count is 2 or 3)
        {
            var obj = new JsonObject { ["x"] = arr[0]?.DeepClone(), ["y"] = arr[1]?.DeepClone(),
                ["z"] = arr.Count == 3 ? arr[2]?.DeepClone() : JsonValue.Create(0) };
            return new Pt(Num(cmd, obj, "x"), Num(cmd, obj, "y"), Num(cmd, obj, "z"));
        }
        return new Pt(Num(cmd, node, "x"), Num(cmd, node, "y"), (node as JsonObject)?["z"] is null ? 0 : Num(cmd, node, "z"));
    }
    private static string IdOf(string cmd, JsonNode? item) => Str(cmd, (item as JsonObject)?["elementId"], "uniqueId");
    private static List<string> ReadIds(string cmd, JsonArray items) => items.Select(item => IdOf(cmd, item)).ToList();
    private static Pt[] WallOutline(Element w)
    {
        double dx = w.End.X - w.Begin.X, dy = w.End.Y - w.Begin.Y, len = Math.Sqrt(dx * dx + dy * dy);
        double h = w.Thickness / 2, nx = -dy / len * h, ny = dx / len * h;
        return [new(w.Begin.X + nx, w.Begin.Y + ny, w.Begin.Z), new(w.End.X + nx, w.End.Y + ny, w.End.Z),
            new(w.End.X - nx, w.End.Y - ny, w.End.Z), new(w.Begin.X - nx, w.Begin.Y - ny, w.Begin.Z)];
    }
    private static double R(double v) => Math.Round(v, 9) + 0.0;
    private static JsonArray Pair(Pt p) => new((JsonNode)R(p.X), (JsonNode)R(p.Y));
    private static JsonArray Triple(Pt p) => new((JsonNode)R(p.X), (JsonNode)R(p.Y), (JsonNode)R(p.Z));
}

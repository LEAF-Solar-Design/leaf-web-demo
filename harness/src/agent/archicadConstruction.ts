// Fixed source only. A request, property name or project value never becomes script text.
export const CLASH_REQUEST = "Check selected elements for possible clashes using 3D bounding boxes.";
export const GLASS_REQUEST = "Group selected glass panels by mark and actual size.";
export const SLEEVE_REQUEST = "Compare selected sleeves and risers and preview review clouds.";

const imports = "using System.Text.Json.Nodes;\n\n";

const scalars = String.raw`string Text(JsonNode node) =>
    node is JsonValue value && value.TryGetValue<string>(out var s)
    && !String.IsNullOrWhiteSpace(s) && s.Length <= 128 && !s.Any(Char.IsControl) ? s.Trim() : null;
double Number(JsonNode node) =>
    node is JsonValue value && value.TryGetValue<double>(out var n) && Double.IsFinite(n) ? n : Double.NaN;
`;
const story = String.raw`int? Story(JsonObject row) =>
    row["floorIndex"] is JsonValue value && value.TryGetValue<int>(out var i) ? i : null;
`;
const fields = String.raw`string Field(string key, string fallback) {
    if (Ctx.Args[key] == null) return fallback;
    var text = Ctx.Args[key].Type == JTokenType.String ? Ctx.Args.Value<string>(key)?.Trim() : null;
    if (String.IsNullOrEmpty(text) || text.Length > 128 || text.Any(Char.IsControl))
        throw new ArgumentException("Invalid field or prefix: " + key);
    return text;
}
`;
const property = String.raw`JsonNode Property(JsonObject row, string name) =>
    (row["properties"] as JsonObject)?[name] ?? (row["details"] as JsonObject)?[name];
`;
const mappedMark = String.raw`var markField = Field("mark_property", "mark");
string Mark(JsonObject row) => Text((markField == "mark" ? row["mark"] : null) ?? Property(row, markField));

`;
const reader = String.raw`// Detail responses can arrive out of order. Join by ID within each requested batch.
IEnumerable<(string id, JsonObject row)> Read(ElementId[] requested, bool selectionDetails = true) {
    if (requested.Length > 2000) throw new InvalidOperationException("Use up to 2,000 elements per read.");
    foreach (var batch in requested.Chunk(100)) {
        Ctx.Cancel.ThrowIfCancellationRequested();
        var rows = new Dictionary<string, JsonObject>(StringComparer.OrdinalIgnoreCase);
        var details = selectionDetails ? Ctx.Ac.GetSelectionDetails(batch) : Ctx.Ac.GetDetails(batch);
        // Raw Tapir polyline rows can omit GUIDs. Only a complete ordered response
        // with no identifiers at all is positional. Never mix the two join modes.
        if (!selectionDetails && details.Count == batch.Length && details.All(item =>
            item is JsonObject poly && !poly.ContainsKey("elementId") && !poly.ContainsKey("guid")
            && poly["error"] == null && Text(poly["type"]) is "PolyLine" or "Polyline")) {
            for (int i = 0; i < batch.Length; i++) yield return (batch[i].Guid, details[i].AsObject());
            continue;
        }
        foreach (var item in details.OfType<JsonObject>()) {
            var id = Text((item["elementId"] as JsonObject)?["guid"]);
            if (id == null) continue;
            if (rows.ContainsKey(id) || item["error"] != null || Text(item["type"]) == null) rows[id] = null;
            else rows[id] = item;
        }
        foreach (var item in batch) {
            rows.TryGetValue(item.Guid, out var row);
            yield return (item.Guid, row);
        }
    }
}
var ids = Ctx.Ac.GetReviewSelection().DistinctBy(i => i.Guid, StringComparer.OrdinalIgnoreCase)
    .OrderBy(i => i.Guid, StringComparer.OrdinalIgnoreCase).ToArray();
`;
const issues = String.raw`var issues = new List<object>();
void Skip(string id, string reason) => issues.Add(new { id, reason });
`;

const selection = imports + scalars + story + fields + property + mappedMark + reader + issues;

// Libraries read the current selection only when called. Keep the full precision
// of each visible vertical face so the author chooses grouping and rounding.
export const PANEL_PIECE = imports + String.raw`
IReadOnlyList<(string guid, string mark, double width_mm, double height_mm)> Leaf_PanelFaces(string className) {
    if (String.IsNullOrWhiteSpace(className) || className.Length > 128)
        throw new ArgumentException("Supply a panel class name.");
${scalars + reader}
    var faces = new List<(string, string, double, double)>();
    foreach (var (id, row) in Read(ids)) {
        Ctx.Cancel.ThrowIfCancellationRequested();
        if (Text(row?["type"]) != "CurtainWallPanel" || row["details"] is not JsonObject d
            || Text(d["className"]) != className
            || d["isHidden"] is not JsonValue v || !v.TryGetValue<bool>(out var hidden) || hidden
            || d["polygonCoordinates"] is not JsonArray points || points.Count < 3 || points.Count > 128)
            continue;
        var vertices = new List<(double x, double y, double z)>();
        double span2 = 0, minZ = double.PositiveInfinity, maxZ = double.NegativeInfinity;
        double xz = 0, yz = 0;
        foreach (var point in points) {
            if (point is not JsonObject p) break;
            double x = Number(p["x"]), y = Number(p["y"]), z = Number(p["z"]);
            if (!Double.IsFinite(x) || !Double.IsFinite(y) || !Double.IsFinite(z)) break;
            foreach (var a in vertices)
                span2 = Math.Max(span2, (x-a.x)*(x-a.x) + (y-a.y)*(y-a.y));
            // A slanted line can have both width and height. Require a face
            // with nonzero projected area on at least one vertical plane.
            if (vertices.Count >= 2) {
                var origin = vertices[0];
                var prior = vertices[^1];
                xz += (prior.x-origin.x)*(z-origin.z) - (x-origin.x)*(prior.z-origin.z);
                yz += (prior.y-origin.y)*(z-origin.z) - (y-origin.y)*(prior.z-origin.z);
            }
            vertices.Add((x, y, z));
            minZ = Math.Min(minZ, z);
            maxZ = Math.Max(maxZ, z);
        }
        double width = Math.Sqrt(span2)*1000, height = (maxZ-minZ)*1000;
        double area = Math.Abs(xz) + Math.Abs(yz);
        if (vertices.Count == points.Count && area > 0 && width > 0 && height > 0 && Double.IsFinite(area + width + height))
            faces.Add((id, Text(row["mark"]) ?? "", width, height));
    }
    return faces;
}
`;

const glass = String.raw`
var widthField = Field("width_property", "width");
var heightField = Field("height_property", "height");
if (widthField == heightField) throw new ArgumentException("Choose two different dimension fields.");
var scale = Field("dimension_unit", "m") switch {
    "m" => 1000, "mm" => 1, _ => throw new ArgumentException("Choose m or mm.")
};
var panels = new List<(string id, string mark, double width, double height)>();
foreach (var (id, row) in Read(ids)) {
    if (row == null) { Skip(id, "Missing or ambiguous details"); continue; }
    if (Text(row["type"]) != "CurtainWallPanel") { Skip(id, "Not a curtain wall panel"); continue; }
    var mark = Mark(row);
    if (mark == null) { Skip(id, "Missing or invalid mark: " + markField); continue; }
    // Panel edge lengths from rotated faces can differ by floating-point noise.
    // Group in mm to six decimal places, using only the mapped face dimensions.
    var width = Math.Round(Number(Property(row, widthField)) * scale, 6);
    var height = Math.Round(Number(Property(row, heightField)) * scale, 6);
    if (!Double.IsFinite(width) || width <= 0) { Skip(id, "Missing or invalid width: " + widthField); continue; }
    if (!Double.IsFinite(height) || height <= 0) { Skip(id, "Missing or invalid height: " + heightField); continue; }
    panels.Add((id, mark, width, height));
}
var rows = panels.GroupBy(p => (p.mark, p.width, p.height))
    .OrderBy(g => g.Key.mark, StringComparer.Ordinal).ThenBy(g => g.Key.width).ThenBy(g => g.Key.height)
    .Select(g => new { mark = g.Key.mark, width_mm = g.Key.width, height_mm = g.Key.height,
        quantity = g.Count(), panel_ids = g.Select(p => p.id).ToArray() }).ToArray();
return new { selected = ids.Length, reported = panels.Count, skipped = issues.Count,
    status = ids.Length == 0 ? "empty_selection" : panels.Count == 0 ? "no_usable_panels" :
        issues.Count > 0 ? "partial" : "complete", rows, issues };
`;

const sleeveOptions = String.raw`
int Millimetres(string key, int fallback, int minimum) {
    var token = Ctx.Args[key];
    if (token == null) return fallback;
    if (token.Type != JTokenType.Integer || (int)token < minimum || (int)token > 10000)
        throw new ArgumentException("Invalid millimetres: " + key);
    return (int)token;
}
var tolerance = Millimetres("tolerance_mm", 25, 0);
var search = Millimetres("search_mm", 500, 1);
var sleevePrefix = Field("sleeve_prefix", "S-");
var pipePrefix = Field("riser_prefix", "P-");
if (sleevePrefix.StartsWith(pipePrefix, StringComparison.OrdinalIgnoreCase)
    || pipePrefix.StartsWith(sleevePrefix, StringComparison.OrdinalIgnoreCase))
    throw new ArgumentException("Use non-overlapping sleeve and riser prefixes.");
var draw = Ctx.Args["draw_on_review_copy"]?.Type == JTokenType.Boolean && (bool)Ctx.Args["draw_on_review_copy"];
int? reviewFloor = Ctx.Args["review_floor"]?.Type == JTokenType.Integer ? (int)Ctx.Args["review_floor"] : null;

`;
const sleeveItem = String.raw`// A single selection supplies project coordinates in metres. Explicit frame labels
// must agree. Bounds give plan centres for the selected vertical objects only.
record Item(string Id, string Mark, bool Sleeve, int Floor, string Frame,
    double X, double Y, double Z0, double Z1, double Radius);
`;
function sleeveReview(byNumber: boolean) {
  const requireNumber = byNumber ? String.raw`
    if (mark == null || mark.Length <= 2 || !(mark.StartsWith("S-", StringComparison.Ordinal)
        || mark.StartsWith("P-", StringComparison.Ordinal)) || !mark.Skip(2).All(c => c >= '0' && c <= '9')) {
        Skip(id, "Use S- or P- followed by a number"); incomplete = true; continue;
    }` : "";
  const matchNumber = byNumber ? "        if (s.Mark.Substring(2) != p.Mark.Substring(2)) continue;\n" : "";
  const checkFloor = byNumber ? "" : "!reviewFloor.HasValue || ";
  return String.raw`var items = new List<Item>();
bool incomplete = false;
foreach (var (id, row) in Read(ids)) {
    if (row == null) { Skip(id, "Missing or ambiguous details"); incomplete = true; continue; }
    string type = Text(row["type"]), mark = Mark(row);
    bool sleeve = mark?.StartsWith(sleevePrefix, StringComparison.OrdinalIgnoreCase) == true;
    bool pipe = mark?.StartsWith(pipePrefix, StringComparison.OrdinalIgnoreCase) == true;
    if (type != "Opening" && type != "Object") { Skip(id, "Not an opening or a mapped object"); continue; }
    if ((type == "Opening" && pipe) || (type == "Object" && !sleeve && !pipe)) {
        Skip(id, "Missing or conflicting sleeve or riser mark"); incomplete = true; continue;
    }
    if (Story(row) is not int floor) { Skip(id, "Missing story"); incomplete = true; continue; }${requireNumber}
    var frame = row["coordinateFrame"] ?? Property(row, "coordinateFrame");
    if (frame != null && Text(frame) == null) { Skip(id, "Invalid coordinate frame"); incomplete = true; continue; }
    var b = row["bounds3D"] as JsonObject;
    double x0 = Number(b?["xMin"]), y0 = Number(b?["yMin"]), z0 = Number(b?["zMin"]);
    double x1 = Number(b?["xMax"]), y1 = Number(b?["yMax"]), z1 = Number(b?["zMax"]);
    if (!(x0 < x1 && y0 < y1 && z0 < z1) || !Double.IsFinite(x0+x1+y0+y1+z0+z1)) {
        Skip(id, "Missing or invalid 3D bounds"); incomplete = true; continue;
    }
    items.Add(new Item(id, mark ?? "", type == "Opening" || sleeve, floor, Text(frame),
        (x0+x1)/2, (y0+y1)/2, z0, z1, Math.Sqrt(Math.Pow(x1-x0,2)+Math.Pow(y1-y0,2))/2));
}
double Offset(Item a, Item b) =>
    Math.Round(Math.Sqrt(Math.Pow(a.X-b.X,2)+Math.Pow(a.Y-b.Y,2))*1000, 6);
var openings = items.Where(i => i.Sleeve).ToArray();
var risers = items.Where(i => !i.Sleeve).ToArray();
var candidates = items.ToDictionary(i => i, i => new List<Item>());
foreach (var s in openings) {
    Ctx.Cancel.ThrowIfCancellationRequested();
    foreach (var p in risers) {
        if (s.Floor != p.Floor || s.Frame != p.Frame || s.Z1 <= p.Z0 || p.Z1 <= s.Z0 || Offset(s,p) > search) continue;
${matchNumber}        candidates[s].Add(p);
        candidates[p].Add(s);
    }
}
// Accept only isolated edges in both directions, never the closest of several.
var pairs = new List<(Item s, Item p, double offset)>();
foreach (var item in items) {
    var matches = candidates[item];
    if (matches.Count == 0) Skip(item.Id, "No counterpart in range on this story, elevation and coordinate frame");
    else if (matches.Count != 1 || candidates[matches[0]].Count != 1) Skip(item.Id, "Ambiguous counterparts");
    else if (item.Sleeve) pairs.Add((item, matches[0], Offset(item, matches[0])));
}

Pt[] Cloud(Item s, Item p, double offset) {
    var points = new Pt[85];
    double radius = offset / 2000 + Math.Max(s.Radius, p.Radius) + 0.1;
    for (int k = 0; k < points.Length - 1; k++) {
        double angle = k * 2 * Math.PI / 84;
        double r = radius + 0.04 * Math.Sin((k % 7) * Math.PI / 7);
        points[k] = new Pt(Math.Round((s.X+p.X)/2 + r*Math.Cos(angle), 6),
            Math.Round((s.Y+p.Y)/2 + r*Math.Sin(angle), 6));
    }
    points[^1] = points[0];
    return points;
}
var flagged = pairs.Where(pair => pair.offset > tolerance).ToArray();
var cloudIds = new Dictionary<string, string>();
int created = 0;
if (draw && flagged.Length > 0) {
    if (incomplete) throw new InvalidOperationException("Resolve incomplete selection data before drawing.");
    if (${checkFloor}flagged.Any(pair => pair.s.Floor != reviewFloor))
        throw new InvalidOperationException("Confirm the active review copy story and select offsets on that story only.");
    // Do not duplicate an identical existing cloud on the confirmed story.
    var existing = new List<(string id, Pt[] points)>();
    foreach (var (id, row) in Read(Ctx.Ac.GetElements("PolyLine").ToArray(), false)) {
        if (row == null || Text(row["type"]) is not ("PolyLine" or "Polyline") || Story(row) == null)
            throw new InvalidOperationException("Cannot check existing polylines.");
        if (Story(row) != reviewFloor) continue;
        if ((row["details"] as JsonObject)?["coordinates"] is not JsonArray coords)
            throw new InvalidOperationException("Missing polyline coordinates.");
        if (coords.Count == 85) existing.Add((id, coords.OfType<JsonObject>()
            .Select(pt => new Pt(Number(pt["x"]), Number(pt["y"]))).ToArray()));
    }
    var pending = new List<IReadOnlyList<Pt>>();
    var keys = new List<string>();
    foreach (var (s, p, offset) in flagged) {
        Ctx.Cancel.ThrowIfCancellationRequested();
        var path = Cloud(s, p, offset);
        var prior = existing.FirstOrDefault(e => e.points.Length == path.Length && e.points.Zip(path)
            .All(t => Math.Abs(t.First.X - t.Second.X) < 0.000001 && Math.Abs(t.First.Y - t.Second.Y) < 0.000001));
        if (prior.id != null) cloudIds[s.Id] = prior.id;
        else { pending.Add(path); keys.Add(s.Id); }
    }
    Ctx.Cancel.ThrowIfCancellationRequested();
    if (pending.Count > 0) {
        var added = Ctx.Ac.CreatePolylines(pending);
        if (added.Count != pending.Count) throw new InvalidOperationException("Check review copy for partial cloud creation.");
        for (int i = 0; i < added.Count; i++) cloudIds[keys[i]] = added[i].Guid;
        created = added.Count;
    }
}
var rows = pairs.Select(pair => new {
    sleeve_id = pair.s.Id, riser_id = pair.p.Id, sleeve_mark = pair.s.Mark, riser_mark = pair.p.Mark,
    floor_index = pair.s.Floor, sleeve_x_mm = pair.s.X*1000, sleeve_y_mm = pair.s.Y*1000,
    riser_x_mm = pair.p.X*1000, riser_y_mm = pair.p.Y*1000,
    offset_mm = pair.offset, flagged = pair.offset > tolerance,
    preview_cloud_mm = !draw && pair.offset > tolerance ? Cloud(pair.s, pair.p, pair.offset)
        .Select(pt => new[] { Math.Round(pt.X*1000, 3), Math.Round(pt.Y*1000, 3) }).ToArray() : Array.Empty<double[]>(),
    cloud_id = cloudIds.TryGetValue(pair.s.Id, out var guid) ? guid : ""
}).ToArray();
return new { selected = ids.Length, sleeves = openings.Length, risers = risers.Length, skipped = issues.Count,
    status = ids.Length == 0 ? "empty_selection" : items.Count == 0 ? "no_usable_elements" :
        openings.Length == 0 ? "missing_sleeves" : risers.Length == 0 ? "missing_risers" :
        issues.Count > 0 ? "partial" : "complete",
    tolerance_mm = tolerance, search_mm = search, matched = rows.Length, flagged = flagged.Length,
    preview = !draw, created, rows, issues };
`;
}

const sleeves = sleeveOptions + sleeveItem + sleeveReview(false);

// Match by the exact numeric mark suffix in addition to the usual spatial
// constraints. A request to write is inert without the user's explicit opt-in.
export const RISER_PIECE = imports + sleeveItem + String.raw`
object Leaf_RiserReview(int toleranceMm, int reviewFloor, bool draw) {
    if (toleranceMm < 0 || toleranceMm > 10000) throw new ArgumentOutOfRangeException("toleranceMm");
    int tolerance = toleranceMm, search = 500;
    string sleevePrefix = "S-", pipePrefix = "P-";
    draw = draw && Ctx.Args["review_copy"]?.Type == JTokenType.Boolean && (bool)Ctx.Args["review_copy"];
${scalars + story + property + reader + issues}
    string Mark(JsonObject row) => Text(row["mark"]);
${sleeveReview(true)}
}
`;

const clashes = String.raw`
if (Ctx.Args["offset"] != null && Ctx.Args["offset"].Type != JTokenType.Integer)
    throw new ArgumentException("Use a whole pair offset.");
int offset = Ctx.Args.Value<int?>("offset") ?? 0;
if (offset < 0 || offset > 1999000) throw new ArgumentOutOfRangeException("offset");
var boxes = new List<(string id, double x, double y, double z, double right, double back, double top)>();
foreach (var (id, row) in Read(ids)) {
    var b = row?["bounds3D"] as JsonObject;
    double x = Number(b?["xMin"]), y = Number(b?["yMin"]), z = Number(b?["zMin"]);
    double right = Number(b?["xMax"]), back = Number(b?["yMax"]), top = Number(b?["zMax"]);
    if (!(x < right && y < back && z < top)) {
        if (issues.Count < 20) Skip(id, "Missing, invalid or flat bounds");
        continue;
    }
    boxes.Add((id, x, y, z, right, back, top));
}
var ordered = boxes.OrderBy(b => b.x).ThenBy(b => b.id, StringComparer.OrdinalIgnoreCase).ToArray();
var pairs = new List<object>();
int total = 0;
for (int i = 0; i < ordered.Length; i++) {
    Ctx.Cancel.ThrowIfCancellationRequested();
    var a = ordered[i];
    for (int j = i + 1; j < ordered.Length; j++) {
        var b = ordered[j];
        if (b.x >= a.right) break;
        if (a.y >= b.back || b.y >= a.back || a.z >= b.top || b.z >= a.top) continue;
        if (total >= offset && pairs.Count < 100) pairs.Add(new { first_id = a.id, second_id = b.id });
        total++;
    }
}
int skipped = ids.Length - boxes.Count;
string status = boxes.Count < 2 ? "Need two valid boxes" : skipped > 0 ? "Partial bounds check" : "Bounds check complete";
return new { selected = ids.Length, skipped, status, issues, inspected = boxes.Count, total, offset,
    more = offset + pairs.Count < total, pairs };
`;

const text = { type: "string" };
const number = { type: "number" };
const integer = { type: "integer" };
const boolean = { type: "boolean" };
const record = (properties: Record<string, unknown>) =>
  ({ type: "object", properties, required: Object.keys(properties), additionalProperties: false });
const list = (items: Record<string, unknown>) => ({ type: "array", items });
const commonResult = { selected: integer, skipped: integer, status: text, issues: list(record({ id: text, reason: text })) };
const field = (value: string) => ({ type: "string", minLength: 1, maxLength: 128, default: value });

export function constructionProposal(description: string, name?: string) {
  const prompt = description.trim().replace(/\s+/g, " ").toLowerCase();
  if (prompt === CLASH_REQUEST.toLowerCase()) return {
    name: name ?? "selection-clashes", version: "1.0.0",
    description: "Read selected 3D bounds. Touching is excluded. Verify possible clashes in Archicad. Shows up to 20 skipped IDs and 100 candidate pairs. Increase offset by 100 for the next page with the same selection.",
    params: { type: "object", additionalProperties: false, properties: {
      offset: { ...integer, minimum: 0, maximum: 1999000, default: 0 },
    } },
    returns: record({ ...commonResult, inspected: integer, total: integer, offset: integer, more: boolean,
      pairs: list(record({ first_id: text, second_id: text })) }),
    capabilities: ["drawing.read"], hosts: { archicad_min: 28 }, timeout_ms: 30000,
    idempotent: true, lib: {}, main_csx: selection + clashes,
  };
  const panels = prompt === GLASS_REQUEST.toLowerCase();
  if (!panels && prompt !== SLEEVE_REQUEST.toLowerCase()) return undefined;
  const fields = panels ? {
    width_property: field("width"), height_property: field("height"),
    dimension_unit: { type: "string", enum: ["m", "mm"], default: "m" },
  } : {
    sleeve_prefix: field("S-"), riser_prefix: field("P-"),
    tolerance_mm: { ...integer, minimum: 0, maximum: 10000, default: 25 },
    search_mm: { ...integer, minimum: 1, maximum: 10000, default: 500 },
    draw_on_review_copy: { ...boolean, default: false, description: "Enable only on a separate review copy with the correct story active." },
    review_floor: { ...integer, description: "Confirm the active story index before drawing." },
  };
  return {
    name: name ?? (panels ? "glass-by-mark" : "sleeve-review"), version: "1.0.0",
    description: panels
      ? "Select curtain walls or glass panels. Choose the mark and numeric face width and height fields. Group by mark and actual dimensions. Include source IDs and list skipped elements. Read only."
      : "Select openings and marked vertical objects in one project. Compare 3D bounds centres on the same story with overlapping elevations. Preview unique pairs within the search radius. Draw closed clouds only on a separate review copy after confirming the active story.",
    params: { type: "object", additionalProperties: false, properties: { mark_property: field("mark"), ...fields } },
    returns: panels ? record({ ...commonResult, reported: integer, rows: list(record({
      mark: text, width_mm: number, height_mm: number, quantity: integer, panel_ids: list(text),
    })) }) : record({ ...commonResult, sleeves: integer, risers: integer, tolerance_mm: integer, search_mm: integer,
      matched: integer, flagged: integer, preview: boolean, created: integer, rows: list(record({
        sleeve_id: text, riser_id: text, sleeve_mark: text, riser_mark: text, floor_index: integer,
        sleeve_x_mm: number, sleeve_y_mm: number, riser_x_mm: number, riser_y_mm: number,
        offset_mm: number, flagged: boolean, cloud_id: text, preview_cloud_mm: list(list(number)),
      })) }),
    capabilities: panels ? ["drawing.read"] : ["drawing.read", "drawing.write"],
    hosts: { archicad_min: 28 }, timeout_ms: 30000, idempotent: panels, lib: {},
    main_csx: selection + (panels ? glass : sleeves),
  };
}

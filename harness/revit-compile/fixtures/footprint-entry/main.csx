var picked = Ctx.Leaf.Select.Picked("lwpolyline");
if (picked.Count != 1) throw new Exception("Select one closed footprint.");
var props = Ctx.Leaf.Entity.Props(picked[0]).Props;
if (!(bool)props["closed"]) throw new Exception("Close the footprint first.");
var ring = ((List<LeafPoint>)props["points"]).Select(p => new Pt(p.X, p.Y)).ToList();
if (ring.Count > 1 && ring.First() == ring.Last()) ring.RemoveAt(ring.Count - 1);
if (ring.Distinct().Count() != ring.Count || ring.Count < 3 || ring.Count > 128) throw new Exception("Invalid footprint.");
var edges = ring.Select((p, i) => (p, ring[(i + 1) % ring.Count])).ToList();
if (edges.Any(e => double.Hypot(e.Item2.X - e.Item1.X, e.Item2.Y - e.Item1.Y) < 2))
    throw new Exception("Each footprint edge must be at least 2 metres long.");
double Cross(Pt a, Pt b, Pt c) => (b.X - a.X) * (c.Y - a.Y) - (b.Y - a.Y) * (c.X - a.X);
for (int i = 0; i < edges.Count; i++) {
    var (a, b) = edges[i];
    for (int j = i + 2; j < edges.Count; j++) {
        if (i == 0 && j == edges.Count - 1) continue;
        var (c, d) = edges[j];
        if (Math.Max(a.X, b.X) < Math.Min(c.X, d.X) || Math.Max(c.X, d.X) < Math.Min(a.X, b.X) ||
            Math.Max(a.Y, b.Y) < Math.Min(c.Y, d.Y) || Math.Max(c.Y, d.Y) < Math.Min(a.Y, b.Y)) continue;
        if (Cross(a, b, c) * Cross(a, b, d) <= 0 && Cross(c, d, a) * Cross(c, d, b) <= 0)
            throw new Exception("The footprint crosses or touches itself.");
    }
}
if (Math.Abs(edges.Sum(e => Cross(ring[0], e.Item1, e.Item2))) < 0.02)
    throw new Exception("The footprint has no usable area.");
var heights = new[] { Ctx.Args.Value<double?>("lowerHeight") ?? 3.2, Ctx.Args.Value<double?>("upperHeight") ?? 3.0 };
if (heights.Any(h => !double.IsFinite(h) || h < 2.4 || h > 100)) throw new Exception("Enter storey heights from 2.4 to 100 metres.");
var ranked = edges.Select((e, i) => new {
    index = i,
    y = Math.Round((e.Item1.Y + e.Item2.Y) * 500000, MidpointRounding.AwayFromZero),
    x = Math.Round((e.Item1.X + e.Item2.X) * 500000, MidpointRounding.AwayFromZero)
}).OrderBy(e => e.y).ThenBy(e => e.x).ToArray();
if (ranked[0].y == ranked[1].y && ranked[0].x == ranked[1].x) throw new Exception("Ambiguous entry wall.");
var entry = ranked[0].index;
var ids = new List<ElementId>();
double level = 0;
foreach (double h in heights) {
    Ctx.Cancel.ThrowIfCancellationRequested();
    ids.AddRange(Ctx.Rv.CreateFloors(new IReadOnlyList<Pt>[] { ring }, level, 0.2));
    var walls = Ctx.Rv.CreateWalls(edges, h, 0.2, level);
    ids.AddRange(walls);
    if (level == 0) ids.AddRange(Ctx.Rv.CreateDoors(new[] { walls[entry] }, 0.9, 2.1));
    ids.AddRange(Ctx.Rv.CreateWindows(walls.Where((_, i) => level != 0 || i != entry), 1.2, 1.2, 0.9));
    level += h;
}
ids.AddRange(Ctx.Rv.CreateFlatRoofs(new IReadOnlyList<Pt>[] { ring }, level, 0.2));
return new { footprint = picked[0], elements = ids.Select(id => id.UniqueId).ToArray(), height = level };

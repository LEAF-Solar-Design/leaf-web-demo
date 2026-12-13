var picked = Ctx.Leaf.Select.Picked("lwpolyline");
if (picked.Count != 1) throw new Exception("Select one closed footprint.");
var props = Ctx.Leaf.Entity.Props(picked[0]).Props;
if (!(bool)props["closed"]) throw new Exception("Close the footprint first.");
var ring = ((List<LeafPoint>)props["points"]).Select(p => new Pt(p.X, p.Y)).ToList();
if (ring.Count > 1 && ring.First() == ring.Last()) ring.RemoveAt(ring.Count - 1);
if (ring.Distinct().Count() != ring.Count || ring.Count < 3) throw new Exception("Invalid footprint.");
var edges = ring.Select((p, i) => (p, ring[(i + 1) % ring.Count])).ToList();
var heights = new[] { Ctx.Args.Value<double?>("lowerHeight") ?? 3.2, Ctx.Args.Value<double?>("upperHeight") ?? 3.0 };
if (heights.Any(h => !double.IsFinite(h) || h <= 0)) throw new Exception("Enter positive storey heights.");
var ids = new List<ElementId>();
double level = 0;
foreach (double h in heights) {
    Ctx.Cancel.ThrowIfCancellationRequested();
    ids.AddRange(Ctx.Rv.CreateFloors(new IReadOnlyList<Pt>[] { ring }, level, 0.2));
    ids.AddRange(Ctx.Rv.CreateWalls(edges, h, 0.2, level));
    level += h;
}
return new { footprint = picked[0], elements = ids.Select(id => id.UniqueId).ToArray(), height = level };

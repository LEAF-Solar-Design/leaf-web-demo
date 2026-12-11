// Pieces demo: every call goes through Ctx.Leaf (plain LeafPoint records, string ids, metres).
int rows = Ctx.Args.Value<int?>("rows") ?? 3, cols = Ctx.Args.Value<int?>("cols") ?? 4;
double size = Ctx.Args.Value<double?>("size") ?? 1.0, gap = Ctx.Args.Value<double?>("gap") ?? 0.2;
var leaf = Ctx.Leaf;

var layer = leaf.Layer.Ensure("LEAF-PANELS");
var origins = leaf.Geom.Grid(new LeafPoint(0, 0), rows, cols, size + gap, size + gap);
var outlines = origins.Select(o => (IReadOnlyList<LeafPoint>)new[]
{
    o, new LeafPoint(o.X + size, o.Y), new LeafPoint(o.X + size, o.Y + size), new LeafPoint(o.X, o.Y + size),
}).ToList();
Ctx.Cancel.ThrowIfCancellationRequested();
var slabs = leaf.Draw.Regions(outlines, "slab", thickness: 0.05, level: 0, layer: layer.Name);

double width = cols * (size + gap) - gap, depth = rows * (size + gap) - gap;
var extent = new LeafPolyline(new[] { new LeafPoint(0, 0), new LeafPoint(width, 0), new LeafPoint(width, depth), new LeafPoint(0, depth) }, true);
var border = leaf.Geom.Offset(extent, gap).Single();
leaf.Draw.LwPolyline(border.Points, closed: true, layer: layer.Name);
var center = leaf.Geom.Center(outlines.SelectMany(o => o));
leaf.Draw.Circle(center, Math.Min(width, depth) / 4, layer: layer.Name);

var first = leaf.Entity.Props(slabs[0]);
double panelArea = outlines.Sum(o => leaf.Geom.Area(o));
Ctx.Log("panels " + slabs.Count + " on " + layer.Name + ", area " + panelArea);
return new
{
    slabs = leaf.Select.ByKind("slab").Count,
    polylines = leaf.Select.ByKind("lwpolyline").Count,
    circles = leaf.Select.ByKind("circle").Count,
    layer_created = layer.Created,
    first_kind = first.Kind,
    panel_area = Math.Round(panelArea, 6),
    border_area = Math.Round(leaf.Geom.Area(border), 6),
};

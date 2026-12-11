var leaf = Ctx.Leaf;
if (Ctx.Args.Value<bool?>("probe_unsupported") == true) leaf.Layer.Ensure("MARKS");

int cols = Ctx.Args.Value<int?>("cols") ?? 3;
var grid = leaf.Geom.Grid(new LeafPoint(0, 0), 2, cols, 3, 2);
IReadOnlyList<LeafPoint> Rectangle(double x, double y, double w, double h) =>
    new LeafPoint[] { new(x, y), new(x + w, y), new(x + w, y + h), new(x, y + h) };

var outlines = grid.Select(p => Rectangle(p.X, p.Y, 2, 1)).ToList();
int floors = leaf.Revit.Floor.CreateMany(outlines, 0.2).Count;
leaf.Draw.LwPolyline(Rectangle(-0.5, -0.5, cols * 3, 4), closed: true);
leaf.Draw.Line(new LeafPoint(0, 4), new LeafPoint(2, 4));
leaf.Draw.Circle(new LeafPoint(1, 0.5), 0.4);
leaf.Draw.Arc(new LeafPoint(1, 2.5), 0.4, 0, 90);
var region = leaf.Draw.Region(Rectangle(0, 5, 2, 1));
if (region.FillIds.Count != 0) throw new Exception("Unexpected fill");

var temp = leaf.Draw.Line(new LeafPoint(0, 0), new LeafPoint(1, 0));
var moved = leaf.Entity.Move(new[] { temp }, 1, 2, 3);
var points = (IReadOnlyList<LeafPoint>)leaf.Entity.Props(temp).Props["points"];
if (moved.Single() != temp || !points.SequenceEqual(new[] { new LeafPoint(1, 2, 3), new LeafPoint(2, 2, 3) }))
    throw new Exception("Move mismatch");
int deleted = leaf.Entity.Delete(new[] { temp });
double area = leaf.Geom.Area(outlines[0]);
var offset = leaf.Geom.Offset(new LeafPolyline(outlines[0], true), 0.5);
if (area != 2 || leaf.Geom.Center(outlines[0]) != new LeafPoint(1, 0.5) || leaf.Geom.Area(offset.Single()) != 6)
    throw new Exception("Geometry mismatch");

int lines = leaf.Select.ByKind("line").Count;
int polylines = leaf.Select.ByKind("lwpolyline").Count;
int circles = leaf.Select.ByKind("circle").Count;
int arcs = leaf.Select.ByKind("arc").Count;
if (floors != 2 * cols || lines != 1 || polylines != 2 || circles != 1 || arcs != 1 || deleted != 1)
    throw new Exception("Unexpected element counts");
if (leaf.Select.Picked().Count != 0) throw new Exception("Expected empty emulator selection");
return new { floors, lines, polylines, circles, arcs, area, deleted };

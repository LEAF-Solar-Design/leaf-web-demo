#load "lib/leaf-std.csx"

using System.Collections.Generic;
using Autodesk.AutoCAD.DatabaseServices;
using Autodesk.AutoCAD.Geometry;
using Newtonsoft.Json.Linq;

// Build smoke for lib/leaf-std.csx: calls every piece once so both compile checks cover them.
int rows = Leaf_Int("rows", 2), cols = Leaf_Int("cols", 3);
double w = Leaf_Num("width", 20), h = Leaf_Num("height", 10);
string label = Leaf_Str("label", "CELL");
string handle = Leaf_Str("handle", "");
Point2d origin = Ctx.Args["origin"] is JArray ? Leaf_PointArg("origin") : new Point2d(0, 0);

int placed = Leaf_Write((tr, ms) =>
{
    Leaf_EnsureLayer(tr, "LEAF-STD-DEMO", 3);
    int n = 0;
    foreach (var p in Leaf_Grid(origin.X, origin.Y, rows, cols, w * 1.5, h * 1.5))
    {
        Ctx.Cancel.ThrowIfCancellationRequested();
        Leaf_Add(tr, ms, Leaf_Rect(p.X, p.Y, w, h), "LEAF-STD-DEMO");
        Leaf_Add(tr, ms, Leaf_Fill(new Point3d(p.X, p.Y, 0), new Point3d(p.X + w, p.Y, 0),
            new Point3d(p.X + w, p.Y + h, 0), new Point3d(p.X, p.Y + h, 0)), "LEAF-STD-DEMO", 2);
        Leaf_Add(tr, ms, Leaf_Text(label + " " + (n + 1), p.X + 1, p.Y + 1, h / 4), "LEAF-STD-DEMO", 7);
        n++;
    }
    var tri = new List<Point2d> { new Point2d(origin.X, origin.Y - h), new Point2d(origin.X + w, origin.Y - h),
        new Point2d(origin.X, origin.Y - 2 * h) };
    Leaf_Add(tr, ms, Leaf_Poly(tri, true), "LEAF-STD-DEMO");
    Leaf_Add(tr, ms, Leaf_Circle(origin.X - w, origin.Y, h / 2), "LEAF-STD-DEMO", 1);
    Leaf_Add(tr, ms, Leaf_Line(origin.X - w, origin.Y - h, origin.X - w, origin.Y + h), "LEAF-STD-DEMO");
    Leaf_Add(tr, ms, Leaf_MText("TOTAL " + n, origin.X, origin.Y - 3 * h, h / 2, w * 4), "LEAF-STD-DEMO");
    var picked = Leaf_ByHandle(tr, ms, handle);
    if (picked != null)
    {
        Point2d c = Leaf_Center(picked);
        Leaf_Add(tr, ms, Leaf_Circle(c.X, c.Y, h / 4), "LEAF-STD-DEMO", 1);
    }
    return n;
});

var areas = Leaf_Read((tr, ms) =>
{
    var found = new List<double>();
    foreach (var pl in Leaf_Each<Polyline>(tr, ms, "LEAF-STD-DEMO"))
    {
        Ctx.Cancel.ThrowIfCancellationRequested();
        if (pl.Closed) found.Add(Leaf_Area(pl));
    }
    return found;
});

Ctx.Log.Info("leaf-std-demo: placed " + placed + " cells");
return new { placed, areas };

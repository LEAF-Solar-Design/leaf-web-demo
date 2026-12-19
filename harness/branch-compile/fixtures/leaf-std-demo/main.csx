#load "lib/leaf-std.csx"

using System.Collections.Generic;
using Autodesk.AutoCAD.DatabaseServices;
using Autodesk.AutoCAD.Geometry;
using Newtonsoft.Json.Linq;

// Build smoke for lib/leaf-std.csx: calls every piece once so both compile checks cover them.
// All logic lives in Run(): the compile check loads the script, so no AutoCAD struct
// (Point2d, Point3d, ObjectId) may sit in a top-level variable, a field or a lambda capture.
object Run()
{
    int rows = Leaf_Int("rows", 2), cols = Leaf_Int("cols", 3);
    double w = Leaf_Num("width", 20), h = Leaf_Num("height", 10);
    string label = Leaf_Str("label", "CELL");
    string handle = Leaf_Str("handle", "");
    Point2d origin = Ctx.Args["origin"] is JArray ? Leaf_PointArg("origin") : new Point2d(0, 0);
    int placed = 0;
    var areas = new List<double>();
    var lAreas = new List<double>();
    double setbackArea = 0, lArea = 0;
    using (var tr = Leaf_Begin())
    {
        var ms = Leaf_ModelSpace(tr, true);
        Leaf_EnsureLayer(tr, "LEAF-STD-DEMO", 3);
        Leaf_EnsureLayer(tr, "LEAF-STD-DEMO-CLAMP", 256);
        foreach (var p in Leaf_Grid(origin.X, origin.Y, rows, cols, w * 1.5, h * 1.5))
        {
            Ctx.Cancel.ThrowIfCancellationRequested();
            Leaf_Add(tr, ms, Leaf_Rect(p.X, p.Y, w, h), "LEAF-STD-DEMO");
            Leaf_Add(tr, ms, Leaf_Fill(new Point3d(p.X, p.Y, 0), new Point3d(p.X + w, p.Y, 0),
                new Point3d(p.X + w, p.Y + h, 0), new Point3d(p.X, p.Y + h, 0)), "LEAF-STD-DEMO", 2);
            Leaf_Add(tr, ms, Leaf_Text(label + " " + (placed + 1), p.X + 1, p.Y + 1, h / 4), "LEAF-STD-DEMO", 7);
            Leaf_LabelCell(tr, ms, "D", placed + 1,
                p.X, p.Y, w, h, h / 5,
                "LEAF-STD-DEMO-LABELS");
            placed++;
        }
        var tri = new List<Point2d>();
        tri.Add(new Point2d(origin.X, origin.Y - h));
        tri.Add(new Point2d(origin.X + w, origin.Y - h));
        tri.Add(new Point2d(origin.X, origin.Y - 2 * h));
        Leaf_Add(tr, ms, Leaf_Poly(tri, true), "LEAF-STD-DEMO");
        Leaf_Add(tr, ms, Leaf_Circle(origin.X - w, origin.Y, h / 2), "LEAF-STD-DEMO", 1);
        Leaf_Add(tr, ms, Leaf_Line(origin.X - w, origin.Y - h, origin.X - w, origin.Y + h), "LEAF-STD-DEMO");
        Leaf_Add(tr, ms, Leaf_MText("TOTAL " + placed, origin.X, origin.Y - 3 * h, h / 2, w * 4), "LEAF-STD-DEMO");
        var picked = Leaf_ByHandle(tr, ms, handle);
        if (picked != null)
        {
            Point2d c = Leaf_Center(picked);
            Leaf_Add(tr, ms, Leaf_Circle(c.X, c.Y, h / 4), "LEAF-STD-DEMO", 1);
        }
        string labelId = Leaf_Label(
            tr, ms, "DEMO", origin.X, origin.Y - 4 * h,
            h / 4, "LEAF-STD-DEMO-LABELS", 15, w, center: true);

        var movedIds = Leaf_Move(
            tr, ms, new List<string> { labelId }, 1, 2);
        var ring = new List<double[]> {
            new double[] { 0, 0 },
            new double[] { 0, 40 },
            new double[] { 80, 40 },
            new double[] { 80, 0 }
        };
        var insetPoints = Leaf_Offset(ring, -3);

        Leaf_Add(tr, ms,
            Leaf_Rect(origin.X, origin.Y + 100, 80, 40),
            "LEAF-STD-DEMO-ROOF");

        // Six 10-wide modules and five gaps of 2 exactly fill 70 usable units.
        var spaced = Leaf_RectGrid(tr, ms, "LEAF-STD-DEMO-ROOF", 5, 10, 6, 100, 2);
        if (spaced.Count != 24) throw new System.InvalidOperationException("expected a 6 by 4 grid");
        var fit = Leaf_RectGrid(tr, ms, "LEAF-STD-DEMO-ROOF", 3, 10, 5, 100);
        if (fit.Count != 42) throw new System.InvalidOperationException("expected a 7 by 6 grid");
        setbackArea = Leaf_Setback(
            tr, ms, "LEAF-STD-DEMO-ROOF", 3,
            "LEAF-STD-DEMO-SETBACK");
        var lRoof = new List<Point2d> {
            new Point2d(0, 200), new Point2d(12, 200), new Point2d(12, 204),
            new Point2d(5, 204), new Point2d(5, 210), new Point2d(0, 210)
        };
        Leaf_Add(tr, ms, Leaf_Poly(lRoof, true), "LEAF-STD-DEMO-L-ROOF");
        lArea = Leaf_Setback(tr, ms, "LEAF-STD-DEMO-L-ROOF", 1, "LEAF-STD-DEMO-L-SETBACK", lAreas);
        tr.Commit();
    }
    using (var tr = Leaf_Begin())
    {
        var ms = Leaf_ModelSpace(tr, true);
        int moved = Leaf_MoveClosedByLayer(
            tr, ms, "LEAF-STD-DEMO", 1, -1);
        foreach (var pl in Leaf_Each<Polyline>(tr, ms, "LEAF-STD-DEMO"))
        {
            Ctx.Cancel.ThrowIfCancellationRequested();
            if (pl.Closed) areas.Add(Leaf_Area(pl));
        }

        // Exercise leaf-std v3 helpers (bounds, case-insensitive snapshots, O(1) transforms, copy, 2D spatial/strategy).
        var locked = Leaf_LockedLayers(tr);
        var unlocked = Leaf_UnlockedEntities(tr, ms, new List<string> { "TEMP-" });
        double dx0, dy0, dx1, dy1;
        bool hasBounds = Leaf_DrawingBounds(tr, ms, out dx0, out dy0, out dx1, out dy1, true, new List<string> { "TEMP-" });
        if (unlocked.Count > 0)
        {
            Extents3d ext;
            bool okExt = Leaf_TryBounds(unlocked[0], out ext);
            double bx0, by0, bx1, by1;
            bool okBox = Leaf_TryBox(unlocked[0], out bx0, out by0, out bx1, out by1);
            if (okExt && okBox)
            {
                Leaf_Translate(unlocked[0], 0.5, -0.5);
                Leaf_Place(unlocked[0], new Point2d((bx0 + bx1) * 0.5, (by0 + by1) * 0.5), 0.1, 1.0);
                var copied = Leaf_CopyEntity(unlocked[0], Matrix3d.Displacement(new Vector3d(10, 0, 0)), true, bx0);
                if (copied != null) Leaf_Add(tr, ms, copied, "LEAF-STD-DEMO-COPY", 4);
                var copyPlaced = Leaf_CopyPlace(
                    unlocked[0],
                    new Point2d((bx0 + bx1) * 0.5, (by0 + by1) * 0.5),
                    new Point2d((bx0 + bx1) * 0.5 + 25.0, (by0 + by1) * 0.5),
                    0.5, 0.75, true);
                if (copyPlaced != null) Leaf_Add(tr, ms, copyPlaced, "LEAF-STD-DEMO-COPY", 6);
            }
        }
        var samplePoly = new List<Point2d> {
            new Point2d(5000, 3000), new Point2d(5100, 3000),
            new Point2d(5100, 3080), new Point2d(5050, 3080),
            new Point2d(5050, 3040), new Point2d(5000, 3040)
        };
        bool ptIn = Leaf_PointInPoly(samplePoly, 5020, 3020);
        bool rectIn = Leaf_RectInPoly(samplePoly, 5005, 3005, 20, 20);
        var hull = Leaf_ConvexHull(samplePoly);
        var expanded = Leaf_OffsetConvex(hull, 5.0, 3.0);
        var clipped = Leaf_ClipHalfPlane(hull, new Point2d(5050, 3000), new Vector2d(1, 0));
        if (clipped.Count >= 3) Leaf_FillConvexPoly(tr, ms, clipped, "LEAF-STD-DEMO-FILL", 5);
        var sampled = Leaf_SamplePath(hull, true, 8);
        var alloc = Leaf_AllocateCounts(new List<double> { 1.0, 2.0, 3.0 }, 10);
        var shelves = Leaf_ShelfPack(new List<double[]> { new double[] { 20, 10 }, new double[] { 30, 15 } }, 2, 2.0, 5.0, 5.0);
        var drops = Leaf_DropGravity(new List<double[]> { new double[] { 5000, 3050, 5020, 3070 }, new double[] { 5005, 3100, 5025, 3120 } }, 3000.0, 2.0);
        var tour = Leaf_OrderNearest(hull, true, true);
        double triScale = Leaf_FitInTriangleScale(320.0, 240.0, 40.0);
        if (!hasBounds && locked.Count < 0 && !ptIn && !rectIn && expanded.Count < 0
            && sampled.Count < 0 && alloc.Count < 0 && shelves.Count < 0 && drops.Count < 0
            && tour.Count < 0 && triScale < 0)
            throw new System.InvalidOperationException("unreachable");
        tr.Commit();
    }
    Ctx.Log.Info("leaf-std-demo: placed " + placed + " cells");
    return new { placed, areas, setbackArea, lArea, lAreas };
}

return Run();

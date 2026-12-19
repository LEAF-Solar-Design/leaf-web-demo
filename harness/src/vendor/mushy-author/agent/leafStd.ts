import { types } from "node:util";

/**
 * leaf-std: the vetted Branch (AutoCAD) pieces library. Every Branch package carries it as
 * lib/leaf-std.csx, so an authoring model composes tested pieces instead of writing raw
 * AutoCAD .NET each time. Every piece uses only api-allowlist.json APIs and compiles for
 * AutoCAD 2025 (.NET 8) and AutoCAD 2023 (.NET Framework 4.8): no records, ranges or newer BCL.
 * The C# text below must never contain a template placeholder opener or a backslash escape.
 */
export const LEAF_STD_PATH = "lib/leaf-std.csx";

export const LEAF_STD_CSX = `// leaf-std v3: vetted Leaf pieces for Branch tools. Studio overwrites this file on every
// submission, so edits here are discarded. Never redefine a Leaf_ name in main.csx.
// The compile check loads the script, and AutoCAD assemblies exist there only as reference
// metadata, so an AutoCAD struct (Point2d, Point3d, Vector3d, ObjectId, Extents3d, Matrix3d)
// held in a top-level variable, a field or a lambda capture, or an AutoCAD type in a generic
// constraint, fails the check. Pieces that return such structs are for locals inside your own
// methods. This file holds no state, no lambdas and no AutoCAD generic constraints.
using System.Collections.Generic;
using Autodesk.AutoCAD.Colors;
using Autodesk.AutoCAD.DatabaseServices;
using Autodesk.AutoCAD.Geometry;
using Newtonsoft.Json.Linq;

// Starts one transaction on the drawing. Use it inside a method, never at top level:
//   using (var tr = Leaf_Begin()) { var ms = Leaf_ModelSpace(tr, true); ...; tr.Commit(); }
Transaction Leaf_Begin()
{
    return Ctx.Db.TransactionManager.StartTransaction();
}

// Model space opened through tr: ForWrite when write is true, otherwise ForRead.
BlockTableRecord Leaf_ModelSpace(Transaction tr, bool write)
{
    var bt = (BlockTable)tr.GetObject(Ctx.Db.BlockTableId, OpenMode.ForRead);
    return (BlockTableRecord)tr.GetObject(bt[BlockTableRecord.ModelSpace], write ? OpenMode.ForWrite : OpenMode.ForRead);
}

// Creates the layer with ACI color aci (1..255, clamped to 7 if out of range) when it is missing; an existing layer is left as is.
void Leaf_EnsureLayer(Transaction tr, string name, int aci = 7)
{
    if (string.IsNullOrEmpty(name)) throw new ArgumentException("layer name is required");
    if (aci < 1 || aci > 255) aci = 7;
    var layers = (LayerTable)tr.GetObject(Ctx.Db.LayerTableId, OpenMode.ForRead);
    if (layers.Has(name)) return;
    layers = (LayerTable)tr.GetObject(Ctx.Db.LayerTableId, OpenMode.ForWrite);
    var rec = new LayerTableRecord();
    rec.Name = name;
    rec.Color = Color.FromColorIndex(ColorMethod.ByAci, (short)aci);
    layers.Add(rec);
    tr.AddNewlyCreatedDBObject(rec, true);
}

// Adds a new entity to model space on layer (created if missing), ACI color when aci > 0.
// Preserves caller-set DBText.Height, MText.TextHeight/Width, and Polyline segment widths
// across SetDatabaseDefaults on drawings with fixed TextStyle.TextSize > 0 or PLINEWID > 0.
ObjectId Leaf_Add(Transaction tr, BlockTableRecord ms, Entity e, string layer, int aci = 0)
{
    if (e == null) throw new ArgumentNullException("e");
    var dbt = e as DBText;
    double savedTextH = dbt != null ? dbt.Height : 0;
    var mt = e as MText;
    double savedMTextH = mt != null ? mt.TextHeight : 0;
    double savedMTextW = mt != null ? mt.Width : 0;
    var pl = e as Polyline;
    double[] savedSw = null;
    double[] savedEw = null;
    if (pl != null && pl.NumberOfVertices > 0)
    {
        int vc = pl.NumberOfVertices;
        savedSw = new double[vc];
        savedEw = new double[vc];
        for (int i = 0; i < vc; i++)
        {
            savedSw[i] = pl.GetStartWidthAt(i);
            savedEw[i] = pl.GetEndWidthAt(i);
        }
    }
    e.SetDatabaseDefaults(Ctx.Db);
    if (dbt != null && Leaf_Finite(savedTextH) && savedTextH > 0) dbt.Height = savedTextH;
    if (mt != null)
    {
        if (Leaf_Finite(savedMTextH) && savedMTextH > 0) mt.TextHeight = savedMTextH;
        if (Leaf_Finite(savedMTextW) && savedMTextW > 0) mt.Width = savedMTextW;
    }
    if (pl != null && savedSw != null)
    {
        for (int i = 0; i < savedSw.Length; i++)
        {
            pl.SetStartWidthAt(i, savedSw[i]);
            pl.SetEndWidthAt(i, savedEw[i]);
        }
    }
    if (!string.IsNullOrEmpty(layer))
    {
        Leaf_EnsureLayer(tr, layer);
        e.Layer = layer;
    }
    if (aci > 0)
    {
        if (aci > 256) aci = 7;
        e.Color = Color.FromColorIndex(ColorMethod.ByAci, (short)aci);
    }
    ObjectId id = ms.AppendEntity(e);
    tr.AddNewlyCreatedDBObject(e, true);
    return id;
}

// Lightweight polyline through pts; closed joins the last point to the first.
Polyline Leaf_Poly(IList<Point2d> pts, bool closed)
{
    var pl = new Polyline();
    for (int i = 0; i < pts.Count; i++) pl.AddVertexAt(i, pts[i], 0, 0, 0);
    pl.Closed = closed;
    return pl;
}

// Closed rectangle with lower-left corner (x, y), width w and height h.
Polyline Leaf_Rect(double x, double y, double w, double h)
{
    var pts = new List<Point2d>();
    pts.Add(new Point2d(x, y));
    pts.Add(new Point2d(x + w, y));
    pts.Add(new Point2d(x + w, y + h));
    pts.Add(new Point2d(x, y + h));
    return Leaf_Poly(pts, true);
}

// Circle centered at (x, y) with radius r.
Circle Leaf_Circle(double x, double y, double r)
{
    return new Circle(new Point3d(x, y, 0), Vector3d.ZAxis, r);
}

// Straight line from (x1, y1) to (x2, y2).
Line Leaf_Line(double x1, double y1, double x2, double y2)
{
    return new Line(new Point3d(x1, y1, 0), new Point3d(x2, y2, 0));
}

// Single-line text with its insertion point at (x, y) and height h.
DBText Leaf_Text(string s, double x, double y, double h)
{
    var t = new DBText();
    t.Position = new Point3d(x, y, 0);
    t.Height = h;
    t.TextString = s ?? "";
    return t;
}

// Multiline text with its top-left corner at (x, y), height h; width > 0 wraps lines.
MText Leaf_MText(string s, double x, double y, double h, double width = 0)
{
    var t = new MText();
    t.Location = new Point3d(x, y, 0);
    t.TextHeight = h;
    if (width > 0) t.Width = width;
    t.Contents = s ?? "";
    return t;
}

string Leaf_Label(Transaction tr, BlockTableRecord ms, string text, double x, double y, double height, string layer = null, double rotation = 0, double width = 0, int color = 256, double z = 0, bool center = false)
{
    Ctx.Cancel.ThrowIfCancellationRequested();
    if (string.IsNullOrEmpty(text) || text.Length > 2000)
        throw new ArgumentException("label text must contain 1 to 2000 characters");
    if (layer != null && (layer.Length == 0 || layer.Length > 255))
        throw new ArgumentException("layer name must contain 1 to 255 characters");
    if (double.IsNaN(x) || double.IsInfinity(x) || double.IsNaN(y) || double.IsInfinity(y)
        || double.IsNaN(z) || double.IsInfinity(z))
        throw new ArgumentException("label coordinates must be finite");
    if (double.IsNaN(height) || double.IsInfinity(height) || height <= 0
        || double.IsNaN(width) || double.IsInfinity(width) || width < 0)
        throw new ArgumentException("invalid label height or width");
    if (double.IsNaN(rotation) || double.IsInfinity(rotation) || rotation < -360 || rotation > 360)
        throw new ArgumentException("rotation must be between -360 and 360 degrees");
    if (color < 0 || color > 256) throw new ArgumentException("invalid ACI color");

    if (center)
    {
        // Estimate each character's width as 0.6 times the text height.
        double estWidth = text.Length * height * 0.6;
        x -= estWidth / 2;
        y -= height / 2;
    }
    var anchor = new Point3d(x, y, z);
    double radians = rotation * Math.PI / 180.0;
    Entity entity;
    if (width == 0)
    {
        var t = Leaf_Text(text, x, y, height);
        t.Position = anchor;
        t.Rotation = radians;
        entity = t;
    }
    else
    {
        var t = Leaf_MText(text, x, y, height, width);
        t.Location = anchor;
        t.Rotation = radians;
        entity = t;
    }
    Leaf_Add(tr, ms, entity, layer);
    var method = color == 0 ? ColorMethod.ByBlock : color == 256 ? ColorMethod.ByLayer : ColorMethod.ByAci;
    entity.Color = Color.FromColorIndex(method, (short)color);
    return entity.Handle.ToString();
}

string Leaf_LabelCell(Transaction tr, BlockTableRecord ms, string prefix, int number, double x, double y, double cellWidth, double cellHeight, double textHeight, string layer, int digits = 2, double rotation = 0)
{
    Ctx.Cancel.ThrowIfCancellationRequested();
    if (double.IsNaN(cellWidth) || double.IsInfinity(cellWidth) || cellWidth <= 0
        || double.IsNaN(cellHeight) || double.IsInfinity(cellHeight) || cellHeight <= 0)
        throw new ArgumentException("cell dimensions must be finite and positive");
    if (number < 1 || digits < 1 || digits > 9)
        throw new ArgumentException("use a positive number and 1 to 9 digits");

    string text = prefix + number.ToString(
        "D" + digits.ToString(System.Globalization.CultureInfo.InvariantCulture),
        System.Globalization.CultureInfo.InvariantCulture);
    return Leaf_Label(tr, ms, text, x + cellWidth / 2.0, y + cellHeight / 2.0,
        textHeight, layer, rotation, center: true);
}

// Solid fill of the four corners a, b, c, d given in perimeter order. AutoCAD's Solid takes
// a Z-shaped corner order, so this passes a, b, d, c. Keep an outline: a fill alone is no shape.
Solid Leaf_Fill(Point3d a, Point3d b, Point3d c, Point3d d)
{
    return new Solid(a, b, d, c);
}

// Model-space entity whose handle (hex, any case) matches, opened for read; null when absent.
Entity Leaf_ByHandle(Transaction tr, BlockTableRecord ms, string handle)
{
    if (string.IsNullOrEmpty(handle)) return null;
    foreach (ObjectId id in ms)
    {
        Ctx.Cancel.ThrowIfCancellationRequested();
        if (string.Equals(id.Handle.ToString(), handle, StringComparison.OrdinalIgnoreCase))
            return tr.GetObject(id, OpenMode.ForRead) as Entity;
    }
    return null;
}

// Every model-space entity of type T (opened for read), optionally only on layer.
// Collected into a list first, so the caller may add or erase entities while looping it.
// T is constrained to class, not Entity: the compile check loads the script, and a generic
// constraint naming an AutoCAD type makes that load fail.
List<T> Leaf_Each<T>(Transaction tr, BlockTableRecord ms, string layer = null) where T : class
{
    var found = new List<T>();
    foreach (ObjectId id in ms)
    {
        Ctx.Cancel.ThrowIfCancellationRequested();
        var e = tr.GetObject(id, OpenMode.ForRead) as Entity;
        if (e == null) continue;
        if (layer != null && !string.Equals(e.Layer, layer, StringComparison.OrdinalIgnoreCase)) continue;
        var t = e as T;
        if (t != null) found.Add(t);
    }
    return found;
}

List<string> Leaf_Move(Transaction tr, BlockTableRecord ms, IList<string> ids, double dx, double dy, double dz = 0, bool copy = false)
{
    if (copy) throw new ArgumentException("copy is not supported on AutoCAD");
    Ctx.Cancel.ThrowIfCancellationRequested();
    if (double.IsNaN(dx) || double.IsInfinity(dx) || double.IsNaN(dy) || double.IsInfinity(dy)
        || double.IsNaN(dz) || double.IsInfinity(dz))
        throw new ArgumentException("move offsets must be finite");
    if (ids == null || ids.Count == 0 || ids.Count > 100000)
        throw new ArgumentException("move requires 1 to 100000 handles");

    var resolved = new Dictionary<string, Entity>(StringComparer.OrdinalIgnoreCase);
    var handles = new List<string>();
    foreach (string handle in ids)
    {
        Ctx.Cancel.ThrowIfCancellationRequested();
        if (string.IsNullOrEmpty(handle)) throw new ArgumentException("missing handle");
        if (resolved.ContainsKey(handle)) continue;
        resolved.Add(handle, null);
        handles.Add(handle);
    }
    foreach (ObjectId id in ms)
    {
        Ctx.Cancel.ThrowIfCancellationRequested();
        string handle = id.Handle.ToString();
        if (resolved.ContainsKey(handle))
            resolved[handle] = tr.GetObject(id, OpenMode.ForRead) as Entity;
    }
    for (int i = 0; i < handles.Count; i++)
    {
        Ctx.Cancel.ThrowIfCancellationRequested();
        var entity = resolved[handles[i]];
        if (entity == null) throw new ArgumentException("unknown handle: " + handles[i]);
        handles[i] = entity.Handle.ToString();
    }

    Matrix3d displacement = Matrix3d.Displacement(new Vector3d(dx, dy, dz));
    foreach (string handle in handles)
    {
        Ctx.Cancel.ThrowIfCancellationRequested();
        var entity = (Entity)tr.GetObject(resolved[handle].ObjectId, OpenMode.ForWrite);
        entity.TransformBy(displacement);
    }
    return handles;
}

int Leaf_MoveClosedByLayer(Transaction tr, BlockTableRecord ms, string layer, double dx, double dy, double dz = 0, bool copy = false)
{
    if (copy) throw new ArgumentException("copy is not supported on AutoCAD");
    Ctx.Cancel.ThrowIfCancellationRequested();
    if (double.IsNaN(dx) || double.IsInfinity(dx) || double.IsNaN(dy) || double.IsInfinity(dy)
        || double.IsNaN(dz) || double.IsInfinity(dz))
        throw new ArgumentException("move offsets must be finite");
    if (string.IsNullOrEmpty(layer)) throw new ArgumentException("layer name is required");
    var ids = new List<string>();
    foreach (var pl in Leaf_Each<Polyline>(tr, ms, layer))
    {
        Ctx.Cancel.ThrowIfCancellationRequested();
        if (pl.Closed) ids.Add(pl.Handle.ToString());
    }
    return ids.Count == 0 ? 0 : Leaf_Move(tr, ms, ids, dx, dy, dz).Count;
}

// The [x, y] (or [x, y, z]) array argument name as a point; throws when it is missing.
Point2d Leaf_PointArg(string name)
{
    var at = Ctx.Args[name] as JArray;
    if (at == null || at.Count < 2) throw new ArgumentException(name + " must be an [x, y] point");
    return new Point2d((double)at[0], (double)at[1]);
}

// Number argument name, or fallback when it is absent or null.
double Leaf_Num(string name, double fallback)
{
    return Ctx.Args.Value<double?>(name) ?? fallback;
}

// Whole-number argument name, or fallback when it is absent or null.
int Leaf_Int(string name, int fallback)
{
    return Ctx.Args.Value<int?>(name) ?? fallback;
}

// String argument name, or fallback when it is absent or null.
string Leaf_Str(string name, string fallback)
{
    return Ctx.Args.Value<string>(name) ?? fallback;
}

// Center of the entity's bounding box in plan.
Point2d Leaf_Center(Entity e)
{
    var ext = e.GeometricExtents;
    return new Point2d((ext.MinPoint.X + ext.MaxPoint.X) / 2, (ext.MinPoint.Y + ext.MaxPoint.Y) / 2);
}

bool Leaf_Finite(double value)
{
    return !double.IsNaN(value) && !double.IsInfinity(value);
}

// Cut AB at intersections with CD, including both ends of collinear overlaps.
// Parameters are fractions of AB. The same predicate checks the source ring.
void Leaf_Cuts(double[] a, double[] b, double[] c, double[] d, double tol, List<double> cuts)
{
    double x = b[0] - a[0], y = b[1] - a[1], u = d[0] - c[0], v = d[1] - c[1];
    double dx = c[0] - a[0], dy = c[1] - a[1];
    double len = Math.Sqrt(x*x + y*y), other = Math.Sqrt(u*u + v*v);
    double det = x*v - y*u, eps = tol / len;
    if (Math.Abs(det) > 1e-13 * len * other)
    {
        double t = (dx*v - dy*u) / det, s = (dx*y - dy*x) / det;
        if (t >= -eps && t <= 1 + eps && s >= -tol/other && s <= 1 + tol/other)
            cuts.Add(Math.Max(0, Math.Min(1, t)));
    }
    else if (Math.Abs(dx*y - dy*x) <= tol * len)
    {
        double t = (dx*x + dy*y) / (len*len), s = t + (u*x + v*y) / (len*len);
        double lo = Math.Max(0, Math.Min(t, s)), hi = Math.Min(1, Math.Max(t, s));
        if (lo <= hi + eps)
        {
            cuts.Add(Math.Min(1, lo));
            cuts.Add(Math.Max(0, hi));
        }
    }
}

int Leaf_Node(List<double[]> nodes, double x, double y, double tol)
{
    for (int i = 0; i < nodes.Count; i++)
        if (Math.Abs(nodes[i][0] - x) <= tol && Math.Abs(nodes[i][1] - y) <= tol) return i;
    nodes.Add(new double[] { x, y });
    return nodes.Count - 1;
}

// Each edge sweeps a strip of depth d. At a reflex vertex extend the two
// strips to their common miter. At convex corners their overlap trims them.
// Keeping only exposed fronts avoids inverted loops after a narrow arm vanishes.
List<List<double[]>> Leaf_Inset(double[] x, double[] y, double[] nx, double[] ny,
    int winding, double d, double tol, double ox, double oy)
{
    int n = x.Length;
    var reach = new double[n];
    var length = new double[n];
    var a = new double[n][];
    var b = new double[n][];
    for (int i = 0; i < n; i++)
    {
        int prev = (i+n-1)%n, j = (i+1)%n;
        double turn = winding * (nx[prev]*ny[i] - ny[prev]*nx[i]);
        double dot = nx[prev]*nx[i] + ny[prev]*ny[i];
        if (Math.Abs(turn) < 1e-13 && dot < 0) throw new ArgumentException("overlapping edges");
        if (turn < 0) reach[i] = d * (dot < 0 ? (dot-1)/turn : -turn/(1+dot));
        length[i] = winding * ((x[j]-x[i])*ny[i] - (y[j]-y[i])*nx[i]);
    }
    for (int i = 0; i < n; i++)
    {
        int j = (i+1)%n;
        a[i] = new double[] { x[i]+d*nx[i]-winding*reach[i]*ny[i], y[i]+d*ny[i]+winding*reach[i]*nx[i] };
        b[i] = new double[] { x[j]+d*nx[i]+winding*reach[j]*ny[i], y[j]+d*ny[i]-winding*reach[j]*nx[i] };
    }

    var nodes = new List<double[]>();
    var edges = new List<int[]>();
    for (int i = 0; i < n; i++)
    {
        Ctx.Cancel.ThrowIfCancellationRequested();
        var cuts = new List<double> { 0, 1 };
        for (int k = 0; k < n; k++)
            if (k != i) Leaf_Cuts(a[i], b[i], a[k], b[k], tol, cuts);
        cuts.Sort();
        double dx = b[i][0]-a[i][0], dy = b[i][1]-a[i][1];
        for (int h = 1; h < cuts.Count; h++)
        {
            Ctx.Cancel.ThrowIfCancellationRequested();
            double t = cuts[h-1], s = cuts[h];
            if ((s-t) * (length[i]+reach[i]+reach[(i+1)%n]) <= tol) continue;
            // Probe just inside the front so opposite coincident fronts cancel.
            double px = a[i][0]+dx*(t+s)/2 + tol*nx[i], py = a[i][1]+dy*(t+s)/2 + tol*ny[i];
            bool inside = false, covered = false;
            for (int k = 0; k < n; k++)
            {
                int j = (k+1)%n;
                double u = px-x[k], v = py-y[k];
                if ((y[k] > py) != (y[j] > py) && u < v*(x[j]-x[k])/(y[j]-y[k])) inside = !inside;
                double depth = nx[k]*u + ny[k]*v;
                if (k == i || depth < 0 || depth >= d) continue;
                double along = winding * (ny[k]*u - nx[k]*v);
                if (along >= -reach[k]*depth/d && along <= length[k]+reach[j]*depth/d)
                {
                    covered = true;
                    break;
                }
            }
            if (!inside || covered) continue;
            int from = Leaf_Node(nodes, a[i][0]+dx*t, a[i][1]+dy*t, tol);
            int to = Leaf_Node(nodes, a[i][0]+dx*s, a[i][1]+dy*s, tol);
            bool duplicate = from == to;
            foreach (var e in edges) if (e[0] == from && e[1] == to) duplicate = true;
            if (!duplicate) edges.Add(new int[] { from, to });
        }
    }

    var pieces = new List<List<double[]>>();
    while (edges.Count > 0)
    {
        var ring = new List<double[]>();
        int next = 0, start = edges[0][0];
        do
        {
            Ctx.Cancel.ThrowIfCancellationRequested();
            if (next < 0) throw new ArgumentException("degenerate inset boundary");
            var edge = edges[next];
            edges.RemoveAt(next);
            var p = nodes[edge[0]];
            var q = nodes[edge[1]];
            ring.Add(new double[] { p[0]+ox, p[1]+oy });
            if (edge[1] == start) break;
            // At a point contact follow the tightest turn toward the interior.
            next = -1;
            double best = -4;
            for (int k = 0; k < edges.Count; k++)
            {
                if (edges[k][0] != edge[1]) continue;
                var r = nodes[edges[k][1]];
                double dx = q[0]-p[0], dy = q[1]-p[1], u = r[0]-q[0], v = r[1]-q[1];
                double angle = Math.Atan2(winding*(dx*v-dy*u), dx*u+dy*v);
                if (angle > best) { best = angle; next = k; }
            }
        } while (true);
        if (ring.Count >= 3) pieces.Add(ring);
    }
    if (pieces.Count == 0) throw new ArgumentException("setback leaves no area");
    return pieces;
}

List<double[]> Leaf_Offset(IList<double[]> points, double distance)
{
    var pieces = Leaf_OffsetPieces(points, distance);
    if (pieces.Count != 1) throw new ArgumentException("split offset: use Leaf_OffsetPieces");
    return pieces[0];
}

// Signed offset, relative to the first vertex. Preserve the convex arithmetic.
List<List<double[]>> Leaf_OffsetPieces(IList<double[]> points, double distance)
{
    Ctx.Cancel.ThrowIfCancellationRequested();
    if (points == null || points.Count < 3 || !Leaf_Finite(distance))
        throw new ArgumentException("expected a ring and a finite offset");
    int n = points.Count;
    var x = new double[n];
    var y = new double[n];
    double minX = 0, maxX = 0, minY = 0, maxY = 0;
    for (int i = 0; i < n; i++)
    {
        Ctx.Cancel.ThrowIfCancellationRequested();
        var p = points[i];
        if (p == null || p.Length != 2 || !Leaf_Finite(p[0]) || !Leaf_Finite(p[1]))
            throw new ArgumentException("expected finite XY coordinates");
        x[i] = p[0] - points[0][0];
        y[i] = p[1] - points[0][1];
        minX = Math.Min(minX, x[i]);
        maxX = Math.Max(maxX, x[i]);
        minY = Math.Min(minY, y[i]);
        maxY = Math.Max(maxY, y[i]);
    }
    double width = maxX - minX, height = maxY - minY;
    double scale = Math.Max(1, Math.Sqrt(width * width + height * height));
    double tol = 1e-9 * scale;
    double twiceArea = 0;
    for (int i = 0; i < n; i++)
    {
        Ctx.Cancel.ThrowIfCancellationRequested();
        int j = (i + 1) % n;
        twiceArea += x[i] * y[j] - x[j] * y[i];
    }
    if (!Leaf_Finite(twiceArea) || Math.Abs(twiceArea) <= tol * scale)
        throw new ArgumentException("degenerate or self-intersecting ring");
    int winding = twiceArea > 0 ? 1 : -1;
    var nx = new double[n];
    var ny = new double[n];
    bool convex = true;
    var line = new double[n];
    for (int i = 0; i < n; i++)
    {
        Ctx.Cancel.ThrowIfCancellationRequested();
        int j = (i + 1) % n;
        double dx = x[j] - x[i], dy = y[j] - y[i];
        double length = Math.Sqrt(dx * dx + dy * dy);
        if (length <= tol) throw new ArgumentException("zero length edge");
        nx[i] = -winding * dy / length;
        ny[i] = winding * dx / length;
        line[i] = nx[i] * x[i] + ny[i] * y[i] - distance;
        // Use the original fast path only for strictly convex input.
        for (int k = 0; k < n; k++)
        {
            Ctx.Cancel.ThrowIfCancellationRequested();
            if (k == i || k == j) continue;
            double depth = nx[i] * (x[k] - x[i]) + ny[i] * (y[k] - y[i]);
            if (depth <= tol) convex = false;
        }
    }

    if (!convex)
    {
        var hits = new List<double>();
        for (int i = 0; i < n; i++)
        {
            Ctx.Cancel.ThrowIfCancellationRequested();
            int j = (i+1)%n;
            for (int k = i+2; k < n; k++)
            {
                if ((k+1)%n == i) continue;
                Leaf_Cuts(points[i], points[j], points[k], points[(k+1)%n], tol, hits);
                if (hits.Count > 0) throw new ArgumentException("self-intersecting ring");
            }
        }
        if (distance > 0) throw new ArgumentException("outward offset requires a convex ring");
        if (distance == 0)
        {
            var copy = new List<double[]>();
            foreach (var p in points) copy.Add(new double[] { p[0], p[1] });
            return new List<List<double[]>> { copy };
        }
        if (-distance >= Math.Min(width, height)/2) throw new ArgumentException("setback leaves no area");
        return Leaf_Inset(x, y, nx, ny, winding, -distance, tol, points[0][0], points[0][1]);
    }

    var result = new List<double[]>(n);
    for (int i = 0; i < n; i++)
    {
        Ctx.Cancel.ThrowIfCancellationRequested();
        int prev = (i + n - 1) % n;
        double det = nx[prev] * ny[i] - nx[i] * ny[prev];
        if (winding * det <= 1e-9) throw new ArgumentException("invalid corner");
        if (distance == 0)
        {
            result.Add(new double[] { points[i][0], points[i][1] });
            continue;
        }
        // Intersect the two shifted lines n dot p = line.
        double u = (line[prev] * ny[i] - line[i] * ny[prev]) / det;
        double v = (nx[prev] * line[i] - nx[i] * line[prev]) / det;
        double px = u + points[0][0], py = v + points[0][1];
        if (!Leaf_Finite(px) || !Leaf_Finite(py))
            throw new ArgumentException("nonfinite offset intersection");
        result.Add(new double[] { px, py });
    }
    if (distance == 0) return new List<List<double[]>> { result };

    double shiftedArea = 0;
    for (int i = 0; i < n; i++)
    {
        Ctx.Cancel.ThrowIfCancellationRequested();
        int j = (i + 1) % n;
        double u = result[i][0] - points[0][0], v = result[i][1] - points[0][1];
        double a = result[j][0] - points[0][0], b = result[j][1] - points[0][1];
        shiftedArea += u * b - a * v;
        if (winding * (ny[i] * (a - u) - nx[i] * (b - v)) <= tol)
            throw new ArgumentException("collapsed offset edge");
        for (int k = 0; k < n; k++)
        {
            Ctx.Cancel.ThrowIfCancellationRequested();
            if (nx[k] * u + ny[k] * v < line[k] - tol ||
                (distance > 0 && nx[k] * x[i] + ny[k] * y[i] < line[k] - tol))
                throw new ArgumentException("offset violates boundary containment");
        }
    }
    if (!Leaf_Finite(shiftedArea) || winding * shiftedArea <= tol * scale ||
        (distance < 0 ? Math.Abs(shiftedArea) >= Math.Abs(twiceArea)
                      : Math.Abs(shiftedArea) <= Math.Abs(twiceArea)))
        throw new ArgumentException("invalid offset area");
    return new List<List<double[]>> { result };
}

// Draw all components. The caller owns the transaction and any area list.
double Leaf_Setback(Transaction tr, BlockTableRecord ms, string sourceLayer, double distance, string outLayer)
{
    return Leaf_Setback(tr, ms, sourceLayer, distance, outLayer, null);
}

double Leaf_Setback(Transaction tr, BlockTableRecord ms, string sourceLayer, double distance, string outLayer, List<double> pieceAreas)
{
    Ctx.Cancel.ThrowIfCancellationRequested();
    foreach (string name in new string[] { sourceLayer, outLayer })
    {
        if (string.IsNullOrWhiteSpace(name) || name.Length > 255 || name != name.Trim())
            throw new ArgumentException("invalid layer name");
        for (int i = 0; i < name.Length; i++)
        {
            char c = name[i];
            if (char.IsControl(c) || "<>/:;?*|,=".IndexOf(c) >= 0 || c == 34 || c == 92)
                throw new ArgumentException("invalid layer character");
        }
    }
    if (string.Equals(sourceLayer, outLayer, StringComparison.OrdinalIgnoreCase) ||
        !Leaf_Finite(distance) || distance <= 0)
        throw new ArgumentException("setback requires distinct layers and a positive finite distance");
    Polyline roof = null;
    foreach (var pl in Leaf_Each<Polyline>(tr, ms, sourceLayer))
    {
        Ctx.Cancel.ThrowIfCancellationRequested();
        if (!pl.Closed) continue;
        if (roof != null) throw new ArgumentException("multiple closed boundaries");
        roof = pl;
    }
    if (roof == null) throw new ArgumentException("missing closed boundary");
    var normal = roof.Normal;
    if (roof.Elevation != 0 || normal.X != 0 || normal.Y != 0 || normal.Z != 1)
        throw new ArgumentException("expected a boundary in the XY plane");
    var points = new List<double[]>();
    for (int i = 0; i < roof.NumberOfVertices; i++)
    {
        Ctx.Cancel.ThrowIfCancellationRequested();
        if (roof.GetBulgeAt(i) != 0) throw new ArgumentException("curved edges are unsupported");
        var p = roof.GetPoint2dAt(i);
        points.Add(new double[] { p.X, p.Y });
    }
    var pieces = Leaf_OffsetPieces(points, -distance);
    double original = Leaf_Area(roof), total = 0;
    foreach (var piece in pieces)
    {
        var vertices = new List<Point2d>();
        foreach (var p in piece)
        {
            Ctx.Cancel.ThrowIfCancellationRequested();
            vertices.Add(new Point2d(p[0], p[1]));
        }
        var inset = Leaf_Poly(vertices, true);
        double area = Leaf_Area(inset);
        total += area;
        if (!Leaf_Finite(original) || !Leaf_Finite(total) || area <= 0 || total >= original)
            throw new ArgumentException("invalid setback area");
        Leaf_Add(tr, ms, inset, outLayer);
        if (pieceAreas != null) pieceAreas.Add(area);
    }
    return total;
}

// Enclosed area of a polyline (always positive; open polylines are measured as if closed).
double Leaf_Area(Polyline p)
{
    return System.Math.Abs(p.Area);
}

// Read-only fit for one axis-aligned roof. Never infer a rectangular footprint from
// extents alone. Four alternating nonzero axis-aligned edges rule out backtracking.
List<Point2d> Leaf_RectGrid(Transaction tr, BlockTableRecord ms, string layer, double inset, double width, double height, int maxCells = 1000, double gap = 0)
{
    if (string.IsNullOrWhiteSpace(layer) || !Leaf_Finite(inset) || inset < 0 ||
        !Leaf_Finite(width) || width <= 0 || !Leaf_Finite(height) || height <= 0 ||
        !Leaf_Finite(gap) || gap < 0 || !Leaf_Finite(width + gap) || !Leaf_Finite(height + gap) ||
        maxCells < 1 || maxCells > 100000)
        throw new ArgumentException("invalid rectangular grid parameters");

    Polyline roof = null;
    foreach (var curve in Leaf_Each<Curve>(tr, ms, layer))
    {
        if (!curve.Closed) continue;
        if (roof != null || !(curve is Polyline))
            throw new ArgumentException("expected one closed lightweight polyline");
        roof = (Polyline)curve;
    }
    if (roof == null || roof.NumberOfVertices != 4 || roof.Elevation != 0 ||
        roof.Normal.X != 0 || roof.Normal.Y != 0 || roof.Normal.Z != 1)
        throw new ArgumentException("expected one rectangle in the XY plane");

    bool horizontal = false;
    for (int i = 0; i < 4; i++)
    {
        var a = roof.GetPoint2dAt(i);
        var b = roof.GetPoint2dAt((i + 1) % 4);
        bool sameX = a.X == b.X, sameY = a.Y == b.Y;
        if (!Leaf_Finite(a.X) || !Leaf_Finite(a.Y) || roof.GetBulgeAt(i) != 0 ||
            sameX == sameY || (i > 0 && horizontal == sameY))
            throw new ArgumentException("expected straight alternating horizontal and vertical edges");
        horizontal = sameY;
    }
    var p = roof.GetPoint2dAt(0);
    var q = roof.GetPoint2dAt(2);
    double x = Math.Min(p.X, q.X) + inset, y = Math.Min(p.Y, q.Y) + inset;
    double right = Math.Max(p.X, q.X) - inset, top = Math.Max(p.Y, q.Y) - inset;
    // Use the actual corners Leaf_Rect will draw. An epsilon can put a panel outside the inset.
    var cells = new List<Point2d>();
    for (int r = 0; ; r++)
    {
        double bottom = y + r * (height + gap);
        if (bottom + height > top) break;
        for (int c = 0; ; c++)
        {
            double left = x + c * (width + gap);
            if (left + width > right) break;
            Ctx.Cancel.ThrowIfCancellationRequested();
            if (cells.Count >= maxCells || left + width <= left || bottom + height <= bottom)
                throw new ArgumentException("grid exceeds cell limit or drawing precision");
            cells.Add(new Point2d(left, bottom));
        }
        if (cells.Count == 0) break;
    }
    if (cells.Count == 0) throw new ArgumentException("no whole cell fits inside the inset");
    return cells;
}

// rows x cols points starting at (x, y), stepping dx across and dy up; row-major order.
List<Point2d> Leaf_Grid(double x, double y, int rows, int cols, double dx, double dy)
{
    var pts = new List<Point2d>();
    for (int r = 0; r < rows; r++)
        for (int c = 0; c < cols; c++)
            pts.Add(new Point2d(x + c * dx, y + r * dy));
    return pts;
}

// --- leaf-std v3: safe bounds, case-insensitive snapshots, O(1) transforms, safe entity copy, 2D spatial primitives ---

// Safe bounding-box query handling eNullExtents, inverted min/max, and NaN/Infinity.
bool Leaf_TryBounds(Entity e, out Extents3d ext)
{
    ext = default(Extents3d);
    if (e == null) return false;
    try
    {
        var g = e.GeometricExtents;
        var lo = g.MinPoint;
        var hi = g.MaxPoint;
        if (!Leaf_Finite(lo.X) || !Leaf_Finite(lo.Y) || !Leaf_Finite(lo.Z)
            || !Leaf_Finite(hi.X) || !Leaf_Finite(hi.Y) || !Leaf_Finite(hi.Z))
            return false;
        if (lo.X > hi.X || lo.Y > hi.Y || lo.Z > hi.Z) return false;
        ext = g;
        return true;
    }
    catch (Exception)
    {
        return false;
    }
}

// Safe 2D plan bounding box (x0, y0, x1, y1).
bool Leaf_TryBox(Entity e, out double x0, out double y0, out double x1, out double y1)
{
    x0 = 0; y0 = 0; x1 = 0; y1 = 0;
    Extents3d ext;
    if (!Leaf_TryBounds(e, out ext)) return false;
    x0 = ext.MinPoint.X;
    y0 = ext.MinPoint.Y;
    x1 = ext.MaxPoint.X;
    y1 = ext.MaxPoint.Y;
    return true;
}

// Case-insensitive set of all locked layer names in the drawing.
HashSet<string> Leaf_LockedLayers(Transaction tr)
{
    var locked = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
    var lt = (LayerTable)tr.GetObject(Ctx.Db.LayerTableId, OpenMode.ForRead);
    foreach (ObjectId id in lt)
    {
        Ctx.Cancel.ThrowIfCancellationRequested();
        var rec = tr.GetObject(id, OpenMode.ForRead) as LayerTableRecord;
        if (rec != null && rec.IsLocked && !string.IsNullOrEmpty(rec.Name))
            locked.Add(rec.Name);
    }
    return locked;
}

bool Leaf_MatchesAnyPrefix(string layer, IList<string> prefixes)
{
    if (prefixes == null || prefixes.Count == 0 || string.IsNullOrEmpty(layer)) return false;
    for (int i = 0; i < prefixes.Count; i++)
    {
        string p = prefixes[i];
        if (!string.IsNullOrEmpty(p) && layer.StartsWith(p, StringComparison.OrdinalIgnoreCase))
            return true;
    }
    return false;
}

// Snapshot of all non-erased model-space entities on unlocked layers, excluding any case-insensitive layer prefixes.
List<Entity> Leaf_UnlockedEntities(Transaction tr, BlockTableRecord ms, IList<string> skipLayerPrefixes = null)
{
    var locked = Leaf_LockedLayers(tr);
    var result = new List<Entity>();
    foreach (ObjectId id in ms)
    {
        Ctx.Cancel.ThrowIfCancellationRequested();
        var e = tr.GetObject(id, OpenMode.ForRead) as Entity;
        if (e == null || e.IsErased) continue;
        string layer = e.Layer ?? "";
        if (locked.Contains(layer)) continue;
        if (Leaf_MatchesAnyPrefix(layer, skipLayerPrefixes)) continue;
        result.Add(e);
    }
    return result;
}

// Reliable off-origin 2D bounds across model space; optionally skips locked layers and layer prefixes.
bool Leaf_DrawingBounds(Transaction tr, BlockTableRecord ms, out double x0, out double y0, out double x1, out double y1, bool skipLocked = false, IList<string> skipLayerPrefixes = null)
{
    x0 = double.PositiveInfinity;
    y0 = double.PositiveInfinity;
    x1 = double.NegativeInfinity;
    y1 = double.NegativeInfinity;
    HashSet<string> locked = skipLocked ? Leaf_LockedLayers(tr) : null;
    bool any = false;
    foreach (ObjectId id in ms)
    {
        Ctx.Cancel.ThrowIfCancellationRequested();
        var e = tr.GetObject(id, OpenMode.ForRead) as Entity;
        if (e == null || e.IsErased) continue;
        string layer = e.Layer ?? "";
        if (locked != null && locked.Contains(layer)) continue;
        if (Leaf_MatchesAnyPrefix(layer, skipLayerPrefixes)) continue;
        double ex0, ey0, ex1, ey1;
        if (!Leaf_TryBox(e, out ex0, out ey0, out ex1, out ey1)) continue;
        if (ex0 < x0) x0 = ex0;
        if (ey0 < y0) y0 = ey0;
        if (ex1 > x1) x1 = ex1;
        if (ey1 > y1) y1 = ey1;
        any = true;
    }
    if (!any)
    {
        x0 = 0; y0 = 0; x1 = 0; y1 = 0;
        return false;
    }
    return true;
}

// O(1) direct entity translation in place (upgrades open safely inside try/catch).
bool Leaf_Translate(Entity e, double dx, double dy, double dz = 0)
{
    if (e == null || !Leaf_Finite(dx) || !Leaf_Finite(dy) || !Leaf_Finite(dz)) return false;
    if (dx == 0 && dy == 0 && dz == 0) return true;
    try
    {
        if (!e.IsWriteEnabled) e.UpgradeOpen();
        e.TransformBy(Matrix3d.Displacement(new Vector3d(dx, dy, dz)));
        return true;
    }
    catch (Exception)
    {
        return false;
    }
}

// O(1) direct placement: moves entity's bounding-box center to target with optional rotation (radians) and uniform scale.
bool Leaf_Place(Entity e, Point2d target, double angleRad = 0, double scale = 1)
{
    if (e == null || !Leaf_Finite(target.X) || !Leaf_Finite(target.Y)
        || !Leaf_Finite(angleRad) || !Leaf_Finite(scale) || scale <= 0)
        return false;
    double x0, y0, x1, y1;
    if (!Leaf_TryBox(e, out x0, out y0, out x1, out y1)) return false;
    double cx = (x0 + x1) * 0.5;
    double cy = (y0 + y1) * 0.5;
    // Right-to-left column-vector composition: translate center to origin -> scale -> rotate -> translate to target.
    Matrix3d m = Matrix3d.Displacement(new Vector3d(target.X, target.Y, 0));
    if (angleRad != 0) m = m * Matrix3d.Rotation(angleRad, Vector3d.ZAxis, Point3d.Origin);
    if (scale != 1) m = m * Matrix3d.Scaling(scale, Point3d.Origin);
    m = m * Matrix3d.Displacement(new Vector3d(-cx, -cy, 0));
    try
    {
        if (!e.IsWriteEnabled) e.UpgradeOpen();
        e.TransformBy(m);
        return true;
    }
    catch (Exception)
    {
        return false;
    }
}

Point3d Leaf_MapPoint3d(Point3d p, Matrix3d xform, bool mirrorX, double mirrorAxisX)
{
    if (mirrorX) p = new Point3d(2.0 * mirrorAxisX - p.X, p.Y, p.Z);
    return p.TransformBy(xform);
}

Vector3d Leaf_MapVector3d(Vector3d v, Matrix3d xform, bool mirrorX)
{
    if (mirrorX) v = new Vector3d(-v.X, v.Y, v.Z);
    return v.TransformBy(xform);
}

double Leaf_NormAngle(double a)
{
    double twoPi = 2.0 * Math.PI;
    a = a % twoPi;
    if (a < 0) a += twoPi;
    return a;
}

double Leaf_UprightTextAngle(double srcRot, Matrix3d xform, bool mirrorX, bool totalMirror)
{
    Vector3d dir = Leaf_MapVector3d(new Vector3d(Math.Cos(srcRot), Math.Sin(srcRot), 0), xform, mirrorX);
    double ang = Math.Atan2(dir.Y, dir.X);
    if (totalMirror)
    {
        ang += Math.PI;
        while (ang > Math.PI) ang -= 2.0 * Math.PI;
        while (ang <= -Math.PI) ang += 2.0 * Math.PI;
        if (ang > Math.PI * 0.5) ang -= Math.PI;
        else if (ang <= -Math.PI * 0.5) ang += Math.PI;
    }
    return ang;
}

// Safe non-clone reconstruction for Line, Circle, Arc, Polyline, Ellipse, DBText, MText, BlockReference, DBPoint.
// Preserves Normals, Polyline Elevation and per-vertex widths (never touches ConstantWidth getter), 6-arg Ellipse,
// upright mirrored DBText/MText, and mirrored BlockReference ScaleFactors/Normal (BlockReference AttributeReference children are not cloned).
Entity Leaf_CopyEntity(Entity src, Matrix3d xform, bool mirrorX = false, double mirrorAxisX = 0)
{
    if (src == null || !Leaf_Finite(mirrorAxisX)) return null;
    try
    {
        Vector3d ux = Vector3d.XAxis.TransformBy(xform);
        Vector3d uy = Vector3d.YAxis.TransformBy(xform);
        double sx = Math.Sqrt(ux.X * ux.X + ux.Y * ux.Y + ux.Z * ux.Z);
        double sy = Math.Sqrt(uy.X * uy.X + uy.Y * uy.Y + uy.Z * uy.Z);
        double uScale = (sx + sy) * 0.5;
        if (!Leaf_Finite(uScale) || uScale <= 1e-12) return null;
        double xformAngle = Math.Atan2(ux.Y, ux.X);
        bool xformReflects = (ux.X * uy.Y - ux.Y * uy.X) < 0;
        bool totalMirror = mirrorX ^ xformReflects;

        var ln = src as Line;
        if (ln != null)
        {
            return new Line(
                Leaf_MapPoint3d(ln.StartPoint, xform, mirrorX, mirrorAxisX),
                Leaf_MapPoint3d(ln.EndPoint, xform, mirrorX, mirrorAxisX));
        }

        var ci = src as Circle;
        if (ci != null)
        {
            double r = ci.Radius * uScale;
            if (!Leaf_Finite(r) || r <= 1e-12) return null;
            Vector3d cn = Leaf_MapVector3d(ci.Normal, xform, mirrorX);
            cn = cn.Length > 1e-12 ? cn.GetNormal() : Vector3d.ZAxis;
            if (totalMirror && Math.Abs(cn.X) < 1e-9 && Math.Abs(cn.Y) < 1e-9 && cn.Z < 0) cn = Vector3d.ZAxis;
            return new Circle(Leaf_MapPoint3d(ci.Center, xform, mirrorX, mirrorAxisX), cn, r);
        }

        var ar = src as Arc;
        if (ar != null)
        {
            double r = ar.Radius * uScale;
            if (!Leaf_Finite(r) || r <= 1e-12) return null;
            Vector3d an = ar.Normal;
            if (Math.Abs(an.X) < 1e-9 && Math.Abs(an.Y) < 1e-9 && an.Z > 0)
            {
                Point3d c = Leaf_MapPoint3d(ar.Center, xform, mirrorX, mirrorAxisX);
                Point3d sp = Leaf_MapPoint3d(ar.StartPoint, xform, mirrorX, mirrorAxisX);
                Point3d ep = Leaf_MapPoint3d(ar.EndPoint, xform, mirrorX, mirrorAxisX);
                double a1 = Leaf_NormAngle(Math.Atan2(sp.Y - c.Y, sp.X - c.X));
                double a2 = Leaf_NormAngle(Math.Atan2(ep.Y - c.Y, ep.X - c.X));
                if (totalMirror)
                {
                    double tmp = a1; a1 = a2; a2 = tmp;
                }
                return new Arc(c, Vector3d.ZAxis, r, a1, a2);
            }
            var arcCopy = new Arc(ar.Center, an, ar.Radius, ar.StartAngle, ar.EndAngle);
            if (mirrorX) arcCopy.TransformBy(Matrix3d.Mirroring(new Plane(new Point3d(mirrorAxisX, 0, 0), Vector3d.XAxis)));
            arcCopy.TransformBy(xform);
            return arcCopy;
        }

        var pl = src as Polyline;
        if (pl != null)
        {
            int vc = pl.NumberOfVertices;
            if (vc < 1) return null;
            var dst = new Polyline();
            Vector3d pn = pl.Normal;
            double elev = pl.Elevation;
            if (Math.Abs(pn.X) < 1e-9 && Math.Abs(pn.Y) < 1e-9 && pn.Z > 0)
            {
                double outElev = elev;
                for (int i = 0; i < vc; i++)
                {
                    Point2d p2 = pl.GetPoint2dAt(i);
                    Point3d p3 = Leaf_MapPoint3d(new Point3d(p2.X, p2.Y, elev), xform, mirrorX, mirrorAxisX);
                    if (i == 0) outElev = p3.Z;
                    double bulge = pl.GetBulgeAt(i);
                    if (totalMirror) bulge = -bulge;
                    double sw = pl.GetStartWidthAt(i) * uScale;
                    double ew = pl.GetEndWidthAt(i) * uScale;
                    dst.AddVertexAt(i, new Point2d(p3.X, p3.Y), bulge, sw, ew);
                }
                dst.Closed = pl.Closed;
                dst.Normal = Vector3d.ZAxis;
                dst.Elevation = outElev;
                return dst;
            }
            for (int i = 0; i < vc; i++)
                dst.AddVertexAt(i, pl.GetPoint2dAt(i), pl.GetBulgeAt(i), pl.GetStartWidthAt(i), pl.GetEndWidthAt(i));
            dst.Closed = pl.Closed;
            dst.Normal = pn;
            dst.Elevation = elev;
            if (mirrorX) dst.TransformBy(Matrix3d.Mirroring(new Plane(new Point3d(mirrorAxisX, 0, 0), Vector3d.XAxis)));
            dst.TransformBy(xform);
            return dst;
        }

        var el = src as Ellipse;
        if (el != null)
        {
            Point3d c = Leaf_MapPoint3d(el.Center, xform, mirrorX, mirrorAxisX);
            Vector3d maj = Leaf_MapVector3d(el.MajorAxis, xform, mirrorX);
            Vector3d minVec = Leaf_MapVector3d(el.MinorAxis, xform, mirrorX);
            double majLen = maj.Length;
            double minLen = minVec.Length;
            if (!Leaf_Finite(majLen) || majLen <= 1e-12 || !Leaf_Finite(minLen) || minLen <= 1e-12) return null;
            double sa = el.Closed ? 0.0 : el.StartAngle;
            double ea = el.Closed ? 2.0 * Math.PI : el.EndAngle;
            if (minLen > majLen)
            {
                Vector3d tmp = maj; maj = minVec; minVec = -tmp;
                double tLen = majLen; majLen = minLen; minLen = tLen;
                if (!el.Closed) { sa -= Math.PI * 0.5; ea -= Math.PI * 0.5; }
            }
            Vector3d cross = maj.CrossProduct(minVec);
            Vector3d n = cross.Length > 1e-12 ? cross.GetNormal()
                : (el.Normal.Length > 1e-12 ? el.Normal.GetNormal() : Vector3d.ZAxis);
            double ratio = Math.Max(1e-6, Math.Min(1.0, minLen / majLen));
            return new Ellipse(c, n, maj, ratio, sa, ea);
        }

        var dt = src as DBText;
        if (dt != null)
        {
            Point3d pos = Leaf_MapPoint3d(dt.Position, xform, mirrorX, mirrorAxisX);
            double h = dt.Height * uScale;
            if (!Leaf_Finite(h) || h <= 1e-9) h = 1.0;
            Vector3d dir = Leaf_MapVector3d(new Vector3d(Math.Cos(dt.Rotation), Math.Sin(dt.Rotation), 0), xform, mirrorX);
            double rot = Leaf_UprightTextAngle(dt.Rotation, xform, mirrorX, totalMirror);
            string textStr = dt.TextString ?? "";
            if (totalMirror && textStr.Length > 0 && (Math.Cos(rot) * dir.X + Math.Sin(rot) * dir.Y) < 0)
            {
                double estW = textStr.Length * h * 0.6;
                pos = new Point3d(pos.X - estW * Math.Cos(rot), pos.Y - estW * Math.Sin(rot), pos.Z);
            }
            var dst = new DBText();
            dst.Position = pos;
            dst.Height = h;
            dst.Rotation = rot;
            dst.TextString = textStr;
            return dst;
        }

        var mt = src as MText;
        if (mt != null)
        {
            Point3d loc = Leaf_MapPoint3d(mt.Location, xform, mirrorX, mirrorAxisX);
            double h = mt.TextHeight * uScale;
            if (!Leaf_Finite(h) || h <= 1e-9) h = 1.0;
            Vector3d dir = Leaf_MapVector3d(new Vector3d(Math.Cos(mt.Rotation), Math.Sin(mt.Rotation), 0), xform, mirrorX);
            double rot = Leaf_UprightTextAngle(mt.Rotation, xform, mirrorX, totalMirror);
            string contents = mt.Contents ?? "";
            double outW = (Leaf_Finite(mt.Width) && mt.Width > 0) ? mt.Width * uScale : 0;
            if (totalMirror && (Math.Cos(rot) * dir.X + Math.Sin(rot) * dir.Y) < 0)
            {
                double estW = outW > 0 ? outW : contents.Length * h * 0.6;
                if (estW > 0) loc = new Point3d(loc.X - estW * Math.Cos(rot), loc.Y - estW * Math.Sin(rot), loc.Z);
            }
            var dst = new MText();
            dst.Location = loc;
            dst.TextHeight = h;
            dst.Rotation = rot;
            if (outW > 0) dst.Width = outW;
            dst.Contents = contents;
            return dst;
        }

        var br = src as BlockReference;
        if (br != null)
        {
            Point3d pos = Leaf_MapPoint3d(br.Position, xform, mirrorX, mirrorAxisX);
            double c = Math.Cos(br.Rotation), s = Math.Sin(br.Rotation);
            Vector3d ax = Leaf_MapVector3d(new Vector3d(c, s, 0), xform, mirrorX);
            Vector3d ay = Leaf_MapVector3d(new Vector3d(-s, c, 0), xform, mirrorX);
            bool refl = (ax.X * ay.Y - ax.Y * ay.X) < 0;
            double rot = refl ? Math.Atan2(-ax.Y, -ax.X) : Math.Atan2(ax.Y, ax.X);
            var sc = br.ScaleFactors;
            double axLen = ax.Length, ayLen = ay.Length;
            if (!Leaf_Finite(axLen) || axLen <= 1e-9) axLen = 1.0;
            if (!Leaf_Finite(ayLen) || ayLen <= 1e-9) ayLen = 1.0;
            double sxOut = (refl ? -1.0 : 1.0) * sc.X * axLen;
            double syOut = sc.Y * ayLen;
            double szOut = sc.Z * uScale;
            if (!Leaf_Finite(sxOut) || Math.Abs(sxOut) <= 1e-9) sxOut = refl ? -1.0 : 1.0;
            if (!Leaf_Finite(syOut) || Math.Abs(syOut) <= 1e-9) syOut = 1.0;
            if (!Leaf_Finite(szOut) || Math.Abs(szOut) <= 1e-9) szOut = 1.0;
            var dst = new BlockReference(pos, br.BlockTableRecord);
            Vector3d bn = Leaf_MapVector3d(br.Normal, xform, mirrorX);
            dst.Normal = bn.Length > 1e-12 ? bn.GetNormal() : Vector3d.ZAxis;
            dst.Rotation = rot;
            dst.ScaleFactors = new Scale3d(sxOut, syOut, szOut);
            return dst;
        }

        var dp = src as DBPoint;
        if (dp != null)
        {
            return new DBPoint(Leaf_MapPoint3d(dp.Position, xform, mirrorX, mirrorAxisX));
        }

        return null;
    }
    catch (Exception)
    {
        return null;
    }
}

// Safe non-clone copy with exact pivot-to-pivot placement: optional mirror across srcPivot.X,
// then translate -srcPivot -> scale -> rotate angleRad -> translate +dstPivot.
Entity Leaf_CopyPlace(Entity src, Point2d srcPivot, Point2d dstPivot, double angleRad = 0, double scale = 1, bool mirrorX = false)
{
    if (src == null || !Leaf_Finite(srcPivot.X) || !Leaf_Finite(srcPivot.Y)
        || !Leaf_Finite(dstPivot.X) || !Leaf_Finite(dstPivot.Y)
        || !Leaf_Finite(angleRad) || !Leaf_Finite(scale) || scale <= 0)
        return null;
    Matrix3d m = Matrix3d.Displacement(new Vector3d(dstPivot.X, dstPivot.Y, 0));
    if (angleRad != 0) m = m * Matrix3d.Rotation(angleRad, Vector3d.ZAxis, Point3d.Origin);
    if (scale != 1) m = m * Matrix3d.Scaling(scale, Point3d.Origin);
    m = m * Matrix3d.Displacement(new Vector3d(-srcPivot.X, -srcPivot.Y, 0));
    return Leaf_CopyEntity(src, m, mirrorX, srcPivot.X);
}

bool Leaf_PointOnSeg(double px, double py, double ax, double ay, double bx, double by, double eps)
{
    double dx = bx - ax, dy = by - ay;
    double lenSq = dx * dx + dy * dy;
    if (lenSq <= eps * eps)
        return Math.Abs(px - ax) <= eps && Math.Abs(py - ay) <= eps;
    double t = ((px - ax) * dx + (py - ay) * dy) / lenSq;
    if (t < -eps || t > 1.0 + eps) return false;
    t = Math.Max(0.0, Math.Min(1.0, t));
    double cx = ax + t * dx, cy = ay + t * dy;
    double ex = px - cx, ey = py - cy;
    return ex * ex + ey * ey <= eps * eps;
}

// Boundary-inclusive point-in-polygon test (handles concave rings).
bool Leaf_PointInPoly(IList<Point2d> ring, double x, double y)
{
    if (ring == null || ring.Count < 3 || !Leaf_Finite(x) || !Leaf_Finite(y)) return false;
    int n = ring.Count;
    bool inside = false;
    for (int i = 0, j = n - 1; i < n; j = i++)
    {
        double xi = ring[i].X, yi = ring[i].Y;
        double xj = ring[j].X, yj = ring[j].Y;
        if (Leaf_PointOnSeg(x, y, xj, yj, xi, yi, 1e-9)) return true;
        if ((yi > y) != (yj > y) && x < (xj - xi) * (y - yi) / (yj - yi) + xi)
            inside = !inside;
    }
    return inside;
}

bool Leaf_SegHitsOpenRect(double ax, double ay, double bx, double by, double rx0, double ry0, double rx1, double ry1)
{
    double dx = bx - ax, dy = by - ay;
    double t0 = 0.0, t1 = 1.0;
    double[] p = new double[] { -dx, dx, -dy, dy };
    double[] q = new double[] { ax - rx0, rx1 - ax, ay - ry0, ry1 - ay };
    for (int k = 0; k < 4; k++)
    {
        if (Math.Abs(p[k]) <= 1e-15)
        {
            if (q[k] < 0) return false;
        }
        else
        {
            double r = q[k] / p[k];
            if (p[k] < 0)
            {
                if (r > t1) return false;
                if (r > t0) t0 = r;
            }
            else
            {
                if (r < t0) return false;
                if (r < t1) t1 = r;
            }
        }
    }
    return t0 <= t1;
}

// True iff the entire axis-aligned rectangle [x, x+w] x [y, y+h] lies inside ring (4 corners + center + open-interior edge check so concave notches never leak).
bool Leaf_RectInPoly(IList<Point2d> ring, double x, double y, double w, double h)
{
    if (ring == null || ring.Count < 3 || !Leaf_Finite(x) || !Leaf_Finite(y)
        || !Leaf_Finite(w) || !Leaf_Finite(h) || w <= 0 || h <= 0)
        return false;
    double x1 = x + w, y1 = y + h;
    double cx = x + w * 0.5, cy = y + h * 0.5;
    if (!Leaf_PointInPoly(ring, x, y) || !Leaf_PointInPoly(ring, x1, y)
        || !Leaf_PointInPoly(ring, x1, y1) || !Leaf_PointInPoly(ring, x, y1)
        || !Leaf_PointInPoly(ring, cx, cy))
        return false;
    // Also verify center is strictly inside (not on boundary) and no ring edge enters the open rectangle interior.
    double epsX = Math.Min(w * 0.25, 1e-7 * Math.Max(1.0, w));
    double epsY = Math.Min(h * 0.25, 1e-7 * Math.Max(1.0, h));
    double epsCenter = Math.Min(epsX, epsY);
    double ix0 = x + epsX, iy0 = y + epsY, ix1 = x1 - epsX, iy1 = y1 - epsY;
    int n = ring.Count;
    for (int i = 0, j = n - 1; i < n; j = i++)
    {
        double ax = ring[j].X, ay = ring[j].Y, bx = ring[i].X, by = ring[i].Y;
        if (Leaf_PointOnSeg(cx, cy, ax, ay, bx, by, epsCenter)) return false;
        if (ix0 < ix1 && iy0 < iy1 && Leaf_SegHitsOpenRect(ax, ay, bx, by, ix0, iy0, ix1, iy1))
            return false;
    }
    return true;
}

void Leaf_HeapSort2Key(int[] idx, double[] k1, double[] k2)
{
    int n = idx.Length;
    for (int start = (n - 2) / 2; start >= 0; start--)
    {
        int root = start;
        while (root * 2 + 1 < n)
        {
            int child = root * 2 + 1;
            int swap = root;
            int ia = idx[swap], ib = idx[child];
            if (k1[ia] < k1[ib] || (k1[ia] == k1[ib] && (k2[ia] < k2[ib] || (k2[ia] == k2[ib] && ia < ib))))
                swap = child;
            if (child + 1 < n)
            {
                int ic = idx[child + 1];
                int isw = idx[swap];
                if (k1[isw] < k1[ic] || (k1[isw] == k1[ic] && (k2[isw] < k2[ic] || (k2[isw] == k2[ic] && isw < ic))))
                    swap = child + 1;
            }
            if (swap == root) break;
            int t = idx[root]; idx[root] = idx[swap]; idx[swap] = t;
            root = swap;
        }
    }
    for (int end = n - 1; end > 0; end--)
    {
        int t = idx[end]; idx[end] = idx[0]; idx[0] = t;
        int root = 0;
        while (root * 2 + 1 < end)
        {
            int child = root * 2 + 1;
            int swap = root;
            int ia = idx[swap], ib = idx[child];
            if (k1[ia] < k1[ib] || (k1[ia] == k1[ib] && (k2[ia] < k2[ib] || (k2[ia] == k2[ib] && ia < ib))))
                swap = child;
            if (child + 1 < end)
            {
                int ic = idx[child + 1];
                int isw = idx[swap];
                if (k1[isw] < k1[ic] || (k1[isw] == k1[ic] && (k2[isw] < k2[ic] || (k2[isw] == k2[ic] && isw < ic))))
                    swap = child + 1;
            }
            if (swap == root) break;
            int tmp = idx[root]; idx[root] = idx[swap]; idx[swap] = tmp;
            root = swap;
        }
    }
}

// CCW convex hull (Andrew's monotone chain, O(N log N), deduplicated, no duplicate end vertex).
List<Point2d> Leaf_ConvexHull(IList<Point2d> pts)
{
    var empty = new List<Point2d>();
    if (pts == null || pts.Count == 0) return empty;
    var fx = new List<double>();
    var fy = new List<double>();
    for (int i = 0; i < pts.Count; i++)
    {
        double px = pts[i].X, py = pts[i].Y;
        if (Leaf_Finite(px) && Leaf_Finite(py)) { fx.Add(px); fy.Add(py); }
    }
    int n = fx.Count;
    if (n == 0) return empty;
    var xs = fx.ToArray();
    var ys = fy.ToArray();
    var order = new int[n];
    for (int i = 0; i < n; i++) order[i] = i;
    if (n > 1) Leaf_HeapSort2Key(order, xs, ys);
    var ux = new List<double>();
    var uy = new List<double>();
    for (int i = 0; i < n; i++)
    {
        double px = xs[order[i]], py = ys[order[i]];
        if (ux.Count > 0 && Math.Abs(px - ux[ux.Count - 1]) <= 1e-12 && Math.Abs(py - uy[uy.Count - 1]) <= 1e-12)
            continue;
        ux.Add(px);
        uy.Add(py);
    }
    int m = ux.Count;
    if (m <= 2)
    {
        var small = new List<Point2d>();
        for (int i = 0; i < m; i++) small.Add(new Point2d(ux[i], uy[i]));
        return small;
    }
    var hx = new double[2 * m];
    var hy = new double[2 * m];
    int k = 0;
    for (int i = 0; i < m; i++)
    {
        while (k >= 2 && (hx[k - 1] - hx[k - 2]) * (uy[i] - hy[k - 2]) - (hy[k - 1] - hy[k - 2]) * (ux[i] - hx[k - 2]) <= 1e-12)
            k--;
        hx[k] = ux[i]; hy[k] = uy[i]; k++;
    }
    int lower = k + 1;
    for (int i = m - 2; i >= 0; i--)
    {
        while (k >= lower && (hx[k - 1] - hx[k - 2]) * (uy[i] - hy[k - 2]) - (hy[k - 1] - hy[k - 2]) * (ux[i] - hx[k - 2]) <= 1e-12)
            k--;
        hx[k] = ux[i]; hy[k] = uy[i]; k++;
    }
    var hull = new List<Point2d>(k - 1);
    for (int i = 0; i < k - 1; i++) hull.Add(new Point2d(hx[i], hy[i]));
    return hull;
}

// Sutherland-Hodgman half-plane clip keeping points p where (p - pt) dot inwardNormal >= 0.
List<Point2d> Leaf_ClipHalfPlane(IList<Point2d> poly, Point2d pt, Vector2d inwardNormal)
{
    var res = new List<Point2d>();
    if (poly == null || poly.Count == 0) return res;
    double nlen = Math.Sqrt(inwardNormal.X * inwardNormal.X + inwardNormal.Y * inwardNormal.Y);
    if (!Leaf_Finite(nlen) || nlen <= 1e-12)
    {
        for (int i = 0; i < poly.Count; i++) res.Add(poly[i]);
        return res;
    }
    double nx = inwardNormal.X / nlen, ny = inwardNormal.Y / nlen;
    int n = poly.Count;
    double eps = 1e-10;
    for (int i = 0; i < n; i++)
    {
        Point2d a = poly[i];
        Point2d b = poly[(i + 1) % n];
        double da = (a.X - pt.X) * nx + (a.Y - pt.Y) * ny;
        double db = (b.X - pt.X) * nx + (b.Y - pt.Y) * ny;
        bool inA = da >= -eps;
        bool inB = db >= -eps;
        if (inA && inB)
        {
            res.Add(b);
        }
        else if (inA && !inB)
        {
            double denom = da - db;
            if (Math.Abs(denom) > 1e-15)
            {
                double t = da / denom;
                res.Add(new Point2d(a.X + t * (b.X - a.X), a.Y + t * (b.Y - a.Y)));
            }
        }
        else if (!inA && inB)
        {
            double denom = da - db;
            if (Math.Abs(denom) > 1e-15)
            {
                double t = da / denom;
                res.Add(new Point2d(a.X + t * (b.X - a.X), a.Y + t * (b.Y - a.Y)));
            }
            res.Add(b);
        }
    }
    var clean = new List<Point2d>(res.Count);
    for (int i = 0; i < res.Count; i++)
    {
        Point2d p = res[i];
        if (clean.Count > 0)
        {
            Point2d prev = clean[clean.Count - 1];
            if (Math.Abs(p.X - prev.X) <= 1e-9 && Math.Abs(p.Y - prev.Y) <= 1e-9) continue;
        }
        clean.Add(p);
    }
    if (clean.Count > 1)
    {
        Point2d first = clean[0], last = clean[clean.Count - 1];
        if (Math.Abs(first.X - last.X) <= 1e-9 && Math.Abs(first.Y - last.Y) <= 1e-9)
            clean.RemoveAt(clean.Count - 1);
    }
    return clean.Count >= 3 ? clean : new List<Point2d>();
}

// Signed offset of a convex polygon: margin > 0 expands outward with miter clamping (beveled above miterLimit * margin); margin < 0 contracts via half-plane clipping.
List<Point2d> Leaf_OffsetConvex(IList<Point2d> hull, double margin, double miterLimit = 3.0)
{
    if (hull == null || hull.Count < 3 || !Leaf_Finite(margin)) return new List<Point2d>();
    int n = hull.Count;
    var ring = new List<Point2d>(n);
    for (int i = 0; i < n; i++) ring.Add(hull[i]);
    double twiceArea = 0;
    for (int i = 0; i < n; i++)
    {
        Point2d a = ring[i], b = ring[(i + 1) % n];
        twiceArea += a.X * b.Y - b.X * a.Y;
    }
    if (twiceArea < 0) ring.Reverse();
    if (Math.Abs(margin) <= 1e-12) return ring;
    if (margin < 0)
    {
        double inset = -margin;
        List<Point2d> cur = ring;
        for (int i = 0; i < n && cur.Count >= 3; i++)
        {
            Point2d a = ring[i], b = ring[(i + 1) % n];
            double dx = b.X - a.X, dy = b.Y - a.Y;
            double len = Math.Sqrt(dx * dx + dy * dy);
            if (len <= 1e-12) continue;
            double inx = -dy / len, iny = dx / len;
            cur = Leaf_ClipHalfPlane(cur, new Point2d(a.X + inset * inx, a.Y + inset * iny), new Vector2d(inx, iny));
        }
        return cur;
    }
    double limit = Leaf_Finite(miterLimit) && miterLimit >= 1.0 ? miterLimit : 3.0;
    double maxDist = limit * margin;
    var onx = new double[n];
    var ony = new double[n];
    var oc = new double[n];
    for (int i = 0; i < n; i++)
    {
        Point2d a = ring[i], b = ring[(i + 1) % n];
        double dx = b.X - a.X, dy = b.Y - a.Y;
        double len = Math.Sqrt(dx * dx + dy * dy);
        if (len <= 1e-12) return new List<Point2d>();
        // Outward normal for CCW polygon.
        onx[i] = dy / len;
        ony[i] = -dx / len;
        oc[i] = onx[i] * a.X + ony[i] * a.Y + margin;
    }
    var outPts = new List<Point2d>(n * 2);
    for (int i = 0; i < n; i++)
    {
        int prev = (i + n - 1) % n;
        double vx = ring[i].X, vy = ring[i].Y;
        double det = onx[prev] * ony[i] - onx[i] * ony[prev];
        bool bevel = false;
        double ix = 0, iy = 0;
        if (Math.Abs(det) > 1e-12)
        {
            ix = (oc[prev] * ony[i] - oc[i] * ony[prev]) / det;
            iy = (onx[prev] * oc[i] - onx[i] * oc[prev]) / det;
            double dist = Math.Sqrt((ix - vx) * (ix - vx) + (iy - vy) * (iy - vy));
            if (!Leaf_Finite(dist) || dist > maxDist) bevel = true;
        }
        else
        {
            bevel = true;
        }
        if (!bevel)
        {
            outPts.Add(new Point2d(ix, iy));
        }
        else
        {
            double bx = onx[prev] + onx[i], by = ony[prev] + ony[i];
            double blen = Math.Sqrt(bx * bx + by * by);
            if (blen > 1e-12)
            {
                bx /= blen; by /= blen;
                double bc = bx * vx + by * vy + maxDist;
                double d1 = onx[prev] * by - bx * ony[prev];
                double d2 = bx * ony[i] - onx[i] * by;
                if (Math.Abs(d1) > 1e-12)
                    outPts.Add(new Point2d((oc[prev] * by - bc * ony[prev]) / d1, (onx[prev] * bc - bx * oc[prev]) / d1));
                else
                    outPts.Add(new Point2d(vx + margin * onx[prev], vy + margin * ony[prev]));
                if (Math.Abs(d2) > 1e-12)
                    outPts.Add(new Point2d((bc * ony[i] - oc[i] * by) / d2, (bx * oc[i] - onx[i] * bc) / d2));
                else
                    outPts.Add(new Point2d(vx + margin * onx[i], vy + margin * ony[i]));
            }
            else
            {
                outPts.Add(new Point2d(vx + margin * onx[prev], vy + margin * ony[prev]));
                outPts.Add(new Point2d(vx + margin * onx[i], vy + margin * ony[i]));
            }
        }
    }
    return outPts;
}

// Fan-triangulated non-bowtie Solid fills for any convex polygon.
void Leaf_FillConvexPoly(Transaction tr, BlockTableRecord ms, IList<Point2d> poly, string layer, int aci)
{
    if (poly == null || poly.Count < 3) return;
    if (!string.IsNullOrEmpty(layer)) Leaf_EnsureLayer(tr, layer, aci > 0 ? aci : 7);
    Point3d p0 = new Point3d(poly[0].X, poly[0].Y, 0);
    for (int i = 1; i < poly.Count - 1; i++)
    {
        Ctx.Cancel.ThrowIfCancellationRequested();
        Point3d p1 = new Point3d(poly[i].X, poly[i].Y, 0);
        Point3d p2 = new Point3d(poly[i + 1].X, poly[i + 1].Y, 0);
        double area2 = Math.Abs((p1.X - p0.X) * (p2.Y - p0.Y) - (p2.X - p0.X) * (p1.Y - p0.Y));
        if (area2 <= 1e-12) continue;
        Leaf_Add(tr, ms, Leaf_Fill(p0, p1, p2, p2), layer, aci);
    }
}

// Uniform arc-length resampling along an open or closed polyline path; each entry is {x, y, tangentRad}.
List<double[]> Leaf_SamplePath(IList<Point2d> pts, bool closed, int count)
{
    var samples = new List<double[]>();
    if (pts == null || pts.Count == 0 || count <= 0) return samples;
    if (count > 100000) throw new ArgumentException("sample count exceeds 100000");
    if (pts.Count == 1)
    {
        for (int i = 0; i < count; i++) samples.Add(new double[] { pts[0].X, pts[0].Y, 0.0 });
        return samples;
    }
    int segCount = closed ? pts.Count : pts.Count - 1;
    var cum = new double[segCount + 1];
    cum[0] = 0.0;
    for (int i = 0; i < segCount; i++)
    {
        Point2d a = pts[i], b = pts[(i + 1) % pts.Count];
        double dx = b.X - a.X, dy = b.Y - a.Y;
        cum[i + 1] = cum[i] + Math.Sqrt(dx * dx + dy * dy);
    }
    double total = cum[segCount];
    if (!Leaf_Finite(total) || total <= 1e-12)
    {
        for (int i = 0; i < count; i++) samples.Add(new double[] { pts[0].X, pts[0].Y, 0.0 });
        return samples;
    }
    int seg = 0;
    for (int k = 0; k < count; k++)
    {
        double s = closed
            ? total * k / count
            : (count == 1 ? total * 0.5 : total * k / (count - 1));
        while (seg + 1 < segCount && cum[seg + 1] < s) seg++;
        Point2d a = pts[seg], b = pts[(seg + 1) % pts.Count];
        double segLen = cum[seg + 1] - cum[seg];
        double t = segLen > 1e-12 ? Math.Max(0.0, Math.Min(1.0, (s - cum[seg]) / segLen)) : 0.0;
        double dx = b.X - a.X, dy = b.Y - a.Y;
        double ang = (dx == 0 && dy == 0) ? 0.0 : Math.Atan2(dy, dx);
        samples.Add(new double[] { a.X + t * dx, a.Y + t * dy, ang });
    }
    return samples;
}

// Largest-remainder (Hamilton) integer allocation summing exactly to total.
List<int> Leaf_AllocateCounts(IList<double> weights, int total)
{
    var counts = new List<int>();
    if (weights == null || weights.Count == 0) return counts;
    int n = weights.Count;
    for (int i = 0; i < n; i++) counts.Add(0);
    if (total <= 0) return counts;
    var w = new double[n];
    double sumW = 0.0;
    for (int i = 0; i < n; i++)
    {
        double wi = weights[i];
        if (Leaf_Finite(wi) && wi > 0) { w[i] = wi; sumW += wi; }
    }
    if (!Leaf_Finite(sumW) || sumW <= 1e-15)
    {
        int baseC = total / n;
        int remC = total % n;
        for (int i = 0; i < n; i++) counts[i] = baseC + (i < remC ? 1 : 0);
        return counts;
    }
    var rem = new double[n];
    var used = new bool[n];
    int assigned = 0;
    for (int i = 0; i < n; i++)
    {
        double exact = w[i] * total / sumW;
        int fl = (int)Math.Floor(exact);
        counts[i] = fl;
        rem[i] = exact - fl;
        assigned += fl;
    }
    int left = total - assigned;
    while (left > 0)
    {
        Ctx.Cancel.ThrowIfCancellationRequested();
        int best = -1;
        double bestRem = -1.0;
        for (int i = 0; i < n; i++)
        {
            if (used[i]) continue;
            if (rem[i] > bestRem) { bestRem = rem[i]; best = i; }
        }
        if (best < 0)
        {
            for (int i = 0; i < n; i++) used[i] = false;
            continue;
        }
        used[best] = true;
        counts[best] = counts[best] + 1;
        left--;
    }
    return counts;
}

// Grid shelf packing of {w, h} sizes into cols columns with padding and guaranteed positive colGap/rowGap.
// Returns {x, y, w, h} non-overlapping padded cell boxes in row-major order.
List<double[]> Leaf_ShelfPack(IList<double[]> sizes, int cols, double pad, double colGap, double rowGap)
{
    var boxes = new List<double[]>();
    if (sizes == null || sizes.Count == 0) return boxes;
    int n = sizes.Count;
    int nCols = cols < 1 ? 1 : cols;
    int nRows = (n + nCols - 1) / nCols;
    double p = Leaf_Finite(pad) && pad >= 0 ? pad : 0.0;
    double cg = Leaf_Finite(colGap) && colGap > 0 ? colGap : (p > 0 ? p : 1e-3);
    double rg = Leaf_Finite(rowGap) && rowGap > 0 ? rowGap : (p > 0 ? p : 1e-3);
    var colW = new double[nCols];
    var rowH = new double[nRows];
    for (int i = 0; i < n; i++)
    {
        int r = i / nCols, c = i % nCols;
        double[] sz = sizes[i];
        double iw = (sz != null && sz.Length >= 1 && Leaf_Finite(sz[0]) && sz[0] > 0) ? sz[0] : 1.0;
        double ih = (sz != null && sz.Length >= 2 && Leaf_Finite(sz[1]) && sz[1] > 0) ? sz[1] : 1.0;
        double cw = iw + 2.0 * p;
        double ch = ih + 2.0 * p;
        if (cw > colW[c]) colW[c] = cw;
        if (ch > rowH[r]) rowH[r] = ch;
    }
    var colX = new double[nCols];
    for (int c = 1; c < nCols; c++) colX[c] = colX[c - 1] + colW[c - 1] + cg;
    var rowY = new double[nRows];
    for (int r = 1; r < nRows; r++) rowY[r] = rowY[r - 1] + rowH[r - 1] + rg;
    for (int i = 0; i < n; i++)
    {
        int r = i / nCols, c = i % nCols;
        boxes.Add(new double[] { colX[c], rowY[r], colW[c], rowH[r] });
    }
    return boxes;
}

// Skyline gravity drop physics for {x0, y0, x1, y1} boxes onto baselineY with vertical gap >= 0.
// Returns {newBottomY, dy} per input box in original index order, with dy <= 0 strictly downward.
List<double[]> Leaf_DropGravity(IList<double[]> boxes, double baselineY, double gap = 0)
{
    var result = new List<double[]>();
    if (boxes == null || boxes.Count == 0 || !Leaf_Finite(baselineY)) return result;
    int n = boxes.Count;
    double g = Leaf_Finite(gap) && gap >= 0 ? gap : 0.0;
    var bx0 = new double[n];
    var by0 = new double[n];
    var bx1 = new double[n];
    var by1 = new double[n];
    var order = new int[n];
    for (int i = 0; i < n; i++)
    {
        double[] b = boxes[i];
        if (b == null || b.Length < 4 || !Leaf_Finite(b[0]) || !Leaf_Finite(b[1]) || !Leaf_Finite(b[2]) || !Leaf_Finite(b[3]))
        {
            bx0[i] = 0; by0[i] = baselineY; bx1[i] = 0; by1[i] = baselineY;
        }
        else
        {
            bx0[i] = Math.Min(b[0], b[2]);
            bx1[i] = Math.Max(b[0], b[2]);
            by0[i] = Math.Min(b[1], b[3]);
            by1[i] = Math.Max(b[1], b[3]);
        }
        order[i] = i;
        result.Add(new double[] { by0[i], 0.0 });
    }
    if (n > 1) Leaf_HeapSort2Key(order, by0, bx0);
    var settledX0 = new double[n];
    var settledX1 = new double[n];
    var settledTop = new double[n];
    int settledCount = 0;
    for (int step = 0; step < n; step++)
    {
        Ctx.Cancel.ThrowIfCancellationRequested();
        int idx = order[step];
        double x0 = bx0[idx], y0 = by0[idx], x1 = bx1[idx], h = Math.Max(0.0, by1[idx] - y0);
        double restY = baselineY;
        for (int s = 0; s < settledCount; s++)
        {
            if (x0 < settledX1[s] - 1e-9 && x1 > settledX0[s] + 1e-9)
            {
                double cand = settledTop[s] + g;
                if (cand > restY) restY = cand;
            }
        }
        // Strictly downward: never push an object upward in +Y.
        if (restY > y0) restY = y0;
        double dy = restY - y0;
        result[idx] = new double[] { restY, dy };
        settledX0[settledCount] = x0;
        settledX1[settledCount] = x1;
        settledTop[settledCount] = restY + h;
        settledCount++;
    }
    return result;
}

double Leaf_PtDist(IList<Point2d> pts, int i, int j, bool manhattan)
{
    double dx = Math.Abs(pts[i].X - pts[j].X);
    double dy = Math.Abs(pts[i].Y - pts[j].Y);
    return manhattan ? (dx + dy) : Math.Sqrt(dx * dx + dy * dy);
}

// Greedy nearest-neighbor tour with optional 2-opt refinement (Euclidean or Manhattan L1).
List<int> Leaf_OrderNearest(IList<Point2d> pts, bool twoOpt = true, bool manhattan = false)
{
    var tour = new List<int>();
    if (pts == null || pts.Count == 0) return tour;
    int n = pts.Count;
    if (n <= 2)
    {
        for (int i = 0; i < n; i++) tour.Add(i);
        return tour;
    }
    int start = 0;
    for (int i = 1; i < n; i++)
    {
        if (pts[i].X < pts[start].X || (pts[i].X == pts[start].X && pts[i].Y < pts[start].Y))
            start = i;
    }
    var visited = new bool[n];
    var seq = new int[n];
    seq[0] = start;
    visited[start] = true;
    for (int step = 1; step < n; step++)
    {
        Ctx.Cancel.ThrowIfCancellationRequested();
        int cur = seq[step - 1];
        int best = -1;
        double bestD = double.PositiveInfinity;
        for (int j = 0; j < n; j++)
        {
            if (visited[j]) continue;
            double d = Leaf_PtDist(pts, cur, j, manhattan);
            if (d < bestD) { bestD = d; best = j; }
        }
        seq[step] = best;
        visited[best] = true;
    }
    if (twoOpt && n >= 4)
    {
        for (int pass = 0; pass < 100; pass++)
        {
            Ctx.Cancel.ThrowIfCancellationRequested();
            bool improved = false;
            for (int i = 0; i < n - 1; i++)
            {
                Ctx.Cancel.ThrowIfCancellationRequested();
                int a = seq[i], b = seq[i + 1];
                for (int j = i + 2; j < n; j++)
                {
                    if (i == 0 && j == n - 1) continue;
                    int c = seq[j], d = seq[(j + 1) % n];
                    double before = Leaf_PtDist(pts, a, b, manhattan) + Leaf_PtDist(pts, c, d, manhattan);
                    double after = Leaf_PtDist(pts, a, c, manhattan) + Leaf_PtDist(pts, b, d, manhattan);
                    if (after + 1e-9 < before)
                    {
                        int lo = i + 1, hi = j;
                        while (lo < hi) { int tmp = seq[lo]; seq[lo] = seq[hi]; seq[hi] = tmp; lo++; hi--; }
                        improved = true;
                        b = seq[i + 1];
                    }
                }
            }
            if (!improved) break;
        }
    }
    for (int i = 0; i < n; i++) tour.Add(seq[i]);
    return tour;
}

// Exact maximum uniform scale inscribing a srcW x srcH rectangle centered at the centroid of an equilateral triangle of side triSide.
double Leaf_FitInTriangleScale(double srcW, double srcH, double triSide)
{
    if (!Leaf_Finite(srcW) || !Leaf_Finite(srcH) || !Leaf_Finite(triSide) || triSide <= 0) return 0.0;
    double w = srcW > 0 ? srcW : 0.0;
    double h = srcH > 0 ? srcH : 0.0;
    if (w <= 0 && h <= 0) return 0.0;
    double sqrt3 = Math.Sqrt(3.0);
    if (h <= 0) return (2.0 * triSide) / (3.0 * w);
    if (w <= 0) return triSide / (sqrt3 * h);
    double sBase = triSide / (sqrt3 * h);
    double sSides = (2.0 * triSide) / (3.0 * (w + h / sqrt3));
    return Math.Min(sBase, sSides);
}
`;

/** One line per public piece: signature, then purpose. Static text, sent in the cached system prompt. */
export const LEAF_STD_SIGNATURES = `Transaction Leaf_Begin(): starts one transaction; use as using (var tr = Leaf_Begin()) { ...; tr.Commit(); } inside a method.
BlockTableRecord Leaf_ModelSpace(Transaction tr, bool write): model space through tr, ForWrite when write is true, else ForRead.
void Leaf_EnsureLayer(Transaction tr, string name, int aci = 7): creates the layer with that ACI color (1..255, clamped to 7 if out of range) if missing.
ObjectId Leaf_Add(Transaction tr, BlockTableRecord ms, Entity e, string layer, int aci = 0): SetDatabaseDefaults (preserving caller-set DBText.Height, MText.TextHeight/Width, and Polyline segment widths), ensures and sets layer, ACI color when aci > 0, appends to model space.
Polyline Leaf_Poly(IList<Point2d> pts, bool closed): polyline through the points.
Polyline Leaf_Rect(double x, double y, double w, double h): closed rectangle, lower-left corner (x, y).
Circle Leaf_Circle(double x, double y, double r): circle at (x, y).
Line Leaf_Line(double x1, double y1, double x2, double y2): straight line.
DBText Leaf_Text(string s, double x, double y, double h): single-line text at (x, y).
MText Leaf_MText(string s, double x, double y, double h, double width = 0): multiline text, top-left (x, y); width > 0 wraps.
string Leaf_Label(Transaction tr, BlockTableRecord ms, string text, double x, double y, double height, string layer = null, double rotation = 0, double width = 0, int color = 256, double z = 0, bool center = false): appends one label at the supplied anchor (center=true for estimated centering) in your transaction and returns its handle (rotation in degrees). Leaf_Text and Leaf_MText only construct entities. Caller commits and disposes.
string Leaf_LabelCell(Transaction tr, BlockTableRecord ms, string prefix, int number, double x, double y, double cellWidth, double cellHeight, double textHeight, string layer, int digits = 2, double rotation = 0): appends one zero-padded numbered label approximately centered in the cell in your transaction and returns its handle. Caller commits and disposes.
Solid Leaf_Fill(Point3d a, Point3d b, Point3d c, Point3d d): solid fill of 4 corners in perimeter order (handles the Z order); keep an outline too.
Entity Leaf_ByHandle(Transaction tr, BlockTableRecord ms, string handle): model-space entity with that handle (e.g. a picked handle), ForRead; null if absent.
List<T> Leaf_Each<T>(Transaction tr, BlockTableRecord ms, string layer = null) where T : class: every model-space entity of type T (e.g. Polyline), ForRead, optionally on one layer; safe to add or erase while looping the list; honors Ctx.Cancel.
List<string> Leaf_Move(Transaction tr, BlockTableRecord ms, IList<string> ids, double dx, double dy, double dz = 0, bool copy = false): moves unique handles in place in your transaction and returns their canonical handles in request order. AutoCAD rejects copy=true. Caller commits and disposes.
int Leaf_MoveClosedByLayer(Transaction tr, BlockTableRecord ms, string layer, double dx, double dy, double dz = 0, bool copy = false): moves only closed polylines on the named layer in your transaction and returns the count. AutoCAD rejects copy=true. Caller commits and disposes.
Point2d Leaf_PointArg(string name): an [x, y] array argument (x-leaf-point input) as a point (a local inside a method only).
double Leaf_Num(string name, double fallback): number argument or fallback.
int Leaf_Int(string name, int fallback): whole-number argument or fallback.
string Leaf_Str(string name, string fallback): string argument or fallback.
Point2d Leaf_Center(Entity e): bounding-box center (a local inside a method only).
List<double[]> Leaf_Offset(IList<double[]> points, double distance): one simple straight-edged closed ring of [x,y] vertices, without repeating the first vertex. Negative contracts, positive expands convex rings. For splits use Leaf_OffsetPieces.
List<List<double[]>> Leaf_OffsetPieces(IList<double[]> points, double distance): same signed offset, returns all closed rings without drawing. Empty offsets throw.
double Leaf_Setback(Transaction tr, BlockTableRecord ms, string sourceLayer, double distance, string outLayer): inset one simple closed straight-edged XY roof by a positive distance. Draw every closed piece on outLayer and return total area in square drawing units. Optionally pass a sixth List<double> pieceAreas to append each area in drawing order. Leaves the roof unchanged. Caller commits and disposes.
double Leaf_Area(Polyline p): enclosed area, always positive.
List<Point2d> Leaf_RectGrid(Transaction tr, BlockTableRecord ms, string layer, double inset, double width, double height, int maxCells = 1000, double gap = 0): read-only. Pass actual module dimensions and a nonnegative gap between neighbors only. Returns whole-cell lower-left corners in row-major order inside one closed axis-aligned rectangular lightweight polyline on layer. Inset >= 0. Rejects invalid geometry, zero fit or over maxCells (1 to 100000).
List<Point2d> Leaf_Grid(double x, double y, int rows, int cols, double dx, double dy): rows x cols points from (x, y), row-major (a local inside a method only).
bool Leaf_TryBounds(Entity e, out Extents3d ext): safe GeometricExtents wrapper catching eNullExtents, inverted bounds, and non-finite coordinates.
bool Leaf_TryBox(Entity e, out double x0, out double y0, out double x1, out double y1): safe 2D plan bounding box (x0, y0, x1, y1).
HashSet<string> Leaf_LockedLayers(Transaction tr): case-insensitive (OrdinalIgnoreCase) set of all locked layer names in the drawing.
List<Entity> Leaf_UnlockedEntities(Transaction tr, BlockTableRecord ms, IList<string> skipLayerPrefixes = null): snapshot of unlocked non-erased model-space entities, excluding case-insensitive layer prefixes; honors Ctx.Cancel.
bool Leaf_DrawingBounds(Transaction tr, BlockTableRecord ms, out double x0, out double y0, out double x1, out double y1, bool skipLocked = false, IList<string> skipLayerPrefixes = null): reliable off-origin 2D extents across model space.
bool Leaf_Translate(Entity e, double dx, double dy, double dz = 0): O(1) direct in-place translation (upgrades open safely inside try/catch).
bool Leaf_Place(Entity e, Point2d target, double angleRad = 0, double scale = 1): O(1) direct placement moving bounding-box center to target with right-to-left Displacement*Rotation*Scaling*Displacement(-center).
Entity Leaf_CopyEntity(Entity src, Matrix3d xform, bool mirrorX = false, double mirrorAxisX = 0): safe non-clone copy for Line, Circle, Arc, Polyline (per-vertex widths + Elevation + flipped bulges, never ConstantWidth getter), 6-arg Ellipse, DBText, MText (upright and width-anchored on mirror), BlockReference (orthonormal local-axis transform preserving scale signs, copying Normal; AttributeReference children are not cloned), DBPoint. When mirrorX is true, reflects across x = mirrorAxisX in source coordinates BEFORE applying xform (pass source centroid X, never destination X).
Entity Leaf_CopyPlace(Entity src, Point2d srcPivot, Point2d dstPivot, double angleRad = 0, double scale = 1, bool mirrorX = false): safe non-clone copy moving srcPivot to dstPivot with optional horizontal reflection across srcPivot.X, uniform scale, and rotation (radians); eliminates hand-rolled Matrix3d chains.
bool Leaf_PointInPoly(IList<Point2d> ring, double x, double y): boundary-inclusive point-in-polygon test for convex or concave rings.
bool Leaf_RectInPoly(IList<Point2d> ring, double x, double y, double w, double h): true iff the full rectangle [x,x+w]x[y,y+h] stays inside ring (4 corners + center + open-interior edge check; concave notches never leak).
List<Point2d> Leaf_ConvexHull(IList<Point2d> pts): CCW convex hull without duplicate closing vertex.
List<Point2d> Leaf_OffsetConvex(IList<Point2d> hull, double margin, double miterLimit = 3.0): signed offset of a convex polygon (outward with miter bevel clamp, inward via half-plane clip).
List<Point2d> Leaf_ClipHalfPlane(IList<Point2d> poly, Point2d pt, Vector2d inwardNormal): Sutherland-Hodgman half-plane clip keeping (p - pt) dot inwardNormal >= 0.
void Leaf_FillConvexPoly(Transaction tr, BlockTableRecord ms, IList<Point2d> poly, string layer, int aci): fan-triangulated non-bowtie Solid fills for a convex polygon.
List<double[]> Leaf_SamplePath(IList<Point2d> pts, bool closed, int count): uniform arc-length resampling returning {x, y, tangentRad} entries.
List<int> Leaf_AllocateCounts(IList<double> weights, int total): largest-remainder integer allocation summing to total.
List<double[]> Leaf_ShelfPack(IList<double[]> sizes, int cols, double pad, double colGap, double rowGap): grid shelf packing of {w, h} sizes returning {x, y, w, h} non-overlapping padded cells with guaranteed positive gaps.
List<double[]> Leaf_DropGravity(IList<double[]> boxes, double baselineY, double gap = 0): skyline gravity physics on {x0, y0, x1, y1} boxes returning {newBottomY, dy} with dy <= 0 strictly downward.
List<int> Leaf_OrderNearest(IList<Point2d> pts, bool twoOpt = true, bool manhattan = false): greedy nearest-neighbor + optional 2-opt tour (Euclidean or Manhattan L1).
double Leaf_FitInTriangleScale(double srcW, double srcH, double triSide): exact max uniform scale inscribing srcW x srcH centered at an equilateral triangle centroid.`;

const LEAF_STD_LOAD = `#load "${LEAF_STD_PATH}"`;
const LEAF_STD_LOAD_LINE = /^[ \t]*#load[ \t]+"lib\/leaf-std\.csx"[ \t]*\r?$/m;
const LEAF_CALL = /\bLeaf_[A-Za-z]/;
const LIB_NAME = /^[a-z0-9][a-z0-9-]*\.csx$/;

/**
 * Returns a copy of the package files with the vetted lib/leaf-std.csx (always overwriting a
 * model-supplied copy) and, when main.csx uses a Leaf_ piece without loading the library,
 * the #load line prepended as its first line. Pure; never mutates its input.
 */
export function withLeafStd(files: Record<string, string>): Record<string, string> {
  const out: Record<string, string> = { ...files };
  out[LEAF_STD_PATH] = LEAF_STD_CSX;
  const main = out["main.csx"];
  const usesLeaf = Object.entries(out).some(
    ([path, src]) => path !== LEAF_STD_PATH && path.endsWith(".csx") && typeof src === "string" && LEAF_CALL.test(src),
  );
  if (typeof main === "string" && usesLeaf && !LEAF_STD_LOAD_LINE.test(main)) {
    out["main.csx"] = `${LEAF_STD_LOAD}\n${main}`;
  }
  return out;
}

export function leafPiecesEnabled(env: NodeJS.ProcessEnv = process.env): boolean {
  return env.LEAF_BRANCH_PIECES !== "off";
}

/**
 * Applies withLeafStd to an untrusted Branch proposal ({ main_csx, lib, ... }). Anything that is
 * not plain data of the expected shape (a proxy, an accessor, a non-string source, a bad lib
 * name) is returned unchanged so the package validator refuses it with its usual diagnostic,
 * except that any model-supplied lib["leaf-std.csx"] key is always stripped.
 */
export function withLeafStdProposal(proposal: unknown): unknown {
  if (!leafPiecesEnabled()) return proposal;
  if (!isPlainData(proposal)) return proposal;
  const source = proposal as Record<string, unknown>;
  const main = source.main_csx;
  const lib = source.lib;
  if (typeof main !== "string" || !isPlainData(lib)) return proposal;
  const files: Record<string, string> = { "main.csx": main };
  for (const [name, text] of Object.entries(lib as Record<string, unknown>)) {
    if (!LIB_NAME.test(name) || typeof text !== "string") {
      if (Object.hasOwn(lib as Record<string, unknown>, "leaf-std.csx")) {
        const sanitizedLib = { ...(lib as Record<string, unknown>) };
        delete sanitizedLib["leaf-std.csx"];
        return { ...source, lib: sanitizedLib };
      }
      return proposal;
    }
    files[`lib/${name}`] = text;
  }
  const injected = withLeafStd(files);
  const nextLib: Record<string, string> = {};
  for (const [path, text] of Object.entries(injected)) {
    if (path.startsWith("lib/")) nextLib[path.slice(4)] = text;
  }
  return { ...source, main_csx: injected["main.csx"], lib: nextLib };
}

/** A non-array, non-proxy object whose own properties are all data properties (reading it runs no code). */
function isPlainData(value: unknown): boolean {
  if (value === null || typeof value !== "object" || Array.isArray(value) || types.isProxy(value)) return false;
  for (const descriptor of Object.values(Object.getOwnPropertyDescriptors(value))) {
    if (descriptor.get !== undefined || descriptor.set !== undefined) return false;
  }
  return true;
}

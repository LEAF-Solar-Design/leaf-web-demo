import { types } from "node:util";

/**
 * leaf-std: the vetted Branch (AutoCAD) pieces library. Every Branch package carries it as
 * lib/leaf-std.csx, so an authoring model composes tested pieces instead of writing raw
 * AutoCAD .NET each time. Every piece uses only api-allowlist.json APIs and compiles for
 * AutoCAD 2025 (.NET 8) and AutoCAD 2023 (.NET Framework 4.8): no records, ranges or newer BCL.
 * The C# text below must never contain a template placeholder opener or a backslash escape.
 */
export const LEAF_STD_PATH = "lib/leaf-std.csx";

export const LEAF_STD_CSX = `// leaf-std v2: vetted Leaf pieces for Branch tools. Studio overwrites this file on every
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

// Creates the layer with ACI color aci when it is missing; an existing layer is left as is.
void Leaf_EnsureLayer(Transaction tr, string name, int aci = 7)
{
    if (string.IsNullOrEmpty(name)) throw new ArgumentException("layer name is required");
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
ObjectId Leaf_Add(Transaction tr, BlockTableRecord ms, Entity e, string layer, int aci = 0)
{
    e.SetDatabaseDefaults(Ctx.Db);
    if (!string.IsNullOrEmpty(layer))
    {
        Leaf_EnsureLayer(tr, layer);
        e.Layer = layer;
    }
    if (aci > 0) e.Color = Color.FromColorIndex(ColorMethod.ByAci, (short)aci);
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

// Signed offset of one strictly convex ring. Work relative to the first vertex.
List<double[]> Leaf_Offset(IList<double[]> points, double distance)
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
        throw new ArgumentException("degenerate ring");
    int winding = twiceArea > 0 ? 1 : -1;
    var nx = new double[n];
    var ny = new double[n];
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
        // Every other vertex must be strictly inside this edge, excluding stars too.
        for (int k = 0; k < n; k++)
        {
            Ctx.Cancel.ThrowIfCancellationRequested();
            if (k == i || k == j) continue;
            double depth = nx[i] * (x[k] - x[i]) + ny[i] * (y[k] - y[i]);
            if (depth <= tol)
                throw new ArgumentException("expected a simple strictly convex ring");
        }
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
    if (distance == 0) return result;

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
    return result;
}

// Draw one inset and return only its area. The caller owns the transaction.
double Leaf_Setback(Transaction tr, BlockTableRecord ms, string sourceLayer, double distance, string outLayer)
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
    var vertices = new List<Point2d>();
    foreach (var p in Leaf_Offset(points, -distance))
    {
        Ctx.Cancel.ThrowIfCancellationRequested();
        vertices.Add(new Point2d(p[0], p[1]));
    }
    double original = Leaf_Area(roof);
    var inset = Leaf_Poly(vertices, true);
    double area = Leaf_Area(inset);
    if (!Leaf_Finite(original) || !Leaf_Finite(area) || area <= 0 || area >= original)
        throw new ArgumentException("invalid setback area");
    Leaf_Add(tr, ms, inset, outLayer);
    return area;
}

// Enclosed area of a polyline (always positive; open polylines are measured as if closed).
double Leaf_Area(Polyline p)
{
    return System.Math.Abs(p.Area);
}

// Read-only fit for one axis-aligned roof. Never infer a rectangular footprint from
// extents alone. Four alternating nonzero axis-aligned edges rule out backtracking.
List<Point2d> Leaf_RectGrid(Transaction tr, BlockTableRecord ms, string layer, double inset, double width, double height, int maxCells = 1000)
{
    if (string.IsNullOrWhiteSpace(layer) || !Leaf_Finite(inset) || inset < 0 ||
        !Leaf_Finite(width) || width <= 0 || !Leaf_Finite(height) || height <= 0 ||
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
        double bottom = y + r * height;
        if (bottom + height > top) break;
        for (int c = 0; ; c++)
        {
            double left = x + c * width;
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
`;

/** One line per public piece: signature, then purpose. Static text, sent in the cached system prompt. */
export const LEAF_STD_SIGNATURES = `Transaction Leaf_Begin(): starts one transaction; use as using (var tr = Leaf_Begin()) { ...; tr.Commit(); } inside a method.
BlockTableRecord Leaf_ModelSpace(Transaction tr, bool write): model space through tr, ForWrite when write is true, else ForRead.
void Leaf_EnsureLayer(Transaction tr, string name, int aci = 7): creates the layer with that ACI color if missing.
ObjectId Leaf_Add(Transaction tr, BlockTableRecord ms, Entity e, string layer, int aci = 0): SetDatabaseDefaults, ensures and sets layer, ACI color when aci > 0, appends to model space.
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
List<double[]> Leaf_Offset(IList<double[]> points, double distance): offsets one straight-edged convex closed ring of [x,y] vertices. Positive expands, negative contracts. Returns new vertices without drawing.
double Leaf_Setback(Transaction tr, BlockTableRecord ms, string sourceLayer, double distance, string outLayer): finds one closed convex straight-edged roof on sourceLayer, draws its inward setback on outLayer, and returns the new enclosed area in square drawing units. Pass a positive distance. Leaves the roof unchanged. Caller commits and disposes.
double Leaf_Area(Polyline p): enclosed area, always positive.
List<Point2d> Leaf_RectGrid(Transaction tr, BlockTableRecord ms, string layer, double inset, double width, double height, int maxCells = 1000): read-only. Returns whole-cell lower-left corners in row-major order inside one closed axis-aligned rectangular lightweight polyline on layer. Inset >= 0. Rejects invalid geometry, zero fit or over maxCells (1 to 100000).
List<Point2d> Leaf_Grid(double x, double y, int rows, int cols, double dx, double dy): rows x cols points from (x, y), row-major (a local inside a method only).`;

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
  if (typeof main === "string" && LEAF_CALL.test(main) && !LEAF_STD_LOAD_LINE.test(main)) {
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
 * name) is returned unchanged so the package validator refuses it with its usual diagnostic.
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
    if (!LIB_NAME.test(name) || typeof text !== "string") return proposal;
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

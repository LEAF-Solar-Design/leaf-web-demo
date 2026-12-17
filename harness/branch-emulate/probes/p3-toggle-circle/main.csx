using Autodesk.AutoCAD.DatabaseServices;
using Autodesk.AutoCAD.Geometry;
using Newtonsoft.Json.Linq;

// Parity probe P3 (cad-parity-20261216), the operator's case: a toggle Place action. The host calls this
// once per canvas click with "center" set to the clicked point; each call draws exactly one circle of the
// current "radius" on LEAF-PROBE.
const string layer = "LEAF-PROBE";
var at = (JArray)Ctx.Args["center"];
double x = (double)at[0], y = (double)at[1], z = at.Count > 2 ? (double)at[2] : 0;
double r = Ctx.Args.Value<double?>("radius") ?? 5;
using (var tr = Ctx.Db.TransactionManager.StartTransaction())
{
    var layers = (LayerTable)tr.GetObject(Ctx.Db.LayerTableId, OpenMode.ForRead);
    if (!layers.Has(layer))
    {
        layers.UpgradeOpen();
        var rec = new LayerTableRecord { Name = layer };
        layers.Add(rec);
        tr.AddNewlyCreatedDBObject(rec, true);
    }
    var bt = (BlockTable)tr.GetObject(Ctx.Db.BlockTableId, OpenMode.ForRead);
    var ms = (BlockTableRecord)tr.GetObject(bt[BlockTableRecord.ModelSpace], OpenMode.ForWrite);
    var circle = new Circle(new Point3d(x, y, z), Vector3d.ZAxis, r);
    circle.SetDatabaseDefaults(Ctx.Db);
    circle.Layer = layer;
    ms.AppendEntity(circle);
    tr.AddNewlyCreatedDBObject(circle, true);
    tr.Commit();
}
return new { center = new[] { x, y, z }, radius = r };

using Autodesk.AutoCAD.DatabaseServices;
using Autodesk.AutoCAD.Geometry;
using Newtonsoft.Json.Linq;

// Parity probe P2 (cad-parity-20261216): the three x-leaf-point shapes. One point entity per input on
// LEAF-PROBE at its full 3D position (a 2-item array sits at z = 0). The return value lists the three
// positions as [x, y, z] in input order, because a host snapshot may not report a point's z.
const string layer = "LEAF-PROBE";
var xy = (JArray)Ctx.Args["point_xy"];
var xyz = (JArray)Ctx.Args["point_xyz"];
var obj = (JObject)Ctx.Args["point_obj"];
var a = new Point3d((double)xy[0], (double)xy[1], xy.Count > 2 ? (double)xy[2] : 0);
var b = new Point3d((double)xyz[0], (double)xyz[1], (double)xyz[2]);
var c = new Point3d((double)obj["x"], (double)obj["y"], obj["z"] == null ? 0 : (double)obj["z"]);
var positions = new[] { a, b, c };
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
    foreach (var p in positions)
    {
        var point = new DBPoint(p);
        point.SetDatabaseDefaults(Ctx.Db);
        point.Layer = layer;
        ms.AppendEntity(point);
        tr.AddNewlyCreatedDBObject(point, true);
    }
    tr.Commit();
}
return new
{
    points = new[]
    {
        new[] { a.X, a.Y, a.Z },
        new[] { b.X, b.Y, b.Z },
        new[] { c.X, c.Y, c.Z },
    },
};

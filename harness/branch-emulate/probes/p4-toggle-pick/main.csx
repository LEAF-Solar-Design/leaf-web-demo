using Autodesk.AutoCAD.DatabaseServices;
using Autodesk.AutoCAD.Geometry;
using Newtonsoft.Json.Linq;

// Parity probe P4 (cad-parity-20261216): a toggle with only an x-leaf-pick input. Hosts are expected to
// refuse to arm it (rule M3: toggle_requires_point), so this body should never run. If a host does run it,
// it leaves one marker point at the origin on LEAF-PROBE so the comparer sees the host accepted it.
const string layer = "LEAF-PROBE";
string picked = Ctx.Args.Value<string>("curve") ?? "";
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
    var marker = new DBPoint(new Point3d(0, 0, 0));
    marker.SetDatabaseDefaults(Ctx.Db);
    marker.Layer = layer;
    ms.AppendEntity(marker);
    tr.AddNewlyCreatedDBObject(marker, true);
    tr.Commit();
}
return new { picked };

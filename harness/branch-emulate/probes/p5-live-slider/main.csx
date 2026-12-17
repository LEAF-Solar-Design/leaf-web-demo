using Autodesk.AutoCAD.DatabaseServices;
using Autodesk.AutoCAD.Geometry;
using Newtonsoft.Json.Linq;

// Parity probe P5 (cad-parity-20261216): live sliders. Each call draws exactly one closed width x height
// rectangle polyline on LEAF-PROBE with its lower-left corner at the origin; the host re-runs the live
// call when a slider moves.
const string layer = "LEAF-PROBE";
double w = Ctx.Args.Value<double?>("width") ?? 10, h = Ctx.Args.Value<double?>("height") ?? 5;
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
    var pl = new Polyline();
    pl.AddVertexAt(0, new Point2d(0, 0), 0, 0, 0);
    pl.AddVertexAt(1, new Point2d(w, 0), 0, 0, 0);
    pl.AddVertexAt(2, new Point2d(w, h), 0, 0, 0);
    pl.AddVertexAt(3, new Point2d(0, h), 0, 0, 0);
    pl.Closed = true;
    pl.SetDatabaseDefaults(Ctx.Db);
    pl.Layer = layer;
    ms.AppendEntity(pl);
    tr.AddNewlyCreatedDBObject(pl, true);
    tr.Commit();
}
return new { width = w, height = h };

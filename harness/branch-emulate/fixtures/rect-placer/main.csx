using Autodesk.AutoCAD.DatabaseServices;
using Autodesk.AutoCAD.Geometry;
using Newtonsoft.Json.Linq;

double w = Ctx.Args.Value<double?>("width") ?? 10, h = Ctx.Args.Value<double?>("height") ?? 5;
string layer = Ctx.Args.Value<string>("layer") ?? "RECTANGLES";
var at = (JArray)Ctx.Args["point"];
double x = (double)at[0], y = (double)at[1];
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
    pl.AddVertexAt(0, new Point2d(x, y), 0, 0, 0);
    pl.AddVertexAt(1, new Point2d(x + w, y), 0, 0, 0);
    pl.AddVertexAt(2, new Point2d(x + w, y + h), 0, 0, 0);
    pl.AddVertexAt(3, new Point2d(x, y + h), 0, 0, 0);
    pl.Closed = true;
    pl.SetDatabaseDefaults(Ctx.Db);
    pl.Layer = layer;
    ms.AppendEntity(pl);
    tr.AddNewlyCreatedDBObject(pl, true);
    tr.Commit();
}
return new { placed = 1, at = new[] { x, y } };

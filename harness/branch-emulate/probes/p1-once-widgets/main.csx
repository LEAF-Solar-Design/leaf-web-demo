using Autodesk.AutoCAD.DatabaseServices;
using Autodesk.AutoCAD.Geometry;
using Newtonsoft.Json.Linq;

// Parity probe P1 (cad-parity-20261216): every form widget, mode once. The only drawing is one line on
// LEAF-PROBE from (0,0,0) along +X whose length is the "length" number; the return value echoes every arg
// so a comparer can check the host passed each widget's value through unchanged.
const string layer = "LEAF-PROBE";
double length = Ctx.Args.Value<double?>("length") ?? 10;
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
    var line = new Line(new Point3d(0, 0, 0), new Point3d(length, 0, 0));
    line.SetDatabaseDefaults(Ctx.Db);
    line.Layer = layer;
    ms.AppendEntity(line);
    tr.AddNewlyCreatedDBObject(line, true);
    tr.Commit();
}
return Ctx.Args;

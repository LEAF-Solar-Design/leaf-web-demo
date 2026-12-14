using Autodesk.AutoCAD.DatabaseServices;
using Autodesk.AutoCAD.Geometry;
using Newtonsoft.Json.Linq;

// Build-time smoke for the emulator's linetype table: a tool reads the drawing's linetypes
// (seeded from the intake) and draws its setback with one the drawing defines.
string lt = Ctx.Args.Value<string>("linetype") ?? "DASHED";
bool dashed;
using (var tr = Ctx.Db.TransactionManager.StartTransaction())
{
    var bt = (BlockTable)tr.GetObject(Ctx.Db.BlockTableId, OpenMode.ForRead);
    var ms = (BlockTableRecord)tr.GetObject(bt[BlockTableRecord.ModelSpace], OpenMode.ForWrite);
    var pl = new Polyline();
    pl.AddVertexAt(0, new Point2d(2, 2), 0, 0, 0);
    pl.AddVertexAt(1, new Point2d(38, 2), 0, 0, 0);
    pl.AddVertexAt(2, new Point2d(38, 23), 0, 0, 0);
    pl.AddVertexAt(3, new Point2d(2, 23), 0, 0, 0);
    pl.Closed = true;
    pl.SetDatabaseDefaults(Ctx.Db);
    var lts = (LinetypeTable)tr.GetObject(Ctx.Db.LinetypeTableId, OpenMode.ForRead);
    dashed = lts.Has(lt);
    if (dashed) pl.Linetype = lt;
    ms.AppendEntity(pl);
    tr.AddNewlyCreatedDBObject(pl, true);
    tr.Commit();
}
return new { dashed, linetype = lt };

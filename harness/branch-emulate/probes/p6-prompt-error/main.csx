using System;
using Autodesk.AutoCAD.DatabaseServices;
using Autodesk.AutoCAD.Geometry;
using Newtonsoft.Json.Linq;

// Parity probe P6 (cad-parity-20261216): prompt then error. "shape" is a required keyword with no default,
// so the host has to ask for it (Ctx.Ed is identity-only under the API allowlist, so the package cannot
// prompt itself). With "fail" true the tool throws the known message below before touching the drawing;
// otherwise it draws one Line (0,0)-(10,0) or one Circle at the origin of radius 5 on LEAF-PROBE.
const string layer = "LEAF-PROBE";
const string failMessage = "probe-p6: fail requested";
string shape = Ctx.Args.Value<string>("shape");
bool fail = Ctx.Args.Value<bool?>("fail") ?? false;
if (shape != "Line" && shape != "Circle") throw new InvalidOperationException("probe-p6: shape must be Line or Circle");
if (fail) throw new InvalidOperationException(failMessage);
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
    Entity drawn = shape == "Line"
        ? (Entity)new Line(new Point3d(0, 0, 0), new Point3d(10, 0, 0))
        : new Circle(new Point3d(0, 0, 0), Vector3d.ZAxis, 5);
    drawn.SetDatabaseDefaults(Ctx.Db);
    drawn.Layer = layer;
    ms.AppendEntity(drawn);
    tr.AddNewlyCreatedDBObject(drawn, true);
    tr.Commit();
}
return new { shape, fail };

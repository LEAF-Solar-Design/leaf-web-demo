using System;
using System.Collections.Generic;
using Autodesk.AutoCAD.DatabaseServices;

var rows = new List<object>();
bool rejected = false;
using (var tr = Ctx.Db.TransactionManager.StartTransaction())
{
    var layers = (LayerTable)tr.GetObject(Ctx.Db.LayerTableId, OpenMode.ForRead);
    foreach (ObjectId id in layers)
    {
        var rec = (LayerTableRecord)tr.GetObject(id, OpenMode.ForRead);
        rows.Add(new { name = rec.Name, dependent = rec.Name.Contains("|") });
    }
    try
    {
        var bad = new LayerTableRecord { Name = "NEW|BAD" };
        layers.UpgradeOpen();
        layers.Add(bad);
        tr.AddNewlyCreatedDBObject(bad, true);
    }
    catch (Exception)
    {
        rejected = true;
    }
    tr.Abort();
}
return new { layers = rows, create_rejected = rejected };

using System;
using System.Collections.Generic;
using Autodesk.AutoCAD.DatabaseServices;

Dictionary<string,object> Edit()
{
    int edited = 0;
    using (var tr = Ctx.Db.TransactionManager.StartTransaction())
    {
        var table = (BlockTable)tr.GetObject(Ctx.Db.BlockTableId, OpenMode.ForRead);
        var model = (BlockTableRecord)tr.GetObject(table[BlockTableRecord.ModelSpace], OpenMode.ForRead);
        foreach (ObjectId id in model)
        {
            var block = tr.GetObject(id, OpenMode.ForRead) as BlockReference;
            if (block == null) continue;
            foreach (ObjectId attId in block.AttributeCollection)
            {
                var att = (AttributeReference)tr.GetObject(attId, OpenMode.ForWrite);
                if (att.Tag != "TAG") continue;
                att.TextString = "P-101";
                edited++;
            }
            break;
        }
        tr.Commit();
    }
    return new Dictionary<string,object> { ["edited"] = edited };
}
return Edit();

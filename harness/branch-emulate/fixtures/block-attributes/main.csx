using System;
using System.Collections.Generic;
using Autodesk.AutoCAD.DatabaseServices;
using Autodesk.AutoCAD.Geometry;

Dictionary<string,object> Verify()
{
    ObjectId reference;
    using (var tr = Ctx.Db.TransactionManager.StartTransaction())
    {
        var table = (BlockTable)tr.GetObject(Ctx.Db.BlockTableId, OpenMode.ForWrite);
        var model = (BlockTableRecord)tr.GetObject(table[BlockTableRecord.ModelSpace], OpenMode.ForWrite);
        var def = new BlockTableRecord { Name = "TestColumn" };
        var id = table.Add(def);
        tr.AddNewlyCreatedDBObject(def, true);
        def.Origin = new Point3d(1, 1, 0);
        var outline = new Polyline();
        outline.AddVertexAt(0, new Point2d(1, 1), 0, 0, 0);
        outline.AddVertexAt(1, new Point2d(3, 1), 0, 0, 0);
        outline.AddVertexAt(2, new Point2d(3, 2), 0, 0, 0);
        outline.Closed = true;
        def.AppendEntity(outline);
        tr.AddNewlyCreatedDBObject(outline, true);
        var block = new BlockReference(new Point3d(10, 20, 0), id)
        {
            Rotation = Math.PI / 2, ScaleFactors = new Scale3d(-2, 3, 1)
        };
        reference = model.AppendEntity(block);
        tr.AddNewlyCreatedDBObject(block, true);
        var source = new AttributeReference { Tag = "SOURCE_ID", TextString = "C1", Invisible = true };
        block.AttributeCollection.AppendAttribute(source);
        tr.AddNewlyCreatedDBObject(source, true);
        tr.Commit();
    }
    using (var tr = Ctx.Db.TransactionManager.StartTransaction())
    {
        var block = (BlockReference)tr.GetObject(reference, OpenMode.ForWrite);
        var other = new AttributeReference { Tag = "TEMP", TextString = "Discard" };
        block.AttributeCollection.AppendAttribute(other);
        tr.AddNewlyCreatedDBObject(other, true);
        if (block.AttributeCollection.Count != 2) throw new InvalidOperationException("Missing append");
        tr.Abort();
    }
    using (var tr = Ctx.Db.TransactionManager.StartTransaction())
    {
        var block = (BlockReference)tr.GetObject(reference, OpenMode.ForRead);
        if (block.AttributeCollection.Count != 1) throw new InvalidOperationException("Rollback failed");
        foreach (ObjectId id in block.AttributeCollection)
        {
            var source = (AttributeReference)tr.GetObject(id, OpenMode.ForRead);
            if (!source.Invisible || source.Tag != "SOURCE_ID" || source.TextString != "C1" || source.OwnerId != reference)
                throw new InvalidOperationException("Incorrect source attribute");
        }
        tr.Commit();
    }
    return new Dictionary<string,object> { ["verified"] = true };
}
return Verify();

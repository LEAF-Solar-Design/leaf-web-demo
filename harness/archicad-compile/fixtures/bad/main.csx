var outlines = new List<IReadOnlyList<Pt>> { new List<Pt> { new Pt(0, 0), new Pt(4, 0), new Pt(4, 3) } };
var ids = Ctx.Ac.CreateSlabs(outlines, 0.0, slabThickness);
return new { slabs = ids.Count };

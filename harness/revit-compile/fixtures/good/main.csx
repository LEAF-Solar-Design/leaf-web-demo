double w = Ctx.Args.Value<double?>("width") ?? 5, d = Ctx.Args.Value<double?>("depth") ?? 2;
var outlines = new List<IReadOnlyList<Pt>> { new List<Pt> { new Pt(0,0), new Pt(w,0), new Pt(w,d), new Pt(0,d) } };
var ids = Ctx.Rv.CreateFloors(outlines);
Ctx.Log("created " + ids.Count + " floor(s)");
return new { floors = ids.Count };

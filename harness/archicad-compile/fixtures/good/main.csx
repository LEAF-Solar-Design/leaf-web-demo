double w = Ctx.Args.Value<double?>("width") ?? 4.0, d = Ctx.Args.Value<double?>("depth") ?? 3.0;
var outline = new List<Pt> { new Pt(0, 0), new Pt(w, 0), new Pt(w, d), new Pt(0, d) };
var outlines = new List<IReadOnlyList<Pt>> { outline };
Ctx.Cancel.ThrowIfCancellationRequested();
var ids = Ctx.Ac.CreateSlabs(outlines, 0.0, 0.2);
Ctx.Log("created " + ids.Count + " slab(s)");
return new { slabs = ids.Count };

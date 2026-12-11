var ids = Ctx.Rv.CreateFloors(new List<IReadOnlyList<Pt>>(), thickness: floorThickness);
return new { floors = ids.Count };

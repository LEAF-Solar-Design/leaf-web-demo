var ids = Ctx.Rv.GetElements("ElectricalEquipment");
Ctx.Rv.ChangeType(new List<(ElementId, string, string)> { (ids[0], "Generic Transformer", "Unloaded Type") });
return new { swapped = 1 };

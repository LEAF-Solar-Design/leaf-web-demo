double kva = Ctx.Args.Value<double?>("kva") ?? 3600;
var ids = Ctx.Rv.GetElements("ElectricalEquipment");
var info = Ctx.Rv.GetEquipment(ids);
var xfmr = info.First(e => e.Family == "Generic Transformer");
var swbd = info.First(e => e.Family == "Generic Switchboard");
var rack = info.First(e => e.Name == "RACK-001");
var types = Ctx.Rv.ListTypes("ElectricalEquipment");
var spec = Ctx.Rv.GetSpecTable();
var xSpec = spec.First(r => (string?)r["spec_id"] == "XFMR-3600");
Ctx.Rv.ChangeType(new List<(ElementId, string, string)> {
    (xfmr.Id, "Generic Transformer", "Giga 3600kVA 24.9kV-415Y"),
    (swbd.Id, "Generic Switchboard", "Giga 5000A 415V 100kA") });
Ctx.Rv.SetParameters(new List<(ElementId, IReadOnlyDictionary<string, object>)>
{
    (xfmr.Id, new Dictionary<string, object> { ["Leaf kVA"] = Convert.ToDouble(xSpec["kva"]), ["Leaf Secondary V"] = 415, ["Leaf Impedance Pct"] = 5.75, ["Leaf Spec Id"] = "XFMR-3600" }),
    (swbd.Id, new Dictionary<string, object> { ["Leaf Rated Amps"] = 5000, ["Leaf SCCR kA"] = 100, ["Leaf Spec Id"] = "SWBD-5000", ["Leaf Fed From"] = "XFMR-1" }),
    (rack.Id, new Dictionary<string, object> { ["Leaf Load kW"] = 50.0, ["Leaf Critical"] = true }),
});
var rows = Ctx.Rv.GetParameters(new[] { xfmr.Id, swbd.Id, rack.Id }, new[] { "Leaf kVA", "Leaf Spec Id", "Leaf Fed From", "Leaf Critical", "Mark", "Leaf Missing" });
var after = Ctx.Rv.GetEquipment(new[] { xfmr.Id });
Ctx.Rv.ColorElements(new List<(ElementId, int, int, int)> { (xfmr.Id, 0, 160, 0), (swbd.Id, 220, 0, 0) });
var notes = Ctx.Rv.CreateTextNotes(new List<(Pt, string)> { (new Pt(14, 4), "SWBD-1 5000 A") });
return new {
    found = ids.Count, types = types.Count, specRows = spec.Count, nullCell = spec[0]["sccr_or_aic_ka"] is null,
    newType = after[0].Type,
    readKva = Convert.ToDouble(rows[0].Values["Leaf kVA"]),
    fedFrom = (string)rows[1].Values["Leaf Fed From"]!,
    critical = (bool)rows[2].Values["Leaf Critical"]!,
    mark = (string)rows[2].Values["Mark"]!,
    missingIsNull = rows[0].Values["Leaf Missing"] is null,
    notes = notes.Count };

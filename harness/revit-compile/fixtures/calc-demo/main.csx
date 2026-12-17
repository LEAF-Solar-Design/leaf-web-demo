double xk = Ctx.Args.Value<double?>("xfmrKva") ?? 3600;
var nodes = new List<Electrical.Node>();
for (int k = 1; k <= 4; k++)
{
    nodes.Add(new Electrical.Node($"X{k}", new string[0], 0, null, xk));
    nodes.Add(new Electrical.Node($"S{k}", new[] { $"X{k}" }, 0, 5000));
    nodes.Add(new Electrical.Node($"R{k}", new[] { $"S{k}" }, 0, 800));
}
var pairs = new[] { (1,2),(1,3),(1,4),(2,3),(2,4),(3,4) };
for (int i = 0; i < 24; i++) { var (a, b) = pairs[i % 6]; nodes.Add(new Electrical.Node($"RACK{i:00}", new[] { $"R{a}", $"R{b}" }, 50)); }
var loads = Electrical.RollUp(nodes).ToDictionary(n => n.Id);
var cases = Electrical.CheckSingleFailure(nodes, new[] { "X1", "X2", "X3", "X4" });
bool cycleRejected = false;
try { Electrical.RollUp(new[] { new Electrical.Node("A", new[] { "B" }, 1), new Electrical.Node("B", new[] { "A" }, 1) }); }
catch (ArgumentException) { cycleRejected = true; }
bool unknownRejected = false;
try { Electrical.RollUp(new[] { new Electrical.Node("A", new[] { "Z" }, 1) }); }
catch (ArgumentException) { unknownRejected = true; }
return new {
    fla = Electrical.KvaToAmps3Ph(3600, 415),
    rackAmps = Electrical.KwToAmps3Ph(50, 415, 0.95),
    iscInf = Electrical.FaultCurrentKa(3600, 415, 5.75),
    iscLowZ = Electrical.FaultCurrentKa(3600, 415, 4.5),
    isc500 = Electrical.FaultCurrentKa(3600, 415, 5.75, 500),
    r1Kw = loads["R1"].Kw, s1Amps = loads["S1"].Amps, x1Kw = loads["X1"].Kw, x1Pct = loads["X1"].PctOfRating,
    rackPct = loads["RACK00"].PctOfRating,
    failCases = cases.Count,
    x1FailWorstId = cases.First(c => c.FailedId == "X1").WorstId,
    x1FailWorstPct = cases.First(c => c.FailedId == "X1").WorstPct,
    allPass = cases.All(c => c.Pass),
    cycleRejected, unknownRejected };

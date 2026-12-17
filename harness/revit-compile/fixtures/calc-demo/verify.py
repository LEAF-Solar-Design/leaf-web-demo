"""Frozen acceptance for the Electrical calc engine (program studio-revit-electrical-20261216, slice C1).
Expected values are computed independently here from textbook formulas. Run from the repo root."""
import glob, json, math, subprocess, sys
P = "harness/revit-compile/Leaf.Revit.ScriptHost.csproj"
subprocess.run(["dotnet", "restore", P, "--locked-mode", "-v", "q"], check=True)
b = subprocess.run(["dotnet", "build", P, "-c", "Release", "--no-restore", "--no-self-contained", "-p:UseAppHost=false", "-v", "q"], capture_output=True, text=True)
if b.returncode: print(b.stdout[-4000:]); sys.exit("build failed")
dll = glob.glob("harness/revit-compile/bin/Release/net8.0/*/revit-check.dll")[0]
def run(args):
    out = subprocess.run(["dotnet", dll, "run", "harness/revit-compile/fixtures/calc-demo", "--emulate", *args], capture_output=True, text=True).stdout.strip().splitlines()
    return json.loads(out[-1])
def close(a, b, tol=1e-6): return a is not None and abs(a - b) <= tol * max(1.0, abs(b))
s3 = math.sqrt(3)
fla = 3600e3 / (s3 * 415)
exp = {
    "fla": fla, "rackAmps": 50e3 / (s3 * 415 * 0.95),
    "iscInf": fla / 0.0575 / 1000, "iscLowZ": fla / 0.045 / 1000,
    "isc500": fla / (0.0575 + 3600 / (500 * 1000)) / 1000,
    "r1Kw": 300.0, "s1Amps": 300e3 / (s3 * 415 * 0.95), "x1Kw": 300.0,
    "x1Pct": 100 * (300 / 0.95) / 3600,
}
d = run([])
assert d["ok"], d.get("diagnostics") or d.get("error")
r = d["returned"]
for k, v in exp.items():
    assert close(r[k], v), (k, r[k], v)
assert r["rackPct"] is None and r["failCases"] == 4 and r["allPass"] is True, r
# lose X1: the 12 racks on R1 move their 25 kW half onto R2/R3/R4 (+100 kW each) -> 400 kW on X2..X4
# worst is an RPP: 400 kW at 415 V pf 0.95 = 585.7 A on an 800 A RPP (73.2%), above the transformers (11.7%) and switchboards (11.7%)
assert r["x1FailWorstId"] in ("R2", "R3", "R4") and close(r["x1FailWorstPct"], 100 * (400e3 / (s3 * 415 * 0.95)) / 800), r
assert r["cycleRejected"] and r["unknownRejected"], r
# undersized transformers: 400 kVA -> normal 79%, loss of one skid 105% -> fail
with open("harness/revit-compile/fixtures/calc-demo/args-400.json", "w") as f: json.dump({"xfmrKva": 400}, f)
d2 = run(["harness/revit-compile/fixtures/calc-demo/args-400.json"])
r2 = d2["returned"]
assert close(r2["x1Pct"], 100 * (300 / 0.95) / 400) and r2["allPass"] is False and close(r2["x1FailWorstPct"], 100 * (400 / 0.95) / 400), r2
print("C1 verify OK")

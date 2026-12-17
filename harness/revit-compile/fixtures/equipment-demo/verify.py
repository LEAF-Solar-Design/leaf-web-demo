"""Frozen acceptance for the Revit equipment verbs (program studio-revit-electrical-20261216, slice H1).
Builds the checker, runs equipment-demo in the emulator and asserts the contract. Run from the repo root."""
import glob, json, subprocess, sys
P = "harness/revit-compile/Leaf.Revit.ScriptHost.csproj"
def run(*a):
    r = subprocess.run(list(a), capture_output=True, text=True)
    if r.returncode not in (0, 1):
        print(r.stdout[-3000:], r.stderr[-3000:]); sys.exit(f"command failed: {a}")
    return r
run("dotnet", "restore", P, "--locked-mode", "-v", "q")
b = subprocess.run(["dotnet", "build", P, "-c", "Release", "--no-restore", "--no-self-contained", "-p:UseAppHost=false", "-v", "q"], capture_output=True, text=True)
if b.returncode != 0: print(b.stdout[-4000:]); sys.exit("build failed")
dll = glob.glob("harness/revit-compile/bin/Release/net8.0/*/revit-check.dll")[0]
def line(*a):
    out = subprocess.run(["dotnet", dll, *a], capture_output=True, text=True).stdout.strip().splitlines()
    return json.loads(out[-1])
doc = line("run", "harness/revit-compile/fixtures/equipment-demo", "--emulate", "--seed", "harness/revit-compile/fixtures/equipment-demo/seed.json")
assert doc["ok"] and doc["decision"] == "compiled", doc.get("diagnostics") or doc.get("error")
r = doc["returned"]
assert r == {"found": 3, "types": 4, "specRows": 2, "nullCell": True, "newType": "Giga 3600kVA 24.9kV-415Y", "readKva": 3600.0, "fedFrom": "XFMR-1", "critical": True, "mark": "RACK-001", "missingIsNull": True, "notes": 1}, r
eq = [e for e in doc["elements"] if e["type"] == "ElectricalEquipment"]
assert len(eq) == 3, eq
x = next(e for e in eq if e["name"] == "XFMR-1")
assert x["family"] == "Generic Transformer" and x["typeName"] == "Giga 3600kVA 24.9kV-415Y", x
assert x["parameters"]["Leaf kVA"] == 3600 and x["parameters"]["Leaf Spec Id"] == "XFMR-3600", x
assert x["color"] == [0, 160, 0] and abs(x["height"] - 2.2) < 1e-9, x
bad_swap = line("run", "harness/revit-compile/fixtures/equipment-demo-badswap", "--emulate", "--seed", "harness/revit-compile/fixtures/equipment-demo/seed.json")
assert not bad_swap["ok"] and "not loaded" in json.dumps(bad_swap).lower(), bad_swap
assert len([e for e in doc["elements"] if e["type"] == "TextNote"]) == 1
for bad in ("good", "pieces-demo", "footprint-building"):
    d = line("run", f"harness/revit-compile/fixtures/{bad}", "--emulate") if bad != "footprint-building" else line("run", "harness/revit-compile/fixtures/footprint-building", "--emulate", "--seed", "harness/revit-compile/tests/footprint.json")
    assert d["ok"], (bad, d.get("error"))
neg = line("check", "harness/revit-compile/fixtures/bad")
assert not neg["ok"], "bad fixture must still fail"
print("H1 verify OK")

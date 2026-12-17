# Windows runner entry for the frozen H1 verify (needs the .NET 8 SDK). Exit code passes through.
python harness/revit-compile/fixtures/equipment-demo/verify.py
exit $LASTEXITCODE

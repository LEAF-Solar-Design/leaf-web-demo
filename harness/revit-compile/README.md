# Revit ScriptHost checker

`revit-check check <package-dir>` compiles `main.csx` and `lib/*.csx` against `Leaf.Revit.Sdk` and emits one JSON line. `revit-check run <package-dir> [args.json] --emulate [--seed seed.json]` runs against the bounded Studio emulator and includes elements, delta, fidelity and `revit_calls` in that line. Without `--emulate`, the SDK transport requires a Revit host.

The harness image builds the checker from `deploy/Dockerfile.harness` using locked NuGet restore and smoke checks both fixtures. To regenerate lock files, run `dotnet restore harness/revit-compile/Leaf.Revit.ScriptHost.csproj --use-lock-file --force-evaluate` and remove generated `obj/` and `bin/` directories afterward. Run checker tests with `python -P -m pytest harness/revit-compile/test_revit_check.py -q -p no:cacheprovider`.

# archicad-compile: the Archicad tool-package compile checker

V18 uses the shared Roslyn semantic allowlist in `harness/script-host-gate/ScriptHostGate.cs`.
It permits the host SDK, script helpers, JSON nodes, LINQ, generic collections and selected .NET types.
Only package libraries named `lib/<name>.csx` can load. External references are disabled.
A refusal returns `compile_failed` with a V18 diagnostic naming the file, line and denied symbol.
This static gate leaves OS isolation to a separate sandbox follow-up.
The emulator child still shares the harness UID and container.

`archicad-check` compiles a cad-tool-package (tool.json, main.csx, lib/*.csx) with Roslyn (.NET 8) against the Leaf Archicad SDK (`Sdk/Archicad.cs`), with globals `Ctx {Ac, Args, Log, Cancel}`, and refuses disk, network, process and reflection APIs (V18).
Protocol: `archicad-check check <pkgdir>` (or `run <pkgdir> [args.json]`) prints exactly one JSON line: `mode`, `tool`, `version`, `diagnostics[] {code,file,line,message}`, `ok`, `decision` (`compiled` or `compile_failed`), and `error` on a crash. Exit 0 compiled, 1 refused or failed, 2 usage.
Image: `deploy/Dockerfile.harness` stage `archicad-compile` (on the pinned `branch-compile` .NET SDK) runs `dotnet restore --locked-mode`, publishes self-contained linux-x64 to `/out/archicad/bin`, and self-tests both fixtures.
The harness stage copies it to `/opt/archicad-compile/bin` and sets `LEAF_ARCHICAD_COMPILE_BIN=/opt/archicad-compile/bin/archicad-check`.
Contract: `harness/src/vendor/mushy-author/agent/tools/branchCompileCheck.ts` with `host: "archicad"` writes the package to a temp dir, runs `check`, and parses the JSON line.
It accepts only exit 0 with `decision: "compiled"` and no diagnostics; exit 1 with `compile_failed` is a refusal carrying the diagnostics.
The tool name and version in the output must match the submitted tool.json, or the result is `bad_output`.
Lock files: regenerate with `dotnet restore harness/archicad-compile/Leaf.Archicad.ScriptHost.csproj --use-lock-file --force-evaluate`.
Test: `python -P -m pytest harness/archicad-compile/test_archicad_check.py -q` (locked restore, build, both fixtures; skips without dotnet).

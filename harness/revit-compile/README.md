# Revit ScriptHost checker

V18 uses the shared Roslyn semantic allowlist in `harness/script-host-gate/ScriptHostGate.cs`.
It permits the host SDK, script helpers, JSON nodes, LINQ, generic collections and selected .NET types.
Only package libraries named `lib/<name>.csx` can load. External references are disabled.
A refusal returns `compile_failed` with a V18 diagnostic naming the file, line and denied symbol.
This static gate leaves OS isolation to a separate sandbox follow-up.
The emulator child still shares the harness UID and container.

`revit-check check <package-dir>` compiles `main.csx` and `lib/*.csx` against `Leaf.Revit.Sdk` and emits one JSON line. `revit-check run <package-dir> [args.json] --emulate [--seed seed.json]` runs against the bounded Studio emulator and includes elements, delta, fidelity and `revit_calls` in that line. Without `--emulate`, the SDK transport requires a Revit host.

The harness image builds the checker from `deploy/Dockerfile.harness` using locked NuGet restore and smoke checks both fixtures. To regenerate lock files, run `dotnet restore harness/revit-compile/Leaf.Revit.ScriptHost.csproj --use-lock-file --force-evaluate` and remove generated `obj/` and `bin/` directories afterward.

## Equipment and annotations in Ctx.Rv

- `GetEquipment` reads up to 2000 existing electrical equipment instances per call (`Id`, `Name`, `Family`, `Type`, `Category`, `Level`). Studio tools work on equipment already in the drawing (no placement).
- `ListTypes` lists loaded family types for a category (for example `"ElectricalEquipment"`).
- `ChangeType` swaps up to 2000 existing elements per call to a loaded `(Family, Type)` pair; any unloaded type fails closed (`not loaded`) before any change.
- `GetSpecTable` reads the uploaded spec table (at most 64 columns and 5000 rows; empty table returns no rows).
- `SetParameters` and `GetParameters` accept up to 2000 items per call and 32 names per element. Names match `^[A-Za-z][A-Za-z0-9 _-]{0,63}$`. Each parameter keeps its original kind, a finite number, a string of up to 256 characters or a boolean. Reads return rows in input order with `null` for missing names.
- `ColorElements` sets the view color of existing elements using integer RGB channels from 0 to 255.
- `CreateTextNotes` places up to 500 notes per call with 1 to 256 characters each.

## Leaf Pieces v1 in the Revit checker

Each script gets one `Ctx.Leaf` sharing the transport, log, call count and cancellation token with `Ctx.Rv`.
Coordinates, dimensions, levels, offsets and movement use metres. Area uses square metres.
Arc angles increase counterclockwise in degrees. Seeds and snapshots use metres too.
Only a future native adapter should convert between metres and internal feet using
`UnitUtils` with `UnitTypeId.Meters`.

| Support | Verbs |
| --- | --- |
| Model lines | `draw.lwpolyline`, `draw.line`, `draw.circle`, `draw.arc`, `draw.region` (outline only) |
| Selection and edits | `select.by_kind`, `select.picked`, `entity.props`, `entity.move`, `entity.delete` |
| Host-free geometry | `geom.grid`, `geom.offset`, `geom.area`, `geom.center` |
| Unavailable | `layer.ensure`, `draw.text`, `place.insert`, `select.by_layer`, `entity.set` |
| Unavailable option | `draw.region` with fill |
| Revit specific | `revit.floor.create` creates physical floors. `revit.family.place` is reserved. |

Each chain is one logical ModelLine. A native adapter must map it to native curves.
Circles use 64 segments. Arcs use steps of at most 5.625 degrees.
Select by `line`, `lwpolyline`, `circle` or `arc`. Pass an ordered array of unique seed identifiers in drawing_seed.selectedIds to simulate picked elements.
Omit selectedIds for an empty selection. Unknown or duplicate identifiers fail before execution.
IDs are opaque strings. `Props["points"]` holds a list of LeafPoint records.
Layer `""` and color `256` are compatibility defaults. `styleAvailable=false` means
no style was measured. The checker rejects layer requests and nondefault colors.
Text and fills need a view. Move rejects copy because the transport omits new IDs.

`Draw.LwPolylines` and `Revit.Floor.CreateMany` batch creation. Writes take effect
immediately. A failed move can leave other targets moved. The checker offers no
cross-command rollback. Native transaction handling remains unverified.
Failures include `piece_error` with code, message and argument alongside the string error.

Run from the repository root with .NET 8 and an empty emulator drawing.

```powershell
$project = "harness/revit-compile/Leaf.Revit.ScriptHost.csproj"
dotnet restore $project --locked-mode
dotnet build $project -c Release --no-restore --no-self-contained -p:UseAppHost=false
$dll = "harness/revit-compile/bin/Release/net8.0/linux-x64/revit-check.dll"
dotnet $dll check harness/revit-compile/fixtures/pieces-demo
dotnet $dll run harness/revit-compile/fixtures/pieces-demo --emulate
```

Expect six floors and five model lines. Passing `{"probe_unsupported":true}` in
an args file before `--emulate` should fail with zero Revit calls.

After a Release build, run `node test/check_integration.mjs --revit` from web/ to verify selection and compare the checker output with the 3D preview fixture.

## Two-storey building preview

From the repository root, use the Release checker built above.

```powershell
$dll = "harness/revit-compile/bin/Release/net8.0/linux-x64/revit-check.dll"
dotnet $dll run harness/revit-compile/fixtures/footprint-building --emulate --seed harness/revit-compile/tests/footprint.json
```

The 10 m by 8 m seed produces two floors, eight walls, eight windows and a flat roof.
The script accepts one closed, simple polyline of 3 to 128 sides at least 2 m long.
Set `lowerHeight` and `upperHeight` between 2.4 and 100 m each. They default to 3.2 and 3 m.

- `Ctx.Rv.CreateFlatRoofs(outlines, level, thickness)` uses the roof underside as its reference plane. The roof extends upward from that level.
- `Ctx.Rv.CreateWindows(walls, width, height, sill)` centres one window on each host wall. The sill input is relative to the wall base. The snapshot reports the absolute sill elevation in `level`, plus `hostId`, `width`, `height` and the XY footprint.
- `Ctx.Rv.CreateDoors(walls, width, height)` centres one door at the base of each wall. The snapshot includes the same host and dimension fields as a window. The `footprint-entry` fixture replaces one ground-floor window with a 900 x 2100 mm door. It chooses the lowest wall midpoint by Y then X, rounded to micrometres.
- Windows require a positive sill. All openings need clearance above and on both sides. Each wall can host one opening. Delete openings before or together with their walls. Moving or copying hosted openings or their walls is unsupported.

This check measures simulated geometry. It cannot verify Revit family availability or native transactions.

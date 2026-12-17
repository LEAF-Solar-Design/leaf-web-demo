# CAD parity probes (program cad-parity-20261216)

A tool worked in Studio and failed in AutoCAD. These probes show whether Studio's AutoCAD emulator and real
AutoCAD produce the same drawing for the same user actions. Six small tool packages are driven by the same
event sequences in two places:

- **here (slice P1):** the Studio emulator (`harness/branch-emulate`, `run <pkg> <args.json> --seed <seed.json> --emulate`),
  driven by `run_emulator_probes.py`;
- **slice P2:** real AutoCAD on a pool laptop, replaying the same `sequences.json`.

A comparer then diffs the two receipt sets entity by entity. Every probe draws only on layer `LEAF-PROBE`.

## The probes

| Probe | Mode | What it covers |
| --- | --- | --- |
| `p1-once-widgets` | once | One field per widget: number, slider (number with min/max), integer, boolean, enum, string, layer, color, linetype. No `x-leaf-order`, so the host chooses the field order. Draws one line whose length is `length` and returns every arg echoed. |
| `p2-once-points` | once | Three `x-leaf-point` shapes: a 2-item array, a 3-item array, and an `{x, y, z}` object. One POINT per input, z included. Returns the three positions as `points: [[x, y, z], ...]`, because the emulator snapshot reports a point as `[x, y]`. |
| `p3-toggle-circle` | toggle | The operator's case: `x-leaf-ui {action: "Place", mode: "toggle", point_param: "center"}` plus `radius`. One circle per click. |
| `p4-toggle-pick` | toggle | A toggle whose only input is an `x-leaf-pick` curve. Expected to be refused under rule M3 (`toggle_requires_point`). Its sequence checks the refusal, not a run. |
| `p5-live-slider` | once | `width` and `height` sliders. One closed rectangle polyline at the origin per call. Slider changes re-run the live call. |
| `p6-prompt-error` | once | `shape` is a required keyword with no default, so the host must ask for it. With `fail: true` the tool throws `probe-p6: fail requested`, so the error code and message show. |

Every package passes `branch-emulate check`: V1 to V18 plus the API allowlist scan.

Deviations from the slice spec, each forced by the validator or the allowlist:

- **P3 radius:** the spec asks for minimum 0.1, but V15 refuses any non-integer number in `tool.json`, and both
  Branch's `PackageValidator` and Studio's `branchPackageSchema.ts` enforce it. The bound is `exclusiveMinimum: 0`.
- **P6 prompt:** `Ctx.Ed` is an identity-only type under the API allowlist, so a package cannot call
  `Editor.GetKeywords` and cannot raise the emulator's `prompt_required` itself. The prompt is a host prompt
  instead: a required parameter with no default. The runner raises `prompt_required` when a run lacks it, and
  answers it from the event's `prompts`. The same answers are always passed in `__prompts` too, so an Editor
  prompt inside the emulator (for example in a `--command` tool) is answered without waiting for input.

## Event sequences (`sequences.json`)

Each probe has an ordered list of events from the contract vocabulary:

| Event | JSON | Host behaviour in the runner |
| --- | --- | --- |
| `run(args)` | `{"op": "run", "args": {...}, "prompts"?: {...}}` | Merge `args` into the form, then run once. Adds a result, which becomes the live target. |
| `toggle_start(args)` | `{"op": "toggle_start", "args": {...}}` | Arm the toggle. Rule M3: this needs `x-leaf-ui.point_param` to name an `x-leaf-point` input. Otherwise the event is `rejected` with `toggle_requires_point`. |
| `click(point)` | `{"op": "click", "point": [x, y(, z)]}` | Run the armed toggle with `point_param` set to the point. Adds a result, which becomes the live target. |
| `args(values)` | `{"op": "args", "values": {...}}` | Merge `values` into the form. If there is a live target, re-run it in place: drop its entities from the seed, run with its args plus `values`, and record the new entities as that result's. |
| `toggle_stop` | `{"op": "toggle_stop"}` | Disarm the toggle. The last result stays the live target. |
| `undo` | `{"op": "undo"}` | Remove the latest result's entities, including all of its live re-runs. The previous result becomes the live target. |

Each probe also carries `expect` entries: per-event structural checks (status, code, counts per type, radii,
line lengths, point z, undo depth). `--self-check` evaluates them, and P2 can assert the same of AutoCAD. The key ones:

- **P3:** two circles of radius 5 and 9 just before the two undos, then 0 circles. Exercises L3, L4, L5 and L8.
- **P4:** refused with `toggle_requires_point`, or V7/V18 at check.
- **P5:** two rectangles before the undo and one after. Exercises L1, L2 and L8.
- **P6:** one success, then one `script_error` that carries the known message.

## Running

```
python harness/branch-emulate/probes/run_emulator_probes.py --self-check
python harness/branch-emulate/probes/run_emulator_probes.py --probe p3-toggle-circle --out D:/tmp/probes
python harness/branch-emulate/probes/run_emulator_probes.py --cli path/to/branch-emulate.dll   # skip the build
```

Requirements: Python 3.11 (standard library only) and a .NET 8 SDK on PATH.

The runner builds the emulator CLI once with `dotnet build harness/branch-emulate/BranchEmulate.csproj -c Release`,
bounded at 10 minutes. The build is framework-dependent for the host RID (`-r <rid> --self-contained false
-p:UseAppHost=false -nodeReuse:false`) and goes into `<out>/_cli`. The runner puts a `*` `.gitignore` in the
projects' `obj/` and `bin/` so a build leaves `git status` clean. Every emulator call then runs the built DLL
directly (`dotnet <out>/_cli/branch-emulate.dll run ...`, never `dotnet run`) as a separate process, bounded
at 60 seconds.

Every subprocess runs with stdin closed, and its output goes to temp files, not pipes. MSBuild nodes and the
compiler server outlive `dotnet build` and inherit its output handles, so reading a pipe to EOF can wait
minutes for them; an earlier version hung that way. On a timeout the runner kills the process tree, prints the
probe, the event and the last output lines, and fails that probe. Under `--self-check` the whole run, build
included, has a 300 s budget: no call starts once the budget is spent, and later probes fail fast. Each check
and each event prints one progress line (`probe P3 event 2/9 ...`), so a stall shows in a piped log. Prompt
answers always ride in `__prompts`, so no call can wait for interactive input.

Exit code: 0 means every check and expectation held. 1 means a probe failed or the host failed (build, launch,
timeout, unparseable output). 2 means an unknown `--probe`.

## Drawing state and the seed round trip

The runner owns the host-side state:

- the current `LEAF-PROBE` entities;
- the results and the entities each one created;
- the live target;
- the undo stack.

Before each run it writes the current entities as the emulator's `--seed`, using the key names from
`AutoCadEmulator.Seed`. Each entity gets a fresh hex handle, so the run's new objects never collide with seeded
ones. The emulator's `elements`/`delta` (created, updated, erased) are then folded back into the state.

Not every type round-trips, and each receipt names the gaps in `notes` rather than faking them:

- **CIRCLE:** seeds center and radius. z is lost: the snapshot reports the center as `[x, y]`.
- **LINE:** seeds start and end. z is lost the same way.
- **LWPOLYLINE:** seeds the reported outline and `closed`. Bulges and elevation are not reported.
- **POINT:** the emulator seed has no key for it. The runner keeps it in its own state, but later runs in that
  probe do not see it. P2 runs once, so this does not affect its receipt.

## Receipts

After every event the runner writes one receipt to `<out>/<probe>/<NN>-<op>.json`. The full list goes to
`<out>/<probe>/receipts.json` and a run summary to `<out>/summary.json`. The default `<out>` is
`harness/branch-emulate/probes/out/`, which gets a `*` `.gitignore` at runtime. Raw per-call args, seed and
emulator output go to `<out>/<probe>/_work/`.

```json
{
  "probe": "p3-toggle-circle",
  "event_index": 6,
  "event": {"op": "args", "values": {"radius": 9}},
  "entities": [
    {"type": "CIRCLE", "layer": "LEAF-PROBE", "center": [0.0, 0.0], "radius": 5.0},
    {"type": "CIRCLE", "layer": "LEAF-PROBE", "center": [20.0, 0.0], "radius": 9.0}
  ],
  "undo_depth": 2,
  "status": "ok"
}
```

- **`entities`:** every `LEAF-PROBE` entity after the event. Each has a DXF type name (`CIRCLE`, `LINE`,
  `LWPOLYLINE`, `POINT`), plus `center`/`radius`, `vertices` (and `closed`), and `z` where known. Geometry is
  rounded to 6 decimals, and the list is sorted so it can be diffed without handles.
- **`status`:** one of `ok`, `error`, `rejected`, `prompt_required`, `armed`, `disarmed`, `noop`.
- **Optional fields:** `code` (emulator error code, rule code or V rule), `message` (error log lines and
  diagnostics), `prompt`, `returned` (the tool's return value) and `notes`.

Slice P2 writes the same receipt shape from real AutoCAD for the same `sequences.json`, and the comparer diffs
`entities` per `(probe, event_index)`.

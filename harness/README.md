# leaf-tenant-author-harness

The Leaf web-CAD harness turns a tenant's request into a tool package.
See the [harness contract](contract/HARNESS-CONTRACT.md).

## Quick start

From the repository root, use Node.js 22.12 or later.

```bash
cd harness
npm ci
npm test
npm run typecheck
```

`npm test` runs Vitest over the suites in `test/`:

- `modelRoute.test.ts`, `byokEffort.test.ts`, `envScrub.test.ts`
- `brokerAuth.test.ts`, `harnessAuth.test.ts`, `ssrfProbe.test.ts`
- `publishRebase.test.ts`, `spineAppSessionIsolation.test.ts`

## Shape

- `src/server.ts` exposes the harness HTTP endpoints.
- `src/agent/authorLoop.ts` re-exports the vendored author loop.
- `src/ports/` contains the port interfaces, fakes and service implementations.
- `src/registry/` exposes tool package validation and registration.
- `src/vendor/` holds the pinned mushy-code copy. See [VENDOR-PIN.json](src/vendor/VENDOR-PIN.json) and [the sync script](../scripts/sync-mushy-code.py).
- `branch-compile/` checks Branch packages with the pinned compiler and API scanner.
- `branch-emulate/` contains the Branch host and AutoCAD emulator.
- `archicad-compile/` checks scripts against the Leaf Archicad SDK.
- `revit-compile/` checks scripts against the Leaf Revit SDK.

Rollback: revert the PR that changed it.

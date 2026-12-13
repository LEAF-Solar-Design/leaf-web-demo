// Run after the Release build described in ../README.md with node --test tests/selection.test.mjs
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { spawnSync } from 'node:child_process'
import { mkdtempSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'

const checker = fileURLToPath(new URL('../bin/Release/net8.0/linux-x64/revit-check.dll', import.meta.url))

function preview(selectedIds) {
  const dir = mkdtempSync(join(tmpdir(), 'revit-selection-'))
  try {
    writeFileSync(join(dir, 'tool.json'), JSON.stringify({ name: 'selection-check', version: '1.0.0' }))
    writeFileSync(join(dir, 'main.csx'), `
      var ids = Ctx.Rv.GetSelection();
      var footprints = Ctx.Leaf.Select.Picked("lwpolyline");
      Ctx.Rv.Move(ids, 1, 0, 0);
      var moved = Ctx.Leaf.Select.Picked();
      Ctx.Rv.Delete(ids.Take(1));
      return new { footprints, moved, remaining = Ctx.Leaf.Select.Picked() };
    `)
    const seed = join(dir, 'seed.json')
    writeFileSync(seed, JSON.stringify({
      modelLines: [{ uniqueId: 'Line-A', points: [[0, 0], [1, 1]] }],
      polylines: [
        { handle: 'B2', points: [[0, 0], [5, 0], [5, 4], [0, 0]] },
        { guid: 'C3', points: [[0, 0], [1, 0], [1, 2], [0, 0]] },
      ],
      selectedIds,
    }))
    const run = spawnSync('dotnet', [checker, 'run', dir, '--emulate', '--seed', seed], { encoding: 'utf8' })
    assert.ok(run.stdout, run.stderr)
    const result = JSON.parse(run.stdout)
    assert.equal(run.status, result.ok ? 0 : 1)
    return result
  } finally {
    rmSync(dir, { recursive: true, force: true })
  }
}

test('picked footprint survives movement with canonical identity and deletion clears the pick', () => {
  const result = preview(['b2', 'line-a'])
  assert.equal(result.ok, true, result.error)
  assert.deepEqual(result.returned, { footprints: ['B2'], moved: ['B2', 'Line-A'], remaining: ['Line-A'] })
  assert.deepEqual(result.delta.erased, ['B2'])
  assert.equal(result.delta.updated.length, 1)
})

test('empty selection differs from missing user input', () => {
  for (const selectedIds of [[], undefined]) {
    const result = preview(selectedIds)
    assert.equal(result.ok, true, result.error)
    assert.deepEqual(result.returned.moved, [])
    assert.equal(result.fidelity.some(f => f.code === 'emulated_selection'), selectedIds === undefined)
  }
})

test('malformed, duplicate or stale picks fail before the tool runs', () => {
  for (const ids of [null, [3], ['B2', 'b2'], ['B2', 'unknown']]) {
    const result = preview(ids)
    assert.equal(result.ok, false)
    assert.match(result.error, /drawing_seed/)
    assert.equal(result.revit_calls, undefined)
  }
})

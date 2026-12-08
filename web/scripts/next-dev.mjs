import { spawn } from 'node:child_process'
import { createRequire } from 'node:module'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import { ENGINE_FILES, findEnginePkgDir } from '../vite-plugins/engineVersion.js'
import { stageEngineAsset } from './gate-browser-resources.mjs'

const require = createRequire(import.meta.url)
// .codebuild/ci.sh caps every Node heap at 1536 MiB. Next's compiler needs
// headroom, so raise only an explicit lower cap; an uncapped env is unchanged.
const NEXT_HEAP_FLOOR_MB = 2048
function nextChildEnv(env) {
  const options = env.NODE_OPTIONS || ''
  const caps = [...options.matchAll(/--max-old-space-size=(\d+)/g)].map(m => Number(m[1]))
  if (!caps.length || caps[caps.length - 1] >= NEXT_HEAP_FLOOR_MB) return env
  const rest = options.replace(/--max-old-space-size=\d+/g, '').trim()
  return { ...env, NODE_OPTIONS: `${rest} --max-old-space-size=${NEXT_HEAP_FLOOR_MB}`.trim() }
}
const webRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..')
// Supported Next env loading, before engine discovery and child launch.
const { loadEnvConfig } = require('@next/env')
loadEnvConfig(webRoot, true)
const pkgDir = findEnginePkgDir(webRoot)
const engineDir = path.join(webRoot, 'public/engine')
for (const name of ENGINE_FILES) {
  const target = path.join(engineDir, name)
  const source = pkgDir && path.join(pkgDir, name)
  stageEngineAsset(source, target)
}

const args = process.argv.slice(2).filter((arg) => arg !== '--strictPort')
// Accept existing managed-proof Vite CLI spelling during migration.
const normalized = args.map((arg) => arg === '--host' ? '--hostname' : arg)
if (!normalized.some((arg) => arg === '--port' || arg === '-p' || arg.startsWith('--port='))) normalized.push('--port', '5175')
const child = spawn(process.execPath, [require.resolve('next/dist/bin/next'), 'dev', '--webpack', ...normalized], {
  cwd: webRoot, stdio: 'inherit', env: nextChildEnv(process.env),
})
for (const signal of ['SIGINT', 'SIGTERM']) process.on(signal, () => child.kill(signal))
child.on('error', (error) => { console.error(error); process.exitCode = 1 })
child.on('exit', (code, signal) => { process.exitCode = code ?? (signal ? 1 : 0) })

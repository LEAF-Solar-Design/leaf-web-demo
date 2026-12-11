import path from 'node:path'
import { fileURLToPath } from 'node:url'
import { engineVersion, findEnginePkgDir } from './vite-plugins/engineVersion.js'
import { elementRefEnabled, environmentDefinitions, flagAwareCacheVersion, productionFeatureFlags, sourceIdentity } from './scripts/next-runtime.mjs'

const webRoot = path.dirname(fileURLToPath(import.meta.url))

// Exactly http://127.0.0.1:<port> or http://localhost:<port> (no path), else null.
function loopbackApiBase(value) {
  const match = /^http:\/\/(127\.0\.0\.1|localhost):(\d{1,5})\/?$/.exec(value || '')
  if (!match || Number(match[2]) < 1 || Number(match[2]) > 65535) return null
  return `http://${match[1]}:${match[2]}`
}

export default function nextConfig(phase) {
  // Next loads .env* before invoking this configuration function.
  const development = phase === 'phase-development-server'
  const devInstance = development && process.env.LEAF_NEXT_DEV_INSTANCE
  if (devInstance && !/^[a-z0-9-]{1,48}$/.test(devInstance)) throw new Error('Invalid Next development instance')
  return {
    ...(development ? {} : { output: 'export' }),
    // Independent flag proofs must not share Next's compiler cache or dev lock.
    ...(devInstance ? { distDir: `.next-dev-${devInstance}` } : {}),
    // Panels functional proofs use production-like single mount; other runs retain dev replay.
    reactStrictMode: !(development && (
      process.env.LEAF_READSET_SUITE === 'web-studio-panels-proof'
      || process.env.LEAF_READSET_SUITE === 'web-studio-panels-proof-2'
    )),
    images: { unoptimized: true },
    poweredByHeader: false,
    webpack(config, { dev, webpack }) {
      const featureFlags = !dev ? productionFeatureFlags(process.env) : undefined
      if (!dev && config.cache !== null && typeof config.cache === 'object') {
        config.cache.version = flagAwareCacheVersion(config.cache.version, featureFlags)
      }
      // Vendored contracts and UI sit outside web/. Resolve their dependencies
      // from this app while preserving Next's React aliases and one runtime.
      config.resolve.modules = [path.join(webRoot, 'node_modules'), ...(config.resolve.modules || ['node_modules'])]
      config.plugins.push(new webpack.DefinePlugin({
        ...environmentDefinitions(process.env, dev),
        __BUILD_HASH__: JSON.stringify(sourceIdentity(webRoot)),
        __LEAF_ENGINE_VERSION__: JSON.stringify(engineVersion(findEnginePkgDir(webRoot))),
      }))
      config.module.rules.unshift({
        test: /\.jsx?$/, include: path.join(webRoot, 'src'), enforce: 'pre',
        use: [{ loader: path.join(webRoot, 'webpack/elementSourceLoader.cjs'), options: {
          root: webRoot, source: dev, ref: elementRefEnabled(),
          ...(!dev ? { featureFlags } : {}),
        } }],
      }, {
        test: /worker-browser\.mjs$/, include: path.resolve(webRoot, '../vendor'), enforce: 'pre',
        use: [{ loader: path.join(webRoot, 'webpack/elementSourceLoader.cjs'), options: { runtimeImportsOnly: true } }],
      })
      return config
    },
    // Dev deliberately renders the root shell for all extensionless browser
    // routes. The island reads the original window URL; no export params are
    // invented for unknown legacy subpaths. Assets keep normal Next handling.
    // A loopback VITE_API_BASE (start-local) also proxies /api so CAD hosts need one origin.
    ...(development ? { async rewrites() {
      const apiProxy = loopbackApiBase(process.env.VITE_API_BASE)
      return { beforeFiles: [
        ...(apiProxy ? [{ source: '/api/:path*', destination: `${apiProxy}/api/:path*` }] : []),
        {
          source: '/:leafPath((?!_next(?:/|$)|engine(?:/|$)|fonts(?:/|$)|.*\\.[^/]+$).+)',
          destination: '/',
        },
      ] }
    } } : {}),
  }
}

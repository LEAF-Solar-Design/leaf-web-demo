/**
 * Test setup for the web workspace.
 *
 * `@testing-library/jest-dom` gives the DOM matchers (toBeInTheDocument,
 * toBeDisabled, ...). Registering them here rather than per-file keeps the
 * specs about behaviour instead of wiring.
 *
 * Specs that declare `// @vitest-environment node` have no DOM, so they skip
 * loading jest-dom and Testing Library (which pulls in react-dom). That import
 * cost was paid once per file on every pure-logic spec. DOM specs keep the
 * same registration and the same async timeout as before.
 */
import { scaleTimeout } from './src/testTimeScale.js'

if (typeof document !== 'undefined') {
  await import('@testing-library/jest-dom/vitest')
  const { configure } = await import('@testing-library/react')
  configure({ asyncUtilTimeout: scaleTimeout(1_000) })
}

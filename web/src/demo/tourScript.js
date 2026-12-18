// M5 — the guided-tour script.
//
// PURE data: no `import.meta`, no React, no JSON import (node imports this
// directly in scripts/check_tourscript.mjs).
//
// Every beat with a `prompt` is auto-typed into the REAL command bar and
// dispatched through the REAL nl-prompt router + mock engine — the tour never
// fabricates a result, it just drives the same handlers a human would. The
// numbers the audience sees are produced live by the engine on the sample
// rooftop, which is why no body text below quotes a hard number.
//
// Shape of a step:
//   id      unique slug
//   title   short coach-mark headline
//   body    <= ~35 words, plain language (no jargon, no invented numbers)
//   target  CSS selector to spotlight, or null for a whole-app beat
//   prompt  optional canned text auto-typed into the command bar
//   action  optional 'run' | 'author' | 'version' | 'exit'
//   tool    optional registry tool this beat is about (asserted by the oracle)
//
// No beat may route to the `solve` lane — the cloud solver is not wired into
// this demo and a dead end on stage is the one thing we cannot afford.

export const TOUR_STEPS = [
  {
    id: 'welcome',
    title: 'Guided demo: sample rooftop',
    body:
      'Explore a sample solar drawing. The tour runs read-only checks automatically. ' +
      'You decide whether to edit the sample.',
    target: '.app',
    action: null,
  },
  {
    id: 'viewer',
    title: 'The sample rooftop, live',
    body:
      'Each outline on the Panels layer represents one solar panel. ' +
      'The next step counts them.',
    target: '.viewer-canvas, .workspace-card',
    action: null,
  },
  {
    id: 'count',
    title: 'Ask a question in English',
    body:
      'Watch the command bar. We ask how many entities sit on each layer, and Leaf ' +
      'routes it to a safe read-only tool before running anything.',
    // `.bar` is the real command-bar well (PromptBox.jsx); `.bar-dock` is its
    // always-mounted wrapper (App.jsx). `.workspace-card` stays as a last-resort
    // fallback so the spotlight can never vanish.
    target: '.bar, .bar-dock, .workspace-card',
    prompt: 'count panels per layer',
    action: 'run',
    tool: 'count-by-layer',
  },
  {
    id: 'edge',
    title: 'Find panels near the array boundary',
    body:
      'This check measures from each panel center to the rectangle around the array. ' +
      'It highlights panels within 60 inches. The sample has no roof outline.',
    // `.bar` is the real command-bar well (PromptBox.jsx); `.bar-dock` is its
    // always-mounted wrapper (App.jsx). `.workspace-card` stays as a last-resort
    // fallback so the spotlight can never vanish.
    target: '.bar, .bar-dock, .workspace-card',
    prompt: 'highlight panels within 60in of the edge',
    action: 'run',
    tool: 'highlight-panels-near-edge',
  },
  {
    id: 'measure',
    title: 'Measure the array',
    body:
      'Now the total panel area, with the largest module marked on the canvas. ' +
      'Same drawing, same loop, no cloud round trip.',
    // `.bar` is the real command-bar well (PromptBox.jsx); `.bar-dock` is its
    // always-mounted wrapper (App.jsx). `.workspace-card` stays as a last-resort
    // fallback so the spotlight can never vanish.
    target: '.bar, .bar-dock, .workspace-card',
    prompt: 'measure the total area',
    action: 'run',
    tool: 'measure-panel-area',
  },
  {
    id: 'author',
    title: 'The part that is different',
    body:
      'Leaf writes a new reusable tool from this sentence: code you can read, ' +
      'keep and run again. Publish adds it to this demo session.',
    // The author flow lives in the studio's expanded catalog. The dock is
    // always present while that section is being revealed.
    target: '.author-section, .bar-dock',
    prompt: 'build a tool that flags panels within 24 in of the array boundary',
    action: 'author',
  },
  {
    id: 'version',
    title: 'Remove one sample panel',
    body: 'The sample starts with 2,345 panels. This edit creates a new version and keeps the original.',
    confirmationHint: 'Choose Run on the delete-marked-panel card to remove one panel.',
    // The confirm strip is where the decision actually lives; fall back to the
    // dock before it mounts so the light is never on the wrong half of the screen.
    target: '.strip-decision, .bar-dock',
    // 7FA3 is a real polyline handle in public/sample.intake.json (matches the
    // runbook) — an invented handle makes the engine delete a different panel.
    prompt: 'delete panel 7FA3',
    action: 'version',
    tool: 'delete-marked-panel',
  },
  {
    id: 'undo',
    title: 'Undo the edit or review History',
    body: 'Choose Undo in the version notice to restore the panel. Open History to review versions. Next continues without changing the drawing.',
    target: '.toast[data-undo="true"], .vh-anchor > button',
    action: null,
  },
  {
    id: 'exit',
    title: 'Your turn',
    body:
      'That is the loop: ask, confirm, run, version, undo. Leave the tour and try ' +
      'your own question on the same drawing. Everything stays in the demo.',
    target: null,
    action: 'exit',
  },
]

// Keep the same step order and stable object identities across renders.
const comparisonSteps = TOUR_STEPS.map(step => step.action === 'author' ? {
  id: 'edge24',
  title: 'Check the same boundary at 24 inches',
  body: 'This demo cannot create new tools here. It runs the same check at 24 inches. Compare the highlighted panels with the 60-inch result.',
  target: '.bar, .bar-dock, .workspace-card',
  prompt: 'highlight panels within 24in of the edge',
  action: 'run',
  tool: 'highlight-panels-near-edge',
} : step)

// Phone review uses the same drawing and read-only tools. Never arm a blocked edit.
const phoneSteps = comparisonSteps.filter(step => !['version', 'undo'].includes(step.id)).map(step => {
  if (step.id === 'welcome') return {
    ...step,
    body: 'Review a sample rooftop on your phone. Studio counts panels, measures the array and compares two distances from the edge. The drawing stays unchanged.',
  }
  if (step.id === 'exit') return {
    ...step,
    title: 'Explore the drawing',
    body: 'Select a panel to inspect it. To try an edit and undo it, open the sample on a computer.',
  }
  return step
})

export function tourStepsForBuildAccess(available, phoneReview = false) {
  if (phoneReview) return phoneSteps
  return available ? TOUR_STEPS : comparisonSteps
}

export default TOUR_STEPS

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
      'This is a real solar rooftop drawing. Type plain English; Leaf picks a tool, ' +
      'shows you what it will do, and runs it on the drawing. Nothing runs until you confirm.',
    target: '.app',
    action: null,
  },
  {
    id: 'viewer',
    title: 'The sample rooftop, live',
    body:
      'Here is the drawing itself: panels, roof edges and layers, drawn from the ' +
      'real file. Every result you are about to see lands back on this canvas.',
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
    title: 'A real setback check',
    body:
      'Same bar, harder question: which panels sit within sixty inches of the roof ' +
      'edge. Leaf reads the distance out of your sentence and highlights the ring.',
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
    prompt: 'build a tool that flags panels within 24 in of the roof edge',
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
    title: 'Choose Undo in the version notice',
    body: 'Undo restores the panel. If the notice has closed, open History to review the drawing versions.',
    target: '.bar-dock, .workspace-card',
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
  title: 'Compare a 24-inch setback',
  body: 'This demo uses the existing edge tool. Compare the highlighted panels with the earlier 60-inch result. No new tool is created.',
  target: '.bar, .bar-dock, .workspace-card',
  prompt: 'highlight panels within 24in of the edge',
  action: 'run',
  tool: 'highlight-panels-near-edge',
} : step)

export function tourStepsForBuildAccess(available) {
  return available ? TOUR_STEPS : comparisonSteps
}

export default TOUR_STEPS

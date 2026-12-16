// Pure error humanizer — the last stop before an error string reaches the DOM.
//
// On stage a raw transport string ("POST /api/run -> 502") is worse than
// useless: it leaks the HTTP verb, the path and the status into the demo and
// reads as a crash. This module maps those to calm plain-English sentences.
//
// PURE by contract: no bundler-only globals, no React, no JSON imports — `node` can
// import it headless (web/scripts/check_errors.mjs does exactly that).

import { compactRefusal } from './errorPresentation.js'

export const MSG_SERVICE = 'The service had a temporary problem. Try again.'
export const MSG_NETWORK = "Couldn't reach the service. Check the connection and retry."
export const MSG_GENERIC = 'Something went wrong. Try again.'

// Anything that smells like transport plumbing: an HTTP verb, an /api/ path,
// a bare "-> 500" status arrow, an EventSource/job-stream complaint.
const VERB = /\b(GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS)\b/
const PATHY = /\/api\/|\bhttps?:\/\//i
const STATUS_ARROW = /->\s*\d{3}\b/
const JOBBY = /\block job\b|\blost job\b|\bjob [0-9a-z-]{6,}\b/i

const NETWORKY = /failed to fetch|networkerror|network error|err_(connection|network)|\bload failed|fetch failed|connection refused|econnrefused|timed? ?out|did not respond|aborted/i
const STACK_FRAME = /(?:^|[\r\n])\s*at\s+\S+|\bat\s+\S+\s*\(|\bTraceback\s*\(most recent call last\)|\bFile\s+"[^"]+",\s+line\s+\d+/i
const EXCEPTION_TYPE = /\b(?:SyntaxError|ReferenceError|TypeError|RangeError|EvalError|URIError|DOMException|AggregateError|RuntimeError|ValueError|KeyError|AttributeError|OSError|AssertionError|ZeroDivisionError|ImportError)\b|Cannot read propert|is not a function|is not defined|Unexpected token|JSON\.parse/i
const STATUS_CODE = /\bHTTP\s*\d{3}\b|\bstatus(?:\s+code)?\s*:?\s*[45]\d{2}\b|\b[45]\d{2}\s+(?:Bad\s+Gateway|Service\s+Unavailable|Internal\s+Server\s+Error|Gateway\s+Timeout|Not\s+Found|Forbidden|Unauthorized|Conflict|Too\s+Many\s+Requests|Unprocessable\s+Entity)\b/i
const INTERNAL = /\bbridge\b|\b[\w.-]+\.(?:json|jsx?|mjs|tsx?|py)\b|\bstack\b|\b(?:error_id|request_id)\b/i

const STATUS_MESSAGES = Object.freeze({
  401: 'Your session expired. Sign in again and retry.',
  403: 'You do not have permission for this action. Ask a workspace administrator for access.',
  404: 'That item could not be found. Refresh and try again.',
  408: 'The request timed out. Try again.',
  409: 'That item changed before your request completed. Refresh and try again.',
  413: 'That upload is too large. Choose a smaller file and try again.',
  429: 'Too many requests right now. Wait a moment and try again.',
})

function statusFallback(errOrString) {
  const status = Number(errOrString && typeof errOrString === 'object' ? errOrString.status : NaN)
  if (Number.isInteger(status)) {
    if (STATUS_MESSAGES[status]) return STATUS_MESSAGES[status]
    if (status >= 500 && status < 600) return MSG_SERVICE
  }
  return null
}

// A message we are willing to show verbatim: already a plain sentence, with no
// plumbing in it. Kept deliberately conservative.
function isPlainEnglish(s) {
  if (!s) return false
  if (/[\r\n]/.test(s)) return false
  if (VERB.test(s) || PATHY.test(s) || STATUS_ARROW.test(s) || JOBBY.test(s) || STACK_FRAME.test(s) || EXCEPTION_TYPE.test(s) || STATUS_CODE.test(s) || INTERNAL.test(s)) return false
  if (/[{}<>]|\bundefined\b|\bnull\b|\bNaN\b/.test(s)) return false
  if (/^[A-Za-z]*Error\b/.test(s)) return false
  if (s.length > 160) return false
  // Needs at least a couple of words to read as a sentence.
  return /[A-Za-z]/.test(s) && s.trim().split(/\s+/).length >= 2
}

/**
 * humanizeError(errOrString) -> a calm, leak-free sentence.
 * Never returns an HTTP verb, an /api/ path, a "-> NNN" status, or raw stack text.
 */
export function humanizeError(errOrString) {
  if (errOrString == null) return MSG_GENERIC
  const refusal = compactRefusal(errOrString)
  if (refusal) return refusal.text

  // Never throws, whatever the value; unreadable or unconvertible values get the generic sentence.
  try {
    const name = (errOrString && errOrString.name) || ''
    const raw = String(
      (errOrString && typeof errOrString === 'object' && (errOrString.message || errOrString.error)) ||
      errOrString ||
      '',
    ).trim()

    if (!raw) return statusFallback(errOrString) || MSG_GENERIC

    // Network / unreachable service first; a TypeError from fetch() lands here.
    if (NETWORKY.test(raw) || (name === 'TypeError' && /fetch/i.test(raw))) return MSG_NETWORK
    if (name === 'TypeError' && !isPlainEnglish(raw)) return MSG_NETWORK

    // Stack traces and runtime exception internals never reach the UI.
    if (STACK_FRAME.test(raw) || EXCEPTION_TYPE.test(raw)) return statusFallback(errOrString) || MSG_GENERIC

    // Transport plumbing of any shape -> a calm status or service sentence.
    if (VERB.test(raw) || PATHY.test(raw) || STATUS_ARROW.test(raw) || JOBBY.test(raw) || STATUS_CODE.test(raw) || INTERNAL.test(raw)) {
      return statusFallback(errOrString) || MSG_SERVICE
    }

    if (isPlainEnglish(raw)) return raw
    return statusFallback(errOrString) || MSG_GENERIC
  } catch {
    return MSG_GENERIC
  }
}

export default humanizeError

/**
 * Child-process env hygiene (sol-critic F3 + re-review R3, 2026-07-22).
 *
 * Every subprocess this harness spawns — the LLM-facing Agent SDK child, the
 * boot-time git worker — gets a SCRUBBED copy of the environment, never the raw
 * one. Two layers:
 *
 *   1. Known keys: ambient Anthropic identities (would bridge someone else's
 *      credit into a tenant session) and internal toggles that do not match the
 *      pattern below.
 *   2. Pattern sweep: every key whose NAME looks credential-bearing is removed
 *      wholesale. A fixed denylist loses to the next secret someone adds
 *      (LEAF_OPS_SECRET, LEAF_GUEST_SECRET, PLATFORM_ADMIN_TOKEN, ... were all
 *      reachable under the old list); the sweep fails safe instead. Callers that
 *      need a credential in the child inject exactly ONE variable AFTER
 *      scrubbing (buildScrubbedEnv).
 *
 * Key NAMES are matched; values are never inspected or logged here.
 */

/** Ambient Anthropic identity/config keys (not all match the pattern sweep). */
export const AMBIENT_CRED_KEYS = [
  "ANTHROPIC_API_KEY",
  "ANTHROPIC_AUTH_TOKEN",
  "CLAUDE_CODE_OAUTH_TOKEN",
  "CLAUDE_CODE_USE_BEDROCK",
  "CLAUDE_CODE_USE_VERTEX",
  "CLAUDE_CODE_USE_FOUNDRY",
];

/** Internal non-secret toggles that still have no business in a child. */
const INTERNAL_FLAG_KEYS = ["LEAF_HARNESS_AUTH"];

/** Key-NAME pattern for the wholesale sweep. Deliberately broad: over-stripping
 *  env from a child is safe by default; under-stripping is the bug. AUTH also
 *  matches e.g. LEAF_AUTHOR_HARNESS_URL — intentionally accepted: no child this
 *  harness spawns has any use for those either (round-3 additions: AUTH, JWT,
 *  PASSWD — DOCKER_AUTH_CONFIG / NPM_CONFIG__AUTH / *_JWT survived the first
 *  pattern). PAT is matched only as a whole underscore-delimited segment
 *  (round-4: GITHUB_PAT / AZURE_DEVOPS_EXT_PAT survived) so PATH, PATTERN,
 *  and *_PATH keys stay untouched. ASKPASS (round-5: GIT_ASKPASS / SSH_ASKPASS)
 *  covers the password-PROVIDER hooks: not credential values themselves, but a
 *  child that honors one can be steered to a credential-emitting program.
 *  KEY segments also cover named provider credentials (LEAF_PROVIDER_KEY_MINI
 *  and other *_KEY_* names), not only names ending in _KEY.
 *  round-6 (12-02 hardening): add DATABASE, DB/URL/URI/PASS segments, connection
 *  strings, DSNs and libpq PG* keys because database URLs and connection strings
 *  reached the Agent SDK and git children. */
const SECRETLIKE_KEY_RE =
  /(SECRET|TOKEN|PASSWORD|PASSWD|CREDENTIAL|APIKEY|API_KEY|_KEY(_|$)|AUTH|JWT|ASKPASS|(^|_)PAT(_|$)|DATABASE|(^|_)DB(_|$)|(^|_)UR[LI](_|$)|CONNECTION|CONN_?STR|(^|_)DSN(_|$)|(^|_)PASS(_|$)|^PG[A-Z]+$)/i;

/** Scrubbed copy of `base`: known keys + every secret-like key removed. */
export function scrubSecrets(base: NodeJS.ProcessEnv): NodeJS.ProcessEnv {
  const env: NodeJS.ProcessEnv = { ...base };
  // Windows env var names are case-insensitive, but the spread above copies them
  // into a plain, case-sensitive JS object keyed however the OS/parent process
  // happened to set them. Compare upper-cased names so a differently-cased
  // ambient credential/flag (e.g. `Anthropic_Api_Key`, `Claude_Code_Use_Bedrock`)
  // cannot survive an exact-case delete.
  const knownUpper = new Set(
    [...AMBIENT_CRED_KEYS, ...INTERNAL_FLAG_KEYS].map((k) => k.toUpperCase()),
  );
  for (const k of Object.keys(env)) {
    if (knownUpper.has(k.toUpperCase()) || /^STUDIO_(GATEWAY_|OPENAI_KEY_)/i.test(k) || SECRETLIKE_KEY_RE.test(k)) delete env[k];
  }
  return env;
}

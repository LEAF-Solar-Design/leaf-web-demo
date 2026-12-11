# Per-tenant Anthropic-compatible model route (staging only)

Added by #3621 (R-H1). A tenant's authoring and chat turns can run on an Anthropic-compatible endpoint other
than api.anthropic.com, chosen per tenant by a provider record. Production carries no
`LEAF_TENANT_PROVIDER_HOSTS` and no provider records, so the route is inert there.

## Record

One JSON record per tenant in the harness grants directory, read by `FileTenantProviderStore`:

```json
{
  "provider": "anthropic_compatible",
  "base_url": "https://llm-mini.leafdesign.ai",
  "model": "inkling-2-mini",
  "api_key_env": "LEAF_PROVIDER_KEY_MINI",
  "label": "Mac mini (staging walk)",
  "turn_timeout_s": 300
}
```

- `base_url` is https, has no port and no `/v1`. The Claude CLI appends `/v1/messages`.
- The host must be listed in `LEAF_TENANT_PROVIDER_HOSTS`.
- `api_key_env` names an env var matching `^LEAF_PROVIDER_KEY_[A-Z0-9_]+$`. The value is read server-side and is
  never logged.

## Behaviour

- `TenantAnthropicGrantProvider` returns an `api_key` grant carrying `baseUrl` and `model`. The SDK child gets
  `ANTHROPIC_BASE_URL`, `ANTHROPIC_MODEL` and `ANTHROPIC_SMALL_FAST_MODEL` after the env scrub.
- A record that cannot be honoured (host not allowlisted, key missing) fails closed with
  `TenantProviderConfigError`. It never falls back to another credential.
- `envScrub.ts` removes `LEAF_PROVIDER_KEY_*` and other `*_KEY_*` provider credentials from every SDK child, so
  no tenant subprocess sees a provider key it was not granted.
- An `openai_compatible` record still routes to the OpenAI runner; an `anthropic_compatible` record does not.

## Rollback

Delete the tenant's record. The tenant returns to its own linked Claude account on the next turn.

## Workspace model switch

The harness admin route `GET` / `PUT /model-route/{tenantId}` (protected by the same `X-Harness-Secret` gate as `/grants/{tenantId}`) replaces the hand-run ECS override (`<grantsDir>/<tenant>.provider.json`) for toggling a workspace between Claude and the fixed staging local preset (`LOCAL_MINI_PRESET`):

```json
{
  "provider": "anthropic_compatible",
  "base_url": "https://llm-mini.leafdesign.ai",
  "model": "qwen4-35b-a3b",
  "api_key_env": "LEAF_PROVIDER_KEY_MINI",
  "label": "local on Mac mini",
  "turn_timeout_s": 600
}
```

- `GET /model-route/{tenantId}` returns `{ choice, options }` where `choice` is `"claude"`, `"local_mini"`, or `"custom"`. `local_mini` is available only when `LEAF_TENANT_PROVIDER_HOSTS` includes `llm-mini.leafdesign.ai` and `LEAF_PROVIDER_KEY_MINI` is non-empty.
- `PUT /model-route/{tenantId}` accepts `{ "choice": "claude" | "local_mini" }` only (client-supplied URLs, models, key env names, or labels are never accepted). Selecting `"local_mini"` when unavailable returns `409` (`local_model_not_available`).
- Health check: when `local_mini` is available, `probeProviderHealth` sends an unauthenticated `GET ${baseUrl}/health` with `User-Agent: leaf-harness/1` (2500 ms timeout; HTTP 200 -> `"up"`, else `"down"`). Results are cached per `baseUrl` for 10 s (up to 16 entries, dropping oldest).
- Offline fallback: when a non-loopback `anthropic_compatible` route probes `"down"`, `TenantAnthropicGrantProvider` throws `TenantProviderUnavailableError` and `SpineTurnAdapter` ends the turn with an `error` event carrying `error.error_code = "local_model_unavailable"` and `stop_reason = "error"`.
- `turn_usage` stamp: `SpineTurnAdapter` fills `provider`, `provider_label`, and `models` on forwarded `turn_usage` events when not already set by the runner (`anthropic_compatible` / `<grant.label || "local">` / `[grant.model]` for the tenant route, or `anthropic` / `"API"` / `[grant.model]` when `grant.model` is a string for default Claude).

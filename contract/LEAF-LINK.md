# LocalLink wire contract (leaf.link.v1)

Machine-readable payloads live in `contract/leaf-link.v1.schema.json`. Golden
fixtures live in `contract/fixtures/leaf-link/valid.json` and
`contract/fixtures/leaf-link/invalid.json`. This document is the prose
authority for behavior the schema cannot express.

## 1. Purpose and versioning

LocalLink is a per-user local core (`LeafLink.exe`) with modules. The core owns
device identity, heartbeat, module discovery, version negotiation and the relay
loop. Modules add capabilities.

Module ids are a closed set: `ai.local`, `cad.autocad`, `cad.archicad`,
`cad.revit`. Any other id is ignored and logged by the core and rejected by the
schema.

Every request from the core carries the wire version header:

```text
X-Leaf-Link-Proto: 1
```

The server refuses an unknown major version with HTTP 426 and the code
`link_upgrade_required`. The core publishes `link_api` as `MAJOR.MINOR`; a minor
version only adds. A module manifest states the range it needs in
`requires_link_api` (for example `^1.2`).

## 2. Device signing

LocalLink reuses `LEAF-DEVICE-V1` from `contract/DEVICE-BRIDGE.md`, section
"Request signing", exactly. This document does not restate or alter the
algorithm. In particular:

- The signed string is the same six lines (`LEAF-DEVICE-V1`, upper case method,
  path with query, timestamp header, nonce header, lowercase hex SHA-256 of the
  raw body), joined by LF with no trailing newline.
- The headers are the same: `X-Leaf-Device`, `X-Leaf-Timestamp`,
  `X-Leaf-Nonce`, `X-Leaf-Signature`.
- Clock skew allowed is 60 seconds and the nonce replay window is 120 seconds.
- The error codes are the same: `signature_invalid`, `signature_stale`,
  `signature_replay` and `device_revoked`, each HTTP 401.
- The shared golden vector is the `signing-example` block in that section. A
  LocalLink signer must reproduce it byte for byte.

## 3. Endpoints

Every endpoint requires the live Auth0 JWT. Every endpoint except register also
requires a valid device signature by a device that is owned by the JWT subject in
the active tenant.

| Method and path | Body | Returns |
|---|---|---|
| `POST /api/link/devices` | `device_register` | `{device_id}` |
| `POST /api/link/devices/{device_id}/heartbeat` | `heartbeat` | `{detect_requested: bool}` |
| `GET /api/link/devices` | none | `{devices: [device_summary]}` |
| `DELETE /api/link/devices/{device_id}` | none | revokes the device |
| `POST /api/local-llm/relay/claim` | claim | relay work, see section 5 |
| `POST /api/local-llm/relay/requests/{id}/response` | streamed lines | none |

Rules:

- Register: the owner is the JWT `(tenant_id, subject)`. Register is the only
  endpoint without a device signature, because the device has no registered key
  yet.
- List returns only the caller's own devices.
- Revoke is owner only.
- The two relay endpoints already exist. They now also require `X-Leaf-Device`
  with a valid signature. The relay slot key is `(tenant_id, subject,
  device_id)`.
- Cross-tenant or non-owner access to any device id answers 404
  `device_not_found`. The server never confirms that such a device exists.

## 4. Heartbeat and presence

The core sends a heartbeat every 30 seconds. A device is `online` when its
`last_seen` is within 90 seconds. A device silent for 30 days is revoked by
expiry.

The heartbeat reports `link_version`, `link_api` and a `modules` list of
`{id, version, state}`. State is one of `ready`, `needs_core_update`,
`needs_module_update`, `error`, `disabled`. It may also report detected
`endpoints` (`{preset, port, reachable, models}`, at most 8) and a
`tool_call_probe`. The response field `detect_requested` asks the core to rescan
local endpoints at once.

## 5. Relay bounds and timeouts

These values are exact.

| Bound | Value |
|---|---|
| Request body | at most 2,000,000 bytes |
| One response line | at most 1 MiB |
| Whole response stream | at most 32 MiB |
| In flight per device | at most 4 |
| Claim waiters per device | at most 2 |
| Claim long-poll | 25 seconds |

| Timeout | Value | Code |
|---|---|---|
| Unclaimed request | 5 seconds | `local_model_unavailable` |
| First token, `local_device` route | 180 seconds | `first_token_timeout` |
| Idle between lines | 30 seconds | `idle_timeout` |
| Whole turn | 15 minutes | `total_timeout` |

The device sends `: loading` SSE comment lines while a model loads, so the user
sees progress. Comment lines do not reset the idle timer.

Cancel: when the user stops a turn or it aborts, the server answers 409 to the
device's response POST. The device aborts its local model request within 1
second of the 409 (or of losing the claim connection) and never retries that
request id. The code for the cancelled turn is `cancelled`.

## 6. Per-user cap

At most 1 concurrent local turn per `(tenant_id, subject)`, across all of that
user's devices. A second concurrent local turn fails at once with
`local_turn_busy` (HTTP 429). It never queues.

## 7. Plans and billing

The `local_device` route is allowed on every plan: Lite, Personal, Full and
Enterprise. `route_not_in_plan` is reserved for future plan-gated routes and is
never returned for `local_device`.

A local turn debits $0 credit and always writes a usage row (`usage_row`):
`provider` is `local_device`, `credit_usd` is the string `"0"`, and
`prompt_tokens` and `completion_tokens` come from the final usage chunk when the
model sends one. If there is no usage chunk they are null. They are never
estimated.

The route record (`local_device_route`) names a device id, never a URL. It has no
`base_url` and no `api_key_env`, and the schema forbids them. The loopback URL
exists only on the device.

LocalStudio (offline, on-prem) is Full and Enterprise only and is out of scope
for this contract. Two seams are reserved: the core reads the server base URL
once from the `link.server_url` setting (default the hosted platform), and the
module manifest has an optional `editions` array (`hosted`, `localstudio`;
default `["hosted"]`). The core ignores unknown editions.

## 8. Offline behavior

When the chosen device is offline or unreachable, the default is stop and ask
(`offline_policy: "ask"`): the turn fails visibly and the user decides. The user
may opt in to `offline_policy: "credit_model"`, which retries that turn on the
credit model. There is never a silent fallback.

## 9. Tool-call probe

A local model may drive CAD actions only after a passing tool-call probe
(`tool_call_probe: "pass"` for that model in the heartbeat, shown in the schema as
`{model, result}` with `result` equal to `pass`). Otherwise the model runs
chat-only.

## 10. Never sent off the device

The core and modules never send any of these to the server:

- local model server API keys
- file paths
- prompt history beyond the current turn
- the hostname, beyond the device label

What does leave the device: the model's streamed output, the model ids found by
detection, `{preset, port, reachable}` per endpoint, and the module and version
list.

## 11. Error codes

| Code | Meaning | HTTP, where fixed |
|---|---|---|
| `link_upgrade_required` | Unknown `X-Leaf-Link-Proto` major | 426 |
| `device_not_found` | Unknown, cross-tenant or non-owner device id | 404 |
| `device_revoked` | Known device that was revoked | 401 |
| `signature_invalid` | Bad, missing or malformed signature headers | 401 |
| `signature_stale` | Clock skew over 60 seconds | 401 |
| `signature_replay` | Nonce already used within 120 seconds | 401 |
| `local_device_forbidden` | Turn user does not own the device, or it is revoked | 404 |
| `local_model_unavailable` | No claim within 5 seconds, or the device is offline | turn error |
| `first_token_timeout` | No first token within 180 seconds | turn error |
| `idle_timeout` | No line for 30 seconds | turn error |
| `total_timeout` | Turn exceeded 15 minutes | turn error |
| `local_turn_busy` | A local turn is already running for this user | 429 |
| `route_not_in_plan` | Reserved, unused for `local_device` | reserved |
| `cancelled` | The turn was cancelled | 409 to the device response POST |

The `error` payload is `{kind: "error", code, message}` with `message` 1 to 500
characters.

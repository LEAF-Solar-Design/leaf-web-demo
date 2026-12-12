// STRANGLER SHIM (mushy-code extraction, 2026-08-06): this module moved to the
// vendored mushy-code library. The path and every export stay stable for all
// in-repo importers; the implementation lives at the re-exported location and
// is synced by scripts/sync-mushy-code.py (pin: harness/src/vendor/VENDOR-PIN.json).
export * from "./vendor/mushy-author/redact.js";
import { redactTokens } from "./vendor/mushy-author/redact.js";

// Only fixed resolver diagnostics may survive the token-length scrub. Never
// log a dynamic suffix (including fetch error names) or allow a prefix alone.
const resolverCodes = new Set([
  "standard_services_attachment_expired",
  "standard_services_attachment_identity_mismatch",
  "standard_services_artifact_id_invalid",
  "standard_services_author_authority_missing",
  "standard_services_authority_tenant_mismatch",
  "standard_services_authorization_identity_mismatch",
  "standard_services_exchange_bearer_invalid",
  "standard_services_exchange_channel_invalid",
  "standard_services_exchange_expiry_invalid",
  "standard_services_exchange_identity_invalid",
  "standard_services_exchange_invalid",
  "standard_services_exchange_rejected",
  "standard_services_exchange_response_invalid",
  "standard_services_exchange_response_missing",
  "standard_services_exchange_response_too_large",
  "standard_services_exchange_unavailable",
  "standard_services_human_approval_artifacts_invalid",
  "standard_services_human_approval_binding_invalid",
  "standard_services_human_approval_credential_invalid",
  "standard_services_human_approval_identity_mismatch",
  "standard_services_human_approval_invalid",
  "standard_services_human_approval_provider_override_forbidden",
  "standard_services_human_approval_rejected",
  "standard_services_human_approval_response_invalid",
  "standard_services_runner_profile_denied",
  "standard_services_resolver_setup_failed",
  "standard_services_subscription_mount_missing",
]);

export function redactRequestError(error: unknown): string {
  if (error instanceof Error && typeof error.message === "string" &&
      /^(standard_services_|exchange_)/.test(error.message)) {
    const code = error.message.split(/[:\s]/, 1)[0];
    return resolverCodes.has(code) ? `Error: ${code}` : "Error: [REDACTED]";
  }
  return redactTokens(error instanceof Error ? error.stack ?? String(error) : String(error));
}

-- 0130_studio_terms_acceptances.sql
-- New Studio P6-S1a: an immutable audit row for every Terms of Service and
-- Privacy Policy acceptance (platform/studio_legal.py). Additive only: one new
-- table and one index. Rollback: unmount POST /api/studio/legal/accept and the
-- checkout/trial gates; keep the table (it is legal evidence).
--
-- principal_kind/principal_id mirror 0125 studio_credit_accounts: 'guest' rows
-- name guest-<16hex>, 'org' rows name the org_id UUID string.
-- context                  trial_start (POST /api/trial/start), signup
--                          (POST /api/studio/legal/accept) or checkout
--                          (POST /api/studio/billing/checkout).
-- auto_renew_accepted      the separate monthly auto-renewal consent; a
--                          checkout row can never carry FALSE.
-- stripe_checkout_session_id the Checkout Session the consent was given for.
-- ip_hash                  HMAC-SHA256 hex of the client IP, never the raw IP.

SET lock_timeout = '5s';

CREATE TABLE IF NOT EXISTS studio_terms_acceptances (
  acceptance_id UUID NOT NULL DEFAULT gen_random_uuid(),
  principal_kind TEXT NOT NULL,
  principal_id TEXT NOT NULL,
  actor_binding_id UUID,
  terms_version TEXT NOT NULL,
  privacy_version TEXT NOT NULL,
  context TEXT NOT NULL,
  auto_renew_accepted BOOLEAN NOT NULL DEFAULT FALSE,
  stripe_checkout_session_id TEXT,
  ip_hash TEXT,
  accepted_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  CONSTRAINT studio_terms_acceptances_pkey PRIMARY KEY (acceptance_id),
  CONSTRAINT studio_terms_acceptances_principal_kind_check
    CHECK (principal_kind IN ('guest', 'org')),
  CONSTRAINT studio_terms_acceptances_principal_id_check
    CHECK (char_length(principal_id) BETWEEN 1 AND 128),
  CONSTRAINT studio_terms_acceptances_versions_check
    CHECK (char_length(terms_version) BETWEEN 1 AND 64
           AND char_length(privacy_version) BETWEEN 1 AND 64),
  CONSTRAINT studio_terms_acceptances_context_check
    CHECK (context IN ('trial_start', 'signup', 'checkout')),
  CONSTRAINT studio_terms_acceptances_ip_hash_check
    CHECK (ip_hash IS NULL OR ip_hash ~ '^[0-9a-f]{64}$'),
  CONSTRAINT studio_terms_acceptances_checkout_autorenew_check
    CHECK (context <> 'checkout' OR auto_renew_accepted = TRUE)
);

CREATE INDEX IF NOT EXISTS studio_terms_acceptances_principal_idx
  ON studio_terms_acceptances (principal_kind, principal_id, accepted_at DESC);

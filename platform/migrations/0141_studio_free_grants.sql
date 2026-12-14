SET lock_timeout = '5s';

-- Studio Lite free AI grant claims (platform/studio_free_grants.py). Additive only.
--
-- Every new Studio Lite account gets one lifetime free AI grant (USD, settled
-- through the 0125 credits ledger under the principal ('org', 'trial:<org_id>')).
-- This table records which Auth0 identity claimed it, so one identity cannot
-- farm a second grant from a second org.
--
-- identity_hmac  HMAC-SHA256 hex of "studio-free-grant:v1:auth0:<subject>" under
--                the Studio fingerprint HMAC key; the raw subject is never stored.
-- org_id         the org that received the grant; one claim per org.
-- granted_usd    the grant amount the claiming org received.
--
-- No foreign key and no cascade to orgs, on purpose: offboarding deletes the
-- org's credit rows but keeps these claims, so a re-provisioned identity starts
-- exhausted instead of receiving a fresh grant.
CREATE TABLE IF NOT EXISTS studio_free_grant_claims (
    identity_hmac TEXT NOT NULL,
    org_id UUID NOT NULL,
    granted_usd NUMERIC(12,6) NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT studio_free_grant_claims_pkey PRIMARY KEY (identity_hmac),
    CONSTRAINT studio_free_grant_claims_org_id_key UNIQUE (org_id),
    CONSTRAINT studio_free_grant_claims_identity_check
        CHECK (identity_hmac ~ '^[0-9a-f]{64}$'),
    CONSTRAINT studio_free_grant_claims_granted_check
        CHECK (granted_usd >= 0 AND granted_usd <> 'NaN')
);

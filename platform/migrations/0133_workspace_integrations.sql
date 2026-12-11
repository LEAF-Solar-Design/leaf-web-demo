SET lock_timeout = '5s';

CREATE TABLE IF NOT EXISTS workspace_integrations (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    org_id UUID NOT NULL REFERENCES orgs(org_id) ON DELETE CASCADE,
    slug TEXT NOT NULL CHECK (length(slug) <= 44 AND slug ~ '^[a-z0-9]+(-[a-z0-9]+)*$'),
    label TEXT NOT NULL CHECK (length(label) BETWEEN 1 AND 80 AND btrim(label) <> ''),
    kind TEXT NOT NULL CHECK (kind IN ('rest_api','mcp_remote')),
    auth_type TEXT NOT NULL CHECK (auth_type IN ('none','bearer','api_key','oauth2')),
    host TEXT NOT NULL CHECK (length(host) BETWEEN 1 AND 253 AND host ~ '^[a-zA-Z0-9.:-]+$'),
    config_json JSONB NOT NULL DEFAULT '{}'::jsonb
        CHECK (jsonb_typeof(config_json) = 'object' AND octet_length(config_json::text) <= 65536),
    credential_ciphertext BYTEA,
    credential_nonce BYTEA CHECK (octet_length(credential_nonce) = 12),
    credential_encrypted_data_key BYTEA CHECK (octet_length(credential_encrypted_data_key) BETWEEN 1 AND 6144),
    credential_kms_key_id TEXT CHECK (length(credential_kms_key_id) BETWEEN 1 AND 2048),
    credential_last4 TEXT CHECK (length(credential_last4) = 4),
    state TEXT NOT NULL CHECK (state IN ('pending','connected','error','revoked')),
    error_code TEXT CHECK (error_code IN ('invalid_arguments','unknown_tool','upstream_unavailable',
        'upstream_error','response_too_large','upstream_credential_reflected','egress_refused','credential_unavailable')),
    require_approval_for_reads BOOLEAN NOT NULL DEFAULT FALSE,
    created_by TEXT NOT NULL CHECK (length(created_by) BETWEEN 1 AND 512),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_used_at TIMESTAMPTZ,
    UNIQUE (org_id, slug),
    UNIQUE (org_id, id),
    CHECK (auth_type <> 'oauth2' OR kind = 'mcp_remote'),
    CHECK (state <> 'pending' OR auth_type = 'oauth2'),
    CHECK (octet_length(credential_ciphertext) BETWEEN 17 AND 65552),
    CHECK (num_nonnulls(credential_ciphertext, credential_nonce,
        credential_encrypted_data_key, credential_kms_key_id) =
        CASE WHEN auth_type = 'none' OR state = 'pending' THEN 0 ELSE 4 END)
);

CREATE TABLE IF NOT EXISTS workspace_integration_oauth_pending (
    state TEXT PRIMARY KEY CHECK (length(state) BETWEEN 32 AND 128),
    org_id UUID NOT NULL,
    integration_id UUID NOT NULL UNIQUE,
    payload_ciphertext BYTEA NOT NULL CHECK (octet_length(payload_ciphertext) BETWEEN 17 AND 65552),
    payload_nonce BYTEA NOT NULL CHECK (octet_length(payload_nonce) = 12),
    payload_encrypted_data_key BYTEA NOT NULL CHECK (octet_length(payload_encrypted_data_key) BETWEEN 1 AND 6144),
    payload_kms_key_id TEXT NOT NULL CHECK (length(payload_kms_key_id) BETWEEN 1 AND 2048),
    expires_at TIMESTAMPTZ NOT NULL DEFAULT (now() + interval '600 seconds'),
    FOREIGN KEY (org_id, integration_id) REFERENCES workspace_integrations(org_id, id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS workspace_pending_expiry ON workspace_integration_oauth_pending(expires_at);

CREATE TABLE IF NOT EXISTS workspace_integration_jti (
    jti TEXT PRIMARY KEY,
    expires_at TIMESTAMPTZ NOT NULL
);
CREATE INDEX IF NOT EXISTS workspace_jti_expiry ON workspace_integration_jti(expires_at);

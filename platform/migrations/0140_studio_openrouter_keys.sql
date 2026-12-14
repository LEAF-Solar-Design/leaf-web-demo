SET lock_timeout = '5s';

-- Studio Lite self-serve OpenRouter OAuth PKCE key vault: one envelope-encrypted
-- user-owned OpenRouter API key (sk-or-v1-...) per org (platform/studio_openrouter_byok.py).
-- Additive only; mirrors 0128_studio_byok_keys.sql with its own AAD and KMS purpose.
--
-- ciphertext          AES-256-GCM ciphertext plus its 16-byte tag, sealed with
--                     a KMS data key and AAD "leaf-studio-openrouter:v1:<org_id>".
-- nonce               the fresh 12-byte GCM nonce of this save or rotation.
-- encrypted_data_key  the KMS CiphertextBlob of the data key, bound to the
--                     encryption context {purpose: "leaf-studio-openrouter", org_id}.
-- fingerprint_hmac    HMAC-SHA256 of the key under a Secrets Manager key, hex.
-- last4               the last four printable characters, for display only.
--
-- The plaintext key and the plaintext data key are never stored. DELETE is a
-- physical removal; there is no tombstone.
CREATE TABLE IF NOT EXISTS studio_openrouter_keys (
    org_id UUID NOT NULL,
    ciphertext BYTEA NOT NULL,
    nonce BYTEA NOT NULL,
    encrypted_data_key BYTEA NOT NULL,
    kms_key_id TEXT NOT NULL,
    fingerprint_hmac TEXT NOT NULL,
    last4 TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT studio_openrouter_keys_pkey PRIMARY KEY (org_id),
    CONSTRAINT studio_openrouter_keys_org_fkey FOREIGN KEY (org_id)
        REFERENCES orgs(org_id) ON DELETE CASCADE,
    CONSTRAINT studio_openrouter_keys_ciphertext_check
        CHECK (octet_length(ciphertext) > 16),
    CONSTRAINT studio_openrouter_keys_nonce_check
        CHECK (octet_length(nonce) = 12),
    CONSTRAINT studio_openrouter_keys_data_key_check
        CHECK (octet_length(encrypted_data_key) > 0),
    CONSTRAINT studio_openrouter_keys_kms_key_id_check
        CHECK (char_length(kms_key_id) >= 1 AND char_length(kms_key_id) <= 2048),
    CONSTRAINT studio_openrouter_keys_fingerprint_check
        CHECK (fingerprint_hmac ~ '^[0-9a-f]{64}$'),
    CONSTRAINT studio_openrouter_keys_last4_check
        CHECK (char_length(last4) = 4 AND last4 ~ '^[\x21-\x7E]{4}$')
);

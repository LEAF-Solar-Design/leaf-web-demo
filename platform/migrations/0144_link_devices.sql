SET lock_timeout = '5s';

-- LocalLink per-user device registry (server/link_device_store.py). Additive only.
-- Separate from the device-bridge v1 tables (0096_device_bridge.sql) but signed
-- with the same LEAF-DEVICE-V1 Ed25519 scheme. A device is owned by exactly one
-- (tenant_id, owner_subject); every user-facing read is scoped by both.
--
-- public_key        43-char unpadded base64url of the 32-byte Ed25519 public key.
-- detect_requested  set by the owner, returned and cleared by the next heartbeat.
-- last_seen         a device silent for 30 days is treated as revoked on read.
CREATE TABLE IF NOT EXISTS link_devices (
    device_id UUID PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    owner_subject TEXT NOT NULL,
    public_key TEXT NOT NULL UNIQUE,
    label TEXT NOT NULL,
    platform TEXT NOT NULL,
    link_version TEXT NOT NULL,
    link_api TEXT NOT NULL,
    modules JSONB NOT NULL DEFAULT '[]',
    endpoints JSONB NOT NULL DEFAULT '[]',
    tool_call_probe JSONB,
    detect_requested BOOLEAN NOT NULL DEFAULT FALSE,
    created_at TIMESTAMPTZ NOT NULL,
    last_seen TIMESTAMPTZ NOT NULL,
    revoked_at TIMESTAMPTZ,
    CONSTRAINT link_devices_label_check
        CHECK (char_length(label) >= 1 AND char_length(label) <= 64),
    CONSTRAINT link_devices_public_key_check
        CHECK (public_key ~ '^[A-Za-z0-9_-]{43}$')
);
CREATE INDEX IF NOT EXISTS link_devices_owner_idx
    ON link_devices (tenant_id, owner_subject);

CREATE TABLE IF NOT EXISTS link_device_nonces (
    device_id UUID NOT NULL,
    nonce TEXT NOT NULL,
    seen_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (device_id, nonce)
);

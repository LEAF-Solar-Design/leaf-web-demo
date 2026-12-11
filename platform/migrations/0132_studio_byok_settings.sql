-- 0132_studio_byok_settings.sql
-- expand-contract: expand-only
-- New Studio: per-org model and effort for turns that run on the org's own
-- Anthropic key (platform/studio_byok.py get_settings/save_settings).
-- Additive only: one new table. Rollback: stop reading it; keep the table.
--
-- The row cascades with the key row (studio_byok_keys), so settings exist only
-- while a key is linked. NULL means "use the default". The CHECK lists mirror
-- the server allowlists (studio_byok.BYOK_MODELS / BYOK_EFFORTS); the app
-- validates first, the CHECK is the backstop.

SET lock_timeout = '5s';

CREATE TABLE IF NOT EXISTS studio_byok_settings (
    org_id UUID NOT NULL,
    model TEXT,
    effort TEXT,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT studio_byok_settings_pkey PRIMARY KEY (org_id),
    CONSTRAINT studio_byok_settings_key_fkey FOREIGN KEY (org_id)
        REFERENCES studio_byok_keys(org_id) ON DELETE CASCADE,
    CONSTRAINT studio_byok_settings_model_check
        CHECK (model IS NULL OR model IN
            ('claude-opus-5-5', 'claude-sonnet-5-5', 'claude-haiku-5-5')),
    CONSTRAINT studio_byok_settings_effort_check
        CHECK (effort IS NULL OR effort IN ('low', 'medium', 'high', 'xhigh', 'max'))
);

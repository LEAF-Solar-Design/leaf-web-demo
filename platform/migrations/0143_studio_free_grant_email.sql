SET lock_timeout = '5s';

CREATE TABLE IF NOT EXISTS studio_free_grant_email_settings (
    id BOOLEAN PRIMARY KEY DEFAULT true CHECK (id),
    admission_emails_paused BOOLEAN NOT NULL DEFAULT true,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
INSERT INTO studio_free_grant_email_settings (id) VALUES (true)
    ON CONFLICT (id) DO NOTHING;

-- The attempt timestamp anchors both the UTC counter and recovery after a
-- worker exits during delivery. Never persist response content.
ALTER TABLE studio_free_grant_waitlist
    ADD COLUMN IF NOT EXISTS email TEXT,
    ADD COLUMN IF NOT EXISTS email_verified_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS email_status TEXT,
    ADD COLUMN IF NOT EXISTS email_generation INT NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS email_attempts INT NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS email_attempted_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS email_http_status INT;

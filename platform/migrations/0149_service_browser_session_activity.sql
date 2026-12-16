SET lock_timeout = '5s';
-- Expand-only (ACC-08 own-session list). Adds a coarse, non-secret client label
-- derived server-side from the User-Agent at sign-in (never the raw header) and a
-- last-active stamp written at most once per 5 minutes. No token material.
ALTER TABLE service_browser_sessions ADD COLUMN IF NOT EXISTS client_label text
    CHECK (client_label IS NULL OR char_length(client_label) <= 64);
ALTER TABLE service_browser_sessions ADD COLUMN IF NOT EXISTS last_seen_at timestamptz;
CREATE INDEX IF NOT EXISTS service_browser_sessions_subject
    ON service_browser_sessions(subject, environment, created_at DESC);

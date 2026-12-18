-- expand-contract: expand-only
SET lock_timeout = '5s';

ALTER TABLE app_sessions ADD COLUMN IF NOT EXISTS deleted_at TIMESTAMPTZ;

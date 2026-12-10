-- 0126_studio_guest_trial.sql
-- expand-contract: expand-only
-- New Studio P4-S3a: guest trial identity and the one-project tenancy wall
-- (server/studio_trial.py, server/routers/trial.py).
-- Additive only: two new tables, no existing table or constraint changes.
-- Rollback: unmount /api/trial/* and keep these tables.
--
-- Credit lives in studio_credit_accounts (0125) under principal ('guest',
-- guest_id). The 3-starts-per-IP-per-day cap reuses studio_credit_counters
-- (namespace 'studio_trial_starts_ip'), so there is no new counter table.
-- ip_hash is an HMAC-SHA256 hex digest; a raw client IP is never stored.

SET lock_timeout = '5s';

CREATE TABLE IF NOT EXISTS studio_guests (
  guest_id TEXT NOT NULL,
  ip_hash TEXT NOT NULL,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  expires_at TIMESTAMPTZ NOT NULL,
  claimed_by_org_id UUID,
  claimed_at TIMESTAMPTZ,
  CONSTRAINT studio_guests_pkey PRIMARY KEY (guest_id),
  CONSTRAINT studio_guests_guest_id_check CHECK (guest_id ~ '^guest-[0-9a-f]{16}$'),
  CONSTRAINT studio_guests_ip_hash_check CHECK (char_length(ip_hash) = 64)
);

-- One workspace per guest: the only project, drawing and conversation session
-- a trial cookie can ever reach. Routes read this row and never accept a
-- client-supplied project, session or drawing id.
CREATE TABLE IF NOT EXISTS studio_guest_projects (
  guest_id TEXT NOT NULL,
  project_id UUID NOT NULL,
  drawing_id TEXT NOT NULL,
  session_id TEXT NOT NULL,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  CONSTRAINT studio_guest_projects_pkey PRIMARY KEY (guest_id),
  CONSTRAINT studio_guest_projects_guest_fkey FOREIGN KEY (guest_id)
    REFERENCES studio_guests (guest_id),
  CONSTRAINT studio_guest_projects_project_id_key UNIQUE (project_id),
  CONSTRAINT studio_guest_projects_session_id_key UNIQUE (session_id)
);

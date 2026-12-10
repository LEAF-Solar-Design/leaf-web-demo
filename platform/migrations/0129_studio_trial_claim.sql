-- 0129_studio_trial_claim.sql
-- expand-contract: expand-only
-- New Studio P4-S4a: idempotent trial claim on sign-up
-- (server/studio_trial.py claim_trial, POST /api/trial/claim).
-- Additive only: two nullable columns and one CHECK on studio_guests (0126).
-- Rollback: unmount POST /api/trial/claim and keep these columns.
--
-- claimed_project_id and claimed_versions_copied record what the claim created,
-- so a replay by the same org returns the exact project and version count even
-- after the user later renames the project or adds versions.

SET lock_timeout = '5s';

ALTER TABLE studio_guests
  ADD COLUMN IF NOT EXISTS claimed_project_id UUID
    REFERENCES projects (project_id) ON DELETE SET NULL,
  ADD COLUMN IF NOT EXISTS claimed_versions_copied INTEGER;

DO $$ BEGIN
  ALTER TABLE studio_guests
    ADD CONSTRAINT studio_guests_claimed_versions_check
    CHECK (claimed_versions_copied IS NULL OR claimed_versions_copied >= 0);
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

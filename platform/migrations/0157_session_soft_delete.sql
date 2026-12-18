-- expand-contract: expand-only
SET lock_timeout = '5s';

-- 0157 One deleted conversation (STUDIO_SESSION_DELETE).
--
-- A deleted session keeps its row, its session_id and every child row
-- (events, request journal, variants, annotations). It must still release
-- the identity keys a new conversation needs: UNIQUE (tenant_id, drawing_id)
-- from 0012 and idx_app_sessions_one_project (org_id, project_id) from 0039.
-- Both are relied on by the previous image (its ON CONFLICT targets and its
-- boot catalog contract), so neither is dropped or narrowed here. Instead the
-- delete moves the row out of both key spaces:
--
--   tenant_id  -> 'deleted:' || session_id   (unique per row, so the
--                                            (tenant_id, drawing_id) key is
--                                            free and no caller tenant can
--                                            ever equal it)
--   org_id, project_id -> NULL               (outside the partial index)
--
-- The real owner is kept in deleted_tenant_id / deleted_org_id /
-- deleted_project_id so the current image can still authorize an idempotent
-- repeat DELETE. The previous image sees a row whose tenant matches nobody
-- and whose org is NULL, so it hides the deleted conversation from every
-- read and list path during canary overlap or rollback.
--
-- Request journal rows of a project session reference
-- (session_id, org_id, project_id); the delete clears both scope columns on
-- them (allowed by 0039's shape and tenant checks once org_id is NULL). The
-- turn-variant rows (0154) carry the same reference with NOT NULL columns;
-- relaxing project_id to nullable is an expand step, and a NULL there
-- releases the composite reference (MATCH SIMPLE) while session_id still
-- ties each variant to its deleted session.
ALTER TABLE app_sessions
  ADD COLUMN IF NOT EXISTS deleted_at TIMESTAMPTZ,
  ADD COLUMN IF NOT EXISTS deleted_tenant_id TEXT,
  ADD COLUMN IF NOT EXISTS deleted_org_id UUID,
  ADD COLUMN IF NOT EXISTS deleted_project_id UUID;

DO $$ BEGIN
  ALTER TABLE app_sessions
    ADD CONSTRAINT app_sessions_deleted_shape_check
    CHECK (
      (deleted_at IS NULL AND deleted_tenant_id IS NULL
        AND deleted_org_id IS NULL AND deleted_project_id IS NULL)
      OR (deleted_at IS NOT NULL AND deleted_tenant_id IS NOT NULL
        AND tenant_id = 'deleted:' || session_id
        AND org_id IS NULL AND project_id IS NULL
        AND (deleted_org_id IS NULL) = (deleted_project_id IS NULL))
    );
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

ALTER TABLE app_session_turn_variants ALTER COLUMN project_id DROP NOT NULL;

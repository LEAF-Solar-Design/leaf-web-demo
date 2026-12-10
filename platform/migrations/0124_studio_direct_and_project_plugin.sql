-- 0124_studio_direct_and_project_plugin.sql
-- expand-contract: contract-of=0029
-- Phase 2 (P2-S1):
-- 1. Widen app_session_policies.policy CHECK constraint (from 0029) to allow
--    opt-in project-scoped 'studio_direct' sessions; all prior policy values
--    remain valid.
-- 2. Add nullable projects.active_built_tool_id pointer for project plugin
--    version history and 1-click revert (rollback-safe; older binaries ignore).

SET lock_timeout = '5s';

ALTER TABLE app_session_policies DROP CONSTRAINT IF EXISTS app_session_policies_policy_check;
ALTER TABLE app_session_policies
  ADD CONSTRAINT app_session_policies_policy_check
  CHECK (policy IN ('confirm_all', 'auto_approve_reads', 'plan_first', 'studio_direct'));

ALTER TABLE projects
  ADD COLUMN IF NOT EXISTS active_built_tool_id UUID REFERENCES built_tools(tool_id) ON DELETE SET NULL;

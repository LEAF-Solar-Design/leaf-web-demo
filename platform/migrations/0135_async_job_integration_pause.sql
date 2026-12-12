ALTER TABLE async_jobs DROP CONSTRAINT IF EXISTS async_jobs_status_check;
ALTER TABLE async_jobs ADD CONSTRAINT async_jobs_status_check
  CHECK (status IN ('submitted', 'running', 'approval_required', 'complete', 'failed'));

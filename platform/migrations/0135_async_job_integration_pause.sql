-- This widens the async_jobs status CHECK defined in 0011 by one value (approval_required) and removes none.
-- expand-contract: contract-of=0011
ALTER TABLE async_jobs DROP CONSTRAINT IF EXISTS async_jobs_status_check;
ALTER TABLE async_jobs ADD CONSTRAINT async_jobs_status_check
  CHECK (status IN ('submitted', 'running', 'approval_required', 'complete', 'failed'));

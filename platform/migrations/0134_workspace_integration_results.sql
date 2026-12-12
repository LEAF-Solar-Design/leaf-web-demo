CREATE TABLE IF NOT EXISTS workspace_integration_results (
    approval_id TEXT PRIMARY KEY,
    org_id UUID NOT NULL REFERENCES orgs(org_id) ON DELETE CASCADE,
    subject_id TEXT NOT NULL,
    job_id TEXT NOT NULL,
    result_json JSONB NOT NULL CHECK (octet_length(result_json::text) <= 262144),
    receipt_id TEXT NOT NULL,
    expires_at TIMESTAMPTZ NOT NULL DEFAULT (now() + interval '10 minutes')
);

CREATE INDEX IF NOT EXISTS workspace_integration_results_expiry
    ON workspace_integration_results (expires_at);

-- expand-contract: expand-only
-- Record admission before dispatch. Store neither source material nor credentials.
CREATE TABLE IF NOT EXISTS browser_source_stage_admissions (
    project_id UUID NOT NULL,
    tenant_id UUID NOT NULL,
    actor_binding_id UUID NOT NULL,
    source_request_id UUID NOT NULL,
    payload_digest TEXT NOT NULL CHECK (payload_digest ~ '^[0-9a-f]{64}$'),
    state TEXT NOT NULL CHECK (state IN ('staging', 'completed', 'unknown')),
    error_status INTEGER CHECK (error_status IN (403,404,409,413,422,503)),
    error_diagnostic JSONB,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, project_id, source_request_id)
);

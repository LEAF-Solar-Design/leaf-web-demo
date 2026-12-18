-- expand-contract: expand-only
SET lock_timeout = '5s';

-- Account jobs can span projects, including accounts with no projects.
CREATE TABLE IF NOT EXISTS studio_data_exports (
    export_id UUID PRIMARY KEY,
    org_id UUID NOT NULL REFERENCES orgs(org_id) ON DELETE CASCADE,
    user_id UUID NOT NULL,
    binding_id UUID NOT NULL,
    idempotency_key TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'queued',
    lease_token UUID,
    lease_until TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT studio_data_exports_binding FOREIGN KEY (org_id, binding_id)
        REFERENCES identity_bindings(platform_tenant_id, binding_id) ON DELETE CASCADE,
    CONSTRAINT studio_data_exports_replay UNIQUE (org_id, user_id, idempotency_key),
    CONSTRAINT studio_data_exports_state CHECK (state IN ('queued','running','completed','failed')),
    CONSTRAINT studio_data_exports_lease CHECK (
        (state = 'running' AND lease_token IS NOT NULL AND lease_until IS NOT NULL)
        OR (state <> 'running' AND lease_token IS NULL AND lease_until IS NULL))
);

CREATE UNIQUE INDEX IF NOT EXISTS studio_data_exports_active
    ON studio_data_exports(org_id, user_id) WHERE state IN ('queued','running');

-- expand-contract: expand-only
SET lock_timeout = '5s';

CREATE TABLE IF NOT EXISTS app_session_turn_variants (
    session_id TEXT NOT NULL,
    tenant_id TEXT NOT NULL,
    org_id UUID NOT NULL,
    project_id UUID NOT NULL,
    group_id TEXT NOT NULL,
    turn_index INTEGER NOT NULL,
    variant_index INTEGER NOT NULL,
    branch_json JSONB NOT NULL,
    active BOOLEAN NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (session_id, group_id, variant_index),
    CONSTRAINT app_session_turn_variants_scope FOREIGN KEY (session_id, org_id, project_id)
        REFERENCES app_sessions(session_id, org_id, project_id) ON DELETE CASCADE,
    CONSTRAINT app_session_turn_variants_tenant CHECK (tenant_id = org_id::text),
    CONSTRAINT app_session_turn_variants_position CHECK (turn_index > 0 AND variant_index > 0)
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_app_session_turn_variants_active
    ON app_session_turn_variants(session_id, turn_index) WHERE active;

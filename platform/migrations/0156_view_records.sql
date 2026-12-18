-- expand-contract: expand-only
SET lock_timeout = '5s';

CREATE TABLE IF NOT EXISTS view_records (
    token_hash TEXT PRIMARY KEY,
    org_id UUID NOT NULL,
    user_id UUID NOT NULL,
    project_id UUID NOT NULL,
    drawing_id TEXT,
    version_id TEXT,
    view_json JSONB NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at TIMESTAMPTZ NOT NULL DEFAULT (now() + interval '10 minutes'),
    redeemed_at TIMESTAMPTZ,
    CONSTRAINT view_records_project FOREIGN KEY (org_id, project_id)
        REFERENCES projects(org_id, project_id) ON DELETE CASCADE
);

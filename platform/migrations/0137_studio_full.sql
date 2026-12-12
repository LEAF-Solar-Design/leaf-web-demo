-- expand-contract: expand-only
-- Roll back by reverting the Full Studio routes. Keep the one-time grants.
SET lock_timeout = '5s';

-- The subject digest is tenant-specific. No project or provider entitlements
-- are mutated here. Deleting the workspace removes its grant and event rows.
CREATE TABLE IF NOT EXISTS studio_full_access (
    subject_digest TEXT PRIMARY KEY CHECK (subject_digest ~ '^[0-9a-f]{64}$'),
    org_id UUID NOT NULL REFERENCES orgs(org_id) ON DELETE CASCADE,
    started_at TIMESTAMPTZ,
    dismissed_until TIMESTAMPTZ,
    paid_count_at_start INTEGER,
    conversion_observed_at TIMESTAMPTZ,
    CHECK ((started_at IS NULL) = (paid_count_at_start IS NULL)),
    CHECK (paid_count_at_start >= 0),
    CHECK (conversion_observed_at IS NULL OR started_at IS NOT NULL)
);
CREATE INDEX IF NOT EXISTS studio_full_access_org ON studio_full_access(org_id);

CREATE TABLE IF NOT EXISTS studio_full_events (
    subject_digest TEXT NOT NULL REFERENCES studio_full_access(subject_digest) ON DELETE CASCADE,
    request_digest TEXT NOT NULL CHECK (request_digest ~ '^[0-9a-f]{64}$'),
    event TEXT NOT NULL CHECK (event IN ('shown','preview','dismissed','irrelevant',
        'entered','advanced_action','task_complete','returned','plans','retained')),
    reason TEXT NOT NULL CHECK (reason IN ('interfaces','workflow','source','debug',
        'versions','integration','team','manual')),
    occurred_at TIMESTAMPTZ NOT NULL DEFAULT statement_timestamp(),
    PRIMARY KEY(subject_digest, request_digest)
);

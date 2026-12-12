-- 0134_studio_tickets.sql
-- expand-contract: expand-only
-- Studio support. Roll back by disabling intake and retaining the tables.
SET lock_timeout = '5s';

CREATE TABLE IF NOT EXISTS studio_tickets (
    id TEXT PRIMARY KEY,
    owner TEXT NOT NULL,
    request_id TEXT NOT NULL,
    report TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN
        ('open','working','submitted','ready','closed','goal','planned','deferred')),
    version INTEGER NOT NULL CHECK (version > 0),
    instructions TEXT NOT NULL DEFAULT '',
    comment TEXT NOT NULL DEFAULT '',
    updated_at BIGINT NOT NULL,
    created_at BIGINT NOT NULL DEFAULT EXTRACT(EPOCH FROM now())::bigint,
    candidate TEXT NOT NULL DEFAULT '',
    submission TEXT NOT NULL DEFAULT '',
    lease_until BIGINT NOT NULL DEFAULT 0,
    UNIQUE(owner, request_id)
);
CREATE INDEX IF NOT EXISTS studio_ticket_owner_time ON studio_tickets(owner,created_at);
CREATE INDEX IF NOT EXISTS studio_ticket_queue ON studio_tickets(status,updated_at,id);

CREATE TABLE IF NOT EXISTS studio_ticket_history (
    ticket TEXT NOT NULL REFERENCES studio_tickets(id),
    version INTEGER NOT NULL,
    status TEXT NOT NULL,
    at BIGINT NOT NULL,
    detail TEXT NOT NULL,
    PRIMARY KEY(ticket, version)
);

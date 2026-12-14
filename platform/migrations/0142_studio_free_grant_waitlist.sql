SET lock_timeout = '5s';

-- Studio Lite free AI grant daily-cap waitlist (platform/studio_free_grants.py).
-- Additive only.
--
-- When the global free_grant_day cap (LEAF_STUDIO_FREE_GRANT_DAILY_USD) has less
-- headroom than one grant, a NEW account (no grant account yet) is queued here
-- instead of receiving its grant; the admission sweep admits queued rows FIFO
-- when the cap refreshes at 00:00 UTC or is raised. Accounts that already have a
-- grant account are never queued.
--
-- org_id         the queued org; one row per org (idempotent queueing keeps the
--                original queued_at).
-- identity_hmac  HMAC-SHA256 hex of the Auth0 subject (same derivation as the
--                0141 claims), recorded with the row.
-- subject_ref    the Auth0 subject the admission sweep passes to
--                ensure_free_grant. An identifier, not a secret; never logged
--                and never returned by any API.
-- admitted_at    set when the org received its grant (sweep or self-admission).
-- emailed_at     set by the S5 admission email sender.
--
-- No foreign key to orgs, like the 0141 claims; offboarding deletes the org's
-- row explicitly (platform/offboard.py).
CREATE TABLE IF NOT EXISTS studio_free_grant_waitlist (
    org_id UUID NOT NULL,
    identity_hmac TEXT NOT NULL,
    subject_ref TEXT NOT NULL,
    queued_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    admitted_at TIMESTAMPTZ,
    emailed_at TIMESTAMPTZ,
    CONSTRAINT studio_free_grant_waitlist_pkey PRIMARY KEY (org_id),
    CONSTRAINT studio_free_grant_waitlist_identity_check
        CHECK (identity_hmac ~ '^[0-9a-f]{64}$')
);

-- FIFO order of the un-admitted queue: position, head-of-queue and the sweep read it.
CREATE INDEX IF NOT EXISTS studio_free_grant_waitlist_queue_idx
    ON studio_free_grant_waitlist (queued_at, org_id) WHERE admitted_at IS NULL;

-- One row per UTC day on which the free grant daily cap was first reached, so the
-- free_grant_daily_cap_reached alarm fires at most once per day per database.
CREATE TABLE IF NOT EXISTS studio_free_grant_cap_days (
    day TEXT NOT NULL,
    reached_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT studio_free_grant_cap_days_pkey PRIMARY KEY (day),
    CONSTRAINT studio_free_grant_cap_days_day_check
        CHECK (day ~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}$')
);

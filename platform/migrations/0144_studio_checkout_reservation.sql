SET lock_timeout = '5s';

-- One pending Stripe checkout per Studio workspace (platform/studio_stripe.py).
-- Expand-only: every column is nullable or has a constant default, so code
-- that predates this migration keeps working. No provider keys or URLs.
ALTER TABLE studio_accounts
    ADD COLUMN IF NOT EXISTS checkout_attempt TEXT,
    ADD COLUMN IF NOT EXISTS checkout_digest TEXT,
    ADD COLUMN IF NOT EXISTS checkout_expires BIGINT,
    ADD COLUMN IF NOT EXISTS checkout_session TEXT,
    ADD COLUMN IF NOT EXISTS checkout_subscription TEXT,
    ADD COLUMN IF NOT EXISTS checkout_unresolved INT NOT NULL DEFAULT 0;

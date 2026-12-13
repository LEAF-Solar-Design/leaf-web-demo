-- One pending checkout per workspace. No provider keys or redirect URLs.
ALTER TABLE studio_accounts ADD COLUMN IF NOT EXISTS checkout_attempt text;
ALTER TABLE studio_accounts ADD COLUMN IF NOT EXISTS checkout_digest text;
ALTER TABLE studio_accounts ADD COLUMN IF NOT EXISTS checkout_expires bigint;

ALTER TABLE studio_accounts ADD COLUMN IF NOT EXISTS checkout_subscription text;

ALTER TABLE studio_accounts ADD COLUMN IF NOT EXISTS checkout_session text;
ALTER TABLE studio_accounts ADD COLUMN IF NOT EXISTS checkout_unresolved integer NOT NULL DEFAULT 0;

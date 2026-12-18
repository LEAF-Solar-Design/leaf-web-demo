-- expand-contract: expand-only
SET lock_timeout = '5s';

-- The acceptance UUID and server timestamp double as the receipt ID and time.
-- Legacy rows and Terms-only writes leave all three signature fields null.
ALTER TABLE studio_terms_acceptances
    ADD COLUMN IF NOT EXISTS disclaimer_version TEXT,
    ADD COLUMN IF NOT EXISTS signed_name TEXT,
    ADD COLUMN IF NOT EXISTS signed_at TIMESTAMPTZ;

CREATE UNIQUE INDEX IF NOT EXISTS studio_disclaimer_receipt_idx
    ON studio_terms_acceptances (principal_kind, principal_id, actor_binding_id,
                                 terms_version, privacy_version, disclaimer_version)
    WHERE disclaimer_version IS NOT NULL;

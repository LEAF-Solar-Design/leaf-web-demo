SET lock_timeout = '5s';

-- Allow offboard_org to scrub org name PII on the deleted-org tombstone
-- while keeping org_id, status='deleted', and audit timestamps (0001/0002).
ALTER TABLE orgs ALTER COLUMN name DROP NOT NULL;

-- Offboarding also erases invitation receipts and review decisions. Their
-- append-only triggers (0095, 0109) had no offboarding exception, so one
-- receipt aborted the whole purge. Same rule as leaf_reject_ledger_mutation
-- (0003): a delete passes only while the owning org is 'offboarding'.
CREATE OR REPLACE FUNCTION reject_org_invitation_receipt_mutation()
RETURNS TRIGGER AS $$
BEGIN
  IF TG_OP = 'DELETE' AND EXISTS (
    SELECT 1 FROM orgs WHERE org_id = OLD.org_id AND status = 'offboarding'
  ) THEN
    RETURN OLD;
  END IF;
  RAISE EXCEPTION 'org invitation receipts are append-only';
END;
$$ LANGUAGE plpgsql;

CREATE OR REPLACE FUNCTION customization_review_immutable() RETURNS trigger AS $$
BEGIN
  IF TG_OP = 'DELETE' AND EXISTS (
    SELECT 1 FROM orgs WHERE org_id::text = OLD.tenant_id AND status = 'offboarding'
  ) THEN
    RETURN OLD;
  END IF;
  RAISE EXCEPTION 'Customization review decisions are immutable';
END;
$$ LANGUAGE plpgsql;

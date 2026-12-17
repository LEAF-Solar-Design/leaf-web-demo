SET lock_timeout = '5s';

-- Studio usage windows (platform/studio_stripe.py) gain a terminal 'forgiven'
-- status. Operator decision 2026-12-16: a manual void in Stripe forgives the
-- usage on that invoice; it is never billed again. invoice.voided moves the
-- matching pending or failed window to 'forgiven' with its usage still stamped
-- and its Stripe ids kept, so no claim, resume or attach path selects it again
-- and the failed-window check no longer holds the account past_due.
-- Expand-only: this widens the value-list CHECK (every existing value stays
-- valid, no row is rewritten), so the previous image keeps working.
ALTER TABLE studio_usage_invoices DROP CONSTRAINT IF EXISTS studio_usage_invoices_status_check;
ALTER TABLE studio_usage_invoices ADD CONSTRAINT studio_usage_invoices_status_check CHECK (status IN ('pending', 'paid', 'failed', 'forgiven'));

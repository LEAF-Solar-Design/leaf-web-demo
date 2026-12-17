SET lock_timeout = '5s';

-- Studio usage windows (platform/studio_stripe.py) gain a terminal 'forgiven'
-- status. Operator decision 2026-12-16: a manual void in Stripe forgives the
-- usage on that invoice; it is never billed again. invoice.voided moves the
-- matching pending or failed window to 'forgiven' with its usage still stamped
-- and its Stripe ids kept, so no claim, resume or attach path selects it again
-- and the failed-window check no longer holds the account past_due.
-- Widens the value-list CHECK: every existing value stays valid and no row is
-- rewritten. It is NOT safe for the previous image: that image pins the exact
-- three-value array in its readiness check (platform/db.py), so with this
-- constraint applied it fails assert_schema_current and refuses to start
-- (a restart, a scale-out or a rollback). Apply this only in the deploy that
-- replaces every task with an image that pins this CHECK by token membership
-- (which itself requires this migration in its ledger): no mixed-version
-- overlap. Roll forward only once this is applied. To roll back the image,
-- first re-narrow the constraint by hand (drop it and re-add the three-value
-- CHECK) while no 'forgiven' row exists.
ALTER TABLE studio_usage_invoices DROP CONSTRAINT IF EXISTS studio_usage_invoices_status_check;
ALTER TABLE studio_usage_invoices ADD CONSTRAINT studio_usage_invoices_status_check CHECK (status IN ('pending', 'paid', 'failed', 'forgiven'));

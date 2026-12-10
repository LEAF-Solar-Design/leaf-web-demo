-- 0127_studio_stripe_billing.sql
-- New Studio P4-S5: Stripe subscriptions, signed webhook ledger and metered
-- usage invoicing (platform/studio_stripe.py). Money path.
-- Additive only: three new tables, one new nullable column and one partial
-- index on studio_usage_events (0125). Nothing existing changes.
-- Rollback: stop calling studio_stripe and keep these tables.
--
-- Money is NUMERIC(12,6) USD like 0125. NaN is refused explicitly because
-- PostgreSQL orders NaN above every number. stripe_invoice_item_id records the
-- Stripe invoice item a window attached, so a retried webhook or a resumed
-- usage invoice never attaches the same window twice.
--
-- subscription_paid_count counts paid subscription-cycle invoices only (the
-- $9.99 create, each renewal); usage-window invoices never touch it, so it
-- alone sets the month-one usage ceiling.

SET lock_timeout = '5s';

CREATE TABLE IF NOT EXISTS studio_accounts (
  org_id UUID NOT NULL,
  plan TEXT NOT NULL DEFAULT 'none',
  status TEXT NOT NULL DEFAULT 'inactive',
  stripe_customer TEXT,
  stripe_subscription_id TEXT,
  period_end TIMESTAMPTZ,
  subscription_paid_count INTEGER NOT NULL DEFAULT 0,
  next_invoice_window_seq INTEGER NOT NULL DEFAULT 1,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  CONSTRAINT studio_accounts_pkey PRIMARY KEY (org_id),
  CONSTRAINT studio_accounts_org_fkey FOREIGN KEY (org_id)
    REFERENCES orgs (org_id) ON DELETE CASCADE,
  CONSTRAINT studio_accounts_plan_check
    CHECK (plan IN ('none', 'studio_byok', 'studio_usage')),
  CONSTRAINT studio_accounts_status_check
    CHECK (status IN ('inactive', 'active', 'past_due', 'canceled')),
  CONSTRAINT studio_accounts_stripe_customer_key UNIQUE (stripe_customer),
  CONSTRAINT studio_accounts_stripe_subscription_id_key UNIQUE (stripe_subscription_id),
  CONSTRAINT studio_accounts_subscription_paid_count_check
    CHECK (subscription_paid_count >= 0),
  CONSTRAINT studio_accounts_next_invoice_window_seq_check CHECK (next_invoice_window_seq >= 1)
);

CREATE TABLE IF NOT EXISTS stripe_events (
  event_id TEXT NOT NULL,
  event_type TEXT NOT NULL,
  payload_sha256 TEXT NOT NULL,
  received_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  CONSTRAINT stripe_events_pkey PRIMARY KEY (event_id),
  CONSTRAINT stripe_events_payload_sha256_check CHECK (payload_sha256 ~ '^[0-9a-f]{64}$')
);

CREATE TABLE IF NOT EXISTS studio_usage_invoices (
  invoice_window_id TEXT NOT NULL,
  org_id UUID NOT NULL,
  stripe_invoice_id TEXT,
  stripe_invoice_item_id TEXT,
  amount_usd NUMERIC(12,6) NOT NULL,
  status TEXT NOT NULL,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  paid_at TIMESTAMPTZ,
  CONSTRAINT studio_usage_invoices_pkey PRIMARY KEY (invoice_window_id),
  CONSTRAINT studio_usage_invoices_account_fkey FOREIGN KEY (org_id)
    REFERENCES studio_accounts (org_id) ON DELETE CASCADE,
  CONSTRAINT studio_usage_invoices_stripe_invoice_id_key UNIQUE (stripe_invoice_id),
  CONSTRAINT studio_usage_invoices_stripe_invoice_item_id_key UNIQUE (stripe_invoice_item_id),
  CONSTRAINT studio_usage_invoices_amount_check
    CHECK (amount_usd > 0 AND amount_usd <> 'NaN'),
  CONSTRAINT studio_usage_invoices_status_check
    CHECK (status IN ('pending', 'paid', 'failed'))
);

CREATE INDEX IF NOT EXISTS studio_usage_invoices_org_status
  ON studio_usage_invoices (org_id, status, created_at);

ALTER TABLE studio_usage_events ADD COLUMN IF NOT EXISTS invoiced_window_id TEXT
  CONSTRAINT studio_usage_events_invoiced_window_fkey
  REFERENCES studio_usage_invoices (invoice_window_id);

CREATE INDEX IF NOT EXISTS studio_usage_events_unbilled_org_idx
  ON studio_usage_events (principal_id, created_at)
  WHERE principal_kind = 'org' AND payer = 'leaf_usage' AND invoiced_window_id IS NULL;

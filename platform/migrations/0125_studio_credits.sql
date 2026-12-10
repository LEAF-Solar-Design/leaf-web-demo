-- 0125_studio_credits.sql
-- expand-contract: expand-only
-- New Studio P4-S1: credits ledger core (platform/studio_credits.py).
-- Additive only: five new tables, no existing table or constraint changes.
-- Rollback: stop calling studio_credits and keep these tables.
--
-- Money is NUMERIC(12,6) USD. NaN is refused explicitly because PostgreSQL
-- orders NaN above every number, so a bare "x >= 0" check would admit it.
-- Daily cap counters are BIGINT micro-USD (1 USD = 1000000) because the shared
-- counter primitive (platform/counters.py) is integer-valued.

SET lock_timeout = '5s';

CREATE TABLE IF NOT EXISTS studio_credit_accounts (
  principal_kind TEXT NOT NULL,
  principal_id TEXT NOT NULL,
  granted_usd NUMERIC(12,6) NOT NULL,
  settled_usd NUMERIC(12,6) NOT NULL DEFAULT 0,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  CONSTRAINT studio_credit_accounts_pkey PRIMARY KEY (principal_kind, principal_id),
  CONSTRAINT studio_credit_accounts_kind_check CHECK (principal_kind IN ('guest', 'org')),
  CONSTRAINT studio_credit_accounts_id_check
    CHECK (char_length(principal_id) BETWEEN 1 AND 200),
  CONSTRAINT studio_credit_accounts_granted_check
    CHECK (granted_usd >= 0 AND granted_usd <> 'NaN'),
  CONSTRAINT studio_credit_accounts_settled_check
    CHECK (settled_usd >= 0 AND settled_usd <> 'NaN')
);

CREATE TABLE IF NOT EXISTS studio_credit_holds (
  hold_id UUID NOT NULL,
  principal_kind TEXT NOT NULL,
  principal_id TEXT NOT NULL,
  turn_ref TEXT NOT NULL,
  amount_usd NUMERIC(12,6) NOT NULL,
  payer TEXT NOT NULL,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  settled_at TIMESTAMPTZ,
  settled_usd NUMERIC(12,6),
  CONSTRAINT studio_credit_holds_pkey PRIMARY KEY (hold_id),
  CONSTRAINT studio_credit_holds_turn_ref_key UNIQUE (turn_ref),
  CONSTRAINT studio_credit_holds_account_fkey FOREIGN KEY (principal_kind, principal_id)
    REFERENCES studio_credit_accounts (principal_kind, principal_id),
  CONSTRAINT studio_credit_holds_turn_ref_check CHECK (char_length(turn_ref) BETWEEN 1 AND 200),
  CONSTRAINT studio_credit_holds_amount_check
    CHECK (amount_usd > 0 AND amount_usd <> 'NaN'),
  CONSTRAINT studio_credit_holds_payer_check
    CHECK (payer IN ('leaf_trial', 'leaf_usage', 'byok')),
  CONSTRAINT studio_credit_holds_settled_check
    CHECK ((settled_at IS NULL AND settled_usd IS NULL)
        OR (settled_at IS NOT NULL AND settled_usd >= 0 AND settled_usd <> 'NaN'))
);

-- One turn at a time: at most one open hold per principal, enforced by the
-- database as well as by reserve().
CREATE UNIQUE INDEX IF NOT EXISTS studio_credit_holds_one_open
  ON studio_credit_holds (principal_kind, principal_id)
  WHERE settled_at IS NULL;
CREATE INDEX IF NOT EXISTS studio_credit_holds_open_age
  ON studio_credit_holds (created_at)
  WHERE settled_at IS NULL;

-- The exact daily counter rows a hold charged, so settle() releases the
-- unused part from the same day's counters even after midnight.
CREATE TABLE IF NOT EXISTS studio_credit_hold_caps (
  hold_id UUID NOT NULL,
  counter_key TEXT NOT NULL,
  charged_micro BIGINT NOT NULL,
  CONSTRAINT studio_credit_hold_caps_pkey PRIMARY KEY (hold_id, counter_key),
  CONSTRAINT studio_credit_hold_caps_hold_fkey FOREIGN KEY (hold_id)
    REFERENCES studio_credit_holds (hold_id),
  CONSTRAINT studio_credit_hold_caps_charged_check CHECK (charged_micro > 0)
);

CREATE TABLE IF NOT EXISTS studio_credit_counters (
  namespace TEXT NOT NULL,
  counter_key TEXT NOT NULL,
  value BIGINT NOT NULL,
  updated_at TIMESTAMPTZ NOT NULL,
  CONSTRAINT studio_credit_counters_pkey PRIMARY KEY (namespace, counter_key),
  CONSTRAINT studio_credit_counters_value_check CHECK (value >= 0)
);

CREATE TABLE IF NOT EXISTS studio_usage_events (
  event_id UUID NOT NULL,
  principal_kind TEXT NOT NULL,
  principal_id TEXT NOT NULL,
  turn_ref TEXT NOT NULL,
  usd NUMERIC(12,6) NOT NULL,
  source TEXT NOT NULL,
  payer TEXT NOT NULL,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  CONSTRAINT studio_usage_events_pkey PRIMARY KEY (event_id),
  CONSTRAINT studio_usage_events_turn_ref_key UNIQUE (turn_ref),
  CONSTRAINT studio_usage_events_account_fkey FOREIGN KEY (principal_kind, principal_id)
    REFERENCES studio_credit_accounts (principal_kind, principal_id),
  CONSTRAINT studio_usage_events_usd_check CHECK (usd >= 0 AND usd <> 'NaN'),
  CONSTRAINT studio_usage_events_source_check CHECK (source IN ('turn_usage', 'full_hold')),
  CONSTRAINT studio_usage_events_payer_check
    CHECK (payer IN ('leaf_trial', 'leaf_usage', 'byok'))
);

CREATE INDEX IF NOT EXISTS studio_usage_events_principal_period
  ON studio_usage_events (principal_kind, principal_id, created_at);

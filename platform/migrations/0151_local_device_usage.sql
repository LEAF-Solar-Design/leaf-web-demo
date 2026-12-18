SET lock_timeout = '5s';

-- LocalLink local-model turn meter (DESIGN 3.8, v2 A1; platform/studio_credits.py
-- record_local_usage). Additive only: a sibling of studio_usage_events, which keeps
-- its account foreign key and source/payer checks byte for byte, so hosted billing
-- and invoicing never read these rows. One row per completed or failed local turn
-- (turn_ref is unique: a repeated write is a no-op). A local turn costs Leaf no
-- model money, so credit_usd is always exactly 0. Token counts come from the
-- model's final usage chunk or are NULL; they are never estimated.
CREATE TABLE IF NOT EXISTS studio_local_usage_events (
  event_id UUID NOT NULL,
  principal_kind TEXT NOT NULL,
  principal_id TEXT NOT NULL,
  turn_ref TEXT NOT NULL,
  provider TEXT NOT NULL,
  device_id UUID NOT NULL,
  model TEXT NOT NULL,
  prompt_tokens BIGINT,
  completion_tokens BIGINT,
  duration_ms BIGINT NOT NULL,
  outcome TEXT NOT NULL,
  credit_usd NUMERIC(12, 6) NOT NULL DEFAULT 0,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  CONSTRAINT studio_local_usage_events_pkey PRIMARY KEY (event_id),
  CONSTRAINT studio_local_usage_events_turn_ref_key UNIQUE (turn_ref),
  CONSTRAINT studio_local_usage_events_principal_kind_check
    CHECK (principal_kind IN ('guest', 'org')),
  CONSTRAINT studio_local_usage_events_provider_check CHECK (provider = 'local_device'),
  CONSTRAINT studio_local_usage_events_credit_check CHECK (credit_usd = 0),
  CONSTRAINT studio_local_usage_events_tokens_check
    CHECK ((prompt_tokens IS NULL OR prompt_tokens >= 0)
       AND (completion_tokens IS NULL OR completion_tokens >= 0)),
  CONSTRAINT studio_local_usage_events_duration_check CHECK (duration_ms >= 0),
  CONSTRAINT studio_local_usage_events_outcome_check CHECK (outcome IN ('completed', 'failed'))
);
CREATE INDEX IF NOT EXISTS studio_local_usage_events_principal_period
  ON studio_local_usage_events (principal_kind, principal_id, created_at);

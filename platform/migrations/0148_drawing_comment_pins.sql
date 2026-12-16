-- Full Studio COL-02: shared drawing comment pins with reply threads.
-- Expand only: two new tables and one index. Nothing existing is altered.
-- Rollback stops serving /comments routes and retains both tables.
SET lock_timeout = '5s';

CREATE TABLE IF NOT EXISTS drawing_comment_pins (
  pin_id UUID PRIMARY KEY,
  org_id UUID NOT NULL,
  project_id UUID NOT NULL,
  drawing_id UUID NOT NULL,
  number INTEGER NOT NULL,
  status TEXT NOT NULL DEFAULT 'open',
  anchor_kind TEXT NOT NULL,
  anchor_handle TEXT,
  anchor_x DOUBLE PRECISION NOT NULL,
  anchor_y DOUBLE PRECISION NOT NULL,
  anchor_label TEXT,
  body TEXT NOT NULL,
  author_binding_id UUID NOT NULL,
  created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
  updated_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
  resolved_at TIMESTAMPTZ,
  resolved_by_binding_id UUID,
  CONSTRAINT drawing_comment_pins_number_key
    UNIQUE (org_id, project_id, drawing_id, number),
  CONSTRAINT drawing_comment_pins_scope_key
    UNIQUE (pin_id, org_id, project_id),
  CONSTRAINT drawing_comment_pins_artifact_fk
    FOREIGN KEY (drawing_id, project_id, org_id)
    REFERENCES drawing_artifacts(drawing_id, project_id, org_id)
    ON DELETE CASCADE,
  CONSTRAINT drawing_comment_pins_author_fk
    FOREIGN KEY (org_id, author_binding_id)
    REFERENCES identity_bindings(platform_tenant_id, binding_id),
  CONSTRAINT drawing_comment_pins_resolver_fk
    FOREIGN KEY (org_id, resolved_by_binding_id)
    REFERENCES identity_bindings(platform_tenant_id, binding_id),
  CONSTRAINT drawing_comment_pins_number_check CHECK (number BETWEEN 1 AND 1000000),
  CONSTRAINT drawing_comment_pins_status_check CHECK (
    (status = 'open' AND resolved_at IS NULL AND resolved_by_binding_id IS NULL)
    OR (status = 'resolved' AND resolved_at IS NOT NULL
      AND resolved_by_binding_id IS NOT NULL)
  ),
  CONSTRAINT drawing_comment_pins_anchor_check CHECK (
    ((anchor_kind = 'object' AND anchor_handle ~ '^[0-9A-F]{1,16}$')
      OR (anchor_kind = 'point' AND anchor_handle IS NULL AND anchor_label IS NULL))
    AND anchor_x BETWEEN -1e15 AND 1e15
    AND anchor_y BETWEEN -1e15 AND 1e15
    AND (anchor_label IS NULL OR char_length(anchor_label) BETWEEN 1 AND 120)
  ),
  CONSTRAINT drawing_comment_pins_body_check CHECK (char_length(body) BETWEEN 1 AND 2000)
);

CREATE INDEX IF NOT EXISTS drawing_comment_pins_status_idx
  ON drawing_comment_pins (org_id, project_id, drawing_id, status, number);

CREATE TABLE IF NOT EXISTS drawing_comment_replies (
  reply_id UUID PRIMARY KEY,
  pin_id UUID NOT NULL,
  org_id UUID NOT NULL,
  project_id UUID NOT NULL,
  body TEXT NOT NULL,
  author_binding_id UUID NOT NULL,
  created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
  CONSTRAINT drawing_comment_replies_pin_fk
    FOREIGN KEY (pin_id, org_id, project_id)
    REFERENCES drawing_comment_pins(pin_id, org_id, project_id)
    ON DELETE CASCADE,
  CONSTRAINT drawing_comment_replies_author_fk
    FOREIGN KEY (org_id, author_binding_id)
    REFERENCES identity_bindings(platform_tenant_id, binding_id),
  CONSTRAINT drawing_comment_replies_body_check CHECK (char_length(body) BETWEEN 1 AND 2000)
);

CREATE INDEX IF NOT EXISTS drawing_comment_replies_pin_idx
  ON drawing_comment_replies (pin_id, created_at, reply_id);

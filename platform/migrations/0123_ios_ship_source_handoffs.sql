-- expand-contract: expand-only
CREATE TABLE IF NOT EXISTS ios_ship_source_handoffs (
  org_id UUID NOT NULL,
  project_id UUID NOT NULL,
  source_request_id UUID NOT NULL,
  source_revision TEXT NOT NULL CHECK (source_revision ~ '^[0-9a-f]{40}$'),
  bundle_sha256 TEXT CHECK (bundle_sha256 ~ '^[0-9a-f]{64}$'),
  receipt_digest TEXT CHECK (receipt_digest ~ '^sha256:[0-9a-f]{64}$'),
  state TEXT NOT NULL CHECK (state IN ('exporting', 'uploaded', 'importing', 'imported', 'refused', 'stalled')),
  reason TEXT CHECK (reason IN ('receipt_digest_mismatch', 'path_binding_mismatch',
    'tree_digest_mismatch', 'bundle_identity_mismatch', 'bundle_unavailable', 'catalog_conflict', 'transient')),
  attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
  last_error_code TEXT CHECK (last_error_code IN ('export_unavailable', 'put_failed', 'send_failed', 'object_conflict')),
  next_attempt_at TIMESTAMPTZ,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  PRIMARY KEY (org_id, project_id, source_revision),
  FOREIGN KEY (org_id, project_id) REFERENCES projects(org_id, project_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS ios_ship_source_handoffs_due_idx
  ON ios_ship_source_handoffs (org_id, project_id, next_attempt_at)
  WHERE state IN ('exporting', 'uploaded');
CREATE INDEX IF NOT EXISTS ios_ship_source_handoffs_recent_idx
  ON ios_ship_source_handoffs (org_id, project_id, created_at DESC);

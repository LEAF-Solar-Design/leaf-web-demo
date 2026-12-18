"""Database access: lazy shared connection pool + cursor helpers.

Mirrors the orchestration platform's tenancy idiom (shared-pool lazy connect,
injectable client). Reads DATABASE_URL from the environment, falling back to
platform/.env.local (gitignored). Prepared statements are disabled
(prepare_threshold=None) so the store works over a pgbouncer/Neon pooled endpoint
as well as a direct one.

This file is on the prewarm relay's MIGRATION SURFACE, together with
platform/migrations/. A PR that changes either one is refused staging by
.github/workflows/prewarm-staging-cutover.yml, so its merge takes the ordinary
warm path and runs migrations the normal way. That is deliberate and costs the
PR only a speed optimisation, but it is not obvious from here, so: if you touch
this file you will not get a pre-warmed cutover.
"""
from __future__ import annotations

import logging
import os
import re
import threading
import time
from hashlib import sha256
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Mapping, Optional, TypeVar
from urllib.parse import urlsplit

import psycopg
from psycopg.errors import DeadlockDetected, SerializationFailure
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

_LOGGER = logging.getLogger(__name__)

_PKG_DIR = Path(__file__).resolve().parent
_ENV_LOCAL = _PKG_DIR / ".env.local"

_pool: Optional[ConnectionPool] = None
_pool_lock = threading.Lock()
POOL_MAX_SIZE_ENV = "LEAF_DB_POOL_MAX_SIZE"
POOL_MAX_SIZE_DEFAULT = 15
POOL_MAX_SIZE_MIN = 1
POOL_MAX_SIZE_MAX = 50
_T = TypeVar("_T")

_TRANSACTION_ISOLATION = {
    "read committed": "READ COMMITTED",
    "repeatable read": "REPEATABLE READ",
    "serializable": "SERIALIZABLE",
}

_MIGRATION_LEDGER_TABLE = "leaf_schema_migrations"
_MIGRATION_LEDGER_COLUMNS = {"name", "sha256", "applied_at"}

# The minimum schema required by the API and canonical worker. This is a
# compatibility contract, not a provider choice. Additions stay additive so an
# older application can continue to read a database prepared by a newer image.
_REQUIRED_COLUMNS = {
    "view_records": {
        "token_hash", "org_id", "user_id", "project_id", "drawing_id",
        "version_id", "view_json", "created_at", "expires_at", "redeemed_at",
    },
    "studio_data_exports": {
        "export_id", "org_id", "user_id", "binding_id", "idempotency_key",
        "state", "lease_token", "lease_until", "created_at",
    },
    "browser_static_build_admissions": {
        "tenant_id", "organization_id", "project_id", "repo_key", "job_id",
        "actor_binding_id", "source_request_id", "version", "receipt_digest",
        "source_commit", "source_tree",
    },
    "x07_customers": {"customer_key", "profile_id"},
    "x07_profile_versions": {
        "customer_key", "profile_id", "version", "roles_json", "created_at",
    },
    "x07_project_applications": {"project_key", "customer_key", "profile_id", "version"},
    "x07_confirmation_evidence": {"project_key", "drawing_key", "input_version_id", "design_window_json"},
    "project_checkout_custody": {
        "delegation_id", "tenant_id", "confirmation_id", "session_id", "subject",
        "actor_binding_id", "input_binding", "approved_args", "fence", "expires_at",
        "revoked_at", "created_at",
    },
    "org_invitations": {
        "id", "org_id", "token_hash", "role", "label", "created_by_binding_id",
        "created_at", "expires_at", "accepted_at", "accepted_binding_id",
        "revoked_at", "revoked_by_binding_id",
    },
    "org_invitation_receipts": {
        "id", "invitation_id", "org_id", "event", "actor_binding_id", "at",
    },
    "service_login_challenges": {
        "id", "nonce_hash", "environment", "origin", "expires_at", "approved_at",
        "consumed_at", "sealed_token", "subject", "token_expires_at",
    },
    "service_browser_sessions": {
        "binding_id", "secret_hash", "sealed_token", "subject", "environment",
        "origin", "created_at", "expires_at", "revoked_at",
        # Migration 0149: own-session list (label + throttled last-active).
        "client_label", "last_seen_at",
    },
    "lab_layouts": {
        "tenant_id", "doc_id", "sha256", "layout_text", "byte_count", "updated_at",
    },
    "project_solve_exchanges": {
        "job_id", "org_id", "project_id", "drawing_id", "input_version_id",
        "parent_intake_sha256", "graph_revision", "graph_sha256", "frame_id", "phase",
        "grant_ref", "classification", "state", "request_bytes", "request_sha256",
        "response_bytes", "response_sha256", "solver_endpoint", "solver_version",
        "candidate_bytes", "candidate_sha256", "proof_bytes", "proof_sha256",
        "sender_worker", "sender_attempt", "refusal_code", "created_at", "updated_at",
        "grid_id", "send_protocol", "sent_at", "send_principal_sha256",
    },
    # Migration 0104: per-piece custody rows copy project_solve_exchanges (LIKE ... INCLUDING DEFAULTS) plus the piece key.
    # Readiness requires them before piece readers activate (schema first, through the canonical delivery rail).
    "project_solve_piece_exchanges": {
        "job_id", "org_id", "project_id", "drawing_id", "input_version_id",
        "parent_intake_sha256", "graph_revision", "graph_sha256", "frame_id", "phase",
        "grant_ref", "classification", "state", "request_bytes", "request_sha256",
        "response_bytes", "response_sha256", "solver_endpoint", "solver_version",
        "candidate_bytes", "candidate_sha256", "proof_bytes", "proof_sha256",
        "sender_worker", "sender_attempt", "refusal_code", "created_at", "updated_at",
        "grid_id", "send_protocol", "sent_at", "send_principal_sha256",
        "piece_index", "source_hash",
    },
    "demo_sessions": {
        "id", "subject", "tenant_id", "org_id", "created_at", "expires_at",
        "revoked_at", "client_ip_hash",
    },
    "demo_mint_counters": {"day", "scope", "count"},
    "project_sizing_exchanges": {
        "job_id", "org_id", "project_id", "drawing_id", "actor_binding_id",
        "target_settings_id", "admitted_tenant", "grant_ref", "classification",
        "state", "request_bytes", "request_sha256", "response_bytes",
        "response_sha256", "evidence_bytes", "evidence_sha256",
        "sender_worker", "sender_attempt", "refusal_code", "output_version_id",
        "published_worker", "published_attempt", "created_at", "updated_at",
    },
    "project_drawing_checkouts": {
        "org_id", "project_id", "drawing_id", "holder", "holder_binding_id",
        "acquired_at", "expires_at", "fence", "updated_at",
    },
    "engine_change_cards": {
        "card_id", "operation_id", "created_at", "updated_at", "state",
        "incident_fingerprint", "feature_id", "title", "summary", "change",
        "evidence", "acceptance", "deployment_identity", "hold_requested_at",
        "hold_requested_by", "payload_sha256",
    },
    "engine_change_card_reads": {"card_id", "subject", "read_at"},
    "campaign_developer_allocations": {
        "org_id", "project_id", "campaign_id", "allocation_id", "limit_microusd", "max_active", "spent_microusd", "reserved_microusd", "evidence_ref", "created_at",
    },
    "campaign_developer_operations": {
        "operation_id", "org_id", "project_id", "campaign_id", "task_id", "parent_attempt_id", "parent_attempt_fence", "idempotency_key", "request", "current_sequence", "created_at",
    },
    "campaign_developer_reservations": {
        "org_id", "project_id", "campaign_id", "operation_id", "sequence", "developer_attempt_id", "expected_attempt_id", "reservation_microusd", "admitted", "cost_microusd", "receipt_ref", "resources_reconciled", "created_at", "settled_at",
    },
    "campaign_capability_invocations": {
        "job_id", "async_job_id", "org_id", "project_id", "job_org_id", "job_project_id",
        "campaign_id", "link_id", "enrollment_id", "tenant_id", "context", "context_sha256",
        "created_at", "counted_receipt_digest", "counted_receipt_id", "counted_at",
    },
    "campaign_host_operations": {
        "operation_id", "job_id", "org_id", "project_id", "campaign_id", "link_id",
        "enrollment_id", "tenant_id", "machine_id", "service_subject", "input_sha256",
        "profile_selector", "attempt", "fence", "claim_sha256", "lease_expires_at",
        "stage", "outcome", "stage_evidence", "created_at", "updated_at",
    },
    "campaign_attempt_input_sources": {
        "attempt_id", "task_id", "org_id", "project_id", "campaign_id", "fence",
        "repository_id", "commit_sha", "tree_sha", "bundle_sha256", "bundle_bytes",
        "source_fingerprint", "created_at",
    },
    "campaign_attempt_result_sources": {
        "attempt_id", "task_id", "org_id", "project_id", "campaign_id", "fence",
        "repository_id", "commit_sha", "tree_sha", "publication_receipt",
        "publication_receipt_sha256", "result_fingerprint", "created_at",
    },
    "campaign_host_enrollments": {
        "enrollment_id", "org_id", "project_id", "campaign_id", "machine_id", "service_subject",
        "state", "enrolled_by_binding_id", "enabled_by_binding_id", "created_at", "enabled_at", "revoked_at",
    },
    "campaign_capability_links": {
        "link_id", "org_id", "project_id", "campaign_id", "task_id", "enrollment_id", "capability",
        "author_stage_id", "change_set_id", "publication_id", "effective_catalog_id",
        "first_invocation_receipt_id", "second_invocation_receipt_id", "state",
        "catalog_commit", "effective_catalog_digest", "tool_name", "tool_manifest_sha256",
        "tool_source_sha256", "published_at",
    },
    "campaign_dispatch_bindings": {
        "attempt_id", "task_id", "org_id", "project_id", "campaign_id", "fence", "stage",
        "request_id", "machine_id", "run_id", "leaf_id", "registration_id", "root_request_id",
        "gateway_project_id", "source_ref", "packet_digest", "budget_class", "reservation_micro_usd",
        "submission_digest", "binding_fingerprint", "state", "reservation_id", "admitted_at",
        "remote_fencing_token", "verdict_fingerprint", "settled_at", "created_at",
    },
    "campaigns": {
        "campaign_id", "org_id", "project_id", "tenant_id", "principal_id",
        "title", "prompt", "idempotency_key", "submission_fingerprint", "status",
        "dispatch_ref", "created_at", "updated_at",
    },
    "campaign_questions": {
        "question_id", "campaign_id", "org_id", "project_id", "question_key",
        "prompt", "options", "asked_by", "blocks_dispatch", "status", "created_at",
    },
    "campaign_answers": {
        "answer_id", "question_id", "campaign_id", "org_id", "project_id",
        "principal_id", "answer", "answer_fingerprint", "created_at",
    },
    "campaign_tasks": {
        "task_id", "org_id", "project_id", "campaign_id", "task_key", "kind",
        "parent_task_id", "title", "spec", "capability", "stages", "owned_paths",
        "declared_artifacts", "source_sha", "verify_command", "idempotency_key",
        "payload_fingerprint", "status", "current_stage", "fence", "created_at", "updated_at",
    },
    "campaign_task_dependencies": {
        "task_id", "depends_on_task_id", "org_id", "project_id", "campaign_id",
    },
    "campaign_task_questions": {
        "task_id", "question_id", "org_id", "project_id", "campaign_id",
    },
    "campaign_task_attempts": {
        "attempt_id", "task_id", "org_id", "project_id", "campaign_id", "fence",
        "attempt_token_hash", "worker_id", "stage", "outward_operation_key",
        "claimed_at", "deadline_at", "settled_at", "status", "budget_reservation_ref",
    },
    "campaign_stage_receipts": {
        "receipt_id", "task_id", "attempt_id", "org_id", "project_id", "campaign_id",
        "stage", "fence", "outcome", "result", "result_fingerprint", "artifact_ref",
        "outward_operation_key", "resource_identity", "rollback_identity", "verified",
        "reconciles_receipt_id", "created_at",
    },
    "campaign_events": {
        "event_id", "seq", "org_id", "project_id", "campaign_id", "task_id",
        "attempt_id", "fence", "event_type", "payload", "created_at",
    },
    "campaign_releases": {
        "release_id", "org_id", "project_id", "campaign_id", "principal_id",
        "delivery_profile", "status", "contract_version", "contract",
        "idempotency_key", "payload_fingerprint", "next_action", "created_at", "updated_at",
    },
    "campaign_release_contracts": {
        "org_id", "project_id", "campaign_id", "release_id", "contract_version",
        "contract", "reason", "principal_id", "idempotency_key", "payload_fingerprint", "created_at",
    },
    "campaign_release_decisions": {
        "decision_id", "org_id", "project_id", "campaign_id", "release_id",
        "decision_key", "kind", "payload", "decided_by", "payload_fingerprint", "created_at",
    },
    "campaign_release_stages": {
        "stage_id", "seq", "org_id", "project_id", "campaign_id", "release_id",
        "contract_version", "stage", "status", "evidence", "producer",
        "operation_key", "payload_fingerprint", "created_at",
    },
    "arlo_lab_inputs": {"input_version_id", "org_id", "project_id", "example_id",
                        "example_version", "input_sha256", "request_json", "created_at"},
    # Immutable versioned template store (card C2-1R / migration 0049). The
    # table, not server/templates.py's in-process catalog, is authoritative
    # for any (template_id, version) it has published.
    "template_versions": {
        "version_id", "template_id", "version", "content", "content_sha256",
        "published_by", "provenance_source", "created_at",
    },
    # Wave B durable conversation store (0046).
    # Wave B durable conversation messages (0048).
    "conversation_messages": {
        "message_id", "org_id", "project_id", "conversation_id",
        "content", "metadata", "created_by_binding_id",
        "idempotency_key", "created_at",
    },
    "conversations": {
        "conversation_id", "org_id", "project_id", "title",
        "created_by_binding_id", "created_at", "updated_at",
    },
    # P8 server-owned repository authority and durable edit state (0043-0044).
    "project_repository_authorities": {
        "tenant_id", "organization_id", "project_id", "repo_key", "created_at",
    },
    "project_repository_edits": {
        "edit_id", "operation", "source_edit_id", "tenant_id",
        "organization_id", "project_id", "repo_key", "actor_binding_id",
        "writer_lease_id", "writer_lease_generation", "base_commit",
        "staged_head_commit", "staged_tree", "expected_main_commit",
        "receipt_json", "receipt_digest", "changed_paths_digest", "diff_digest",
        "instruction_digest", "state", "version", "idempotency_key",
        "confirmation_id", "observed_private_ref_commit", "observed_main_commit",
        "observed_main_tree", "published_at", "recovery_reason_code",
        "recovered_at", "created_at", "updated_at",
    },
    "project_repository_edit_confirmations": {
        "confirmation_id", "receipt_digest", "approver_binding_id", "tenant_id",
        "organization_id", "project_id", "repo_key", "edit_id",
        "writer_lease_id", "writer_lease_generation", "staged_tree", "issued_at",
        "expires_at", "idempotency_key", "consumed_at",
        "consumed_by_idempotency_key", "consumed_edit_version",
    },
    "project_repository_edit_audit_events": {
        "event_id", "edit_id", "tenant_id", "organization_id", "project_id",
        "repo_key", "source_edit_id", "prior_state", "next_state",
        "actor_binding_id", "approver_binding_id", "writer_lease_id",
        "writer_lease_generation", "base_commit", "staged_head_commit",
        "staged_tree", "expected_main_commit", "observed_private_ref_commit",
        "observed_main_commit", "observed_main_tree", "changed_paths_digest",
        "receipt_digest", "idempotency_key", "result", "reason_code", "event_time",
    },
    # P7 drawing annotation authority (0042). Immutable Git objects hold the
    # content; these rows own the exact effective head and its decision trail.
    "annotation_targets": {
        "tenant_id", "org_id", "project_id", "drawing_id", "version",
        "repository_id", "commit_sha", "tree_sha", "source_receipt_digest",
        "updated_by_binding_id",
    },
    "annotation_batches": {
        "batch_id", "revision", "tenant_id", "org_id", "project_id",
        "drawing_id", "session_id", "kind", "retry_of_batch_id",
        "reverses_batch_id", "base_version", "base_commit", "base_tree",
        "preview_commit", "preview_tree", "reverses_commit", "reverses_tree",
        "repository_id", "source_receipt_digest", "payload_digest", "payload_count",
        "request_key_digest", "request_fingerprint", "state",
        "created_by_binding_id", "lease_expires_at", "decision_key_digest",
        "applied_version", "superseded_at",
    },
    "annotation_audit": {
        "audit_id", "batch_id", "batch_revision", "tenant_id", "org_id", "project_id",
        "drawing_id", "from_state", "to_state", "actor_binding_id",
        "decision_key_digest", "source_receipt_digest", "payload_digest", "payload_count",
        "before_version", "after_version", "before_commit", "before_tree",
        "after_commit", "after_tree",
    },
    # T1 runtime overlay (0028). Colour/copy tokens applied per tenant without
    # a deploy. Declared here because the readiness proof globs the migrations
    # directory: a CREATE TABLE with no contract fails the gate, which is the
    # gate doing its job.
    "overlay_proposals": {"proposal_id", "revision", "tenant_id", "session_id",
                          "tokens", "state", "lease_expires_at"},
    "overlay_documents": {"tenant_id", "version", "tokens"},
    "overlay_audit": {"audit_id", "proposal_id", "tenant_id", "from_state",
                      "to_state", "token_count"},
    "orgs": {"org_id", "tier", "status", "account_class"},
    "projects": {"project_id", "org_id", "status", "archived_at", "active_built_tool_id"},
    "project_artifact_sweep": {"project_id", "object_key", "object_version_or_sha256", "queued_at", "swept_at"},
    "built_tools": {"tool_id", "project_id", "org_id", "name"},
    "drawing_versions": {
        "version_id", "project_id", "org_id", "drawing_id", "provenance",
        "idempotency_key", "import_fingerprint",
    },
    "jobs": {
        "job_id", "project_id", "org_id", "status", "request_tenant_id",
        "attempt", "max_attempts", "lease_owner", "lease_expires_at",
        "execution_context",
    },
    "billing_subscription_events": {
        "event_key", "org_id", "stripe_event_type", "stripe_event_ref_sha256",
        "subscription_ref_sha256", "plan", "subscription_active",
        "subscription_status", "current_period_start", "current_period_end",
        "previous_tier", "derived_tier", "tier_changed", "payload_sha256",
        "observed_at", "recorded_at",
    },
    "tenant_cost_events": {
        "id", "org_id", "addon", "mode", "vendor", "unit", "quantity",
        "unit_cost_usd", "cost_usd", "cost_basis", "event_key", "occurred_at",
        "recorded_at", "provenance",
    },
    "tenant_addon_settings": {
        "org_id", "addon", "mode", "byo_ref", "updated_at", "updated_by",
    },
    "unit_economics_observations": {
        "org_id", "org_account_class",
        "observation_key", "period_start", "period_end", "kind", "category",
        "amount_usd", "quantity", "unit", "source", "source_ref_sha256",
        "payload_sha256", "metadata", "recorded_at",
    },
    "tenant_authority_modes": {"org_id", "authority_mode"},
    "project_authority_modes": {"org_id", "project_id", "authority_mode"},
    # Migration 0050's live-project guard. These are VIEWS, not tables, but
    # information_schema.columns covers both and they are load-bearing: the
    # authority resolve and every drawing write now read them instead of the
    # base tables, so a database missing them must fail readiness LOUDLY rather
    # than fail each request with a 500.
    "live_projects": {"project_id", "org_id", "status", "deleted_at"},
    "live_project_authority_modes": {"org_id", "project_id", "authority_mode"},
    "canonical_worker_heartbeats": {
        "worker_id", "tool_name", "source_revision", "source_sha256", "observed_at",
    },
    "drawing_artifacts": {"drawing_id", "org_id", "project_id"},
    "drawing_upload_attempts": {
        "tenant_id", "drawing_id", "attempt", "status", "marker",
    },
    "drawing_store_versions": {
        "tenant_id", "drawing_id", "version", "state", "object_key",
        "byte_count", "content_sha256", "intake_ref", "intake_sha256",
    },
    "identity_bindings": {
        "binding_id", "platform_tenant_id", "role", "status",
        "display_name",  # 0068 (B5)
    },
    "binding_grant_audit": {
        "request_id", "actor_binding_id", "org_id", "project_id", "drawing_id",
        "version_id", "plugin_session_id", "fingerprint_sha256", "nonce_sha256",
        "key_id", "iat", "exp", "policy_version", "decision", "refusal_reason",
        "recorded_at",
    },
    "binding_grant_counters": {
        "namespace", "counter_key", "value", "updated_at",
    },
    "history_operations": {"operation_id", "org_id", "project_id", "hash_value"},
    "history_edges": {"edge_id", "org_id", "project_id"},
    "branch_refs": {"ref_id", "org_id", "project_id", "operation_id"},
    "solve_records": {"solve_id", "org_id", "project_id", "hash_value"},
    "outbox_entries": {"outbox_id", "org_id", "project_id", "event_type"},
    "project_share_grants": {"grant_id", "org_id", "project_id", "token_digest"},
    "project_member_bindings": {
        "membership_id", "org_id", "project_id", "binding_id", "role", "status",
        "invited_by_binding_id", "created_at", "revoked_at",
    },
    "project_files": {
        "file_id", "org_id", "project_id", "path", "media_type", "content",
        "content_sha256", "revision", "created_by_binding_id", "created_at",
        "updated_at", "plugin_history",
    },
    "project_web_page_revisions": {
        "org_id", "project_id", "revision", "document", "digest", "actor_binding_id", "created_at",
    },
    "project_materials": {
        "material_id", "org_id", "project_id", "actor_binding_id", "name",
        "media_type", "byte_size", "sha256", "width", "height",
        "preview_media_type", "preview_sha256", "created_at",
    },
    "project_reference_materials": {
        "material_id", "org_id", "project_id", "actor_binding_id", "name",
        "media_type", "byte_size", "sha256", "created_at",
    },
    "project_lifecycle_receipts": {
        "receipt_id", "org_id", "project_id", "action", "actor_binding_id",
        "idempotency_key", "input_digest", "result_json", "created_at",
    },
    "platform_snapshots": {"snapshot_id", "snapshot_kind", "content_sha256"},
    "snapshot_channels": {"snapshot_kind", "channel", "snapshot_id"},
    "job_snapshot_pins": {"org_id", "project_id", "job_id", "snapshot_id"},
    "solve_snapshot_pins": {"org_id", "project_id", "solve_id", "snapshot_id"},
    "compliance_runs": {"run_id", "org_id", "project_id", "solve_id"},
    "compliance_findings": {"finding_id", "org_id", "project_id", "run_id"},
    "compliance_waivers": {"waiver_id", "org_id", "project_id", "finding_id"},
    "compliance_waiver_events": {"event_id", "waiver_id", "sequence", "state"},
    "evidence_bundles": {"bundle_id", "org_id", "project_id", "root_sha256"},
    "evidence_entries": {"entry_id", "bundle_id", "path", "content_sha256"},
    "professional_credentials": {"credential_id", "org_id", "binding_id"},
    "professional_credential_events": {"event_id", "credential_id", "state"},
    "review_signatures": {"signature_id", "org_id", "project_id", "bundle_id"},
    # Operator control plane (0032). Dark-by-default and PG-opt-in, but the
    # migration always ships these tables, so the readiness proof globs them
    # and requires a contract here (contract/OPERATOR.md sections 1-2, 5).
    "operator_principals": {
        "subject", "role", "role_revision", "status", "profiles", "environment",
    },
    "operator_sessions": {
        "session_id", "subject", "profile", "environment", "status",
    },
    "operator_events": {"session_id", "seq", "type"},
    "operator_authorities": {
        "authority_id", "subject", "role_revision", "action", "args_hash",
        "policy_revision", "environment", "expires_at", "max_uses",
        "used_count", "status",
    },
    "operator_budgets": {"subject", "scope", "scope_key", "used", "ceiling"},
    "operator_security_audit": {
        "audit_id", "subject", "action", "decision", "reason",
    },
    "operator_credential_rotations": {
        "handle", "revision", "rotated_at", "updated_at",
    },
    "operator_release_candidates": {
        "source_sha", "target", "status", "previous_taskdef_revision",
        "staged_taskdef_revision",
    },
    "ios_ship_grants": {
        "grant_id", "org_id", "tenant_id", "status", "expires_at", "observed_at",
    },
    "ios_ship_readiness": {
        "org_id", "project_id", "tenant_id", "record_kind", "healthy",
        "dispatch_available", "setup_action", "reported_at", "observed_at",
    },
    "ios_ship_revision_approvals": {
        "approval_id", "org_id", "project_id", "revision", "source_revision",
        "source_sha256", "bundle_identifier", "marketing_version", "build_number",
        "approved", "approved_by", "consumed_at", "consumed_execution_id",
    },
    "ios_ship_executions": {
        "execution_id", "org_id", "project_id", "tenant_id", "principal_id",
        "approval_id", "revision", "source_revision", "source_sha256",
        "bundle_identifier", "marketing_version", "build_number", "status",
        "failed_stage", "idempotency_key", "submission_fingerprint",
        "dispatch_result", "receipt_id", "error", "created_at", "updated_at",
    },
    "ios_ship_receipts": {
        "receipt_id", "execution_id", "org_id", "project_id", "tenant_id", "kind",
        "revision", "source_revision", "source_sha256", "bundle_identifier",
        "marketing_version", "build_number", "image_identity", "toolchain_identity",
        "app_store_connect_result", "hash_algorithm", "hash_canonicalization",
        "hash_domain", "hash_value", "created_at",
    },
    "ios_ship_source_catalog": {
        "catalog_id", "org_id", "project_id", "catalog_key", "repository",
        "source_revision", "source_sha256", "bundle_identifier",
        "marketing_version", "build_number", "producer_receipt_digest", "imported_at",
    },
    "ios_ship_source_handoffs": {
        "org_id", "project_id", "source_request_id", "source_revision",
        "bundle_sha256", "receipt_digest", "state", "reason", "attempts",
        "last_error_code", "next_attempt_at", "created_at", "updated_at",
    },
    # New Studio credits ledger core (0125, platform/studio_credits.py).
    "studio_credit_accounts": {
        "principal_kind", "principal_id", "granted_usd", "settled_usd", "created_at",
    },
    "studio_credit_holds": {
        "hold_id", "principal_kind", "principal_id", "turn_ref", "amount_usd",
        "payer", "created_at", "settled_at", "settled_usd",
    },
    "studio_credit_hold_caps": {"hold_id", "counter_key", "charged_micro"},
    "studio_credit_counters": {"namespace", "counter_key", "value", "updated_at"},
    "studio_usage_events": {
        "event_id", "principal_kind", "principal_id", "turn_ref", "usd", "source",
        "payer", "created_at", "invoiced_window_id",
    },
    # New Studio Stripe billing (0127; checkout reservation 0144, platform/studio_stripe.py).
    "studio_accounts": {
        "checkout_attempt", "checkout_digest", "checkout_expires", "checkout_session",
        "checkout_subscription", "checkout_unresolved",
        "org_id", "plan", "status", "stripe_customer", "stripe_subscription_id",
        "period_end", "subscription_paid_count", "next_invoice_window_seq", "created_at",
        "updated_at",
    },
    "stripe_events": {"event_id", "event_type", "payload_sha256", "received_at"},
    "studio_usage_invoices": {
        "invoice_window_id", "org_id", "stripe_invoice_id", "stripe_invoice_item_id",
        "amount_usd", "status", "created_at", "paid_at",
    },
    # New Studio BYO Anthropic key vault (0128, platform/studio_byok.py).
    "studio_byok_keys": {
        "org_id", "ciphertext", "nonce", "encrypted_data_key", "kms_key_id",
        "fingerprint_hmac", "last4", "created_at", "updated_at",
    },
    # Studio Lite free AI grant claims (0141, platform/studio_free_grants.py).
    "studio_free_grant_claims": {
        "identity_hmac", "org_id", "granted_usd", "key_id", "created_at",
    },
    # Studio Lite free AI grant daily-cap waitlist (0142, platform/studio_free_grants.py).
    "studio_free_grant_waitlist": {
        "org_id", "identity_hmac", "subject_ref", "queued_at", "admitted_at", "emailed_at",
        "email_status", "email_attempts", "email_attempted_at", "email_http_status",
    },
    "studio_free_grant_email_settings": {"id", "admission_emails_paused", "updated_at"},
    "studio_free_grant_cap_days": {"day", "reached_at"},
    # Self-serve account deletion receipts (0152, platform/studio_account_api.py).
    "studio_account_deletions": {
        "org_id", "user_id", "key_digest", "input_digest", "purge_org",
        "status", "created_at", "purge_after",
    },
    # LocalLink per-user device registry (0144, server/link_device_store.py).
    "link_devices": {
        "device_id", "tenant_id", "owner_subject", "public_key", "label", "platform",
        "link_version", "link_api", "modules", "endpoints", "tool_call_probe",
        "detect_requested", "created_at", "last_seen", "revoked_at",
    },
    "link_device_nonces": {"device_id", "nonce", "seen_at"},
    # LocalLink local-model turn meter at $0 credit (0151, platform/studio_credits.py).
    "studio_local_usage_events": {
        "event_id", "principal_kind", "principal_id", "turn_ref", "provider", "device_id",
        "model", "prompt_tokens", "completion_tokens", "duration_ms", "outcome",
        "credit_usd", "created_at",
    },
    # New Studio guest trial and tenancy wall (0126, server/studio_trial.py).
    "studio_guests": {
        "guest_id", "ip_hash", "created_at", "expires_at", "claimed_by_org_id",
        "claimed_at",
        # 0129 trial claim: what the claim created, for an exact idempotent replay.
        "claimed_project_id", "claimed_versions_copied",
    },
    "studio_guest_projects": {
        "guest_id", "project_id", "drawing_id", "session_id", "created_at",
    },
    # New Studio Terms/Privacy acceptance audit (0130, platform/studio_legal.py).
    "studio_terms_acceptances": {
        "acceptance_id", "principal_kind", "principal_id", "actor_binding_id",
        "terms_version", "privacy_version", "context", "auto_renew_accepted",
        "stripe_checkout_session_id", "ip_hash", "accepted_at",
        "disclaimer_version", "signed_name", "signed_at",
    },
    # Full Studio COL-02 drawing comment pins (0148, platform/drawing_comments.py).
    "drawing_comment_pins": {
        "pin_id", "org_id", "project_id", "drawing_id", "number", "status",
        "anchor_kind", "anchor_handle", "anchor_x", "anchor_y", "anchor_label", "body",
        "author_binding_id", "created_at", "updated_at", "resolved_at", "resolved_by_binding_id",
    },
    "drawing_comment_replies": {
        "reply_id", "pin_id", "org_id", "project_id", "body", "author_binding_id", "created_at",
    },
}

# Each selector adds the tables its PostgreSQL implementation reads or writes.
# Legacy values intentionally add nothing. Session shadow and dual-write modes
# still write PostgreSQL, so they require the same proof as canonical reads.
_AUTHORITY_REQUIRED_COLUMNS = {
    "devices": {
        "device_enrollments": {"enrollment_id", "tenant_id", "project_id", "label", "token_sha256",
                               "created_by", "created_at", "expires_at", "consumed_at", "device_id"},
        "devices": {"device_id", "tenant_id", "project_id", "label", "public_key", "agent_version",
                    "platform", "hostname", "created_at", "last_seen_at", "revoked_at", "revoked_by",
                    "packages", "free_mem_mb"},
        "device_commands": {"command_id", "tenant_id", "device_id", "op", "args", "issued_by", "issued_at",
                            "expires_at", "leased_at", "lease_until", "state", "result", "finished_at"},
        "device_nonces": {"device_id", "nonce", "seen_at"},
        "device_relay_tokens": {"token_id", "tenant_id", "device_id", "package", "label", "token_sha256",
                                "created_by", "created_at", "revoked_at", "last_used_at"},
        "device_audit": {"event_id", "tenant_id", "device_id", "at", "actor", "op", "target", "status", "request_sha256"},
    },
    "lab_runs": {
        "lab_activations": {"tenant_id", "activation_id", "doc_id", "revision", "graph_sha256",
                            "registry_digest", "ops_revision", "input_digest", "principal", "interval_s",
                            "state", "reason", "lease_expires_at", "next_due_at", "in_flight_run_id",
                            "coalesced_ticks", "last_output", "last_summary", "created_by", "created_at", "updated_at"},
        "lab_activation_transitions": {"tenant_id", "activation_id", "seq", "from_state", "to_state",
                                       "reason", "actor", "at"},
        "lab_stream_leases": {"principal", "stream_id", "tenant_id", "expires_at"},
        "lab_runs": {"tenant_id", "doc_id", "run_id", "graph_revision", "graph_sha256",
                     "registry_digest", "ops_revision", "input_digest", "adapter_revision",
                     "build_revision", "state", "lease_owner", "lease_fence", "lease_expires_at",
                     "next_seq", "event_count", "created_at", "updated_at", "finished_at",
                     "claimed_build_revision", "claimed_color", "cancel_requested_at", "cancel_requested_by",
                     "corpus_authority_json", "attempt_wall_cap_seconds"},
        "lab_run_events": {"tenant_id", "run_id", "seq", "block_id", "kind", "payload", "created_at"},
        "lab_worker_status": {"worker_id", "build_revision", "color", "heartbeat_at", "active_runs", "queued_runs"},
        "lab_worker_control": {"id", "paused", "reason", "updated_by", "updated_at"},
    },
    "lab": {
        "lab_git_tenants": {"tenant_id", "mode", "frozen", "remote_sha", "local_sha", "receipt", "notified", "updated_at"},
        "lab_git_mirror": {"tenant_id", "doc_id", "revision", "commit", "sha256"},
        "lab_git_generations": {"tenant_id", "generation"},
        "lab_git_authority": {"tenant_id", "mode", "generation", "base_head", "verified_head", "updated_at"},
        "lab_git_pending": {"op_id", "tenant_id", "doc_id", "revision", "parent_revision", "kind", "canonical_text", "sha256", "base_blob", "expected_parents", "rebase_count", "fence", "lease_owner", "lease_expires_at", "state", "reserved_bytes", "new_document", "created_at"},
        "lab_git_commits": {"tenant_id", "commit", "op_id", "doc_id", "revision", "kind", "parent", "recorded_at"},
        "lab_git_outbox": {"outbox_id", "tenant_id", "kind", "identity", "sequence", "payload", "attempts", "next_attempt_at", "done_at"},
        "lab_git_quarantine": {"tenant_id", "op_id", "doc_id", "revision", "canonical_text", "sha256", "reason", "detected_at"},
        "lab_git_transitions": {"tenant_id", "transition_id", "kind", "from_generation", "to_generation", "barrier_head", "owner", "lease_expires_at", "state", "created_at", "updated_at"},
        "lab_blobs": {"tenant_id", "sha256", "canonical_text", "canonical_bytes", "byte_count"},
        "lab_revisions": {"tenant_id", "doc_id", "revision", "parent_revision", "author", "created_at", "sha256"},
        "lab_documents": {"tenant_id", "doc_id", "head", "published_revision", "kind"},
        "lab_publish_receipts": {"receipt_id", "tenant_id", "doc_id", "expected_head", "new_head", "sha256", "author", "created_at"},
    },
    "jobs": {
        "async_jobs": {
            "job_id", "tenant_id", "tool", "params_json", "dwg", "status",
            "progress", "created_at", "started_at", "updated_at", "finished_at",
            "elapsed_ms", "result_json", "error_json", "execution_json", "attempt",
            "lease_owner", "lease_expires_at", "heartbeat_at", "provenance_json",
            "terminal_fingerprint", "terminal_conflict_json", "org_id", "project_id",
            "authority_mode", "idempotency_key", "submission_fingerprint", "dwg_version",
            "aps_workitem_id", "aps_workitem_attempt", "corpus_cancel_json", "corpus_cleanup_json",
        },
        "async_job_terminal_conflicts": {
            "job_id", "fingerprint", "evidence_json", "received_at",
        },
        "aps_completion_receipts": {
            "job_id", "attempt", "workitem_id", "body", "timestamp", "nonce",
            "signature", "reserved_at",
        },
    },
    "callback_replay": {
        "callback_consumed_nonces": {
            "job_id", "nonce", "expires_at", "consumed_at",
        },
    },
    "sessions": {
        "app_sessions": {
            "session_id", "tenant_id", "drawing_id", "status", "created_at",
            "updated_at", "last_seq", "active_turn_id", "turn_started_at",
            "active_turn_tier", "active_turn_subject", "model", "org_id",
            "project_id",
            # 0157: a deleted conversation leaves the identity keys and keeps
            # its real owner here (server/session_store.py soft_delete_session).
            "deleted_at", "deleted_tenant_id", "deleted_org_id", "deleted_project_id",
            # 0053: the conversation scope envelope, the listed title, and the
            # incrementally-maintained turn count (standardization slice 6b,
            # server/session_store.py list_sessions; review finding 3).
            "scope_kind", "scope_handle", "title", "turn_count",
            # 0158: durable session target (e.g. 'revit') so standalone Revit
            # session authorization survives restarts on PostgreSQL.
            "target",
        },
        "app_session_events": {
            "session_id", "seq", "turn_id", "type", "data_json", "created_at",
        },
        "app_approvals": {
            "confirmation_id", "session_id", "tenant_id", "turn_id", "tool",
            "params_json", "capability", "rationale", "kind", "payload_json",
            "decided", "approved", "decided_by", "created_at", "expires_at", "consumed",
        },
        "app_session_turn_variants": {
            "session_id", "tenant_id", "org_id", "project_id", "group_id",
            "turn_index", "variant_index", "branch_json", "active", "created_at",
        },
        "app_session_requests": {
            "request_id", "tenant_id", "drawing_id", "session_id",
            "principal_key", "payload_digest", "recoverable_json", "state",
            "turn_id", "lease_owner", "lease_expires_at", "response_status",
            "response_json", "created_at", "updated_at", "terminal_at",
            "org_id", "project_id",
        },
    },
    # Separate from "sessions" on purpose: LEAF_SESSION_ANNEX_STORE selects
    # these independently, so a sessions-only deployment must not be required to
    # carry them. See server/session_annex.py.
    "session_annex": {
        "app_session_checkpoints": {
            "checkpoint_id", "session_id", "tenant_id", "drawing_id",
            "drawing_version", "transcript_seq", "label", "created_at",
        },
        "app_session_policies": {
            "session_id", "tenant_id", "policy", "updated_at",
        },
    },
    "agent": {
        "agent_approvals": {
            "confirmation_id", "tenant_id", "session_id", "turn_id", "action", "args",
            "args_hash", "policy", "rung", "created_at", "expires_at", "granted",
            "denied", "decided_at", "decided_by", "reason", "consumed_at",
            "proposer_subject", "proposed_plan", "consumed_turn_id", "retry_of_change_set_id",
        },
        "agent_session_grants": {
            "tenant_id", "session_id", "action", "target_key", "granted_at",
        },
        "agent_rate_counters": {"namespace", "counter_key", "value", "updated_at"},
        "agent_fleet_state": {"state_key", "active", "reason", "updated_at", "updated_by"},
        "agent_gate_audit_events": {
            "event_id", "tenant_id", "session_id", "turn_id", "kind", "event", "created_at",
        },
        "agent_tenant_state": {
            "tenant_id", "agent_disabled", "overlay", "revision", "updated_at",
        },
        "agent_usage_turns": {
            "usage_key", "tenant_id", "session_id", "turn_id", "ts", "record", "created_at",
        },
    },
    "broker": {
        "broker_tenants": {"tenant_id", "disabled", "tier", "updated_at"},
        "broker_usage_ledger": {
            "event_key", "ts", "tenant_id", "tool", "engine_op", "aps_endpoint",
            "aps_live", "engine_seconds", "usd_est", "status", "inserted_at",
            "job_id",  # 0067_broker_ledger_job_id.sql
        },
        "broker_run_admissions": {
            "event_key", "tenant_id", "request_fingerprint", "state", "lease_token",
            "lease_expires_at", "aps_live", "accounted_work", "reserved_usd",
            "execution_started_at", "result_json", "http_status", "created_at",
            "updated_at", "terminal_at", "terminal_intent_json",
        },
        "broker_aps_slots": {
            "event_key", "tenant_id", "state", "acquired_at", "lease_expires_at",
            "released_at", "release_reason",
        },
        "broker_admission_resolution_audit": {
            "audit_id", "event_key", "tenant_id", "resolution", "operator_id", "reason",
            "evidence_ref", "prior_state", "terminal_status", "created_at",
        },
    },
    "guest_caps": {
        "guest_upload_counters": {"namespace", "counter_key", "value", "updated_at"},
    },
    "author_quota": {
        "author_quota_counters": {"namespace", "counter_key", "value", "updated_at"},
        "author_quota_attempts": {
            "tenant_id", "attempt_key", "counter_key", "quota_day", "quota_tier",
            "quota_limit", "accepted", "used", "created_at",
        },
    },
    "drawing": {
        "drawing_authority_cutover": {
            "id", "state", "schema_version", "source_commit", "run_id",
            "run_attempt", "task_definition_arn", "source_task_definition_arn",
            "migration_target_task_definition_arn",
            "steady_state_task_definition_arn", "app_image_reference",
            "broker_image_reference",
            "efs_id", "fence_path", "source_counts", "parity_digest",
            "entered_at", "updated_at", "deadline", "last_error",
        },
        "drawing_store_manifests": {
            "tenant_id", "drawing_id", "head", "latest", "checkout_holder",
            "checkout_fence", "checkout_acquired_at", "checkout_expires_at",
            "created_at", "updated_at",
        },
        "drawing_store_versions": {
            "tenant_id", "drawing_id", "version", "parent_version", "object_key",
            "byte_count", "content_sha256", "workitem_id", "tool", "note", "state",
            "reservation_token", "reservation_expires_at", "created_at", "ready_at",
            "intake_ref", "intake_sha256",
            # 0052: authored-tool receipt digest, read by da/store.py's manifest
            # projection. Required, not optional: the SELECT names it, so a
            # database without the migration must fail readiness LOUDLY rather
            # than 500 every version read.
            "source_ref",
        },
    },
    "upload": {
        "drawing_authority_cutover": {
            "id", "state", "schema_version", "source_commit", "run_id",
            "run_attempt", "task_definition_arn", "source_task_definition_arn",
            "migration_target_task_definition_arn",
            "steady_state_task_definition_arn", "app_image_reference",
            "broker_image_reference",
            "efs_id", "fence_path", "source_counts", "parity_digest",
            "entered_at", "updated_at", "deadline", "last_error",
        },
        "drawing_store_manifests": {
            "tenant_id", "drawing_id", "head", "latest", "checkout_holder",
            "checkout_fence", "checkout_acquired_at", "checkout_expires_at",
            "created_at", "updated_at",
        },
        "drawing_store_versions": {
            "tenant_id", "drawing_id", "version", "parent_version", "object_key",
            "byte_count", "content_sha256", "workitem_id", "tool", "note", "state",
            "reservation_token", "reservation_expires_at", "created_at", "ready_at",
            "intake_ref", "intake_sha256",
            # 0052: authored-tool receipt digest, read by da/store.py's manifest
            # projection. Required, not optional: the SELECT names it, so a
            # database without the migration must fail readiness LOUDLY rather
            # than 500 every version read.
            "source_ref",
        },
        "drawing_upload_attempts": {
            "tenant_id", "drawing_id", "attempt", "marker", "status",
            "retention_expires_at", "extraction_owner", "extraction_fence",
            "extraction_expires_at", "purge_owner", "purge_fence", "purge_expires_at",
            "updated_at",
        },
        "drawing_purge_receipts": {
            "tenant_id", "drawing_id", "attempt", "purge_fence", "status",
            "freed_bytes", "detail", "created_at",
        },
    },
    "harness_sessions": {
        "harness_app_sdk_sessions": {"tenant_id", "app_session_id", "sdk_session_id"},
        "harness_sessions": {
            "session_id", "tenant_id", "drawing_id", "sdk_session_id", "status",
            "summary", "created_at", "updated_at",
        },
        "harness_turns": {
            "turn_id", "session_id", "seq_start", "status", "stop_reason",
            "started_at", "ended_at",
        },
        "harness_events": {"session_id", "seq", "turn_id", "type", "data", "ts"},
        "harness_confirmations": {
            "confirmation_id", "session_id", "turn_id", "action", "args_json", "kind",
            "status", "created_at", "expires_at", "decided_at", "decided_by",
            # 0066 (magpie AD4b): the Kit's consumption columns. Required so a
            # database without the migration fails readiness loudly.
            "consumed_at", "consumed_by",
        },
        "harness_usage": {"usage_id", "session_id", "turn_id", "usage", "ts"},
        "harness_tenant_repo_leases": {
            "tenant_id", "owner_token", "generation", "acquired_at", "heartbeat_at", "expires_at",
        },
        "harness_tenant_mcp_approvals": {
            "approval_id", "tenant_id", "subject_id", "session_id",
            "authority_turn_id", "subscription_mount_id", "runner_profile_id",
            "service_id", "tool_id", "arguments", "argument_digest",
            "expires_at", "created_at", "execution_state", "approved_at",
            "execution_claim_id", "execution_started_at",
            "execution_deadline_at", "result", "completed_at", "uncertain_at",
        },
    },
    "customization": {
        "customization_stage_grants": {
            "change_set_id", "tenant_id", "author_subject", "tier", "binding_digest",
            "authority_session_id", "authority_turn_id", "issued_ms", "expires_ms",
            "dispatches", "last_attempt", "revoked_ms", "revoked_reason",
        },
        "customization_stage_attempt_history": {
            "tenant_id", "change_set_id", "failed_version", "attempt",
            "reason_code", "reason_message", "retryable",
            "authority_session_id", "authority_turn_id", "finished_at",
            "retry_authority_session_id", "retry_authority_turn_id",
        },
        "customization_change_sets": {
            "change_set_id", "tenant_id", "idempotency_key", "state", "version",
            "base_commit", "staged_commit", "catalog_digest",
            "desired_platform_release", "workspace_contract_digest",
            "author_subject", "approver_subject", "created_at", "updated_at",
            "change_kind", "target_tool_name", "request_description", "request_fingerprint",
            "plan_json", "plan_digest", "plan_confirmation_id", "compile_summary_json",
            "authority_session_id", "authority_turn_id",
            "request_graph_input", "base_catalog_change_set_id", "catalog_record_fields_json",
            "tool_target",
        },
        "effective_catalogs": {
            "tenant_id", "change_set_id", "catalog_commit", "catalog_digest",
            "effective_platform_release", "workspace_contract_digest", "updated_at",
        },
        "customization_audit_events": {
            "event_id", "tenant_id", "change_set_id", "prior_state", "next_state",
            "author_subject", "approver_subject", "base_commit", "staged_commit",
            "catalog_digest", "platform_release", "workspace_contract_digest",
            "idempotency_key", "result", "reason_code", "payload_json", "created_at",
        },
        "customization_confirmations": {
            "confirmation_id", "tenant_id", "change_set_id", "payload_json",
            "signature", "consumed", "created_at",
        },
        "customization_publication_requests": {
            "tenant_id", "change_set_id", "confirmation_id", "status",
            "reason_code", "created_at", "updated_at",
        },
        "customization_review_decisions": {
            "tenant_id", "change_set_id", "staged_commit", "catalog_digest",
            "decision", "approval_kind", "approver_subject", "approver_role",
            "comment", "confirmation_id", "decided_at",
        },
        "branch_tool_receipts": {
            "receipt_id", "tenant_id", "subject", "name", "version", "package_digest",
            "event", "plugin_version", "duration_ms", "diagnostics_json", "received_at",
        },
        "branch_tool_run_receipts": {
            "receipt_id", "tenant_id", "subject", "idempotency_key", "request_sha256", "name",
            "version", "package_digest", "kind", "outcome", "plugin_version", "duration_ms",
            "drawing_line", "error_code", "error_message", "occurred_at", "received_at",
        },
        "customization_deployment_snapshots": {
            "snapshot_id", "payload_json", "effective_catalog_digest",
            "platform_release", "idempotency_key", "created_at",
        },
        "customization_deployment_audit": {
            "audit_id", "snapshot_id", "action", "result", "idempotency_key",
            "created_at",
        },
        "customization_removal_requests": {
            "tenant_id", "change_set_id", "target_tool_name",
            "expected_catalog_digest", "predecessor_change_set_id",
            "predecessor_catalog_commit", "predecessor_catalog_digest",
            "predecessor_platform_release",
            "predecessor_workspace_contract_digest", "created_at",
        },
    },
}

# Each catalog contract names the owning relation and stable semantic fragments
# from PostgreSQL's canonical pg_get_*def output.  A same-name object elsewhere
# in the schema, or an object whose definition drifted, must not satisfy
# readiness.
def _catalog_contract(relation: str, *definition_fragments: str) -> Dict[str, Any]:
    if not definition_fragments:
        raise ValueError("catalog contracts require a definition")
    return {
        "relation": relation,
        "definition_fragments": definition_fragments,
    }


# Catalog objects required on every application boot.  Unlike selector-bound
# stores, the project lifecycle is part of the canonical platform API whenever
# this application image is running.
_REQUIRED_CONSTRAINTS = {
    "view_records_pkey": _catalog_contract(
        "view_records", "PRIMARY KEY (token_hash)"),
    "view_records_project": _catalog_contract(
        "view_records", "FOREIGN KEY (org_id, project_id)",
        "REFERENCES projects(org_id, project_id)", "ON DELETE CASCADE"),
    "studio_data_exports_pkey": _catalog_contract(
        "studio_data_exports", "PRIMARY KEY (export_id)"),
    "studio_data_exports_org_id_fkey": _catalog_contract(
        "studio_data_exports", "FOREIGN KEY (org_id)", "REFERENCES orgs(org_id)", "ON DELETE CASCADE"),
    "studio_data_exports_binding": _catalog_contract(
        "studio_data_exports", "FOREIGN KEY (org_id, binding_id)",
        "REFERENCES identity_bindings(platform_tenant_id, binding_id)", "ON DELETE CASCADE"),
    "studio_data_exports_replay": _catalog_contract(
        "studio_data_exports", "UNIQUE (org_id, user_id, idempotency_key)"),
    "studio_data_exports_state": _catalog_contract(
        "studio_data_exports", "CHECK", "state = ANY (ARRAY['queued', 'running', 'completed', 'failed'])"),
    "studio_data_exports_lease": _catalog_contract(
        "studio_data_exports", "CHECK", "state = 'running'", "lease_token IS NOT NULL",
        "lease_until IS NOT NULL", "state <> 'running'", "lease_token IS NULL", "lease_until IS NULL"),
    "browser_static_build_admissions_pkey": _catalog_contract(
        "browser_static_build_admissions", "PRIMARY KEY (tenant_id, project_id, job_id)"),
    "org_invitations_pkey": _catalog_contract("org_invitations", "PRIMARY KEY (id)"),
    "org_invitations_token_hash_key": _catalog_contract("org_invitations", "UNIQUE (token_hash)"),
    "org_invitations_role_check": _catalog_contract("org_invitations", "CHECK", "role = 'editor'"),
    "org_invitations_org_id_fkey": _catalog_contract(
        "org_invitations", "FOREIGN KEY (org_id)", "REFERENCES orgs(org_id)"),
    "org_invitations_created_by_binding_id_fkey": _catalog_contract(
        "org_invitations", "FOREIGN KEY (created_by_binding_id)", "REFERENCES identity_bindings(binding_id)"),
    "org_invitations_accepted_binding_id_fkey": _catalog_contract(
        "org_invitations", "FOREIGN KEY (accepted_binding_id)", "REFERENCES identity_bindings(binding_id)"),
    "org_invitations_revoked_by_binding_id_fkey": _catalog_contract(
        "org_invitations", "FOREIGN KEY (revoked_by_binding_id)", "REFERENCES identity_bindings(binding_id)"),
    "org_invitation_receipts_pkey": _catalog_contract("org_invitation_receipts", "PRIMARY KEY (id)"),
    "org_invitation_receipts_invitation_id_fkey": _catalog_contract(
        "org_invitation_receipts", "FOREIGN KEY (invitation_id)", "REFERENCES org_invitations(id)"),
    "org_invitation_receipts_org_id_fkey": _catalog_contract(
        "org_invitation_receipts", "FOREIGN KEY (org_id)", "REFERENCES orgs(org_id)"),
    "org_invitation_receipts_actor_binding_id_fkey": _catalog_contract(
        "org_invitation_receipts", "FOREIGN KEY (actor_binding_id)", "REFERENCES identity_bindings(binding_id)"),
    "org_invitation_receipts_event_check": _catalog_contract(
        "org_invitation_receipts", "CHECK", "event", "'created'", "'accepted'", "'revoked'"),
    "tenant_cost_events_pkey": _catalog_contract(
        "tenant_cost_events", "PRIMARY KEY (id)"),
    "tenant_cost_events_org_id_fkey": _catalog_contract(
        "tenant_cost_events", "FOREIGN KEY (org_id)", "REFERENCES orgs(org_id)"),
    "tenant_cost_events_event_key_key": _catalog_contract(
        "tenant_cost_events", "UNIQUE (event_key)"),
    "tenant_cost_events_addon_check": _catalog_contract(
        "tenant_cost_events", "CHECK", "addon = ANY (ARRAY['aps_solve', 'e2b_exec', 'marathon', 'forge_hosting', 'aws_resources', 'storage', 'canonical_solve', 'tool_ci', 'gpu_inference', 'ios_build', 'app_auth', 'kashbot_runner'])"),
    "tenant_cost_events_mode_check": _catalog_contract(
        "tenant_cost_events", "CHECK", "mode = ANY (ARRAY['managed', 'byo'])"),
    # Vendor names have 1 to 100 characters; units have 1 to 50 characters.
    "tenant_cost_events_vendor_check": _catalog_contract(
        "tenant_cost_events", "CHECK", "char_length(btrim(vendor)) >= 1", "char_length(btrim(vendor)) <= 100"),
    "tenant_cost_events_unit_check": _catalog_contract(
        "tenant_cost_events", "CHECK", "char_length(btrim(unit)) >= 1", "char_length(btrim(unit)) <= 50"),
    # Quantities and costs have a zero lower bound and exclude numeric specials.
    "tenant_cost_events_quantity_check": _catalog_contract(
        "tenant_cost_events", "CHECK", "quantity >= 0", "quantity <> 'Infinity'::numeric", "quantity <> 'NaN'::numeric"),
    "tenant_cost_events_unit_cost_check": _catalog_contract(
        "tenant_cost_events", "CHECK", "unit_cost_usd >= 0", "unit_cost_usd <> 'Infinity'::numeric", "unit_cost_usd <> 'NaN'::numeric"),
    "tenant_cost_events_cost_check": _catalog_contract(
        "tenant_cost_events", "CHECK", "cost_usd >= 0", "cost_usd <> 'Infinity'::numeric", "cost_usd <> 'NaN'::numeric"),
    "tenant_cost_events_basis_check": _catalog_contract(
        "tenant_cost_events", "CHECK", "cost_basis = ANY (ARRAY['measured', 'estimated', 'allocated'])"),
    # SHA-256 keys have 64 lowercase hexadecimal characters.
    "tenant_cost_events_key_check": _catalog_contract(
        "tenant_cost_events", "CHECK", "event_key ~ '^[0-9a-f]{64}$'"),
    "tenant_cost_events_provenance_check": _catalog_contract(
        "tenant_cost_events", "CHECK", "jsonb_typeof(provenance) = 'object'"),
    # BYO costs the platform zero dollars.
    "tenant_cost_events_byo_check": _catalog_contract(
        "tenant_cost_events", "CHECK", "mode <> 'byo'", "cost_usd = 0"),
    "tenant_addon_settings_pkey": _catalog_contract(
        "tenant_addon_settings", "PRIMARY KEY (org_id, addon)"),
    "tenant_addon_settings_org_id_fkey": _catalog_contract(
        "tenant_addon_settings", "FOREIGN KEY (org_id)", "REFERENCES orgs(org_id)"),
    "tenant_addon_settings_addon_check": _catalog_contract(
        "tenant_addon_settings", "CHECK", "addon = ANY (ARRAY['aps_solve', 'e2b_exec', 'marathon', 'forge_hosting', 'aws_resources', 'storage', 'canonical_solve', 'tool_ci', 'gpu_inference', 'ios_build', 'app_auth', 'kashbot_runner'])"),
    "tenant_addon_settings_mode_check": _catalog_contract(
        "tenant_addon_settings", "CHECK", "mode = ANY (ARRAY['managed', 'byo', 'off'])"),
    # Credential names have 1 to 128 characters.
    "tenant_addon_settings_ref_check": _catalog_contract(
        "tenant_addon_settings", "CHECK", "byo_ref IS NULL", "byo_ref ~ '^[A-Za-z0-9_./:-]{1,128}$'"),
    "tenant_addon_settings_byo_check": _catalog_contract(
        "tenant_addon_settings", "CHECK", "mode = 'byo' AND byo_ref IS NOT NULL", "mode <> 'byo' AND byo_ref IS NULL"),
    # Audit actors have 1 to 200 characters.
    "tenant_addon_settings_actor_check": _catalog_contract(
        "tenant_addon_settings", "CHECK", "char_length(btrim(updated_by)) >= 1", "char_length(btrim(updated_by)) <= 200"),
    "project_solve_exchanges_pkey": _catalog_contract(
        "project_solve_exchanges", "PRIMARY KEY (job_id)"),
    "project_solve_exchanges_job_fk": _catalog_contract(
        "project_solve_exchanges", "FOREIGN KEY (org_id, project_id, job_id)",
        "REFERENCES jobs(org_id, project_id, job_id)", "ON DELETE CASCADE"),
    "project_solve_exchanges_artifact_fk": _catalog_contract(
        "project_solve_exchanges", "FOREIGN KEY (drawing_id, project_id, org_id)",
        "REFERENCES drawing_artifacts(drawing_id, project_id, org_id)", "ON DELETE CASCADE"),
    "project_solve_exchanges_input_fk": _catalog_contract(
        "project_solve_exchanges", "FOREIGN KEY (input_version_id)",
        "REFERENCES drawing_versions(version_id)"),
    "project_solve_exchanges_grant_check": _catalog_contract(
        "project_solve_exchanges", "CHECK", "grant_ref ~ '^[a-zA-Z0-9_-]{1,64}$'"),
    "project_solve_exchanges_graph_check": _catalog_contract(
        "project_solve_exchanges", "CHECK", "graph_revision >= 0",
        "char_length(frame_id) >= 1", "char_length(frame_id) <= 200",
        "project_solve_exchange_worker_ok(frame_id)"),
    "project_solve_exchanges_phase_check": _catalog_contract(
        "project_solve_exchanges", "CHECK", "'initial'", "'background'"),
    "project_solve_exchanges_worker_check": _catalog_contract(
        "project_solve_exchanges", "CHECK", "project_solve_exchange_worker_ok(sender_worker)"),
    "project_solve_exchanges_solver_check": _catalog_contract(
        "project_solve_exchanges", "CHECK", "solver_endpoint IS NULL",
        "char_length(solver_endpoint) >= 1", "char_length(solver_endpoint) <= 2048",
        "solver_endpoint !~ '[[:cntrl:]]'", "solver_endpoint = btrim(solver_endpoint)",
        "project_solve_exchange_worker_ok(solver_version)"),
    "project_solve_exchanges_classification_check": _catalog_contract(
        "project_solve_exchanges", "CHECK", "'live'", "'synthetic'"),
    "project_solve_exchanges_state_check": _catalog_contract(
        "project_solve_exchanges", "CHECK", "'prepared'", "'sending'", "'responded'",
        "'completed'", "'refused'", "'outcome_unknown'"),
    "project_solve_exchanges_request_check": _catalog_contract(
        "project_solve_exchanges", "CHECK",
        "octet_length(request_bytes) >= 1", "octet_length(request_bytes) <= 262144"),
    "project_solve_exchanges_response_check": _catalog_contract(
        "project_solve_exchanges", "CHECK", "response_bytes IS NULL",
        "octet_length(response_bytes) >= 1", "octet_length(response_bytes) <= 1048576"),
    "project_solve_exchanges_candidate_check": _catalog_contract(
        "project_solve_exchanges", "CHECK", "candidate_bytes IS NULL",
        "octet_length(candidate_bytes) >= 1", "octet_length(candidate_bytes) <= 1048576"),
    "project_solve_exchanges_proof_check": _catalog_contract(
        "project_solve_exchanges", "CHECK", "proof_bytes IS NULL",
        "octet_length(proof_bytes) >= 1", "octet_length(proof_bytes) <= 262144"),
    "project_solve_exchanges_hash_check": _catalog_contract(
        "project_solve_exchanges", "CHECK",
        "parent_intake_sha256 ~ '^[0-9a-f]{64}$'",
        "graph_sha256 ~ '^[0-9a-f]{64}$'",
        "request_sha256 ~ '^[0-9a-f]{64}$'",
        "response_sha256 ~ '^[0-9a-f]{64}$'",
        "candidate_sha256 ~ '^[0-9a-f]{64}$'",
        "proof_sha256 ~ '^[0-9a-f]{64}$'"),
    "project_solve_exchanges_digest_check": _catalog_contract(
        "project_solve_exchanges", "CHECK",
        "request_sha256 = encode(sha256(request_bytes), 'hex')",
        "response_sha256 = encode(sha256(response_bytes), 'hex')",
        "candidate_sha256 = encode(sha256(candidate_bytes), 'hex')",
        "proof_sha256 = encode(sha256(proof_bytes), 'hex')"),
    "project_solve_exchanges_async_shape_check": _catalog_contract(
        "project_solve_exchanges", "CHECK", "send_protocol IS NULL",
        "send_protocol = 'async-idempotent-v1'", "grid_id IS NULL",
        "'prepared'", "'outcome_unknown'", "sent_at IS NULL", "sent_at IS NOT NULL",
        "send_principal_sha256 IS NULL", "send_principal_sha256 IS NOT NULL",
        "send_principal_sha256 ~ '^[0-9a-f]{64}$'"),
    "project_solve_exchanges_shape_check": _catalog_contract(
        "project_solve_exchanges", "CHECK", "response_bytes IS NULL", "response_sha256 IS NULL",
        "candidate_bytes IS NULL", "candidate_sha256 IS NULL", "proof_bytes IS NULL",
        "proof_sha256 IS NULL", "sender_worker IS NULL", "sender_attempt IS NULL",
        "sender_attempt > 0", "solver_endpoint IS NULL", "solver_version IS NULL",
        "candidate_bytes IS NOT NULL", "proof_bytes IS NOT NULL", "response_bytes IS NOT NULL",
        "sender_worker IS NOT NULL", "refusal_code IS NULL", "refusal_code IS NOT NULL",
        "'SOLVE_OUTCOME_UNKNOWN'", "'cloud_request_invalid'", "'cloud_auth_missing'",
        "'cloud_tenant_unauthorized'", "'cloud_upstream_failure'", "'cloud_response_invalid'",
        "'CLOUD_REQUEST_REJECTED'"),
    "demo_sessions_pkey": _catalog_contract(
        "demo_sessions", "PRIMARY KEY (id)"),
    "demo_sessions_subject_key": _catalog_contract(
        "demo_sessions", "UNIQUE (subject)"),
    "demo_sessions_tenant_id_key": _catalog_contract(
        "demo_sessions", "UNIQUE (tenant_id)"),
    "demo_sessions_subject_check": _catalog_contract(
        "demo_sessions", "CHECK", "subject = ('demo:'::text || id::text)"),
    "demo_sessions_tenant_id_check": _catalog_contract(
        "demo_sessions", "CHECK", "tenant_id = ('demo-'::text || id::text)"),
    "demo_sessions_client_ip_hash_check": _catalog_contract(
        "demo_sessions", "CHECK", "client_ip_hash ~ '^[0-9a-f]{64}$'::text"),
    "demo_sessions_check": _catalog_contract(
        "demo_sessions", "CHECK", "expires_at > created_at AND",
        "expires_at <= (created_at + '01:00:00'::interval)"),
    "demo_mint_counters_pkey": _catalog_contract(
        "demo_mint_counters", "PRIMARY KEY (day, scope)"),
    "demo_mint_counters_scope_check": _catalog_contract(
        "demo_mint_counters", "CHECK", "scope = 'global'::text OR",
        "scope ~ '^ip:[0-9a-f]{64}$'::text"),
    "demo_mint_counters_count_check": _catalog_contract(
        "demo_mint_counters", "CHECK", "count > 0"),
    "orgs_account_class_check": _catalog_contract(
        "orgs", "CHECK", "account_class", "'customer'", "'production_acceptance'", "'demo'"),
    "unit_economics_observations_org_class_check": _catalog_contract(
        "unit_economics_observations", "CHECK", "org_id IS NULL", "org_account_class IS NULL",
        "org_id IS NOT NULL", "org_account_class", "'customer'", "'production_acceptance'", "'demo'"),
    "project_sizing_exchanges_pkey": _catalog_contract(
        "project_sizing_exchanges", "PRIMARY KEY (job_id)"),
    "project_sizing_exchanges_job_fk": _catalog_contract(
        "project_sizing_exchanges", "FOREIGN KEY (org_id, project_id, job_id)",
        "REFERENCES jobs(org_id, project_id, job_id)", "ON DELETE CASCADE"),
    "project_sizing_exchanges_artifact_fk": _catalog_contract(
        "project_sizing_exchanges", "FOREIGN KEY (drawing_id, project_id, org_id)",
        "REFERENCES drawing_artifacts(drawing_id, project_id, org_id)",
        "ON DELETE CASCADE"),
    "project_sizing_exchanges_actor_fk": _catalog_contract(
        "project_sizing_exchanges", "FOREIGN KEY (org_id, actor_binding_id)",
        "REFERENCES identity_bindings(platform_tenant_id, binding_id)"),
    "project_sizing_exchanges_output_fk": _catalog_contract(
        "project_sizing_exchanges", "FOREIGN KEY (output_version_id)",
        "REFERENCES drawing_versions(version_id)"),
    "project_sizing_exchanges_grant_check": _catalog_contract(
        "project_sizing_exchanges", "CHECK",
        "grant_ref ~ '^[a-zA-Z0-9_-]{1,64}$'"),
    "project_sizing_exchanges_tenant_check": _catalog_contract(
        "project_sizing_exchanges", "CHECK", "admitted_tenant = org_id"),
    "project_sizing_exchanges_target_check": _catalog_contract(
        "project_sizing_exchanges", "CHECK",
        "char_length(target_settings_id) <= 128",
        "target_settings_id ~ "
        "'^leaf:[a-z][a-z0-9-]*:[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'"),
    # Readiness checks these helper calls, not the worker helper's body.
    "project_sizing_exchanges_worker_check": _catalog_contract(
        "project_sizing_exchanges", "CHECK",
        "project_sizing_exchange_worker_ok(sender_worker)",
        "project_sizing_exchange_worker_ok(published_worker)"),
    "project_sizing_exchanges_classification_check": _catalog_contract(
        "project_sizing_exchanges", "CHECK", "'live'", "'synthetic'"),
    "project_sizing_exchanges_request_check": _catalog_contract(
        "project_sizing_exchanges", "CHECK",
        "octet_length(request_bytes) >= 1",
        "octet_length(request_bytes) <= 65536"),
    "project_sizing_exchanges_response_check": _catalog_contract(
        "project_sizing_exchanges", "CHECK", "response_bytes IS NULL",
        "octet_length(response_bytes) >= 1",
        "octet_length(response_bytes) <= 65536"),
    "project_sizing_exchanges_evidence_check": _catalog_contract(
        "project_sizing_exchanges", "CHECK", "evidence_bytes IS NULL",
        "octet_length(evidence_bytes) >= 1",
        "octet_length(evidence_bytes) <= 262144"),
    "project_sizing_exchanges_digest_check": _catalog_contract(
        "project_sizing_exchanges", "CHECK",
        "request_sha256 = encode(sha256(request_bytes), 'hex')",
        "response_sha256 = encode(sha256(response_bytes), 'hex')",
        "evidence_sha256 = encode(sha256(evidence_bytes), 'hex')"),
    "project_sizing_exchanges_state_check": _catalog_contract(
        "project_sizing_exchanges", "CHECK",
        "'prepared'", "'send_started'", "'response_stored'",
        "'published'", "'refused'", "'outcome_unknown'"),
    "project_sizing_exchanges_shape_check": _catalog_contract(
        "project_sizing_exchanges", "CHECK",
        "response_bytes IS NULL", "response_sha256 IS NULL",
        "evidence_bytes IS NULL", "evidence_sha256 IS NULL",
        "sender_worker IS NULL", "sender_attempt IS NULL",
        "sender_attempt > 0", "response_bytes IS NOT NULL",
        "evidence_bytes IS NOT NULL", "refusal_code IS NULL",
        "refusal_code IS NOT NULL", "'SIZING_OUTCOME_UNKNOWN'",
        "'cloud_request_invalid'", "'cloud_auth_missing'",
        "'cloud_tenant_unauthorized'", "'cloud_upstream_failure'",
        "'cloud_response_invalid'", "output_version_id IS NULL",
        "output_version_id IS NOT NULL", "published_worker IS NULL",
        "published_worker IS NOT NULL", "published_attempt IS NULL",
        "published_attempt IS NOT NULL", "published_attempt > 0"),
    "project_drawing_checkouts_pkey": _catalog_contract(
        "project_drawing_checkouts", "PRIMARY KEY (org_id, project_id, drawing_id)"),
    "project_drawing_checkouts_artifact_fk": _catalog_contract(
        "project_drawing_checkouts", "FOREIGN KEY (drawing_id, project_id, org_id)",
        "REFERENCES drawing_artifacts(drawing_id, project_id, org_id)", "ON DELETE CASCADE"),
    "project_drawing_checkouts_binding_fk": _catalog_contract(
        "project_drawing_checkouts", "FOREIGN KEY (org_id, holder_binding_id)",
        "REFERENCES identity_bindings(platform_tenant_id, binding_id)"),
    "project_drawing_checkouts_fence_check": _catalog_contract(
        "project_drawing_checkouts", "CHECK", "fence >= 0"),
    "project_drawing_checkouts_holder_check": _catalog_contract(
        "project_drawing_checkouts", "holder IS NULL", "char_length(btrim(holder)) >= 1",
        "char_length(btrim(holder)) <= 200", "holder <> 'anonymous:unnamed-writer'"),
    "project_drawing_checkouts_state_check": _catalog_contract(
        "project_drawing_checkouts", "holder IS NULL", "holder_binding_id IS NULL",
        "acquired_at IS NULL", "expires_at IS NULL", "holder IS NOT NULL",
        "holder_binding_id IS NOT NULL", "acquired_at IS NOT NULL", "expires_at IS NOT NULL",
        "isfinite(acquired_at)", "isfinite(expires_at)", "expires_at > acquired_at",
        "expires_at <= (acquired_at + '24:00:00'::interval)", "fence > 0"),
    "engine_change_cards_pkey": _catalog_contract(
        "engine_change_cards", "PRIMARY KEY (card_id)"),
    "engine_change_cards_operation_id_key": _catalog_contract(
        "engine_change_cards", "UNIQUE (operation_id)"),
    "engine_change_cards_state_check": _catalog_contract(
        "engine_change_cards", "CHECK", "accepted", "landed", "live", "reverted", "held"),
    "engine_change_card_reads_pkey": _catalog_contract(
        "engine_change_card_reads", "PRIMARY KEY (card_id, subject)"),
    "engine_change_card_reads_card_id_fkey": _catalog_contract(
        "engine_change_card_reads", "FOREIGN KEY (card_id)", "REFERENCES engine_change_cards(card_id)"),
    "identity_bindings_display_name_check": _catalog_contract(
        "identity_bindings", "char_length(display_name) <= 100", "btrim(display_name)"),
    "campaign_developer_allocations_pkey": _catalog_contract(
        "campaign_developer_allocations", "PRIMARY KEY (org_id, project_id, campaign_id)"),
    "campaign_developer_operations_pkey": _catalog_contract(
        "campaign_developer_operations", "PRIMARY KEY (operation_id)"),
    "campaign_developer_reservations_pkey": _catalog_contract(
        "campaign_developer_reservations", "PRIMARY KEY (operation_id, sequence)"),
    "campaign_capability_invocations_pkey": _catalog_contract(
        "campaign_capability_invocations", "PRIMARY KEY (job_id)"),
    "campaign_host_operations_pkey": _catalog_contract(
        "campaign_host_operations", "PRIMARY KEY (operation_id)"),
    "campaign_host_operations_job_id_key": _catalog_contract(
        "campaign_host_operations", "UNIQUE (job_id)"),
    "campaign_enrollments_machine_capability_unique": _catalog_contract(
        "campaign_host_enrollments", "UNIQUE (campaign_id, machine_id, capability)"),
    "campaign_capability_links_task_unique": _catalog_contract(
        "campaign_capability_links", "UNIQUE (campaign_id, task_id)"),
    "campaign_dispatch_bindings_request_unique": _catalog_contract(
        "campaign_dispatch_bindings", "UNIQUE (request_id)"),
    "campaign_dispatch_bindings_leaf_unique": _catalog_contract(
        "campaign_dispatch_bindings", "UNIQUE (leaf_id)"),
    "campaign_dispatch_bindings_task_fence_unique": _catalog_contract(
        "campaign_dispatch_bindings", "UNIQUE (task_id, fence)"),
    "campaigns_scope_idempotency_unique": _catalog_contract(
        "campaigns", "UNIQUE (org_id, project_id, idempotency_key)"),
    "campaign_questions_key_unique": _catalog_contract(
        "campaign_questions", "UNIQUE (campaign_id, question_key)"),
    "campaign_answers_question_unique": _catalog_contract(
        "campaign_answers", "UNIQUE (question_id)"),
    "campaign_tasks_key_unique": _catalog_contract(
        "campaign_tasks", "UNIQUE (campaign_id, task_key)"),
    "campaign_tasks_idempotency_unique": _catalog_contract(
        "campaign_tasks", "UNIQUE (org_id, project_id, campaign_id, idempotency_key)"),
    "campaign_task_dependencies_pkey": _catalog_contract(
        "campaign_task_dependencies", "PRIMARY KEY (task_id, depends_on_task_id)"),
    "campaign_task_questions_pkey": _catalog_contract(
        "campaign_task_questions", "PRIMARY KEY (task_id, question_id)"),
    "campaign_task_attempts_fence_unique": _catalog_contract(
        "campaign_task_attempts", "UNIQUE (task_id, fence)"),
    "campaign_stage_receipts_attempt_unique": _catalog_contract(
        "campaign_stage_receipts", "UNIQUE (attempt_id)"),
    "campaign_stage_receipts_reconciliation_unique": _catalog_contract(
        "campaign_stage_receipts", "UNIQUE (reconciles_receipt_id)"),
    "campaign_events_seq_key": _catalog_contract(
        "campaign_events", "UNIQUE (seq)"),
    "ios_ship_readiness_pkey": _catalog_contract(
        "ios_ship_readiness", "PRIMARY KEY (org_id, project_id, tenant_id)"),
    "ios_ship_readiness_project_fk": _catalog_contract(
        "ios_ship_readiness", "FOREIGN KEY (org_id, project_id)",
        "REFERENCES projects(org_id, project_id) ON DELETE CASCADE"),
    "ios_ship_revision_approvals_scope_unique": _catalog_contract(
        "ios_ship_revision_approvals", "UNIQUE (org_id, project_id, revision)"),
    "ios_ship_revision_approvals_consumed_execution_fk": _catalog_contract(
        "ios_ship_revision_approvals", "FOREIGN KEY (consumed_execution_id)",
        "REFERENCES ios_ship_executions(execution_id)"),
    "ios_ship_executions_scope_idempotency_unique": _catalog_contract(
        "ios_ship_executions", "UNIQUE (org_id, project_id, idempotency_key)"),
    "ios_ship_executions_receipt_fk": _catalog_contract(
        "ios_ship_executions", "FOREIGN KEY (receipt_id)",
        "REFERENCES ios_ship_receipts(receipt_id)"),
    "ios_ship_receipts_build_unique": _catalog_contract(
        "ios_ship_receipts", "UNIQUE (org_id, bundle_identifier, build_number)"),
    "ios_ship_source_catalog_project_fk": _catalog_contract(
        "ios_ship_source_catalog", "FOREIGN KEY (org_id, project_id)",
        "REFERENCES projects(org_id, project_id) ON DELETE CASCADE"),
    "ios_ship_source_catalog_scope_unique": _catalog_contract(
        "ios_ship_source_catalog", "UNIQUE (org_id, project_id, source_revision)"),
    "identity_bindings_tenant_binding_unique": _catalog_contract(
        "identity_bindings", "UNIQUE (platform_tenant_id, binding_id)"),
    "project_member_bindings_pkey": _catalog_contract(
        "project_member_bindings", "PRIMARY KEY (membership_id)"),
    "project_member_bindings_project_fk": _catalog_contract(
        "project_member_bindings", "FOREIGN KEY (org_id, project_id)",
        "REFERENCES projects(org_id, project_id) ON DELETE CASCADE"),
    "project_member_bindings_binding_fk": _catalog_contract(
        "project_member_bindings", "FOREIGN KEY (org_id, binding_id)",
        "REFERENCES identity_bindings(platform_tenant_id, binding_id)"),
    "project_member_bindings_inviter_fk": _catalog_contract(
        "project_member_bindings", "FOREIGN KEY (org_id, invited_by_binding_id)",
        "REFERENCES identity_bindings(platform_tenant_id, binding_id)"),
    "project_member_bindings_role_check": _catalog_contract(
        "project_member_bindings", "CHECK", "owner", "editor", "reviewer", "read_only"),
    "project_member_bindings_status_check": _catalog_contract(
        "project_member_bindings", "CHECK", "active", "revoked"),
    "project_member_bindings_revocation_shape_check": _catalog_contract(
        "project_member_bindings", "CHECK", "status = 'active'", "revoked_at IS NULL",
        "status = 'revoked'", "revoked_at IS NOT NULL"),
    "project_files_pkey": _catalog_contract(
        "project_files", "PRIMARY KEY (file_id)"),
    "project_files_project_fk": _catalog_contract(
        "project_files", "FOREIGN KEY (org_id, project_id)",
        "REFERENCES projects(org_id, project_id) ON DELETE CASCADE"),
    "project_files_creator_fk": _catalog_contract(
        "project_files", "FOREIGN KEY (org_id, created_by_binding_id)",
        "REFERENCES identity_bindings(platform_tenant_id, binding_id)"),
    "project_files_path_check": _catalog_contract(
        "project_files", "CHECK", "char_length(path) >= 1", "char_length(path) <= 512"),
    "project_files_media_type_check": _catalog_contract(
        "project_files", "CHECK", "char_length(media_type) >= 1",
        "char_length(media_type) <= 200"),
    "project_files_content_sha256_check": _catalog_contract(
        "project_files", "CHECK", "content_sha256 ~ '^[0-9a-f]{64}$'"),
    "project_files_revision_check": _catalog_contract(
        "project_files", "CHECK (revision > 0)"),
    "project_files_scope_path_unique": _catalog_contract(
        "project_files", "UNIQUE (org_id, project_id, path)"),
    "project_web_page_revisions_pkey": _catalog_contract(
        "project_web_page_revisions", "PRIMARY KEY (org_id, project_id, revision)"),
    "project_web_page_revisions_org_id_project_id_fkey": _catalog_contract(
        "project_web_page_revisions", "FOREIGN KEY (org_id, project_id)",
        "REFERENCES projects(org_id, project_id) ON DELETE CASCADE"),
    "project_web_page_revisions_org_id_actor_binding_id_fkey": _catalog_contract(
        "project_web_page_revisions", "FOREIGN KEY (org_id, actor_binding_id)",
        "REFERENCES identity_bindings(platform_tenant_id, binding_id)"),
    "project_web_page_revisions_revision_check": _catalog_contract(
        "project_web_page_revisions", "CHECK (revision > 0)"),
    "project_web_page_revisions_document_check": _catalog_contract(
        "project_web_page_revisions", "CHECK", "jsonb_typeof(document) = 'object'"),
    "project_web_page_revisions_digest_check": _catalog_contract(
        "project_web_page_revisions", "CHECK", "digest ~ '^[0-9a-f]{64}$'"),
    "project_reference_materials_pkey": _catalog_contract(
        "project_reference_materials", "PRIMARY KEY (material_id)"),
    "reference_scope_digest": _catalog_contract(
        "project_reference_materials", "UNIQUE (org_id, project_id, sha256)"),
    "reference_project_fk": _catalog_contract(
        "project_reference_materials", "FOREIGN KEY (org_id, project_id)",
        "REFERENCES projects(org_id, project_id) ON DELETE CASCADE"),
    "reference_actor_fk": _catalog_contract(
        "project_reference_materials", "FOREIGN KEY (org_id, actor_binding_id)",
        "REFERENCES identity_bindings(platform_tenant_id, binding_id)"),
    "project_reference_materials_name_check": _catalog_contract(
        "project_reference_materials", "CHECK", "char_length(name) >= 1", "char_length(name) <= 255"),
    "project_reference_materials_media_type_check": _catalog_contract(
        "project_reference_materials", "CHECK", "media_type", "'video/quicktime'", "'text/plain'", "'application/json'", "'application/gzip'"),
    "project_reference_materials_byte_size_check": _catalog_contract(
        "project_reference_materials", "CHECK", "byte_size >= 1", "byte_size <= 67108864"),
    "reference_text_size": _catalog_contract(
        "project_reference_materials", "CHECK", "media_type", "'video/quicktime'", "'application/gzip'", "byte_size <= 8388608"),
    "project_reference_materials_sha256_check": _catalog_contract(
        "project_reference_materials", "CHECK", "sha256 ~ '^[0-9a-f]{64}$'"),
    "project_materials_pkey": _catalog_contract(
        "project_materials", "PRIMARY KEY (material_id)"),
    "project_materials_org_id_project_id_sha256_key": _catalog_contract(
        "project_materials", "UNIQUE (org_id, project_id, sha256)"),
    "project_materials_org_id_project_id_fkey": _catalog_contract(
        "project_materials", "FOREIGN KEY (org_id, project_id)",
        "REFERENCES projects(org_id, project_id) ON DELETE CASCADE"),
    "project_materials_org_id_actor_binding_id_fkey": _catalog_contract(
        "project_materials", "FOREIGN KEY (org_id, actor_binding_id)",
        "REFERENCES identity_bindings(platform_tenant_id, binding_id)"),
    "project_materials_name_check": _catalog_contract(
        "project_materials", "CHECK", "char_length(name) >= 1", "char_length(name) <= 255"),
    "project_materials_media_type_check": _catalog_contract(
        "project_materials", "CHECK", "media_type", "'image/jpeg'", "'image/png'", "'image/heif'"),
    "project_materials_byte_size_check": _catalog_contract(
        "project_materials", "CHECK", "byte_size >= 1", "byte_size <= 16777216"),
    "project_materials_sha256_check": _catalog_contract(
        "project_materials", "CHECK", "sha256 ~ '^[0-9a-f]{64}$'"),
    "project_materials_width_check": _catalog_contract(
        "project_materials", "CHECK (width > 0)"),
    "project_materials_preview_media_type_check": _catalog_contract(
        "project_materials", "CHECK", "preview_media_type = 'image/jpeg'"),
    "project_materials_preview_sha256_check": _catalog_contract(
        "project_materials", "CHECK", "preview_sha256 ~ '^[0-9a-f]{64}$'"),
    "project_lifecycle_receipts_pkey": _catalog_contract(
        "project_lifecycle_receipts", "PRIMARY KEY (receipt_id)"),
    "project_lifecycle_receipts_project_fk": _catalog_contract(
        "project_lifecycle_receipts", "FOREIGN KEY (org_id, project_id)",
        "REFERENCES projects(org_id, project_id) ON DELETE CASCADE"),
    "project_lifecycle_receipts_actor_fk": _catalog_contract(
        "project_lifecycle_receipts", "FOREIGN KEY (org_id, actor_binding_id)",
        "REFERENCES identity_bindings(platform_tenant_id, binding_id)"),
    "project_lifecycle_receipts_action_check": _catalog_contract(
        "project_lifecycle_receipts", "CHECK", "project_created", "member_invited",
        "member_revoked", "file_put", "file_deleted", "project_cloned",
        "project_exported", "project_reset", "project_deleted", "project_renamed"),
    "project_lifecycle_receipts_idempotency_key_check": _catalog_contract(
        "project_lifecycle_receipts", "CHECK", "char_length(idempotency_key) >= 1",
        "char_length(idempotency_key) <= 200"),
    "project_lifecycle_receipts_input_digest_check": _catalog_contract(
        "project_lifecycle_receipts", "CHECK",
        "input_digest ~ '^[0-9a-f]{64}$'"),
    "project_lifecycle_receipts_idempotency_unique": _catalog_contract(
        "project_lifecycle_receipts",
        "UNIQUE (org_id, project_id, action, idempotency_key)"),
    # 0125 studio credits. NaN checks matter: PostgreSQL sorts NaN above
    # every number, so "x >= 0" alone would admit it.
    "studio_credit_accounts_pkey": _catalog_contract(
        "studio_credit_accounts", "PRIMARY KEY (principal_kind, principal_id)"),
    "studio_credit_accounts_kind_check": _catalog_contract(
        "studio_credit_accounts", "CHECK", "principal_kind = ANY (ARRAY['guest', 'org'])"),
    "studio_credit_accounts_id_check": _catalog_contract(
        "studio_credit_accounts", "CHECK", "char_length(principal_id) >= 1",
        "char_length(principal_id) <= 200"),
    "studio_credit_accounts_granted_check": _catalog_contract(
        "studio_credit_accounts", "CHECK", "granted_usd >= 0", "granted_usd <> 'NaN'::numeric"),
    "studio_credit_accounts_settled_check": _catalog_contract(
        "studio_credit_accounts", "CHECK", "settled_usd >= 0", "settled_usd <> 'NaN'::numeric"),
    "studio_credit_holds_pkey": _catalog_contract(
        "studio_credit_holds", "PRIMARY KEY (hold_id)"),
    "studio_credit_holds_turn_ref_key": _catalog_contract(
        "studio_credit_holds", "UNIQUE (turn_ref)"),
    "studio_credit_holds_account_fkey": _catalog_contract(
        "studio_credit_holds", "FOREIGN KEY (principal_kind, principal_id)",
        "REFERENCES studio_credit_accounts(principal_kind, principal_id)"),
    "studio_credit_holds_turn_ref_check": _catalog_contract(
        "studio_credit_holds", "CHECK", "char_length(turn_ref) >= 1",
        "char_length(turn_ref) <= 200"),
    "studio_credit_holds_amount_check": _catalog_contract(
        "studio_credit_holds", "CHECK", "amount_usd > 0", "amount_usd <> 'NaN'::numeric"),
    "studio_credit_holds_payer_check": _catalog_contract(
        "studio_credit_holds", "CHECK",
        "payer = ANY (ARRAY['leaf_trial', 'leaf_usage', 'byok'])"),
    "studio_credit_holds_settled_check": _catalog_contract(
        "studio_credit_holds", "CHECK", "settled_at IS NULL AND settled_usd IS NULL",
        "settled_at IS NOT NULL AND settled_usd >= 0", "settled_usd <> 'NaN'::numeric"),
    "studio_credit_hold_caps_pkey": _catalog_contract(
        "studio_credit_hold_caps", "PRIMARY KEY (hold_id, counter_key)"),
    "studio_credit_hold_caps_hold_fkey": _catalog_contract(
        "studio_credit_hold_caps", "FOREIGN KEY (hold_id)",
        "REFERENCES studio_credit_holds(hold_id)"),
    "studio_credit_hold_caps_charged_check": _catalog_contract(
        "studio_credit_hold_caps", "CHECK", "charged_micro > 0"),
    "studio_credit_counters_pkey": _catalog_contract(
        "studio_credit_counters", "PRIMARY KEY (namespace, counter_key)"),
    "studio_credit_counters_value_check": _catalog_contract(
        "studio_credit_counters", "CHECK", "value >= 0"),
    "studio_usage_events_pkey": _catalog_contract(
        "studio_usage_events", "PRIMARY KEY (event_id)"),
    "studio_usage_events_turn_ref_key": _catalog_contract(
        "studio_usage_events", "UNIQUE (turn_ref)"),
    "studio_usage_events_account_fkey": _catalog_contract(
        "studio_usage_events", "FOREIGN KEY (principal_kind, principal_id)",
        "REFERENCES studio_credit_accounts(principal_kind, principal_id)"),
    "studio_usage_events_usd_check": _catalog_contract(
        "studio_usage_events", "CHECK", "usd >= 0", "usd <> 'NaN'::numeric"),
    "studio_usage_events_source_check": _catalog_contract(
        "studio_usage_events", "CHECK", "source = ANY (ARRAY['turn_usage', 'full_hold'])"),
    "studio_usage_events_payer_check": _catalog_contract(
        "studio_usage_events", "CHECK",
        "payer = ANY (ARRAY['leaf_trial', 'leaf_usage', 'byok'])"),
    # 0128 studio BYO key vault. The nonce length and the hex fingerprint are
    # what decrypt and display rely on, so a drifted check fails readiness.
    "studio_byok_keys_pkey": _catalog_contract(
        "studio_byok_keys", "PRIMARY KEY (org_id)"),
    "studio_byok_keys_org_fkey": _catalog_contract(
        "studio_byok_keys", "FOREIGN KEY (org_id)", "REFERENCES orgs(org_id)",
        "ON DELETE CASCADE"),
    "studio_byok_keys_ciphertext_check": _catalog_contract(
        "studio_byok_keys", "CHECK", "octet_length(ciphertext) > 16"),
    "studio_byok_keys_nonce_check": _catalog_contract(
        "studio_byok_keys", "CHECK", "octet_length(nonce) = 12"),
    "studio_byok_keys_data_key_check": _catalog_contract(
        "studio_byok_keys", "CHECK", "octet_length(encrypted_data_key) > 0"),
    "studio_byok_keys_kms_key_id_check": _catalog_contract(
        "studio_byok_keys", "CHECK", "char_length(kms_key_id) >= 1",
        "char_length(kms_key_id) <= 2048"),
    "studio_byok_keys_fingerprint_check": _catalog_contract(
        "studio_byok_keys", "CHECK", "fingerprint_hmac ~ '^[0-9a-f]{64}$'"),
    "studio_byok_keys_last4_check": _catalog_contract(
        "studio_byok_keys", "CHECK", "char_length(last4) = 4", "last4 ~"),
    "studio_account_deletions_pkey": _catalog_contract(
        "studio_account_deletions", "PRIMARY KEY (org_id, user_id, key_digest)"),
    "studio_account_deletions_org_id_fkey": _catalog_contract(
        "studio_account_deletions", "FOREIGN KEY (org_id)", "REFERENCES orgs(org_id)"),
    "studio_account_deletions_status_check": _catalog_contract(
        "studio_account_deletions", "CHECK", "status", "'scheduled'", "'cancelled'",
        "'purging'", "'purged'"),
    # 0141 Studio Lite free AI grant claims. One grant per identity and per org is
    # the anti-farming guarantee, so a drifted key or check fails readiness.
    "studio_free_grant_claims_pkey": _catalog_contract(
        "studio_free_grant_claims", "PRIMARY KEY (identity_hmac)"),
    "studio_free_grant_claims_org_id_key": _catalog_contract(
        "studio_free_grant_claims", "UNIQUE (org_id)"),
    "studio_free_grant_claims_identity_check": _catalog_contract(
        "studio_free_grant_claims", "CHECK", "identity_hmac ~ '^[0-9a-f]{64}$'"),
    "studio_free_grant_claims_granted_check": _catalog_contract(
        "studio_free_grant_claims", "CHECK", "granted_usd >= 0",
        "granted_usd <> 'NaN'::numeric"),
    "studio_free_grant_claims_key_id_check": _catalog_contract(
        "studio_free_grant_claims", "CHECK", "key_id ~ '^[0-9a-f]{16}$'"),
    # 0142 free AI grant daily-cap waitlist: one queue row per org and one
    # cap-reached row per UTC day (the once-a-day alarm guarantee).
    "studio_free_grant_waitlist_pkey": _catalog_contract(
        "studio_free_grant_waitlist", "PRIMARY KEY (org_id)"),
    "studio_free_grant_email_settings_pkey": _catalog_contract(
        "studio_free_grant_email_settings", "PRIMARY KEY (id)"),
    "studio_free_grant_email_settings_id_check": _catalog_contract(
        "studio_free_grant_email_settings", "CHECK", "id"),
    "studio_free_grant_waitlist_identity_check": _catalog_contract(
        "studio_free_grant_waitlist", "CHECK", "identity_hmac ~ '^[0-9a-f]{64}$'"),
    "studio_free_grant_cap_days_pkey": _catalog_contract(
        "studio_free_grant_cap_days", "PRIMARY KEY (day)"),
    "studio_free_grant_cap_days_day_check": _catalog_contract(
        "studio_free_grant_cap_days", "CHECK", "day ~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}$'"),
    # 0144 LocalLink device registry. One device per public key and one use per
    # (device, nonce) are the heartbeat replay guarantees, so drift fails readiness.
    "link_devices_pkey": _catalog_contract("link_devices", "PRIMARY KEY (device_id)"),
    "link_devices_public_key_key": _catalog_contract(
        "link_devices", "UNIQUE (public_key)"),
    "link_devices_label_check": _catalog_contract(
        "link_devices", "CHECK", "char_length(label) >= 1", "char_length(label) <= 64"),
    "link_devices_public_key_check": _catalog_contract(
        "link_devices", "CHECK", "public_key ~ '^[A-Za-z0-9_-]{43}$'"),
    "link_device_nonces_pkey": _catalog_contract(
        "link_device_nonces", "PRIMARY KEY (device_id, nonce)"),
    # 0151 local-model turn meter. One row per turn and a $0 credit are the
    # money guarantees for local turns, so drift fails readiness.
    "studio_local_usage_events_pkey": _catalog_contract(
        "studio_local_usage_events", "PRIMARY KEY (event_id)"),
    "studio_local_usage_events_turn_ref_key": _catalog_contract(
        "studio_local_usage_events", "UNIQUE (turn_ref)"),
    "studio_local_usage_events_principal_kind_check": _catalog_contract(
        "studio_local_usage_events", "CHECK", "principal_kind = ANY (ARRAY['guest', 'org'])"),
    "studio_local_usage_events_provider_check": _catalog_contract(
        "studio_local_usage_events", "CHECK", "provider = 'local_device'"),
    "studio_local_usage_events_credit_check": _catalog_contract(
        "studio_local_usage_events", "CHECK", "credit_usd = 0"),
    "studio_local_usage_events_tokens_check": _catalog_contract(
        "studio_local_usage_events", "CHECK", "prompt_tokens IS NULL", "prompt_tokens >= 0",
        "completion_tokens IS NULL", "completion_tokens >= 0"),
    "studio_local_usage_events_duration_check": _catalog_contract(
        "studio_local_usage_events", "CHECK", "duration_ms >= 0"),
    "studio_local_usage_events_outcome_check": _catalog_contract(
        "studio_local_usage_events", "CHECK", "outcome = ANY (ARRAY['completed', 'failed'])"),
    # 0127 Studio Stripe billing.
    "studio_accounts_pkey": _catalog_contract("studio_accounts", "PRIMARY KEY (org_id)"),
    "studio_accounts_org_fkey": _catalog_contract(
        "studio_accounts", "FOREIGN KEY (org_id)", "REFERENCES orgs(org_id)",
        "ON DELETE CASCADE"),
    "studio_accounts_plan_check": _catalog_contract(
        "studio_accounts", "CHECK",
        "plan = ANY (ARRAY['none', 'studio_byok', 'studio_usage'])"),
    "studio_accounts_status_check": _catalog_contract(
        "studio_accounts", "CHECK",
        "status = ANY (ARRAY['inactive', 'active', 'past_due', 'canceled'])"),
    "studio_accounts_stripe_customer_key": _catalog_contract(
        "studio_accounts", "UNIQUE (stripe_customer)"),
    "studio_accounts_stripe_subscription_id_key": _catalog_contract(
        "studio_accounts", "UNIQUE (stripe_subscription_id)"),
    "studio_accounts_subscription_paid_count_check": _catalog_contract(
        "studio_accounts", "CHECK", "subscription_paid_count >= 0"),
    "studio_accounts_next_invoice_window_seq_check": _catalog_contract(
        "studio_accounts", "CHECK", "next_invoice_window_seq >= 1"),
    "stripe_events_pkey": _catalog_contract("stripe_events", "PRIMARY KEY (event_id)"),
    "stripe_events_payload_sha256_check": _catalog_contract(
        "stripe_events", "CHECK", "payload_sha256 ~ '^[0-9a-f]{64}$'"),
    "studio_usage_invoices_pkey": _catalog_contract(
        "studio_usage_invoices", "PRIMARY KEY (invoice_window_id)"),
    "studio_usage_invoices_account_fkey": _catalog_contract(
        "studio_usage_invoices", "FOREIGN KEY (org_id)",
        "REFERENCES studio_accounts(org_id)", "ON DELETE CASCADE"),
    "studio_usage_invoices_stripe_invoice_id_key": _catalog_contract(
        "studio_usage_invoices", "UNIQUE (stripe_invoice_id)"),
    "studio_usage_invoices_stripe_invoice_item_id_key": _catalog_contract(
        "studio_usage_invoices", "UNIQUE (stripe_invoice_item_id)"),
    "studio_usage_invoices_amount_check": _catalog_contract(
        "studio_usage_invoices", "CHECK", "amount_usd > 0", "amount_usd <> 'NaN'::numeric"),
    # Token membership, not the exact value array: a later expand-only
    # widening of this CHECK (0150 added 'forgiven') must never fail readiness
    # for an image that is still running. 'forgiven' is not pinned here because
    # this image's migration ledger check already requires 0150.
    "studio_usage_invoices_status_check": _catalog_contract(
        "studio_usage_invoices", "CHECK", "status", "'pending'", "'paid'", "'failed'"),
    "studio_usage_events_invoiced_window_fkey": _catalog_contract(
        "studio_usage_events", "FOREIGN KEY (invoiced_window_id)",
        "REFERENCES studio_usage_invoices(invoice_window_id)"),
    # 0126 guest trial: one workspace row per guest is the tenancy wall.
    "studio_guests_pkey": _catalog_contract(
        "studio_guests", "PRIMARY KEY (guest_id)"),
    "studio_guests_guest_id_check": _catalog_contract(
        "studio_guests", "CHECK", "guest_id ~ '^guest-[0-9a-f]{16}$'"),
    "studio_guests_ip_hash_check": _catalog_contract(
        "studio_guests", "CHECK", "char_length(ip_hash) = 64"),
    "studio_guest_projects_pkey": _catalog_contract(
        "studio_guest_projects", "PRIMARY KEY (guest_id)"),
    "studio_guest_projects_guest_fkey": _catalog_contract(
        "studio_guest_projects", "FOREIGN KEY (guest_id)",
        "REFERENCES studio_guests(guest_id)"),
    "studio_guest_projects_project_id_key": _catalog_contract(
        "studio_guest_projects", "UNIQUE (project_id)"),
    "studio_guest_projects_session_id_key": _catalog_contract(
        "studio_guest_projects", "UNIQUE (session_id)"),
    # 0129 trial claim: a recorded version count is never negative.
    "studio_guests_claimed_versions_check": _catalog_contract(
        "studio_guests", "CHECK", "claimed_versions_copied IS NULL",
        "claimed_versions_copied >= 0"),
    # 0130 Terms/Privacy acceptance audit: a checkout row always carries the
    # separate auto-renewal consent, and an IP is only ever its HMAC.
    "studio_terms_acceptances_pkey": _catalog_contract(
        "studio_terms_acceptances", "PRIMARY KEY (acceptance_id)"),
    "studio_terms_acceptances_principal_kind_check": _catalog_contract(
        "studio_terms_acceptances", "CHECK", "principal_kind = ANY (ARRAY['guest', 'org'])"),
    "studio_terms_acceptances_principal_id_check": _catalog_contract(
        "studio_terms_acceptances", "CHECK", "char_length(principal_id) >= 1",
        "char_length(principal_id) <= 128"),
    "studio_terms_acceptances_versions_check": _catalog_contract(
        "studio_terms_acceptances", "CHECK", "char_length(terms_version) >= 1",
        "char_length(terms_version) <= 64", "char_length(privacy_version) >= 1",
        "char_length(privacy_version) <= 64"),
    "studio_terms_acceptances_context_check": _catalog_contract(
        "studio_terms_acceptances", "CHECK",
        "context = ANY (ARRAY['trial_start', 'signup', 'checkout'])"),
    "studio_terms_acceptances_ip_hash_check": _catalog_contract(
        "studio_terms_acceptances", "CHECK", "ip_hash IS NULL",
        "ip_hash ~ '^[0-9a-f]{64}$'"),
    "studio_terms_acceptances_checkout_autorenew_check": _catalog_contract(
        "studio_terms_acceptances", "CHECK", "context <> 'checkout'",
        "auto_renew_accepted = true"),
}

_REQUIRED_INDEXES = {
    "studio_data_exports_active": _catalog_contract(
        "studio_data_exports", "CREATE UNIQUE INDEX", "(org_id, user_id)",
        "WHERE", "state = ANY (ARRAY['queued', 'running'])"),
    "studio_account_deletions_pending": _catalog_contract(
        "studio_account_deletions", "CREATE UNIQUE INDEX", "(org_id, user_id)",
        "WHERE", "'scheduled'", "'purging'"),
    # 0141: the free-grant key-rotation check reads min/max(key_id) through it.
    "studio_free_grant_claims_key_id_idx": _catalog_contract(
        "studio_free_grant_claims", "(key_id)"),
    # 0142: waitlist FIFO order (position, head of queue, admission sweep).
    "studio_free_grant_waitlist_queue_idx": _catalog_contract(
        "studio_free_grant_waitlist", "(queued_at, org_id)", "WHERE", "admitted_at IS NULL"),
    # 0144: every user-facing LocalLink device read is scoped by owner.
    "link_devices_owner_idx": _catalog_contract(
        "link_devices", "(tenant_id, owner_subject)"),
    # 0151: the per-principal usage meter read.
    "studio_local_usage_events_principal_period": _catalog_contract(
        "studio_local_usage_events", "(principal_kind, principal_id, created_at)"),
    "org_invitations_pending_org_idx": _catalog_contract(
        "org_invitations", "(org_id)", "WHERE", "accepted_at IS NULL", "revoked_at IS NULL"),
    "idx_tenant_cost_events_org_period": _catalog_contract(
        "tenant_cost_events", "(org_id, occurred_at)"),
    "idx_tenant_cost_events_org_addon_period": _catalog_contract(
        "tenant_cost_events", "(org_id, addon, occurred_at)"),
    "tenant_addon_settings_pkey": _catalog_contract(
        "tenant_addon_settings", "CREATE UNIQUE INDEX", "(org_id, addon)"),
    "idx_project_solve_exchanges_scope": _catalog_contract(
        "project_solve_exchanges", "(org_id, project_id, drawing_id, job_id)"),
    "idx_project_sizing_exchanges_scope": _catalog_contract(
        "project_sizing_exchanges",
        "(org_id, project_id, drawing_id, job_id)"),
    "engine_change_cards_newest": _catalog_contract(
        "engine_change_cards", "(created_at DESC, card_id DESC)"),
    "campaign_host_operations_poll_idx": _catalog_contract(
        "campaign_host_operations", "(machine_id, created_at, operation_id)", "WHERE", "outcome IS NULL"),
    "campaigns_host_scope_uq": _catalog_contract(
        "campaigns", "CREATE UNIQUE INDEX", "(campaign_id, org_id, project_id, tenant_id)"),
    "campaign_enrollments_host_scope_uq": _catalog_contract(
        "campaign_host_enrollments", "CREATE UNIQUE INDEX", "(enrollment_id, org_id, project_id, campaign_id)"),
    "campaign_links_host_scope_uq": _catalog_contract(
        "campaign_capability_links", "CREATE UNIQUE INDEX", "(link_id, enrollment_id, org_id, project_id, campaign_id)"),
    "async_jobs_host_scope_uq": _catalog_contract(
        "async_jobs", "CREATE UNIQUE INDEX", "(job_id, tenant_id, org_id, project_id)"),
    "idx_ios_ship_executions_scope": _catalog_contract(
        "ios_ship_executions", "(org_id, project_id, created_at DESC)"),
    "idx_ios_ship_receipts_scope": _catalog_contract(
        "ios_ship_receipts", "(org_id, project_id, created_at DESC)"),
    "project_member_bindings_one_active": _catalog_contract(
        "project_member_bindings", "CREATE UNIQUE INDEX",
        "(org_id, project_id, binding_id)", "WHERE", "status = 'active'"),
    "idx_project_member_bindings_scope": _catalog_contract(
        "project_member_bindings", "(org_id, project_id, created_at, membership_id)"),
    "idx_project_files_scope": _catalog_contract(
        "project_files", "(org_id, project_id, path)"),
    "reference_scope_page": _catalog_contract(
        "project_reference_materials", "(org_id, project_id, material_id)"),
    "project_materials_scope_page": _catalog_contract(
        "project_materials", "(org_id, project_id, material_id)"),
    "idx_project_lifecycle_receipts_scope": _catalog_contract(
        "project_lifecycle_receipts", "(org_id, project_id, created_at, receipt_id)"),
    "project_lifecycle_receipts_create_idempotency": _catalog_contract(
        "project_lifecycle_receipts", "CREATE UNIQUE INDEX",
        "(org_id, action, idempotency_key)", "WHERE", "action = 'project_created'"),
    "idx_billing_subscription_events_period": _catalog_contract(
        "billing_subscription_events", "(observed_at, event_key)"),
    "idx_billing_subscription_events_org_period": _catalog_contract(
        "billing_subscription_events", "(org_id, observed_at)"),
    "idx_unit_economics_observations_period": _catalog_contract(
        "unit_economics_observations", "(period_start, period_end, kind, category)"),
    # 0125: one open hold per principal is a database invariant, not only a
    # reserve() check.
    "studio_credit_holds_one_open": _catalog_contract(
        "studio_credit_holds", "CREATE UNIQUE INDEX",
        "(principal_kind, principal_id)", "WHERE", "settled_at IS NULL"),
    "studio_credit_holds_open_age": _catalog_contract(
        "studio_credit_holds", "(created_at)", "WHERE", "settled_at IS NULL"),
    "studio_usage_events_principal_period": _catalog_contract(
        "studio_usage_events", "(principal_kind, principal_id, created_at)"),
    # 0127: the unbilled-usage scan the invoicer runs per org.
    "studio_usage_events_unbilled_org_idx": _catalog_contract(
        "studio_usage_events", "(principal_id, created_at)", "WHERE",
        "invoiced_window_id IS NULL"),
    "studio_usage_invoices_org_status": _catalog_contract(
        "studio_usage_invoices", "(org_id, status, created_at)"),
    # 0130: the current-acceptance lookup per principal.
    "studio_terms_acceptances_principal_idx": _catalog_contract(
        "studio_terms_acceptances", "(principal_kind, principal_id, accepted_at DESC)"),
    "studio_disclaimer_receipt_idx": _catalog_contract(
        "studio_terms_acceptances", "CREATE UNIQUE INDEX",
        "(principal_kind, principal_id, actor_binding_id, terms_version, privacy_version, disclaimer_version)",
        "WHERE disclaimer_version IS NOT NULL"),
}

_REQUIRED_TRIGGERS = {
    "studio_guard_purging_membership": _catalog_contract(
        "identity_bindings", "BEFORE INSERT OR UPDATE OF", "FOR EACH ROW",
        "EXECUTE FUNCTION studio_guard_purging_membership()"),
    "org_invitation_receipts_immutable": _catalog_contract(
        "org_invitation_receipts", "BEFORE DELETE OR UPDATE", "FOR EACH ROW",
        "EXECUTE FUNCTION reject_org_invitation_receipt_mutation()"),
    "project_web_page_revisions_immutable": _catalog_contract(
        "project_web_page_revisions", "BEFORE UPDATE", "FOR EACH ROW",
        "EXECUTE FUNCTION leaf_web_page_revision_immutable()"),
    "tenant_cost_events_immutable": _catalog_contract(
        "tenant_cost_events", "BEFORE DELETE OR UPDATE", "FOR EACH ROW",
        "EXECUTE FUNCTION leaf_reject_tenant_cost_mutation()"),
    "project_solve_exchanges_guard": _catalog_contract(
        "project_solve_exchanges", "BEFORE UPDATE", "FOR EACH ROW",
        "EXECUTE FUNCTION guard_project_solve_exchange()"),
    "project_solve_exchanges_async_guard": _catalog_contract(
        "project_solve_exchanges", "BEFORE UPDATE", "FOR EACH ROW",
        "EXECUTE FUNCTION guard_project_solve_async()"),
    "project_sizing_exchange_completion": _catalog_contract(
        "project_sizing_exchanges", "AFTER INSERT OR UPDATE",
        "DEFERRABLE INITIALLY DEFERRED", "FOR EACH ROW",
        "WHEN (new.state = 'published')",
        "EXECUTE FUNCTION check_project_sizing_exchange_completion()"),
    "jobs_sizing_exchange_completion": _catalog_contract(
        "jobs", "AFTER UPDATE", "DEFERRABLE INITIALLY DEFERRED", "FOR EACH ROW",
        "WHEN (old.status IS DISTINCT FROM new.status OR "
        "old.output_version_id IS DISTINCT FROM new.output_version_id)",
        "EXECUTE FUNCTION check_project_sizing_exchange_completion()"),
    "project_sizing_exchanges_guard": _catalog_contract(
        "project_sizing_exchanges", "BEFORE UPDATE", "FOR EACH ROW",
        "EXECUTE FUNCTION guard_project_sizing_exchange()"),
    "project_drawing_checkouts_guard": _catalog_contract(
        "project_drawing_checkouts", "BEFORE UPDATE", "FOR EACH ROW",
        "EXECUTE FUNCTION guard_project_drawing_checkout()"),
    "engine_change_cards_guard": _catalog_contract(
        "engine_change_cards", "BEFORE DELETE OR UPDATE", "FOR EACH ROW",
        "EXECUTE FUNCTION guard_engine_change_card()"),
    "campaign_invocation_identity_immutable": _catalog_contract(
        "campaign_capability_invocations", "BEFORE UPDATE", "FOR EACH ROW",
        "EXECUTE FUNCTION campaign_invocation_identity_immutable()"),
    "campaign_answers_immutable": _catalog_contract(
        "campaign_answers", "BEFORE DELETE OR UPDATE", "FOR EACH ROW",
        "EXECUTE FUNCTION leaf_reject_ledger_mutation()"),
    "campaign_stage_receipts_immutable": _catalog_contract(
        "campaign_stage_receipts", "BEFORE DELETE OR UPDATE", "FOR EACH ROW",
        "EXECUTE FUNCTION leaf_reject_ledger_mutation()"),
    "campaign_events_immutable": _catalog_contract(
        "campaign_events", "BEFORE DELETE OR UPDATE", "FOR EACH ROW",
        "EXECUTE FUNCTION leaf_reject_ledger_mutation()"),
    "ios_ship_receipts_immutable": _catalog_contract(
        "ios_ship_receipts", "BEFORE DELETE OR UPDATE", "FOR EACH ROW",
        "EXECUTE FUNCTION leaf_reject_ledger_mutation()"),
    "ios_ship_source_catalog_immutable": _catalog_contract(
        "ios_ship_source_catalog", "BEFORE DELETE OR UPDATE", "FOR EACH ROW",
        "EXECUTE FUNCTION leaf_reject_ledger_mutation()"),
    "project_lifecycle_receipts_immutable": _catalog_contract(
        "project_lifecycle_receipts", "BEFORE DELETE OR UPDATE", "FOR EACH ROW",
        "EXECUTE FUNCTION leaf_reject_ledger_mutation()"),
    "billing_subscription_events_immutable": _catalog_contract(
        "billing_subscription_events", "BEFORE DELETE OR UPDATE", "FOR EACH ROW",
        "EXECUTE FUNCTION leaf_reject_unit_economics_ledger_mutation()"),
    "unit_economics_observations_immutable": _catalog_contract(
        "unit_economics_observations", "BEFORE DELETE OR UPDATE", "FOR EACH ROW",
        "EXECUTE FUNCTION leaf_reject_unit_economics_ledger_mutation()"),
}


# Names below are stable database API. They enforce idempotency, fencing, state
# shape, referential integrity, and immutable audit records used by callers.
_AUTHORITY_REQUIRED_CONSTRAINTS = {
    "devices": {
        "device_enrollments_pkey": _catalog_contract("device_enrollments", "PRIMARY KEY (enrollment_id)"),
        "device_enrollments_token_sha256_key": _catalog_contract("device_enrollments", "UNIQUE (token_sha256)"),
        "devices_pkey": _catalog_contract("devices", "PRIMARY KEY (device_id)"),
        "devices_public_key_key": _catalog_contract("devices", "UNIQUE (public_key)"),
        "devices_tenant_id_device_id_key": _catalog_contract("devices", "UNIQUE (tenant_id, device_id)"),
        "device_commands_pkey": _catalog_contract("device_commands", "PRIMARY KEY (command_id)"),
        "device_commands_tenant_id_device_id_fkey": _catalog_contract(
            "device_commands", "FOREIGN KEY (tenant_id, device_id)", "REFERENCES devices(tenant_id, device_id)"),
        "device_commands_op_check": _catalog_contract(
            "device_commands", "CHECK", "op", "pkg.install", "pkg.upgrade", "pkg.uninstall", "pkg.health",
            "http.proxy", "ha.onboard", "ha.flow.start", "ha.flow.step", "ha.flow.list", "agent.pause", "agent.update"),
        "device_commands_state_check": _catalog_contract("device_commands", "CHECK", "state", "queued", "leased", "done", "expired"),
        "device_nonces_pkey": _catalog_contract("device_nonces", "PRIMARY KEY (device_id, nonce)"),
        "device_relay_tokens_pkey": _catalog_contract("device_relay_tokens", "PRIMARY KEY (token_id)"),
        "device_relay_tokens_token_sha256_key": _catalog_contract("device_relay_tokens", "UNIQUE (token_sha256)"),
        "device_relay_tokens_tenant_id_device_id_fkey": _catalog_contract(
            "device_relay_tokens", "FOREIGN KEY (tenant_id, device_id)", "REFERENCES devices(tenant_id, device_id)"),
        "device_audit_pkey": _catalog_contract("device_audit", "PRIMARY KEY (event_id)"),
        "device_audit_status_check": _catalog_contract("device_audit", "CHECK", "status", "ok", "error", "refused"),
    },
    "lab_runs": {
        "lab_activations_pkey": _catalog_contract("lab_activations", "PRIMARY KEY (tenant_id, activation_id)"),
        "lab_activations_interval_s_check": _catalog_contract("lab_activations", "CHECK", "interval_s", "60", "86400"),
        "lab_activations_state_check": _catalog_contract("lab_activations", "CHECK", "state", "active", "paused", "expired", "stopped", "off"),
        "lab_activation_transitions_pkey": _catalog_contract("lab_activation_transitions", "PRIMARY KEY (tenant_id, activation_id, seq)"),
        "lab_activation_transitions_tenant_id_activation_id_fkey": _catalog_contract(
            "lab_activation_transitions", "FOREIGN KEY (tenant_id, activation_id)",
            "REFERENCES lab_activations(tenant_id, activation_id)"),
        "lab_runs_pkey": _catalog_contract("lab_runs", "PRIMARY KEY (tenant_id, run_id)"),
        "lab_stream_leases_pkey": _catalog_contract("lab_stream_leases", "PRIMARY KEY (principal, stream_id)"),
        "lab_runs_attempt_wall_cap_seconds_check": _catalog_contract(
            "lab_runs", "CHECK", "attempt_wall_cap_seconds > 0"),
        "lab_runs_claimed_color_check": _catalog_contract("lab_runs", "CHECK", "claimed_color", "active", "idle"),
        "lab_worker_status_pkey": _catalog_contract("lab_worker_status", "PRIMARY KEY (worker_id)"),
        "lab_worker_status_color_check": _catalog_contract("lab_worker_status", "CHECK", "color", "active", "idle"),
        "lab_worker_control_pkey": _catalog_contract("lab_worker_control", "PRIMARY KEY (id)"),
        "lab_worker_control_id_check": _catalog_contract("lab_worker_control", "CHECK", "id", "global"),
        "lab_run_events_pkey": _catalog_contract("lab_run_events", "PRIMARY KEY (tenant_id, run_id, seq)"),
        "lab_runs_state_check": _catalog_contract(
            "lab_runs", "CHECK", "state", "queued", "running", "finished", "failed", "cancelled"),
        "lab_run_events_tenant_id_run_id_fkey": _catalog_contract(
            "lab_run_events", "FOREIGN KEY (tenant_id, run_id)",
            "REFERENCES lab_runs(tenant_id, run_id)", "ON DELETE CASCADE"),
    },
    "lab": {
        "lab_git_tenants_pkey": _catalog_contract("lab_git_tenants", "PRIMARY KEY (tenant_id)"),
        "lab_git_tenants_mode_check": _catalog_contract("lab_git_tenants", "CHECK", "mode", "ledger", "replaying", "mirror"),
        "lab_git_mirror_pkey": _catalog_contract("lab_git_mirror", "PRIMARY KEY (tenant_id, doc_id, revision)"),
        "lab_git_generations_pkey": _catalog_contract("lab_git_generations", "PRIMARY KEY (tenant_id)"),
        "lab_git_authority_pkey": _catalog_contract("lab_git_authority", "PRIMARY KEY (tenant_id)"),
        "lab_git_pending_pkey": _catalog_contract("lab_git_pending", "PRIMARY KEY (op_id)"),
        "lab_git_commits_pkey": _catalog_contract("lab_git_commits", "PRIMARY KEY (tenant_id, commit)"),
        "lab_git_outbox_pkey": _catalog_contract("lab_git_outbox", "PRIMARY KEY (outbox_id)"),
        "lab_git_quarantine_pkey": _catalog_contract("lab_git_quarantine", "PRIMARY KEY (tenant_id, op_id)"),
        "lab_git_transitions_pkey": _catalog_contract("lab_git_transitions", "PRIMARY KEY (tenant_id, transition_id)"),
        "lab_git_generations_generation_check": _catalog_contract("lab_git_generations", "CHECK", "generation > 0"),
        "lab_git_authority_mode_check": _catalog_contract("lab_git_authority", "CHECK", "mode", "git", "draining"),
        "lab_git_pending_expected_parents_check": _catalog_contract("lab_git_pending", "CHECK", "leaf_lab_git_parents_valid(expected_parents)"),
        "lab_git_pending_rebase_count_check": _catalog_contract("lab_git_pending", "CHECK", "rebase_count >= 0", "rebase_count <= 3"),
        "lab_git_pending_state_check": _catalog_contract("lab_git_pending", "CHECK", "state", "staged", "committing", "ambiguous", "abandoned"),
        "lab_git_outbox_tenant_id_kind_identity_key": _catalog_contract("lab_git_outbox", "UNIQUE (tenant_id, kind, identity)"),
        "lab_git_transitions_state_check": _catalog_contract("lab_git_transitions", "CHECK", "state", "planned", "fenced", "resolved", "drained", "proven", "done", "reverted"),
        "lab_blobs_pkey": _catalog_contract("lab_blobs", "PRIMARY KEY (tenant_id, sha256)"),
        "lab_revisions_pkey": _catalog_contract("lab_revisions", "PRIMARY KEY (tenant_id, doc_id, revision)"),
        "lab_documents_pkey": _catalog_contract("lab_documents", "PRIMARY KEY (tenant_id, doc_id)"),
        "lab_documents_kind_check": _catalog_contract("lab_documents", "CHECK", "kind", "graph", "widget"),
        "lab_publish_receipts_pkey": _catalog_contract("lab_publish_receipts", "PRIMARY KEY (receipt_id)"),
        "lab_blobs_bytes_check": _catalog_contract(
            "lab_blobs", "CHECK", "canonical_bytes = convert_to(canonical_text, 'UTF8')",
            "byte_count = octet_length(canonical_bytes)", "byte_count <= 262144",
            "sha256 = encode(sha256(canonical_bytes), 'hex')"),
        "lab_revisions_parent_check": _catalog_contract(
            "lab_revisions", "CHECK", "parent_revision IS NULL", "parent_revision < revision"),
        "lab_revisions_tenant_id_sha256_fkey": _catalog_contract(
            "lab_revisions", "FOREIGN KEY (tenant_id, sha256)", "REFERENCES lab_blobs(tenant_id, sha256)"),
        "lab_revisions_tenant_id_doc_id_parent_revision_fkey": _catalog_contract(
            "lab_revisions", "FOREIGN KEY (tenant_id, doc_id, parent_revision)", "REFERENCES lab_revisions(tenant_id, doc_id, revision)"),
        "lab_documents_tenant_id_doc_id_head_fkey": _catalog_contract(
            "lab_documents", "FOREIGN KEY (tenant_id, doc_id, head)", "REFERENCES lab_revisions(tenant_id, doc_id, revision)"),
        "lab_documents_tenant_id_doc_id_published_revision_fkey": _catalog_contract(
            "lab_documents", "FOREIGN KEY (tenant_id, doc_id, published_revision)", "REFERENCES lab_revisions(tenant_id, doc_id, revision)"),
        "lab_publish_receipts_tenant_id_doc_id_new_head_fkey": _catalog_contract(
            "lab_publish_receipts", "FOREIGN KEY (tenant_id, doc_id, new_head)", "REFERENCES lab_revisions(tenant_id, doc_id, revision)"),
        "lab_publish_receipts_tenant_id_sha256_fkey": _catalog_contract(
            "lab_publish_receipts", "FOREIGN KEY (tenant_id, sha256)", "REFERENCES lab_blobs(tenant_id, sha256)"),
    },
    "annotations": {
        "annotation_targets_pkey": _catalog_contract(
            "annotation_targets",
            "PRIMARY KEY (tenant_id, org_id, project_id, drawing_id)"),
        "annotation_targets_tenant_org_match": _catalog_contract(
            "annotation_targets", "CHECK", "tenant_id = org_id"),
        "annotation_targets_project_fk": _catalog_contract(
            "annotation_targets", "FOREIGN KEY (org_id, project_id)",
            "REFERENCES projects(org_id, project_id)", "ON DELETE CASCADE"),
        "annotation_targets_drawing_fk": _catalog_contract(
            "annotation_targets", "FOREIGN KEY (drawing_id, project_id, org_id)",
            "REFERENCES drawing_artifacts(drawing_id, project_id, org_id)",
            "ON DELETE CASCADE"),
        "annotation_batches_pkey": _catalog_contract(
            "annotation_batches", "PRIMARY KEY (batch_id, revision)"),
        "annotation_batches_tenant_org_match": _catalog_contract(
            "annotation_batches", "CHECK", "tenant_id = org_id"),
        "annotation_batches_kind_link_check": _catalog_contract(
            "annotation_batches", "CHECK", "kind = 'apply'",
            "reverses_batch_id IS NULL", "reverses_commit IS NULL",
            "reverses_tree IS NULL", "kind = 'undo'",
            "reverses_batch_id IS NOT NULL", "reverses_commit IS NOT NULL",
            "reverses_tree IS NOT NULL"),
        "annotation_batches_target_fk": _catalog_contract(
            "annotation_batches",
            "FOREIGN KEY (tenant_id, org_id, project_id, drawing_id)",
            "REFERENCES annotation_targets(tenant_id, org_id, project_id, drawing_id)",
            "ON DELETE CASCADE"),
        "annotation_batches_session_id_fkey": _catalog_contract(
            "annotation_batches", "FOREIGN KEY (session_id)",
            "REFERENCES app_sessions(session_id)", "ON DELETE CASCADE"),
        "annotation_batches_created_by_binding_id_fkey": _catalog_contract(
            "annotation_batches", "FOREIGN KEY (created_by_binding_id)",
            "REFERENCES identity_bindings(binding_id)"),
        "annotation_audit_pkey": _catalog_contract(
            "annotation_audit", "PRIMARY KEY (audit_id)"),
        "annotation_audit_tenant_org_match": _catalog_contract(
            "annotation_audit", "CHECK", "tenant_id = org_id"),
        "annotation_audit_batch_revision_fk": _catalog_contract(
            "annotation_audit", "FOREIGN KEY (batch_id, batch_revision)",
            "REFERENCES annotation_batches(batch_id, revision)", "ON DELETE CASCADE"),
        "annotation_audit_drawing_fk": _catalog_contract(
            "annotation_audit", "FOREIGN KEY (drawing_id, project_id, org_id)",
            "REFERENCES drawing_artifacts(drawing_id, project_id, org_id)",
            "ON DELETE CASCADE"),
        "annotation_audit_actor_binding_id_fkey": _catalog_contract(
            "annotation_audit", "FOREIGN KEY (actor_binding_id)",
            "REFERENCES identity_bindings(binding_id)"),
    },
    "jobs": {
        "async_jobs_pkey": _catalog_contract("async_jobs", "PRIMARY KEY (job_id)"),
        "async_job_terminal_conflicts_pkey": _catalog_contract(
            "async_job_terminal_conflicts", "PRIMARY KEY (job_id, fingerprint)"),
        "async_job_terminal_conflicts_job_id_fkey": _catalog_contract(
            "async_job_terminal_conflicts",
            "FOREIGN KEY (job_id) REFERENCES async_jobs(job_id) ON DELETE CASCADE"),
    },
    "callback_replay": {
        "callback_consumed_nonces_pkey": _catalog_contract(
            "callback_consumed_nonces", "PRIMARY KEY (job_id, nonce)"),
    },
    "sessions": {
        "app_sessions_pkey": _catalog_contract(
            "app_sessions", "PRIMARY KEY (session_id)"),
        "app_sessions_tenant_id_drawing_id_key": _catalog_contract(
            "app_sessions", "UNIQUE", "(tenant_id, drawing_id)"),
        "app_sessions_project_scope_shape_check": _catalog_contract(
            "app_sessions", "CHECK ((org_id IS NULL) = (project_id IS NULL))"),
        "app_sessions_project_tenant_check": _catalog_contract(
            "app_sessions", "CHECK", "org_id IS NULL", "tenant_id",
            "'project:'", "org_id::text", "project_id::text"),
        "app_sessions_project_fk": _catalog_contract(
            "app_sessions", "FOREIGN KEY (org_id, project_id)",
            "REFERENCES projects(org_id, project_id)", "ON DELETE CASCADE"),
        "app_sessions_project_scope_unique": _catalog_contract(
            "app_sessions", "UNIQUE (session_id, org_id, project_id)"),
        # 0053: the scope envelope is closed-world and shape-checked at the
        # store, so a malformed kind can never be listed back to a client.
        "app_sessions_scope_kind_check": _catalog_contract(
            "app_sessions", "CHECK", "scope_kind IS NULL",
            "'project'", "'drawing'", "'entity'"),
        "app_sessions_scope_shape_check": _catalog_contract(
            "app_sessions", "CHECK ((scope_kind IS NULL) = (scope_handle IS NULL))"),
        # 0053 (review finding 7): scope_handle carries its own length bound
        # instead of leaning on the wire (routers/sessions.py SCOPE_HANDLE_MAX)
        # alone, matching the title CHECK's posture.
        "app_sessions_scope_handle_check": _catalog_contract(
            "app_sessions", "CHECK", "scope_handle IS NULL", "char_length(scope_handle)"),
        "app_sessions_title_check": _catalog_contract(
            "app_sessions", "CHECK", "title IS NULL", "char_length(title)"),
        "app_sessions_turn_count_check": _catalog_contract(
            "app_sessions", "CHECK (turn_count >= 0)"),
        # 0157: a deleted row has released (tenant_id, drawing_id) and
        # (org_id, project_id), so a new conversation can claim them.
        "app_sessions_deleted_shape_check": _catalog_contract(
            "app_sessions", "CHECK", "deleted_at IS NULL", "deleted_tenant_id IS NOT NULL",
            "tenant_id = 'deleted:' || session_id", "org_id IS NULL AND project_id IS NULL"),
        "app_session_events_pkey": _catalog_contract(
            "app_session_events", "PRIMARY KEY (session_id, seq)"),
        "app_session_events_session_id_fkey": _catalog_contract(
            "app_session_events",
            "FOREIGN KEY (session_id) REFERENCES app_sessions(session_id) ON DELETE CASCADE"),
        "app_approvals_pkey": _catalog_contract(
            "app_approvals", "PRIMARY KEY (confirmation_id)"),
        "app_session_turn_variants_pkey": _catalog_contract(
            "app_session_turn_variants", "PRIMARY KEY (session_id, group_id, variant_index)"),
        "app_session_turn_variants_scope": _catalog_contract(
            "app_session_turn_variants", "FOREIGN KEY (session_id, org_id, project_id)",
            "REFERENCES app_sessions(session_id, org_id, project_id)", "ON DELETE CASCADE"),
        "app_session_turn_variants_tenant": _catalog_contract(
            "app_session_turn_variants", "CHECK", "tenant_id = org_id::text"),
        "app_session_turn_variants_position": _catalog_contract(
            "app_session_turn_variants", "CHECK", "turn_index > 0", "variant_index > 0"),
        "app_session_requests_pkey": _catalog_contract(
            "app_session_requests", "PRIMARY KEY (request_id)"),
        "app_session_requests_session_id_fkey": _catalog_contract(
            "app_session_requests", "FOREIGN KEY (session_id)",
            "REFERENCES app_sessions(session_id)", "ON DELETE CASCADE"),
        "app_session_requests_payload_digest_check": _catalog_contract(
            "app_session_requests", "CHECK",
            "payload_digest ~ '^[0-9a-f]{64}$'"),
        "app_session_requests_state_check": _catalog_contract(
            "app_session_requests",
            "CHECK (state = ANY (ARRAY['admitted', 'queued', 'executing', "
            "'completed', 'failed', 'abandoned']))"),
        "app_session_requests_response_status_check": _catalog_contract(
            "app_session_requests",
            "CHECK (response_status IS NULL OR "
            "(response_status >= 100 AND response_status <= 599))"),
        "app_session_requests_queued_payload_present_check": _catalog_contract(
            "app_session_requests", "CHECK", "state <> 'queued'",
            "recoverable_json IS NOT NULL"),
        "app_session_requests_nonqueued_payload_absent_check": _catalog_contract(
            "app_session_requests", "CHECK", "state = 'queued'",
            "recoverable_json IS NULL"),
        "app_session_requests_executing_lease_shape_check": _catalog_contract(
            "app_session_requests", "CHECK", "state <> 'executing'",
            "turn_id IS NOT NULL", "lease_owner IS NOT NULL",
            "lease_expires_at IS NOT NULL"),
        "app_session_requests_terminal_result_shape_check": _catalog_contract(
            "app_session_requests", "CHECK", "completed", "failed",
            "abandoned", "terminal_at IS NOT NULL",
            "response_status IS NOT NULL", "response_json IS NOT NULL"),
        "app_session_requests_project_scope_shape_check": _catalog_contract(
            "app_session_requests",
            "CHECK ((org_id IS NULL) = (project_id IS NULL))"),
        "app_session_requests_project_tenant_check": _catalog_contract(
            "app_session_requests", "CHECK", "org_id IS NULL",
            "tenant_id = org_id::text"),
        "app_session_requests_project_fk": _catalog_contract(
            "app_session_requests", "FOREIGN KEY (org_id, project_id)",
            "REFERENCES projects(org_id, project_id)", "ON DELETE CASCADE"),
        "app_session_requests_session_project_fk": _catalog_contract(
            "app_session_requests",
            "FOREIGN KEY (session_id, org_id, project_id)",
            "REFERENCES app_sessions(session_id, org_id, project_id)",
            "ON DELETE CASCADE"),
    },
    "session_annex": {
        "app_session_checkpoints_pkey": _catalog_contract(
            "app_session_checkpoints", "PRIMARY KEY (checkpoint_id)"),
        "app_session_policies_pkey": _catalog_contract(
            "app_session_policies", "PRIMARY KEY (session_id)"),
        # The upsert in session_policy._pg_set_policy depends on this exact
        # conflict target; without the primary key its ON CONFLICT (session_id)
        # is a runtime error, not a silent fallback.
        "app_session_policies_policy_check": _catalog_contract(
            "app_session_policies", "CHECK",
            "confirm_all", "auto_approve_reads", "plan_first", "studio_direct"),
        "app_session_checkpoints_transcript_seq_check": _catalog_contract(
            "app_session_checkpoints", "CHECK", "transcript_seq >= 0"),
    },
    "agent": {
        "agent_approvals_pkey": _catalog_contract(
            "agent_approvals", "PRIMARY KEY (confirmation_id)"),
        "agent_plan_approver_matches": _catalog_contract(
            "agent_approvals", "CHECK", "propose_build_plan", "NOT granted",
            "proposer_subject IS NOT NULL", "decided_by IS NOT NULL", "decided_by = proposer_subject"),
        "agent_session_grants_pkey": _catalog_contract(
            "agent_session_grants",
            "PRIMARY KEY (tenant_id, session_id, action, target_key)"),
        "agent_rate_counters_pkey": _catalog_contract(
            "agent_rate_counters", "PRIMARY KEY (namespace, counter_key)"),
        "agent_fleet_state_pkey": _catalog_contract(
            "agent_fleet_state", "PRIMARY KEY (state_key)"),
        "agent_gate_audit_events_pkey": _catalog_contract(
            "agent_gate_audit_events", "PRIMARY KEY (event_id)"),
        "agent_tenant_state_pkey": _catalog_contract(
            "agent_tenant_state", "PRIMARY KEY (tenant_id)"),
        "agent_usage_turns_pkey": _catalog_contract(
            "agent_usage_turns", "PRIMARY KEY (usage_key)"),
        "agent_usage_turns_tenant_id_session_id_turn_id_key": _catalog_contract(
            "agent_usage_turns", "UNIQUE (tenant_id, session_id, turn_id)"),
    },
    "broker": {
        "broker_run_admissions_event_tenant_uq": _catalog_contract(
            "broker_run_admissions", "UNIQUE (event_key, tenant_id)"),
        "broker_usage_ledger_pkey": _catalog_contract(
            "broker_usage_ledger", "PRIMARY KEY (event_key)"),
        "broker_terminal_intent_object": _catalog_contract(
            "broker_run_admissions", "CHECK", "terminal_intent_json IS NULL",
            "jsonb_typeof(terminal_intent_json) = 'object'"),
        "broker_run_admissions_state_allowed": _catalog_contract(
            "broker_run_admissions",
            "CHECK (state = ANY (ARRAY['leased', 'executing', 'terminal']))"),
        "broker_run_admissions_state_shape": _catalog_contract(
            "broker_run_admissions", "CHECK", "state = 'leased'",
            "state = 'executing'", "state = 'terminal'"),
        "broker_usage_ledger_admission_fk": _catalog_contract(
            "broker_usage_ledger",
            "FOREIGN KEY (event_key, tenant_id)",
            "REFERENCES broker_run_admissions(event_key, tenant_id)"),
        "broker_usage_ledger_engine_seconds_nonnegative_finite": _catalog_contract(
            "broker_usage_ledger", "CHECK", "engine_seconds >= 0", "infinity"),
        "broker_usage_ledger_usd_est_nonnegative_finite": _catalog_contract(
            "broker_usage_ledger", "CHECK", "usd_est >= 0", "infinity"),
        "broker_aps_slots_admission_fk": _catalog_contract(
            "broker_aps_slots", "FOREIGN KEY (event_key, tenant_id)",
            "REFERENCES broker_run_admissions(event_key, tenant_id)"),
        "broker_aps_slots_state_allowed": _catalog_contract(
            "broker_aps_slots",
            "CHECK (state = ANY (ARRAY['held', 'released']))"),
        "broker_aps_slots_state_shape": _catalog_contract(
            "broker_aps_slots", "CHECK", "state = 'held'", "state = 'released'"),
        "broker_admission_resolution_allowed": _catalog_contract(
            "broker_admission_resolution_audit",
            "CHECK (resolution = ANY (ARRAY['confirmed_failed_no_charge', "
            "'verified_terminal']))"),
        "broker_admission_resolution_prior_state": _catalog_contract(
            "broker_admission_resolution_audit", "CHECK", "prior_state = 'executing'"),
        "broker_admission_resolution_admission_fk": _catalog_contract(
            "broker_admission_resolution_audit",
            "FOREIGN KEY (event_key, tenant_id)",
            "REFERENCES broker_run_admissions(event_key, tenant_id)"),
    },
    "guest_caps": {
        "guest_upload_counters_pkey": _catalog_contract(
            "guest_upload_counters", "PRIMARY KEY (namespace, counter_key)"),
    },
    "author_quota": {
        "author_quota_counters_pkey": _catalog_contract(
            "author_quota_counters", "PRIMARY KEY (namespace, counter_key)"),
        "author_quota_attempts_pkey": _catalog_contract(
            "author_quota_attempts", "PRIMARY KEY (tenant_id, attempt_key)"),
    },
    "drawing": {
        "drawing_authority_cutover_pkey": _catalog_contract(
            "drawing_authority_cutover", "PRIMARY KEY (id)"),
        "drawing_authority_cutover_singleton": _catalog_contract(
            "drawing_authority_cutover", "CHECK (id = 1)"),
        "drawing_authority_cutover_state_allowed": _catalog_contract(
            "drawing_authority_cutover",
            "CHECK (state = ANY (ARRAY['fence_closed', 'migrating', "
            "'migrated', 'promoted', 'rolled_back']))"),
        "drawing_authority_cutover_deadline_after_entry": _catalog_contract(
            "drawing_authority_cutover", "CHECK (deadline > entered_at)"),
        "drawing_authority_cutover_migrated_has_digest": _catalog_contract(
            "drawing_authority_cutover", "CHECK", "state", "migrated",
            "promoted", "parity_digest IS NOT NULL"),
        "drawing_store_manifests_pkey": _catalog_contract(
            "drawing_store_manifests", "PRIMARY KEY (tenant_id, drawing_id)"),
        "drawing_store_versions_pkey": _catalog_contract(
            "drawing_store_versions", "PRIMARY KEY (tenant_id, drawing_id, version)"),
        "drawing_store_versions_object_key_key": _catalog_contract(
            "drawing_store_versions", "UNIQUE (object_key)"),
        "drawing_store_versions_tenant_id_drawing_id_fkey": _catalog_contract(
            "drawing_store_versions", "FOREIGN KEY (tenant_id, drawing_id)",
            "REFERENCES drawing_store_manifests(tenant_id, drawing_id)",
            "ON DELETE CASCADE"),
        "drawing_store_versions_state_check": _catalog_contract(
            "drawing_store_versions",
            "CHECK (state = ANY (ARRAY['reserved', 'ready', 'orphaned']))"),
    },
    "upload": {
        "drawing_authority_cutover_pkey": _catalog_contract(
            "drawing_authority_cutover", "PRIMARY KEY (id)"),
        "drawing_authority_cutover_singleton": _catalog_contract(
            "drawing_authority_cutover", "CHECK (id = 1)"),
        "drawing_authority_cutover_state_allowed": _catalog_contract(
            "drawing_authority_cutover",
            "CHECK (state = ANY (ARRAY['fence_closed', 'migrating', "
            "'migrated', 'promoted', 'rolled_back']))"),
        "drawing_authority_cutover_deadline_after_entry": _catalog_contract(
            "drawing_authority_cutover", "CHECK (deadline > entered_at)"),
        "drawing_authority_cutover_migrated_has_digest": _catalog_contract(
            "drawing_authority_cutover", "CHECK", "state", "migrated",
            "promoted", "parity_digest IS NOT NULL"),
        "drawing_store_manifests_pkey": _catalog_contract(
            "drawing_store_manifests", "PRIMARY KEY (tenant_id, drawing_id)"),
        "drawing_store_versions_pkey": _catalog_contract(
            "drawing_store_versions", "PRIMARY KEY (tenant_id, drawing_id, version)"),
        "drawing_store_versions_object_key_key": _catalog_contract(
            "drawing_store_versions", "UNIQUE (object_key)"),
        "drawing_store_versions_tenant_id_drawing_id_fkey": _catalog_contract(
            "drawing_store_versions", "FOREIGN KEY (tenant_id, drawing_id)",
            "REFERENCES drawing_store_manifests(tenant_id, drawing_id)",
            "ON DELETE CASCADE"),
        "drawing_store_versions_state_check": _catalog_contract(
            "drawing_store_versions",
            "CHECK (state = ANY (ARRAY['reserved', 'ready', 'orphaned']))"),
        "drawing_upload_attempts_pkey": _catalog_contract(
            "drawing_upload_attempts", "PRIMARY KEY (tenant_id, drawing_id)"),
        "drawing_upload_attempts_status_check": _catalog_contract(
            "drawing_upload_attempts",
            "CHECK (status = ANY (ARRAY['extracting', 'ready', 'failed', "
            "'purging', 'purged']))"),
        "drawing_purge_receipts_pkey": _catalog_contract(
            "drawing_purge_receipts",
            "PRIMARY KEY (tenant_id, drawing_id, attempt, purge_fence)"),
        "drawing_purge_receipts_status_check": _catalog_contract(
            "drawing_purge_receipts",
            "CHECK (status = ANY (ARRAY['deleted', 'failed']))"),
    },
    "harness_sessions": {
        "harness_sessions_pkey": _catalog_contract(
            "harness_sessions", "PRIMARY KEY (session_id)"),
        "harness_turns_pkey": _catalog_contract(
            "harness_turns", "PRIMARY KEY (session_id, turn_id)"),
        "harness_turns_session_id_fkey": _catalog_contract(
            "harness_turns", "FOREIGN KEY (session_id)",
            "REFERENCES harness_sessions(session_id)", "ON DELETE CASCADE"),
        "harness_events_pkey": _catalog_contract(
            "harness_events", "PRIMARY KEY (session_id, seq)"),
        "harness_events_session_id_fkey": _catalog_contract(
            "harness_events", "FOREIGN KEY (session_id)",
            "REFERENCES harness_sessions(session_id)", "ON DELETE CASCADE"),
        "harness_confirmations_pkey": _catalog_contract(
            "harness_confirmations", "PRIMARY KEY (confirmation_id)"),
        "harness_confirmations_session_id_fkey": _catalog_contract(
            "harness_confirmations", "FOREIGN KEY (session_id)",
            "REFERENCES harness_sessions(session_id)", "ON DELETE CASCADE"),
        "harness_usage_pkey": _catalog_contract(
            "harness_usage", "PRIMARY KEY (usage_id)"),
        "harness_usage_session_id_fkey": _catalog_contract(
            "harness_usage", "FOREIGN KEY (session_id)",
            "REFERENCES harness_sessions(session_id)", "ON DELETE CASCADE"),
        "harness_tenant_repo_leases_pkey": _catalog_contract(
            "harness_tenant_repo_leases", "PRIMARY KEY (tenant_id)"),
        "harness_tenant_mcp_approvals_pkey": _catalog_contract(
            "harness_tenant_mcp_approvals", "PRIMARY KEY (approval_id)"),
        "harness_tenant_mcp_approvals_id_check": _catalog_contract(
            "harness_tenant_mcp_approvals",
            "CHECK (approval_id ~ '^[A-Za-z0-9_-]{8,256}$')"),
        "harness_tenant_mcp_approvals_profile_check": _catalog_contract(
            "harness_tenant_mcp_approvals",
            "CHECK (runner_profile_id = ANY (ARRAY['author', 'spine']))"),
        "harness_tenant_mcp_approvals_arguments_check": _catalog_contract(
            "harness_tenant_mcp_approvals", "CHECK",
            "jsonb_typeof(arguments) = 'object'"),
        "harness_tenant_mcp_approvals_digest_check": _catalog_contract(
            "harness_tenant_mcp_approvals",
            "CHECK (argument_digest ~ '^[a-f0-9]{64}$')"),
        "harness_tenant_mcp_approvals_state_check": _catalog_contract(
            "harness_tenant_mcp_approvals",
            "CHECK (execution_state = ANY (ARRAY['pending', 'approved', "
            "'executing', 'completed', 'uncertain']))"),
        "harness_tenant_mcp_approvals_claim_check": _catalog_contract(
            "harness_tenant_mcp_approvals", "CHECK",
            "execution_claim_id IS NULL OR execution_claim_id "
            "~ '^[A-Za-z0-9_-]{16,256}$'"),
        "harness_tenant_mcp_approvals_result_check": _catalog_contract(
            "harness_tenant_mcp_approvals", "CHECK",
            "result IS NULL OR",
            "jsonb_typeof(result) = 'object'", "content", "artifact_ids",
            "receipt_id",
            "result - 'content' - 'artifact_ids' - 'receipt_id' = '{}'",
            "jsonb_typeof(result -> 'artifact_ids') = 'array'",
            "jsonb_typeof(result -> 'receipt_id') = 'string'"),
        "harness_tenant_mcp_approvals_shape_check": _catalog_contract(
            "harness_tenant_mcp_approvals", "CHECK",
            "execution_state = 'pending' AND execution_claim_id IS NULL "
            "AND execution_started_at IS NULL AND execution_deadline_at IS NULL "
            "AND approved_at IS NULL AND result IS NULL AND completed_at IS NULL "
            "AND uncertain_at IS NULL",
            "execution_state = 'approved' AND execution_claim_id IS NULL "
            "AND approved_at IS NOT NULL AND execution_started_at IS NULL "
            "AND execution_deadline_at IS NULL AND result IS NULL "
            "AND completed_at IS NULL AND uncertain_at IS NULL",
            "execution_state = 'executing' AND execution_claim_id IS NOT NULL "
            "AND approved_at IS NOT NULL AND execution_started_at IS NOT NULL "
            "AND execution_deadline_at IS NOT NULL AND result IS NULL "
            "AND completed_at IS NULL AND uncertain_at IS NULL",
            "execution_state = 'completed' AND execution_claim_id IS NOT NULL "
            "AND approved_at IS NOT NULL AND execution_started_at IS NOT NULL "
            "AND execution_deadline_at IS NOT NULL AND result IS NOT NULL "
            "AND completed_at IS NOT NULL AND uncertain_at IS NULL",
            "execution_state = 'uncertain' AND execution_claim_id IS NOT NULL "
            "AND approved_at IS NOT NULL AND execution_started_at IS NOT NULL "
            "AND execution_deadline_at IS NOT NULL AND result IS NULL "
            "AND completed_at IS NULL AND uncertain_at IS NOT NULL"),
    },
    "customization": {
        "customization_stage_grants_pkey": _catalog_contract(
            "customization_stage_grants", "PRIMARY KEY (change_set_id)"),
        "customization_stage_grants_change_set_id_fkey": _catalog_contract(
            "customization_stage_grants", "FOREIGN KEY (change_set_id)",
            "REFERENCES customization_change_sets(change_set_id)"),
        "customization_stage_grants_dispatches_check": _catalog_contract(
            "customization_stage_grants", "CHECK", "dispatches >= 0", "dispatches <= 2"),
        "customization_stage_grants_check": _catalog_contract(
            "customization_stage_grants", "CHECK", "expires_ms > issued_ms"),
        "customization_stage_attempt_history_pkey": _catalog_contract(
            "customization_stage_attempt_history",
            "PRIMARY KEY (tenant_id, change_set_id, failed_version, attempt)"),
        "customization_stage_attempt_history_change_set_id_fkey": _catalog_contract(
            "customization_stage_attempt_history", "FOREIGN KEY (change_set_id)",
            "REFERENCES customization_change_sets(change_set_id)"),
        "customization_change_sets_pkey": _catalog_contract(
            "customization_change_sets", "PRIMARY KEY (change_set_id)"),
        "customization_change_sets_tenant_id_idempotency_key_key": _catalog_contract(
            "customization_change_sets", "UNIQUE (tenant_id, idempotency_key)"),
        "effective_catalogs_pkey": _catalog_contract(
            "effective_catalogs", "PRIMARY KEY (tenant_id)"),
        "effective_catalogs_change_set_id_fkey": _catalog_contract(
            "effective_catalogs", "FOREIGN KEY (change_set_id)",
            "REFERENCES customization_change_sets(change_set_id)"),
        "customization_audit_events_pkey": _catalog_contract(
            "customization_audit_events", "PRIMARY KEY (event_id)"),
        "customization_audit_events_change_set_id_fkey": _catalog_contract(
            "customization_audit_events", "FOREIGN KEY (change_set_id)",
            "REFERENCES customization_change_sets(change_set_id)"),
        "customization_audit_events_tenant_id_idempotency_key_key": _catalog_contract(
            "customization_audit_events", "UNIQUE (tenant_id, idempotency_key)"),
        "customization_confirmations_pkey": _catalog_contract(
            "customization_confirmations", "PRIMARY KEY (confirmation_id)"),
        # PostgreSQL deparses the migration's ``consumed IN (0,1)`` into this
        # canonical form (confirmed against a live PostgreSQL 16 catalog). Pin
        # the whole predicate, closing bracket included, so widening the allowed
        # set to ``ARRAY[0, 1, 2]`` fails the contract instead of matching a
        # prefix of it.
        "customization_confirmations_consumed_check": _catalog_contract(
            "customization_confirmations", "CHECK (consumed = ANY (ARRAY[0, 1]))"),
        "customization_publication_requests_pkey": _catalog_contract(
            "customization_publication_requests",
            "PRIMARY KEY (tenant_id, change_set_id)"),
        "customization_publication_requests_change_set_id_fkey": _catalog_contract(
            "customization_publication_requests", "FOREIGN KEY (change_set_id)",
            "REFERENCES customization_change_sets(change_set_id)"),
        "customization_publication_requests_confirmation_id_fkey": _catalog_contract(
            "customization_publication_requests", "FOREIGN KEY (confirmation_id)",
            "REFERENCES customization_confirmations(confirmation_id)"),
        "customization_deployment_snapshots_pkey": _catalog_contract(
            "customization_deployment_snapshots", "PRIMARY KEY (snapshot_id)"),
        "customization_deployment_snapshots_idempotency_key_key": _catalog_contract(
            "customization_deployment_snapshots", "UNIQUE (idempotency_key)"),
        "customization_deployment_audit_pkey": _catalog_contract(
            "customization_deployment_audit", "PRIMARY KEY (audit_id)"),
        "customization_deployment_audit_snapshot_id_fkey": _catalog_contract(
            "customization_deployment_audit", "FOREIGN KEY (snapshot_id)",
            "REFERENCES customization_deployment_snapshots(snapshot_id)"),
        "customization_deployment_audit_idempotency_key_key": _catalog_contract(
            "customization_deployment_audit", "UNIQUE (idempotency_key)"),
        "customization_removal_requests_pkey": _catalog_contract(
            "customization_removal_requests",
            "PRIMARY KEY (tenant_id, change_set_id)"),
        "customization_removal_requests_change_set_id_fkey": _catalog_contract(
            "customization_removal_requests", "FOREIGN KEY (change_set_id)",
            "REFERENCES customization_change_sets(change_set_id)"),
        "customization_removal_requests_predecessor_change_set_id_fkey": _catalog_contract(
            "customization_removal_requests",
            "FOREIGN KEY (predecessor_change_set_id)",
            "REFERENCES customization_change_sets(change_set_id)"),
    },
}

_AUTHORITY_REQUIRED_INDEXES = {
    "devices": {
        "device_commands_device_state_issued_idx": _catalog_contract("device_commands", "(device_id, state, issued_at)"),
        "device_audit_device_at_idx": _catalog_contract("device_audit", "(device_id, at DESC)"),
    },
    "lab": {
        "lab_git_pending_live_idx": _catalog_contract(
            "lab_git_pending", "CREATE UNIQUE INDEX", "(tenant_id, doc_id)", "WHERE", "state <> 'abandoned'"),
        "lab_git_transition_live_idx": _catalog_contract(
            "lab_git_transitions", "CREATE UNIQUE INDEX", "(tenant_id)", "WHERE", "state", "done", "reverted"),
    },
    "lab_runs": {
        "lab_activations_due_idx": _catalog_contract("lab_activations", "(state, next_due_at)"),
        "lab_runs_doc_created_idx": _catalog_contract(
            "lab_runs", "(tenant_id, doc_id, created_at DESC)"),
        "lab_run_events_created_idx": _catalog_contract("lab_run_events", "(created_at)"),
    },
    "annotations": {
        "annotation_batches_request_key_uq": _catalog_contract(
            "annotation_batches", "CREATE UNIQUE INDEX",
            "(tenant_id, request_key_digest)", "WHERE", "revision = 0"),
        "annotation_batches_one_pending_per_session_target": _catalog_contract(
            "annotation_batches", "CREATE UNIQUE INDEX",
            "(tenant_id, session_id, project_id, drawing_id)", "WHERE",
            "state = 'pending'", "superseded_at IS NULL"),
        "annotation_batches_pending_lease_idx": _catalog_contract(
            "annotation_batches", "(lease_expires_at)", "WHERE",
            "state = 'pending'", "superseded_at IS NULL"),
        "annotation_batches_target_created_idx": _catalog_contract(
            "annotation_batches",
            "(tenant_id, project_id, drawing_id, created_at DESC)"),
        "annotation_audit_target_at_idx": _catalog_contract(
            "annotation_audit",
            "(tenant_id, project_id, drawing_id, at DESC)"),
    },
    "jobs": {
        "async_jobs_project_idempotency_uq": _catalog_contract(
            "async_jobs", "CREATE UNIQUE INDEX", "(tenant_id, project_id, idempotency_key)",
            "WHERE", "project_id IS NOT NULL", "idempotency_key IS NOT NULL"),
        "async_jobs_reclaim_idx": _catalog_contract(
            "async_jobs", "(status, lease_expires_at, updated_at)",
            "WHERE", "status", "submitted", "running"),
    },
    "callback_replay": {
        "callback_consumed_nonces_expiry_idx": _catalog_contract(
            "callback_consumed_nonces", "(expires_at)"),
    },
    "sessions": {
        "idx_app_session_events_recent": _catalog_contract(
            "app_session_events", "(session_id, seq DESC)"),
        "idx_app_approvals_session": _catalog_contract(
            "app_approvals", "(session_id, created_at DESC)"),
        "idx_app_sessions_one_project": _catalog_contract(
            "app_sessions", "CREATE UNIQUE INDEX", "(org_id, project_id)",
            "WHERE", "project_id IS NOT NULL"),
        "idx_app_session_requests_one_executing": _catalog_contract(
            "app_session_requests", "CREATE UNIQUE INDEX", "(session_id)",
            "WHERE", "state = 'executing'"),
        "idx_app_session_requests_one_queued": _catalog_contract(
            "app_session_requests", "CREATE UNIQUE INDEX", "(session_id)",
            "WHERE", "state = 'queued'"),
        "idx_app_session_requests_recovery": _catalog_contract(
            "app_session_requests", "(state, lease_expires_at, created_at)"),
        "idx_app_session_requests_scope": _catalog_contract(
            "app_session_requests",
            "(tenant_id, drawing_id, session_id, created_at DESC)"),
        "idx_app_session_turn_variants_active": _catalog_contract(
            "app_session_turn_variants", "CREATE UNIQUE INDEX", "(session_id, turn_index)", "WHERE active"),
        "idx_app_session_requests_project_scope": _catalog_contract(
            "app_session_requests",
            "(org_id, project_id, session_id, created_at DESC)",
            "WHERE", "project_id IS NOT NULL"),
        # 0053: GET /api/sessions orders newest-first per tenant and pages on
        # (updated_at, session_id); one index per storage tenancy.
        "idx_app_sessions_tenant_recent": _catalog_contract(
            "app_sessions", "(tenant_id, updated_at DESC, session_id DESC)"),
        "idx_app_sessions_org_recent": _catalog_contract(
            "app_sessions", "(org_id, updated_at DESC, session_id DESC)",
            "WHERE", "org_id IS NOT NULL"),
    },
    "session_annex": {
        "idx_app_session_checkpoints_scope": _catalog_contract(
            "app_session_checkpoints",
            "(session_id, tenant_id, created_at, checkpoint_id)"),
    },
    "agent": {
        "idx_agent_approvals_pending": _catalog_contract(
            "agent_approvals", "(tenant_id, expires_at)", "WHERE",
            "granted = false", "denied = false"),
        "idx_agent_gate_audit_tenant_created": _catalog_contract(
            "agent_gate_audit_events", "(tenant_id, created_at)"),
        "idx_agent_gate_audit_session_created": _catalog_contract(
            "agent_gate_audit_events", "(session_id, created_at)"),
        "idx_agent_usage_tenant_ts": _catalog_contract(
            "agent_usage_turns", "(tenant_id, ts)"),
    },
    "broker": {
        "broker_usage_ledger_tenant_ts_idx": _catalog_contract(
            "broker_usage_ledger", "(tenant_id, ts)"),
        "broker_usage_ledger_ts_idx": _catalog_contract(
            "broker_usage_ledger", "(ts)"),
        "broker_run_admissions_tenant_state_idx": _catalog_contract(
            "broker_run_admissions", "(tenant_id, state)"),
        "broker_aps_slots_held_idx": _catalog_contract(
            "broker_aps_slots", "(state, lease_expires_at)"),
    },
    "guest_caps": {
        "idx_guest_upload_counters_updated": _catalog_contract(
            "guest_upload_counters", "(updated_at)"),
    },
    "author_quota": {
        "idx_author_quota_counters_updated": _catalog_contract(
            "author_quota_counters", "(updated_at)"),
        "idx_author_quota_attempts_counter": _catalog_contract(
            "author_quota_attempts", "(counter_key)"),
    },
    "drawing": {
        "drawing_store_versions_ready_idx": _catalog_contract(
            "drawing_store_versions", "(tenant_id, drawing_id, version)",
            "WHERE", "state = 'ready'"),
    },
    "upload": {
        "drawing_store_versions_ready_idx": _catalog_contract(
            "drawing_store_versions", "(tenant_id, drawing_id, version)",
            "WHERE", "state = 'ready'"),
        "drawing_upload_expiry_idx": _catalog_contract(
            "drawing_upload_attempts", "(retention_expires_at)", "WHERE",
            "status <> 'purged'", "retention_expires_at IS NOT NULL"),
    },
    "harness_sessions": {
        "harness_one_active_session": _catalog_contract(
            "harness_sessions", "CREATE UNIQUE INDEX", "(tenant_id, drawing_id)",
            "WHERE", "status <> 'archived'"),
        "harness_one_active_turn": _catalog_contract(
            "harness_turns", "CREATE UNIQUE INDEX", "(session_id)",
            "WHERE", "status = 'active'"),
        "idx_harness_events_turn": _catalog_contract(
            "harness_events", "(session_id, turn_id, seq)"),
        "idx_harness_confirmations_session": _catalog_contract(
            "harness_confirmations", "(session_id, status, expires_at)"),
        "idx_harness_usage_session": _catalog_contract(
            "harness_usage", "(session_id, ts)"),
        "idx_harness_tenant_repo_leases_expiry": _catalog_contract(
            "harness_tenant_repo_leases", "(expires_at)"),
        "idx_harness_tenant_mcp_approvals_expiry": _catalog_contract(
            "harness_tenant_mcp_approvals", "(expires_at)"),
    },
    "customization": {
        "customization_recovery_idx": _catalog_contract(
            "customization_change_sets", "(state, tenant_id)"),
        "customization_change_sets_plan_idx": _catalog_contract(
            "customization_change_sets", "UNIQUE INDEX", "(tenant_id, plan_confirmation_id)",
            "WHERE", "plan_confirmation_id IS NOT NULL"),
        "customization_confirmation_lookup_idx": _catalog_contract(
            "customization_confirmations",
            "(tenant_id, change_set_id, consumed, created_at DESC)"),
    },
}

# 0014_broker.sql writes ``BEFORE UPDATE OR DELETE``, but pg_get_triggerdef
# emits the events in catalog bit order, so the deparsed text is always
# ``BEFORE DELETE OR UPDATE`` (confirmed against a live PostgreSQL 16 catalog).
# Contracts compare against the deparse, never the migration source.
_AUTHORITY_REQUIRED_TRIGGERS = {
    "lab": {
        "lab_git_commits_immutable": _catalog_contract(
            "lab_git_commits", "BEFORE DELETE OR UPDATE", "FOR EACH ROW",
            "EXECUTE FUNCTION leaf_reject_git_commit_mutation()"),
        "lab_git_generations_retained": _catalog_contract(
            "lab_git_generations", "BEFORE DELETE", "FOR EACH ROW",
            "EXECUTE FUNCTION leaf_retain_git_generation()"),
        "lab_git_tenants_exit_guard": _catalog_contract(
            "lab_git_tenants", "BEFORE DELETE OR UPDATE", "FOR EACH ROW",
            "EXECUTE FUNCTION leaf_lab_git_guard_exit()"),
        **{
        name + "_immutable": _catalog_contract(
            name, "BEFORE DELETE OR UPDATE", "FOR EACH ROW",
            "EXECUTE FUNCTION leaf_reject_lab_mutation()")
        for name in ("lab_blobs", "lab_revisions", "lab_publish_receipts")
        },
    },
    "broker": {
        "broker_terminal_intent_write_once": _catalog_contract(
            "broker_run_admissions", "BEFORE INSERT OR DELETE OR UPDATE", "FOR EACH ROW",
            "EXECUTE FUNCTION leaf_guard_broker_terminal_intent()"),
        "broker_usage_ledger_immutable": _catalog_contract(
            "broker_usage_ledger", "BEFORE DELETE OR UPDATE", "FOR EACH ROW",
            "EXECUTE FUNCTION leaf_reject_broker_ledger_mutation()"),
        "broker_admission_resolution_audit_immutable": _catalog_contract(
            "broker_admission_resolution_audit", "BEFORE DELETE OR UPDATE",
            "FOR EACH ROW",
            "EXECUTE FUNCTION leaf_reject_broker_ledger_mutation()"),
    },
    "author_quota": {
        "author_quota_attempts_immutable": _catalog_contract(
            "author_quota_attempts", "BEFORE DELETE OR UPDATE", "FOR EACH ROW",
            "EXECUTE FUNCTION leaf_reject_ledger_mutation()"),
    },
}

_TRIGGER_ENABLED_MODES = frozenset({"O", "A"})

_AUTHORITY_SELECTORS = {
    "LEAF_DEVICE_STORE": {"postgres": "devices", "postgres_required": "devices"},
    "LEAF_LAB_RUN_STORE": {"postgres": "lab_runs", "postgres_required": "lab_runs"},
    "LEAF_LAB_STORE": {"postgres": "lab"},
    "LEAF_JOBS_STORE": {"postgres": "jobs"},
    "LEAF_CALLBACK_REPLAY_STORE": {"postgres": "callback_replay"},
    "LEAF_SESSIONS_STORE": {
        "dual_write": "sessions",
        "dual_write_shadow": "sessions",
        "shadow": "sessions",
        "postgres": "sessions",
    },
    # Every mode that touches PostgreSQL requires the schema, mirroring the
    # sessions selector above. `legacy` is absent from both, so the annex tables
    # are not required of a deployment that has not started this cutover.
    "LEAF_SESSION_ANNEX_STORE": {
        "dual_write": "session_annex",
        "dual_write_shadow": "session_annex",
        "shadow": "session_annex",
        "postgres": "session_annex",
    },
    "LEAF_AGENT_STORE": {"postgres": "agent"},
    "LEAF_BROKER_STORE": {"postgres": "broker"},
    "LEAF_GUEST_CAP_STORE": {"postgres": "guest_caps"},
    "LEAF_AUTHOR_QUOTA_STORE": {"postgres": "author_quota"},
    "LEAF_DRAWING_STORE": {"postgres": "drawing"},
    "LEAF_UPLOAD_STORE": {"postgres": "upload"},
    "LEAF_HARNESS_SESSION_STORE": {"postgres": "harness_sessions"},
    "LEAF_CUSTOMIZATION_STORE": {"postgres": "customization"},
}
_RECONCILIATION_TABLES = (
    "orgs", "projects", "drawing_artifacts", "drawing_versions", "jobs",
    "built_tools", "history_operations", "solve_records", "outbox_entries",
)


def required_columns_for_selected_authorities(
    environ: Optional[Mapping[str, str]] = None,
) -> Dict[str, set[str]]:
    """Return the base schema plus tables used by selected PostgreSQL stores."""
    source = os.environ if environ is None else environ
    required = {table: set(columns) for table, columns in _REQUIRED_COLUMNS.items()}
    for selector, values in _AUTHORITY_SELECTORS.items():
        authority = values.get(str(source.get(selector, "")).strip().lower())
        if authority is None:
            continue
        for table, columns in _AUTHORITY_REQUIRED_COLUMNS[authority].items():
            required.setdefault(table, set()).update(columns)
    return required


def required_catalog_for_selected_authorities(
    environ: Optional[Mapping[str, str]] = None,
) -> Dict[str, Dict[str, Dict[str, Any]]]:
    """Return runtime-critical constraints, indexes, and triggers by selector."""
    source = os.environ if environ is None else environ
    catalog: Dict[str, Dict[str, Dict[str, Any]]] = {
        "constraints": {
            **_REQUIRED_CONSTRAINTS,
            **_AUTHORITY_REQUIRED_CONSTRAINTS["annotations"],
        },
        "indexes": {
            **_REQUIRED_INDEXES,
            **_AUTHORITY_REQUIRED_INDEXES["annotations"],
        },
        "triggers": dict(_REQUIRED_TRIGGERS),
    }
    contracts = {
        "constraints": _AUTHORITY_REQUIRED_CONSTRAINTS,
        "indexes": _AUTHORITY_REQUIRED_INDEXES,
        "triggers": _AUTHORITY_REQUIRED_TRIGGERS,
    }
    for selector, values in _AUTHORITY_SELECTORS.items():
        authority = values.get(str(source.get(selector, "")).strip().lower())
        if authority is None:
            continue
        for kind, authority_contracts in contracts.items():
            catalog[kind].update(authority_contracts.get(authority, {}))
    return catalog


def _load_env_local() -> None:
    """Populate os.environ from platform/.env.local for any keys not already set."""
    if not _ENV_LOCAL.exists():
        return
    for raw in _ENV_LOCAL.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        key, val = key.strip(), val.strip().strip('"').strip("'")
        os.environ.setdefault(key, val)


def get_database_url() -> str:
    if not os.environ.get("DATABASE_URL"):
        _load_env_local()
    url = os.environ.get("DATABASE_URL")
    if not url:
        raise RuntimeError(
            "DATABASE_URL is not set. Provide a Postgres/Neon connection string via the "
            "environment or platform/.env.local."
        )
    return url


def validate_database_url(url: str) -> None:
    """Reject malformed or non-PostgreSQL URLs without exposing credentials."""
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError as exc:
        raise RuntimeError("DATABASE_URL is not a valid PostgreSQL URL") from exc
    if parsed.scheme not in {"postgres", "postgresql"}:
        raise RuntimeError("DATABASE_URL must use the postgres or postgresql scheme")
    if not parsed.hostname or not parsed.path.strip("/"):
        raise RuntimeError("DATABASE_URL must include a host and database name")
    if port is not None and not (1 <= port <= 65535):
        raise RuntimeError("DATABASE_URL contains an invalid port")


def _configure(conn: psycopg.Connection) -> None:
    # Disable client-side prepared statements: safe across pgbouncer transaction pooling.
    conn.prepare_threshold = None


def pool_max_size_from_env(environ: Optional[Mapping[str, str]] = None) -> int:
    """Return a bounded size, fail closed to the default, and never log values."""
    if environ is None:
        environ = os.environ
    raw = environ.get(POOL_MAX_SIZE_ENV)
    if raw is None or not raw.strip():
        return POOL_MAX_SIZE_DEFAULT
    text = raw.strip()
    try:
        size = int(text, 10)
    except ValueError:
        pass
    else:
        if POOL_MAX_SIZE_MIN <= size <= POOL_MAX_SIZE_MAX:
            return size
    _LOGGER.warning(
        "%s must be an integer from %d to %d; using default %d",
        POOL_MAX_SIZE_ENV, POOL_MAX_SIZE_MIN, POOL_MAX_SIZE_MAX,
        POOL_MAX_SIZE_DEFAULT,
    )
    return POOL_MAX_SIZE_DEFAULT


def get_pool() -> ConnectionPool:
    global _pool
    if _pool is None:
        with _pool_lock:
            if _pool is None:
                database_url = get_database_url()
                validate_database_url(database_url)
                _pool = ConnectionPool(
                    conninfo=database_url,
                    # Keep no floor connection. Staging can then release every
                    # direct Aurora connection before its auto-pause window.
                    min_size=0,
                    max_size=pool_max_size_from_env(),
                    max_idle=600,
                    configure=_configure,
                    check=ConnectionPool.check_connection,
                    kwargs={"row_factory": dict_row},
                    open=True,
                )
    return _pool


def reset_pool() -> None:
    """Close the shared pool (used by tests / integration teardown)."""
    global _pool
    if _pool is not None:
        _pool.close()
        _pool = None


_store_connection: ContextVar[Optional[psycopg.Connection]] = ContextVar(
    "store_connection", default=None,
)


@contextmanager
def use_store_connection(conn: psycopg.Connection) -> Iterator[None]:
    """Let synchronous store calls using connection() join the caller's transaction."""
    token = _store_connection.set(conn)
    try:
        yield
    finally:
        _store_connection.reset(token)


@contextmanager
def connection() -> Iterator[psycopg.Connection]:
    """A pooled connection. Commits on clean exit, rolls back on exception."""
    shared = _store_connection.get()
    if shared is not None:
        yield shared
        return
    with get_pool().connection() as conn:
        yield conn


@contextmanager
def cursor() -> Iterator[psycopg.Cursor]:
    """A dict-row cursor on a pooled connection (commit/rollback handled by the pool)."""
    with get_pool().connection() as conn:
        with conn.cursor() as cur:
            yield cur


def _transaction_statement(
    isolation: str, *, read_only: bool, deferrable: bool,
) -> str:
    """Build a SET TRANSACTION statement from a closed set of safe options."""
    normalized = " ".join(isolation.lower().split())
    try:
        level = _TRANSACTION_ISOLATION[normalized]
    except KeyError as exc:
        supported = ", ".join(sorted(_TRANSACTION_ISOLATION))
        raise ValueError(f"unsupported transaction isolation; use one of: {supported}") from exc
    if deferrable and (not read_only or normalized != "serializable"):
        raise ValueError("deferrable transactions must be serializable and read-only")
    access = "READ ONLY" if read_only else "READ WRITE"
    suffix = " DEFERRABLE" if deferrable else ""
    return f"SET TRANSACTION ISOLATION LEVEL {level} {access}{suffix}"


@contextmanager
def transaction(
    *, isolation: str = "read committed", read_only: bool = False,
    deferrable: bool = False,
) -> Iterator[psycopg.Connection]:
    """Yield one explicit database transaction from the shared pool.

    The transaction-level settings do not leak to the next pool borrower.
    Clean exit commits and an exception rolls back. Callers that need retry
    semantics should use :func:`run_transaction`.
    """
    statement = _transaction_statement(
        isolation, read_only=read_only, deferrable=deferrable,
    )
    with get_pool().connection() as conn:
        with conn.transaction():
            conn.execute(statement)
            yield conn


def run_transaction(
    operation: Callable[[psycopg.Connection], _T], *,
    isolation: str = "read committed", read_only: bool = False,
    deferrable: bool = False, max_attempts: int = 3,
    retry_delay_seconds: float = 0.01,
) -> _T:
    """Run ``operation`` and retry only serialization/deadlock failures.

    Each retry receives a new transaction. Therefore ``operation`` must keep
    external side effects outside this callback or make them idempotent.
    Other database and application errors are surfaced immediately.
    """
    if max_attempts < 1:
        raise ValueError("max_attempts must be at least 1")
    if retry_delay_seconds < 0:
        raise ValueError("retry_delay_seconds must not be negative")

    for attempt in range(max_attempts):
        try:
            with transaction(
                isolation=isolation, read_only=read_only, deferrable=deferrable,
            ) as conn:
                return operation(conn)
        except (SerializationFailure, DeadlockDetected):
            if attempt + 1 >= max_attempts:
                raise
            if retry_delay_seconds:
                time.sleep(min(retry_delay_seconds * (2 ** attempt), 0.25))
    raise AssertionError("transaction retry loop exhausted without returning or raising")


def _split_sql_statements(sql: str) -> List[str]:
    """Split migration DDL without breaking quoted or dollar-quoted bodies.

    Migrations are intentionally plain SQL, but immutable-ledger triggers use
    PostgreSQL ``$$`` function bodies.  A naïve ``split(';')`` would execute a
    function one fragment at a time.  This small lexer is sufficient for SQL
    migrations: it recognizes line comments, single-quoted strings, and tagged
    dollar quotes while preserving every byte sent to PostgreSQL.
    """
    statements, current = [], []
    i, quote, dollar = 0, False, None
    while i < len(sql):
        if not quote and dollar is None and sql.startswith("--", i):
            end = sql.find("\n", i)
            if end == -1:
                break
            i = end
            continue
        if dollar is not None:
            if sql.startswith(dollar, i):
                current.append(dollar)
                i += len(dollar)
                dollar = None
            else:
                current.append(sql[i])
                i += 1
            continue
        char = sql[i]
        if quote:
            current.append(char)
            if char == "'":
                if i + 1 < len(sql) and sql[i + 1] == "'":
                    current.append("'")
                    i += 2
                    continue
                quote = False
            i += 1
            continue
        if char == "'":
            quote = True
            current.append(char)
            i += 1
            continue
        if char == "$":
            end = sql.find("$", i + 1)
            if end != -1:
                candidate = sql[i:end + 1]
                if candidate[1:-1].replace("_", "a").isalnum() or candidate == "$$":
                    dollar = candidate
                    current.append(candidate)
                    i = end + 1
                    continue
        if char == ";":
            statement = "".join(current).strip()
            if statement:
                statements.append(statement)
            current = []
        else:
            current.append(char)
        i += 1
    statement = "".join(current).strip()
    if statement:
        statements.append(statement)
    return statements


def _migration_record(path: Path) -> Dict[str, str]:
    return {"name": path.name, "sha256": sha256(path.read_bytes()).hexdigest()}


def _ensure_migration_ledger(conn: psycopg.Connection) -> None:
    conn.execute(
        f"CREATE TABLE IF NOT EXISTS {_MIGRATION_LEDGER_TABLE} ("
        "name TEXT PRIMARY KEY, "
        "sha256 TEXT NOT NULL CHECK (sha256 ~ '^[0-9a-f]{64}$'), "
        "applied_at TIMESTAMPTZ NOT NULL DEFAULT NOW())"
    )


def _apply_one(path: Path, *, track: bool) -> None:
    path = Path(path)
    sql = path.read_text(encoding="utf-8")
    record = _migration_record(path)
    with get_pool().connection() as conn:
        if track:
            _ensure_migration_ledger(conn)
            conn.execute("SELECT pg_advisory_xact_lock(743862775351786737)")
            row = conn.execute(
                f"SELECT sha256 FROM {_MIGRATION_LEDGER_TABLE} WHERE name = %(name)s",
                {"name": record["name"]},
            ).fetchone()
            if row is not None:
                if row["sha256"] != record["sha256"]:
                    raise RuntimeError(
                        f"platform migration hash drift: {record['name']}")
                return
        for stmt in _split_sql_statements(sql):
            conn.execute(stmt)
        if track:
            conn.execute(
                f"INSERT INTO {_MIGRATION_LEDGER_TABLE} (name, sha256) "
                "VALUES (%(name)s, %(sha256)s)",
                record,
            )


#: The files the loader treats as shipped migrations. Single source of truth:
#: anything that reasons about the migration set -- including the static guards
#: under ``platform/tests`` -- must glob with THIS pattern, or it sees a
#: different set of files than the loader applies. A narrower ``00*.sql`` stops
#: matching at 0100 while the loader keeps going.
MIGRATION_GLOB = "[0-9][0-9][0-9][0-9]_*.sql"


def apply_migration(sql_path: Optional[Path] = None) -> None:
    """Apply migrations. With no arg, apply EVERY ``NNNN_*.sql`` in ``migrations/``
    in sorted (numeric-prefix) order — so a fresh deploy gets 0001 (tables) AND
    0002 (deletion/purge columns) and any future migration, not just 0001. All
    migrations are idempotent (CREATE TABLE / ADD COLUMN IF NOT EXISTS). Shipped
    migrations are recorded with their source hash and skipped after a matching
    application. Hash drift fails before any changed SQL runs. Pass ``sql_path``
    to apply a single file (back-compat); external SQL remains untracked."""
    mig_dir = _PKG_DIR / "migrations"
    if sql_path is not None:
        path = Path(sql_path)
        track = path.resolve().parent == mig_dir.resolve() and path.match(
            MIGRATION_GLOB)
        _apply_one(path, track=track)
        return
    for path in sorted(mig_dir.glob(MIGRATION_GLOB)):
        _apply_one(path, track=True)


def migration_manifest() -> List[Dict[str, str]]:
    """Return a credential-free, deterministic manifest of shipped migrations."""
    mig_dir = _PKG_DIR / "migrations"
    return [
        _migration_record(path)
        for path in sorted(mig_dir.glob(MIGRATION_GLOB))
    ]


def _migration_proof(applied_rows: List[Mapping[str, str]]) -> Dict[str, Any]:
    """Compare database ledger rows with the exact migrations in this image."""
    expected = {item["name"]: item["sha256"] for item in migration_manifest()}
    applied = {row["name"]: row["sha256"] for row in applied_rows}
    missing = sorted(set(expected) - set(applied))
    drift = sorted(
        name for name, digest in expected.items()
        if name in applied and applied[name] != digest
    )
    return {
        "applied_migration_count": len(set(expected) & set(applied)),
        "missing_migrations": missing,
        "migration_hash_drift": drift,
    }


_SIMPLE_INDEX_TERM = (
    r"[a-z_][a-z0-9_]*"
    r"(?:\s+(?:asc|desc))?"
    r"(?:\s+nulls\s+(?:first|last))?"
)


def _catalog_column_list(value: Any) -> Optional[tuple[str, ...]]:
    """Return a simple catalog column list without discarding its arity."""
    text = str(value or "").replace('"', "").strip().lower()
    if not (text.startswith("(") and text.endswith(")")):
        return None
    inner = text[1:-1].strip()
    if not re.fullmatch(
        rf"{_SIMPLE_INDEX_TERM}(?:\s*,\s*{_SIMPLE_INDEX_TERM})*",
        inner,
    ):
        return None
    return tuple(re.sub(r"\s+", " ", item.strip()) for item in inner.split(","))


def _normalize_catalog_definition(value: Any) -> str:
    """Normalize pg_get_*def output without weakening semantic comparison."""
    normalized = str(value or "").replace('"', "").lower()
    # PostgreSQL may add redundant grouping parentheses and type casts around
    # literals when it deparses pg_node_tree. Contracts compare stable tokens,
    # so remove only whitespace and grouping punctuation from both sides.
    # Keep schema qualifiers. Stripping them would let a foreign key that
    # references another schema satisfy an unqualified authority contract.
    normalized = re.sub(
        r"::\s*[a-z_][a-z0-9_.]*(?:\[\])?"
        r"(?:\s+(?:precision|varying|with(?:out)?\s+time\s+zone))?",
        "",
        normalized,
    )
    # Do not turn arbitrary grouping parentheses such as ``(org_id)::text``
    # into index-column markers.  Exact simple column-list arity is enforced
    # separately in _catalog_fragment_matches before general normalization.
    normalized = re.sub(r"\s+", "", normalized)
    normalized = normalized.replace("(", "").replace(")", "")
    return normalized


def _catalog_fragment_matches(fragment: Any, definition: Any) -> bool:
    """Match semantic fragments while keeping simple column lists exact."""
    required_columns = _catalog_column_list(fragment)
    if required_columns is not None:
        found_columns = {
            columns
            for inner in re.findall(r"\(([^()]*)\)", str(definition or ""))
            if (columns := _catalog_column_list(f"({inner})")) is not None
        }
        return required_columns in found_columns
    return _normalize_catalog_definition(fragment) in _normalize_catalog_definition(
        definition,
    )


def _catalog_contract_errors(
    required_catalog: Mapping[str, Mapping[str, Mapping[str, Any]]],
    found_catalog: Mapping[str, List[Mapping[str, Any]]],
) -> Dict[str, List[str]]:
    """Return missing or malformed selected catalog objects by object kind."""
    errors: Dict[str, List[str]] = {}
    for kind, contracts in required_catalog.items():
        rows_by_name: Dict[str, List[Mapping[str, Any]]] = {}
        name_field = {
            "constraints": "conname",
            "indexes": "indexname",
            "triggers": "tgname",
        }[kind]
        for row in found_catalog.get(kind, []):
            rows_by_name.setdefault(str(row[name_field]), []).append(row)

        invalid: List[str] = []
        for name, contract in contracts.items():
            candidates = rows_by_name.get(name, [])
            matching_relation = [
                row for row in candidates
                if str(row.get("relation_name")) == contract["relation"]
            ]
            if not matching_relation:
                invalid.append(f"{name}:missing-or-wrong-relation")
                continue

            row = matching_relation[0]
            if kind == "constraints" and not bool(row.get("validated")):
                invalid.append(f"{name}:not-validated")
                continue
            if kind == "indexes" and (
                not bool(row.get("valid")) or not bool(row.get("ready"))
            ):
                invalid.append(f"{name}:not-valid-ready")
                continue
            if (
                kind == "triggers"
                and str(row.get("enabled")) not in _TRIGGER_ENABLED_MODES
            ):
                invalid.append(f"{name}:disabled")
                continue

            if any(
                not _catalog_fragment_matches(fragment, row.get("definition"))
                for fragment in contract["definition_fragments"]
            ):
                invalid.append(f"{name}:definition-mismatch")
        errors[f"invalid_{kind}"] = sorted(invalid)
    return errors


def schema_status() -> Dict[str, Any]:
    """Read-only readiness result for the API and canonical worker schema."""
    required = required_columns_for_selected_authorities()
    required_catalog = required_catalog_for_selected_authorities()
    required[_MIGRATION_LEDGER_TABLE] = set(_MIGRATION_LEDGER_COLUMNS)
    with get_pool().connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT table_name, column_name FROM information_schema.columns "
                "WHERE table_schema = current_schema() AND table_name = ANY(%(tables)s)",
                {"tables": list(required)},
            )
            found: Dict[str, set[str]] = {}
            for row in cur.fetchall():
                found.setdefault(row["table_name"], set()).add(row["column_name"])
            missing = {
                table: sorted(columns - found.get(table, set()))
                for table, columns in required.items()
                if columns - found.get(table, set())
            }
            cur.execute(
                "SELECT c.conname, r.relname AS relation_name, "
                "c.convalidated AS validated, "
                "pg_get_constraintdef(c.oid, true) AS definition "
                "FROM pg_constraint AS c "
                "JOIN pg_class AS r ON r.oid = c.conrelid "
                "WHERE c.connamespace = current_schema()::regnamespace "
                "AND c.conname = ANY(%(constraints)s)",
                {"constraints": list(required_catalog["constraints"])},
            )
            constraint_rows = cur.fetchall()
            cur.execute(
                "SELECT idx.relname AS indexname, tbl.relname AS relation_name, "
                "i.indisvalid AS valid, i.indisready AS ready, "
                "pg_get_indexdef(i.indexrelid, 0, true) AS definition "
                "FROM pg_index AS i "
                "JOIN pg_class AS idx ON idx.oid = i.indexrelid "
                "JOIN pg_class AS tbl ON tbl.oid = i.indrelid "
                "JOIN pg_namespace AS ns ON ns.oid = idx.relnamespace "
                "WHERE ns.nspname = current_schema() "
                "AND idx.relname = ANY(%(indexes)s)",
                {"indexes": list(required_catalog["indexes"])},
            )
            index_rows = cur.fetchall()
            cur.execute(
                "SELECT t.tgname, r.relname AS relation_name, "
                "t.tgenabled AS enabled, pg_get_triggerdef(t.oid, true) AS definition "
                "FROM pg_trigger AS t "
                "JOIN pg_class AS r ON r.oid = t.tgrelid "
                "JOIN pg_namespace AS ns ON ns.oid = r.relnamespace "
                "WHERE ns.nspname = current_schema() AND NOT t.tgisinternal "
                "AND t.tgname = ANY(%(triggers)s)",
                {"triggers": list(required_catalog["triggers"])},
            )
            trigger_rows = cur.fetchall()
            catalog_errors = _catalog_contract_errors(
                required_catalog,
                {
                    "constraints": constraint_rows,
                    "indexes": index_rows,
                    "triggers": trigger_rows,
                },
            )
            applied_rows = []
            if not (_MIGRATION_LEDGER_COLUMNS - found.get(_MIGRATION_LEDGER_TABLE, set())):
                cur.execute(
                    f"SELECT name, sha256 FROM {_MIGRATION_LEDGER_TABLE} ORDER BY name")
                applied_rows = cur.fetchall()
            migration_proof = _migration_proof(applied_rows)
            cur.execute("SELECT current_database() AS database, current_schema() AS schema")
            identity = cur.fetchone()
    ok = not missing and not any(catalog_errors.values()) \
        and not migration_proof["missing_migrations"] \
        and not migration_proof["migration_hash_drift"]
    return {
        "ok": ok,
        "database": identity["database"],
        "schema": identity["schema"],
        "migration_count": len(migration_manifest()),
        "missing": missing,
        **catalog_errors,
        **migration_proof,
    }


def assert_schema_current() -> Dict[str, Any]:
    """Fail closed when a database is reachable but not ready for this image."""
    status = schema_status()
    if not status["ok"]:
        details = [
            f"{table}({','.join(columns)})"
            for table, columns in status["missing"].items()
        ]
        if status["missing_migrations"]:
            details.append(
                "missing migrations: " + ",".join(status["missing_migrations"]))
        if status["migration_hash_drift"]:
            details.append(
                "migration hash drift: " + ",".join(status["migration_hash_drift"]))
        for field, label in (
            ("invalid_constraints", "invalid constraints"),
            ("invalid_indexes", "invalid indexes"),
            ("invalid_triggers", "invalid triggers"),
        ):
            if status.get(field):
                details.append(label + ": " + ",".join(status[field]))
        raise RuntimeError(
            "platform PostgreSQL schema is incomplete: " + "; ".join(details))
    return status


def reconciliation_snapshot() -> Dict[str, Any]:
    """Return counts for shadow/backfill comparison without returning tenant data."""
    status = assert_schema_current()
    with get_pool().connection() as conn:
        with conn.cursor() as cur:
            counts: Dict[str, int] = {}
            for table in _RECONCILIATION_TABLES:
                cur.execute(f"SELECT COUNT(*) AS count FROM {table}")
                counts[table] = int(cur.fetchone()["count"])
            cur.execute(
                "SELECT authority_mode, COUNT(*) AS count FROM tenant_authority_modes "
                "GROUP BY authority_mode ORDER BY authority_mode")
            tenant_modes = {
                row["authority_mode"]: int(row["count"]) for row in cur.fetchall()}
            cur.execute(
                "SELECT authority_mode, COUNT(*) AS count FROM project_authority_modes "
                "GROUP BY authority_mode ORDER BY authority_mode")
            project_modes = {
                row["authority_mode"]: int(row["count"]) for row in cur.fetchall()}
            # `project` stays the RAW table census the backfill comparison
            # expects. `project_live` counts the same rows through migration
            # 0050's guard, so `project - project_live` is the orphan
            # population: authority rows whose project was soft-deleted. That
            # number was 20+ on staging and invisible until someone joined the
            # tables by hand; here it is a monitored quantity.
            cur.execute(
                "SELECT authority_mode, COUNT(*) AS count "
                "FROM live_project_authority_modes "
                "GROUP BY authority_mode ORDER BY authority_mode")
            live_project_modes = {
                row["authority_mode"]: int(row["count"]) for row in cur.fetchall()}
    return {
        "schema": status,
        "record_counts": counts,
        "authority_modes": {"tenant": tenant_modes, "project": project_modes,
                            "project_live": live_project_modes},
    }

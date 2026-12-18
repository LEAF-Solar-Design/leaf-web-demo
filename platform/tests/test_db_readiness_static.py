"""Dependency-light proofs for the PostgreSQL production configuration seam."""
import importlib.util
import inspect
import json
import re
from pathlib import Path

import pytest


_DB_PATH = Path(__file__).resolve().parents[1] / "db.py"
_AUTHORITY_INVENTORY_PATH = _DB_PATH.with_name("authority-inventory.json")
_SPEC = importlib.util.spec_from_file_location("leaf_platform_db_readiness", _DB_PATH)
db = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(db)

# The path a failure message below names, so a reviewer staring at a red CI
# job can jump straight to the pin instead of spelunking the traceback for a
# path relative to some other cwd (the platform suite runs from REPO_PARENT).
_THIS_FILE = "platform/tests/test_db_readiness_static.py"


def test_session_soft_delete_readiness():
    sql = (db._PKG_DIR / "migrations" / "0157_session_soft_delete.sql").read_text(encoding="utf-8")
    columns = {"deleted_at": "TIMESTAMPTZ", "deleted_tenant_id": "TEXT",
               "deleted_org_id": "UUID", "deleted_project_id": "UUID"}
    for column, kind in columns.items():
        assert f"ADD COLUMN IF NOT EXISTS {column} {kind}" in sql
        assert column in db._AUTHORITY_REQUIRED_COLUMNS["sessions"]["app_sessions"]
    # Expand-only: the identity keys the previous image relies on stay intact;
    # a deleted row leaves them instead of the keys being narrowed.
    assert "DROP INDEX" not in sql.upper() and "DROP CONSTRAINT" not in sql.upper()
    assert "ALTER TABLE app_session_turn_variants ALTER COLUMN project_id DROP NOT NULL;" in sql
    check = db._AUTHORITY_REQUIRED_CONSTRAINTS["sessions"]["app_sessions_deleted_shape_check"]
    assert check["relation"] == "app_sessions"
    assert all(db._catalog_fragment_matches(fragment, sql) for fragment in check["definition_fragments"])
    indexes = db._AUTHORITY_REQUIRED_INDEXES["sessions"]
    assert "idx_app_sessions_one_project" in indexes


def test_view_records_readiness():
    sql = (db._PKG_DIR / "migrations" / "0156_view_records.sql").read_text(encoding="utf-8")
    assert "ALTER TABLE" not in sql.upper()
    assert db.required_columns_for_selected_authorities({})["view_records"] == {
        "token_hash", "org_id", "user_id", "project_id", "drawing_id",
        "version_id", "view_json", "created_at", "expires_at", "redeemed_at",
    }
    constraints = db.required_catalog_for_selected_authorities({})["constraints"]
    assert constraints["view_records_pkey"]["relation"] == "view_records"
    assert constraints["view_records_project"]["relation"] == "view_records"
    assert "token_hash TEXT PRIMARY KEY" in sql
    assert "REFERENCES projects(org_id, project_id) ON DELETE CASCADE" in sql
    assert "now() + interval '10 minutes'" in sql


def test_studio_disclaimer_receipt_readiness():
    sql = (db._PKG_DIR / "migrations" / "0155_studio_disclaimer_receipts.sql").read_text(
        encoding="utf-8")
    table = "studio_terms_acceptances"
    for column in ("disclaimer_version", "signed_name", "signed_at"):
        assert column in db.required_columns_for_selected_authorities({})[table]
        assert f"ADD COLUMN IF NOT EXISTS {column} " in sql
    index = db.required_catalog_for_selected_authorities({})["indexes"]["studio_disclaimer_receipt_idx"]
    assert index["relation"] == table
    assert all(db._catalog_fragment_matches(fragment, sql) for fragment in index["definition_fragments"])
    assert "WHERE disclaimer_version IS NOT NULL" in sql


def test_session_turn_variants_readiness():
    sql = (db._PKG_DIR / "migrations" / "0154_session_turn_variants.sql").read_text(encoding="utf-8")
    assert "ALTER TABLE" not in sql.upper()
    assert "REFERENCES app_sessions(session_id, org_id, project_id) ON DELETE CASCADE" in sql
    assert "ON app_session_turn_variants(session_id, turn_index) WHERE active" in sql
    table = "app_session_turn_variants"
    assert db._AUTHORITY_REQUIRED_COLUMNS["sessions"][table] == {
        "session_id", "tenant_id", "org_id", "project_id", "group_id",
        "turn_index", "variant_index", "branch_json", "active", "created_at",
    }
    for suffix in ("pkey", "scope", "tenant", "position"):
        assert db._AUTHORITY_REQUIRED_CONSTRAINTS["sessions"][table + "_" + suffix]["relation"] == table
    assert db._AUTHORITY_REQUIRED_INDEXES["sessions"]["idx_app_session_turn_variants_active"]["relation"] == table


def test_studio_data_export_readiness():
    sql = (db._PKG_DIR / "migrations" / "0153_studio_data_export.sql").read_text(encoding="utf-8")
    assert db.required_columns_for_selected_authorities({})["studio_data_exports"] == {
        "export_id", "org_id", "user_id", "binding_id", "idempotency_key",
        "state", "lease_token", "lease_until", "created_at",
    }
    catalog = db.required_catalog_for_selected_authorities({})
    for suffix in ("pkey", "org_id_fkey", "binding", "replay", "state", "lease"):
        assert catalog["constraints"]["studio_data_exports_" + suffix]["relation"] == "studio_data_exports"
    assert "UNIQUE (org_id, user_id, idempotency_key)" in sql
    assert "ON studio_data_exports(org_id, user_id) WHERE state IN ('queued','running')" in sql
    assert catalog["indexes"]["studio_data_exports_active"]["relation"] == "studio_data_exports"


def test_acceptance_schema_readiness_contract(monkeypatch):
    from contextlib import nullcontext

    columns = db.required_columns_for_selected_authorities({})
    catalog = db.required_catalog_for_selected_authorities({})
    assert columns["studio_account_deletions"] == {
        "org_id", "user_id", "key_digest", "input_digest", "purge_org",
        "status", "created_at", "purge_after",
    }
    assert catalog["constraints"]["studio_account_deletions_pkey"] == db._catalog_contract(
        "studio_account_deletions", "PRIMARY KEY (org_id, user_id, key_digest)")
    assert catalog["indexes"]["studio_account_deletions_pending"] == db._catalog_contract(
        "studio_account_deletions", "CREATE UNIQUE INDEX", "(org_id, user_id)",
        "WHERE", "'scheduled'", "'purging'")
    assert catalog["triggers"]["studio_guard_purging_membership"] == db._catalog_contract(
        "identity_bindings", "BEFORE INSERT OR UPDATE OF", "FOR EACH ROW",
        "EXECUTE FUNCTION studio_guard_purging_membership()")
    assert "account_class" in columns["orgs"]
    assert "org_id" in columns["unit_economics_observations"]
    assert columns["org_invitations"] == {
        "id", "org_id", "token_hash", "role", "label", "created_by_binding_id",
        "created_at", "expires_at", "accepted_at", "accepted_binding_id",
        "revoked_at", "revoked_by_binding_id",
    }
    assert columns["org_invitation_receipts"] == {
        "id", "invitation_id", "org_id", "event", "actor_binding_id", "at",
    }
    assert catalog["constraints"]["org_invitations_token_hash_key"] == db._catalog_contract(
        "org_invitations", "UNIQUE (token_hash)")
    assert catalog["constraints"]["org_invitations_role_check"] == db._catalog_contract(
        "org_invitations", "CHECK", "role = 'editor'")
    assert "org_account_class" in columns["unit_economics_observations"]
    assert columns['project_materials'] == {
        'material_id', 'org_id', 'project_id', 'actor_binding_id', 'name',
        'media_type', 'byte_size', 'sha256', 'width', 'height',
        'preview_media_type', 'preview_sha256', 'created_at',
    }
    assert catalog['constraints']['project_materials_org_id_project_id_sha256_key'] == db._catalog_contract(
        'project_materials', 'UNIQUE (org_id, project_id, sha256)')
    assert catalog['indexes']['project_materials_scope_page'] == db._catalog_contract(
        'project_materials', '(org_id, project_id, material_id)')
    assert columns["project_reference_materials"] == {
        "material_id", "org_id", "project_id", "actor_binding_id", "name",
        "media_type", "byte_size", "sha256", "created_at",
    }
    reference_constraints = {
        "project_reference_materials_pkey": db._catalog_contract(
            "project_reference_materials", "PRIMARY KEY (material_id)"),
        "reference_scope_digest": db._catalog_contract(
            "project_reference_materials", "UNIQUE (org_id, project_id, sha256)"),
        "reference_project_fk": db._catalog_contract(
            "project_reference_materials", "FOREIGN KEY (org_id, project_id)",
            "REFERENCES projects(org_id, project_id) ON DELETE CASCADE"),
        "reference_actor_fk": db._catalog_contract(
            "project_reference_materials", "FOREIGN KEY (org_id, actor_binding_id)",
            "REFERENCES identity_bindings(platform_tenant_id, binding_id)"),
        "project_reference_materials_name_check": db._catalog_contract(
            "project_reference_materials", "CHECK", "char_length(name) >= 1", "char_length(name) <= 255"),
        "project_reference_materials_media_type_check": db._catalog_contract(
            "project_reference_materials", "CHECK", "media_type", "'video/quicktime'", "'text/plain'", "'application/json'", "'application/gzip'"),
        "project_reference_materials_byte_size_check": db._catalog_contract(
            "project_reference_materials", "CHECK", "byte_size >= 1", "byte_size <= 67108864"),
        "reference_text_size": db._catalog_contract(
            "project_reference_materials", "CHECK", "media_type", "'video/quicktime'", "'application/gzip'", "byte_size <= 8388608"),
        "project_reference_materials_sha256_check": db._catalog_contract(
            "project_reference_materials", "CHECK", "sha256 ~ '^[0-9a-f]{64}$'"),
    }
    assert {name: contract for name, contract in catalog["constraints"].items()
            if contract["relation"] == "project_reference_materials"} == reference_constraints
    assert catalog["indexes"]["reference_scope_page"] == db._catalog_contract(
        "project_reference_materials", "(org_id, project_id, material_id)")
    assert catalog["constraints"]["orgs_account_class_check"] == db._catalog_contract(
        "orgs", "CHECK", "account_class", "'customer'", "'production_acceptance'", "'demo'")
    assert catalog["constraints"]["unit_economics_observations_org_class_check"] == db._catalog_contract(
        "unit_economics_observations", "CHECK", "org_id IS NULL", "org_account_class IS NULL",
        "org_id IS NOT NULL", "org_account_class", "'customer'", "'production_acceptance'", "'demo'")
    manifest = db.migration_manifest()
    inventory = json.loads(_AUTHORITY_INVENTORY_PATH.read_text(encoding="utf-8"))
    assert [item["name"] for item in manifest] == inventory["scope"]["migration_files"]

    class Schema:
        absent = None
        definitions = {}

        def cursor(self):
            return nullcontext(self)

        def execute(self, sql, params=None):
            self.sql = sql

        def fetchall(self):
            if "information_schema.columns" in self.sql:
                required = {**columns, db._MIGRATION_LEDGER_TABLE: db._MIGRATION_LEDGER_COLUMNS}
                return [{"table_name": table, "column_name": column}
                        for table, names in required.items() for column in names
                        if (table, column) != self.absent]
            for kind, field in (("constraints", "conname"), ("indexes", "indexname"),
                                ("triggers", "tgname")):
                if {"constraints": "pg_constraint", "indexes": "pg_index",
                    "triggers": "pg_trigger"}[kind] in self.sql:
                    return [{field: name, "relation_name": contract["relation"],
                             "definition": self.definitions.get(
                                 name, " ".join(contract["definition_fragments"])),
                             "validated": True, "valid": True, "ready": True, "enabled": "O"}
                            for name, contract in catalog[kind].items() if name != self.absent]
            return manifest

        def fetchone(self):
            return {"database": "static", "schema": "public"}

    schema = Schema()
    class Pool:
        def connection(self):
            return nullcontext(schema)

    monkeypatch.setattr(db, "get_pool", lambda: Pool())
    monkeypatch.setattr(db, "required_columns_for_selected_authorities", lambda: columns)
    monkeypatch.setattr(db, "required_catalog_for_selected_authorities", lambda: catalog)
    assert db.schema_status()["ok"]
    for table, column in (("orgs", "account_class"), ("unit_economics_observations", "org_id"),
                          ("org_invitations", "token_hash"),
                          ("org_invitations", "accepted_binding_id"),
                          ("org_invitation_receipts", "event"),
                          ("unit_economics_observations", "org_account_class"),
                          ("demo_sessions", "revoked_at"),
                          ("project_solve_exchanges", "grid_id"),
                          ("project_solve_exchanges", "send_protocol"),
                          ("project_solve_exchanges", "sent_at"),
                          ("project_solve_exchanges", "send_principal_sha256"),
                          ("project_materials", "preview_sha256"),
                          ("project_materials", "org_id"),
                          ("demo_mint_counters", "count")):
        schema.absent = (table, column)
        status = db.schema_status()
        assert not status["ok"]
        assert column in status["missing"][table]
    for constraint in ("orgs_account_class_check", "unit_economics_observations_org_class_check",
                       "org_invitations_token_hash_key", "org_invitations_role_check",
                       "org_invitation_receipts_invitation_id_fkey",
                       "project_solve_exchanges_async_shape_check",
                       "demo_sessions_subject_key", "demo_sessions_tenant_id_key",
                       "demo_sessions_subject_check", "demo_sessions_tenant_id_check",
                       "demo_sessions_client_ip_hash_check", "demo_sessions_check",
                       "demo_mint_counters_pkey", "demo_mint_counters_scope_check",
                       "demo_mint_counters_count_check"):
        schema.absent = constraint
        status = db.schema_status()
        assert not status["ok"]
        assert f"{constraint}:missing-or-wrong-relation" in status["invalid_constraints"]
    schema.absent = "project_solve_exchanges_async_guard"
    status = db.schema_status()
    assert not status["ok"]
    assert "project_solve_exchanges_async_guard:missing-or-wrong-relation" in status["invalid_triggers"]
    schema.absent = "org_invitation_receipts_immutable"
    assert "org_invitation_receipts_immutable:missing-or-wrong-relation" in db.schema_status()["invalid_triggers"]
    schema.absent = "org_invitations_pending_org_idx"
    assert "org_invitations_pending_org_idx:missing-or-wrong-relation" in db.schema_status()["invalid_indexes"]
    for constraint in ('project_materials_pkey', 'project_materials_org_id_project_id_sha256_key',
                       'project_materials_org_id_project_id_fkey', 'project_materials_org_id_actor_binding_id_fkey'):
        schema.absent = constraint
        status = db.schema_status()
        assert not status['ok']
        assert f'{constraint}:missing-or-wrong-relation' in status['invalid_constraints']
    schema.absent = 'project_materials_scope_page'
    status = db.schema_status()
    assert not status['ok']
    assert 'project_materials_scope_page:missing-or-wrong-relation' in status['invalid_indexes']
    schema.absent = None
    for column in columns["project_reference_materials"]:
        schema.absent = ("project_reference_materials", column)
        status = db.schema_status()
        assert not status["ok"]
        assert column in status["missing"]["project_reference_materials"]
    for constraint in reference_constraints:
        schema.absent = constraint
        status = db.schema_status()
        assert not status["ok"]
        assert f"{constraint}:missing-or-wrong-relation" in status["invalid_constraints"]
    schema.absent = "reference_scope_page"
    status = db.schema_status()
    assert not status["ok"]
    assert "reference_scope_page:missing-or-wrong-relation" in status["invalid_indexes"]
    schema.absent = None
    schema.definitions["unit_economics_observations_org_class_check"] = (
        "CHECK (org_account_class = 'production_acceptance')")
    status = db.schema_status()
    assert not status["ok"]
    assert "unit_economics_observations_org_class_check:definition-mismatch" in status["invalid_constraints"]


def test_runner_registry(monkeypatch):
    from contextlib import nullcontext
    from leaf_platform.tenant_cost_store import ADDONS

    sql = (db._PKG_DIR / "migrations/0091_kashbot_runner.sql").read_text(encoding="utf-8")
    catalog = db.required_catalog_for_selected_authorities({})
    columns = db.required_columns_for_selected_authorities({})
    manifest = db.migration_manifest()
    inventory = json.loads(_AUTHORITY_INVENTORY_PATH.read_text(encoding="utf-8"))
    assert [item["name"] for item in manifest] == inventory["scope"]["migration_files"]
    _assert_manifest_matches_inventory([item["name"] for item in manifest], inventory["scope"]["migration_ids"])
    assert len(ADDONS) == 12
    assert "-- expand-contract: contract-of=0083" in sql
    names = [f"{table}_addon_check" for table in ("tenant_cost_events", "tenant_addon_settings")]
    for name in names:
        match = re.search(rf"ADD CONSTRAINT {name} CHECK \(addon IN \((.*?)\)\)", sql, re.S)
        assert match is not None
        assert set(re.findall(r"'([^']+)'", match[1])) == set(ADDONS)
        definition = " ".join(catalog["constraints"][name]["definition_fragments"])
        assert set(re.findall(r"'([^']+)'", definition)) == set(ADDONS)

    class Schema:
        old_check = None

        def cursor(self):
            return nullcontext(self)

        def connection(self):
            return nullcontext(self)

        def execute(self, sql, params=None):
            self.sql = sql

        def fetchall(self):
            if "information_schema.columns" in self.sql:
                required = {**columns, db._MIGRATION_LEDGER_TABLE: db._MIGRATION_LEDGER_COLUMNS}
                return [{"table_name": table, "column_name": column}
                        for table, fields in required.items() for column in fields]
            for kind, source, field in (("constraints", "pg_constraint", "conname"),
                                        ("indexes", "pg_index", "indexname"),
                                        ("triggers", "pg_trigger", "tgname")):
                if source in self.sql:
                    rows = []
                    for name, contract in catalog[kind].items():
                        definition = " ".join(contract["definition_fragments"])
                        if name == self.old_check:
                            definition = definition.replace(", 'kashbot_runner'", "")
                        rows.append({field: name, "relation_name": contract["relation"],
                                     "definition": definition, "validated": True,
                                     "valid": True, "ready": True, "enabled": "O"})
                    return rows
            assert "FROM leaf_schema_migrations" in self.sql
            return manifest

        def fetchone(self):
            return {"database": "offline", "schema": "public"}

    schema = Schema()
    monkeypatch.setattr(db, "get_pool", lambda: schema)
    monkeypatch.setattr(db, "required_columns_for_selected_authorities", lambda: dict(columns))
    monkeypatch.setattr(db, "required_catalog_for_selected_authorities", lambda: catalog)
    assert db.schema_status()["ok"]
    for name in names:
        schema.old_check = name
        status = db.schema_status()
        assert not status["ok"]
        assert status["invalid_constraints"] == [f"{name}:definition-mismatch"]
        assert status["missing_migrations"] == []
    schema.old_check = None
    assert db.schema_status()["ok"]


def test_sip_r1_schema_contract_complete():
    assert db._REQUIRED_COLUMNS["project_checkout_custody"] == {
        "delegation_id", "tenant_id", "confirmation_id", "session_id", "subject",
        "actor_binding_id", "input_binding", "approved_args", "fence", "expires_at",
        "revoked_at", "created_at",
    }
    assert db._REQUIRED_COLUMNS["project_drawing_checkouts"] == {
        "org_id", "project_id", "drawing_id", "holder", "holder_binding_id",
        "acquired_at", "expires_at", "fence", "updated_at",
    }
    expected = {"project_drawing_checkouts_" + suffix for suffix in (
        "pkey", "artifact_fk", "binding_fk", "fence_check", "holder_check", "state_check")}
    catalog = db.required_catalog_for_selected_authorities({})
    assert expected <= set(catalog["constraints"])
    assert all(catalog["constraints"][name]["relation"] == "project_drawing_checkouts"
               for name in expected)
    assert catalog["triggers"]["project_drawing_checkouts_guard"] == db._catalog_contract(
        "project_drawing_checkouts", "BEFORE UPDATE", "FOR EACH ROW",
        "EXECUTE FUNCTION guard_project_drawing_checkout()")
    sql = (db._PKG_DIR / "migrations/0073_project_drawing_checkouts.sql").read_text(encoding="utf-8")
    assert expected == set(re.findall(r"CONSTRAINT (project_drawing_checkouts_\w+)", sql))
    assert "anonymous:unnamed-writer" in sql
    assert db._REQUIRED_COLUMNS["project_sizing_exchanges"] == {
        "job_id", "org_id", "project_id", "drawing_id", "actor_binding_id",
        "target_settings_id", "admitted_tenant", "grant_ref", "classification",
        "state", "request_bytes", "request_sha256", "response_bytes",
        "response_sha256", "evidence_bytes", "evidence_sha256",
        "sender_worker", "sender_attempt", "refusal_code", "output_version_id",
        "published_worker", "published_attempt", "created_at", "updated_at",
    }
    exchange_constraints = {"project_sizing_exchanges_" + suffix for suffix in (
        "pkey", "job_fk", "artifact_fk", "actor_fk", "output_fk",
        "grant_check", "tenant_check", "target_check", "worker_check",
        "classification_check", "request_check", "response_check",
        "evidence_check", "digest_check", "state_check", "shape_check")}
    assert exchange_constraints <= set(catalog["constraints"])
    assert all(
        catalog["constraints"][name]["relation"] == "project_sizing_exchanges"
        for name in exchange_constraints
    )
    assert catalog["indexes"]["idx_project_sizing_exchanges_scope"] == db._catalog_contract(
        "project_sizing_exchanges", "(org_id, project_id, drawing_id, job_id)")
    assert catalog["triggers"]["project_sizing_exchanges_guard"] == db._catalog_contract(
        "project_sizing_exchanges", "BEFORE UPDATE", "FOR EACH ROW",
        "EXECUTE FUNCTION guard_project_sizing_exchange()")
    assert catalog["constraints"]["project_sizing_exchanges_worker_check"] == db._catalog_contract(
        "project_sizing_exchanges", "CHECK",
        "project_sizing_exchange_worker_ok(sender_worker)",
        "project_sizing_exchange_worker_ok(published_worker)")
    assert catalog["triggers"]["project_sizing_exchange_completion"] == db._catalog_contract(
        "project_sizing_exchanges", "AFTER INSERT OR UPDATE",
        "DEFERRABLE INITIALLY DEFERRED", "FOR EACH ROW",
        "WHEN (new.state = 'published')",
        "EXECUTE FUNCTION check_project_sizing_exchange_completion()")
    assert catalog["triggers"]["jobs_sizing_exchange_completion"] == db._catalog_contract(
        "jobs", "AFTER UPDATE", "DEFERRABLE INITIALLY DEFERRED", "FOR EACH ROW",
        "WHEN (old.status IS DISTINCT FROM new.status OR "
        "old.output_version_id IS DISTINCT FROM new.output_version_id)",
        "EXECUTE FUNCTION check_project_sizing_exchange_completion()")
    sql = (db._PKG_DIR / "migrations/0074_project_sizing_exchanges.sql").read_text(
        encoding="utf-8")
    assert exchange_constraints == set(re.findall(
        r"CONSTRAINT (project_sizing_exchanges_\w+)", sql))
    assert db._REQUIRED_COLUMNS["project_solve_exchanges"] == {
        "job_id", "org_id", "project_id", "drawing_id", "input_version_id",
        "parent_intake_sha256", "graph_revision", "graph_sha256", "frame_id", "phase",
        "grant_ref", "classification", "state", "request_bytes", "request_sha256",
        "response_bytes", "response_sha256", "solver_endpoint", "solver_version",
        "candidate_bytes", "candidate_sha256", "proof_bytes", "proof_sha256",
        "sender_worker", "sender_attempt", "refusal_code", "created_at", "updated_at",
        "grid_id", "send_protocol", "sent_at", "send_principal_sha256",
    }
    solve_constraints = {"project_solve_exchanges_" + suffix for suffix in (
        "pkey", "job_fk", "artifact_fk", "input_fk", "grant_check", "graph_check",
        "phase_check", "worker_check", "solver_check", "classification_check",
        "state_check", "hash_check", "digest_check", "shape_check", "request_check",
        "response_check", "candidate_check", "proof_check", "async_shape_check")}
    assert solve_constraints <= set(catalog["constraints"])
    assert all(catalog["constraints"][name]["relation"] == "project_solve_exchanges"
               for name in solve_constraints)
    assert catalog["indexes"]["idx_project_solve_exchanges_scope"] == db._catalog_contract(
        "project_solve_exchanges", "(org_id, project_id, drawing_id, job_id)")
    assert catalog["triggers"]["project_solve_exchanges_guard"] == db._catalog_contract(
        "project_solve_exchanges", "BEFORE UPDATE", "FOR EACH ROW",
        "EXECUTE FUNCTION guard_project_solve_exchange()")
    sql = (db._PKG_DIR / "migrations/0078_project_solve_exchanges.sql").read_text(encoding="utf-8")
    sql += (db._PKG_DIR / "migrations/0094_project_solve_async.sql").read_text(encoding="utf-8")
    assert solve_constraints == set(re.findall(r"CONSTRAINT (project_solve_exchanges_\w+)", sql))


def test_sip_r1_migration_registration_complete():
    root = db._PKG_DIR.parent
    inventory = json.loads(_AUTHORITY_INVENTORY_PATH.read_text(encoding="utf-8"))
    names = [item["name"] for item in db.migration_manifest()]
    assert inventory["scope"]["migration_files"] == names
    _assert_manifest_matches_inventory(names, inventory["scope"]["migration_ids"])
    ledger = next(a for a in inventory["authorities"] if a["id"] == "canonical_project_ledger")
    assert "project_drawing_checkouts" in ledger["postgres_tables"]
    assert "project_checkout_custody" in ledger["postgres_tables"]
    assert "project_sizing_exchanges" in ledger["postgres_tables"]
    assert "project_solve_exchanges" in ledger["postgres_tables"]
    assert 'project_materials' in ledger['postgres_tables']
    assert "project_reference_materials" in ledger["postgres_tables"]



def test_sip_r1_expand_only_migration():
    path = db._PKG_DIR.parent / "scripts/migration_expand_contract_gate.py"
    spec = importlib.util.spec_from_file_location("sip_r1_expand_contract", path)
    checker = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(checker)
    assert checker.GRANDFATHERED == frozenset(range(1, 23))
    assert (db._PKG_DIR / "migrations/0073_project_drawing_checkouts.sql").is_file()
    violations = checker.check_migrations(db._PKG_DIR / "migrations")
    assert not any("0073" in violation for violation in violations), violations
    assert (db._PKG_DIR / "migrations/0074_project_sizing_exchanges.sql").is_file()
    assert not any("0074" in violation for violation in violations), violations
    assert (db._PKG_DIR / "migrations/0078_project_solve_exchanges.sql").is_file()
    assert not any("0078" in violation for violation in violations), violations


def test_demo_migration_and_inventory_register_both_tables():
    inventory = json.loads(_AUTHORITY_INVENTORY_PATH.read_text(encoding="utf-8"))
    authority = next(item for item in inventory["authorities"]
                     if item["id"] == "demo_sessions")
    assert authority["postgres_tables"] == [
        "demo_sessions", "demo_mint_counters", "identity_bindings", "orgs",
        "projects", "project_member_bindings",
    ]
    assert authority["coverage"] == ["demo_identity"]
    assert authority["selectors"] == [{
        "name": "LEAF_DEMO_LIVE_ENABLED", "allowed_modes": ["0", "1"],
        "repository_default": "0"}]
    sql = (db._PKG_DIR / "migrations/0076_demo_sessions.sql").read_text(encoding="utf-8")
    migration_owned_tables = {"demo_sessions", "demo_mint_counters"}
    assert set(re.findall(r"CREATE TABLE IF NOT EXISTS\s+(\w+)", sql)) == migration_owned_tables
    assert migration_owned_tables <= set(authority["postgres_tables"])
    columns = db.required_columns_for_selected_authorities({})
    assert columns["demo_sessions"] == {
        "id", "subject", "tenant_id", "org_id", "created_at", "expires_at",
        "revoked_at", "client_ip_hash",
    }
    assert columns["demo_mint_counters"] == {"day", "scope", "count"}
    constraints = db.required_catalog_for_selected_authorities({})["constraints"]
    assert {name for name in constraints if name.startswith("demo_")} == {
        "demo_sessions_pkey", "demo_sessions_subject_key", "demo_sessions_tenant_id_key",
        "demo_sessions_subject_check", "demo_sessions_tenant_id_check",
        "demo_sessions_client_ip_hash_check", "demo_sessions_check",
        "demo_mint_counters_pkey", "demo_mint_counters_scope_check", "demo_mint_counters_count_check",
    }
    named_checks = re.findall(r"CONSTRAINT\s+(\w+)\s+CHECK\s*\(", sql)
    expected_checks = {name for name in constraints
                       if name.startswith("demo_") and name.endswith("_check")}
    assert set(named_checks) == expected_checks
    assert len(named_checks) == len(expected_checks) == len(re.findall(r"\bCHECK\s*\(", sql))


@pytest.mark.parametrize("relation,name,definition,wrong_definition", [
    ("demo_sessions", "demo_sessions_subject_check",
     "CHECK (subject = ('demo:'::text || id::text))",
     "CHECK (subject = ('demo-'::text || id::text))"),
    ("demo_sessions", "demo_sessions_tenant_id_check",
     "CHECK (tenant_id = ('demo-'::text || id::text))",
     "CHECK (tenant_id = ('demo:'::text || id::text))"),
    ("demo_sessions", "demo_sessions_client_ip_hash_check",
     "CHECK (client_ip_hash ~ '^[0-9a-f]{64}$'::text)",
     "CHECK (client_ip_hash ~ '^[0-9a-f]{32}$'::text)"),
    ("demo_sessions", "demo_sessions_check",
     "CHECK (expires_at > created_at AND expires_at <= (created_at + '01:00:00'::interval))",
     "CHECK (expires_at > created_at OR expires_at <= (created_at + '01:00:00'::interval))"),
    ("demo_mint_counters", "demo_mint_counters_scope_check",
     "CHECK (scope = 'global'::text OR scope ~ '^ip:[0-9a-f]{64}$'::text)",
     "CHECK (scope = 'global'::text AND scope ~ '^ip:[0-9a-f]{64}$'::text)"),
    ("demo_mint_counters", "demo_mint_counters_count_check",
     "CHECK (count > 0)", "CHECK (count >= 0)"),
])
def test_demo_check_catalog_definitions(relation, name, definition, wrong_definition):
    constraints = db.required_catalog_for_selected_authorities({})["constraints"]
    required = {"constraints": {name: constraints[name]}}
    row = {"conname": name, "relation_name": relation, "validated": True,
           "definition": definition}
    assert db._catalog_contract_errors(required, {"constraints": [row]}) == {
        "invalid_constraints": []}
    row["definition"] = wrong_definition
    assert db._catalog_contract_errors(required, {"constraints": [row]}) == {
        "invalid_constraints": [f"{name}:definition-mismatch"]}


def _assert_closed_world_pin(actual, expected, remediation):
    """Fail a hand-pinned "tail of main" check by naming the exact call site.

    These pins exist because a closed-world registry (the migration
    manifest's last entry, here) can drift silently past main: nothing else
    in the codebase notices when a new migration lands without this file's
    pin being bumped to match. A bare ``assert actual == expected`` makes a
    reviewer diff two opaque values and guess what to edit; naming the file,
    the exact line holding the stale pin, and what to change there turns that
    guess into a one-line fix.
    """
    caller = inspect.stack()[1]
    location = f"{_THIS_FILE}:{caller.lineno}"
    assert actual == expected, (
        f"{location} pins {expected!r} but found {actual!r}. {remediation}"
    )


def _assert_manifest_matches_inventory(manifest_names, migration_ids):
    assert isinstance(migration_ids, list)
    assert migration_ids
    assert all(
        isinstance(migration_id, str)
        and re.fullmatch(r"[0-9]{4}", migration_id)
        for migration_id in migration_ids
    )
    assert len(migration_ids) == len(set(migration_ids))
    assert migration_ids == sorted(migration_ids)
    assert manifest_names == sorted(manifest_names)
    assert len(manifest_names) == len(set(manifest_names))
    assert all(re.fullmatch(r"[0-9]{4}_[A-Za-z0-9_]+\.sql", name) for name in manifest_names)
    # The producer ledger keys full filenames and digests. Parallel changes may
    # share a numeric prefix or leave a gap without aliasing either migration.
    assert sorted({name.split("_", 1)[0] for name in manifest_names}) == migration_ids


@pytest.mark.parametrize("url", [
    "sqlite:///tmp/leaf.db",
    "postgresql:///leaf",
    "postgresql://db.example.com",
    "not a url",
])
def test_database_url_rejects_non_postgres_or_incomplete_urls(url):
    with pytest.raises(RuntimeError):
        db.validate_database_url(url)


@pytest.mark.parametrize("url", [
    "postgresql://leaf@db.internal:5432/leaf",
    "postgres://leaf:secret@db.internal/leaf?sslmode=require",
])
def test_database_url_accepts_postgres_without_returning_or_logging_it(url):
    assert db.validate_database_url(url) is None


def test_migration_manifest_is_ordered_complete_and_credential_free():
    manifest = db.migration_manifest()
    manifest_names = [item["name"] for item in manifest]
    inventory = json.loads(_AUTHORITY_INVENTORY_PATH.read_text(encoding="utf-8"))
    assert manifest_names == sorted(manifest_names)
    _assert_manifest_matches_inventory(
        manifest_names, inventory["scope"]["migration_ids"])
    assert all(
        re.fullmatch(r"[0-9a-f]{64}", item["sha256"])
        for item in manifest
    )


def test_host_capability_migration_declares_its_runtime_columns():
    migration = (db._PKG_DIR / "migrations" / "0060_campaign_host_operations.sql").read_text(encoding="utf-8")
    expected = {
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
    }
    for table, columns in expected.items():
        assert db._REQUIRED_COLUMNS[table] == columns
        definition = migration.split("CREATE TABLE IF NOT EXISTS " + table + " (", 1)[1].split("\n);", 1)[0]
        for column in columns:
            assert re.search(r"^  " + column + r"\s", definition, re.MULTILINE)
    assert {"catalog_commit", "effective_catalog_digest", "tool_name", "tool_manifest_sha256",
            "tool_source_sha256", "published_at"} <= db._REQUIRED_COLUMNS["campaign_capability_links"]
    catalog = db.required_catalog_for_selected_authorities({})
    assert "campaign_host_operations_job_id_key" in catalog["constraints"]
    assert "campaign_host_operations_poll_idx" in catalog["indexes"]
    assert "campaign_invocation_identity_immutable" in catalog["triggers"]


def test_annotation_migration_is_in_the_unconditional_readiness_inventory():
    manifest_names = [item["name"] for item in db.migration_manifest()]
    inventory = json.loads(_AUTHORITY_INVENTORY_PATH.read_text(encoding="utf-8"))
    assert "0042_annotation_batches.sql" in manifest_names
    _assert_closed_world_pin(
        manifest_names, inventory["scope"]["migration_files"],
        "Record every complete migration filename in the authority inventory.",
    )
    assert "annotation_targets" in db._REQUIRED_COLUMNS
    assert "annotation_batches" in db._REQUIRED_COLUMNS
    assert "annotation_audit" in db._REQUIRED_COLUMNS
    assert {"operation_id", "payload_sha256", "hold_requested_at"} <= db._REQUIRED_COLUMNS["engine_change_cards"]
    assert db._REQUIRED_COLUMNS["engine_change_card_reads"] == {"card_id", "subject", "read_at"}
    catalog = db.required_catalog_for_selected_authorities({})
    assert "engine_change_cards_operation_id_key" in catalog["constraints"]
    assert "engine_change_cards_state_check" in catalog["constraints"]
    assert "engine_change_card_reads_card_id_fkey" in catalog["constraints"]
    assert "engine_change_cards_guard" in catalog["triggers"]
    assert "annotation_batches_target_fk" in catalog["constraints"]
    assert "annotation_batches_request_key_uq" in catalog["indexes"]


@pytest.mark.parametrize(
    ("manifest_names", "migration_ids"),
    [
        (["0001_one.sql", "0002_two.sql"], ["0001"]),
        (["0001_one.sql"], ["0001", "0002"]),
        (["0001_one.sql", "0002_two.sql"], ["0001", "0001"]),
        (["0001_one.sql", "0002_two.sql"], ["0002", "0001"]),
        (["0001_one.sql", "0001_one.sql"], ["0001"]),
    ],
    ids=["missing", "extra", "duplicate", "reordered", "duplicate-fullname"],
)
def test_migration_inventory_refuses_incomplete_or_ambiguous_ids(
    manifest_names, migration_ids,
):
    with pytest.raises(AssertionError):
        _assert_manifest_matches_inventory(manifest_names, migration_ids)


def test_request_journal_migration_unconditionally_declares_runtime_schema():
    migration = (
        db._PKG_DIR / "migrations" / "0035_session_request_journal.sql"
    ).read_text(encoding="utf-8")
    assert "CREATE TABLE IF NOT EXISTS app_session_requests" in migration
    expected_indexes = {
        "idx_app_session_requests_one_executing",
        "idx_app_session_requests_one_queued",
        "idx_app_session_requests_recovery",
        "idx_app_session_requests_scope",
    }
    assert expected_indexes == {
        line.split("IF NOT EXISTS ", 1)[1].split()[0]
        for line in migration.splitlines()
        if "INDEX IF NOT EXISTS idx_" in line
    }
    expected_constraints = {
        "app_session_requests_session_id_fkey",
        "app_session_requests_payload_digest_check",
        "app_session_requests_state_check",
        "app_session_requests_response_status_check",
        "app_session_requests_queued_payload_present_check",
        "app_session_requests_nonqueued_payload_absent_check",
        "app_session_requests_executing_lease_shape_check",
        "app_session_requests_terminal_result_shape_check",
    }
    assert expected_constraints == {
        line.strip().split()[1]
        for line in migration.splitlines()
        if line.strip().startswith("CONSTRAINT app_session_requests_")
    }
    assert db._AUTHORITY_REQUIRED_COLUMNS["sessions"][
        "app_session_requests"
    ] == {
        "request_id", "tenant_id", "drawing_id", "session_id",
        "principal_key", "payload_digest", "recoverable_json", "state",
        "turn_id", "lease_owner", "lease_expires_at", "response_status",
        "response_json", "created_at", "updated_at", "terminal_at",
        "org_id", "project_id",
    }
    assert expected_constraints | {"app_session_requests_pkey"} <= {
        name for name in db._AUTHORITY_REQUIRED_CONSTRAINTS["sessions"]
        if name.startswith("app_session_requests_")
    }
    assert expected_indexes <= {
        name for name in db._AUTHORITY_REQUIRED_INDEXES["sessions"]
        if name.startswith("idx_app_session_requests_")
    }


def test_project_lifecycle_migration_unconditionally_declares_runtime_schema():
    migration = (
        db._PKG_DIR / "migrations" / "0038_project_lifecycle.sql"
    ).read_text(encoding="utf-8")
    expected_tables = {
        "project_member_bindings",
        "project_files",
        "project_lifecycle_receipts",
    }
    assert expected_tables == {
        line.split("IF NOT EXISTS ", 1)[1].split()[0]
        for line in migration.splitlines()
        if line.startswith("CREATE TABLE IF NOT EXISTS ")
    }
    expected_indexes = {
        "project_member_bindings_one_active",
        "idx_project_member_bindings_scope",
        "idx_project_files_scope",
        "idx_project_lifecycle_receipts_scope",
        "project_lifecycle_receipts_create_idempotency",
    }
    assert expected_indexes == {
        line.split("IF NOT EXISTS ", 1)[1].split()[0]
        for line in migration.splitlines()
        if "INDEX IF NOT EXISTS " in line
    }
    expected_constraints = {
        "identity_bindings_tenant_binding_unique",
        "project_member_bindings_project_fk",
        "project_member_bindings_binding_fk",
        "project_member_bindings_inviter_fk",
        "project_member_bindings_role_check",
        "project_member_bindings_status_check",
        "project_member_bindings_revocation_shape_check",
        "project_files_project_fk",
        "project_files_creator_fk",
        "project_files_path_check",
        "project_files_media_type_check",
        "project_files_content_sha256_check",
        "project_files_revision_check",
        "project_files_scope_path_unique",
        "project_lifecycle_receipts_project_fk",
        "project_lifecycle_receipts_actor_fk",
        "project_lifecycle_receipts_action_check",
        "project_lifecycle_receipts_idempotency_key_check",
        "project_lifecycle_receipts_input_digest_check",
        "project_lifecycle_receipts_idempotency_unique",
    }
    assert expected_constraints == {
        line.strip().split()[2 if line.strip().startswith("ADD CONSTRAINT") else 1]
        for line in migration.splitlines()
        if line.strip().startswith(("CONSTRAINT ", "ADD CONSTRAINT "))
    }
    assert db._REQUIRED_COLUMNS["project_member_bindings"] == {
        "membership_id", "org_id", "project_id", "binding_id", "role", "status",
        "invited_by_binding_id", "created_at", "revoked_at",
    }
    assert db._REQUIRED_COLUMNS["project_files"] == {
        "file_id", "org_id", "project_id", "path", "media_type", "content",
        "content_sha256", "revision", "created_by_binding_id", "created_at",
        "updated_at", "plugin_history",
    }
    assert db._REQUIRED_COLUMNS["project_lifecycle_receipts"] == {
        "receipt_id", "org_id", "project_id", "action", "actor_binding_id",
        "idempotency_key", "input_digest", "result_json", "created_at",
    }
    assert expected_constraints <= set(db._REQUIRED_CONSTRAINTS)
    assert expected_indexes <= set(db._REQUIRED_INDEXES)
    assert db._REQUIRED_TRIGGERS["project_lifecycle_receipts_immutable"] == (
        db._catalog_contract(
            "project_lifecycle_receipts", "BEFORE DELETE OR UPDATE", "FOR EACH ROW",
            "EXECUTE FUNCTION leaf_reject_ledger_mutation()")
    )


def test_project_session_scope_migration_preserves_legacy_and_binds_projects():
    migration = (
        db._PKG_DIR / "migrations" / "0039_project_session_scope.sql"
    ).read_text(encoding="utf-8")
    expected_constraints = {
        "app_sessions_project_scope_shape_check",
        "app_sessions_project_tenant_check",
        "app_sessions_project_fk",
        "app_sessions_project_scope_unique",
        "app_session_requests_project_scope_shape_check",
        "app_session_requests_project_tenant_check",
        "app_session_requests_project_fk",
        "app_session_requests_session_project_fk",
    }
    assert expected_constraints == {
        line.strip().split()[2]
        for line in migration.splitlines()
        if line.strip().startswith("ADD CONSTRAINT app_session")
    }
    expected_indexes = {
        "idx_app_sessions_one_project",
        "idx_app_session_requests_project_scope",
    }
    assert expected_indexes == {
        line.split("IF NOT EXISTS ", 1)[1].split()[0]
        for line in migration.splitlines()
        if "INDEX IF NOT EXISTS idx_app_session" in line
    }
    assert "CHECK ((org_id IS NULL) = (project_id IS NULL))" in migration
    assert "'project:' || org_id::TEXT || ':' || project_id::TEXT" in migration
    assert "DROP" not in migration.upper()
    assert "REFERENCES projects(org_id, project_id) ON DELETE CASCADE" in migration
    assert (
        "REFERENCES app_sessions(session_id, org_id, project_id) ON DELETE CASCADE"
        in migration
    )
    assert {"org_id", "project_id"} <= db._AUTHORITY_REQUIRED_COLUMNS[
        "sessions"
    ]["app_sessions"]
    assert {"org_id", "project_id"} <= db._AUTHORITY_REQUIRED_COLUMNS[
        "sessions"
    ]["app_session_requests"]
    assert expected_constraints <= set(
        db._AUTHORITY_REQUIRED_CONSTRAINTS["sessions"]
    )
    assert "app_sessions_tenant_id_drawing_id_key" in (
        db._AUTHORITY_REQUIRED_CONSTRAINTS["sessions"]
    )
    assert expected_indexes <= set(db._AUTHORITY_REQUIRED_INDEXES["sessions"])


def test_customization_authority_migration_follows_tenant_mcp_journal():
    manifest = [item["name"] for item in db.migration_manifest()]
    # 0031 follows 0030 immediately (intent preserved even as later
    # migrations, e.g. 0032 operator control plane, append after it).
    i30 = manifest.index("0030_tenant_mcp_approvals.sql")
    assert manifest[i30 + 1] == "0031_customization_stage_authority.sql"
    migration = (
        db._PKG_DIR / "migrations" / "0031_customization_stage_authority.sql"
    ).read_text(encoding="utf-8")
    assert "ALTER TABLE customization_change_sets" in migration
    assert "authority_session_id TEXT" in migration
    assert "authority_turn_id TEXT" in migration
    assert {"authority_session_id", "authority_turn_id"} <= (
        db._AUTHORITY_REQUIRED_COLUMNS["customization"][
            "customization_change_sets"
        ]
    )


def test_drawing_import_schema_is_required_before_startup():
    assert {"provenance", "idempotency_key", "import_fingerprint"} <= (
        db._REQUIRED_COLUMNS["drawing_versions"]
    )
    assert {"tenant_id", "drawing_id", "attempt", "status", "marker"} <= (
        db._REQUIRED_COLUMNS["drawing_upload_attempts"]
    )
    assert {
        "tenant_id", "drawing_id", "version", "state", "object_key",
        "byte_count", "content_sha256",
    } <= db._REQUIRED_COLUMNS["drawing_store_versions"]
    assert {"binding_id", "platform_tenant_id", "role", "status"} <= (
        db._REQUIRED_COLUMNS["identity_bindings"]
    )


def test_manifest_tail_pin_drift_names_the_pin_line_and_remediation():
    """lwd#690 shape: main added a migration and this file's tail pin was not
    bumped to match it. Re-running that shard shape must not surface a bare
    ``AssertionError`` -- it must name this file, the exact line holding the
    stale pin, and how to fix it, or a reviewer has to reverse-engineer the
    fix from two opaque diffed values.
    """
    with pytest.raises(AssertionError) as exc_info:
        _assert_closed_world_pin(
            "0051_next_migration.sql", "0050_unit_economics.sql",
            "Update this pin to the new last migration filename once main "
            "adds one.",
        )
    message = str(exc_info.value)
    assert re.search(rf"{re.escape(_THIS_FILE)}:\d+", message), message
    assert "0051_next_migration.sql" in message
    assert "0050_unit_economics.sql" in message
    assert (
        "Update this pin to the new last migration filename once main "
        "adds one." in message
    )


def test_migration_id_tail_pin_drift_names_the_pin_line_and_remediation():
    """The migration_ids counterpart of the pin above must fail the same way:
    naming this file, the drifted line, and the exact remediation."""
    with pytest.raises(AssertionError) as exc_info:
        _assert_closed_world_pin(
            "0051", "0050",
            "Update this pin (and authority-inventory.json's "
            "scope.migration_ids) to the new last migration id.",
        )
    message = str(exc_info.value)
    assert re.search(rf"{re.escape(_THIS_FILE)}:\d+", message), message
    assert "'0051'" in message
    assert "'0050'" in message
    assert (
        "Update this pin (and authority-inventory.json's "
        "scope.migration_ids) to the new last migration id." in message
    )


def test_identity_binding_display_name_migration_is_expand_only():
    migration = (
        db._PKG_DIR / "migrations" / "0068_identity_binding_display_name.sql"
    ).read_text(encoding="utf-8")
    statements = [
        " ".join(line.split())
        for line in migration.splitlines()
        if line.strip() and not line.lstrip().startswith("--")
    ]
    assert statements == [
        "ALTER TABLE identity_bindings ADD COLUMN IF NOT EXISTS display_name TEXT CONSTRAINT identity_bindings_display_name_check CHECK (display_name IS NULL OR (char_length(display_name) BETWEEN 1 AND 100 AND display_name = btrim(display_name) AND display_name !~ '[[:cntrl:]]'));",
    ]
    assert "expand-contract:" not in migration
    assert "display_name" in db._REQUIRED_COLUMNS["identity_bindings"]
    contract = db._REQUIRED_CONSTRAINTS["identity_bindings_display_name_check"]
    assert contract["relation"] == "identity_bindings"
    for deparse in (
        "CHECK (display_name IS NULL OR char_length(display_name) >= 1 AND char_length(display_name) <= 100 AND display_name = btrim(display_name) AND display_name !~ '[[:cntrl:]]'::text)",
        "CHECK (((display_name IS NULL) OR ((char_length(display_name) >= 1) AND (char_length(display_name) <= 100) AND (display_name = btrim(display_name)) AND (display_name !~ '[[:cntrl:]]'::text))))",
    ):
        assert all(db._catalog_fragment_matches(f, deparse)
                   for f in contract["definition_fragments"])


def test_broker_ledger_job_id_migration_is_expand_only():
    migration = (
        db._PKG_DIR / "migrations" / "0067_broker_ledger_job_id.sql"
    ).read_text(encoding="utf-8")
    statements = [
        " ".join(line.split())
        for line in migration.splitlines()
        if line.strip() and not line.lstrip().startswith("--")
    ]
    assert statements == [
        "ALTER TABLE broker_usage_ledger ADD COLUMN IF NOT EXISTS job_id TEXT;",
    ]
    assert "expand-contract:" not in migration
    required = db.required_columns_for_selected_authorities(
        {"LEAF_BROKER_STORE": "postgres"})
    assert "job_id" in required["broker_usage_ledger"]


def test_harness_confirmation_consume_columns_are_expand_only():
    migration = (
        db._PKG_DIR / "migrations" / "0066_harness_confirmations_consumed.sql"
    ).read_text(encoding="utf-8")
    statements = [
        " ".join(line.split())
        for line in migration.splitlines()
        if line.strip() and not line.lstrip().startswith("--")
    ]
    assert statements == [
        "ALTER TABLE harness_confirmations ADD COLUMN IF NOT EXISTS consumed_at TIMESTAMPTZ;",
        "ALTER TABLE harness_confirmations ADD COLUMN IF NOT EXISTS consumed_by TEXT;",
    ]
    assert "expand-contract:" not in migration
    required = db.required_columns_for_selected_authorities(
        {"LEAF_HARNESS_SESSION_STORE": "postgres"})
    assert {"consumed_at", "consumed_by"} <= required["harness_confirmations"]
    catalog = db.required_catalog_for_selected_authorities(
        {"LEAF_HARNESS_SESSION_STORE": "postgres"})
    assert not any(
        name.startswith("harness_confirmations_status")
        for name in catalog["constraints"]
    )


def test_studio_terms_acceptances_catalog_matches_migration_and_deparse():
    """0130: boot refuses a schema whose checkout rows could lack the separate
    auto-renewal consent or hold a raw IP. Every named constraint in the
    migration is a required catalog contract matching PostgreSQL's deparse."""
    sql = (db._PKG_DIR / "migrations" / "0130_studio_terms_acceptances.sql").read_text(
        encoding="utf-8")
    assert "lock_timeout" in sql and "DROP " not in sql.upper()
    named = set(re.findall(r"CONSTRAINT\s+(studio_terms_acceptances_\w+)", sql))
    contracts = {name: contract for name, contract in db._REQUIRED_CONSTRAINTS.items()
                 if name.startswith("studio_terms_acceptances_")}
    assert named == set(contracts)
    assert {"auto_renew_accepted", "ip_hash", "stripe_checkout_session_id"} <= (
        db._REQUIRED_COLUMNS["studio_terms_acceptances"])
    deparse = {
        "studio_terms_acceptances_pkey": "PRIMARY KEY (acceptance_id)",
        "studio_terms_acceptances_principal_kind_check":
            "CHECK ((principal_kind = ANY (ARRAY['guest'::text, 'org'::text])))",
        "studio_terms_acceptances_principal_id_check":
            "CHECK (((char_length(principal_id) >= 1) AND (char_length(principal_id) <= 128)))",
        "studio_terms_acceptances_versions_check":
            "CHECK (((char_length(terms_version) >= 1) AND (char_length(terms_version) <= 64) "
            "AND (char_length(privacy_version) >= 1) AND (char_length(privacy_version) <= 64)))",
        "studio_terms_acceptances_context_check":
            "CHECK ((context = ANY (ARRAY['trial_start'::text, 'signup'::text, "
            "'checkout'::text])))",
        "studio_terms_acceptances_ip_hash_check":
            "CHECK (((ip_hash IS NULL) OR (ip_hash ~ '^[0-9a-f]{64}$'::text)))",
        "studio_terms_acceptances_checkout_autorenew_check":
            "CHECK (((context <> 'checkout'::text) OR (auto_renew_accepted = true)))",
    }
    for name, contract in contracts.items():
        assert contract["relation"] == "studio_terms_acceptances"
        assert all(db._catalog_fragment_matches(f, deparse[name])
                   for f in contract["definition_fragments"]), name
    weakened = "CHECK (((context <> 'checkout'::text) OR (auto_renew_accepted IS NOT NULL)))"
    assert not all(db._catalog_fragment_matches(f, weakened) for f in contracts[
        "studio_terms_acceptances_checkout_autorenew_check"]["definition_fragments"])
    index = db._REQUIRED_INDEXES["studio_terms_acceptances_principal_idx"]
    assert index["relation"] == "studio_terms_acceptances"
    assert all(db._catalog_fragment_matches(
        f, "CREATE INDEX studio_terms_acceptances_principal_idx ON public.studio_terms_acceptances "
           "USING btree (principal_kind, principal_id, accepted_at DESC)")
        for f in index["definition_fragments"])

"""Tenant offboarding cascade (acceptance criterion #3).

offboard_org(B) deletes all projects/drawing_versions/jobs/built_tools owned by B
(post-count == 0 in every table), fires the key-purge hook and blob-purge hook
exactly once per owned secret ref / blob ref (asserted via spies), tombstones
orgs.status='deleted' for B, and leaves ALL of org A's rows untouched.
"""
import os
import uuid

import pytest

import leaf_platform.db as db
import leaf_platform.store as store
from leaf_platform import org_invitations, studio_stripe
from leaf_platform.offboard import (RETAINED_RECORDS, default_blob_purge_hook,
                                    default_key_purge_hook, offboard_org)


def _count(table: str, org_id) -> int:
    with db.cursor() as cur:
        cur.execute(f"SELECT COUNT(*) AS n FROM {table} WHERE org_id = %(org_id)s",
                    {"org_id": org_id})
        return cur.fetchone()["n"]


def _org_row(org_id):
    with db.cursor() as cur:
        cur.execute("SELECT status, offboarded_at FROM orgs WHERE org_id = %(org_id)s",
                    {"org_id": org_id})
        return cur.fetchone()


def _seed(org_id, tag: str):
    """One project with a drawing version (oss+intake blobs), a job, and a built tool."""
    p = store.create_project(org_id, f"{tag} project")
    store.create_drawing_version(
        org_id, p.project_id,
        oss_object=f"oss/{tag}/v1.dwg", intake_ref=f"intake/{tag}/v1.json", created_by="agent",
    )
    store.create_job(org_id, p.project_id, "run", tool_name="count-by-layer", params={"x": 1})
    store.create_built_tool(
        org_id, p.project_id, "count-by-layer",
        manifest={"name": "count-by-layer", "version": "1.0.0", "kind": "script"},
        source_ref=f"mushy/{tag}/count-by-layer",
    )
    return p


def test_offboard_cascade_hooks_and_org_a_untouched(make_org):
    org_a = make_org(name="Keep Org A")
    org_b = make_org(name="Offboard Org B")
    _seed(org_a.org_id, "a")
    _seed(org_b.org_id, "b")

    # spies
    key_calls, blob_calls = [], []
    secret_refs = [f"leaf/{org_b.org_id}/cred-1", f"leaf/{org_b.org_id}/cred-2"]

    result = offboard_org(
        org_b.org_id,
        key_purge_hook=key_calls.append,
        blob_purge_hook=blob_calls.append,
        secret_ref_provider=lambda oid: secret_refs,
    )

    # --- B fully deleted across all four child tables ---
    for table in ("projects", "drawing_versions", "jobs", "built_tools"):
        assert _count(table, org_b.org_id) == 0, f"{table} not empty for B"

    # --- key hook fired exactly once per secret ref ---
    assert sorted(key_calls) == sorted(secret_refs)
    assert len(key_calls) == len(set(key_calls)) == len(secret_refs)

    # --- blob hook fired exactly once per owned blob ref ---
    expected_blobs = {"oss/b/v1.dwg", "intake/b/v1.json", "mushy/b/count-by-layer"}
    assert set(blob_calls) == expected_blobs
    assert len(blob_calls) == len(set(blob_calls)) == len(expected_blobs)

    # --- B tombstoned (status='deleted', offboarded_at set); result reflects work ---
    row_b = _org_row(org_b.org_id)
    assert row_b["status"] == "deleted"
    assert row_b["offboarded_at"] is not None
    assert result.deleted_projects == 1
    assert result.status == "deleted"

    # --- org A entirely untouched ---
    assert _count("projects", org_a.org_id) == 1
    assert _count("drawing_versions", org_a.org_id) == 1
    assert _count("jobs", org_a.org_id) == 1
    assert _count("built_tools", org_a.org_id) == 1
    assert _org_row(org_a.org_id)["status"] == "active"


def test_offboard_default_secret_ref_provider(make_org):
    """With no provider injected, the org's canonical credential ref is purged once."""
    org = make_org(name="Default Provider Org")
    _seed(org.org_id, "d")
    key_calls, blob_calls = [], []

    result = offboard_org(
        org.org_id, key_purge_hook=key_calls.append, blob_purge_hook=blob_calls.append,
    )
    assert key_calls == [f"leaf/{org.org_id}/credentials"]
    assert result.status == "deleted"


def test_offboard_purges_authority_identity_ledger_and_outbox(make_org):
    org = make_org(name="Canonical purge org")
    project = store.create_project(org.org_id, "Canonical purge project")
    store.set_tenant_authority_mode(org.org_id, "postgres_canonical")
    store.set_project_authority_mode(org.org_id, project.project_id, "postgres_canonical")
    store.create_identity_binding(org.org_id, "auth0", "auth0|offboard-canonical")
    store.append_history_operation(
        org.org_id, project.project_id, "drawing.mutation", {"delete": True}, "purge-history",
        branch_name="main",
    )
    store.append_solve_record(org.org_id, project.project_id, {"answer": "purge"}, "purge-solve")

    result = offboard_org(org.org_id, key_purge_hook=lambda _: None, blob_purge_hook=lambda _: None)
    assert result.status == "deleted"
    with db.cursor() as cur:
        for table, predicate in (
            ("tenant_authority_modes", "org_id"),
            ("project_authority_modes", "org_id"),
            ("identity_bindings", "platform_tenant_id"),
            ("history_operations", "org_id"),
            ("history_edges", "org_id"),
            ("branch_refs", "org_id"),
            ("solve_records", "org_id"),
            ("outbox_entries", "org_id"),
        ):
            cur.execute(f"SELECT COUNT(*) AS n FROM {table} WHERE {predicate} = %(org_id)s",
                        {"org_id": org.org_id})
            assert cur.fetchone()["n"] == 0, table


# --------------------------------------------------------------------------- #
# P6-S4: the purge the terms and privacy policy promise
# --------------------------------------------------------------------------- #
STEP_NAMES = [
    "stripe_subscription_cancel", "studio_account_delete", "byok_key_delete",
    "workspace_credentials_delete", "secret_refs_purge", "blob_refs_purge", "projects_delete",
    "drawing_store_delete",
    "customization_change_sets_delete", "sessions_delete", "identity_and_authority_delete",
    "linked_trial_data_delete", "credit_state_delete", "billing_records",
    "org_tombstone_scrub",
]


def _exec(sql, params=()):
    with db.cursor() as cur:
        cur.execute(sql, params)


def _rows(sql, params=()):
    with db.cursor() as cur:
        cur.execute(sql, params)
        return cur.fetchall()


def _n(table, column, value):
    return _rows(f"SELECT COUNT(*) AS n FROM {table} WHERE {column}::text LIKE %s",
                 (f"%{value}%",))[0]["n"]


def _offboard(org_id, **kwargs):
    kwargs.setdefault("key_purge_hook", lambda _: None)
    kwargs.setdefault("blob_purge_hook", lambda _: None)
    return offboard_org(org_id, **kwargs)


def _steps(result):
    assert [step["step"] for step in result.steps] == STEP_NAMES
    for step in result.steps:
        assert set(step) == {"step", "status", "count", "detail"}
    return {step["step"]: step for step in result.steps}


def _write(path, data=b"x"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


@pytest.fixture
def efs(tmp_path, monkeypatch):
    """(drawing store root, tenant git root), both configured and empty."""
    store_dir, git_dir = tmp_path / "drawings", tmp_path / "tenant-git"
    store_dir.mkdir()
    git_dir.mkdir()
    monkeypatch.setenv("LEAF_STORE_DIR", str(store_dir))
    monkeypatch.setenv("LEAF_TENANT_GIT_DIR", str(git_dir))
    return store_dir, git_dir


def _seed_byok(org_id):
    _exec("INSERT INTO studio_byok_keys (org_id, ciphertext, nonce, encrypted_data_key, "
          "kms_key_id, fingerprint_hmac, last4) VALUES (%s, %s, %s, %s, 'k', %s, 'abcd')",
          (org_id, b"c" * 32, b"n" * 12, b"d" * 16, "a" * 64))


def test_offboard_deletes_byok_key_and_scrubs_tombstone(make_org):
    org_a, org_b = make_org(name="Keep BYOK"), make_org(name="Purge BYOK")
    _seed_byok(org_a.org_id)
    _seed_byok(org_b.org_id)

    steps = _steps(_offboard(org_b.org_id))

    assert steps["byok_key_delete"]["status"] == "completed"
    assert steps["byok_key_delete"]["count"] == 1
    assert _count("studio_byok_keys", org_b.org_id) == 0
    assert _count("studio_byok_keys", org_a.org_id) == 1
    row = _rows("SELECT * FROM orgs WHERE org_id = %s", (org_b.org_id,))[0]
    assert row["name"] is None
    assert (row["tier"], row["status"]) == ("deleted", "deleted")
    for stamp in ("deleted_at", "offboarded_at", "purge_requested_at", "purge_completed_at"):
        assert row[stamp] is not None, stamp
    assert store.get_org(org_b.org_id).name is None
    kept = _rows("SELECT name, tier FROM orgs WHERE org_id = %s", (org_a.org_id,))[0]
    assert (kept["name"], kept["tier"]) == ("Keep BYOK", "hosted_starter")


WORKSPACE_CREDENTIAL_TABLES = ("workspace_integration_oauth_pending",
                               "workspace_integration_results", "workspace_integrations",
                               "studio_openrouter_keys")


def _seed_workspace_credentials(org_id):
    """Two integrations (one sealed bearer, one pending OAuth), its pending OAuth
    state, a cached result and an OpenRouter key: 5 rows."""
    sealed = (b"c" * 32, b"n" * 12, b"d" * 16, "k")
    _exec("INSERT INTO workspace_integrations (org_id, slug, label, kind, auth_type, host, "
          "credential_ciphertext, credential_nonce, credential_encrypted_data_key, "
          "credential_kms_key_id, credential_last4, state, created_by) VALUES "
          "(%s, 'bearer-api', 'Bearer API', 'rest_api', 'bearer', 'api.example.com', "
          "%s, %s, %s, %s, 'abcd', 'connected', 'tester')", (org_id, *sealed))
    pending = _rows("INSERT INTO workspace_integrations (org_id, slug, label, kind, auth_type, "
                    "host, state, created_by) VALUES (%s, 'oauth-mcp', 'OAuth MCP', "
                    "'mcp_remote', 'oauth2', 'mcp.example.com', 'pending', 'tester') "
                    "RETURNING id", (org_id,))[0]["id"]
    _exec("INSERT INTO workspace_integration_oauth_pending (state, org_id, integration_id, "
          "payload_ciphertext, payload_nonce, payload_encrypted_data_key, payload_kms_key_id) "
          "VALUES (%s, %s, %s, %s, %s, %s, %s)", (uuid.uuid4().hex, org_id, pending, *sealed))
    _exec("INSERT INTO workspace_integration_results (approval_id, org_id, subject_id, job_id, "
          "result_json, receipt_id) VALUES (%s, %s, 's', 'j', '{}', 'r')",
          (uuid.uuid4().hex, org_id))
    _exec("INSERT INTO studio_openrouter_keys (org_id, ciphertext, nonce, encrypted_data_key, "
          "kms_key_id, fingerprint_hmac, last4) VALUES (%s, %s, %s, %s, %s, %s, 'abcd')",
          (org_id, *sealed, "a" * 64))
    return 5


def test_offboard_deletes_workspace_integration_and_openrouter_credentials(make_org):
    """Secrets invariant: an erased org keeps no sealed third-party credential."""
    org_a, org_b = make_org(name="Keep integrations"), make_org(name="Purge integrations")
    _seed_workspace_credentials(org_a.org_id)
    seeded = _seed_workspace_credentials(org_b.org_id)
    before = {table: _count(table, org_a.org_id) for table in WORKSPACE_CREDENTIAL_TABLES}
    assert all(before.values()), before

    steps = _steps(_offboard(org_b.org_id))

    for table in WORKSPACE_CREDENTIAL_TABLES:
        assert _count(table, org_b.org_id) == 0, table
        assert _count(table, org_a.org_id) == before[table], table
    assert steps["workspace_credentials_delete"] == {
        "step": "workspace_credentials_delete", "status": "completed", "count": seeded,
        "detail": None}


# Every table with a foreign key to orgs, and what offboard_org does with its rows.
# "purged": deleted by offboard_org directly or by cascade from a row it deletes.
ORG_FK_TABLES = {
    "projects": "purged",
    "drawing_versions": "purged",  # cascade from projects
    "jobs": "purged",  # cascade from projects
    "built_tools": "purged",  # cascade from projects
    "drawing_artifacts": "purged",  # cascade from projects
    "annotation_targets": "purged",  # cascade from projects
    "annotation_batches": "purged",  # cascade from projects
    "project_repository_authorities": "purged",  # cascade from projects
    "tenant_authority_modes": "purged",
    "identity_bindings": "purged",
    "org_invitations": "purged",
    "org_invitation_receipts": "purged",
    "studio_full_access": "purged",
    "studio_account_deletions": "retained: user-scoped deletion receipts for retry safety",
    "studio_data_exports": "purged",
    "studio_byok_keys": "purged",
    "studio_accounts": "purged",  # Stripe ids scrubbed when kept as the invoices' parent
    "workspace_integrations": "purged",
    "workspace_integration_results": "purged",
    "studio_openrouter_keys": "purged",
    "tenant_cost_events": "retained: billing usage ledger (RETAINED_RECORDS)",
    "tenant_addon_settings": "retained: add-on mode and byo_ref name, no secret value; "
                             "not purged yet (follow-up)",
    "x07_customers": "retained: customer profile key only; not purged yet (follow-up)",
    "overlay_proposals": "retained: overlay proposal history; not purged yet (follow-up)",
    "overlay_documents": "retained: live overlay tokens; not purged yet (follow-up)",
    "ios_ship_grants": "retained: iOS ship grant status rows; not purged yet (follow-up)",
}


def test_every_org_foreign_key_table_has_an_offboarding_decision(make_org):  # make_org skips without a DB
    """Data-loss/tenancy invariant: a new table keyed to orgs cannot ship without a
    purge or retention decision here (and in offboard_org)."""
    found = {row["t"] for row in _rows(
        "SELECT DISTINCT cl.relname AS t FROM pg_constraint c "
        "JOIN pg_class cl ON cl.oid = c.conrelid "
        "WHERE c.contype = 'f' AND c.confrelid = 'orgs'::regclass AND c.conparentid = 0")}
    unclassified = sorted(found - set(ORG_FK_TABLES))
    assert not unclassified, (
        f"tables with a foreign key to orgs but no offboarding decision: {unclassified}; "
        "purge them in platform/offboard.py or record why they are retained")
    stale = sorted(set(ORG_FK_TABLES) - found)
    assert not stale, f"classified tables with no foreign key to orgs: {stale}"
    for table, decision in ORG_FK_TABLES.items():
        assert decision == "purged" or decision.startswith("retained: "), table


def test_offboard_removes_only_this_tenants_efs_bytes(make_org, efs):
    store_dir, git_dir = efs
    org_a, org_b = make_org(name="Keep EFS"), make_org(name="Purge EFS")
    key = "drawings/d1/v/00000001.dwg"
    kept_dwg = _write(store_dir / "tenants" / str(org_a.org_id) / key)
    kept_git = _write(git_dir / f"{org_a.org_id}.git" / "HEAD")
    _write(store_dir / "tenants" / str(org_b.org_id) / key)
    _write(git_dir / f"{org_b.org_id}.git" / "HEAD")
    loose = _write(store_dir / "oss" / "purge-efs" / "v1.dwg")
    project = store.create_project(org_b.org_id, "EFS project")
    store.create_drawing_version(org_b.org_id, project.project_id,
                                 oss_object="oss/purge-efs/v1.dwg", intake_ref="sha256:none")
    # Caller-supplied refs that name org A's bytes must never steer the purge there.
    for n, hostile in enumerate((f"tenants/{org_a.org_id}/{key}",
                                 f"./tenants//{org_a.org_id}/{key}",
                                 f"{org_a.org_id}.git/HEAD",
                                 f"efs:drawings/{org_a.org_id}",
                                 f"efs:tenant-git/{org_a.org_id}")):
        store.create_built_tool(org_b.org_id, project.project_id, f"hostile-{n}",
                                manifest={}, source_ref=hostile)

    result = _offboard(org_b.org_id, key_purge_hook=default_key_purge_hook,
                       blob_purge_hook=default_blob_purge_hook)

    assert not (store_dir / "tenants" / str(org_b.org_id)).exists()
    assert not (git_dir / f"{org_b.org_id}.git").exists()
    assert not loose.exists()
    assert kept_dwg.is_file() and kept_git.is_file()
    steps = _steps(result)
    # the loose object, the drawing directory and the git repo; "sha256:none" is no file
    assert steps["blob_refs_purge"]["count"] == 3
    assert steps["blob_refs_purge"]["status"] == "completed"
    assert "foreign_refs_skipped=5" in steps["blob_refs_purge"]["detail"]
    # The external vault purge is off, so no vault deletion is claimed.
    assert steps["secret_refs_purge"]["status"] == "not_applicable"
    assert steps["secret_refs_purge"]["count"] == 0


def _purge_stamps(org_id):
    return _rows("SELECT status, purge_requested_at, purge_completed_at FROM orgs "
                 "WHERE org_id = %s", (org_id,))[0]


def test_offboard_fails_closed_when_a_store_is_unreachable(make_org, monkeypatch, tmp_path):
    """Data-loss invariant: an unreachable store keeps every DB ref and the window open."""
    for name in ("LEAF_STORE_DIR", "LEAF_TENANT_GIT_DIR", "LEAF_TENANT_BARE_BASE"):
        monkeypatch.delenv(name, raising=False)
    org = make_org(name="No EFS")
    _seed(org.org_id, "no-efs")
    _seed_byok(org.org_id)

    result = _offboard(org.org_id, blob_purge_hook=default_blob_purge_hook)

    steps = _steps(result)
    assert (result.status, result.retryable, result.failed_steps) == (
        "partial", True, ["blob_refs_purge"])
    assert steps["blob_refs_purge"]["status"] == "failed"
    assert "LEAF_STORE_DIR" in steps["blob_refs_purge"]["detail"]
    assert steps["org_tombstone_scrub"]["status"] == "not_started"
    assert result.purge_completed_at is None and result.purge_requested_at is not None
    stamps = _purge_stamps(org.org_id)
    assert stamps["purge_completed_at"] is None and stamps["status"] == "offboarding"
    for table in ("projects", "drawing_versions", "built_tools", "studio_byok_keys"):
        assert _count(table, org.org_id) == 1, table

    # A hook that raises fails the same way, with the store configured.
    store_dir, git_dir = tmp_path / "drawings", tmp_path / "tenant-git"
    monkeypatch.setenv("LEAF_STORE_DIR", str(store_dir))
    monkeypatch.setenv("LEAF_TENANT_GIT_DIR", str(git_dir))

    def denied(_ref):
        raise PermissionError("store denied")

    for hook in (default_blob_purge_hook, denied):  # missing roots, then a raising hook
        again = _offboard(org.org_id, blob_purge_hook=hook)
        assert (again.status, again.retryable) == ("partial", True)
        assert _count("projects", org.org_id) == 1
        assert _purge_stamps(org.org_id)["purge_completed_at"] is None
        store_dir.mkdir(exist_ok=True)
        git_dir.mkdir(exist_ok=True)

    # Once the store is reachable the retry completes the job.
    done = _offboard(org.org_id, blob_purge_hook=default_blob_purge_hook)
    assert (done.status, done.retryable, done.failed_steps) == ("deleted", False, [])
    assert done.purge_requested_at == result.purge_requested_at
    assert done.purge_completed_at is not None
    for table in ("projects", "drawing_versions", "built_tools", "studio_byok_keys"):
        assert _count(table, org.org_id) == 0, table


@pytest.mark.parametrize("ref", [
    "../escape", "a/../../escape", "a\\..\\..\\escape", "/etc/passwd", "\\\\host\\share",
    "C:\\windows\\x", "C:/windows/x", "", "./", "a\x00b",
    "efs:drawings/../escape", "efs:drawings/not-a-uuid", "efs:tenant-git/",
    "efs:other/11111111-1111-4111-8111-111111111111",
    "efs:drawings/11111111111141118111111111111111",
])
def test_blob_purge_refuses_refs_outside_the_store(ref, efs):
    with pytest.raises(ValueError):
        default_blob_purge_hook(ref)


def test_blob_purge_is_idempotent_and_refuses_links(efs, tmp_path):
    store_dir, _ = efs
    target = _write(store_dir / "oss" / "x.dwg")
    assert default_blob_purge_hook("oss/x.dwg") is True
    assert not target.exists()
    assert default_blob_purge_hook("oss/x.dwg") is False
    tenant = str(uuid.uuid4())
    assert default_blob_purge_hook(f"efs:drawings/{tenant}") is False

    outside = _write(tmp_path / "outside" / "keep.dwg")
    (store_dir / "tenants").mkdir()
    try:
        os.symlink(outside.parent, store_dir / "tenants" / tenant, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are not available here")
    for ref in (f"efs:drawings/{tenant}", f"tenants/{tenant}/keep.dwg"):
        with pytest.raises(ValueError):
            default_blob_purge_hook(ref)
    assert outside.is_file()


# table -> the column that carries the owning org id (as text, possibly prefixed)
TENANT_TABLES = {
    "drawing_store_manifests": "tenant_id", "drawing_store_versions": "tenant_id",
    "drawing_upload_attempts": "tenant_id", "customization_change_sets": "tenant_id",
    "effective_catalogs": "tenant_id", "customization_audit_events": "tenant_id",
    "customization_confirmations": "tenant_id", "customization_publication_requests": "tenant_id",
    "customization_removal_requests": "tenant_id",
    "customization_stage_attempt_history": "tenant_id", "customization_stage_grants": "tenant_id",
    "customization_review_decisions": "tenant_id", "app_sessions": "tenant_id",
    "app_session_events": "session_id", "app_approvals": "session_id",
    "app_session_policies": "session_id", "org_invitations": "org_id",
    "org_invitation_receipts": "org_id", "identity_bindings": "platform_tenant_id",
    "app_session_turn_variants": "session_id",
}


def _add_session(session_id, tenant, org_id=None, project_id=None):
    _exec("INSERT INTO app_sessions (session_id, tenant_id, drawing_id, status, created_at, "
          "updated_at, org_id, project_id) VALUES (%s, %s, 'd1', 'idle', 1, 1, %s, %s)",
          (session_id, tenant, org_id, project_id))
    _exec("INSERT INTO app_session_events (session_id, seq, type, created_at) "
          "VALUES (%s, 1, 'user', 1)", (session_id,))
    _exec("INSERT INTO app_approvals (confirmation_id, session_id, tenant_id, created_at) "
          "VALUES (%s, %s, %s, 1)", (uuid.uuid4().hex, session_id, tenant))
    _exec("INSERT INTO app_session_policies (session_id, tenant_id, policy) "
          "VALUES (%s, %s, 'confirm_all')", (session_id, tenant))


def _seed_tenant_tables(org_id):
    t, cs, conf = str(org_id), str(uuid.uuid4()), uuid.uuid4().hex
    _exec("INSERT INTO drawing_store_manifests (tenant_id, drawing_id) VALUES (%s, 'd1')", (t,))
    _exec("INSERT INTO drawing_store_versions (tenant_id, drawing_id, version, object_key, "
          "byte_count, content_sha256, state) VALUES (%s, 'd1', 1, %s, 1, %s, 'ready')",
          (t, f"tenants/{t}/drawings/d1/v/00000001.dwg", "b" * 64))
    _exec("INSERT INTO drawing_upload_attempts (tenant_id, drawing_id, attempt, marker, status) "
          "VALUES (%s, 'd1', 'a1', '{}', 'ready')", (t,))
    _exec("INSERT INTO customization_change_sets (change_set_id, tenant_id, idempotency_key, "
          "state, version, base_commit, desired_platform_release, workspace_contract_digest, "
          "author_subject) VALUES (%s, %s, 'k', 'published', 1, 'c', 'r', 'w', 's')", (cs, t))
    _exec("INSERT INTO effective_catalogs (tenant_id, change_set_id, catalog_commit, "
          "catalog_digest, effective_platform_release, workspace_contract_digest) "
          "VALUES (%s, %s, 'c', 'd', 'r', 'w')", (t, cs))
    _exec("INSERT INTO customization_audit_events (event_id, tenant_id, change_set_id, "
          "next_state, idempotency_key, result, payload_json) "
          "VALUES (%s, %s, %s, 'created', 'k', 'ok', '{}')", (uuid.uuid4().hex, t, cs))
    _exec("INSERT INTO customization_confirmations (confirmation_id, tenant_id, change_set_id, "
          "payload_json, signature) VALUES (%s, %s, %s, '{}', 's')", (conf, t, cs))
    _exec("INSERT INTO customization_publication_requests (tenant_id, change_set_id, "
          "confirmation_id) VALUES (%s, %s, %s)", (t, cs, conf))
    _exec("INSERT INTO customization_removal_requests (tenant_id, change_set_id, "
          "target_tool_name, expected_catalog_digest, predecessor_change_set_id, "
          "predecessor_catalog_commit, predecessor_catalog_digest, predecessor_platform_release, "
          "predecessor_workspace_contract_digest) VALUES (%s, %s, 't', 'd', %s, 'c', 'd', 'r', 'w')",
          (t, cs, cs))
    _exec("INSERT INTO customization_stage_attempt_history (tenant_id, change_set_id, "
          "failed_version, attempt, retryable, retry_authority_session_id, "
          "retry_authority_turn_id) VALUES (%s, %s, 1, 1, TRUE, 's', 't')", (t, cs))
    _exec("INSERT INTO customization_stage_grants (change_set_id, tenant_id, author_subject, "
          "tier, binding_digest, authority_session_id, authority_turn_id, issued_ms, expires_ms) "
          "VALUES (%s, %s, 's', 'x', 'd', 's', 't', 1, 2)", (cs, t))
    _exec("INSERT INTO customization_review_decisions (tenant_id, change_set_id, staged_commit, "
          "catalog_digest, decision, approval_kind, approver_subject, approver_role, comment) "
          "VALUES (%s, %s, %s, 'd', 'approve', 'self', 's', 'owner', 'private note')",
          (t, cs, "c" * 40))
    project = store.create_project(org_id, "Session project")
    # Deleted conversations (0157) leave the tenant and project keys, so a live
    # session can claim the same keys; offboard must still erase the deleted
    # rows and the variants that no longer cascade with the project.
    _add_session(f"sess-deleted-legacy-{t}", t)
    deleted = f"sess-deleted-project-{t}"
    _add_session(deleted, f"project:{t}:{project.project_id}", org_id, project.project_id)
    _exec("INSERT INTO app_session_turn_variants (session_id, tenant_id, org_id, project_id, "
          "group_id, turn_index, variant_index, branch_json, active) "
          "VALUES (%s, %s, %s, NULL, 'g', 1, 1, '[]', TRUE)", (deleted, t, org_id))
    _exec("UPDATE app_sessions SET deleted_at = now(), deleted_tenant_id = tenant_id, "
          "deleted_org_id = org_id, deleted_project_id = project_id, "
          "tenant_id = 'deleted:' || session_id, org_id = NULL, project_id = NULL "
          "WHERE session_id IN (%s, %s)", (f"sess-deleted-legacy-{t}", deleted))
    _add_session(f"sess-legacy-{t}", t)
    _add_session(f"sess-project-{t}", f"project:{t}:{project.project_id}",
                 org_id, project.project_id)
    binding = store.create_identity_binding(org_id, "auth0", f"auth0|{uuid.uuid4()}")
    # The real writer: it also appends the append-only 'created' receipt.
    org_invitations.create(org_id, binding.binding_id, "Pat Customer")


def test_offboard_purges_change_sets_drawing_store_sessions_and_invitations(make_org):
    org_a, org_b = make_org(name="Keep tenant rows"), make_org(name="Purge tenant rows")
    _seed_tenant_tables(org_a.org_id)
    _seed_tenant_tables(org_b.org_id)
    before = {table: _n(table, column, org_a.org_id) for table, column in TENANT_TABLES.items()}
    assert all(before.values()), before

    steps = _steps(_offboard(org_b.org_id))

    for table, column in TENANT_TABLES.items():
        assert _n(table, column, org_b.org_id) == 0, table
        assert _n(table, column, org_a.org_id) == before[table], table
    for name in ("projects_delete", "drawing_store_delete", "customization_change_sets_delete",
                 "sessions_delete", "identity_and_authority_delete"):
        assert steps[name]["status"] == "completed", name
        assert steps[name]["count"] > 0, name


def test_append_only_records_still_refuse_delete_for_an_active_org(make_org):
    import psycopg

    org = make_org(name="Active ledger")
    _seed_tenant_tables(org.org_id)
    for table, column in (("org_invitation_receipts", "org_id"),
                          ("customization_review_decisions", "tenant_id")):
        with pytest.raises(psycopg.errors.RaiseException):
            _exec(f"DELETE FROM {table} WHERE {column}::text = %s", (str(org.org_id),))


def _seed_guest(trial_org, name, claimed_by):
    guest = f"guest-{uuid.uuid4().hex[:16]}"
    project = store.create_project(trial_org, name)
    store.create_built_tool(trial_org, project.project_id, "trial-tool", manifest={},
                            source_ref=f"trial-{guest}")
    session = f"sess-{guest}"
    _add_session(session, f"project:{trial_org}:{project.project_id}",
                 trial_org, project.project_id)
    _exec("INSERT INTO studio_guests (guest_id, ip_hash, expires_at, claimed_by_org_id, "
          "claimed_at) VALUES (%s, %s, now() + interval '1 day', %s, "
          "CASE WHEN %s::uuid IS NULL THEN NULL ELSE now() END)",
          (guest, "a" * 64, claimed_by, claimed_by))
    _exec("INSERT INTO studio_guest_projects (guest_id, project_id, drawing_id, session_id) "
          "VALUES (%s, %s, 'rooftop_demo', %s)", (guest, project.project_id, session))
    return guest, project.project_id, session


def _guest_counts(guest, project_id, session):
    return {
        "guest": _n("studio_guests", "guest_id", guest),
        "binding": _n("studio_guest_projects", "guest_id", guest),
        "project": _n("projects", "project_id", project_id),
        "tool": _n("built_tools", "project_id", project_id),
        "session": _n("app_sessions", "session_id", session),
        "events": _n("app_session_events", "session_id", session),
        "approvals": _n("app_approvals", "session_id", session),
        "policy": _n("app_session_policies", "session_id", session),
    }


def test_offboard_deletes_claimed_trial_without_touching_other_guests(make_org, efs):
    store_dir, _ = efs
    trial, org_a, org_b = (make_org(name="Trial Service Org"), make_org(name="Keep claimer"),
                           make_org(name="Purge claimer"))
    claimed = _seed_guest(trial.org_id, "Guest 1", org_b.org_id)
    others = [_seed_guest(trial.org_id, "Guest 2", None),
              _seed_guest(trial.org_id, "Guest 3", org_a.org_id)]
    # An immutable ledger row on the trial project must not block the erasure.
    store.set_tenant_authority_mode(trial.org_id, "postgres_canonical")
    store.set_project_authority_mode(trial.org_id, claimed[1], "postgres_canonical")
    store.append_history_operation(trial.org_id, claimed[1], "drawing.mutation", {}, "trial-op")
    # The sample drawing every guest shares, named by the claimed trial project.
    shared_key = f"tenants/{trial.org_id}/drawings/rooftop_demo/v/00000001.dwg"
    shared = _write(store_dir / shared_key)
    own_key = f"tenants/{trial.org_id}/projects/{claimed[1]}/drawings/d/sources/s.dxf"
    own = _write(store_dir / own_key)
    store.create_drawing_version(trial.org_id, claimed[1], oss_object=shared_key,
                                 intake_ref=own_key)

    steps = _steps(_offboard(org_b.org_id, blob_purge_hook=default_blob_purge_hook))

    assert steps["linked_trial_data_delete"]["status"] == "completed"
    assert set(_guest_counts(*claimed).values()) == {0}
    for other in others:
        assert set(_guest_counts(*other).values()) == {1}
    assert shared.is_file()
    assert not own.exists()
    row = _rows("SELECT name, tier, status, purge_requested_at FROM orgs WHERE org_id = %s",
                (trial.org_id,))[0]
    assert (row["name"], row["tier"], row["status"], row["purge_requested_at"]) == (
        "Trial Service Org", "hosted_starter", "active", None)


class _FakeStripe:
    """Records every call; answers one fixed status."""

    def __init__(self, status=200):
        self.status_code = status
        self.calls = []

    def __call__(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        return self

    def json(self):
        return {"status": "canceled"}

    def hook(self, org_id):
        with db.connection() as conn:
            return studio_stripe.cancel_subscription_for_offboard(
                conn, org_id, http=self, api_key="sk_test_offboard")


def _subscribe(org_id):
    sub = f"sub_{uuid.uuid4().hex}"
    _exec("INSERT INTO studio_accounts (org_id, plan, status, stripe_customer, "
          "stripe_subscription_id) VALUES (%s, 'studio_usage', 'active', %s, %s)",
          (org_id, f"cus_{uuid.uuid4().hex}", sub))
    return sub


def _account_status(org_id):
    rows = _rows("SELECT status FROM studio_accounts WHERE org_id = %s", (org_id,))
    return rows[0]["status"] if rows else None


@pytest.mark.parametrize("http_status", [200, 404])
def test_offboard_cancels_stripe_subscription_once(make_org, http_status):
    org, bystander = make_org(name="Subscribed"), make_org(name="Other subscriber")
    sub, _ = _subscribe(org.org_id), _subscribe(bystander.org_id)
    stripe = _FakeStripe(http_status)

    first = _offboard(org.org_id, stripe_cancel_hook=stripe.hook)

    assert _steps(first)["stripe_subscription_cancel"] == {
        "step": "stripe_subscription_cancel", "status": "completed", "count": 1, "detail": sub}
    [(method, url, kwargs)] = stripe.calls
    assert (method, url) == ("DELETE", f"https://api.stripe.com/v1/subscriptions/{sub}")
    assert kwargs["headers"]["Idempotency-Key"] == f"offboard-cancel:{org.org_id}:{sub}"
    assert _account_status(org.org_id) is None  # the row and its Stripe ids are gone
    assert _account_status(bystander.org_id) == "active"
    assert first.retained_records == list(RETAINED_RECORDS)

    again = _offboard(org.org_id, stripe_cancel_hook=stripe.hook)
    steps = _steps(again)
    assert len(stripe.calls) == 1
    assert steps["stripe_subscription_cancel"]["status"] == "not_applicable"
    assert again.purge_requested_at == first.purge_requested_at
    assert again.deleted_projects == 0
    for name, step in steps.items():
        if name not in ("secret_refs_purge", "org_tombstone_scrub"):
            assert step["count"] == 0, name


@pytest.mark.parametrize("http_status,error", [
    (500, "StripeUnavailable"), (429, "StripeUnavailable"), (401, "StripeRequestError")])
def test_offboard_completes_when_stripe_fails(make_org, http_status, error):
    org = make_org(name="Stripe down")
    _seed(org.org_id, f"stripe-{http_status}")
    _seed_byok(org.org_id)
    _subscribe(org.org_id)

    steps = _steps(_offboard(org.org_id, stripe_cancel_hook=_FakeStripe(http_status).hook))

    assert steps["stripe_subscription_cancel"] == {
        "step": "stripe_subscription_cancel", "status": "failed", "count": 0,
        "detail": f"stripe_cancel_failed:{error}"}
    assert _account_status(org.org_id) is None
    assert _count("projects", org.org_id) == 0
    assert _count("studio_byok_keys", org.org_id) == 0
    assert _org_row(org.org_id)["status"] == "deleted"


def _credit_account(kind, principal):
    _exec("INSERT INTO studio_credit_accounts (principal_kind, principal_id, granted_usd) "
          "VALUES (%s, %s, 5)", (kind, principal))


def _credit_hold(kind, principal, payer, counter_keys):
    hold = uuid.uuid4()
    _exec("INSERT INTO studio_credit_holds (hold_id, principal_kind, principal_id, turn_ref, "
          "amount_usd, payer) VALUES (%s, %s, %s, %s, 0.25, %s)",
          (hold, kind, principal, f"t-{uuid.uuid4().hex}", payer))
    for key in counter_keys:
        _exec("INSERT INTO studio_credit_counters (namespace, counter_key, value, updated_at) "
              "VALUES ('studio_daily_usd_micro', %s, 250000, now()) "
              "ON CONFLICT (namespace, counter_key) DO NOTHING", (key,))
        _exec("INSERT INTO studio_credit_hold_caps (hold_id, counter_key, charged_micro) "
              "VALUES (%s, %s, 250000)", (hold, key))
    return hold


def _credit_rows(kind, principal):
    return {table: _rows(f"SELECT COUNT(*) AS n FROM {table} WHERE principal_kind = %s "
                         "AND principal_id = %s", (kind, principal))[0]["n"]
            for table in ("studio_credit_accounts", "studio_credit_holds", "studio_usage_events")}


def test_offboard_deletes_stripe_ids_and_credit_state_but_keeps_billing_ledger(make_org):
    """Data-loss/billing invariant: credit state and Stripe ids go, the ledger stays."""
    trial, org_a, org_b = (make_org(name="Trial credits"), make_org(name="Keep credits"),
                           make_org(name="Purge credits"))
    tag = uuid.uuid4().hex[:12]
    shared, own_ip = f"2026-12-10:trial_day-{tag}", f"2026-12-10:trial_ip:{tag}"
    a, b = str(org_a.org_id), str(org_b.org_id)
    _subscribe(org_b.org_id)
    a_sub = _subscribe(org_a.org_id)
    guest = _seed_guest(trial.org_id, "Credit guest", org_b.org_id)[0]
    other_guest = _seed_guest(trial.org_id, "Other guest", None)[0]
    for kind, principal in (("org", b), ("guest", guest), ("org", a), ("guest", other_guest)):
        _credit_account(kind, principal)
    _credit_hold("org", b, "leaf_usage", [])
    _credit_hold("guest", guest, "leaf_trial", [shared, own_ip])
    _credit_hold("guest", other_guest, "leaf_trial", [shared])
    _credit_hold("org", a, "leaf_usage", [])
    window = f"w-{tag}"
    _exec("INSERT INTO studio_usage_invoices (invoice_window_id, org_id, amount_usd, status, "
          "stripe_invoice_id) VALUES (%s, %s, 1.5, 'paid', %s)",
          (window, org_b.org_id, f"in_{tag}"))
    _exec("INSERT INTO studio_usage_events (event_id, principal_kind, principal_id, turn_ref, "
          "usd, source, payer, invoiced_window_id) VALUES (%s, 'org', %s, %s, 1.5, "
          "'turn_usage', 'leaf_usage', %s)", (uuid.uuid4(), b, f"t-{tag}", window))

    steps = _steps(_offboard(org_b.org_id))

    # No studio_accounts row keeps a Stripe id; the invoiced row survives only as the
    # parent its retained invoices cascade from (0127).
    assert _rows("SELECT COUNT(*) AS n FROM studio_accounts WHERE org_id = %s AND "
                 "(stripe_customer IS NOT NULL OR stripe_subscription_id IS NOT NULL)",
                 (org_b.org_id,))[0]["n"] == 0
    assert steps["studio_account_delete"]["count"] == 1
    # Holds, cap charges and the guest's account are gone; the org account stays only
    # as the foreign-key parent of its retained usage event (0125).
    assert _credit_rows("guest", guest) == {
        "studio_credit_accounts": 0, "studio_credit_holds": 0, "studio_usage_events": 0}
    assert _credit_rows("org", b) == {
        "studio_credit_accounts": 1, "studio_credit_holds": 0, "studio_usage_events": 1}
    assert steps["credit_state_delete"]["status"] == "completed"
    counters = {row["counter_key"] for row in _rows(
        "SELECT counter_key FROM studio_credit_counters WHERE namespace = "
        "'studio_daily_usd_micro' AND counter_key = ANY(%s)", ([shared, own_ip],))}
    assert counters == {shared}  # another guest charged the shared counter
    assert _count("studio_usage_invoices", org_b.org_id) == 1
    assert steps["billing_records"] == {
        "step": "billing_records", "status": "retained", "count": 2,
        "detail": "usage events and invoices kept as financial records"}
    # Bystanders untouched.
    for kind, principal in (("org", a), ("guest", other_guest)):
        assert _credit_rows(kind, principal) == {
            "studio_credit_accounts": 1, "studio_credit_holds": 1, "studio_usage_events": 0}
    assert _rows("SELECT stripe_subscription_id FROM studio_accounts WHERE org_id = %s",
                 (org_a.org_id,))[0]["stripe_subscription_id"] == a_sub


def test_offboard_purges_free_grant_credit_state_but_keeps_the_claim(make_org, monkeypatch):
    """Money/anti-farming invariant: the trial:<org> grant account and its holds go,
    the identity's claim stays, so re-provisioning the same subject gets no new grant."""
    from decimal import Decimal

    import psycopg
    from psycopg.rows import dict_row

    from leaf_platform import studio_byok, studio_credits
    from leaf_platform import studio_free_grants as grants

    monkeypatch.setattr(studio_byok, "fingerprint_hmac_key", lambda: b"free-grant-test-key-" * 2)
    org_a, org_b = make_org(name="Keep free grant"), make_org(name="Purge free grant")
    tag = uuid.uuid4().hex
    subject, kept_subject = f"auth0|purge-{tag}", f"auth0|keep-{tag}"
    with psycopg.connect(db.get_database_url(), row_factory=dict_row) as conn:
        assert grants.ensure_free_grant(conn, org_b.org_id, subject) == Decimal("1")
        assert grants.ensure_free_grant(conn, org_a.org_id, kept_subject) == Decimal("1")
        for org in (org_a, org_b):
            hold = grants.reserve_grant_turn(conn, org.org_id, turn_ref=f"t-{uuid.uuid4().hex}",
                                             cap_usd=Decimal("0.50"),
                                             daily_cap_usd=Decimal("999999"))
            assert isinstance(hold, studio_credits.Hold)

    steps = _steps(_offboard(org_b.org_id))

    assert steps["credit_state_delete"]["status"] == "completed"
    assert _credit_rows("org", grants.principal(org_b.org_id).id) == {
        "studio_credit_accounts": 0, "studio_credit_holds": 0, "studio_usage_events": 0}
    assert _credit_rows("org", grants.principal(org_a.org_id).id) == {
        "studio_credit_accounts": 1, "studio_credit_holds": 1, "studio_usage_events": 0}
    claims = _rows("SELECT org_id FROM studio_free_grant_claims WHERE identity_hmac = ANY(%s) "
                   "ORDER BY org_id", ([grants.identity_hmac(subject),
                                        grants.identity_hmac(kept_subject)],))
    assert sorted(row["org_id"] for row in claims) == sorted([org_a.org_id, org_b.org_id])
    with psycopg.connect(db.get_database_url(), row_factory=dict_row) as conn:
        fresh = uuid.uuid4()
        assert grants.ensure_free_grant(conn, fresh, subject) == Decimal("0")
        assert grants.budget_summary(conn, fresh)["exhausted"] is True


def test_offboard_keeps_a_used_free_grant_account_as_the_usage_ledger_parent(make_org,
                                                                            monkeypatch):
    """Money/billing invariant: a used grant's holds go, its usage events stay as
    financial records with the grant account as their parent, and the claim stays."""
    from decimal import Decimal

    import psycopg
    from psycopg.rows import dict_row

    from leaf_platform import studio_byok, studio_credits
    from leaf_platform import studio_free_grants as grants

    monkeypatch.setattr(studio_byok, "fingerprint_hmac_key", lambda: b"free-grant-test-key-" * 2)
    org = make_org(name="Used free grant")
    subject = f"auth0|used-{uuid.uuid4().hex}"
    trial_id = grants.principal(org.org_id).id

    def turn(conn):
        hold = grants.reserve_grant_turn(conn, org.org_id, turn_ref=f"t-{uuid.uuid4().hex}",
                                         cap_usd=Decimal("0.50"), daily_cap_usd=Decimal("999999"))
        assert isinstance(hold, studio_credits.Hold), hold
        return hold

    with psycopg.connect(db.get_database_url(), row_factory=dict_row) as conn:
        assert grants.ensure_free_grant(conn, org.org_id, subject) == Decimal("1")
        for outcome, cost in (("metered", Decimal("0.031")), ("no_model", None)):
            grants.settle_grant_turn(conn, turn(conn).hold_id, outcome=outcome, cost_usd=cost)
        turn(conn)  # left open
    assert _credit_rows("org", trial_id) == {
        "studio_credit_accounts": 1, "studio_credit_holds": 3, "studio_usage_events": 2}

    steps = _steps(_offboard(org.org_id))

    assert steps["credit_state_delete"]["status"] == "completed"
    assert steps["credit_state_delete"]["detail"] == "accounts_kept_as_usage_ledger_parent=1"
    assert _credit_rows("org", trial_id) == {
        "studio_credit_accounts": 1, "studio_credit_holds": 0, "studio_usage_events": 2}
    claims = _rows("SELECT org_id FROM studio_free_grant_claims WHERE identity_hmac = %s",
                   (grants.identity_hmac(subject),))
    assert [row["org_id"] for row in claims] == [org.org_id]
    with psycopg.connect(db.get_database_url(), row_factory=dict_row) as conn:
        assert grants.ensure_free_grant(conn, uuid.uuid4(), subject) == Decimal("0")


def test_offboard_removes_the_free_grant_waitlist_row_and_keeps_the_claim(make_org,
                                                                          monkeypatch):
    """Data invariant: the org's waitlist row (it holds the Auth0 subject) goes; the
    anti-farming claim stays; another org's queued row is untouched."""
    from decimal import Decimal

    import psycopg
    from psycopg.rows import dict_row

    from leaf_platform import studio_byok
    from leaf_platform import studio_free_grants as grants

    monkeypatch.setattr(studio_byok, "fingerprint_hmac_key", lambda: b"free-grant-test-key-" * 2)
    monkeypatch.setattr(grants, "DAILY_CAP_KEY", f"offboard-{uuid.uuid4().hex}")
    org_b, org_a = make_org(name="Purge waitlist"), make_org(name="Keep waitlist")
    tag = uuid.uuid4().hex
    subject = f"auth0|waitlist-{tag}"
    ours = [org_a.org_id, org_b.org_id]
    try:
        with psycopg.connect(db.get_database_url(), row_factory=dict_row) as conn:
            conn.execute("DELETE FROM studio_free_grant_waitlist WHERE admitted_at IS NULL")
            conn.commit()
            for org, who in ((org_b, subject), (org_a, f"auth0|waitlist-keep-{tag}")):
                admission = grants.admit_or_queue(conn, org.org_id, who,
                                                  daily_cap_usd=Decimal("0.5"))
                assert admission.state == "waitlisted"
            # FIFO: one slot of headroom admits org_b (claim + account) only.
            assert grants.admit_waitlisted(conn, daily_cap_usd=Decimal("1.5")) == 1

        steps = _steps(_offboard(org_b.org_id))

        assert steps["credit_state_delete"]["status"] == "completed"
        assert _rows("SELECT org_id FROM studio_free_grant_waitlist WHERE org_id = ANY(%s)",
                     (ours,)) == [{"org_id": org_a.org_id}]
        claims = _rows("SELECT org_id FROM studio_free_grant_claims WHERE identity_hmac = %s",
                       (grants.identity_hmac(subject),))
        assert [row["org_id"] for row in claims] == [org_b.org_id]
    finally:
        with db.cursor() as cur:
            cur.execute("DELETE FROM studio_free_grant_waitlist WHERE org_id = ANY(%s)", (ours,))


def test_offboard_route_returns_steps_and_retained_records(make_org, client, efs, monkeypatch):
    monkeypatch.setenv("PLATFORM_ADMIN_TOKEN", "offboard-test-token")
    org = make_org(name="Route org")
    assert client.delete(f"/api/orgs/{org.org_id}",
                         headers={"X-Admin-Token": "wrong"}).status_code == 403
    assert _org_row(org.org_id)["status"] == "active"
    response = client.delete(f"/api/orgs/{org.org_id}",
                             headers={"X-Admin-Token": "offboard-test-token"})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "deleted"
    assert [step["step"] for step in body["steps"]] == STEP_NAMES
    assert not [step for step in body["steps"] if step["status"] == "failed"]
    assert body["retained_records"] == list(RETAINED_RECORDS)


_DELETION = "/api/studio/account/deletion"
_CONFIRM = {"confirm_email": "Owner@example.test"}


def test_account_deletion_closed_before_auth(client, monkeypatch):
    monkeypatch.setenv("LEAF_RUNTIME_ENV", "staging")
    monkeypatch.delenv("STUDIO_ACCOUNT_DELETION", raising=False)
    assert client.get(_DELETION).status_code == 404
    assert client.post(_DELETION, json=_CONFIRM).status_code == 404
    assert client.delete(_DELETION).status_code == 404


@pytest.fixture
def account_actor(monkeypatch):
    from types import SimpleNamespace
    from leaf_platform import deps

    claims = {}
    monkeypatch.setenv("STUDIO_ACCOUNT_DELETION", "1")
    monkeypatch.setenv("LEAF_AUTH_LIVE", "1")
    monkeypatch.setattr(deps, "_server_auth", lambda: SimpleNamespace(
        verify_platform_token=lambda value: claims[value]))

    def create(org_id, role="owner", user=None):
        subject = f"auth0|{uuid.uuid4()}"
        token = f"Bearer {uuid.uuid4()}"
        binding = store.create_identity_binding(org_id, "auth0", subject, user, role=role)
        claims[token] = {"sub": subject, "email": "owner@example.test", "email_verified": True}
        return binding, {"Authorization": token, "Idempotency-Key": "same-key"}

    return create


def test_account_deletion_scoped_replay_and_cancel(make_org, client, account_actor):
    org = make_org().org_id
    owner, headers = account_actor(org)
    _, foreign = account_actor(make_org().org_id, user=owner.platform_user_id)
    assert client.post(_DELETION, headers=headers,
                       json={"confirm_email": "wrong@example.test"}).status_code == 422
    assert client.post(_DELETION, headers={"Authorization": headers["Authorization"]},
                       json=_CONFIRM).status_code == 422
    assert client.get(_DELETION, headers=headers).status_code == 404
    first = client.post(_DELETION, headers=headers, json=_CONFIRM)
    assert first.status_code == 200, first.text
    assert first.json()["status"] == "scheduled"
    assert client.post(_DELETION, headers=headers, json=_CONFIRM).json() == first.json()
    _, peer = account_actor(org, role="editor")
    for other in (foreign, peer):
        assert client.get(_DELETION, headers=other).status_code == 404
        assert client.delete(_DELETION, headers=other).status_code == 404
    assert client.get(_DELETION, headers=headers).json() == first.json()
    assert client.delete(_DELETION, headers=headers).json() == {"status": "cancelled"}
    assert client.get(_DELETION, headers=headers).status_code == 404
    assert client.delete(_DELETION, headers=headers).status_code == 404
    assert client.post(_DELETION, headers=headers, json=_CONFIRM).status_code == 409


def _seed_link_device(tenant, subject, public_key=None):
    """One LocalLink device (0144) with one seen nonce. -> (device_id, public_key)."""
    import base64

    device = uuid.uuid4()
    public_key = public_key or base64.urlsafe_b64encode(os.urandom(32)).rstrip(b"=").decode()
    _exec("INSERT INTO link_devices (device_id, tenant_id, owner_subject, public_key, label, "
          "platform, link_version, link_api, created_at, last_seen) VALUES "
          "(%s, %s, %s, %s, 'Laptop', 'darwin', '1.0.0', 'v1', now(), now())",
          (device, str(tenant), subject, public_key))
    _exec("INSERT INTO link_device_nonces (device_id, nonce, seen_at) VALUES (%s, %s, now())",
          (device, uuid.uuid4().hex))
    return device, public_key


def _seed_local_usage(principal, device):
    _exec("INSERT INTO studio_local_usage_events (event_id, principal_kind, principal_id, "
          "turn_ref, provider, device_id, model, duration_ms, outcome) VALUES "
          "(%s, 'org', %s, %s, 'local_device', %s, 'local-model', 10, 'completed')",
          (uuid.uuid4(), str(principal), f"t-{uuid.uuid4().hex}", device))


def _seed_browser_session(subject):
    session = uuid.uuid4()
    _exec("INSERT INTO service_browser_sessions "
          "(binding_id, secret_hash, sealed_token, subject, environment, origin, expires_at) "
          "VALUES (%s, %s, 'sealed', %s, 'staging', 'https://platform-staging.leafdesign.ai', "
          "now() + interval '5 minutes')", (session, session.hex * 2, subject))
    return session


def _revoked(sessions):
    return {row["binding_id"] for row in _rows(
        "SELECT binding_id FROM service_browser_sessions WHERE binding_id = ANY(%s) "
        "AND revoked_at IS NOT NULL", (list(sessions),))}


def _devices(devices):
    return {row["device_id"]: row["revoked_at"] is not None for row in _rows(
        "SELECT device_id, revoked_at FROM link_devices WHERE device_id = ANY(%s)",
        (list(devices),))}


def _nonces(devices):
    return _rows("SELECT COUNT(*) AS n FROM link_device_nonces WHERE device_id = ANY(%s)",
                 (list(devices),))[0]["n"]


def test_account_deletion_preserves_shared_workspace(make_org, client, account_actor):
    from leaf_platform.studio_account_api import purge_due_deletions

    org = make_org().org_id
    owner, headers = account_actor(org)
    editor, other = account_actor(org, role="editor")
    _seed_byok(org)
    _seed_workspace_credentials(org)
    mine, _ = _seed_link_device(org, editor.external_subject)
    kept, _ = _seed_link_device(org, owner.external_subject)
    editor_session = _seed_browser_session(editor.external_subject)
    owner_session = _seed_browser_session(owner.external_subject)
    assert client.post(_DELETION, headers=headers, json=_CONFIRM).status_code == 409
    assert client.post(_DELETION, headers=other, json=_CONFIRM).status_code == 200
    late = _seed_browser_session(editor.external_subject)  # signed in again during grace
    _exec("UPDATE studio_account_deletions SET purge_after = now() WHERE org_id = %s", (org,))
    purge_due_deletions(org)
    assert store.active_identity_role(org, editor.binding_id) is None
    assert store.active_identity_role(org, owner.binding_id) == "owner"
    assert _count("studio_byok_keys", org) == _count("studio_openrouter_keys", org) == 1
    # Only the departing member's access goes; the owner's devices and sessions stay.
    assert _devices([mine, kept]) == {kept: False}
    assert _nonces([mine]) == 0 and _nonces([kept]) == 1
    assert _revoked([editor_session, late, owner_session]) == {editor_session, late}


def test_account_deletion_purge_rechecks_ownership_and_retries_safely(
        make_org, client, account_actor, efs, monkeypatch):
    from leaf_platform import studio_account_api as account

    solo, changed = make_org().org_id, make_org().org_id
    owner, headers = account_actor(solo)
    other, foreign = account_actor(changed)
    _seed_byok(solo)
    _seed_workspace_credentials(solo)
    sessions = [_seed_browser_session(subject) for subject in (
        owner.external_subject, owner.external_subject, other.external_subject)]
    device, public_key = _seed_link_device(solo, owner.external_subject)
    bystander, _ = _seed_link_device(changed, other.external_subject)
    _seed_local_usage(solo, device)
    _seed_local_usage(changed, bystander)
    challenge = uuid.uuid4()
    _exec("INSERT INTO service_login_challenges (id, nonce_hash, environment, origin, expires_at, "
          "approved_at, sealed_token, subject, token_expires_at) VALUES (%s, %s, 'staging', "
          "'https://platform-staging.leafdesign.ai', now() + interval '5 minutes', now(), "
          "'sealed', %s, now() + interval '1 hour')",
          (challenge, challenge.hex * 2, owner.external_subject))

    from fastapi import Request

    def current_session(request: Request):
        request.state.service_browser_session = {
            "binding_id": sessions[0], "subject": owner.external_subject}
        return account._actor(request, request.headers["authorization"], None)

    monkeypatch.setitem(client.app.dependency_overrides, account._actor, current_session)
    assert client.post(_DELETION, headers=headers, json=_CONFIRM).status_code == 200
    assert _count("studio_byok_keys", solo) == _count("studio_openrouter_keys", solo) == 0
    # Scheduling keeps the current session, revokes its siblings, expires the
    # pending sign-in and revokes (but keeps) the user's LocalLink devices.
    assert _revoked(sessions) == {sessions[1]}
    assert _rows("SELECT expires_at <= clock_timestamp() AS expired FROM "
                 "service_login_challenges WHERE id = %s", (challenge,)) == [{"expired": True}]
    assert _devices([device, bystander]) == {device: True, bystander: False}
    assert client.post(_DELETION, headers=foreign, json=_CONFIRM).status_code == 200
    account_actor(changed, role="editor")
    calls = []

    def tracked(org_id, **kwargs):
        calls.append(org_id)
        return offboard_org(org_id, **kwargs)

    monkeypatch.setattr(account.offboard, "offboard_org", tracked)
    account.purge_due_deletions(solo)
    assert calls == []
    _exec("UPDATE studio_account_deletions SET purge_after = now() WHERE org_id = ANY(%s)",
          ([solo, changed],))
    account.purge_due_deletions(solo)
    account.purge_due_deletions(changed)
    account.purge_due_deletions(solo)
    assert calls == [solo]
    assert _org_row(solo)["status"] == "deleted"
    assert _org_row(changed)["status"] == "active"
    # The purge revokes the session scheduling kept, deletes the devices and their
    # nonces (freeing the public key) and the $0 LocalLink rows; bystanders stay.
    assert _revoked(sessions) == set(sessions)
    assert _devices([device, bystander]) == {bystander: True}
    assert _nonces([device]) == 0 and _nonces([bystander]) == 1
    assert _rows("SELECT principal_id FROM studio_local_usage_events WHERE principal_id = ANY(%s)",
                 ([str(solo), str(changed)],)) == [{"principal_id": str(changed)}]
    reused, _ = _seed_link_device(make_org().org_id, "auth0|new-owner", public_key)
    assert _devices([reused]) == {reused: False}


_STRIPE_KEY = "sk_test_unitkey0123456789"
_WEBHOOK_SECRET = "whsec_unit_test_secret"


class _LiveSubscriptionStripe:
    """Answers the pre-transaction subscription read a webhook makes; refuses all else."""

    def __init__(self, customer):
        self.customer = customer
        self.calls = []

    def __call__(self, method, url, *, headers, timeout, data=None, params=None,
                 allow_redirects=True):
        from types import SimpleNamespace

        self.calls.append((method, url))
        assert method == "GET" and "/v1/subscriptions/" in url, url
        sub = url.rsplit("/", 1)[1]
        body = {"id": sub, "object": "subscription", "status": "active",
                "customer": self.customer, "default_payment_method": None,
                "latest_invoice": {"id": f"in_{sub}", "status": "paid", "amount_due": 999}}
        return SimpleNamespace(status_code=200, json=lambda: body)


def _webhook(kind, obj, http):
    import hashlib
    import hmac
    import json
    import time

    import psycopg
    from psycopg.rows import dict_row

    raw = json.dumps({"id": f"evt_{uuid.uuid4().hex}", "object": "event", "type": kind,
                      "data": {"object": obj}}, separators=(",", ":")).encode()
    ts = int(time.time())
    header = f"t={ts},v1=" + hmac.new(_WEBHOOK_SECRET.encode(), f"{ts}.".encode() + raw,
                                      hashlib.sha256).hexdigest()
    with psycopg.connect(db.get_database_url(), row_factory=dict_row) as conn:
        return studio_stripe.handle_webhook_event(conn, raw, header, http=http,
                                                  webhook_secret=_WEBHOOK_SECRET,
                                                  api_key=_STRIPE_KEY)


def test_account_deletion_gates_on_billing_locks_and_retains_settled_ledger(
        make_org, client, account_actor, efs, monkeypatch):
    """Money invariant: no purge while billing can still move (a checkout, past_due,
    an unsettled window, an open hold or unbilled usage); a settled ledger is kept,
    the account is closed for checkout, and late webhooks never revive it."""
    import psycopg
    from psycopg.rows import dict_row

    from leaf_platform import studio_account_api as account
    from leaf_platform import studio_legal

    org = make_org().org_id
    _, headers = account_actor(org)
    principal, tag = str(org), uuid.uuid4().hex
    customer, sub = f"cus_{tag}", f"sub_{tag}"
    _exec("INSERT INTO studio_accounts (org_id, plan, status, stripe_customer, "
          "stripe_subscription_id) VALUES (%s, 'studio_usage', 'active', %s, %s)",
          (org, customer, sub))
    _credit_account("org", principal)
    pending, failed = f"{org}:w-pending", f"{org}:w-failed"
    hold = uuid.uuid4()
    usage = uuid.uuid4()
    # (block, settle) pairs. Settling a window moves it to paid or forgiven.
    blockers = {
        "checkout_attempt": (
            "UPDATE studio_accounts SET checkout_attempt = 'attempt', checkout_digest = 'd', "
            "checkout_expires = 1, checkout_unresolved = 1 WHERE org_id = %(org)s",
            "UPDATE studio_accounts SET checkout_attempt = NULL, checkout_digest = NULL, "
            "checkout_expires = NULL, checkout_unresolved = 0 WHERE org_id = %(org)s"),
        "past_due": (
            "UPDATE studio_accounts SET status = 'past_due' WHERE org_id = %(org)s",
            "UPDATE studio_accounts SET status = 'active' WHERE org_id = %(org)s"),
        "pending_window": (
            "INSERT INTO studio_usage_invoices (invoice_window_id, org_id, amount_usd, status) "
            "VALUES (%(pending)s, %(org)s, 1.5, 'pending')",
            "UPDATE studio_usage_invoices SET status = 'paid', paid_at = now() "
            "WHERE invoice_window_id = %(pending)s"),
        "failed_window": (
            "INSERT INTO studio_usage_invoices (invoice_window_id, org_id, amount_usd, status) "
            "VALUES (%(failed)s, %(org)s, 2.5, 'failed')",
            "UPDATE studio_usage_invoices SET status = 'forgiven' "
            "WHERE invoice_window_id = %(failed)s"),
        "open_hold": (
            "INSERT INTO studio_credit_holds (hold_id, principal_kind, principal_id, turn_ref, "
            "amount_usd, payer) VALUES (%(hold)s, 'org', %(principal)s, %(hold_ref)s, 0.25, "
            "'leaf_usage')",
            "UPDATE studio_credit_holds SET settled_at = now(), settled_usd = 0.25 "
            "WHERE hold_id = %(hold)s"),
        "unbilled_usage": (
            "INSERT INTO studio_usage_events (event_id, principal_kind, principal_id, turn_ref, "
            "usd, source, payer) VALUES (%(usage)s, 'org', %(principal)s, %(usage_ref)s, 1.5, "
            "'turn_usage', 'leaf_usage')",
            "UPDATE studio_usage_events SET invoiced_window_id = %(pending)s "
            "WHERE event_id = %(usage)s"),
    }
    params = {"org": org, "principal": principal, "pending": pending, "failed": failed,
              "hold": hold, "hold_ref": f"t-{hold.hex}", "usage": usage,
              "usage_ref": f"t-{usage.hex}"}
    undo = {
        "checkout_attempt": blockers["checkout_attempt"][0],
        "past_due": blockers["past_due"][0],
        "pending_window": "UPDATE studio_usage_invoices SET status = 'pending' "
                          "WHERE invoice_window_id = %(pending)s",
        "failed_window": "UPDATE studio_usage_invoices SET status = 'failed' "
                         "WHERE invoice_window_id = %(failed)s",
        "open_hold": "UPDATE studio_credit_holds SET settled_at = NULL, settled_usd = NULL "
                     "WHERE hold_id = %(hold)s",
        "unbilled_usage": "UPDATE studio_usage_events SET invoiced_window_id = NULL "
                          "WHERE event_id = %(usage)s",
    }

    def receipt():
        return [row["status"] for row in _rows(
            "SELECT status FROM studio_account_deletions WHERE org_id = %s", (org,))]

    # 1. Each lock alone refuses scheduling with 409 and writes no receipt.
    for name, (block, settle) in blockers.items():
        _exec(block, params)
        response = client.post(_DELETION, headers=headers, json=_CONFIRM)
        assert response.status_code == 409, name
        assert "billing" in response.json()["detail"], name
        assert receipt() == [], name
        _exec(settle, params)
    assert client.post(_DELETION, headers=headers, json=_CONFIRM).status_code == 200

    # 2. A scheduled purge refuses a new checkout before any Stripe call.
    monkeypatch.setenv(studio_stripe.PRICE_ENV["studio_usage"], "price_usage_test")
    monkeypatch.setenv(studio_stripe.ALLOWED_ORIGINS_ENV, "https://studio.leafautomation.ai")
    monkeypatch.delenv(studio_legal.TERMS_VERSION_ENV, raising=False)
    monkeypatch.delenv(studio_legal.PRIVACY_VERSION_ENV, raising=False)
    refused = []
    with psycopg.connect(db.get_database_url(), row_factory=dict_row) as conn:
        with pytest.raises(studio_stripe.SubscriptionConflict, match="scheduled for deletion"):
            studio_stripe.create_checkout_session(
                conn, org, "studio_usage", success_url="https://studio.leafautomation.ai/done",
                cancel_url="https://studio.leafautomation.ai/billing", terms_accepted=True,
                auto_renew_accepted=True, http=lambda *a, **k: refused.append(a),
                api_key=_STRIPE_KEY)
    assert refused == []

    # 3. A lock that appears during the grace period defers the purge, scheduled or
    # mid-purge, without cancelling the receipt or touching a billing row.
    calls = []

    def tracked(org_id, **kwargs):
        calls.append(org_id)
        kwargs["stripe_cancel_hook"] = lambda _org: {
            "step": "stripe_subscription_cancel", "status": "completed", "count": 1,
            "detail": sub}
        return offboard_org(org_id, **kwargs)

    monkeypatch.setattr(account.offboard, "offboard_org", tracked)
    _exec("UPDATE studio_account_deletions SET purge_after = now() WHERE org_id = %s", (org,))
    ledger = ("SELECT (SELECT COUNT(*) FROM studio_usage_invoices WHERE org_id = %(org)s) AS w, "
              "(SELECT COUNT(*) FROM studio_usage_events WHERE principal_id = %(principal)s) "
              "AS e, (SELECT COUNT(*) FROM studio_credit_holds WHERE principal_id = "
              "%(principal)s) AS h")
    before = _rows(ledger, params)
    for stage in ("scheduled", "purging"):
        _exec("UPDATE studio_account_deletions SET status = %s WHERE org_id = %s", (stage, org))
        for name in blockers:
            _exec(undo[name], params)
            assert account.purge_due_deletions(org) == 0, (stage, name)
            assert receipt() == [stage], (stage, name)
            assert _org_row(org)["status"] == "active", (stage, name)
            assert _rows(ledger, params) == before, (stage, name)
            _exec(blockers[name][1], params)
    assert calls == []

    # 4. Settled (paid, forgiven) windows let the purge finish. The ledger stays;
    # the kept account row holds no Stripe id or checkout state and is canceled.
    assert account.purge_due_deletions(org) == 1
    assert calls == [org] and receipt() == ["purged"]
    assert _org_row(org)["status"] == "deleted"
    windows = {row["invoice_window_id"]: row["status"] for row in _rows(
        "SELECT invoice_window_id, status FROM studio_usage_invoices WHERE org_id = %s", (org,))}
    assert windows == {pending: "paid", failed: "forgiven"}
    assert _rows("SELECT invoiced_window_id FROM studio_usage_events WHERE event_id = %s",
                 (usage,)) == [{"invoiced_window_id": pending}]
    closed = {"plan": "studio_usage", "status": "canceled", "stripe_customer": None,
              "stripe_subscription_id": None, "checkout_attempt": None,
              "checkout_digest": None, "checkout_expires": None, "checkout_session": None,
              "checkout_subscription": None, "checkout_unresolved": 0}
    account_sql = f"SELECT {', '.join(closed)} FROM studio_accounts WHERE org_id = %s"
    assert _rows(account_sql, (org,)) == [closed]

    # 5. Late webhooks for the tombstoned org neither recreate nor repopulate it.
    stripe = _LiveSubscriptionStripe(customer)
    meta = {"org_id": principal, "plan": "studio_usage"}
    session = {"object": "checkout.session", "mode": "subscription", "customer": customer,
               "subscription": sub, "payment_status": "paid", "metadata": meta}
    updated = {"id": sub, "object": "subscription", "customer": customer, "status": "active",
               "metadata": meta, "items": {"data": [{"price": {"id": "price_usage_test"},
                                                     "current_period_end": 2000000000}]}}
    for kind, obj in (("checkout.session.completed", session),
                      ("customer.subscription.updated", updated)):
        status, reply = _webhook(kind, obj, stripe)
        assert (status, reply.get("ignored")) == (200, True), (kind, reply)
    assert _rows(account_sql, (org,)) == [closed]
    assert _rows("SELECT COUNT(*) AS n FROM studio_accounts WHERE stripe_customer = %s",
                 (customer,)) == [{"n": 0}]

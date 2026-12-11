"""Phase 2 Slice P2-S1 tests: studio_direct session policy & project built_tools API.

Covers both allows AND denials (fail-closed) across:
  - migration 0124 + session_policy + session_annex
  - POST /api/sessions policy scoping & write-access enforcement
  - agent_gate._studio_direct_session, author_plan_mode, and gate() Steps 1-7
  - POST /internal/agent/gate server-derived studio_direct_scoped binding
  - turn_runner context_packet plan_mode propagation
  - platform/store.py + platform/api.py built_tools versioning, idempotency,
    activation, fallback, and strict org/project isolation.
"""
from __future__ import annotations

import importlib.util
import json
import sys
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

SERVER_DIR = Path(__file__).resolve().parent.parent
PROJECT_ROOT = SERVER_DIR.parent
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

import agent_gate  # noqa: E402
import agent_policy  # noqa: E402
import customization_flags  # noqa: E402
import deps  # noqa: E402
import entitlements  # noqa: E402
import platform_link  # noqa: E402
import project_execution_context  # noqa: E402
import session_annex  # noqa: E402
import session_policy  # noqa: E402
import session_store  # noqa: E402
import solar_project_context  # noqa: E402
import turn_runner  # noqa: E402
from routers import agent as agent_router  # noqa: E402
from routers import sessions as sessions_router  # noqa: E402


# --------------------------------------------------------------------------- #
# Helpers & fixtures
# --------------------------------------------------------------------------- #
def _load_platform_modules():
    """Import platform.{api,models,project_lifecycle,store} under leaf_platform."""
    if "leaf_platform" not in sys.modules:
        pkg_dir = PROJECT_ROOT / "platform"
        spec = importlib.util.spec_from_file_location(
            "leaf_platform",
            pkg_dir / "__init__.py",
            submodule_search_locations=[str(pkg_dir)],
        )
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        sys.modules["leaf_platform"] = mod
        spec.loader.exec_module(mod)
    import leaf_platform.api as platform_api  # noqa: PLC0415
    import leaf_platform.deps as platform_deps  # noqa: PLC0415
    import leaf_platform.models as platform_models  # noqa: PLC0415
    import leaf_platform.project_lifecycle as project_lifecycle  # noqa: PLC0415
    import leaf_platform.store as platform_store  # noqa: PLC0415
    return platform_api, platform_deps, platform_models, project_lifecycle, platform_store


@pytest.fixture
def isolated_policy_db(tmp_path, monkeypatch):
    """Point session_policy SQLite at a fresh per-test file."""
    monkeypatch.setenv("LEAF_SESSION_ANNEX_STORE", "legacy")
    monkeypatch.setattr(session_policy, "DB_PATH", tmp_path / "sessions.db")
    monkeypatch.setattr(session_policy, "_conn", None)
    yield tmp_path / "sessions.db"
    conn = session_policy._conn
    if conn is not None:
        conn.close()
    monkeypatch.setattr(session_policy, "_conn", None)


@pytest.fixture
def isolated_gate_env(tmp_path, monkeypatch, isolated_policy_db):
    """Isolate agent_gate file-backed state, kill switch, audit log, and rate limits."""
    monkeypatch.setenv("LEAF_AGENT_STORE", "legacy")
    monkeypatch.setenv("LEAF_AGENT_KILL_FILE", str(tmp_path / "agent.disabled"))
    monkeypatch.setenv("LEAF_AGENT_APPROVALS_DIR", str(tmp_path / "agent_approvals"))
    monkeypatch.setenv("LEAF_AGENT_GRANTS_FILE", str(tmp_path / "agent_session_grants.json"))
    monkeypatch.setenv("LEAF_AGENT_RATE_FILE", str(tmp_path / "agent_rate_state.json"))
    monkeypatch.setenv("LEAF_AGENT_AUDIT_FILE", str(tmp_path / "agent_audit.jsonl"))
    monkeypatch.delenv("LEAF_AGENT_KILL_SWITCH", raising=False)
    monkeypatch.delenv("LEAF_AGENT_KILL_SWITCH_REASON", raising=False)
    monkeypatch.delenv("LEAF_AGENT_TENANT_STATE_FILE", raising=False)
    monkeypatch.delenv("LEAF_AGENT_HIGH_RATE_EXEMPT_TENANTS", raising=False)
    audit_events: List[Dict[str, Any]] = []
    monkeypatch.setattr(agent_gate, "_audit_append", audit_events.append)
    monkeypatch.setattr(agent_gate, "_using_postgres", lambda: False)
    monkeypatch.setattr(agent_gate, "kill_switch_details", lambda: {"active": False, "reason": ""})
    monkeypatch.setattr(
        agent_policy, "load_tenant_state",
        lambda tenant_id, pg_store=None: {"agent_disabled": False, "overlay": {}},
    )
    monkeypatch.setattr(customization_flags, "plan_mode_enabled", lambda _tid: False)
    monkeypatch.setattr(customization_flags, "effective_plan_mode", lambda _tid, choice=None: bool(choice))
    return audit_events


def _full_caps() -> Dict[str, bool]:
    return {
        "converse": True,
        "run_read": True,
        "run_write": True,
        "build": True,
        "solve": True,
        "deploy": True,
        "platform_customize": True,
    }


def _frozen_binding(org_id: str, project_id: str, drawing_id: str, version_id: str) -> Dict[str, Any]:
    return {
        project_execution_context.KEY: {
            "schema": project_execution_context.SCHEMA,
            "organization_id": org_id,
            "project_id": project_id,
            "drawing_id": drawing_id,
            "input_version_id": version_id,
            "intake_sha256": "a" * 64,
        }
    }


# --------------------------------------------------------------------------- #
# 1. Migration 0124 + policy vocabulary
# --------------------------------------------------------------------------- #
def test_migration_0124_and_policy_vocabulary():
    assert "studio_direct" in session_policy.POLICIES
    assert session_policy.DEFAULT_POLICY == "confirm_all"
    assert session_policy.is_valid_policy("studio_direct") is True
    assert session_policy.is_valid_policy("confirm_all") is True
    assert session_policy.is_valid_policy("plan_first") is True
    assert session_policy.is_valid_policy("auto_approve_reads") is True
    assert session_policy.is_valid_policy("unrestricted") is False

    policy_col = next(c for c in session_annex.POLICIES_MANIFEST.column_constraints if c.name == "policy")
    assert "studio_direct" in policy_col.constraint_note

    mig_path = PROJECT_ROOT / "platform" / "migrations" / "0124_studio_direct_and_project_plugin.sql"
    assert mig_path.is_file()
    sql = mig_path.read_text(encoding="utf-8")
    assert "SET lock_timeout = '5s';" in sql
    assert sql.index("SET lock_timeout = '5s';") < sql.index("ALTER TABLE")
    assert "app_session_policies_policy_check" in sql
    assert "'studio_direct'" in sql
    assert "'confirm_all'" in sql and "'auto_approve_reads'" in sql and "'plan_first'" in sql
    assert "active_built_tool_id" in sql
    assert "REFERENCES built_tools(tool_id) ON DELETE SET NULL" in sql

    # Verify the repo's expand-contract migration gate passes with 0124 present.
    gate_spec = importlib.util.spec_from_file_location(
        "migration_expand_contract_gate",
        PROJECT_ROOT / "scripts" / "migration_expand_contract_gate.py",
    )
    assert gate_spec is not None and gate_spec.loader is not None
    gate_mod = importlib.util.module_from_spec(gate_spec)
    gate_spec.loader.exec_module(gate_mod)
    assert gate_mod.check_migrations(PROJECT_ROOT / "platform" / "migrations") == []


def test_session_policy_unknown_value_fails_closed(isolated_policy_db):
    session_policy.set_policy("s-1", "t-1", "studio_direct")
    assert session_policy.get_policy("s-1", "t-1") == "studio_direct"
    # Cross-tenant read degrades to confirm_all
    assert session_policy.get_policy("s-1", "t-other") == "confirm_all"
    # Corrupt value in storage degrades to confirm_all
    conn = session_policy._db()
    conn.execute("UPDATE session_policies SET policy = 'evil' WHERE session_id = 's-1'")
    conn.commit()
    assert session_policy.get_policy("s-1", "t-1") == "confirm_all"


# --------------------------------------------------------------------------- #
# 2. POST /api/sessions scoping & write-access enforcement
# --------------------------------------------------------------------------- #
def _sessions_client(monkeypatch, *, write_allowed: bool = True, recorded_write_flags: Optional[List[bool]] = None):
    org_id = str(uuid.uuid4())
    tenant = deps.TenantContext(org_id, org_id=org_id, subject="auth0|writer", tier="hosted_pro")
    created_sessions: Dict[str, Dict[str, Any]] = {}

    monkeypatch.setattr(sessions_router, "is_demo_context", lambda _t: False)
    monkeypatch.setattr(sessions_router.request_journal, "enabled", lambda: True)
    monkeypatch.setattr(
        sessions_router.request_journal, "active_counts",
        lambda *_a, **_kw: {"executing": 0, "queued": 0},
    )
    monkeypatch.setattr(
        sessions_router.instant_execution, "prepare_session",
        lambda *_a, **_kw: {"ready": False, "reason": "test"},
    )
    monkeypatch.setattr(
        sessions_router.drawing_access, "standalone_drawing_readable",
        lambda *_a, **_kw: True,
    )

    def fake_require_project_access(t, pid, *, write=False):
        if recorded_write_flags is not None:
            recorded_write_flags.append(bool(write))
        if write and not write_allowed:
            raise platform_link.ProjectSessionForbidden("read_only viewer")
        return org_id

    def fake_get_or_create(tid, drawing_id, model=None, *, org_id=None, project_id=None,
                           scope_kind=None, scope_handle=None):
        sid = f"sess-{tid}-{project_id or drawing_id}"
        row = {
            "session_id": sid,
            "tenant_id": tid,
            "drawing_id": drawing_id,
            "model": model,
            "org_id": org_id,
            "project_id": project_id,
            "scope_kind": scope_kind,
            "scope_handle": scope_handle,
            "status": "idle",
            "created_at": 1700000000.0,
        }
        created_sessions[sid] = row
        return row

    monkeypatch.setattr(sessions_router.platform_link, "require_project_access", fake_require_project_access)
    monkeypatch.setattr(sessions_router.session_store, "get_or_create_session", fake_get_or_create)

    app = FastAPI()
    app.include_router(sessions_router.router)
    app.dependency_overrides[deps.require_active_tenant] = lambda: tenant
    return TestClient(app), org_id, created_sessions


def test_create_session_studio_direct_denials(monkeypatch, isolated_policy_db):
    pid = str(uuid.uuid4())
    write_flags: List[bool] = []
    client, _org_id, _ = _sessions_client(monkeypatch, write_allowed=True, recorded_write_flags=write_flags)

    # 1. Standalone drawing session -> 400 BAD_PARAMS
    r = client.post("/api/sessions", json={"drawing_id": "dwg-1", "policy": "studio_direct"})
    assert r.status_code == 400, r.text
    assert r.json()["error"]["error_code"] == "BAD_PARAMS"

    # 2. Drawing scope -> 400 BAD_PARAMS
    r = client.post("/api/sessions", json={
        "drawing_id": "dwg-1",
        "scope": {"kind": "drawing", "handle": "dwg-1"},
        "policy": "studio_direct",
    })
    assert r.status_code == 400, r.text

    # 3. project_id without scope.kind == "project" -> 400 BAD_PARAMS
    r = client.post("/api/sessions", json={
        "drawing_id": "dwg-1",
        "project_id": pid,
        "policy": "studio_direct",
    })
    assert r.status_code == 400, r.text

    # 4. project_id with entity scope -> 400 BAD_PARAMS
    r = client.post("/api/sessions", json={
        "drawing_id": "dwg-1",
        "project_id": pid,
        "scope": {"kind": "entity", "handle": "ent-1"},
        "policy": "studio_direct",
    })
    assert r.status_code == 400, r.text
    # None of the 4 rejected calls even reached require_project_access
    assert write_flags == []

    # 5. Read-only project viewer -> 403 forbidden (write=True enforced)
    ro_flags: List[bool] = []
    ro_client, _org_id, _ = _sessions_client(monkeypatch, write_allowed=False, recorded_write_flags=ro_flags)
    r = ro_client.post("/api/sessions", json={
        "project_id": pid,
        "scope": {"kind": "project", "handle": pid},
        "policy": "studio_direct",
    })
    assert r.status_code == 403, r.text
    assert ro_flags == [True]


def test_create_session_studio_direct_allow_and_legacy_policies_unchanged(monkeypatch, isolated_policy_db):
    pid = str(uuid.uuid4())
    write_flags: List[bool] = []
    client, org_id, _ = _sessions_client(monkeypatch, write_allowed=True, recorded_write_flags=write_flags)

    # Project-scoped studio_direct with write access succeeds
    r = client.post("/api/sessions", json={
        "project_id": pid,
        "scope": {"kind": "project", "handle": pid},
        "policy": "studio_direct",
    })
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["policy"] == "studio_direct"
    assert body["project_id"] == pid
    assert write_flags == [True]
    assert session_policy.get_policy(body["session_id"], org_id) == "studio_direct"

    # A writer CAN switch project session policy to confirm_all / plan_first (write=True)
    for pol in ("confirm_all", "plan_first"):
        resp = client.post("/api/sessions", json={
            "project_id": pid,
            "scope": {"kind": "project", "handle": pid},
            "policy": pol,
        })
        assert resp.status_code == 200, resp.text
        assert resp.json()["policy"] == pol
    assert write_flags == [True, True, True]

    # Read-only viewer can still attach to the project session WITHOUT changing policy (write=False)
    ro_flags: List[bool] = []
    ro_client, _org2, _ = _sessions_client(monkeypatch, write_allowed=False, recorded_write_flags=ro_flags)
    # Seed the existing project session in the read-only client's tenant with studio_direct
    existing_sid = f"sess-{_org2}-{pid}"
    session_policy.set_policy(existing_sid, _org2, "studio_direct")

    resp_attach = ro_client.post("/api/sessions", json={
        "project_id": pid,
        "scope": {"kind": "project", "handle": pid},
    })
    assert resp_attach.status_code == 200, resp_attach.text
    assert resp_attach.json()["policy"] == "studio_direct"
    assert ro_flags == [False]

    # Read-only viewer CANNOT switch an existing studio_direct project session to confirm_all or plan_first (write=True -> 403)
    for pol in ("confirm_all", "plan_first"):
        resp = ro_client.post("/api/sessions", json={
            "project_id": pid,
            "scope": {"kind": "project", "handle": pid},
            "policy": pol,
        })
        assert resp.status_code == 403, resp.text
    assert ro_flags == [False, True, True]
    assert session_policy.get_policy(existing_sid, _org2) == "studio_direct"


# --------------------------------------------------------------------------- #
# 3. agent_gate: _studio_direct_session, author_plan_mode, gate() allows/denials
# --------------------------------------------------------------------------- #
def test_studio_direct_session_helper_and_author_plan_mode_fail_closed(monkeypatch, isolated_gate_env):
    monkeypatch.setattr(customization_flags, "plan_mode_enabled", lambda _tid: True)
    monkeypatch.setattr(
        customization_flags, "effective_plan_mode",
        lambda _tid, choice=None: True if choice is None else bool(choice),
    )

    session_policy.set_policy("s-direct", "t1", "studio_direct")
    session_policy.set_policy("s-plan", "t1", "plan_first")
    session_policy.set_policy("s-confirm", "t1", "confirm_all")

    assert agent_gate._studio_direct_session("t1", "s-direct") is True
    assert agent_gate._studio_direct_session("t1", "s-plan") is False
    assert agent_gate._studio_direct_session("t1", "s-confirm") is False
    assert agent_gate._studio_direct_session("t1", None) is False
    assert agent_gate._studio_direct_session("t-other", "s-direct") is False

    # author_plan_mode returns False for studio_direct even with rollout enabled & turn_choice=None
    assert agent_gate.author_plan_mode("t1", "s-direct", None) is False
    assert agent_gate.author_plan_mode("t1", "s-direct", False) is False
    # plan_first and confirm_all remain unchanged
    assert agent_gate.author_plan_mode("t1", "s-plan", False) is True
    assert agent_gate.author_plan_mode("t1", "s-confirm", None) is True
    assert agent_gate.author_plan_mode("t1", "s-confirm", False) is False

    # Storage failure fails CLOSED: _studio_direct_session -> False, author_plan_mode -> True
    monkeypatch.setattr(
        session_policy, "get_policy",
        lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("db down")),
    )
    assert agent_gate._studio_direct_session("t1", "s-direct") is False
    assert agent_gate.author_plan_mode("t1", "s-direct", None) is True
    assert agent_gate.author_plan_mode("t1", "s-direct", False) is True


def test_gate_allows_four_allowlisted_actions_for_studio_direct(isolated_gate_env):
    session_policy.set_policy("s-direct", "t1", "studio_direct")
    caps = _full_caps()
    cases = [
        ("author_tool", {"description": "Highlight roof obstacles", "mode": "build"}),
        ("run_read_tool", {"tool": "count-by-layer", "dwg": "dwg-1"}),
        ("run_drawing_edit_tool", {"tool": "clean-layer", "dwg": "dwg-1"}),
        ("run_write_tool", {"tool": "obstacle-highlighter", "dwg": "dwg-1"}),
    ]
    for action, args in cases:
        res = agent_gate.gate(
            "t1", "harness-s", "turn-1", action, args, caps,
            policy_session_id="s-direct", studio_direct_scoped=True,
        )
        assert res["decision"] == "allow", f"{action}: {res}"
        assert res["reason"] == "allow_via_studio_direct", f"{action}: {res}"

    # Verify audit records carry policy_outcome == allow_via_studio_direct
    outcomes = [(ev["action"], ev.get("policy_outcome")) for ev in isolated_gate_env]
    assert outcomes == [(action, "allow_via_studio_direct") for action, _ in cases]


def test_gate_studio_direct_respects_catalog_field_and_tightening(tmp_path, monkeypatch, isolated_gate_env):
    # 1. Shipped catalog and hardcoded defaults declare studio_direct == "auto" only on the 4 actions
    shipped = agent_policy.load_policy()
    fallback = agent_policy.load_policy(tmp_path / "missing-policy.json")
    expected_sd = {"author_tool", "run_read_tool", "run_drawing_edit_tool", "run_write_tool"}
    for pol in (shipped, fallback):
        actual_sd = {name for name, act in pol.actions.items() if act.studio_direct == "auto"}
        assert actual_sd == expected_sd

    session_policy.set_policy("s-direct", "t1", "studio_direct")
    caps = _full_caps()

    # 2. Tenant overlay tightening run_drawing_edit_tool to always-confirm -> studio_direct gets confirmation
    monkeypatch.setattr(
        agent_policy, "load_tenant_state",
        lambda _tid, pg_store=None: {
            "agent_disabled": False,
            "overlay": {"run_drawing_edit_tool": {"policy": "always-confirm"}},
        },
    )
    res_tight = agent_gate.gate(
        "t1", "harness-s", "turn-1", "run_drawing_edit_tool",
        {"tool": "clean-layer", "dwg": "dwg-1"}, caps,
        policy_session_id="s-direct", studio_direct_scoped=True,
    )
    assert res_tight["decision"] == "awaiting_approval", res_tight
    assert res_tight["policy"] == "always-confirm"

    # Reset tenant overlay
    monkeypatch.setattr(
        agent_policy, "load_tenant_state",
        lambda _tid, pg_store=None: {"agent_disabled": False, "overlay": {}},
    )

    # 3. Tier override tightening run_read_tool to always-confirm -> studio_direct gets confirmation
    raw_catalog = json.loads((SERVER_DIR / "agent_policy.json").read_text(encoding="utf-8"))
    raw_catalog["tier_overrides"] = {"strict_tier": {"run_read_tool": {"policy": "always-confirm"}}}
    # Also test an action without studio_direct field (strip from author_tool) and unknown value (on run_write_tool)
    raw_catalog["actions"]["author_tool"].pop("studio_direct", None)
    raw_catalog["actions"]["run_write_tool"]["studio_direct"] = "unknown_mode"
    custom_policy = tmp_path / "custom_agent_policy.json"
    custom_policy.write_text(json.dumps(raw_catalog), encoding="utf-8")
    monkeypatch.setenv("LEAF_AGENT_POLICY_FILE", str(custom_policy))

    res_tier = agent_gate.gate(
        "t1", "harness-s", "turn-2", "run_read_tool",
        {"tool": "count-by-layer", "dwg": "dwg-1"}, caps,
        tier="strict_tier", policy_session_id="s-direct", studio_direct_scoped=True,
    )
    assert res_tier["decision"] == "awaiting_approval", res_tier

    # 4. Action without studio_direct catalog field -> confirmation
    res_missing = agent_gate.gate(
        "t1", "harness-s", "turn-3", "author_tool",
        {"description": "Highlight obstacles", "mode": "build"}, caps,
        policy_session_id="s-direct", studio_direct_scoped=True,
    )
    assert res_missing["decision"] == "awaiting_approval", res_missing

    # 5. Action with unknown studio_direct catalog value -> confirmation
    res_unknown = agent_gate.gate(
        "t1", "harness-s", "turn-4", "run_write_tool",
        {"tool": "obstacle-highlighter", "dwg": "dwg-1"}, caps,
        policy_session_id="s-direct", studio_direct_scoped=True,
    )
    assert res_unknown["decision"] == "awaiting_approval", res_unknown

    # 6. Non-string studio_direct value fails closed with PolicyError
    raw_catalog["actions"]["run_write_tool"]["studio_direct"] = True
    bad_policy = tmp_path / "bad_agent_policy.json"
    bad_policy.write_text(json.dumps(raw_catalog), encoding="utf-8")
    with pytest.raises(agent_policy.PolicyError):
        agent_policy.load_policy(bad_policy)


def test_gate_studio_direct_refused_on_tenant_policy_key_or_tier_policy_change(
    tmp_path, monkeypatch, isolated_gate_env,
):
    session_policy.set_policy("s-direct", "t1", "studio_direct")
    caps = _full_caps()

    # 1. Tenant overlay {run_write_tool: {policy: always-confirm}} -> confirmation required
    #    (tenant opts out of the studio_direct waiver even though base policy is already always-confirm)
    monkeypatch.setattr(
        agent_policy, "load_tenant_state",
        lambda _tid, pg_store=None: {
            "agent_disabled": False,
            "overlay": {"run_write_tool": {"policy": "always-confirm"}},
        },
    )
    res_opt_out = agent_gate.gate(
        "t1", "harness-s", "turn-opt-out", "run_write_tool",
        {"tool": "obstacle-highlighter", "dwg": "dwg-1"}, caps,
        policy_session_id="s-direct", studio_direct_scoped=True,
    )
    assert res_opt_out["decision"] == "awaiting_approval", res_opt_out
    assert res_opt_out["policy"] == "always-confirm"

    # 2. Tenant overlay carrying any policy key on an auto action (run_read_tool: {policy: auto})
    #    refuses the studio_direct shortcut (falls through to ordinary auto -> reason == "allow")
    monkeypatch.setattr(
        agent_policy, "load_tenant_state",
        lambda _tid, pg_store=None: {
            "agent_disabled": False,
            "overlay": {"run_read_tool": {"policy": "auto"}},
        },
    )
    res_auto_overlay = agent_gate.gate(
        "t1", "harness-s", "turn-auto-overlay", "run_read_tool",
        {"tool": "count-by-layer", "dwg": "dwg-1"}, caps,
        policy_session_id="s-direct", studio_direct_scoped=True,
    )
    assert res_auto_overlay["decision"] == "allow", res_auto_overlay
    assert res_auto_overlay["reason"] == "allow"

    # 3. Tenant overlay without a policy key ({run_write_tool: {enabled: True}}) keeps studio_direct
    monkeypatch.setattr(
        agent_policy, "load_tenant_state",
        lambda _tid, pg_store=None: {
            "agent_disabled": False,
            "overlay": {"run_write_tool": {"enabled": True}},
        },
    )
    res_enabled_only = agent_gate.gate(
        "t1", "harness-s", "turn-enabled-only", "run_write_tool",
        {"tool": "obstacle-highlighter", "dwg": "dwg-1"}, caps,
        policy_session_id="s-direct", studio_direct_scoped=True,
    )
    assert res_enabled_only["decision"] == "allow", res_enabled_only
    assert res_enabled_only["reason"] == "allow_via_studio_direct"

    # 4. Tier loosens author_tool to confirm-once + tenant overlay sets always-confirm -> confirmation required
    raw_catalog = json.loads((SERVER_DIR / "agent_policy.json").read_text(encoding="utf-8"))
    raw_catalog["tier_overrides"] = {
        "looser_tier": {"author_tool": {"policy": "confirm-once"}},
        "same_policy_tier": {"author_tool": {"policy": "always-confirm"}},
    }
    custom_policy = tmp_path / "tier_loosen_policy.json"
    custom_policy.write_text(json.dumps(raw_catalog), encoding="utf-8")
    monkeypatch.setenv("LEAF_AGENT_POLICY_FILE", str(custom_policy))

    monkeypatch.setattr(
        agent_policy, "load_tenant_state",
        lambda _tid, pg_store=None: {
            "agent_disabled": False,
            "overlay": {"author_tool": {"policy": "always-confirm"}},
        },
    )
    res_loosen_plus_overlay = agent_gate.gate(
        "t1", "harness-s", "turn-loosen-overlay", "author_tool",
        {"description": "Highlight obstacles", "mode": "build"}, caps,
        tier="looser_tier", policy_session_id="s-direct", studio_direct_scoped=True,
    )
    assert res_loosen_plus_overlay["decision"] == "awaiting_approval", res_loosen_plus_overlay
    assert res_loosen_plus_overlay["policy"] == "always-confirm"

    # 5. Tier loosens author_tool to confirm-once alone (no tenant overlay) -> confirmation required
    monkeypatch.setattr(
        agent_policy, "load_tenant_state",
        lambda _tid, pg_store=None: {"agent_disabled": False, "overlay": {}},
    )
    res_loosen_only = agent_gate.gate(
        "t1", "harness-s", "turn-loosen-only", "author_tool",
        {"description": "Highlight obstacles", "mode": "build"}, caps,
        tier="looser_tier", policy_session_id="s-direct", studio_direct_scoped=True,
    )
    assert res_loosen_only["decision"] == "awaiting_approval", res_loosen_only
    assert res_loosen_only["policy"] == "confirm-once"

    # 6. Tier override with unchanged policy (always-confirm == base) keeps studio_direct
    res_same_tier = agent_gate.gate(
        "t1", "harness-s", "turn-same-tier", "author_tool",
        {"description": "Highlight obstacles", "mode": "build"}, caps,
        tier="same_policy_tier", policy_session_id="s-direct", studio_direct_scoped=True,
    )
    assert res_same_tier["decision"] == "allow", res_same_tier
    assert res_same_tier["reason"] == "allow_via_studio_direct"


def test_gate_studio_direct_denials_preserve_gates_1_to_6(monkeypatch, isolated_gate_env):
    session_policy.set_policy("s-direct", "t1", "studio_direct")
    caps = _full_caps()
    author_args = {"description": "Build tool", "mode": "build"}

    # Step 1: Global kill switch denies
    monkeypatch.setattr(
        agent_gate, "kill_switch_details",
        lambda: {"active": True, "reason": "emergency_stop"},
    )
    res = agent_gate.gate(
        "t1", "s-direct", "t-1", "author_tool", author_args, caps,
        policy_session_id="s-direct", studio_direct_scoped=True,
    )
    assert res["decision"] == "deny"
    assert res["reason"].startswith("kill_switch_active:")
    monkeypatch.setattr(agent_gate, "kill_switch_details", lambda: {"active": False, "reason": ""})

    # Step 1b: Per-tenant agent kill flag denies
    monkeypatch.setattr(
        agent_policy, "load_tenant_state",
        lambda _tid, pg_store=None: {"agent_disabled": True, "overlay": {}},
    )
    res = agent_gate.gate(
        "t1", "s-direct", "t-1", "author_tool", author_args, caps,
        policy_session_id="s-direct", studio_direct_scoped=True,
    )
    assert res["decision"] == "deny"
    assert res["reason"] == "tenant_agent_disabled"

    # Step 2: Tenant overlay disabling action denies
    monkeypatch.setattr(
        agent_policy, "load_tenant_state",
        lambda _tid, pg_store=None: {"agent_disabled": False, "overlay": {"author_tool": {"enabled": False}}},
    )
    res = agent_gate.gate(
        "t1", "s-direct", "t-1", "author_tool", author_args, caps,
        policy_session_id="s-direct", studio_direct_scoped=True,
    )
    assert res["decision"] == "deny"
    assert res["reason"] == "action_disabled"
    monkeypatch.setattr(
        agent_policy, "load_tenant_state",
        lambda _tid, pg_store=None: {"agent_disabled": False, "overlay": {}},
    )

    # Step 2b: Scope refusal denies
    res = agent_gate.gate(
        "t1", "s-direct", "t-1", "author_tool", author_args, caps,
        policy_session_id="s-direct", studio_direct_scoped=True,
        scope_refusal="entity_scope_mutation_unsupported: denied",
    )
    assert res["decision"] == "deny"
    assert res["reason"].startswith("entity_scope_mutation_unsupported")

    # Step 3: Args schema validation denies
    res = agent_gate.gate(
        "t1", "s-direct", "t-1", "author_tool", {"mode": "build"}, caps,
        policy_session_id="s-direct", studio_direct_scoped=True,
    )
    assert res["decision"] == "deny"
    assert res["reason"].startswith("invalid_args:")

    # Step 4: Missing entitlement denies
    no_build = dict(caps, build=False)
    res = agent_gate.gate(
        "t1", "s-direct", "t-1", "author_tool", author_args, no_build,
        policy_session_id="s-direct", studio_direct_scoped=True,
    )
    assert res["decision"] == "deny"
    assert "entitlement_required" in res["reason"]

    no_write = dict(caps, run_write=False)
    res = agent_gate.gate(
        "t1", "s-direct", "t-1", "run_write_tool", {"tool": "my-tool", "dwg": "dwg-1"}, no_write,
        policy_session_id="s-direct", studio_direct_scoped=True,
    )
    assert res["decision"] == "deny"
    assert "entitlement_required" in res["reason"]

    # Step 6: Rate limit exceeded denies (high bucket = 10/hr by default)
    pol = agent_policy.load_policy()
    high_cap = int(pol.rate_limits["high"])
    for i in range(high_cap):
        ok = agent_gate.gate(
            "t-rate", "s-direct", f"turn-{i}", "author_tool", author_args, caps,
            policy_session_id="s-direct", studio_direct_scoped=True,
        )
        # Note: t-rate doesn't have studio_direct policy set yet; set it first!
        assert ok["decision"] == "awaiting_approval"

    session_policy.set_policy("s-rate", "t-rate2", "studio_direct")
    for i in range(high_cap):
        ok = agent_gate.gate(
            "t-rate2", "s-rate", f"turn-{i}", "author_tool", author_args, caps,
            policy_session_id="s-rate", studio_direct_scoped=True,
        )
        assert ok["decision"] == "allow"
        assert ok["reason"] == "allow_via_studio_direct"
    denied = agent_gate.gate(
        "t-rate2", "s-rate", "turn-over", "author_tool", author_args, caps,
        policy_session_id="s-rate", studio_direct_scoped=True,
    )
    assert denied["decision"] == "deny"
    assert "rate_limit_exceeded" in denied["reason"]


def test_gate_studio_direct_never_bypasses_non_allowlisted_or_unscoped_or_storage_error(
    monkeypatch, isolated_gate_env,
):
    session_policy.set_policy("s-direct", "t1", "studio_direct")
    caps = _full_caps()

    # Non-allowlisted high-risk actions MUST stay awaiting_approval even when studio_direct_scoped=True
    # (customize_platform is stricter still: studio_direct == "deny", covered below).
    non_allowlisted = [
        ("register_tool", {
            "change_set_id": str(uuid.uuid4()),
            "staged_commit": "a" * 40,
            "catalog_digest": "b" * 64,
            "platform_release": "2026.12",
            "workspace_contract_digest": "c" * 64,
            "idempotency_key": "idem-1",
        }),
        ("run_solve_tool", {
            "tool": "solar-solver",
            "params": {},
            "dwg": "dwg-1",
            "catalog_digest": "a" * 64,
            "catalog_commit": "b" * 40,
            "effective_catalog_digest": "c" * 64,
            "tool_manifest_sha256": "d" * 64,
            "solve_context": {
                "schema": "leaf.project-solve-context.v1",
                "organization_id": str(uuid.uuid4()),
                "project_id": str(uuid.uuid4()),
                "drawing_id": str(uuid.uuid4()),
                "input_version_id": str(uuid.uuid4()),
                "intake_sha256": "e" * 64,
                "exchange_id": str(uuid.uuid4()),
                "solver_key": "solar",
            },
        }),
        ("import_project_original", {
            "material_id": str(uuid.uuid4()),
            "sha256": "a" * 64,
            "dataset_id": "ds-1",
            "dataset_version": 1,
            "field_count": 3,
            "record_pointer": "/items",
        }),
    ]
    for action, args in non_allowlisted:
        res = agent_gate.gate(
            "t1", "s-direct", "turn-1", action, args, caps,
            policy_session_id="s-direct", studio_direct_scoped=True,
        )
        assert res["decision"] != "allow", f"{action} must NEVER auto-allow: {res}"
        if res["decision"] == "deny":
            # Schema differences are fine as long as it never allowed; verify non-schema actions await approval
            assert action == "run_solve_tool"
        else:
            assert res["decision"] == "awaiting_approval"

    # Unscoped (studio_direct_scoped=False, the default) MUST NOT auto-allow always-confirm actions
    for action, args in [
        ("author_tool", {"description": "Build tool", "mode": "build"}),
        ("run_write_tool", {"tool": "writer", "dwg": "dwg-1"}),
    ]:
        res = agent_gate.gate(
            "t1", "s-direct", "turn-2", action, args, caps,
            policy_session_id="s-direct",
        )
        assert res["decision"] == "awaiting_approval", f"{action} must require approval when unscoped"

    # Policy store error fails closed -> never allows (_plan_first_session also degrades to deny plan_required)
    monkeypatch.setattr(
        session_policy, "get_policy",
        lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("store down")),
    )
    res = agent_gate.gate(
        "t1", "s-direct", "turn-3", "author_tool",
        {"description": "Build tool", "mode": "build"}, caps,
        policy_session_id="s-direct", studio_direct_scoped=True,
    )
    assert res["decision"] == "deny"
    assert res["reason"] == "plan_required"


def test_gate_studio_direct_denies_customize_platform(tmp_path, monkeypatch, isolated_gate_env):
    """Studio project sessions never reach platform self-edits (slice omni-0).

    The deny is a hard policy gate: it beats scoping, approvals and overlays,
    and a non-Studio admin session keeps the normal always-confirm flow.
    """
    import dataclasses  # noqa: PLC0415

    # 1. Shipped catalog and hardcoded defaults agree: only customize_platform denies.
    for pol in (agent_policy.load_policy(), agent_policy.load_policy(tmp_path / "missing-policy.json")):
        denied_actions = {name for name, act in pol.actions.items() if act.studio_direct == "deny"}
        assert denied_actions == {"customize_platform"}

    # 2. Overlays that retune policy void an auto-allow but must never drop the deny.
    pol = agent_policy.load_policy()
    act = pol.actions["customize_platform"]
    tightened = agent_policy.apply_tenant_overlay(act, {"customize_platform": {"policy": "always-confirm"}})
    assert tightened.studio_direct == "deny"
    tiered = agent_policy.apply_tier_overrides(
        dataclasses.replace(pol, tier_overrides={"x": {"customize_platform": {"policy": "confirm-once"}}}),
        act, "x")
    assert tiered.policy == "confirm-once" and tiered.studio_direct == "deny"

    session_policy.set_policy("s-direct", "t1", "studio_direct")
    session_policy.set_policy("s-admin", "t1", "confirm_all")
    caps = _full_caps()
    propose = {"op": "propose", "title": "Add a test button to Studio",
               "edits": [{"path": "web/src/x.tsx", "content": "x"}]}

    # 3. studio_direct session: denied whether or not the call is studio-scoped,
    #    and a forged confirmation id cannot redeem around it.
    for scoped, args in ((True, propose), (False, propose),
                         (True, {**propose, "confirmation_id": "forged-id"})):
        res = agent_gate.gate(
            "t1", "harness-s", "turn-1", "customize_platform", args, caps,
            policy_session_id="s-direct", studio_direct_scoped=scoped,
        )
        assert res["decision"] == "deny", res
        assert res["reason"] == "platform_edit_disabled_in_studio", res
    denials = [ev for ev in isolated_gate_env if ev.get("action") == "customize_platform"]
    assert denials and all(ev.get("reason") == "platform_edit_disabled_in_studio"
                           and ev.get("gate") == "policy" for ev in denials)

    # 4. A non-Studio admin session keeps the always-confirm flow.
    res = agent_gate.gate(
        "t1", "harness-a", "turn-2", "customize_platform", propose, caps,
        policy_session_id="s-admin",
    )
    assert res["decision"] == "awaiting_approval", res

    # 5. Policy store error: never allows (fails toward confirmation, not auto).
    monkeypatch.setattr(
        session_policy, "get_policy",
        lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("store down")),
    )
    res = agent_gate.gate(
        "t1", "harness-s", "turn-3", "customize_platform", propose, caps,
        policy_session_id="s-direct", studio_direct_scoped=True,
    )
    assert res["decision"] != "allow", res


def test_confirm_all_and_plan_first_byte_identical(monkeypatch, isolated_gate_env):
    caps = _full_caps()
    session_policy.set_policy("s-confirm", "t1", "confirm_all")
    session_policy.set_policy("s-plan", "t1", "plan_first")

    # confirm_all: author_tool & run_write_tool await approval; run_read_tool allows with reason="allow"
    r_author = agent_gate.gate(
        "t1", "s-confirm", "t-1", "author_tool",
        {"description": "Build tool", "mode": "build"}, caps,
        policy_session_id="s-confirm", studio_direct_scoped=True,
    )
    assert r_author["decision"] == "awaiting_approval"

    r_write = agent_gate.gate(
        "t1", "s-confirm", "t-1", "run_write_tool",
        {"tool": "writer", "dwg": "dwg-1"}, caps,
        policy_session_id="s-confirm", studio_direct_scoped=True,
    )
    assert r_write["decision"] == "awaiting_approval"

    r_read = agent_gate.gate(
        "t1", "s-confirm", "t-1", "run_read_tool",
        {"tool": "reader", "dwg": "dwg-1"}, caps,
        policy_session_id="s-confirm", studio_direct_scoped=True,
    )
    assert r_read["decision"] == "allow"
    assert r_read["reason"] == "allow"

    # plan_first: write without approved plan denied with plan_required; author_tool under plan rollout denied with plan_required
    r_pf_write = agent_gate.gate(
        "t1", "s-plan", "t-1", "run_write_tool",
        {"tool": "writer", "dwg": "dwg-1"}, caps,
        subject="auth0|u1", policy_session_id="s-plan", studio_direct_scoped=True,
    )
    assert r_pf_write["decision"] == "deny"
    assert r_pf_write["reason"] == "plan_required"

    monkeypatch.setattr(customization_flags, "plan_mode_enabled", lambda _tid: True)
    r_pf_author = agent_gate.gate(
        "t1", "s-plan", "t-2", "author_tool",
        {"description": "Build tool", "mode": "build"}, caps,
        subject="auth0|u1", plan_mode=False, policy_session_id="s-plan",
        studio_direct_scoped=True,
    )
    assert r_pf_author["decision"] == "deny"
    assert r_pf_author["reason"] == "plan_required"


# --------------------------------------------------------------------------- #
# 4. POST /internal/agent/gate server-derived studio_direct_scoped
# --------------------------------------------------------------------------- #
def _internal_gate_client(monkeypatch, *, session_row, started_row, project_writable=True):
    monkeypatch.setenv("LEAF_APP_DISPATCH_SECRET", "test-dispatch-secret")
    monkeypatch.setattr(session_store, "active_turn_tier", lambda *_a, **_kw: "hosted_pro")
    monkeypatch.setattr(session_store, "active_turn_subject", lambda *_a, **_kw: "auth0|user1")
    monkeypatch.setattr(session_store, "get_session", lambda _sid: session_row)
    monkeypatch.setattr(entitlements, "resolve_tier", lambda _ctx: "hosted_pro")
    monkeypatch.setattr(entitlements, "entitlements_for", lambda _tier: _full_caps())
    monkeypatch.setattr(turn_runner, "read_turn_start", lambda *_a, **_kw: started_row)
    monkeypatch.setattr(
        agent_router.drawing_access, "standalone_drawing_readable",
        lambda *_a, **_kw: True,
    )

    def fake_project_access(sess, live_tenant, *, write=False):
        if write and not project_writable:
            raise platform_link.ProjectSessionForbidden("no write")
        return sess.get("org_id")

    monkeypatch.setattr(platform_link, "require_project_session_access", fake_project_access)

    app = FastAPI()
    app.include_router(agent_router.router)
    return TestClient(app)


def test_internal_gate_studio_direct_allows_and_denials(monkeypatch, isolated_gate_env):
    org_id = str(uuid.uuid4())
    project_id = str(uuid.uuid4())
    drawing_id = str(uuid.uuid4())
    other_drawing_id = str(uuid.uuid4())
    version_id = str(uuid.uuid4())
    auth_sid = "app-sess-1"
    session_policy.set_policy(auth_sid, org_id, "studio_direct")

    project_sess = {
        "session_id": auth_sid,
        "tenant_id": org_id,
        "org_id": org_id,
        "project_id": project_id,
        "drawing_id": drawing_id,
    }
    started = _frozen_binding(org_id, project_id, drawing_id, version_id)
    headers = {"X-Dispatch-Secret": "test-dispatch-secret"}

    client = _internal_gate_client(monkeypatch, session_row=project_sess, started_row=started)

    # 1. author_tool on writable project session -> allow_via_studio_direct
    r = client.post("/internal/agent/gate", headers=headers, json={
        "tenant_id": org_id, "session_id": "harness-1", "turn_id": "ht-1",
        "authority_session_id": auth_sid, "authority_turn_id": "at-1",
        "action": "author_tool", "args": {"description": "Highlight obstacles", "mode": "build"},
    })
    assert r.status_code == 200, r.text
    assert r.json()["decision"] == "allow"
    assert r.json()["reason"] == "allow_via_studio_direct"

    # 2. run_write_tool on matching frozen project drawing -> allow_via_studio_direct
    r = client.post("/internal/agent/gate", headers=headers, json={
        "tenant_id": org_id, "session_id": "harness-1", "turn_id": "ht-1",
        "authority_session_id": auth_sid, "authority_turn_id": "at-1",
        "action": "run_write_tool", "args": {"tool": "obstacle-highlighter", "dwg": drawing_id},
    })
    assert r.status_code == 200, r.text
    assert r.json()["decision"] == "allow"
    assert r.json()["reason"] == "allow_via_studio_direct"

    # 3. run_write_tool on DIFFERENT drawing_id -> studio_direct_scoped=False -> awaiting_approval
    r = client.post("/internal/agent/gate", headers=headers, json={
        "tenant_id": org_id, "session_id": "harness-1", "turn_id": "ht-1",
        "authority_session_id": auth_sid, "authority_turn_id": "at-1",
        "action": "run_write_tool", "args": {"tool": "obstacle-highlighter", "dwg": other_drawing_id},
    })
    assert r.status_code == 200, r.text
    assert r.json()["decision"] == "awaiting_approval"

    # 4. run_write_tool when started has NO project_execution_context -> awaiting_approval
    client_no_ctx = _internal_gate_client(monkeypatch, session_row=project_sess, started_row={})
    r = client_no_ctx.post("/internal/agent/gate", headers=headers, json={
        "tenant_id": org_id, "session_id": "harness-1", "turn_id": "ht-1",
        "authority_session_id": auth_sid, "authority_turn_id": "at-1",
        "action": "run_write_tool", "args": {"tool": "obstacle-highlighter", "dwg": drawing_id},
    })
    assert r.status_code == 200, r.text
    assert r.json()["decision"] == "awaiting_approval"

    # 5. Standalone (non-project) session even if DB row has studio_direct -> awaiting_approval
    standalone_sess = {
        "session_id": auth_sid, "tenant_id": org_id, "org_id": None, "project_id": None, "drawing_id": drawing_id,
    }
    client_standalone = _internal_gate_client(monkeypatch, session_row=standalone_sess, started_row=started)
    r = client_standalone.post("/internal/agent/gate", headers=headers, json={
        "tenant_id": org_id, "session_id": "harness-1", "turn_id": "ht-1",
        "authority_session_id": auth_sid, "authority_turn_id": "at-1",
        "action": "author_tool", "args": {"description": "Highlight obstacles", "mode": "build"},
    })
    assert r.status_code == 200, r.text
    assert r.json()["decision"] == "awaiting_approval"

    # 6. Non-allowlisted action on writable studio_direct project session -> awaiting_approval
    client_writable = _internal_gate_client(monkeypatch, session_row=project_sess, started_row=started)
    r = client_writable.post("/internal/agent/gate", headers=headers, json={
        "tenant_id": org_id, "session_id": "harness-1", "turn_id": "ht-1",
        "authority_session_id": auth_sid, "authority_turn_id": "at-1",
        "action": "customize_platform", "args": {"op": "propose", "title": "Self-edit"},
    })
    assert r.status_code == 200, r.text
    assert r.json()["decision"] == "deny"

    # 7. Read-only project viewer -> 403 before gate runs
    client_ro = _internal_gate_client(
        monkeypatch, session_row=project_sess, started_row=started, project_writable=False,
    )
    r = client_ro.post("/internal/agent/gate", headers=headers, json={
        "tenant_id": org_id, "session_id": "harness-1", "turn_id": "ht-1",
        "authority_session_id": auth_sid, "authority_turn_id": "at-1",
        "action": "author_tool", "args": {"description": "Highlight obstacles", "mode": "build"},
    })
    assert r.status_code == 403, r.text

    # 8. Wire drawing_version / expected_drawing_head / input_version_id matching vs mismatching frozen binding
    class _FakeVersion:
        seq = 3

    class _FakeBinding:
        version = _FakeVersion()

    class _FakeResolved:
        binding = _FakeBinding()
        intake_sha256 = "a" * 64

    monkeypatch.setattr(
        solar_project_context, "resolve_context",
        lambda *_a, **_kw: _FakeResolved(),
    )
    client_ver = _internal_gate_client(monkeypatch, session_row=project_sess, started_row=started)

    # Matching drawing_version + expected_drawing_head -> allow_via_studio_direct
    r = client_ver.post("/internal/agent/gate", headers=headers, json={
        "tenant_id": org_id, "session_id": "harness-1", "turn_id": "ht-1",
        "authority_session_id": auth_sid, "authority_turn_id": "at-1",
        "action": "run_write_tool",
        "args": {
            "tool": "obstacle-highlighter",
            "dwg": drawing_id,
            "drawing_version": 3,
            "expected_drawing_head": 3,
            "input_version_id": version_id,
        },
    })
    assert r.status_code == 200, r.text
    assert r.json()["decision"] == "allow"
    assert r.json()["reason"] == "allow_via_studio_direct"

    # Mismatched drawing_version -> not studio_direct -> awaiting_approval
    r = client_ver.post("/internal/agent/gate", headers=headers, json={
        "tenant_id": org_id, "session_id": "harness-1", "turn_id": "ht-1",
        "authority_session_id": auth_sid, "authority_turn_id": "at-1",
        "action": "run_write_tool",
        "args": {"tool": "obstacle-highlighter", "dwg": drawing_id, "drawing_version": 2},
    })
    assert r.status_code == 200, r.text
    assert r.json()["decision"] == "awaiting_approval"

    # Mismatched expected_drawing_head -> not studio_direct -> awaiting_approval
    r = client_ver.post("/internal/agent/gate", headers=headers, json={
        "tenant_id": org_id, "session_id": "harness-1", "turn_id": "ht-1",
        "authority_session_id": auth_sid, "authority_turn_id": "at-1",
        "action": "run_write_tool",
        "args": {"tool": "obstacle-highlighter", "dwg": drawing_id, "expected_drawing_head": 4},
    })
    assert r.status_code == 200, r.text
    assert r.json()["decision"] == "awaiting_approval"

    # Mismatched input_version_id -> not studio_direct -> awaiting_approval
    r = client_ver.post("/internal/agent/gate", headers=headers, json={
        "tenant_id": org_id, "session_id": "harness-1", "turn_id": "ht-1",
        "authority_session_id": auth_sid, "authority_turn_id": "at-1",
        "action": "run_write_tool",
        "args": {"tool": "obstacle-highlighter", "dwg": drawing_id, "input_version_id": str(uuid.uuid4())},
    })
    assert r.status_code == 200, r.text
    assert r.json()["decision"] == "awaiting_approval"

    # Context resolution failure when drawing_version is present -> fails closed -> awaiting_approval
    monkeypatch.setattr(
        solar_project_context, "resolve_context",
        lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("store unavailable")),
    )
    r = client_ver.post("/internal/agent/gate", headers=headers, json={
        "tenant_id": org_id, "session_id": "harness-1", "turn_id": "ht-1",
        "authority_session_id": auth_sid, "authority_turn_id": "at-1",
        "action": "run_write_tool",
        "args": {"tool": "obstacle-highlighter", "dwg": drawing_id, "drawing_version": 3},
    })
    assert r.status_code == 200, r.text
    assert r.json()["decision"] == "awaiting_approval"


# --------------------------------------------------------------------------- #
# 5. turn_runner: context_packet.build_packet receives plan_mode=False
# --------------------------------------------------------------------------- #
def test_turn_runner_sets_plan_mode_false_only_for_studio_direct(monkeypatch, isolated_policy_db):
    captured_calls: List[Dict[str, Any]] = []
    captured_headers: List[Dict[str, str]] = []

    class StopAfterPost(Exception):
        pass

    def fake_build_packet(*args, **kwargs):
        captured_calls.append(dict(kwargs))
        return {"inline_authoring": {"plan_mode": kwargs.get("plan_mode", True)}}

    def fake_post(url, *, data=None, headers=None, **_kw):
        captured_headers.append(dict(headers or {}))
        raise StopAfterPost()

    monkeypatch.setattr(turn_runner.context_packet, "build_packet", fake_build_packet)
    monkeypatch.setattr(turn_runner.requests, "post", fake_post)
    monkeypatch.setattr(turn_runner.broker_client, "harness_headers", lambda: {"x-harness": "1"})
    monkeypatch.setattr(turn_runner, "_harness_url", lambda: "http://harness.invalid")
    monkeypatch.setattr(turn_runner, "_prior_messages", lambda *_a, **_kw: [])
    monkeypatch.setattr(turn_runner.instant_execution, "assignment_for_session", lambda *_a, **_kw: None)
    monkeypatch.setattr(turn_runner.entitlements, "entitlements_for", lambda *_a, **_kw: _full_caps())
    monkeypatch.setattr(turn_runner.session_store, "try_begin_turn", lambda *_a, **_kw: True)
    monkeypatch.setattr(turn_runner.session_store, "append_event", lambda *_a, **_kw: 1)
    monkeypatch.setattr(turn_runner.session_store, "end_turn", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        turn_runner.drawing_access, "standalone_drawing_readable",
        lambda *_a, **_kw: True,
    )
    monkeypatch.setattr(
        turn_runner.session_store, "get_session",
        lambda sid: {"session_id": sid, "tenant_id": "t1", "drawing_id": "dwg-1", "model": None},
    )

    def run_once(sid: str):
        captured_calls.clear()
        captured_headers.clear()
        with pytest.raises(StopAfterPost):
            turn_runner.start_turn(
                "t1", sid, text="Build a plugin", plan_mode=None,
                entitlement_tier="hosted_pro",
            )
        return captured_calls[-1], captured_headers[-1]

    # studio_direct -> plan_mode=False and studio_direct=True passed to build_packet, no x-leaf-approval-policy header
    session_policy.set_policy("s-direct", "t1", "studio_direct")
    pkt_kw, hdrs = run_once("s-direct")
    assert pkt_kw.get("plan_mode") is False
    assert pkt_kw.get("studio_direct") is True
    assert "x-leaf-approval-policy" not in hdrs

    # confirm_all -> plan_mode omitted (not forced False), studio_direct=False, no x-leaf-approval-policy header
    session_policy.set_policy("s-confirm", "t1", "confirm_all")
    pkt_kw, hdrs = run_once("s-confirm")
    assert "plan_mode" not in pkt_kw
    assert pkt_kw.get("studio_direct") is False
    assert "x-leaf-approval-policy" not in hdrs

    # plan_first -> x-leaf-approval-policy emitted, plan_mode NOT forced False
    session_policy.set_policy("s-plan", "t1", "plan_first")
    pkt_kw, hdrs = run_once("s-plan")
    assert "plan_mode" not in pkt_kw
    assert hdrs.get("x-leaf-approval-policy") == "plan_first"

    # Policy read error -> fails closed (plan_mode NOT forced False)
    monkeypatch.setattr(
        session_policy, "get_policy",
        lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("boom")),
    )
    pkt_kw, hdrs = run_once("s-direct")
    assert "plan_mode" not in pkt_kw
    assert "x-leaf-approval-policy" not in hdrs


# --------------------------------------------------------------------------- #
# 6. platform/store.py + platform/api.py: built_tools CRUD, versioning, isolation
# --------------------------------------------------------------------------- #
class _FakeBuiltToolsDB:
    """In-memory relational simulator for projects + built_tools queries."""

    def __init__(self, project_lifecycle):
        self.project_lifecycle = project_lifecycle
        self.projects: Dict[uuid.UUID, Dict[str, Any]] = {}
        self.built_tools: List[Dict[str, Any]] = []
        self._tick = datetime(2026, 12, 10, 0, 0, 0, tzinfo=timezone.utc)

    def add_project(self, org_id: uuid.UUID, project_id: Optional[uuid.UUID] = None, *, status: str = "active"):
        pid = project_id or uuid.uuid4()
        self.projects[pid] = {
            "project_id": pid,
            "org_id": org_id,
            "name": f"proj-{str(pid)[:6]}",
            "status": status,
            "created_at": self._next_time(),
            "updated_at": self._next_time(),
            "deleted_at": None,
            "purge_requested_at": None,
            "purge_completed_at": None,
            "active_built_tool_id": None,
        }
        return pid

    def _next_time(self) -> datetime:
        self._tick += timedelta(seconds=1)
        return self._tick

    def cursor_cm(self):
        db_self = self

        class FakeCursor:
            def __init__(self):
                self._rows: List[Dict[str, Any]] = []

            def __enter__(self):
                return self

            def __exit__(self, *_a):
                return False

            def execute(self, sql: str, params: Dict[str, Any]):
                norm = " ".join(sql.split())
                if "FROM live_projects" in norm:
                    p = db_self.projects.get(params["project_id"])
                    if p and p["org_id"] == params["org_id"] and p["deleted_at"] is None:
                        self._rows = [dict(p)]
                    else:
                        self._rows = []
                elif norm.startswith("SELECT project_id, org_id, name, status") and "FROM projects" in norm:
                    p = db_self.projects.get(params["project_id"])
                    if p and p["org_id"] == params["org_id"] and p["deleted_at"] is None:
                        self._rows = [dict(p)]
                    else:
                        self._rows = []
                elif norm.startswith("SELECT project_id FROM projects"):
                    p = db_self.projects.get(params["project_id"])
                    if p and p["org_id"] == params["org_id"] and p["deleted_at"] is None:
                        self._rows = [{"project_id": p["project_id"]}]
                    else:
                        self._rows = []
                elif "JOIN built_tools bt ON bt.tool_id = p.active_built_tool_id" in norm:
                    p = db_self.projects.get(params["project_id"])
                    if not p or p["org_id"] != params["org_id"] or p["deleted_at"] is not None:
                        self._rows = []
                        return
                    active_id = p.get("active_built_tool_id")
                    matches = [
                        dict(t) for t in db_self.built_tools
                        if t["tool_id"] == active_id
                        and t["org_id"] == params["org_id"]
                        and t["project_id"] == params["project_id"]
                        and t["deleted_at"] is None
                    ]
                    self._rows = matches
                elif "FROM built_tools bt JOIN projects p" in norm:
                    p = db_self.projects.get(params["project_id"])
                    if not p or p["org_id"] != params["org_id"] or p["deleted_at"] is not None:
                        self._rows = []
                        return
                    matches = [
                        dict(t) for t in db_self.built_tools
                        if t["org_id"] == params["org_id"]
                        and t["project_id"] == params["project_id"]
                        and t["deleted_at"] is None
                    ]
                    matches.sort(key=lambda r: (r["created_at"], str(r["tool_id"])), reverse=True)
                    self._rows = matches[:1]
                elif "FROM built_tools" in norm and "AND source_ref = %(source_ref)s" in norm:
                    matches = [
                        dict(t) for t in db_self.built_tools
                        if t["org_id"] == params["org_id"]
                        and t["project_id"] == params["project_id"]
                        and t["source_ref"] == params["source_ref"]
                        and t["deleted_at"] is None
                    ]
                    matches.sort(key=lambda r: (r["created_at"], str(r["tool_id"])), reverse=True)
                    self._rows = matches[:1]
                elif norm.startswith("SELECT version FROM built_tools"):
                    self._rows = [
                        {"version": t["version"]} for t in db_self.built_tools
                        if t["org_id"] == params["org_id"]
                        and t["project_id"] == params["project_id"]
                        and t["name"] == params["name"]
                    ]
                elif "FROM built_tools" in norm and "AND tool_id = %(tool_id)s" in norm:
                    self._rows = [
                        dict(t) for t in db_self.built_tools
                        if t["org_id"] == params["org_id"]
                        and t["project_id"] == params["project_id"]
                        and t["tool_id"] == params["tool_id"]
                        and t["deleted_at"] is None
                    ]
                elif "FROM built_tools" in norm and "ORDER BY created_at DESC" in norm:
                    matches = [
                        dict(t) for t in db_self.built_tools
                        if t["org_id"] == params["org_id"]
                        and t["project_id"] == params["project_id"]
                        and t["deleted_at"] is None
                    ]
                    matches.sort(key=lambda r: r["created_at"], reverse=True)
                    self._rows = matches
                elif norm.startswith("INSERT INTO built_tools"):
                    for existing in db_self.built_tools:
                        if (existing["project_id"] == params["project_id"]
                                and existing["name"] == params["name"]
                                and existing["version"] == params["version"]):
                            from psycopg.errors import UniqueViolation
                            raise UniqueViolation("duplicate (project_id, name, version)")
                    manifest_val = params["manifest"].obj if hasattr(params["manifest"], "obj") else params["manifest"]
                    prov_raw = params["provenance"]
                    prov_val = prov_raw.obj if hasattr(prov_raw, "obj") else prov_raw
                    row = {
                        "tool_id": params["tool_id"],
                        "project_id": params["project_id"],
                        "org_id": params["org_id"],
                        "name": params["name"],
                        "version": params["version"],
                        "manifest": manifest_val,
                        "source_ref": params["source_ref"],
                        "provenance": prov_val,
                        "created_at": db_self._next_time(),
                        "deleted_at": None,
                        "purge_requested_at": None,
                        "purge_completed_at": None,
                    }
                    db_self.built_tools.append(row)
                    self._rows = [dict(row)]
                elif norm.startswith("UPDATE projects SET active_built_tool_id"):
                    p = db_self.projects.get(params["project_id"])
                    if p and p["org_id"] == params["org_id"] and p["deleted_at"] is None:
                        p["active_built_tool_id"] = params["tool_id"]
                        p["updated_at"] = db_self._next_time()
                    self._rows = []
                else:
                    raise AssertionError(f"Unhandled SQL in fake DB: {norm}")

            def fetchone(self):
                return self._rows[0] if self._rows else None

            def fetchall(self):
                return list(self._rows)

        @contextmanager
        def _cm():
            yield FakeCursor()

        return _cm()

    def run_transaction(self, fn, **_kw):
        db_self = self

        class FakeConn:
            def cursor(self):
                return db_self.cursor_cm()

        return fn(FakeConn())


def test_next_built_tool_version_helper():
    _, _, _, _, platform_store = _load_platform_modules()
    assert platform_store._next_built_tool_version([]) == "v1"
    assert platform_store._next_built_tool_version(["v1"]) == "v2"
    assert platform_store._next_built_tool_version(["v1", "v2"]) == "v3"
    assert platform_store._next_built_tool_version(["1.0.0"]) == "v2"
    assert platform_store._next_built_tool_version(["v1", "v4"]) == "v5"


def test_built_tools_api_versioning_idempotency_activate_and_org_isolation(monkeypatch):
    platform_api, platform_deps, _, project_lifecycle, platform_store = _load_platform_modules()
    fake_db = _FakeBuiltToolsDB(project_lifecycle)

    monkeypatch.setattr(platform_store, "cursor", fake_db.cursor_cm)
    monkeypatch.setattr(platform_store, "run_transaction", fake_db.run_transaction)
    monkeypatch.setattr(platform_deps, "auth_live", lambda: False)

    org_a = uuid.uuid4()
    org_b = uuid.uuid4()
    proj_a = fake_db.add_project(org_a)
    proj_a2 = fake_db.add_project(org_a)
    proj_archived = fake_db.add_project(org_a, status="archived")

    app = FastAPI()
    app.include_router(platform_api.router)
    client = TestClient(app)

    hdr_a = {"X-Org-Id": str(org_a)}
    hdr_b = {"X-Org-Id": str(org_b)}

    # Initially empty
    r = client.get(f"/api/projects/{proj_a}/built-tools", headers=hdr_a)
    assert r.status_code == 200, r.text
    assert r.json() == {"active_tool_id": None, "built_tools": []}

    # POST v1 -> 201, version == "v1", active_tool_id == v1
    cs1 = str(uuid.uuid4())
    r1 = client.post(f"/api/projects/{proj_a}/built-tools", headers=hdr_a, json={
        "name": "obstacle-highlighter",
        "source_ref": cs1,
        "manifest": {"target": "studio", "tool_name": "obstacle-highlighter", "change_set_id": cs1},
        "provenance": {"session_id": "s1"},
    })
    assert r1.status_code == 201, r1.text
    b1 = r1.json()
    assert b1["created"] is True
    assert b1["tool"]["version"] == "v1"
    v1_id = b1["tool"]["tool_id"]
    assert b1["active_tool_id"] == v1_id

    # Idempotent replay with same source_ref -> 200, created=False, same tool_id
    r1_dup = client.post(f"/api/projects/{proj_a}/built-tools", headers=hdr_a, json={
        "name": "obstacle-highlighter",
        "source_ref": cs1,
        "manifest": {"target": "studio", "tool_name": "obstacle-highlighter", "change_set_id": cs1},
    })
    assert r1_dup.status_code == 200, r1_dup.text
    assert r1_dup.json()["created"] is False
    assert r1_dup.json()["tool"]["tool_id"] == v1_id

    # POST v2 -> 201, auto-increments to "v2", updates active_tool_id to v2
    cs2 = str(uuid.uuid4())
    r2 = client.post(f"/api/projects/{proj_a}/built-tools", headers=hdr_a, json={
        "name": "obstacle-highlighter",
        "source_ref": cs2,
        "manifest": {"target": "studio", "tool_name": "obstacle-highlighter", "change_set_id": cs2},
    })
    assert r2.status_code == 201, r2.text
    b2 = r2.json()
    assert b2["created"] is True
    assert b2["tool"]["version"] == "v2"
    v2_id = b2["tool"]["tool_id"]
    assert b2["active_tool_id"] == v2_id

    # GET lists v2 then v1 with active_tool_id == v2
    r_list = client.get(f"/api/projects/{proj_a}/built-tools", headers=hdr_a)
    assert r_list.status_code == 200
    assert r_list.json()["active_tool_id"] == v2_id
    assert [t["version"] for t in r_list.json()["built_tools"]] == ["v2", "v1"]

    # Activate v1 (1-click revert pointer) -> 200, active_tool_id == v1
    r_act = client.post(f"/api/projects/{proj_a}/built-tools/{v1_id}/activate", headers=hdr_a)
    assert r_act.status_code == 200, r_act.text
    assert r_act.json()["active_tool_id"] == v1_id
    assert r_act.json()["tool"]["version"] == "v1"

    r_list2 = client.get(f"/api/projects/{proj_a}/built-tools", headers=hdr_a)
    assert r_list2.json()["active_tool_id"] == v1_id

    # Legacy fallback: when active_built_tool_id is NULL, active defaults to newest row (v2)
    fake_db.projects[proj_a]["active_built_tool_id"] = None
    r_fallback = client.get(f"/api/projects/{proj_a}/built-tools", headers=hdr_a)
    assert r_fallback.json()["active_tool_id"] == v2_id

    # --- DENIALS & ISOLATION ---
    # Cross-org GET -> 404 (never 403)
    assert client.get(f"/api/projects/{proj_a}/built-tools", headers=hdr_b).status_code == 404
    # Cross-org POST -> 404
    assert client.post(f"/api/projects/{proj_a}/built-tools", headers=hdr_b, json={
        "name": "evil", "manifest": {"target": "studio"},
    }).status_code == 404
    # Cross-org activate -> 404
    assert client.post(
        f"/api/projects/{proj_a}/built-tools/{v1_id}/activate", headers=hdr_b,
    ).status_code == 404

    # Cross-project activate within same org -> 404
    assert client.post(
        f"/api/projects/{proj_a2}/built-tools/{v1_id}/activate", headers=hdr_a,
    ).status_code == 404

    # Soft-deleted tool cannot be activated -> 404
    fake_db.built_tools[0]["deleted_at"] = datetime.now(timezone.utc)
    assert client.post(
        f"/api/projects/{proj_a}/built-tools/{v1_id}/activate", headers=hdr_a,
    ).status_code == 404

    # Archived project refuses writes -> 409
    assert client.post(f"/api/projects/{proj_archived}/built-tools", headers=hdr_a, json={
        "name": "archived-tool", "manifest": {"target": "studio"},
    }).status_code == 409

    # Extra unknown field rejected -> 422
    assert client.post(f"/api/projects/{proj_a}/built-tools", headers=hdr_a, json={
        "name": "tool", "manifest": {}, "extra_field": True,
    }).status_code == 422


# --------------------------------------------------------------------------- #
# 7. Slice 3: context_packet.build_packet studio_direct inline_authoring
# --------------------------------------------------------------------------- #
def test_context_packet_studio_direct_omits_inline_review(monkeypatch):
    import context_packet  # noqa: PLC0415

    monkeypatch.setattr(context_packet, "_visible_tools", lambda _tid: [])
    monkeypatch.setattr(context_packet, "_catalog_entries", lambda _tools: [])
    monkeypatch.setattr(context_packet, "_catalog_hash", lambda _tools: "h0")
    monkeypatch.setattr(context_packet, "_active_jobs", lambda _tid: [])
    monkeypatch.setattr(context_packet, "_grant_status", lambda _tid, grant_timeout_s=10.0: {"active": False})
    monkeypatch.setattr(context_packet, "_viewer_may_self_approve", lambda _tid, _sub: True)
    monkeypatch.setattr(customization_flags, "plan_mode_enabled", lambda _tid: False)
    monkeypatch.setattr(customization_flags, "inline_review_enabled", lambda _tid: True)

    direct_pkt = context_packet.build_packet(
        "t-1", "dwg-1",
        entitlements_override=_full_caps(),
        viewer_subject="auth0|alice",
        project_bound=True,
        studio_direct=True,
    )
    assert direct_pkt["inline_authoring"] == {"studio_direct": True}
    assert "inline_review" not in direct_pkt["inline_authoring"]
    assert "self_approval" not in direct_pkt["inline_authoring"]

    default_pkt = context_packet.build_packet(
        "t-1", "dwg-1",
        entitlements_override=_full_caps(),
        viewer_subject="auth0|alice",
        project_bound=True,
        studio_direct=False,
    )
    assert default_pkt["inline_authoring"] == {"inline_review": True, "self_approval": True}


# --------------------------------------------------------------------------- #
# 8. Slice 2: CustomizationService.stage_status_change exposes tool_name
# --------------------------------------------------------------------------- #
def test_stage_status_change_exposes_tool_name(tmp_path, monkeypatch):
    import hashlib  # noqa: PLC0415
    import subprocess  # noqa: PLC0415
    import customization_service  # noqa: PLC0415
    from customization_models import ChangeSet, ChangeState  # noqa: PLC0415
    from customization_store import SQLiteCustomizationStore  # noqa: PLC0415

    repo = tmp_path / "tenant"
    repo.mkdir()

    def git(*args: str) -> str:
        return subprocess.check_output(
            ["git", "-C", str(repo), "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test", *args],
            text=True,
        ).strip()

    git("init", "-q")
    base_registry = json.dumps({"tools": [{"name": "existing-tool", "version": "1.0.0"}]}).encode("utf-8")
    (repo / "registry.json").write_bytes(base_registry)
    git("add", "registry.json")
    git("commit", "-qm", "base")
    base_commit = git("rev-parse", "HEAD")

    staged_registry = json.dumps({
        "tools": [
            {"name": "existing-tool", "version": "1.0.0"},
            {"name": "auto-dim-tool", "version": "1.0.0"},
        ],
    }).encode("utf-8")
    (repo / "registry.json").write_bytes(staged_registry)
    git("add", "registry.json")
    git("commit", "-qm", "stage studio")
    studio_staged_commit = git("rev-parse", "HEAD")

    git("checkout", "-q", "-b", "branch-stage", base_commit)
    pkg_dir = repo / "branch-tools" / "rect-placer"
    pkg_dir.mkdir(parents=True)
    (pkg_dir / "tool.json").write_bytes(json.dumps({"name": "rect-placer", "version": "1.0.0"}).encode("utf-8"))
    (pkg_dir / "main.csx").write_bytes(b"// rect placer\n")
    git("add", "branch-tools")
    git("commit", "-qm", "stage branch")
    branch_staged_commit = git("rev-parse", "HEAD")

    store = SQLiteCustomizationStore(tmp_path / "customization.db")
    service = customization_service.CustomizationService(store)
    monkeypatch.setattr(store, "get_review_decision", lambda **_kw: None)
    monkeypatch.setattr(store, "get_publication_request", lambda **_kw: None)
    monkeypatch.setattr(service, "_stage_model", lambda _c: None)
    monkeypatch.setattr(service, "_decorate_stage_tool", lambda _c, tool: tool)
    monkeypatch.setattr(customization_service, "_bare_repo", lambda _tid: repo / ".git")

    now = "2026-12-10T00:00:00Z"
    studio_change = ChangeSet(
        change_set_id="cs-studio-1",
        tenant_id="t-1",
        idempotency_key="idem-1",
        state=ChangeState.STAGED,
        version=1,
        base_commit=base_commit,
        staged_commit=studio_staged_commit,
        catalog_digest=hashlib.sha256(staged_registry).hexdigest(),
        desired_platform_release="rel-1",
        workspace_contract_digest="w" * 64,
        author_subject="auth0|alice",
        approver_subject=None,
        created_at=now,
        updated_at=now,
        change_kind="create",
        target_tool_name=None,
        plan_json=None,
    )
    studio_status = service.stage_status_change(studio_change)
    assert studio_status["status"] == "staged"
    assert studio_status["tool_name"] == "auto-dim-tool"

    branch_change = ChangeSet(
        change_set_id="cs-branch-1",
        tenant_id="t-1",
        idempotency_key="idem-2",
        state=ChangeState.STAGED,
        version=1,
        base_commit=base_commit,
        staged_commit=branch_staged_commit,
        catalog_digest=hashlib.sha256(base_registry).hexdigest(),
        desired_platform_release="rel-1",
        workspace_contract_digest="w" * 64,
        author_subject="auth0|alice",
        approver_subject=None,
        created_at=now,
        updated_at=now,
        change_kind="create",
        target_tool_name=None,
        plan_json=None,
        tool_target="branch",
    )
    branch_status = service.stage_status_change(branch_change)
    assert branch_status["status"] == "staged"
    assert branch_status["target"] == "branch"
    assert branch_status["tool_name"] == "rect-placer"

    monkeypatch.setattr(customization_service, "_bare_repo", lambda _tid: tmp_path / "missing.git")
    unreadable_status = service.stage_status_change(studio_change)
    assert unreadable_status["status"] == "staged"
    assert "tool_name" not in unreadable_status

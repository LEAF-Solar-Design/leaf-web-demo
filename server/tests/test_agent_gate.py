"""
Binary acceptance for the agent gate chain (server/agent_gate.py).

Chain-order contracts under test:
  * the kill switch beats EVERYTHING (even an unknown action reports it);
  * unknown action / disabled action / invalid args deny, naming the gate;
  * entitlement runs BEFORE rate limiting (denied calls never burn budget);
  * the rate limit denies per tenant per hour by category;
  * policy tiers: auto allows; confirm-once files an approval once then
    persists a per-session grant; always-confirm files EVERY time (never
    persisted); approval binding is args-exact and session-bound; a granted
    approval redeems exactly once (replay denies); TTL expiry auto-denies.

Hermetic: every state file (policy, kill, approvals, grants, rate, audit,
ledger, tenants) points into tmp_path via env.

Run:  cd server && python -m pytest tests/test_agent_gate.py -q
"""
from __future__ import annotations

# Cache the STDLIB `platform` module BEFORE PROJECT_ROOT lands on sys.path
# (repo-root platform/ package shadows it; mirrors test_wave4/5).
import platform as _stdlib_platform  # noqa: E402
_stdlib_platform.python_implementation()

import json  # noqa: E402
import sys  # noqa: E402
from pathlib import Path  # noqa: E402
from uuid import uuid4  # noqa: E402

import pytest  # noqa: E402

SERVER_DIR = Path(__file__).resolve().parent.parent
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

import agent_gate  # noqa: E402
import agent_policy  # noqa: E402

FULL_CAPS = {"run_read": True, "run_write": True, "build": True, "converse": True,
             "agent_write_autopilot": True, "deploy": True, "platform_customize": True}


@pytest.fixture(autouse=True)
def agent_env(tmp_path, monkeypatch):
    """Point every agent state file into tmp_path (shipped policy file stays
    the default catalog — it is read-only here)."""
    monkeypatch.delenv("LEAF_AGENT_POLICY_FILE", raising=False)
    monkeypatch.delenv("LEAF_AGENT_RATE_LIMIT_EXEMPT_TENANTS", raising=False)
    monkeypatch.setenv("LEAF_AGENT_KILL_FILE", str(tmp_path / "agent.disabled"))
    monkeypatch.setenv("LEAF_AGENT_APPROVALS_DIR", str(tmp_path / "approvals"))
    monkeypatch.setenv("LEAF_AGENT_GRANTS_FILE", str(tmp_path / "grants.json"))
    monkeypatch.setenv("LEAF_AGENT_RATE_FILE", str(tmp_path / "rate.json"))
    monkeypatch.setenv("LEAF_AGENT_AUDIT", str(tmp_path / "audit.jsonl"))
    monkeypatch.setenv("LEAF_AGENT_LEDGER", str(tmp_path / "ledger.jsonl"))
    monkeypatch.setenv("LEAF_AGENT_TENANTS_FILE", str(tmp_path / "agent_tenants.json"))
    yield tmp_path


def _gate(action: str, args=None, *, tenant="t-gate", session="s-1", turn="turn-1",
          caps=FULL_CAPS, tier=None, subject=None):
    return agent_gate.gate(
        tenant, session, turn, action, args or {}, caps,
        tier=tier, subject=subject)


def _custom_policy(tmp_path, monkeypatch, mutate):
    raw = json.loads((SERVER_DIR / "agent_policy.json").read_text(encoding="utf-8"))
    mutate(raw)
    p = tmp_path / "custom_policy.json"
    p.write_text(json.dumps(raw), encoding="utf-8")
    monkeypatch.setenv("LEAF_AGENT_POLICY_FILE", str(p))


# --------------------------------------------------------------------------- #
# chain order
# --------------------------------------------------------------------------- #
def test_kill_switch_beats_everything(agent_env):
    agent_gate.kill_file().write_text("drill\n", encoding="utf-8")
    # even an action that is not in the catalog reports the kill switch
    res = _gate("no_such_action")
    assert res["decision"] == "deny"
    assert res["reason"].startswith("kill_switch_active")
    res2 = _gate("read_platform_state")
    assert res2["decision"] == "deny"
    assert "drill" in res2["reason"]
    assert agent_gate.kill_switch_active() is True


def test_rollout_alone_keeps_author_plan_binding_but_not_auto_plan_consent(monkeypatch):
    monkeypatch.setenv("LEAF_STUDIO_PLAN_MODE", "all")
    monkeypatch.setenv("LEAF_CUSTOMIZATION_R5_MODE", "all")
    # These callers omit plan_turn, as existing non-harness callers do.
    result = _gate("finish_project", {
        "title": "Report", "prompt": "Create report", "delivery_profile": "report",
        "intended_user": "Owner", "workflow": "Open report", "artifact_refs": [],
    })
    assert result["decision"] == "allow", result
    author = _gate("author_tool", {"description": "Build a report tool"})
    assert author["decision"] == "deny" and author["reason"] == "plan_required", author


def test_unknown_action_denies():
    res = _gate("no_such_action")
    assert res["decision"] == "deny"
    assert res["reason"] == "unknown_action"


def test_disabled_action_denies():
    res = _gate("undo_drawing_version", {"dwg": "demo", "to_version": 1})
    assert res["decision"] == "deny"
    assert res["reason"] == "action_disabled"


def test_customize_platform_denied_without_platform_customize_capability():
    """W14 mount: the R7 action is enabled in the catalog, so the entitlement
    gate is what keeps every non-admin tier out."""
    caps = dict(FULL_CAPS)
    caps["platform_customize"] = False  # every shipped tier except `admin`
    res = _gate("customize_platform", {"op": "propose", "title": "x"}, caps=caps)
    assert res["decision"] == "deny"
    assert "platform_customize" in res["reason"]


def test_customize_platform_always_confirms_for_admin_caps():
    res = _gate("customize_platform", {"op": "propose", "title": "x"})
    assert res["decision"] == "awaiting_approval"
    assert res["policy"] == "always-confirm"
    assert res["confirmation_id"]


def test_customize_platform_requires_op():
    """The spine mount added a required `op` discriminator; an op-less call is
    malformed and must deny at args validation, before any approval is minted."""
    res = _gate("customize_platform", {"title": "x"})
    assert res["decision"] == "deny"
    assert res["reason"].startswith("invalid_args")


def test_customize_platform_land_args_validate():
    res = _gate("customize_platform",
                {"op": "land", "change_id": "chg-1", "commit_sha": "a" * 40})
    assert res["decision"] == "awaiting_approval"
    assert res["policy"] == "always-confirm"


def test_invalid_args_deny_names_gate():
    res = _gate("run_read_tool", {})  # missing required "tool"
    assert res["decision"] == "deny"
    assert res["reason"].startswith("invalid_args")
    res2 = _gate("run_read_tool", {"tool": "layer-report", "bogus": 1})
    assert res2["decision"] == "deny"
    assert res2["reason"].startswith("invalid_args")


def test_author_tool_accepts_the_branch_target_and_still_refuses_unknown_fields():
    """#3553: the harness sends target=branch for AutoCAD tool asks; the gate must pass it."""
    for target in ("branch", "studio"):
        res = _gate("author_tool", {"description": "count the blocks", "target": target})
        assert res["decision"] != "deny", res
    bad_target = _gate("author_tool", {"description": "count the blocks", "target": "autocad"})
    assert bad_target["decision"] == "deny" and bad_target["reason"].startswith("invalid_args")
    unknown = _gate("author_tool", {"description": "count the blocks", "target": "branch", "bogus": 1})
    assert unknown["decision"] == "deny" and unknown["reason"].startswith("invalid_args")


def test_shipped_and_hardcoded_author_tool_schemas_match():
    shipped = json.loads((SERVER_DIR / "agent_policy.json").read_text(encoding="utf-8"))
    hardcoded = agent_policy._HARDCODED_DEFAULTS["actions"]["author_tool"]["args_schema"]
    assert shipped["actions"]["author_tool"]["args_schema"] == hardcoded


def test_invalid_args_reason_never_embeds_raw_values():
    """The deny reason lands verbatim in the audit file, so it must name only
    the JSON-pointer path and validator keyword — never the offending value."""
    secret_value = "free text the audit must never carry verbatim"
    res = _gate("run_read_tool", {"tool": secret_value, "bogus": {"leak": secret_value}})
    assert res["decision"] == "deny"
    assert res["reason"].startswith("invalid_args")
    assert secret_value not in res["reason"]
    assert "leak" not in res["reason"]


def test_args_validation_wins_over_entitlement():
    """Chain-order pin: a call that is BOTH invalid-args and missing the
    capability denies at the args gate (docstring chain: catalog/args checks
    before entitlement) — flipping those gates must fail this test."""
    res = _gate("run_read_tool", {}, caps=dict(FULL_CAPS, run_read=False))
    assert res["decision"] == "deny"
    assert res["reason"].startswith("invalid_args")


def test_entitlement_denies_without_capability():
    caps = dict(FULL_CAPS, run_read=False)
    res = _gate("run_read_tool", {"tool": "layer-report"}, caps=caps)
    assert res["decision"] == "deny"
    assert res["reason"] == "entitlement_required: tier lacks 'run_read'"


def test_standalone_drawing_edit_requires_write_entitlement():
    args = {"tool": "add-panel"}
    assert _gate("run_drawing_edit_tool", args)["decision"] == "allow"
    denied = _gate("run_drawing_edit_tool", args, caps=dict(FULL_CAPS, run_write=False))
    assert denied["decision"] == "deny"
    assert denied["reason"] == "entitlement_required: tier lacks 'run_write'"
    assert _gate("run_write_tool", args)["decision"] == "awaiting_approval"


def test_plan_first_requires_approval_for_standalone_drawing_edit(monkeypatch):
    import session_policy

    monkeypatch.setattr(session_policy, "get_policy", lambda session, tenant: "plan_first")
    result = _gate("run_drawing_edit_tool", {"tool": "add-panel"})
    assert result["decision"] == "awaiting_approval"
    assert result["confirmation_id"]


def test_tenant_can_require_approval_for_standalone_drawing_edit():
    agent_policy.tenants_file().write_text(json.dumps({
        "t-tight": {"overlay": {"run_drawing_edit_tool": {"policy": "always-confirm"}}}
    }), encoding="utf-8")
    result = _gate("run_drawing_edit_tool", {"tool": "add-panel"}, tenant="t-tight")
    assert result["decision"] == "awaiting_approval"
    assert result["confirmation_id"]


def test_entitlement_before_rate_limit_denied_calls_never_burn_budget(tmp_path, monkeypatch):
    _custom_policy(tmp_path, monkeypatch,
                   lambda raw: raw["rate_limits"].update({"medium_per_hour": 3}))
    no_caps = dict(FULL_CAPS, run_read=False)
    # ten entitlement-denied calls must not consume the 3-call medium budget
    for _ in range(10):
        res = _gate("run_read_tool", {"tool": "layer-report"}, caps=no_caps)
        assert res["reason"].startswith("entitlement_required")
    for _ in range(3):
        assert _gate("run_read_tool", {"tool": "layer-report"})["decision"] == "allow"
    res = _gate("run_read_tool", {"tool": "layer-report"})
    assert res["decision"] == "deny"
    assert res["reason"].startswith("rate_limit_exceeded: medium (3/3)")


def test_split_turn_confirmed_write_consumes_exactly_two_budget_units(tmp_path, monkeypatch):
    """Rate consumption records at step 6, BEFORE the policy tier — so one
    confirmed write burns budget TWICE (the proposal AND the resume), and an
    awaiting_approval outcome consumes budget. Pin that contract: with a
    2/hour medium budget, propose + resume exhausts it exactly."""
    _custom_policy(tmp_path, monkeypatch,
                   lambda raw: raw["rate_limits"].update({"medium_per_hour": 2}))
    args = {"tool": "add-panel"}
    first = _gate("run_write_tool", args, session="s-budget")
    assert first["decision"] == "awaiting_approval"  # unit 1: the proposal
    cid = first["confirmation_id"]
    agent_gate.grant_approval(cid, by="t-gate")
    resumed = _gate("run_write_tool", dict(args, confirmation_id=cid), session="s-budget")
    assert resumed["decision"] == "allow"
    assert resumed["reason"] == "allow_via_approval"  # unit 2: the resume
    # third call for the same tenant: budget exhausted at propose+resume = 2
    third = _gate("run_write_tool", args, session="s-budget")
    assert third["decision"] == "deny"
    assert third["reason"] == "rate_limit_exceeded: medium (2/2)"


def test_only_the_member_who_approved_can_redeem():
    args = {"tool": "add-panel"}
    first = _gate(
        "run_write_tool", args, session="s-shared", subject="auth0|alice")
    cid = first["confirmation_id"]
    agent_gate.grant_approval(cid, by="auth0|alice")

    other = _gate(
        "run_write_tool", dict(args, confirmation_id=cid),
        session="s-shared", subject="auth0|bob")
    assert other["decision"] == "deny"
    assert other["reason"] == "approval_subject_mismatch"

    owner = _gate(
        "run_write_tool", dict(args, confirmation_id=cid),
        session="s-shared", subject="auth0|alice")
    assert owner["decision"] == "allow"
    assert owner["reason"] == "allow_via_approval"


def test_live_auth_subjectless_resume_cannot_redeem(monkeypatch):
    args = {"tool": "add-panel"}
    first = _gate(
        "run_write_tool", args, session="s-subjectless",
        subject="auth0|alice")
    cid = first["confirmation_id"]
    agent_gate.grant_approval(cid, by="auth0|alice")
    monkeypatch.setenv("LEAF_AUTH_LIVE", "1")

    resumed = _gate(
        "run_write_tool", dict(args, confirmation_id=cid),
        session="s-subjectless")
    assert resumed["decision"] == "deny"
    assert resumed["reason"] == "approval_subject_mismatch"


def test_a_bound_user_never_reads_a_legacy_unbound_grant():
    args = {"tool": "add-panel"}
    agent_gate.record_session_grant(
        "t-gate", "s-subject", "submit_live_solve",
        agent_gate.grant_target(args),
    )

    refused = _gate(
        "submit_live_solve", args, session="s-subject", subject="auth0|alice")
    assert refused["decision"] == "awaiting_approval"

    agent_gate.record_session_grant(
        "t-gate", "s-subject", "submit_live_solve",
        agent_gate.grant_target(args, "auth0|alice"),
    )
    accepted = _gate(
        "submit_live_solve", args, session="s-subject", subject="auth0|alice")
    assert accepted["decision"] == "allow"
    assert accepted["reason"] == "allow_via_session_grant"


def test_rate_limit_is_per_tenant(tmp_path, monkeypatch):
    _custom_policy(tmp_path, monkeypatch,
                   lambda raw: raw["rate_limits"].update({"medium_per_hour": 1}))
    assert _gate("run_read_tool", {"tool": "x"}, tenant="t-a")["decision"] == "allow"
    assert _gate("run_read_tool", {"tool": "x"}, tenant="t-a")["decision"] == "deny"
    # a different tenant has its own bucket
    assert _gate("run_read_tool", {"tool": "x"}, tenant="t-b")["decision"] == "allow"


def test_reset_tenant_rate_state_clears_only_that_tenant(tmp_path, monkeypatch):
    monkeypatch.setenv("LEAF_AGENT_STORE", "legacy")
    _custom_policy(tmp_path, monkeypatch,
                   lambda raw: raw["rate_limits"].update({"medium_per_hour": 1}))
    for tenant in ("acme_corp", "acme-corp", "acmexcorp"):
        assert _gate("run_read_tool", {"tool": "x"}, tenant=tenant)["decision"] == "allow"
    path = agent_gate.rate_file()
    buckets = json.loads(path.read_text(encoding="utf-8"))
    buckets["acme_corp"]["high"] = [1.25, 2.5]
    buckets["acme-corp"]["low"] = [0.0, 1.23456789012345]
    path.write_text(json.dumps(buckets), encoding="utf-8")
    assert agent_gate.reset_tenant_rate_state("acme_corp", by="operator") == {
        "tenant_id": "acme_corp", "store": "legacy",
        "removed_categories": 2, "removed_stamps": 3,
    }
    del buckets["acme_corp"]
    assert json.loads(path.read_text(encoding="utf-8")) == buckets
    assert _gate("run_read_tool", {"tool": "x"}, tenant="acme_corp")["decision"] == "allow"
    for tenant in buckets:
        assert _gate("run_read_tool", {"tool": "x"}, tenant=tenant)["decision"] == "deny"
    before = path.read_bytes()
    assert agent_gate.reset_tenant_rate_state("absent", by="operator") == {
        "tenant_id": "absent", "store": "legacy",
        "removed_categories": 0, "removed_stamps": 0,
    }
    assert path.read_bytes() == before


def test_reset_tenant_rate_state_rejects_invalid_tenant_id_without_touching_snapshot(monkeypatch):
    path = agent_gate.rate_file()

    def forbidden(*args, **kwargs):
        pytest.fail("invalid input must fail before selecting a store, reading or locking")

    monkeypatch.setattr(agent_gate, "_using_postgres", forbidden)
    monkeypatch.setattr(agent_gate, "rate_file", forbidden)
    monkeypatch.setattr(agent_gate, "_snapshot_lock", forbidden)
    monkeypatch.setattr(agent_gate, "_read_rate_snapshot", forbidden)
    monkeypatch.setattr(agent_gate, "_audit_append", forbidden)
    monkeypatch.setattr(agent_gate, "_append_rate_reset_audit", forbidden)
    monkeypatch.setattr(agent_gate, "_state_lock", None)
    for present in (False, True):
        if present:
            path.write_bytes(b'{"other": {"low": [1.25]}}\n')
        before = path.read_bytes() if present else None
        for tenant in ("Acme Corp", "", "../x", 123):
            with pytest.raises(ValueError):
                agent_gate.reset_tenant_rate_state(tenant, by="operator")
        for by in ("", "   ", None, 123, "x" * 201):
            with pytest.raises(ValueError):
                agent_gate.reset_tenant_rate_state("acme_corp", by=by)
        assert (path.read_bytes() if path.exists() else None) == before
        assert not path.with_name(path.name + ".lock").exists()


def test_reset_tenant_rate_state_refuses_corrupt_snapshot_and_leaves_it_byte_identical(monkeypatch):
    monkeypatch.setenv("LEAF_AGENT_STORE", "legacy")
    path = agent_gate.rate_file()
    events = []
    monkeypatch.setattr(agent_gate, "_audit_append", events.append)
    monkeypatch.setattr(agent_gate, "_append_rate_reset_audit", events.append)
    for corrupt in (
        b"{nope", b"[]", b'{"t-gate": []}', b'{"t-gate": {"low": 1}}',
        b'{"t-gate": {"low": [true]}}', b'{"other": {"low": ["bad"]}}',
        b'{"t-gate": {"low": [NaN]}}', b'{"t-gate": {"low": [1e999]}}',
    ):
        path.write_bytes(corrupt)
        events.clear()
        with pytest.raises(ValueError):
            agent_gate.reset_tenant_rate_state("t-gate", by="operator")
        assert path.read_bytes() == corrupt
        assert events == []
        result = _gate("read_platform_state")
        assert result["decision"] == "deny"
        assert result["reason"].startswith("rate_state_unreadable")
        assert path.read_bytes() == corrupt


def test_reset_tenant_rate_state_holds_the_snapshot_lock_for_read_and_write(monkeypatch):
    from contextlib import contextmanager

    monkeypatch.setenv("LEAF_AGENT_STORE", "legacy")
    path = agent_gate.rate_file()
    path.write_text('{"target": {"low": [1.0]}, "other": {"low": [2.0]}}',
                    encoding="utf-8")
    real_lock = agent_gate._snapshot_lock
    real_read = agent_gate._read_rate_snapshot
    real_write = Path.write_text
    real_replace = Path.replace
    held = False
    operations = []

    @contextmanager
    def spy_lock(locked_path):
        nonlocal held
        assert locked_path == path
        assert agent_gate._state_lock.locked()
        with real_lock(locked_path):
            held = True
            try:
                yield
            finally:
                held = False

    def read(locked_path):
        assert held and agent_gate._state_lock.locked()
        operations.append("read")
        return real_read(locked_path)

    def write(tmp, *args, **kwargs):
        assert held and agent_gate._state_lock.locked()
        assert tmp == path.with_name(path.name + ".tmp")
        operations.append("write")
        return real_write(tmp, *args, **kwargs)

    def replace(tmp, target):
        assert held and agent_gate._state_lock.locked()
        assert tmp == path.with_name(path.name + ".tmp") and target == path
        operations.append("replace")
        return real_replace(tmp, target)

    monkeypatch.setattr(agent_gate, "_snapshot_lock", spy_lock)
    monkeypatch.setattr(agent_gate, "_read_rate_snapshot", read)
    monkeypatch.setattr(Path, "write_text", write)
    monkeypatch.setattr(Path, "replace", replace)
    monkeypatch.setattr(agent_gate, "_audit_append", lambda event: None)
    agent_gate.reset_tenant_rate_state("target", by="operator")
    assert operations == ["read", "write", "replace"]
    assert not held
    assert path.with_name(path.name + ".lock").exists()


def test_reset_tenant_rate_state_missing_snapshot_is_a_noop(monkeypatch):
    monkeypatch.delenv("LEAF_AGENT_STORE", raising=False)
    path = agent_gate.rate_file()
    assert not path.exists()
    assert agent_gate.reset_tenant_rate_state("target", by="operator") == {
        "tenant_id": "target", "store": "legacy",
        "removed_categories": 0, "removed_stamps": 0,
    }
    assert not path.exists()
    assert not path.with_name(path.name + ".tmp").exists()


def test_reset_tenant_rate_state_audits_the_reset(agent_env, monkeypatch):
    monkeypatch.setenv("LEAF_AGENT_STORE", "legacy")
    agent_gate.rate_file().write_text('{"target": {"low": [1.0, 2.0]}}', encoding="utf-8")
    for expected_stamps in (2, 0):
        result = agent_gate.reset_tenant_rate_state("target", by="o" * 200)
        assert result["removed_stamps"] == expected_stamps
    events = [json.loads(line) for line in
              (agent_env / "audit.jsonl").read_text(encoding="utf-8").splitlines()]
    assert len(events) == 2
    for event, count in zip(events, (2, 0)):
        assert event["kind"] == "rate_reset"
        assert event["tenant_id"] == "target"
        assert event["by"] == "o" * 200
        assert event["store"] == "legacy"
        assert event["removed_stamps"] == count
        assert event["removed_categories"] == (1 if count else 0)


def test_reset_tenant_rate_state_disk_full_after_staging_leaves_budget_and_no_audit(
    agent_env, monkeypatch,
):
    import errno

    monkeypatch.setenv("LEAF_AGENT_STORE", "legacy")
    path = agent_gate.rate_file()
    before = b'{\n  "target": {"low": [1.25, 2.5]}, "other": {"high": [3.75]}\n}\n'
    path.write_bytes(before)
    tmp = path.with_name(path.name + ".tmp")
    audit_path = agent_env / "audit.jsonl"
    audit_error = OSError(errno.ENOSPC, "audit volume full")

    def disk_full(*args, **kwargs):
        raise OSError(errno.ENOSPC, "volume still full")

    def fail_audit(event):
        assert json.loads(tmp.read_text(encoding="utf-8")) == {
            "other": {"high": [3.75]},
        }
        monkeypatch.setattr(Path, "write_bytes", disk_full)
        monkeypatch.setattr(Path, "write_text", disk_full)
        raise audit_error

    monkeypatch.setattr(agent_gate, "_append_rate_reset_audit", fail_audit)
    with pytest.raises(RuntimeError, match="audit write failed") as raised:
        agent_gate.reset_tenant_rate_state("target", by="operator")

    assert raised.value.__cause__ is audit_error
    assert path.read_bytes() == before
    assert agent_gate._read_rate_snapshot(path)["target"]["low"] == [1.25, 2.5]
    assert not audit_path.exists()
    assert not tmp.exists()


def test_reset_tenant_rate_state_staging_failure_changes_nothing(agent_env, monkeypatch):
    import errno

    monkeypatch.setenv("LEAF_AGENT_STORE", "legacy")
    path = agent_gate.rate_file()
    before = b'{"target": {"low": [1.25, 2.5]}, "other": {"high": [3.75]}}\n'
    path.write_bytes(before)
    tmp = path.with_name(path.name + ".tmp")
    real_write = Path.write_text
    staging_error = OSError(errno.ENOSPC, "snapshot volume full")

    def fail_staging(target, *args, **kwargs):
        assert target == tmp
        real_write(target, "{", encoding="utf-8")
        raise staging_error

    def forbidden_audit(event):
        pytest.fail("staging failure must not attempt an audit write")

    monkeypatch.setattr(Path, "write_text", fail_staging)
    monkeypatch.setattr(agent_gate, "_append_rate_reset_audit", forbidden_audit)
    with pytest.raises(RuntimeError, match="snapshot write failed") as raised:
        agent_gate.reset_tenant_rate_state("target", by="operator")

    assert raised.value.__cause__ is staging_error
    assert path.read_bytes() == before
    assert not (agent_env / "audit.jsonl").exists()
    assert not tmp.exists()


def test_reset_tenant_rate_state_replace_failure_after_audit_records_not_applied(
    agent_env, monkeypatch,
):
    monkeypatch.setenv("LEAF_AGENT_STORE", "legacy")
    path = agent_gate.rate_file()
    before = b'{"target": {"low": [1.25, 2.5]}, "other": {"high": [3.75]}}\n'
    path.write_bytes(before)
    tmp = path.with_name(path.name + ".tmp")
    audit_path = agent_env / "audit.jsonl"
    replace_error = OSError("snapshot replace refused")

    def fail_replace(source, target):
        assert source == tmp and target == path
        events = [json.loads(line) for line in
                  audit_path.read_text(encoding="utf-8").splitlines()]
        assert len(events) == 1 and events[0]["kind"] == "rate_reset"
        raise replace_error

    monkeypatch.setattr(Path, "replace", fail_replace)
    with pytest.raises(RuntimeError, match="snapshot replace failed after the audit event was written") as raised:
        agent_gate.reset_tenant_rate_state("target", by="operator")

    assert raised.value.__cause__ is replace_error
    assert path.read_bytes() == before
    events = [json.loads(line) for line in audit_path.read_text(encoding="utf-8").splitlines()]
    assert [event["kind"] for event in events] == ["rate_reset", "rate_reset_not_applied"]
    for event in events:
        assert event["tenant_id"] == "target"
        assert event["by"] == "operator"
        assert event["store"] == "legacy"
        assert event["removed_categories"] == 1
        assert event["removed_stamps"] == 2
    assert not tmp.exists()


def test_reset_tenant_rate_state_restores_the_snapshot_when_the_audit_write_fails(
    agent_env, monkeypatch,
):
    monkeypatch.setenv("LEAF_AGENT_STORE", "legacy")
    path = agent_gate.rate_file()
    before = b'{\n  "target": {"low": [1.25, 2.5]}, "other": {"high": [3.75]}\n}\n'
    path.write_bytes(before)
    audit_path = agent_env / "audit.jsonl"
    # A file cannot be an audit directory, on Windows or POSIX.
    blocked_parent = agent_env / "not-a-directory"
    blocked_parent.write_bytes(b"blocked")
    monkeypatch.setenv("LEAF_AGENT_AUDIT", str(blocked_parent / "audit.jsonl"))

    with pytest.raises(RuntimeError, match="audit write failed"):
        agent_gate.reset_tenant_rate_state("target", by="operator")

    assert path.read_bytes() == before
    assert agent_gate._read_rate_snapshot(path)["target"]["low"] == [1.25, 2.5]
    assert not audit_path.exists()
    assert not (blocked_parent / "audit.jsonl").exists()
    assert blocked_parent.read_bytes() == b"blocked"


def test_tenant_agent_disabled_denies():
    agent_policy.set_tenant_agent_disabled("t-off", True)
    res = _gate("read_platform_state", tenant="t-off")
    assert res["decision"] == "deny"
    assert res["reason"] == "tenant_agent_disabled"
    agent_policy.set_tenant_agent_disabled("t-off", False)
    assert _gate("read_platform_state", tenant="t-off")["decision"] == "allow"


def test_tenant_disabled_wins_over_unknown_action_but_loses_to_kill_switch():
    """Chain-order pin for the tenant kill flag's slot: after the global kill
    switch (1), before the catalog lookup (2)."""
    agent_policy.set_tenant_agent_disabled("t-off2", True)
    res = _gate("no_such_action", tenant="t-off2")
    assert res["decision"] == "deny"
    assert res["reason"] == "tenant_agent_disabled"
    agent_gate.kill_file().write_text("drill\n", encoding="utf-8")
    res2 = _gate("no_such_action", tenant="t-off2")
    assert res2["reason"].startswith("kill_switch_active")


# --------------------------------------------------------------------------- #
# policy tiers
# --------------------------------------------------------------------------- #
def test_auto_allows_with_policy_and_rung():
    res = _gate("read_platform_state")
    assert res == {"decision": "allow", "reason": "allow", "policy": "auto", "rung": 1}


def test_request_confirmation_mints_a_confirmation_id_at_rung_zero():
    """The UI-consent tool (wire contract section 5): converseLoop consults the
    REAL gate for it, so it must be in the catalog at rung 0 — otherwise every
    confirmation card dies as unknown_action. always-confirm is what MINTS the
    id: only the app's pending store may issue one (section 6)."""
    res = _gate("request_confirmation", {"kind": "write_confirm", "payload": {"tool": "add-panel"}})
    assert res["decision"] == "awaiting_approval"
    assert res["policy"] == "always-confirm"
    assert res["rung"] == 0
    assert res["confirmation_id"]
    # bare-minimum harness shape (payload optional) also reaches the same tier
    assert _gate("request_confirmation", {"kind": "confirm"})["decision"] == "awaiting_approval"


def test_confirm_once_flow_and_session_grant_persists():
    args = {"tool": "add-panel", "params": {"n": 2}, "dwg": "rooftop_demo"}
    first = _gate("submit_live_solve", args, session="s-A")
    assert first["decision"] == "awaiting_approval"
    cid = first["confirmation_id"]
    assert cid

    ok, record, reason = agent_gate.grant_approval(cid, by="t-gate")
    assert ok and record["granted"] and reason == "granted"

    # re-invoke carries confirmation_id inside args (wire contract §7)
    resumed = _gate("submit_live_solve", dict(args, confirmation_id=cid), session="s-A")
    assert resumed["decision"] == "allow"
    assert resumed["reason"] == "allow_via_approval"

    # confirm-once persisted per session: same session skips the chip...
    again = _gate("submit_live_solve", args, session="s-A")
    assert again["decision"] == "allow"
    assert again["reason"] == "allow_via_session_grant"
    # ...a DIFFERENT session files a fresh approval
    other = _gate("submit_live_solve", args, session="s-B")
    assert other["decision"] == "awaiting_approval"
    assert other["confirmation_id"] != cid


def test_author_tool_confirm_once_grant_is_scoped_to_app_session(monkeypatch):
    monkeypatch.setenv("LEAF_AGENT_STORE", "legacy")
    monkeypatch.setenv("LEAF_CUSTOMIZATION_R5_MODE", "all")
    monkeypatch.setenv("LEAF_STUDIO_PLAN_MODE", "all")
    monkeypatch.setattr(agent_gate, "_plan_first_session", lambda *_: False)
    subject = "auth0|alice"
    args = {"description": "Build a report tool"}

    def call(app_session, turn, **extra_args):
        return agent_gate.gate(
            "t-gate", "s-shared", turn, "author_tool", {**args, **extra_args},
            FULL_CAPS, subject=subject, policy_session_id=app_session, plan_mode=False,
        )

    first = call("app-a", "a-request")
    assert first["decision"] == "awaiting_approval"
    first_id = first["confirmation_id"]
    assert agent_gate.grant_approval(first_id, by=subject)[0]
    resumed = call("app-a", "a-resume", confirmation_id=first_id)
    assert (resumed["decision"], resumed["reason"]) == ("allow", "allow_via_approval")
    repeat = call("app-a", "a-repeat")
    assert (repeat["decision"], repeat["reason"]) == ("allow", "allow_via_session_grant")

    second = call("app-b", "b-request")
    assert second["decision"] == "awaiting_approval"
    second_id = second["confirmation_id"]
    assert second_id != first_id
    assert agent_gate.grant_approval(second_id, by=subject)[0]
    resumed = call("app-b", "b-resume", confirmation_id=second_id)
    assert (resumed["decision"], resumed["reason"]) == ("allow", "allow_via_approval")
    repeat = call("app-b", "b-repeat")
    assert (repeat["decision"], repeat["reason"]) == ("allow", "allow_via_session_grant")


def test_confirm_once_without_app_session_keeps_legacy_grant_target(monkeypatch):
    monkeypatch.setenv("LEAF_AGENT_STORE", "legacy")
    monkeypatch.setattr(agent_gate, "_plan_first_session", lambda *_: False)
    action = "submit_live_solve"
    args = {"tool": "add-panel"}
    subject = "auth0|alice"
    first = _gate(action, args, subject=subject)
    assert first["decision"] == "awaiting_approval"
    cid = first["confirmation_id"]
    assert agent_gate.grant_approval(cid, by=subject)[0]
    resumed = _gate(action, dict(args, confirmation_id=cid), subject=subject)
    assert (resumed["decision"], resumed["reason"]) == ("allow", "allow_via_approval")
    assert agent_gate.has_session_grant(
        "t-gate", "s-1", action, ["tool", "add-panel", "subject", subject],
    )

    repeat = _gate(action, args, subject=subject)
    assert (repeat["decision"], repeat["reason"]) == ("allow", "allow_via_session_grant")
    scoped = agent_gate.gate(
        "t-gate", "s-1", "scoped-turn", action, args, FULL_CAPS,
        subject=subject, policy_session_id="app-a", plan_mode=False,
    )
    assert scoped["decision"] == "awaiting_approval"
    assert scoped["confirmation_id"] != cid


def test_granted_approval_redeems_exactly_once_always_confirm():
    """Single-use pin: within the 300s TTL a granted always-confirm approval
    must not be replayable — one human click authorizes ONE execution, not a
    rate-limit budget of duplicates."""
    args = {
        "change_set_id": "7f3a51f0-9d9a-43be-8d29-cbdba31249c8",
        "staged_commit": "b" * 40,
        "catalog_digest": "b" * 64,
        "platform_release": "release-1",
        "workspace_contract_digest": "f" * 64,
        "idempotency_key": "publish-once",
    }
    first = _gate("register_tool", args, session="s-once")
    cid = first["confirmation_id"]
    agent_gate.grant_approval(cid)
    resumed = _gate("register_tool", dict(args, confirmation_id=cid), session="s-once")
    assert resumed["reason"] == "allow_via_approval"
    replay = _gate("register_tool", dict(args, confirmation_id=cid), session="s-once")
    assert replay["decision"] == "deny"
    assert replay["reason"] == "approval_consumed"
    assert agent_gate.read_pending(cid)["consumed_at"]


def test_drawing_write_requires_fresh_approval_for_every_execution():
    """One approved drawing mutation must not authorize a later mutation."""
    args = {
        "tool": "add-panel",
        "params": {"n": 2},
        "dwg": "rooftop_demo",
    }
    first = _gate("run_write_tool", args, session="s-write")
    assert first["decision"] == "awaiting_approval"
    assert first["policy"] == "always-confirm"
    agent_gate.grant_approval(first["confirmation_id"])
    resumed = _gate(
        "run_write_tool",
        dict(args, confirmation_id=first["confirmation_id"]),
        session="s-write",
    )
    assert resumed["reason"] == "allow_via_approval"

    again = _gate("run_write_tool", args, session="s-write")
    assert again["decision"] == "awaiting_approval"
    assert again["policy"] == "always-confirm"
    assert again["confirmation_id"] != first["confirmation_id"]
    assert agent_gate.has_session_grant(
        "t-gate", "s-write", "run_write_tool", agent_gate.grant_target(args)
    ) is False


def test_falsy_consumed_stamp_still_denies_the_replay():
    """`consumed_at` has INVERSE polarity to granted/denied: falsy reads as
    "not yet consumed". A truthiness check therefore let a spent approval be
    replayed by corrupting the stamp to null / "" / 0 — the gate must key on
    the field being PRESENT."""
    # request_confirmation is always-confirm (so no session grant covers the
    # repeat, unlike confirm-once) and rate category low/120-per-hour (so the
    # loop cannot exhaust the budget and deny for the wrong reason). The replay
    # must reuse the SAME session: the record is session-bound, and a different
    # session denies earlier as args_mismatch, never reaching the stamp check.
    for i, falsy in enumerate((None, "", 0)):
        session = f"s-falsy-{i}"
        args = {"kind": f"probe-{i}"}
        first = _gate("request_confirmation", args, session=session)
        cid = first["confirmation_id"]
        agent_gate.grant_approval(cid)
        assert _gate("request_confirmation", dict(args, confirmation_id=cid),
                     session=session)["reason"] == "allow_via_approval"
        # corrupt the spent stamp the way a partial write or hand-edit would
        record = agent_gate.read_pending(cid)
        record["consumed_at"] = falsy
        agent_gate._write_pending(record)
        replay = _gate("request_confirmation", dict(args, confirmation_id=cid),
                       session=session)
        assert replay["decision"] == "deny", f"replayed with consumed_at={falsy!r}"
        # "" is a str so it survives boundary validation and denies as consumed;
        # None/0 are not, so read_pending rejects the record even earlier. Both
        # deny — which is the property under test.
        assert replay["reason"] in ("approval_consumed", "approval_not_found")


def test_non_bool_granted_is_not_authorization():
    """A truth test on a corrupted field is an authorization decision made by
    accident: "false" is a truthy STRING and 1 is not the bool this code wrote.
    read_pending type-validates at the boundary, so these read as absent."""
    for i, bogus in enumerate(("false", "true", 1, "yes", [], {})):
        session = f"s-bogus-{i}"
        args = {"tool": f"add-panel-{i}"}
        first = _gate("run_write_tool", args, session=session)
        cid = first["confirmation_id"]
        record = agent_gate.read_pending(cid)
        record["granted"] = bogus
        agent_gate._write_pending(record)
        out = _gate("run_write_tool", dict(args, confirmation_id=cid), session=session)
        assert out["decision"] == "deny", f"granted={bogus!r} authorized the call"


def test_failed_reread_under_lock_denies_instead_of_reusing_the_stale_record():
    """Re-reading under the lock IS the replay guard. Falling back to the
    pre-lock copy on a failed re-read hands back a still-unconsumed record and
    reopens the window the lock exists to close."""
    args = {
        "change_set_id": "7f3a51f0-9d9a-43be-8d29-cbdba31249c8",
        "staged_commit": "e" * 40,
        "catalog_digest": "e" * 64,
        "platform_release": "release-1",
        "workspace_contract_digest": "f" * 64,
        "idempotency_key": "publish-reread",
    }
    first = _gate("register_tool", args, session="s-reread")
    cid = first["confirmation_id"]
    agent_gate.grant_approval(cid)

    real_read = agent_gate.read_pending
    calls = {"n": 0}

    def flaky(confirmation_id):
        calls["n"] += 1
        return real_read(confirmation_id) if calls["n"] == 1 else None

    agent_gate.read_pending = flaky
    try:
        out = _gate("register_tool", dict(args, confirmation_id=cid), session="s-reread")
    finally:
        agent_gate.read_pending = real_read
    assert out["decision"] == "deny"
    assert out["reason"] == "approval_unreadable"


def test_confirm_once_replay_denies_but_grant_covers_repeats():
    """Confirm-once consumes the record too; repeats in the session ride the
    session grant, never a re-redeemed approval."""
    args = {"tool": "add-panel"}
    first = _gate("submit_live_solve", args, session="s-consume")
    cid = first["confirmation_id"]
    agent_gate.grant_approval(cid)
    assert _gate("submit_live_solve", dict(args, confirmation_id=cid),
                 session="s-consume")["reason"] == "allow_via_approval"
    replay = _gate("submit_live_solve", dict(args, confirmation_id=cid), session="s-consume")
    assert replay["decision"] == "deny"
    assert replay["reason"] == "approval_consumed"
    # the plain (no-id) repeat still allows — via the grant, not the record
    again = _gate("submit_live_solve", args, session="s-consume")
    assert again["reason"] == "allow_via_session_grant"


def test_session_grant_does_not_cross_to_another_tool():
    """One chip names ONE tool. Approving a benign write must not silently
    authorize a different, destructive write in the same session."""
    benign = {"tool": "add-panel"}
    first = _gate("submit_live_solve", benign, session="s-tools")
    agent_gate.grant_approval(first["confirmation_id"])
    assert _gate("submit_live_solve", dict(benign, confirmation_id=first["confirmation_id"]),
                 session="s-tools")["reason"] == "allow_via_approval"
    # the SAME tool rides the grant...
    assert _gate("submit_live_solve", benign, session="s-tools")["reason"] == "allow_via_session_grant"
    # ...a DIFFERENT tool under the same action still needs its own chip
    other = _gate("submit_live_solve", {"tool": "delete-everything"}, session="s-tools")
    assert other["decision"] == "awaiting_approval"


def test_session_grant_does_not_cross_to_another_tenant():
    """has_session_grant is tenant-scoped: a tenant presenting someone else's
    session id inherits nothing."""
    args = {"tool": "add-panel"}
    first = _gate("submit_live_solve", args, tenant="t-A", session="s-shared")
    agent_gate.grant_approval(first["confirmation_id"])
    assert _gate("submit_live_solve", dict(args, confirmation_id=first["confirmation_id"]),
                 tenant="t-A", session="s-shared")["reason"] == "allow_via_approval"
    assert _gate("submit_live_solve", args, tenant="t-A",
                 session="s-shared")["reason"] == "allow_via_session_grant"
    other = _gate("submit_live_solve", args, tenant="t-other", session="s-shared")
    assert other["decision"] == "awaiting_approval"


def test_legacy_grant_file_grants_nothing():
    """An old (session -> action) entry names neither tenant nor tool, so it
    cannot be re-keyed — it must be ignored, not trusted."""
    agent_gate.grants_file().parent.mkdir(parents=True, exist_ok=True)
    agent_gate.grants_file().write_text(
        json.dumps({"s-legacy": {"submit_live_solve": "2026-01-01T00:00:00Z"}}),
        encoding="utf-8")
    res = _gate("submit_live_solve", {"tool": "add-panel"}, session="s-legacy")
    assert res["decision"] == "awaiting_approval"


def test_planted_grant_key_with_no_timestamp_authorizes_nothing():
    """The grant's VALUE is the authorization, not the key's presence. A v2
    snapshot carrying the exact key with a null / empty / non-timestamp value is
    a key someone planted — honouring it would dispatch a write with no chip."""
    args = {"tool": "add-panel"}
    key = agent_gate._grant_key("t-gate", "s-planted", "submit_live_solve",
                                agent_gate.grant_target(args))
    for bogus in (None, "", 0, True, [], {}, "not-a-timestamp"):
        agent_gate.grants_file().parent.mkdir(parents=True, exist_ok=True)
        agent_gate.grants_file().write_text(
            json.dumps({"v": 2, "grants": {key: bogus}}), encoding="utf-8")
        assert agent_gate.has_session_grant(
            "t-gate", "s-planted", "submit_live_solve",
            agent_gate.grant_target(args)) is False, f"value {bogus!r} granted"
        res = _gate("submit_live_solve", args, session="s-planted")
        assert res["decision"] == "awaiting_approval", f"value {bogus!r} skipped the chip"


def test_one_malformed_entry_rejects_the_whole_grants_snapshot():
    """A snapshot this module cannot read is not a set of grants to salvage —
    the cost of rejecting is one extra confirmation chip."""
    args = {"tool": "add-panel"}
    first = _gate("submit_live_solve", args, session="s-mixed")
    agent_gate.grant_approval(first["confirmation_id"])
    assert _gate("submit_live_solve", dict(args, confirmation_id=first["confirmation_id"]),
                 session="s-mixed")["reason"] == "allow_via_approval"
    assert _gate("submit_live_solve", args, session="s-mixed")["reason"] == "allow_via_session_grant"
    # now corrupt a SIBLING entry: the real grant must stop being honoured too
    raw = json.loads(agent_gate.grants_file().read_text(encoding="utf-8"))
    raw["grants"]["[\"t-x\",\"s-x\",\"submit_live_solve\",[\"none\"]]"] = None
    agent_gate.grants_file().write_text(json.dumps(raw), encoding="utf-8")
    assert _gate("submit_live_solve", args, session="s-mixed")["decision"] == "awaiting_approval"


def test_approval_record_copied_under_another_id_denies():
    """A record names the file it lives in, and the consumed stamp is written
    back through that name. Copying granted record A into id B's path would let
    a redemption through B stamp A consumed while B stayed unconsumed — and B
    would then replay for the rest of the TTL."""
    args = {"tool": "add-panel"}
    first = _gate("run_write_tool", args, session="s-copy")
    cid = first["confirmation_id"]
    agent_gate.grant_approval(cid)
    body = agent_gate._approval_path(cid).read_text(encoding="utf-8")
    other = "b" * 16
    (agent_gate.approvals_dir() / f"{other}.json").write_text(body, encoding="utf-8")

    res = _gate("run_write_tool", dict(args, confirmation_id=other), session="s-copy")
    assert res["decision"] == "deny"
    assert res["reason"] == "approval_not_found"
    # the ORIGINAL must be untouched — not consumed by someone else's redemption
    assert "consumed_at" not in agent_gate.read_pending(cid)
    # an id ALIAS (same file after the alnum sanitize) is not the minted id either
    alias = cid[:4] + "-" + cid[4:]
    aliased = _gate("run_write_tool", dict(args, confirmation_id=alias), session="s-copy")
    assert aliased["decision"] == "deny"
    assert aliased["reason"] == "approval_not_found"
    # ...and the real id still redeems exactly once
    assert _gate("run_write_tool", dict(args, confirmation_id=cid),
                 session="s-copy")["reason"] == "allow_via_approval"


def test_non_bool_entitlement_value_is_not_a_capability():
    """entitlements_for() resolves every capability to a real bool, so anything
    else is a map the gate cannot read — and "false" is a TRUTHY string."""
    for bogus in ("false", "true", 1, "yes", [1]):
        caps = dict(FULL_CAPS, run_read=bogus)
        res = _gate("run_read_tool", {"tool": "layer-report"}, caps=caps)
        assert res["decision"] == "deny", f"run_read={bogus!r} authorized the call"
        assert res["reason"] == "entitlement_required: tier lacks 'run_read'"


def test_cross_session_confirmation_id_denies_as_mismatch():
    """An approval filed in session A must not redeem in session B of the same
    tenant — redeeming there would plant a confirm-once grant in a session that
    was never shown the chip."""
    args = {"tool": "add-panel"}
    first = _gate("run_write_tool", args, session="s-filed")
    cid = first["confirmation_id"]
    agent_gate.grant_approval(cid)
    res = _gate("run_write_tool", dict(args, confirmation_id=cid), session="s-other")
    assert res["decision"] == "deny"
    assert res["reason"] == "args_mismatch"
    assert agent_gate.has_session_grant("t-gate", "s-other", "run_write_tool",
                                        agent_gate.grant_target(args)) is False
    # the filing session still redeems normally
    assert _gate("run_write_tool", dict(args, confirmation_id=cid),
                 session="s-filed")["reason"] == "allow_via_approval"


def test_args_mismatch_after_approval_denies():
    args = {"tool": "add-panel", "params": {"n": 2}}
    first = _gate("run_write_tool", args)
    cid = first["confirmation_id"]
    agent_gate.grant_approval(cid)
    drifted = dict(args, params={"n": 999}, confirmation_id=cid)
    res = _gate("run_write_tool", drifted)
    assert res["decision"] == "deny"
    assert res["reason"] == "args_mismatch"


def test_cross_tenant_confirmation_id_denies_as_mismatch():
    first = _gate("run_write_tool", {"tool": "add-panel"}, tenant="t-owner")
    cid = first["confirmation_id"]
    agent_gate.grant_approval(cid)
    res = _gate("run_write_tool", {"tool": "add-panel", "confirmation_id": cid},
                tenant="t-thief")
    assert res["decision"] == "deny"
    assert res["reason"] == "args_mismatch"


def test_denied_approval_denies_resume():
    first = _gate("run_write_tool", {"tool": "add-panel"})
    cid = first["confirmation_id"]
    agent_gate.deny_approval(cid)
    res = _gate("run_write_tool", {"tool": "add-panel", "confirmation_id": cid})
    assert res["decision"] == "deny"
    assert res["reason"] == "approval_denied"


def test_unknown_confirmation_id_denies():
    res = _gate("run_write_tool", {"tool": "add-panel", "confirmation_id": "deadbeef"})
    assert res["decision"] == "deny"
    assert res["reason"] == "approval_not_found"


def _backdate(cid: str) -> None:
    record = agent_gate.read_pending(cid)
    record["expires_at"] = "2000-01-01T00:00:00Z"
    agent_gate._write_pending(record)


def test_ttl_expiry_auto_denies_resume():
    first = _gate("run_write_tool", {"tool": "add-panel"})
    cid = first["confirmation_id"]
    agent_gate.grant_approval(cid)
    _backdate(cid)
    res = _gate("run_write_tool", {"tool": "add-panel", "confirmation_id": cid})
    assert res["decision"] == "deny"
    assert res["reason"] == "approval_expired"
    # the record was durably auto-denied
    assert agent_gate.read_pending(cid)["denied"] is True


def test_grant_refuses_expired_request():
    first = _gate("run_write_tool", {"tool": "add-panel"})
    cid = first["confirmation_id"]
    _backdate(cid)
    ok, record, reason = agent_gate.grant_approval(cid)
    assert not ok and reason == "expired"
    assert record["denied"] is True  # expiry racing the click auto-denies


def test_pending_not_yet_decided_stays_awaiting():
    first = _gate("run_write_tool", {"tool": "add-panel"})
    cid = first["confirmation_id"]
    res = _gate("run_write_tool", {"tool": "add-panel", "confirmation_id": cid})
    assert res["decision"] == "awaiting_approval"
    assert res["confirmation_id"] == cid


def test_always_confirm_never_persists_session_grant():
    args = {
        "change_set_id": "7f3a51f0-9d9a-43be-8d29-cbdba31249c8",
        "staged_commit": "a" * 40,
        "catalog_digest": "a" * 64,
        "platform_release": "release-1",
        "workspace_contract_digest": "f" * 64,
        "idempotency_key": "publish-always-confirm",
    }
    first = _gate("register_tool", args, session="s-R")
    assert first["decision"] == "awaiting_approval"
    cid = first["confirmation_id"]
    agent_gate.grant_approval(cid)
    resumed = _gate("register_tool", dict(args, confirmation_id=cid), session="s-R")
    assert resumed["decision"] == "allow"
    # the NEXT call in the SAME session must file a FRESH approval
    again = _gate("register_tool", args, session="s-R")
    assert again["decision"] == "awaiting_approval"
    assert again["confirmation_id"] != cid
    assert agent_gate.has_session_grant("t-gate", "s-R", "register_tool",
                                        agent_gate.grant_target(args)) is False


def test_tenant_overlay_tightens_gate(tmp_path):
    agent_policy.tenants_file().write_text(json.dumps({
        "t-tight": {"overlay": {"run_read_tool": {"policy": "confirm-once"}}}
    }), encoding="utf-8")
    res = _gate("run_read_tool", {"tool": "layer-report"}, tenant="t-tight")
    assert res["decision"] == "awaiting_approval"
    assert res["policy"] == "confirm-once"
    # untightened tenant still auto-allows
    assert _gate("run_read_tool", {"tool": "layer-report"}, tenant="t-loose")["decision"] == "allow"


def test_corrupt_policy_file_fails_closed(tmp_path, monkeypatch):
    bad = tmp_path / "bad_policy.json"
    bad.write_text("{nope", encoding="utf-8")
    monkeypatch.setenv("LEAF_AGENT_POLICY_FILE", str(bad))
    res = _gate("read_platform_state")
    assert res["decision"] == "deny"
    assert res["reason"].startswith("policy_load_failed")


def test_tier_override_reaches_gate(tmp_path, monkeypatch):
    _custom_policy(tmp_path, monkeypatch, lambda raw: raw.update(
        {"tier_overrides": {"hosted_pro": {"submit_live_solve": {"policy": "auto"}}}}))
    res = _gate("submit_live_solve", {"tool": "add-panel"}, tier="hosted_pro")
    assert res["decision"] == "allow"
    res2 = _gate("submit_live_solve", {"tool": "add-panel"}, tier="hosted_starter")
    assert res2["decision"] == "awaiting_approval"


# --------------------------------------------------------------------------- #
# fail-closed state files (rate snapshot, tenant state)
# --------------------------------------------------------------------------- #
def test_corrupt_rate_state_denies_instead_of_going_unlimited():
    """An unreadable budget is NOT "no budget": a corrupt snapshot must deny
    every call, not hydrate an empty bucket and hand out unlimited runs."""
    agent_gate.rate_file().write_text("{nope", encoding="utf-8")
    for _ in range(3):
        res = _gate("read_platform_state")
        assert res["decision"] == "deny"
        assert res["reason"].startswith("rate_state_unreadable")
    # a structurally wrong (but parseable) snapshot fails closed the same way
    agent_gate.rate_file().write_text('["not", "a", "mapping"]', encoding="utf-8")
    assert _gate("read_platform_state")["reason"].startswith("rate_state_unreadable")


def test_unwritable_rate_snapshot_denies(tmp_path, monkeypatch):
    """The snapshot is the AUTHORITY, so a unit that cannot be recorded is a
    unit that was never spent — a restart would hand the budget back. Deny."""
    blocker = tmp_path / "blocker"  # a FILE where the snapshot's parent dir must be
    blocker.write_text("not a directory", encoding="utf-8")
    monkeypatch.setenv("LEAF_AGENT_RATE_FILE", str(blocker / "rate.json"))
    res = _gate("read_platform_state")
    assert res["decision"] == "deny"
    assert res["reason"].startswith("rate_state_unwritable")


def test_corrupt_timestamp_denies_instead_of_erasing_spent_units():
    """A malformed stamp makes the whole bucket unreadable. Dropping it would
    silently ERASE spent units — the corrupt-snapshot hole from the other side."""
    agent_gate.rate_file().parent.mkdir(parents=True, exist_ok=True)
    agent_gate.rate_file().write_text(
        json.dumps({"t-gate": {"low": [1.0, "not-a-timestamp", 2.0]}}), encoding="utf-8")
    res = _gate("read_platform_state")
    assert res["decision"] == "deny"
    assert res["reason"].startswith("rate_state_unreadable")
    # booleans are ints in Python — they must not pass as stamps either
    agent_gate.rate_file().write_text(
        json.dumps({"t-gate": {"low": [True]}}), encoding="utf-8")
    assert _gate("read_platform_state")["reason"].startswith("rate_state_unreadable")


def test_non_finite_stamps_deny_instead_of_restoring_budget(tmp_path, monkeypatch):
    """python's json PARSES the non-standard literals NaN / Infinity. A NaN
    stamp is budget erasure: every comparison against it is False, so the window
    filter drops it and hands the spent unit back."""
    _custom_policy(tmp_path, monkeypatch,
                   lambda raw: raw["rate_limits"].update({"low_per_hour": 1}))
    agent_gate.rate_file().parent.mkdir(parents=True, exist_ok=True)
    for literal in ("NaN", "Infinity", "-Infinity"):
        # a spent bucket at the 1/hour cap, with the spent stamp corrupted
        agent_gate.rate_file().write_text(
            '{"t-gate": {"low": [%s]}}' % literal, encoding="utf-8")
        res = _gate("read_platform_state")
        assert res["decision"] == "deny", f"{literal} restored the budget"
        assert res["reason"].startswith("rate_state_unreadable")


def test_normal_rate_path_allows_and_counts_exactly_once(tmp_path, monkeypatch):
    """The happy path still spends exactly one unit per allowed call, and the
    durable snapshot is what it spends from."""
    _custom_policy(tmp_path, monkeypatch,
                   lambda raw: raw["rate_limits"].update({"low_per_hour": 2}))
    assert _gate("read_platform_state")["decision"] == "allow"
    snapshot = json.loads(agent_gate.rate_file().read_text(encoding="utf-8"))
    assert len(snapshot["t-gate"]["low"]) == 1
    assert _gate("read_platform_state")["decision"] == "allow"
    snapshot = json.loads(agent_gate.rate_file().read_text(encoding="utf-8"))
    assert len(snapshot["t-gate"]["low"]) == 2
    third = _gate("read_platform_state")
    assert third["decision"] == "deny"
    assert third["reason"] == "rate_limit_exceeded: low (2/2)"


def test_corrupt_tenant_state_file_denies_at_the_gate():
    """The tenant file carries only TIGHTENINGS (kill flag, tighten-only
    overlay), so an unreadable one denies rather than resolving permissive."""
    agent_policy.tenants_file().write_text("{nope", encoding="utf-8")
    res = _gate("read_platform_state")
    assert res["decision"] == "deny"
    assert res["reason"].startswith("tenant_state_load_failed")


# --------------------------------------------------------------------------- #
# revalidate — the refreshed action is re-CHECKED, not just re-read
# --------------------------------------------------------------------------- #
def _staged_policy(tmp_path, monkeypatch, mutate):
    """First load_policy() call yields the shipped catalog, every later one the
    mutated catalog — i.e. an operator edit landing between the step-2 catalog
    read and the step-5 revalidate, mid-chain."""
    raw = json.loads((SERVER_DIR / "agent_policy.json").read_text(encoding="utf-8"))
    mutate(raw)
    edited = tmp_path / "edited_policy.json"
    edited.write_text(json.dumps(raw), encoding="utf-8")
    before = agent_policy.load_policy(SERVER_DIR / "agent_policy.json")
    after = agent_policy.load_policy(edited)
    calls = {"n": 0}

    def _staged(path=None):
        calls["n"] += 1
        return before if calls["n"] == 1 else after

    monkeypatch.setattr(agent_policy, "load_policy", _staged)


def test_revalidate_rechecks_entitlement_against_refreshed_action(tmp_path, monkeypatch):
    """The mid-chain reload can change required_capability; the step-4 pass was
    against the OLD definition, so the call must not execute under the new one."""
    _staged_policy(tmp_path, monkeypatch, lambda raw: raw["actions"]["run_read_tool"].update(
        {"required_capability": "deploy"}))
    caps = dict(FULL_CAPS, deploy=False)
    res = _gate("run_read_tool", {"tool": "layer-report"}, caps=caps)
    assert res["decision"] == "deny"
    assert res["reason"] == "entitlement_required: tier lacks 'deploy'"


def test_revalidate_rechecks_args_schema_against_refreshed_action(tmp_path, monkeypatch):
    def _tighten(raw):
        raw["actions"]["run_read_tool"]["args_schema"]["required"] = ["tool", "dwg"]

    _staged_policy(tmp_path, monkeypatch, _tighten)
    res = _gate("run_read_tool", {"tool": "layer-report"})  # legal under the OLD schema
    assert res["decision"] == "deny"
    assert res["reason"].startswith("invalid_args")


# --------------------------------------------------------------------------- #
# args binding
# --------------------------------------------------------------------------- #
# --------------------------------------------------------------------------- #
# listing
# --------------------------------------------------------------------------- #
def test_list_pending_reads_through_the_validating_reader():
    """The listing must use read_pending like every other consumer: a scalar
    JSON body has no .get() (it crashed the listing) and a falsy-but-malformed
    decision flag showed a corrupt record as an awaiting approval."""
    real = _gate("run_write_tool", {"tool": "add-panel"}, session="s-list")
    cid = real["confirmation_id"]
    root = agent_gate.approvals_dir()
    (root / "aaaaaaaaaaaaaaaa.json").write_text("123", encoding="utf-8")  # scalar body
    corrupt = agent_gate.read_pending(cid)
    corrupt["confirmation_id"] = "c" * 16
    corrupt["granted"] = 0  # falsy, but not the bool this module writes
    (root / "cccccccccccccccc.json").write_text(json.dumps(corrupt), encoding="utf-8")

    pending = agent_gate.list_pending()
    assert [r["confirmation_id"] for r in pending] == [cid]
    assert agent_gate.list_pending(tenant_id="t-gate")[0]["confirmation_id"] == cid
    assert agent_gate.list_pending(tenant_id="t-nobody") == []


def test_canonical_hash_excludes_confirmation_id():
    args = {"tool": "add-panel", "params": {"n": 2}}
    with_id = dict(args, confirmation_id="abc123")
    assert agent_gate.canonical_args_hash(args) == agent_gate.canonical_args_hash(with_id)
    assert agent_gate.canonical_args_hash(args) != agent_gate.canonical_args_hash(
        {"tool": "add-panel", "params": {"n": 3}})


# --- CAD X1: run actions accept the harness's project pins ------------------

_RUN_PIN_ACTIONS = ("run_read_tool", "run_write_tool", "run_drawing_edit_tool",
                    "run_solve_tool", "submit_live_solve")

_PIN_POLICIES = {
    "shipped_json": lambda: agent_policy.load_policy(SERVER_DIR / "agent_policy.json"),
    "hardcoded": lambda: agent_policy._parse(agent_policy._HARDCODED_DEFAULTS),
}


def _project_binding():
    return {"schema": "leaf.project-execution-context.v1",
            "organization_id": str(uuid4()), "project_id": str(uuid4()),
            "drawing_id": str(uuid4()), "input_version_id": str(uuid4()),
            "intake_sha256": "a" * 64}


def _pinned_run_args(name):
    binding = _project_binding()
    args = {"tool": "solar-solve-proposal" if name == "run_solve_tool" else "measure-panel-area",
            "params": {}, "dwg": "d1", "catalog_digest": "c", "catalog_commit": "a" * 40,
            "effective_catalog_digest": "e", "tool_manifest_sha256": "f" * 64,
            "drawing_version": 2, "expected_drawing_head": 2,
            "project_execution_context": binding,
            "input_version_id": binding["input_version_id"],
            "intake_sha256": binding["intake_sha256"]}
    if name == "run_solve_tool":
        args["solve_context"] = {"frame_ref": "frame-1", "expected_rev": 0, "phase": "initial"}
    return args


@pytest.mark.parametrize("policy_name", sorted(_PIN_POLICIES))
@pytest.mark.parametrize("name", _RUN_PIN_ACTIONS)
def test_run_actions_accept_project_pins(name, policy_name):
    policy = _PIN_POLICIES[policy_name]()
    args = _pinned_run_args(name)
    assert agent_gate._validate_args(policy.actions[name], args) is None


def test_unknown_extra_key_still_denied():
    pytest.importorskip("jsonschema")
    policy = agent_policy.load_policy(SERVER_DIR / "agent_policy.json")
    args = dict(_pinned_run_args("run_read_tool"), bogus=1)
    assert agent_gate._validate_args(policy.actions["run_read_tool"], args) == \
        "<root>: additionalProperties"


def test_malformed_binding_denied():
    pytest.importorskip("jsonschema")
    policy = agent_policy.load_policy(SERVER_DIR / "agent_policy.json")
    action = policy.actions["run_read_tool"]
    extra = _pinned_run_args("run_read_tool")
    extra["project_execution_context"] = dict(extra["project_execution_context"], x=1)
    assert agent_gate._validate_args(action, extra) is not None
    bad_sha = dict(_pinned_run_args("run_read_tool"), intake_sha256="XYZ")
    assert agent_gate._validate_args(action, bad_sha) is not None


def test_high_rate_limit_exempt_tenant_passes_eleventh_call_and_non_exempt_refused_at_ten(
    monkeypatch,
):
    monkeypatch.setenv("LEAF_AGENT_RATE_LIMIT_EXEMPT_TENANTS", "t-exempt")
    monkeypatch.setenv("LEAF_AUTHOR_QUOTA_EXEMPT_TENANTS", "t-other")
    args = {"description": "count all panels by layer"}

    for index in range(11):
        res = _gate("author_tool", args, tenant="t-exempt", turn=f"turn-{index}")
        assert res["decision"] == "awaiting_approval", (index, res)

    for index in range(10):
        res = _gate("author_tool", args, tenant="t-other", turn=f"turn-{index}")
        assert res["decision"] == "awaiting_approval", (index, res)
    refused = _gate("author_tool", args, tenant="t-other", turn="turn-10")
    assert refused["decision"] == "deny"
    assert refused["reason"] == "rate_limit_exceeded: high (10/10)"


def test_high_rate_limit_exemption_skips_only_high_and_keeps_other_gates(
    tmp_path, monkeypatch,
):
    _custom_policy(tmp_path, monkeypatch,
                   lambda raw: raw["rate_limits"].update({"medium_per_hour": 1}))
    monkeypatch.setenv("LEAF_AGENT_RATE_LIMIT_EXEMPT_TENANTS", "t-exempt")

    assert _gate("run_read_tool", {"tool": "x"}, tenant="t-exempt")["decision"] == "allow"
    med_denied = _gate("run_read_tool", {"tool": "x"}, tenant="t-exempt")
    assert med_denied["decision"] == "deny"
    assert med_denied["reason"] == "rate_limit_exceeded: medium (1/1)"

    # Every other gate still applies to an exempt tenant on a high action.
    no_cap = _gate("author_tool", {"description": "build tool"},
                   tenant="t-exempt", caps={"run_read": True})
    assert no_cap["decision"] == "deny"
    assert "entitlement_required" in no_cap["reason"]

    bad_args = _gate("author_tool", {}, tenant="t-exempt")
    assert bad_args["decision"] == "deny"
    assert bad_args["reason"].startswith("invalid_args:")

    agent_gate.kill_file().write_text("paused", encoding="utf-8")
    killed = _gate("author_tool", {"description": "build tool"}, tenant="t-exempt")
    assert killed["decision"] == "deny"
    assert "kill_switch" in killed["reason"]


def test_high_rate_limit_exemption_empty_unset_and_malformed_values(monkeypatch):
    monkeypatch.delenv("LEAF_AGENT_RATE_LIMIT_EXEMPT_TENANTS", raising=False)
    assert agent_gate.high_rate_limit_exempt_tenants() == frozenset()
    for raw in ("", "   ", ",,,", "*", "bad tenant", "a\nb", "../escape"):
        monkeypatch.setenv("LEAF_AGENT_RATE_LIMIT_EXEMPT_TENANTS", raw)
        assert agent_gate.high_rate_limit_exempt_tenants() == frozenset()

    monkeypatch.setenv(
        "LEAF_AGENT_RATE_LIMIT_EXEMPT_TENANTS",
        " , t-good , * , bad id , ../x , t-two , ",
    )
    assert agent_gate.high_rate_limit_exempt_tenants() == frozenset({"t-good", "t-two"})

    # With empty/unset variable, nobody is exempt (11th high call is denied).
    monkeypatch.setenv("LEAF_AGENT_RATE_LIMIT_EXEMPT_TENANTS", "")
    args = {"description": "count panels"}
    for index in range(10):
        assert _gate("author_tool", args, tenant="t-good", turn=f"t-{index}")["decision"] == "awaiting_approval"
    denied = _gate("author_tool", args, tenant="t-good", turn="t-10")
    assert denied["decision"] == "deny"
    assert denied["reason"] == "rate_limit_exceeded: high (10/10)"

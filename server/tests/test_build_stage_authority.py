"""C1: an approved plan build carries its own build-scoped stage authority.

The race (staging, 2026-11-30): the conversation turn that consumed the plan
approval ended ~2 s after the build was admitted, the harness then exchanged
that turn id for services and got 409 turn_inactive, and the build failed as
customization_author_job_failed. These tests reproduce that ordering and pin
that the replacement authority stays scoped to one leased stage attempt.
"""
from __future__ import annotations

import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from fastapi import FastAPI
from fastapi.testclient import TestClient

import agent_gate
import author_quota
import build_plan
import build_stage_authority as bsa
import customization_stage_grants
import customization_service as service_module
import deps
import entitlements
import mcp_authority
import requests
import session_store
from customization_models import ChangeState
from customization_service import CustomizationService, CustomizationServiceError
from customization_store import SQLiteCustomizationStore
from routers import mcp_gateway
from _drawing_provision import drawing_store as drawing_env, provision_drawing

TENANT = "tenant-a"
SUBJECT = "auth0|author"
SAFE_SUBJECT = "auth0:author"
TURN = "turn-confirm"
CONFIRMATION = "plan-confirmation-a"
MOUNT = "subscription-a"
BASE = "a" * 40
WORKSPACE = "d" * 64
PLAN = {
    "schema": "leaf.build-plan.v1", "target": "branch", "change_kind": "create",
    "tool_name": "count-by-layer-x", "title": "Count by layer", "summary": "Count entities by layer.",
    "behavior": ["Count each entity once."], "inputs": [], "output": "Counts",
    "capabilities": ["drawing.read"], "undo": "", "assumptions": [],
    "acceptance": [], "answers": {},
}
DESCRIPTION = build_plan.render_description(PLAN)


class FakeKms:
    def __init__(self) -> None:
        self.private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.public_der = self.private.public_key().public_bytes(
            serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)

    def get_public_key(self, *, KeyId):
        return {"KeyId": "arn:aws:kms:us-east-1:000000000000:key/k", "PublicKey": self.public_der}

    def sign(self, *, KeyId, Message, MessageType, SigningAlgorithm):
        return {"Signature": self.private.sign(Message, padding.PKCS1v15(), hashes.SHA256())}


@pytest.fixture
def lane(tmp_path, monkeypatch, request):
    monkeypatch.delenv("LEAF_STAGE_GRANT_TTL_S", raising=False)
    monkeypatch.setenv("LEAF_SESSIONS_STORE", "legacy")
    monkeypatch.setenv("DATABASE_URL", "")
    monkeypatch.setenv("LEAF_AUTH_LIVE", "1")
    monkeypatch.setenv("LEAF_APP_DISPATCH_SECRET", "dispatch-secret")
    monkeypatch.setenv("LEAF_TENANT_MCP_ATTACHMENT_ISSUER", "https://platform.example/")
    monkeypatch.setenv("LEAF_TENANT_MCP_ATTACHMENT_AUDIENCE", "urn:leaf:tenant-mcp-broker")
    monkeypatch.setenv("LEAF_CUSTOMIZATION_ALLOW_STATIC_BINDINGS", "1")
    monkeypatch.setenv("LEAF_CUSTOMIZATION_TENANT_BINDINGS", json.dumps({
        TENANT: {"subject": SUBJECT, "role": "owner"},
    }))
    monkeypatch.setenv("LEAF_CUSTOMIZATION_CONFIRMATION_KEY", "k" * 64)
    monkeypatch.setenv("LEAF_AUTHOR_HARNESS_URL", "http://harness.internal")
    monkeypatch.setenv("LEAF_HARNESS_SECRET", "test-secret")
    monkeypatch.setenv("TURN_MAX_S", "300")
    monkeypatch.setattr(deps, "auth_live", lambda: True)
    authority = {"value": (TENANT, "hosted_pro")}
    monkeypatch.setattr(deps, "resolve_active_platform_tenant_authority",
                        lambda subject: authority["value"] if subject == SUBJECT else (None, None))
    monkeypatch.setattr(service_module, "enabled", lambda *_: True)
    monkeypatch.setattr(entitlements, "load_policy", lambda: entitlements._HARDCODED_DEFAULTS)
    monkeypatch.setattr(session_store, "DB_PATH", tmp_path / "sessions.db")
    monkeypatch.setattr(session_store, "_conn", None)
    session_store.ensure_started()
    drawing = getattr(request, "param", "drawing-a")
    if drawing == "foreign-drawing":
        provision_drawing("tenant-b", drawing)
    elif drawing not in {"missing-drawing", "rooftop_demo", "rooftop-demo", "demo"}:
        provision_drawing(TENANT, drawing)
    session = session_store.get_or_create_session(TENANT, drawing)
    store = SQLiteCustomizationStore(tmp_path / "customization.db")
    store.initialize()
    service = CustomizationService(store)
    monkeypatch.setattr(CustomizationService, "configured", classmethod(lambda cls: service))
    monkeypatch.setattr(author_quota, "enforce", Mock())

    approvals = {"granted": True, "digest": build_plan.plan_digest(PLAN)}

    def consumed(tenant_id, session_id, turn_id, subject, confirmation_id=None):
        # The real resolver binds tenant, session, consuming turn, author and id.
        if ((tenant_id, session_id, turn_id, subject, confirmation_id)
                != (TENANT, session["session_id"], TURN, SUBJECT, CONFIRMATION)
                or not approvals["granted"]):
            return None
        plan = dict(PLAN)
        if approvals["digest"] != build_plan.plan_digest(PLAN):
            plan["title"] = "A different approved plan"
        return {"confirmation_id": CONFIRMATION, "args": {"plan": plan}}

    monkeypatch.setattr(agent_gate, "consumed_build_plan", consumed)
    kms = FakeKms()
    signer = mcp_authority.KmsRs256Signer(kms, "alias/attachment", clock=lambda: 1000)
    monkeypatch.setattr(mcp_authority, "signer", lambda: signer)
    monkeypatch.setattr(mcp_authority, "verify_subscription_mount", lambda tenant, mount: None)
    app = FastAPI()
    app.include_router(mcp_gateway.router)
    client = TestClient(app, raise_server_exceptions=False)
    yield SimpleNamespace(store=store, service=service, session_id=session["session_id"],
                          client=client, authority=authority, approvals=approvals)
    session_store._conn.close()


def begin_turn(lane, turn=TURN):
    assert session_store.try_begin_turn(lane.session_id, turn, 300, tier="hosted_pro", subject=SUBJECT)
    session_store.append_event(lane.session_id, turn, "turn_started", {"text": "approve"})


def end_turn(lane, reason="end_turn", turn=TURN):
    session_store.append_event(lane.session_id, turn, "turn_complete", {"stop_reason": reason})
    session_store.end_turn(lane.session_id, turn)


def claimed_plan_build(lane, *, key="build-a", plan=True, lease_seconds=60.0):
    extra = {
        "plan_json": build_plan.canonical_bytes(PLAN).decode("utf-8"),
        "plan_digest": build_plan.plan_digest(PLAN),
        "plan_confirmation_id": CONFIRMATION,
    } if plan else {}
    change, _ = lane.store.reserve_stage(
        tenant_id=TENANT, idempotency_key=key, base_commit=BASE,
        desired_platform_release="release-a", workspace_contract_digest=WORKSPACE,
        author_subject=SUBJECT, change_kind="create", request_description=DESCRIPTION,
        request_fingerprint=service_module._stage_request_fingerprint(DESCRIPTION, "branch"),
        tool_target="branch", authority_session_id=lane.session_id,
        authority_turn_id=TURN, **extra,
    )
    lane.store.transition(
        tenant_id=TENANT, change_set_id=change.change_set_id,
        next_state=ChangeState.STAGING, expected_version=change.version,
        idempotency_key=f"staging:{key}",
    )
    claimed = lane.store.claim_stage(owner="worker-a", lease_seconds=lease_seconds)
    assert claimed is not None and claimed.change_set_id == change.change_set_id
    return claimed


def exchange(lane, authority_turn_id, *, session_id=None, authority_session_id=None,
             tenant=TENANT, profile="author"):
    return lane.client.post(
        "/internal/mcp/gateway/attachment",
        headers={"x-tenant-id": tenant, "x-dispatch-secret": "dispatch-secret"},
        json={
            "session_id": session_id or lane.session_id,
            "authority_session_id": authority_session_id or lane.session_id,
            "authority_turn_id": authority_turn_id,
            "subscription_mount_id": MOUNT,
            "runner_profile_id": profile,
        },
    )


def fake_harness(monkeypatch, on_post):
    calls = []

    def post(url, *, timeout, headers, json):
        calls.append({"url": url, "headers": dict(headers), "json": json})
        on_post(headers)
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"staged": "ok"},
                               status_code=200)

    monkeypatch.setattr(requests, "post", post)
    return calls


def test_race_turn_ends_before_harness_attach_and_build_still_attaches(lane, monkeypatch):
    begin_turn(lane)
    change = claimed_plan_build(lane)
    exchanges = []

    def harness(headers):
        # The confirm turn ends after admission, before the harness attaches.
        end_turn(lane)
        stale = exchange(lane, TURN)
        assert stale.status_code == 409  # the live-turn path still refuses
        response = exchange(lane, headers["X-Authority-Turn-Id"],
                            authority_session_id=headers["X-Authority-Session-Id"],
                            session_id=headers["X-Authority-Session-Id"])
        exchanges.append(response)

    calls = fake_harness(monkeypatch, harness)
    body = lane.service._harness_stage(TENANT, DESCRIPTION, change)
    assert body == {"staged": "ok"}
    headers = calls[0]["headers"]
    assert headers["X-Authority-Session-Id"] == lane.session_id
    assert headers["X-Authority-Turn-Id"] == f"bsa.{change.change_set_id}.{change.stage_attempt}"
    assert "X-Author-Services" not in headers
    assert exchanges[0].status_code == 200, exchanges[0].text
    identity = exchanges[0].json()["identity"]
    assert identity == {
        "tenant_id": TENANT, "subject_id": SAFE_SUBJECT, "session_id": lane.session_id,
        "authority_turn_id": headers["X-Authority-Turn-Id"],
        "subscription_mount_id": MOUNT, "runner_profile_id": "author",
    }
    # The ended conversation turn itself was not widened.
    assert session_store.active_turn_subject(lane.session_id, TURN, TENANT, 300) is None
    assert exchange(lane, TURN).status_code == 409


def test_active_origin_turn_also_uses_the_build_authority(lane, monkeypatch):
    begin_turn(lane)
    change = claimed_plan_build(lane)
    calls = fake_harness(monkeypatch, lambda headers: None)
    lane.service._harness_stage(TENANT, DESCRIPTION, change)
    token = calls[0]["headers"]["X-Authority-Turn-Id"]
    assert token.startswith("bsa.")
    assert exchange(lane, token).status_code == 200


@pytest.mark.parametrize("lane", ["foreign-drawing", "missing-drawing"], indirect=True)
@pytest.mark.parametrize("ended", [False, True])
def test_unreadable_drawing_never_authorizes_or_dispatches(lane, monkeypatch, ended):
    begin_turn(lane)
    change = claimed_plan_build(lane)
    if ended:
        end_turn(lane)
    before = session_store.recent_events(lane.session_id, 100)
    with pytest.raises(bsa.BuildAuthorityDenied) as caught:
        bsa.check(change, service=lane.service)
    assert caught.value.code == "drawing_unreadable"
    _denied(lane, bsa.authority_id_for(change))
    calls = fake_harness(monkeypatch, lambda headers: None)
    with pytest.raises(CustomizationServiceError) as caught:
        bsa.mint(lane.service, change)
    assert caught.value.code == "stage_authority_invalid"
    assert caught.value.status_code == 409
    assert caught.value.harness_not_called is True
    assert caught.value.__cause__.code == "drawing_unreadable"
    with pytest.raises(CustomizationServiceError) as caught:
        lane.service._harness_stage(TENANT, DESCRIPTION, change)
    assert caught.value.code == "stage_authority_invalid"
    assert caught.value.harness_not_called is True
    assert calls == []
    assert session_store.recent_events(lane.session_id, 100) == before
    fresh = lane.store.get_change_set(tenant_id=TENANT, change_set_id=change.change_set_id)
    assert fresh == change


@pytest.mark.parametrize("source", ["store", "check"])
def test_unrelated_not_found_in_mint_preserves_fallback(lane, monkeypatch, source):
    begin_turn(lane)
    change = claimed_plan_build(lane)
    denied = Mock(side_effect=bsa.BuildAuthorityDenied("not_found"))
    if source == "store":
        monkeypatch.setattr(lane.store, "get_change_set", denied)
    else:
        monkeypatch.setattr(bsa, "check", denied)
    assert bsa.mint(lane.service, change) is None
    denied.assert_called_once()


def test_missing_build_session_preserves_fallback(lane, monkeypatch):
    begin_turn(lane)
    change = claimed_plan_build(lane)
    monkeypatch.setattr(session_store, "get_session", lambda _: None)
    monkeypatch.setattr("drawing_access.standalone_drawing_readable",
                        lambda *_: pytest.fail("drawing lookup on unavailable session"))
    assert bsa.mint(lane.service, change) is None
    with pytest.raises(bsa.BuildAuthorityDenied) as caught:
        bsa._require_drawing_access(change)
    assert caught.value.code == "not_found"


def test_none_authority_session_id_preserves_fallback(lane, monkeypatch):
    begin_turn(lane)
    change = replace(claimed_plan_build(lane), authority_session_id=None)
    monkeypatch.setattr(lane.store, "get_change_set", lambda **_: change)
    lookup = Mock(side_effect=AssertionError("session lookup without an id"))
    monkeypatch.setattr(session_store, "get_session", lookup)
    assert bsa.mint(lane.service, change) is None
    lookup.assert_not_called()


def test_build_session_store_error_preserves_fallback(lane, monkeypatch):
    begin_turn(lane)
    change = claimed_plan_build(lane)
    monkeypatch.setattr(session_store, "get_session", Mock(side_effect=RuntimeError("down")))
    monkeypatch.setattr("drawing_access.standalone_drawing_readable",
                        lambda *_: pytest.fail("drawing lookup after session store error"))
    assert bsa.mint(lane.service, change) is None
    with pytest.raises(bsa.BuildAuthorityDenied) as caught:
        bsa._require_drawing_access(change)
    assert caught.value.code == "unavailable"
    assert isinstance(caught.value.__cause__, RuntimeError)


@pytest.mark.parametrize("lane", ["missing-drawing"], indirect=True)
def test_stale_attempt_on_unreadable_drawing_preserves_fallback(lane, monkeypatch, caplog):
    begin_turn(lane)
    change = claimed_plan_build(lane)
    stale = replace(change, stage_attempt=change.stage_attempt + 1)
    monkeypatch.setattr("drawing_access.standalone_drawing_readable",
                        lambda *_: pytest.fail("drawing lookup on stale attempt"))
    assert bsa.mint(lane.service, stale) is None
    assert "code=attempt_changed" in caplog.text


@pytest.mark.parametrize("lane", ["missing-drawing"], indirect=True)
@pytest.mark.parametrize("refusal", [
    "not_staging", "not_a_plan_build", "lease_not_held", "plan_not_approved", "unavailable",
])
def test_existing_refusals_precede_drawing_check(lane, monkeypatch, caplog, refusal):
    begin_turn(lane)
    change = claimed_plan_build(lane)
    if refusal == "not_staging":
        change = replace(change, state=ChangeState.FAILED)
    elif refusal == "not_a_plan_build":
        change = replace(change, plan_digest=None)
    elif refusal == "lease_not_held":
        change = replace(change, stage_lease_expires_at=0)
    elif refusal == "plan_not_approved":
        lane.approvals["granted"] = False
    else:
        monkeypatch.setattr(agent_gate, "consumed_build_plan",
                            Mock(side_effect=RuntimeError("down")))
    monkeypatch.setattr(lane.store, "get_change_set", lambda **_: change)
    monkeypatch.setattr("drawing_access.standalone_drawing_readable",
                        lambda *_: pytest.fail("drawing lookup before existing refusal"))
    assert bsa.mint(lane.service, change) is None
    assert f"code={refusal}" in caplog.text


def test_owned_standalone_drawing_mints(lane):
    begin_turn(lane)
    change = claimed_plan_build(lane)
    assert bsa.mint(lane.service, change) == bsa.authority_id_for(change)


def test_project_build_keeps_the_live_project_check(lane, monkeypatch):
    begin_turn(lane)
    change = claimed_plan_build(lane)
    real_get = session_store.get_session
    monkeypatch.setattr(session_store, "get_session", lambda sid: dict(
        real_get(sid), org_id=TENANT, project_id="project-a",
    ))
    monkeypatch.setattr("drawing_access.standalone_drawing_readable",
                        lambda *_: pytest.fail("standalone lookup on project build"))
    checked = []

    def live_check(service, row):
        checked.append((service, row))
        return "hosted_pro"

    monkeypatch.setattr(customization_stage_grants, "live_check", live_check)
    assert bsa.check(change, service=lane.service) == (SUBJECT, "hosted_pro")
    assert checked == [(lane.service, change)]
    assert bsa.mint(lane.service, change) == bsa.authority_id_for(change)
    # Losing the project session keeps the fallback route too.
    monkeypatch.setattr(session_store, "get_session", lambda _: None)
    assert bsa.mint(lane.service, change) is None


@pytest.mark.parametrize("lane", ["rooftop_demo", "rooftop-demo", "demo"], indirect=True)
def test_sample_alias_adds_no_build_authority_refusal(lane):
    # The Branch sample refusal remains at proposal time in the agent gate.
    begin_turn(lane)
    change = claimed_plan_build(lane)
    assert bsa.check(change, service=lane.service) == (SUBJECT, "hosted_pro")


def test_non_plan_build_keeps_the_live_turn_rule(lane, monkeypatch):
    begin_turn(lane)
    change = claimed_plan_build(lane, plan=False)
    end_turn(lane)
    calls = fake_harness(monkeypatch, lambda headers: None)
    with pytest.raises(CustomizationServiceError) as caught:
        lane.service._harness_stage(TENANT, DESCRIPTION, change)
    assert caught.value.code == "stage_authority_invalid"
    assert calls == []
    assert bsa.mint(lane.service, change) is None


def test_interrupted_origin_turn_never_mints_or_exchanges(lane, monkeypatch):
    begin_turn(lane)
    change = claimed_plan_build(lane)
    token = bsa.authority_id_for(change)
    end_turn(lane, reason="interrupted")
    assert bsa.mint(lane.service, change) is None
    assert exchange(lane, token).status_code == 409
    calls = fake_harness(monkeypatch, lambda headers: None)
    with pytest.raises(CustomizationServiceError) as caught:
        lane.service._harness_stage(TENANT, DESCRIPTION, change)
    assert caught.value.code == "stage_authority_invalid"
    assert calls == []


def test_dedicated_stage_authority_origin_turn_is_not_reused(lane):
    assert session_store.try_begin_turn(lane.session_id, TURN, 300, tier="hosted_pro", subject=SUBJECT)
    session_store.append_event(lane.session_id, TURN, "turn_started", {"stage_authority": True})
    change = claimed_plan_build(lane)
    with pytest.raises(bsa.BuildAuthorityDenied) as caught:
        bsa.check(change, service=lane.service)
    assert caught.value.code == "origin_turn_stage_authority"


def _denied(lane, token, **kwargs):
    response = exchange(lane, token, **kwargs)
    assert response.status_code == 409, response.text
    assert response.json()["detail"] == "the named build authority is not valid"


def test_scope_other_tenant_session_and_malformed(lane):
    begin_turn(lane)
    change = claimed_plan_build(lane)
    end_turn(lane)
    token = bsa.authority_id_for(change)
    assert exchange(lane, token).status_code == 200
    _denied(lane, token, tenant="tenant-b")
    other = session_store.get_or_create_session(TENANT, "drawing-b")["session_id"]
    _denied(lane, token, session_id=other, authority_session_id=other)
    _denied(lane, token, session_id="model-session-x")
    for bad in ("bsa.", "bsa.not-a-uuid.0", f"bsa.{change.change_set_id}", f"bsa.{change.change_set_id}.01",
                f"bsa.{change.change_set_id.upper()}.0", "bsa.00000000-0000-0000-0000-000000000000.0"):
        _denied(lane, bad)


def test_scope_stale_attempt_and_terminal_state(lane):
    begin_turn(lane)
    change = claimed_plan_build(lane)
    end_turn(lane)
    token = bsa.authority_id_for(change)
    assert lane.store.defer_stage_claim(
        tenant_id=TENANT, change_set_id=change.change_set_id, owner="worker-a",
        reason_code="retry", delay_seconds=0,
    )
    _denied(lane, token)  # lease released
    second = lane.store.claim_stage(owner="worker-b", lease_seconds=60)
    assert second.stage_attempt == change.stage_attempt + 1
    _denied(lane, token)  # the earlier attempt's id never revives
    assert exchange(lane, bsa.authority_id_for(second)).status_code == 200
    # A stale claim snapshot cannot mint for the newer attempt.
    assert bsa.mint(lane.service, change) is None
    current = lane.store.get_change_set(tenant_id=TENANT, change_set_id=change.change_set_id)
    lane.store.transition(
        tenant_id=TENANT, change_set_id=change.change_set_id, next_state=ChangeState.FAILED,
        expected_version=current.version, idempotency_key="failed:build-a",
        expected_state=ChangeState.STAGING, reason_code="test",
    )
    _denied(lane, bsa.authority_id_for(second))


def test_scope_expired_lease_and_build_deadline(lane, monkeypatch):
    begin_turn(lane)
    change = claimed_plan_build(lane)
    end_turn(lane)
    fresh = lane.store.get_change_set(tenant_id=TENANT, change_set_id=change.change_set_id)
    with pytest.raises(bsa.BuildAuthorityDenied) as caught:
        bsa.check(fresh, service=lane.service, now_ms=fresh.stage_lease_expires_at)
    assert caught.value.code == "lease_not_held"
    deadline = bsa.deadline_ms(fresh)
    long_lease = replace(fresh, stage_lease_expires_at=deadline + 10_000)
    bsa.check(long_lease, service=lane.service, now_ms=deadline - 1)
    with pytest.raises(bsa.BuildAuthorityDenied) as caught:
        bsa.check(long_lease, service=lane.service, now_ms=deadline)
    assert caught.value.code == "expired"
    with pytest.raises(bsa.BuildAuthorityDenied) as caught:
        bsa.check(replace(long_lease, created_at="not-a-time"), service=lane.service, now_ms=deadline - 1)
    assert caught.value.code == "expired"


def test_scope_plan_approval_and_digest_bindings(lane):
    begin_turn(lane)
    change = claimed_plan_build(lane)
    end_turn(lane)
    fresh = lane.store.get_change_set(tenant_id=TENANT, change_set_id=change.change_set_id)
    bsa.check(fresh, service=lane.service)
    lane.approvals["granted"] = False
    with pytest.raises(bsa.BuildAuthorityDenied) as caught:
        bsa.check(fresh, service=lane.service)
    assert caught.value.code == "plan_not_approved"
    lane.approvals["granted"] = True
    lane.approvals["digest"] = "0" * 64
    with pytest.raises(bsa.BuildAuthorityDenied) as caught:
        bsa.check(fresh, service=lane.service)
    assert caught.value.code == "plan_approval_mismatch"
    lane.approvals["digest"] = build_plan.plan_digest(PLAN)
    for mutated in (replace(fresh, plan_confirmation_id="plan-confirmation-b"),
                    replace(fresh, author_subject="auth0|other"),
                    replace(fresh, authority_turn_id="turn-other")):
        with pytest.raises(bsa.BuildAuthorityDenied):
            bsa.check(mutated, service=lane.service)
    tampered = dict(PLAN, title="Tampered")
    with pytest.raises(bsa.BuildAuthorityDenied) as caught:
        bsa.check(replace(fresh, plan_json=json.dumps(tampered)), service=lane.service)
    assert caught.value.code == "plan_digest_mismatch"


def test_scope_tenant_move_and_tier_comes_from_current_binding(lane):
    begin_turn(lane)
    change = claimed_plan_build(lane)
    end_turn(lane)
    token = bsa.authority_id_for(change)
    lane.authority["value"] = (TENANT, "hosted_free")
    assert bsa.resolve(TENANT, lane.session_id, token) == (SUBJECT, "hosted_free")
    lane.authority["value"] = ("tenant-b", "hosted_pro")
    _denied(lane, token)


def test_store_failure_grants_nothing(lane, monkeypatch):
    begin_turn(lane)
    change = claimed_plan_build(lane)
    token = bsa.authority_id_for(change)
    monkeypatch.setattr(lane.store, "get_change_set", Mock(side_effect=RuntimeError("down")))
    _denied(lane, token)
    assert bsa.mint(lane.service, change) is None


def test_human_approval_routes_never_accept_a_build_id(lane):
    begin_turn(lane)
    change = claimed_plan_build(lane)
    token = bsa.authority_id_for(change)
    assert mcp_gateway._active_authority.__name__ == "_active_authority"
    with pytest.raises(Exception) as caught:
        mcp_gateway._active_authority(TENANT, lane.session_id, token)
    assert getattr(caught.value, "status_code", None) == 409
    assert caught.value.detail == "the named tenant session and turn are not active"


def test_branch_grant_path_uses_services_when_build_authority_holds(lane, monkeypatch):
    monkeypatch.setenv("LEAF_STAGE_GRANT_TTL_S", "300")
    begin_turn(lane)
    change = claimed_plan_build(lane)
    end_turn(lane)
    calls = fake_harness(monkeypatch, lambda headers: None)
    lane.service._harness_stage(TENANT, DESCRIPTION, change)
    headers = calls[0]["headers"]
    assert "X-Author-Services" not in headers
    assert headers["X-Authority-Turn-Id"] == bsa.authority_id_for(change)


@pytest.mark.parametrize("change_kind", ["tier_without_build", "rollout_off", "viewer_role"])
def test_scope_live_build_entitlement_is_rechecked(lane, monkeypatch, change_kind):
    begin_turn(lane)
    change = claimed_plan_build(lane)
    end_turn(lane)
    token = bsa.authority_id_for(change)
    assert exchange(lane, token).status_code == 200
    if change_kind == "tier_without_build":
        lane.authority["value"] = (TENANT, "restricted")
    elif change_kind == "rollout_off":
        monkeypatch.setattr(service_module, "enabled", lambda *_: False)
    else:
        monkeypatch.setenv("LEAF_CUSTOMIZATION_TENANT_BINDINGS", json.dumps({
            TENANT: {"subject": SUBJECT, "role": "viewer"},
        }))
    _denied(lane, token)
    assert bsa.mint(lane.service, change) is None


# Follow-up from the #3940 critic: a stored human approval whose identity names a
# build authority is replayed through execute_human_approval. The replay must
# re-resolve that authority before it mints anything.

APPROVAL = {"approval_id": "approval_12345678", "argument_digest": "a" * 64}


def replay(lane, monkeypatch, token, status="pending"):
    lane.client.app.dependency_overrides[deps.require_tenant] = lambda: deps.TenantContext(
        TENANT, tier="hosted_pro", subject=SUBJECT, authority_resolved=True)
    harness_calls, mints = [], []

    def approval_call(path, payload):
        harness_calls.append(path)
        if path == "review":
            return {"status": status, "identity": {
                "tenant_id": TENANT, "subject_id": SAFE_SUBJECT, "session_id": lane.session_id,
                "authority_turn_id": token, "subscription_mount_id": MOUNT,
                "runner_profile_id": "author",
            }, **({"receipt_id": "b" * 64} if status == "completed" else {})}
        return {"status": "completed", "receipt_id": "b" * 64}

    real_human, real_attachment = mcp_gateway._mint_human_approval_token, mcp_gateway._mint_attachment
    monkeypatch.setattr(mcp_gateway, "_harness_approval_call", approval_call)
    monkeypatch.setattr(mcp_gateway, "_mint_human_approval_token",
                        lambda **kw: mints.append("human") or real_human(**kw))
    monkeypatch.setattr(mcp_gateway, "_mint_attachment",
                        lambda **kw: mints.append("attachment") or real_attachment(**kw))
    # The dependency override above supplies the verified human.
    response = lane.client.post("/api/mcp/gateway/approvals/execute", json=APPROVAL)
    return response, harness_calls, mints


def _replay_denied(lane, monkeypatch, token):
    response, harness_calls, mints = replay(lane, monkeypatch, token)
    assert response.status_code == 409, response.text
    assert response.json()["detail"] == "the named build authority is not valid"
    assert harness_calls == ["review"]
    assert mints == []


@pytest.mark.parametrize("status", ["pending", "approved", "uncertain"])
def test_human_approval_replay_with_valid_build_authority_mints(lane, monkeypatch, status):
    begin_turn(lane)
    change = claimed_plan_build(lane)
    end_turn(lane)
    token = bsa.authority_id_for(change)
    response, harness_calls, mints = replay(lane, monkeypatch, token, status=status)
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "completed"
    assert harness_calls == ["review", "execute"]
    assert mints == ["human", "attachment"]


def test_human_approval_replay_after_cancel_mints_nothing(lane, monkeypatch):
    begin_turn(lane)
    change = claimed_plan_build(lane)
    end_turn(lane)
    current = lane.store.get_change_set(tenant_id=TENANT, change_set_id=change.change_set_id)
    lane.store.transition(
        tenant_id=TENANT, change_set_id=change.change_set_id, next_state=ChangeState.FAILED,
        expected_version=current.version, idempotency_key="failed:cancel-a",
        expected_state=ChangeState.STAGING, reason_code="cancelled",
    )
    _replay_denied(lane, monkeypatch, bsa.authority_id_for(change))


def test_human_approval_replay_after_deadline_mints_nothing(lane, monkeypatch):
    begin_turn(lane)
    change = claimed_plan_build(lane)
    end_turn(lane)
    token = bsa.authority_id_for(change)
    fresh = lane.store.get_change_set(tenant_id=TENANT, change_set_id=change.change_set_id)
    passed = bsa.deadline_ms(fresh)
    real_check = bsa.check
    # Hold the lease past the deadline so only the deadline can refuse.
    monkeypatch.setattr(bsa, "check", lambda change, *, service, now_ms=None: real_check(
        replace(change, stage_lease_expires_at=passed + 60_000), service=service, now_ms=passed))
    _replay_denied(lane, monkeypatch, token)


def test_human_approval_replay_after_lease_lost_mints_nothing(lane, monkeypatch):
    begin_turn(lane)
    change = claimed_plan_build(lane)
    end_turn(lane)
    assert lane.store.defer_stage_claim(
        tenant_id=TENANT, change_set_id=change.change_set_id, owner="worker-a",
        reason_code="retry", delay_seconds=0,
    )
    _replay_denied(lane, monkeypatch, bsa.authority_id_for(change))


def test_completed_human_approval_with_build_authority_returns_receipt_without_mint(lane, monkeypatch):
    begin_turn(lane)
    change = claimed_plan_build(lane)
    end_turn(lane)
    lane.store.defer_stage_claim(
        tenant_id=TENANT, change_set_id=change.change_set_id, owner="worker-a",
        reason_code="retry", delay_seconds=0,
    )
    response, harness_calls, mints = replay(lane, monkeypatch, bsa.authority_id_for(change),
                                            status="completed")
    assert response.status_code == 200, response.text
    assert response.json() == {"status": "completed", "receipt_id": "b" * 64}
    assert harness_calls == ["review"]
    assert mints == []

def test_refusals_log_warning_with_code_change_set_and_attempt(lane, caplog):
    begin_turn(lane)
    change = claimed_plan_build(lane)
    end_turn(lane, reason="interrupted")
    token = bsa.authority_id_for(change)
    with caplog.at_level("WARNING"):
        assert bsa.mint(lane.service, change) is None
        _denied(lane, token)
    lines = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert (f"build_stage_authority_not_minted change_set={change.change_set_id} "
            f"attempt={change.stage_attempt} code=origin_turn_not_clean") in lines
    assert (f"build_authority_denied change_set={change.change_set_id} "
            f"attempt={change.stage_attempt} code=origin_turn_not_clean") in lines
    assert all(SUBJECT not in line and lane.session_id not in line for line in lines)


def test_unavailable_refusal_names_only_the_cause_type(lane, monkeypatch, caplog):
    begin_turn(lane)
    change = claimed_plan_build(lane)
    monkeypatch.setattr(agent_gate, "consumed_build_plan",
                        Mock(side_effect=RuntimeError("secret detail must not leak")))
    with caplog.at_level("WARNING"):
        assert bsa.mint(lane.service, change) is None
    text = " | ".join(r.getMessage() for r in caplog.records)
    assert "code=unavailable cause=RuntimeError" in text
    assert "secret detail" not in text


@pytest.mark.parametrize("case", ["build", "without_services", "live_turn"])
def test_each_dispatch_prints_its_authority_path(lane, monkeypatch, capsys, case):
    begin_turn(lane)
    change = claimed_plan_build(lane, plan=case == "build")
    if case == "without_services":
        monkeypatch.setenv("LEAF_STAGE_GRANT_TTL_S", "300")
        monkeypatch.setattr(customization_stage_grants, "admit", lambda *_: None)
        end_turn(lane)
    fake_harness(monkeypatch, lambda headers: None)
    capsys.readouterr()
    lane.service._harness_stage(TENANT, DESCRIPTION, change)
    err = capsys.readouterr().err
    assert (f"[leaf-author] stage_authority_path={case} change_set={change.change_set_id} "
            f"attempt={change.stage_attempt}") in err
    assert SUBJECT not in err

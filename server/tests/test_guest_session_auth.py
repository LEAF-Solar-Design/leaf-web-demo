"""
Guest-session identity (§19, live-auth mode) + the guest entitlement tier.

The HMAC guest token is the ONLY way a signed-out visitor holds an identity
when LEAF_AUTH_LIVE=1: mint/verify roundtrip, expiry, tamper and prefix
rejection, the unset-secret 503 (never an unsigned identity), and the tier
that denies everything but upload. Also asserts the json<->hardcoded policy
mirror for ALL tiers (the §17 mirror discipline extended by `upload`).

Run:  cd server && python -m pytest tests/test_guest_session_auth.py -q
"""
from __future__ import annotations

import asyncio
import hashlib
import httpx
from fastapi import FastAPI
from local_login import router as local_login_router

import io
import json
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import app as app_module
import entitlements
import guest_uploads

DXF = ("0\nSECTION\n2\nENTITIES\n0\nLWPOLYLINE\n5\nAB\n8\nL1\n70\n1\n"
       "10\n1.0\n20\n2.0\n10\n3.0\n20\n4.0\n0\nENDSEC\n0\nEOF\n").encode()


@pytest.fixture()
def live_client(monkeypatch, tmp_path):
    monkeypatch.setenv("LEAF_GUEST_STORE_DIR", str(tmp_path / "guest"))
    monkeypatch.setenv("LEAF_UPLOADS_DIR", str(tmp_path / "uploads"))
    monkeypatch.setenv("LEAF_STORE_DIR", str(tmp_path / "store"))
    monkeypatch.setenv("LEAF_AUTH_LIVE", "1")
    monkeypatch.setenv("LEAF_GUEST_SECRET", "test-secret-not-a-real-one")
    guest_uploads._reset_rate_state()
    monkeypatch.setattr(
        guest_uploads, "start_extraction_thread",
        lambda tenant_id, drawing_id, ext: guest_uploads.run_extraction(
            tenant_id, drawing_id, ext))
    return TestClient(app_module.app)


# --------------------------------------------------------------------------- #
# token unit behavior
# --------------------------------------------------------------------------- #
def test_mint_verify_roundtrip(monkeypatch):
    monkeypatch.setenv("LEAF_GUEST_SECRET", "s1")
    tid = guest_uploads.mint_guest_tenant_id()
    token = guest_uploads.mint_guest_session(tid, int(time.time()) + 60)
    assert guest_uploads.verify_guest_session(token) == tid


def test_expired_token_rejected(monkeypatch):
    monkeypatch.setenv("LEAF_GUEST_SECRET", "s1")
    tid = guest_uploads.mint_guest_tenant_id()
    token = guest_uploads.mint_guest_session(tid, int(time.time()) - 1)
    assert guest_uploads.verify_guest_session(token) is None


def test_tampered_token_rejected(monkeypatch):
    monkeypatch.setenv("LEAF_GUEST_SECRET", "s1")
    tid = guest_uploads.mint_guest_tenant_id()
    token = guest_uploads.mint_guest_session(tid, int(time.time()) + 60)
    other = token[:-4] + ("0000" if not token.endswith("0000") else "1111")
    assert guest_uploads.verify_guest_session(other) is None
    # tenant swap fails too (signature covers the id)
    parts = token.split(".")
    parts[0] = "guest-other0000"
    assert guest_uploads.verify_guest_session(".".join(parts)) is None


def test_non_guest_prefix_rejected(monkeypatch):
    monkeypatch.setenv("LEAF_GUEST_SECRET", "s1")
    token = guest_uploads.mint_guest_session("acme-solar", int(time.time()) + 60)
    assert token is not None  # minting is dumb on purpose; VERIFY is the gate
    assert guest_uploads.verify_guest_session(token) is None


def test_unset_secret_means_no_tokens(monkeypatch):
    monkeypatch.delenv("LEAF_GUEST_SECRET", raising=False)
    assert guest_uploads.mint_guest_session("guest-x", int(time.time()) + 60) is None
    assert guest_uploads.verify_guest_session("guest-x.9999999999.abcd") is None


# --------------------------------------------------------------------------- #
# live-mode endpoint behavior
# --------------------------------------------------------------------------- #
def test_live_guest_upload_mints_usable_session(live_client):
    r = live_client.post("/api/drawings/upload",
                         files={"file": ("f.dxf", io.BytesIO(DXF))})
    assert r.status_code == 202
    body = r.json()
    assert body["tenant_kind"] == "guest"
    token = body["guest_session"]
    assert token and token.startswith(body["tenant_id"] + ".")

    # the token is a real identity for follow-up reads
    s = live_client.get(f"/api/drawings/{body['drawing_id']}/upload-status",
                        headers={"X-Guest-Session": token})
    assert s.status_code == 200
    assert s.json()["status"] == "ready"
    assert s.json()["tier"] == "guest"  # tenant_echo carries the resolved tier

    i = live_client.get(f"/api/drawings/{body['drawing_id']}/intake",
                        headers={"X-Guest-Session": token})
    assert i.status_code == 200


def test_live_guest_session_reused_on_second_upload(live_client):
    r1 = live_client.post("/api/drawings/upload",
                          files={"file": ("f.dxf", io.BytesIO(DXF))})
    token = r1.json()["guest_session"]
    r2 = live_client.post("/api/drawings/upload",
                          files={"file": ("g.dxf", io.BytesIO(DXF))},
                          headers={"X-Guest-Session": token})
    assert r2.status_code == 202
    assert r2.json()["tenant_id"] == r1.json()["tenant_id"]  # same guest tenant


def test_live_without_guest_secret_503(monkeypatch, tmp_path):
    monkeypatch.setenv("LEAF_AUTH_LIVE", "1")
    monkeypatch.delenv("LEAF_GUEST_SECRET", raising=False)
    monkeypatch.setenv("LEAF_GUEST_STORE_DIR", str(tmp_path / "guest"))
    monkeypatch.setenv("LEAF_UPLOADS_DIR", str(tmp_path / "uploads"))
    guest_uploads._reset_rate_state()
    client = TestClient(app_module.app)
    r = client.post("/api/drawings/upload",
                    files={"file": ("f.dxf", io.BytesIO(DXF))})
    assert r.status_code == 503
    assert "LEAF_GUEST_SECRET" in r.json()["error"]["message"]


def test_bearer_always_beats_guest_header(live_client):
    """Round-2 MAJOR: a presented Authorization header takes PRECEDENCE over
    a guest session — a signed-in user with a stale guest header must resolve
    via the JWT path (here: its honest 401 for a garbage token), never the
    guest allowlist's 403."""
    r = live_client.post("/api/drawings/upload",
                         files={"file": ("f.dxf", io.BytesIO(DXF))})
    token = r.json()["guest_session"]
    did = r.json()["drawing_id"]
    resp = live_client.get(f"/api/drawings/{did}/intake",
                           headers={"X-Guest-Session": token,
                                    "Authorization": "Bearer not-a-real-jwt"})
    assert resp.status_code == 401  # JWT path verdict, not a guest 200/403


def test_live_invalid_session_falls_to_honest_401(live_client):
    r = live_client.get("/api/drawings/u-x/upload-status",
                        headers={"X-Guest-Session": "guest-x.99.tampered"})
    assert r.status_code == 401  # fell through to the JWT path, no bearer


def test_live_guest_token_is_upload_only_allowlist(live_client):
    """Round-1 MAJOR: a guest token must NOT be a general-purpose identity.
    Off-allowlist routes 403 with the boundary named; allowlisted reads work."""
    r = live_client.post("/api/drawings/upload",
                         files={"file": ("f.dxf", io.BytesIO(DXF))})
    token = r.json()["guest_session"]
    did = r.json()["drawing_id"]
    h = {"X-Guest-Session": token}

    # allowlisted: intake, upload-status, versions
    assert live_client.get(f"/api/drawings/{did}/intake", headers=h).status_code == 200
    assert live_client.get(f"/api/drawings/{did}/upload-status", headers=h).status_code == 200
    assert live_client.get(f"/api/drawings/{did}/versions", headers=h).status_code == 200

    # everything else: 403 naming the boundary — sessions, tenant grants,
    # drawing mutations, the legacy session route, jobs
    for method, path in [
        ("post", f"/api/drawings/{did}/undo"),
        ("post", f"/api/drawings/{did}/redo"),
        ("post", f"/api/drawings/{did}/checkout"),
        ("get", "/api/session"),
        ("get", "/api/jobs"),
        ("post", "/api/sessions"),
        ("get", "/api/usage"),
    ]:
        response = getattr(live_client, method)(path, headers=h)
        assert response.status_code == 403, (path, response.status_code)
        assert "upload-only" in response.text


def test_live_guest_cannot_run_tools(live_client):
    r = live_client.post("/api/drawings/upload",
                         files={"file": ("f.dxf", io.BytesIO(DXF))})
    token = r.json()["guest_session"]
    run = live_client.post("/api/run",
                           json={"tool": "count-by-layer", "params": {}},
                           headers={"X-Guest-Session": token})
    # The route ALLOWLIST in require_tenant denies before the per-route
    # entitlement gate even runs — defense in depth; either layer alone
    # would already deny (the guest tier grants no run capability).
    assert run.status_code == 403
    assert "upload-only" in run.json()["error"]["message"]


# --------------------------------------------------------------------------- #
# policy mirror discipline
# --------------------------------------------------------------------------- #
def test_entitlements_json_mirrors_hardcoded_defaults():
    path = Path(__file__).resolve().parent.parent / "entitlements.json"
    raw = json.loads(path.read_text(encoding="utf-8"))
    tiers = {k: v for k, v in raw.items() if not k.startswith("_")}
    assert tiers == entitlements._HARDCODED_DEFAULTS, \
        "entitlements.json and _HARDCODED_DEFAULTS must mirror byte-for-byte"


def test_guest_tier_denies_everything_but_upload():
    caps = entitlements.entitlements_for("guest")
    assert caps["upload"] is True
    denied = {k: v for k, v in caps.items() if k != "upload"}
    assert all(v is False for v in denied.values()), denied


# --------------------------------------------------------------------------- #
# guest trial turn authority (F12): a guest's own active turn may build and
# edit ITS OWN trial project, and nothing else, never through Auth0.
# --------------------------------------------------------------------------- #
TRIAL_ORG = "4f1c2d3e-0000-4000-8000-00000000a11e"
OTHER_ORG = "9a8b7c6d-0000-4000-8000-0000000000b2"
TRIAL_GUEST = "guest-0123456789abcdef"
TRIAL_SESSION = "guest-session-a"
LIVE_TURN = "turn-a"


@pytest.fixture()
def trial_turn(monkeypatch):
    """One live guest turn (TRIAL_SESSION/LIVE_TURN) in the trial org; the
    durable trial actor is stubbed to the guest's single own project."""
    import uuid
    from types import SimpleNamespace

    import deps
    import session_store
    import trial_actor

    monkeypatch.setenv("LEAF_TRIAL_ORG_ID", TRIAL_ORG)
    monkeypatch.setenv("LEAF_TRIAL_AUTHORING_SANDBOX", "e2b")
    monkeypatch.setattr(deps, "auth_live", lambda: True)
    monkeypatch.setattr(deps, "resolve_active_platform_tenant_authority",
                        lambda _: pytest.fail("guest subject reached Auth0"))
    # Only the live turn has an author; an ended/expired turn has none. The
    # subject is returned for ANY org so the trial-org check is what refuses.
    monkeypatch.setattr(session_store, "active_turn_subject",
                        lambda _sid, tid, _org, _max: TRIAL_GUEST if tid == LIVE_TURN else None)
    actor = trial_actor.TrialActor(SimpleNamespace(binding_id=uuid.uuid4()),
                                   uuid.UUID(TRIAL_ORG), uuid.uuid4(), "editor",
                                   TRIAL_GUEST, TRIAL_SESSION)
    monkeypatch.setattr(trial_actor, "resolve_trial_actor", lambda _ctx: actor)
    return actor


def test_guest_own_trial_turn_granted_build_and_edit_authority(trial_turn):
    import deps
    import platform_link
    import trial_actor

    # build-stage (stage_author_identity) and conversational run/edit
    # (backedge_run_identity) both resolve the guest on its own trial org.
    for resolver in (deps.stage_author_identity, deps.backedge_run_identity):
        ctx = resolver(deps.backedge_tenant(TRIAL_ORG), TRIAL_SESSION, LIVE_TURN)
        assert ctx is not None and str(ctx) == TRIAL_ORG
        assert (ctx.subject, ctx.tier, ctx.backedge, ctx.authority_resolved,
                ctx.verified_trial) == (TRIAL_GUEST, "hosted_free", True, True, True)
    org, tier, actor = trial_actor.resolve_trial_turn_authority(
        TRIAL_ORG, TRIAL_GUEST, session_id=TRIAL_SESSION)
    assert (org, tier, actor) == (TRIAL_ORG, "hosted_free", trial_turn)
    platform_link._ensure_platform_package()
    trial_actor.require_trial_project(actor, trial_turn.project_id, write=True)


def test_guest_other_session_or_ended_turn_refused(trial_turn, monkeypatch):
    import deps
    import trial_actor

    tenant = deps.backedge_tenant(TRIAL_ORG)
    for resolver in (deps.stage_author_identity, deps.backedge_run_identity):
        # a different guest session cannot borrow the turn's authority
        assert resolver(tenant, "guest-session-b", LIVE_TURN) is None
        # an expired or ended turn carries no author, so no authority
        assert resolver(tenant, TRIAL_SESSION, "turn-ended") is None
    with pytest.raises(trial_actor.TrialActorRefused) as exc:
        trial_actor.resolve_trial_turn_authority(
            TRIAL_ORG, TRIAL_GUEST, session_id="guest-session-b")
    assert exc.value.status_code == 403
    # a claimed or expired guest (the durable actor refuses) loses both paths
    def refused(_ctx):
        raise trial_actor.TrialActorRefused()
    monkeypatch.setattr(trial_actor, "resolve_trial_actor", refused)
    for resolver in (deps.stage_author_identity, deps.backedge_run_identity):
        assert resolver(tenant, TRIAL_SESSION, LIVE_TURN) is None


def test_guest_never_gains_authority_over_non_trial_or_foreign_project(trial_turn):
    import uuid

    import deps
    import platform_link
    import trial_actor

    # another account's org: the guest subject is refused, never sent to Auth0
    foreign = deps.backedge_tenant(OTHER_ORG)
    for resolver in (deps.stage_author_identity, deps.backedge_run_identity):
        assert resolver(foreign, TRIAL_SESSION, LIVE_TURN) is None
    with pytest.raises(trial_actor.TrialActorRefused):
        trial_actor.resolve_trial_turn_authority(OTHER_ORG, TRIAL_GUEST, session_id=TRIAL_SESSION)
    with pytest.raises(trial_actor.TrialActorRefused):
        trial_actor.trial_context(OTHER_ORG, TRIAL_GUEST)
    # any project other than the guest's own trial project, read or write
    platform_link._ensure_platform_package()
    for project_id in (uuid.uuid4(), "not-a-uuid", None):
        for write in (False, True):
            with pytest.raises(trial_actor.TrialActorRefused):
                trial_actor.require_trial_project(trial_turn, project_id, write=write)



def test_guest_tests_only_builds_its_own_conversation_staged(trial_turn, monkeypatch):
    """F22: the trial Test tool reaches a staged build only when the guest's OWN bound
    conversation authored it; another guest's or a foreign change set is a 404."""
    from types import SimpleNamespace

    import session_store
    import studio_trial

    own = "11111111-2222-4333-8444-555555555555"
    foreign = "99999999-2222-4333-8444-555555555555"
    scanned = []

    def events(session_id, _limit):
        scanned.append(session_id)
        return [{"type": "tool_result", "data": {"tool": "author_tool", "ok": True,
                                                 "result": {"change_set_id": own}}}]

    monkeypatch.setattr(session_store, "recent_events", events)
    cfg = SimpleNamespace(org_id=TRIAL_ORG)
    binding = studio_trial.Binding(TRIAL_GUEST, str(trial_turn.project_id), "d", TRIAL_SESSION)
    principal = studio_trial.trial_build_principal(cfg, binding, own)
    assert (str(principal), principal.subject, principal.verified_trial) == (TRIAL_ORG, TRIAL_GUEST, True)
    for change_set_id in (foreign, "not-a-uuid", None, own.upper() + "x"):
        with pytest.raises(studio_trial.TrialError) as exc:
            studio_trial.trial_build_principal(cfg, binding, change_set_id)
        assert exc.value.status_code == 404
    assert set(scanned) == {TRIAL_SESSION}

# ---- offline one-time local sign-in (start-local): gated, loopback-only, single-use ----



LOCAL_LOGIN = "/api/local/login"


@pytest.fixture
def local_login_dir(monkeypatch, tmp_path):
    monkeypatch.setenv("LEAF_OFFLINE_MODE", "1")
    monkeypatch.setenv("LEAF_RUNTIME_ENV", "local")
    monkeypatch.setenv("LEAF_LOCAL_LOGIN_DIR", str(tmp_path))
    monkeypatch.setenv("LEAF_AUTH_LIVE", "1")
    (tmp_path / "token").write_text("local-token\n", encoding="ascii")
    (tmp_path / "login-code.sha256").write_text(
        hashlib.sha256(b"ABCD2345").hexdigest(), encoding="ascii")
    return tmp_path


@pytest.fixture
def local_login_request():
    app = FastAPI()
    app.include_router(local_login_router)

    def request(method, *, host="127.0.0.1", **kwargs):
        async def send():
            transport = httpx.ASGITransport(app=app, client=(host, 12345))
            async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as client:
                return await client.request(method, LOCAL_LOGIN, **kwargs)

        return asyncio.run(send())

    return request


@pytest.mark.parametrize("flag", ["LEAF_OFFLINE_MODE", "LEAF_RUNTIME_ENV", "LEAF_LOCAL_LOGIN_DIR"])
def test_local_login_disabled(local_login_dir, local_login_request, monkeypatch, flag):
    monkeypatch.delenv(flag)
    assert local_login_request("GET").status_code == 404
    assert local_login_request("POST", json={"code": "ABCD-2345"}).status_code == 404
    assert (local_login_dir / "login-code.sha256").is_file()


def test_local_login_requires_existing_directory(local_login_dir, local_login_request, monkeypatch):
    monkeypatch.setenv("LEAF_LOCAL_LOGIN_DIR", str(local_login_dir / "missing"))
    assert local_login_request("GET").status_code == 404
    assert local_login_request("POST", json={"code": "ABCD-2345"}).status_code == 404


@pytest.mark.parametrize("host", ["127.0.0.1", "::1"])
def test_local_login_code_is_consumed_once(local_login_dir, local_login_request, host):
    status = local_login_request("GET", host=host)
    assert status.status_code == 200
    assert status.json() == {"enabled": True}
    body = {"code": " abcd - 2345 "}
    response = local_login_request("POST", host=host, json=body)
    assert response.status_code == 200
    assert response.json() == {"token": "local-token"}
    assert response.headers["cache-control"] == "no-store"
    assert not (local_login_dir / "login-code.sha256").exists()
    assert not (local_login_dir / "login-code.used").exists()
    assert local_login_request("POST", host=host, json=body).status_code == 401


def test_local_login_five_failures_kill_the_code(local_login_dir, local_login_request):
    code_hash = local_login_dir / "login-code.sha256"
    for count in range(1, 6):
        assert local_login_request("POST", json={"code": "wrong"}).status_code == 401
        assert (local_login_dir / "login-code.failures").read_text(encoding="ascii") == str(count)
        assert code_hash.exists() == (count < 5)
    assert local_login_request("POST", json={"code": "ABCD-2345"}).status_code == 401


def test_local_login_non_loopback_cannot_spend_code(local_login_dir, local_login_request):
    response = local_login_request("POST", host="192.0.2.10", json={"code": "ABCD-2345"})
    assert response.status_code == 403
    assert (local_login_dir / "login-code.sha256").is_file()
    assert not (local_login_dir / "login-code.failures").exists()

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


# --------------------------------------------------------------------------- #
# F168 (auth, tenancy, money): the free-trial start/claim HTTP surface and the
# platform auth envelope. Restored from the retired test_studio_trial,
# test_studio_trial_claim and test_auth_envelope (git show 487d3726^). The
# in-memory ledger stands in for studio_credits; the routes and studio_trial run
# for real.
# --------------------------------------------------------------------------- #
import uuid  # noqa: E402
from dataclasses import dataclass, field  # noqa: E402
from datetime import datetime, timezone  # noqa: E402
from decimal import ROUND_CEILING, Decimal  # noqa: E402
from types import SimpleNamespace  # noqa: E402
from typing import Any, Dict, List, Optional  # noqa: E402

from fastapi import HTTPException  # noqa: E402

import platform_link  # noqa: E402
import studio_trial  # noqa: E402
import tenancy  # noqa: E402
from envelopes import ErrorCode  # noqa: E402
from test_auth import _ENV, _client, bearer, mint  # noqa: E402

ORG_ID = "4f1c2d3e-0000-4000-8000-00000000a11e"
ORG_A = "0a0a0a0a-0000-4000-8000-00000000000a"
ORG_B = "0b0b0b0b-0000-4000-8000-00000000000b"
DRAWING = "rooftop_demo"
TRIAL_KEY = "sk-ant-trial-test-0123456789abcdefghijklmnop"
GOOD_TOKEN = "turnstile-ok"
MICRO = Decimal("0.000001")


def _day() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _micro(value: Decimal) -> int:
    return int(value.scaleb(6))


@dataclass
class FakeHold:
    hold_id: str
    guest_id: str
    turn_ref: str
    amount_usd: Decimal
    created: float
    caps: Dict[str, int]
    settled_usd: Optional[Decimal] = None


@dataclass(frozen=True)
class FakeRefusal:
    reason: str


@dataclass
class MemoryLedger:
    guests: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    workspaces: Dict[str, studio_trial.Workspace] = field(default_factory=dict)
    accounts: Dict[str, Dict[str, Decimal]] = field(default_factory=dict)
    holds: Dict[str, FakeHold] = field(default_factory=dict)
    counters: Dict[tuple, int] = field(default_factory=dict)
    acceptances: List[Dict[str, Any]] = field(default_factory=list)

    def consume_start(self, digest, limit):
        assert len(digest) == 64
        key = f"{_day()}:{digest}"
        value = self.counters.get(("start", key), 0)
        if value + 1 > limit:
            return None
        self.counters[("start", key)] = value + 1
        return key

    def refund_start(self, key):
        if self.counters.get(("start", key), 0) >= 1:
            self.counters[("start", key)] -= 1

    def create_guest(self, guest_id, digest, ttl_s, granted_usd, *, terms=None):
        assert isinstance(granted_usd, Decimal) and len(digest) == 64
        self.guests[guest_id] = {"ip_hash": digest, "expires": time.time() + ttl_s,
                                 "claimed": None}
        if terms is not None:
            self.acceptances.append({
                "principal_kind": "guest", "principal_id": guest_id,
                "context": "trial_start", "auto_renew_accepted": False,
                "ip_hash": digest, "terms_version": terms.terms_version,
                "privacy_version": terms.privacy_version})
        self.accounts.setdefault(guest_id, {"granted": granted_usd, "settled": Decimal("0")})

    def bind_workspace(self, guest_id, workspace):
        self.workspaces[guest_id] = workspace

    def lookup(self, guest_id):
        guest, ws = self.guests.get(guest_id), self.workspaces.get(guest_id)
        if guest is None or ws is None or guest["claimed"] or guest["expires"] <= time.time():
            return None
        return studio_trial.Binding(guest_id, ws.project_id, ws.drawing_id, ws.session_id)

    def credit(self, guest_id, min_turn_usd):
        account = self.accounts.get(guest_id)
        if account is None:
            zero = Decimal("0")
            return studio_trial.CreditState(zero, zero, zero, min_turn_usd)
        held = sum((h.amount_usd for h in self.holds.values()
                    if h.guest_id == guest_id and h.settled_usd is None), Decimal("0"))
        return studio_trial.CreditState(account["granted"], account["settled"], held,
                                        min_turn_usd)

    def reserve(self, guest_id, *, turn_ref, daily_caps, min_usd):
        account = self.accounts.get(guest_id)
        if account is None:
            return FakeRefusal("insufficient_credit")
        if any(h.turn_ref == turn_ref for h in self.holds.values()):
            return FakeRefusal("turn_ref_used")
        open_holds = [h for h in self.holds.values()
                      if h.guest_id == guest_id and h.settled_usd is None]
        if open_holds:
            return FakeRefusal("turn_in_progress")
        remaining = account["granted"] - account["settled"]
        if remaining < min_usd:
            return FakeRefusal("insufficient_credit")
        amount = _micro(remaining)
        keys = {f"{_day()}:{key}": _micro(limit) for key, limit in sorted(daily_caps)}
        if any(self.counters.get(("usd", key), 0) + amount > limit
               for key, limit in keys.items()):
            return FakeRefusal("daily_cap")
        for key in keys:
            self.counters[("usd", key)] = self.counters.get(("usd", key), 0) + amount
        hold = FakeHold(str(uuid.uuid4()), guest_id, turn_ref, remaining, time.monotonic(),
                        {key: amount for key in keys})
        self.holds[hold.hold_id] = hold
        return hold

    def settle(self, hold_id, usage_usd):
        hold = self.holds[str(hold_id)]
        if hold.settled_usd is not None:
            return hold
        charged = (hold.amount_usd if usage_usd is None
                   else usage_usd.quantize(MICRO, rounding=ROUND_CEILING))
        self.accounts[hold.guest_id]["settled"] += charged
        for key, charged_micro in hold.caps.items():
            self.counters[("usd", key)] += _micro(charged) - charged_micro
        hold.settled_usd = charged
        return hold

    def sweep(self, older_than_s):
        cutoff = time.monotonic() - older_than_s
        stale = [h for h in self.holds.values() if h.settled_usd is None and h.created < cutoff]
        return [self.settle(h.hold_id, None) for h in stale]


class MemoryBackend:
    name = "memory"

    def __init__(self):
        self.ledger = MemoryLedger()

    def guest_count(self):
        return len(self.ledger.guests)

    def start_count(self, ip):
        return self.ledger.counters.get(("start", f"{_day()}:{studio_trial.ip_hash(ip)}"), 0)


class Fakes:
    def __init__(self):
        self.turnstile_calls: List[tuple] = []
        self.provisioned: List[str] = []
        self.workspaces: Dict[str, studio_trial.Workspace] = {}
        self.turns: List[Dict[str, Any]] = []
        self.turn_error: Optional[BaseException] = None
        self.provision_error: Optional[BaseException] = None

    def verify_turnstile(self, token, remote_ip):
        self.turnstile_calls.append((token, remote_ip))
        return token == GOOD_TOKEN

    def provision(self, cfg, guest_id):
        if self.provision_error is not None:
            raise self.provision_error
        self.provisioned.append(guest_id)
        ws = studio_trial.Workspace(str(uuid.uuid4()), studio_trial.TRIAL_PROJECT_NAME,
                                    cfg.sample_drawing_id, f"sess-{uuid.uuid4().hex}")
        self.workspaces[ws.session_id] = ws
        return ws

    def start_turn(self, tenant_id, session_id, **kwargs):
        self.turns.append({"tenant_id": tenant_id, "session_id": session_id, **kwargs})
        if self.turn_error is not None:
            raise self.turn_error
        return f"turn-{len(self.turns)}"


@pytest.fixture
def env(monkeypatch):
    for name in ("LEAF_TRIAL_CREDIT_USD", "LEAF_TRIAL_MIN_TURN_USD",
                 "LEAF_TRIAL_GLOBAL_DAILY_USD", "LEAF_TRIAL_IP_DAILY_USD",
                 "LEAF_TRIAL_STARTS_PER_IP_DAY", "LEAF_TRIAL_MODEL",
                 "LEAF_TRIAL_SAMPLE_DRAWING_ID", "LEAF_TOOL_SANDBOX_PROVIDER",
                 "LEAF_TRIAL_ALLOW_LOCAL_AUTHORING", "LEAF_TRIAL_SWEEP_INTERVAL_S",
                 "LEAF_STUDIO_TERMS_VERSION", "LEAF_STUDIO_PRIVACY_VERSION"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("LEAF_AUTH_LIVE", "1")
    monkeypatch.setenv("LEAF_TRUST_FORWARDED_FOR", "1")
    monkeypatch.setenv("LEAF_TRIAL_COOKIE_SECRET", "trial-cookie-secret-for-tests")
    monkeypatch.setenv("LEAF_GUEST_SECRET", "guest-upload-secret-for-tests")
    monkeypatch.setenv("LEAF_GUEST_CAP_HMAC_SECRET", "guest-cap-hmac-for-tests")
    monkeypatch.setenv("LEAF_TURNSTILE_SECRET_KEY", "turnstile-secret-for-tests")
    monkeypatch.setenv("LEAF_TRIAL_ANTHROPIC_API_KEY", TRIAL_KEY)
    monkeypatch.setenv("LEAF_TRIAL_ORG_ID", ORG_ID)


def _install(backend_obj) -> Fakes:
    fakes = Fakes()
    studio_trial.set_services(studio_trial.TrialServices(
        ledger=backend_obj.ledger,
        provision_workspace=fakes.provision,
        verify_turnstile=fakes.verify_turnstile,
        start_turn=fakes.start_turn,
        read_versions=lambda cfg, b: {"active_tool_id": None, "built_tools": [],
                                      "seen_project": b.project_id},
        read_drawing=lambda cfg, b: {"intake": {"drawing": b.drawing_id}},
        turn_context=lambda cfg, b, tier: (cfg.org_id, {"project_id": b.project_id}),
    ))
    return fakes


@pytest.fixture
def trial(env):
    backend = MemoryBackend()
    fakes = _install(backend)
    yield backend, fakes, TestClient(app_module.app)
    studio_trial.set_services(None)


_ACCEPT = {"terms_accepted": True}


def _start(client, ip="198.51.100.7", token=GOOD_TOKEN, cookie=None, terms=_ACCEPT):
    headers = {"x-forwarded-for": ip}
    if cookie:
        headers["cookie"] = f"leaf_trial={cookie}"
    return client.post("/api/trial/start", json={"turnstile_token": token, **terms},
                       headers=headers)


def test_rejected_turnstile_creates_nothing(trial):
    backend, fakes, client = trial
    for token in ("wrong-token", "   "):
        response = _start(client, token=token)
        assert response.status_code == 403
        assert response.json()["code"] == "turnstile_failed"
        assert "set-cookie" not in response.headers
    assert [call[0] for call in fakes.turnstile_calls] == ["wrong-token"]  # blank never verified
    assert backend.guest_count() == 0
    assert backend.start_count("198.51.100.7") == 0
    assert fakes.provisioned == []


def test_fourth_start_from_one_ip_in_a_day_is_429(trial):
    backend, fakes, client = trial
    for _ in range(3):
        assert _start(client, ip="203.0.113.9").status_code == 201
    fourth = _start(client, ip="203.0.113.9")
    assert fourth.status_code == 429
    assert "set-cookie" not in fourth.headers
    assert _start(client, ip="203.0.113.10").status_code == 201
    assert len(fakes.provisioned) == 4
    assert backend.start_count("203.0.113.9") == 3


def test_trial_and_guest_upload_tokens_never_cross(monkeypatch, env):
    # Same secret on both sides: only the signing domain keeps them apart.
    monkeypatch.delenv("LEAF_TRIAL_COOKIE_SECRET")
    guest_id = studio_trial.new_guest_id()
    exp = int(time.time()) + 600
    trial_token = studio_trial.sign_cookie(guest_id, exp)
    assert studio_trial.verify_cookie(trial_token) == guest_id
    assert studio_trial.verify_cookie(guest_uploads.mint_guest_session(guest_id, exp)) is None
    assert guest_uploads.verify_guest_session(trial_token) is None
    swapped = trial_token.replace(guest_id, studio_trial.new_guest_id())
    assert studio_trial.verify_cookie(swapped) is None


# POST /api/trial/claim: dual-credential gating (signed trial cookie + verified account).
def _platform():
    platform_link.platform_db()
    from leaf_platform import deps as platform_deps  # noqa: PLC0415
    from leaf_platform import store as platform_store  # noqa: PLC0415

    return platform_deps, platform_store


@dataclass
class World:
    bindings: Dict[tuple, str] = field(default_factory=dict)       # (org, binding) -> role
    projects: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    sessions: Dict[str, Dict[str, Any]] = field(default_factory=dict)


class ClaimMemoryBackend(MemoryBackend):
    def __init__(self):
        self.world = World()
        self.ledger = MemoryLedger()

    def seed_org(self, org_id):
        pass

    def seed_binding(self, org_id, role):
        binding_id = str(uuid.uuid4())
        self.world.bindings[(org_id, binding_id)] = role
        return binding_id

    def seed_trial_project(self):
        pid = str(uuid.uuid4())
        self.world.projects[pid] = {"org_id": ORG_ID, "name": f"trial {pid[:8]}", "active": None}
        return pid

    def seed_session(self, project_id, events):
        sid = f"sess-{uuid.uuid4().hex}"
        self.world.sessions[sid] = {"org_id": ORG_ID, "project_id": project_id,
                                    "events": events}
        return sid

    def projects(self, org_id):
        return [{"project_id": pid, "name": p["name"], "active": p["active"]}
                for pid, p in self.world.projects.items() if p["org_id"] == org_id]


def _install_identities(monkeypatch, backend_obj) -> Dict[str, str]:
    """Bearer token -> verified binding, through the real get_write_actor."""
    platform_deps, platform_store = _platform()
    for org in (ORG_ID, ORG_A, ORG_B):
        backend_obj.seed_org(org)
    tokens: Dict[str, tuple] = {}
    roles: Dict[str, str] = {}
    ids: Dict[str, str] = {}
    for token, org, role in (("tok-a", ORG_A, "owner"), ("tok-a-editor", ORG_A, "editor"),
                             ("tok-b", ORG_B, "owner"), ("tok-viewer", ORG_A, "read_only"),
                             ("tok-trial", ORG_ID, "owner")):
        binding_id = backend_obj.seed_binding(org, role)
        tokens[token] = (org, binding_id)
        roles[binding_id] = role
        ids[token] = binding_id

    def verified_identity(authorization):
        if not isinstance(authorization, str) or not authorization.startswith("Bearer "):
            raise HTTPException(status_code=401, detail="missing bearer token")
        token = authorization[len("Bearer "):]
        if token == "tok-unbound":
            raise HTTPException(status_code=403, detail="no active platform identity binding")
        if token not in tokens:
            raise HTTPException(status_code=401, detail="invalid token")
        org, binding_id = tokens[token]
        return SimpleNamespace(platform_tenant_id=uuid.UUID(org),
                               binding_id=uuid.UUID(binding_id))

    monkeypatch.setattr(platform_deps, "_verified_identity", verified_identity)
    monkeypatch.setattr(platform_store, "active_identity_role",
                        lambda org, binding_id: roles.get(str(binding_id)))
    return ids


def _install_services(backend_obj) -> List[tuple]:
    calls: List[tuple] = []

    def start_turn(tenant_id, session_id, **kwargs):
        calls.append(("turn", tenant_id, session_id))
        return "turn-x"

    studio_trial.set_services(studio_trial.TrialServices(
        ledger=backend_obj.ledger,
        provision_workspace=lambda cfg, guest_id: pytest.fail("claim tests never provision"),
        verify_turnstile=lambda token, ip: False,
        start_turn=start_turn,
        read_versions=lambda cfg, b: {"active_tool_id": None, "built_tools": []},
        read_drawing=lambda cfg, b: {"intake": {"drawing": b.drawing_id}},
        ensure_drawing=lambda org_id, drawing_id: calls.append(("drawing", org_id, drawing_id)),
        turn_context=lambda cfg, b, tier: (cfg.org_id, {"project_id": b.project_id}),
    ))
    return calls


@pytest.fixture
def mclaim(env, monkeypatch):
    memory_backend = ClaimMemoryBackend()
    ids = _install_identities(monkeypatch, memory_backend)
    calls = _install_services(memory_backend)
    yield SimpleNamespace(backend=memory_backend, ids=ids, calls=calls,
                          client=TestClient(app_module.app))
    studio_trial.set_services(None)


def _guest(backend, *, tools=(), active=None, change_sets=(), events=3):
    """A live guest whose trial project holds ``tools`` and whose session has a
    non-empty transcript; -> ids, cookie and the trial tool ids by version."""
    guest_id = studio_trial.new_guest_id()
    project_id = backend.seed_trial_project()
    session_id = backend.seed_session(project_id, events)
    backend.ledger.create_guest(guest_id, "a" * 64, 600, Decimal("0.25"))
    backend.ledger.bind_workspace(guest_id, studio_trial.Workspace(
        project_id, studio_trial.TRIAL_PROJECT_NAME, DRAWING, session_id))
    cookie = studio_trial.sign_cookie(guest_id, int(time.time()) + 600)
    return SimpleNamespace(guest_id=guest_id, project_id=project_id, session_id=session_id,
                           cookie=cookie)


def _claim(client, cookie=None, token: Optional[str] = "tok-a", body: Any = None,
           headers: Optional[Dict[str, str]] = None):
    sent = {"x-forwarded-for": "198.51.100.7"}
    if cookie:
        sent["cookie"] = f"leaf_trial={cookie}"
    if token:
        sent["authorization"] = f"Bearer {token}"
    sent.update(headers or {})
    if body is None:
        return client.post("/api/trial/claim", headers=sent)
    return client.post("/api/trial/claim", json=body, headers=sent)


@pytest.mark.parametrize("kind", ["missing", "tampered", "expired", "guest_upload_token"])
def test_claim_needs_a_valid_trial_cookie(mclaim, kind):
    guest = _guest(mclaim.backend)
    if kind == "missing":
        token = None
    elif kind == "tampered":
        token = guest.cookie[:-4] + ("0000" if not guest.cookie.endswith("0000") else "1111")
    elif kind == "expired":
        token = studio_trial.sign_cookie(guest.guest_id, int(time.time()) - 1)
    else:
        token = guest_uploads.mint_guest_session(guest.guest_id, int(time.time()) + 600)
    response = _claim(mclaim.client, token)
    assert response.status_code == 401
    assert response.json()["code"] == "trial_session_required"
    assert mclaim.backend.projects(ORG_A) == []


@pytest.mark.parametrize("token,status", [
    (None, 401), ("tok-forged", 401), ("tok-unbound", 403), ("tok-viewer", 403)])
def test_claim_needs_a_verified_owner_or_editor(mclaim, token, status):
    guest = _guest(mclaim.backend)
    response = _claim(mclaim.client, guest.cookie, token=token,
                      headers={"x-org-id": ORG_B})  # ignored under live auth
    assert response.status_code == status
    assert mclaim.backend.projects(ORG_A) == [] and mclaim.backend.projects(ORG_B) == []
    me = mclaim.client.get("/api/trial/me", headers={"cookie": f"leaf_trial={guest.cookie}"})
    assert me.status_code == 200  # the guest is still unclaimed


# Frozen HTTP status and envelope vocabulary for platform authentication.
@pytest.fixture
def live_auth(monkeypatch):
    for name, value in _ENV.items():
        monkeypatch.setenv(name, value)
    tenancy.reset_store()
    yield
    tenancy.reset_store()


def _auth_header(case: str):
    if case == "missing":
        return None, None
    if case == "malformed":
        value = "Basic sensitive-malformed-header"
        return value, value
    if case == "expired":
        token = mint(exp_delta=-30)
    elif case == "wrong_issuer":
        token = mint(iss="https://wrong-issuer.example/")
    elif case == "wrong_audience":
        token = mint(aud="https://wrong-audience.example")
    else:  # pragma: no cover
        raise AssertionError(case)
    return bearer(token), token


@pytest.mark.usefixtures("live_auth")
@pytest.mark.parametrize(
    "case", ["missing", "malformed", "expired", "wrong_issuer", "wrong_audience"])
def test_unauthenticated_matrix_has_exact_status_code_and_no_echo(case, capsys, caplog):
    header, sensitive = _auth_header(case)
    headers = {"Authorization": header} if header is not None else {}
    response = _client().get("/api/session", headers=headers)
    body = response.json()
    assert response.status_code == 401
    assert body["error"]["error_code"] == ErrorCode.UNAUTHENTICATED
    assert body["error"]["retryable"] is False
    assert body["degraded_mode"] is False
    captured = capsys.readouterr()
    observable = (
        json.dumps(body) + captured.out + captured.err
        + "".join(record.getMessage() for record in caplog.records)
    )
    if sensitive:
        assert sensitive not in observable


@pytest.fixture
def fork_client(monkeypatch):
    from routers import sessions

    org, project = str(uuid.uuid4()), str(uuid.uuid4())
    source = dict(session_id="original", tenant_id=org, drawing_id="drawing",
                  org_id=org, project_id=project)
    app = FastAPI()
    app.include_router(sessions.router)
    app.dependency_overrides[sessions.deps.require_active_tenant] = lambda: org
    monkeypatch.setenv("STUDIO_SESSION_FORK", "true")
    monkeypatch.setattr(sessions.session_store, "get_session", lambda sid: source if sid == "original" else None)
    monkeypatch.setattr(sessions.request_journal, "enabled", lambda: True)
    return TestClient(app), sessions, source


@pytest.mark.parametrize("flag", [None, "0", "false"])
def test_session_fork_closed_before_auth(fork_client, monkeypatch, flag):
    client, sessions, _ = fork_client
    if flag is None:
        monkeypatch.delenv("STUDIO_SESSION_FORK")
    else:
        monkeypatch.setenv("STUDIO_SESSION_FORK", flag)
    client.app.dependency_overrides[sessions.deps.require_active_tenant] = lambda: pytest.fail("auth reached")
    assert client.post("/api/sessions/original/turns/1/variants", json={}).status_code == 404
    assert client.post("/api/sessions/original/turns/1/variants/1/activate").status_code == 404


def test_session_fork_hides_foreign_project(fork_client):
    client, sessions, _ = fork_client
    client.app.dependency_overrides[sessions.deps.require_active_tenant] = lambda: str(uuid.uuid4())
    assert client.post("/api/sessions/original/turns/1/variants", json={}).status_code == 404
    assert client.post("/api/sessions/original/turns/1/variants/1/activate").status_code == 404


def test_session_variants_preserve_history_and_journal(fork_client, monkeypatch):
    import sqlite3
    from contextlib import contextmanager

    client, sessions, source = fork_client
    org, project = source["org_id"], source["project_id"]

    def authorize(tenant, project_id, *, write):
        assert (tenant, project_id) == (org, project)
        return org

    monkeypatch.setattr(platform_link, "require_project_access", authorize)
    db = sqlite3.connect(":memory:", check_same_thread=False)
    db.executescript("""
        CREATE TABLE app_sessions(session_id TEXT PRIMARY KEY, tenant_id, drawing_id, status,
            created_at, updated_at, last_seq, active_turn_id, model, org_id, project_id, scope_kind,
            scope_handle, title, turn_count);
        CREATE TABLE app_session_turn_variants(session_id, tenant_id, org_id, project_id,
            group_id, turn_index, variant_index, branch_json, active,
            PRIMARY KEY(session_id, group_id, variant_index));
        CREATE UNIQUE INDEX active_variant ON app_session_turn_variants(session_id, turn_index) WHERE active;
        CREATE TABLE app_session_events(session_id, seq, turn_id, type, data_json, created_at,
            PRIMARY KEY(session_id, seq));
        CREATE TABLE app_session_requests(request_id TEXT PRIMARY KEY, tenant_id, drawing_id,
            session_id, principal_key, payload_digest, org_id, project_id, state, created_at,
            updated_at, terminal_at, response_status, response_json);
    """)
    db.execute("CREATE UNIQUE INDEX one_project ON app_sessions(org_id, project_id)")
    db.execute("CREATE UNIQUE INDEX one_drawing ON app_sessions(tenant_id, drawing_id)")
    db.execute("INSERT INTO app_sessions(session_id, tenant_id, drawing_id, org_id, project_id, last_seq)"
               " VALUES ('original', ?, 'drawing', ?, ?, 6)", (f"project:{org}:{project}", org, project))
    db.executemany("INSERT INTO app_session_events VALUES ('original', ?, ?, ?, ?, 1)", [
        (1, "a", "turn_started", '{"text":"first"}'), (2, "a", "turn_complete", '{}'),
        (3, "b", "turn_started", '{"text":"second"}'), (4, "b", "turn_complete", '{}'),
        (5, "c", "turn_started", '{"text":"third"}'), (6, "c", "turn_complete", '{}'),
    ])
    db.commit()

    def decode(cursor, row):
        return {col[0]: json.loads(value) if col[0].endswith("_json") else value
                for col, value in zip(cursor.description, row)}

    db.row_factory = decode

    @contextmanager
    def transaction():
        with db:
            yield SimpleNamespace(execute=lambda sql, args: db.execute(
                sql.replace("%s", "?").replace("::jsonb", "")
                .replace(" FOR NO KEY UPDATE", "").replace(" FOR SHARE", ""), args))

    monkeypatch.setattr(sessions.request_journal, "platform_db", lambda: SimpleNamespace(transaction=transaction))

    path = "/api/sessions/original/turns/2/variants"
    body = {"request_id": str(uuid.uuid4())}

    def transcript():
        response = client.get("/api/sessions/original/transcript")
        assert response.status_code == 200
        return response.json()["events"]

    def without_variants(events):
        fields = {"variant_group_id", "variant_index", "variant_count"}
        return [{k: v for k, v in event.items() if k not in fields} for event in events]

    try:
        session = db.execute("SELECT * FROM app_sessions").fetchone()
        before = transcript()
        assert client.post(path.replace("/2/", "/4/"), json=body).status_code == 400
        response = client.post(path, json=body)
        assert response.status_code == 200
        group = response.json()["variant_group_id"]
        regenerated = transcript()
        assert regenerated[:-1] == before[:2]
        prompt = regenerated[-1]
        assert prompt["data"] == {"text": "second"}
        assert (prompt["variant_index"], prompt["variant_count"], prompt["variant_group_id"]) == (2, 2, group)
        assert client.post(path, json=body).json()["variant_group_id"] == group
        assert client.post(path, json={**body, "edited_text": "different"}).status_code == 409
        assert transcript() == regenerated
        for _ in range(2):
            assert client.post(path + "/1/activate").status_code == 200
            restored = transcript()
            prompt = restored[2]
            assert (prompt["variant_index"], prompt["variant_count"], prompt["variant_group_id"]) == (1, 2, group)
            assert without_variants(restored) == before
        assert client.post(path, json=body).status_code == 200
        assert without_variants(transcript()) == before
        assert db.execute("SELECT COUNT(*) AS n FROM app_session_turn_variants").fetchone()["n"] == 2

        edit = {"request_id": str(uuid.uuid4()), "edited_text": "replacement"}
        assert client.post(path, json=edit).json()["variant_index"] == 3
        assert transcript()[-1]["data"] == {"text": "replacement"}
        assert db.execute("SELECT * FROM app_sessions").fetchall() == [session]
        assert db.execute("SELECT COUNT(*) AS n FROM app_session_events").fetchone()["n"] == 6

        # A normal send replaces the preview and stays on this branch.
        db.executemany("INSERT INTO app_session_events VALUES ('original', ?, 'd', ?, ?, 1)", [
            (7, "turn_started", '{"text":"replacement"}'), (8, "turn_complete", '{}'),
        ])
        db.execute("UPDATE app_sessions SET last_seq=8")
        db.commit()
        sent = transcript()
        assert [event["seq"] for event in sent] == [1, 2, 7, 8]
        assert sent[2]["variant_index"] == 3
        assert client.post(path + "/1/activate").status_code == 200
        assert without_variants(transcript()) == before
        assert client.post(path + "/3/activate").status_code == 200
        assert transcript() == sent
        earlier = path.replace("/2/", "/1/")
        assert client.post(earlier, json={"request_id": str(uuid.uuid4())}).status_code == 200
        assert len(transcript()) == 1
        assert client.post(earlier + "/1/activate").status_code == 200
        restored = transcript()
        assert (restored[0]["variant_index"], restored[0]["variant_count"]) == (1, 2)
        assert without_variants(restored) == without_variants(sent)
        assert restored[2:] == sent[2:]
        assert client.post(path + "/1/activate").status_code == 200
        assert without_variants(transcript()) == before
    finally:
        db.close()


@pytest.fixture
def conversation_client(monkeypatch, tmp_path):
    from routers import sessions

    store = sessions.session_store
    monkeypatch.setenv("LEAF_SESSIONS_STORE", "legacy")
    monkeypatch.setenv("STUDIO_SESSION_DELETE", "true")
    monkeypatch.setattr(store, "DB_PATH", tmp_path / "sessions.db")
    monkeypatch.setattr(store, "_conn", None)
    app = FastAPI()
    app.include_router(sessions.router)
    app.dependency_overrides[sessions.deps.require_active_tenant] = lambda: "owner"
    try:
        sid = store.get_or_create_session("owner", "drawing")["session_id"]
        with TestClient(app) as client:
            yield client, sessions, sid
    finally:
        if store._conn is not None:
            store._conn.close()


def test_delete_hides_only_owned_conversation(conversation_client):
    client, sessions, sid = conversation_client
    store = sessions.session_store
    other = store.get_or_create_session("owner", "other")["session_id"]
    path = f"/api/sessions/{sid}"

    def listed():
        return {row["id"] for row in client.get("/api/sessions").json()["sessions"]}

    assert listed() == {sid, other}
    assert client.delete(path).status_code == 204
    assert listed() == {other}
    assert client.get(path + "/transcript").status_code == 404
    assert client.get(path + "/stream").status_code == 404
    assert not store.try_begin_turn(sid, "late", stale_after_s=60)
    deleted_at = store.get_session(sid, include_deleted=True)["deleted_at"]
    assert client.delete(path).status_code == 204
    assert store.get_session(sid, include_deleted=True)["deleted_at"] == deleted_at


def test_delete_hides_foreign_and_missing_conversations(conversation_client):
    client, sessions, sid = conversation_client
    auth = sessions.deps.require_active_tenant
    path = f"/api/sessions/{sid}"
    client.app.dependency_overrides[auth] = lambda: "foreign"
    assert client.delete(path).status_code == 404
    assert client.delete("/api/sessions/missing").status_code == 404
    assert sessions.session_store.get_session(sid) is not None
    client.app.dependency_overrides[auth] = lambda: "owner"
    assert client.delete(path).status_code == 204
    client.app.dependency_overrides[auth] = lambda: "foreign"
    assert client.delete(path).status_code == 404


def test_delete_refuses_active_turn(conversation_client):
    client, sessions, sid = conversation_client
    store = sessions.session_store
    assert store.try_begin_turn(sid, "running", stale_after_s=60)
    response = client.delete(f"/api/sessions/{sid}")
    assert response.status_code == 409
    assert response.json()["error"]["error_code"] == "TURN_ACTIVE"
    assert store.get_session(sid)["active_turn_id"] == "running"


def test_delete_closed_before_auth(conversation_client, monkeypatch):
    client, sessions, sid = conversation_client
    monkeypatch.delenv("STUDIO_SESSION_DELETE")
    client.app.dependency_overrides[sessions.deps.require_active_tenant] = lambda: pytest.fail("auth reached")
    assert client.delete(f"/api/sessions/{sid}").status_code == 404
    assert sessions.session_store.get_session(sid) is not None


def test_repeat_delete_rechecks_project_write_access(conversation_client, monkeypatch):
    client, sessions, sid = conversation_client
    org, project = str(uuid.uuid4()), str(uuid.uuid4())
    client.app.dependency_overrides[sessions.deps.require_active_tenant] = lambda: org
    deleted = dict(session_id=sid, tenant_id=org, org_id=org, project_id=project, deleted_at=1)
    monkeypatch.setattr(sessions.session_store, "get_session",
                        lambda key, *, include_deleted: deleted if include_deleted else None)

    def revoked(tenant, project_id, *, write):
        assert (tenant, project_id, write) == (org, project, True)
        raise sessions.platform_link.ProjectSessionForbidden()

    monkeypatch.setattr(sessions.platform_link, "require_project_access", revoked)
    assert client.delete(f"/api/sessions/{sid}").status_code == 404


def test_delete_then_recreate_starts_fresh_isolated_conversation(conversation_client, monkeypatch):
    # A deleted conversation must release its (tenant, drawing) identity: the
    # next create is a new empty session, never the deleted row (0157).
    client, sessions, old = conversation_client
    store, auth = sessions.session_store, sessions.deps.require_active_tenant
    monkeypatch.setattr(sessions.drawing_access, "standalone_drawing_readable", lambda *_: True)
    monkeypatch.setattr(sessions.instant_execution, "prepare_session",
                        lambda *_: {"ready": False, "reason": "test"})

    def act_as(tenant):
        client.app.dependency_overrides[auth] = lambda: tenant

    def create():
        response = client.post("/api/sessions", json={"drawing_id": "drawing"})
        assert response.status_code == 200
        return response.json()["session_id"]

    def listed():
        return {row["id"] for row in client.get("/api/sessions").json()["sessions"]}

    store.append_event(old, "t1", "turn_started", {"text": "deleted words"})
    assert create() == old
    act_as("foreign")
    foreign = create()
    assert foreign != old
    act_as("owner")
    assert client.delete(f"/api/sessions/{old}").status_code == 204
    deleted_at = store.get_session(old, include_deleted=True)["deleted_at"]

    new = create()
    assert new not in (old, foreign)
    assert create() == new
    assert client.get(f"/api/sessions/{new}/transcript").json()["events"] == []
    assert store.get_session(new)["last_seq"] == 0
    assert listed() == {new}
    for suffix in ("/transcript", "/stream"):
        assert client.get(f"/api/sessions/{old}{suffix}").status_code == 404
    assert store.get_session(old) is None
    assert client.delete(f"/api/sessions/{old}").status_code == 204
    assert store.get_session(old, include_deleted=True)["deleted_at"] == deleted_at
    assert store.get_session(old, include_deleted=True)["tenant_id"] == "owner"

    act_as("foreign")
    assert listed() == {foreign}
    for sid in (old, new):
        assert client.delete(f"/api/sessions/{sid}").status_code == 404
    assert create() == foreign
    assert client.delete(f"/api/sessions/{foreign}").status_code == 204
    assert create() not in (old, new, foreign)
    act_as("owner")
    assert listed() == {new}
    assert store.get_session(new) is not None


def test_deleted_session_refuses_admission_and_never_stalls_queue_recovery(conversation_client, monkeypatch):
    # B1: a DELETE that commits between the route's session read and journal
    # admission must not leave a queued row, and an older queued row on a
    # deleted session must not stop recovery for another org's live session.
    import sqlite3
    from contextlib import contextmanager
    from psycopg.types.json import Jsonb

    client, sessions, sid = conversation_client
    journal = sessions.request_journal
    db = sqlite3.connect(":memory:", check_same_thread=False)
    db.executescript("""
        CREATE TABLE app_sessions(session_id TEXT PRIMARY KEY, deleted_at, active_turn_id,
            turn_started_at, active_turn_tier, active_turn_subject, updated_at);
        CREATE TABLE app_session_requests(request_id TEXT PRIMARY KEY, tenant_id, drawing_id,
            session_id, principal_key, payload_digest, org_id, project_id, state, created_at,
            updated_at, terminal_at, response_status, response_json, recoverable_json,
            turn_id, lease_owner, lease_expires_at);
    """)
    db.executemany("INSERT INTO app_sessions(session_id, deleted_at) VALUES (?, ?)",
                   [(sid, 1.0), ("live", None)])
    db.commit()
    db.row_factory = lambda cursor, row: {
        col[0]: value for col, value in zip(cursor.description, row)}

    def execute(sql, args=()):
        for clause in (" FOR KEY SHARE", " FOR UPDATE OF queued SKIP LOCKED", " FOR UPDATE"):
            sql = sql.replace(clause, "")
        return db.execute(sql.replace("%s", "?"), tuple(
            json.dumps(arg.obj) if isinstance(arg, Jsonb) else arg for arg in args))

    @contextmanager
    def transaction():
        with db:
            yield SimpleNamespace(execute=execute)

    monkeypatch.setattr(journal, "enabled", lambda: True)
    monkeypatch.setattr(journal, "platform_db", lambda: SimpleNamespace(transaction=transaction))
    monkeypatch.setattr(sessions.drawing_access, "standalone_drawing_readable", lambda *_: True)
    try:
        # (a) The route still sees the session; the journal authority does not.
        response = client.post(f"/api/sessions/{sid}/messages", json={
            "text": "hello", "queue": True, "request_id": str(uuid.uuid4())})
        assert response.status_code == 404
        assert response.json()["error"]["error_code"] == ErrorCode.SESSION_NOT_FOUND
        assert db.execute("SELECT COUNT(*) AS n FROM app_session_requests").fetchone()["n"] == 0
        with pytest.raises(journal.SessionDeletedError):
            journal.admit_request(request_id=str(uuid.uuid4()), tenant_id="owner", drawing_id="drawing",
                                  session_id=sid, principal_key="", digest="0" * 64)
        assert db.execute("SELECT COUNT(*) AS n FROM app_session_requests").fetchone()["n"] == 0

        # (b) The oldest queued row belongs to the deleted session of org A.
        db.executemany(
            "INSERT INTO app_session_requests(request_id, tenant_id, drawing_id, session_id,"
            " principal_key, state, created_at, recoverable_json) VALUES (?,?,?,?,'','queued',?,?)",
            [("orphan", "org-a", "drawing", sid, 1.0, '{"text":"stale"}'),
             ("waiting", "org-b", "drawing", "live", 2.0, '{"text":"next"}')])
        db.commit()
        claimed = journal.claim_next_queued_and_turn(lease_seconds=60, stale_after_s=60)
        assert claimed is not None
        assert (claimed["request_id"], claimed["tenant_id"], claimed["state"]) == ("waiting", "org-b", "executing")
        assert claimed["recoverable_json"] == {"text": "next"}
        live = db.execute("SELECT active_turn_id FROM app_sessions WHERE session_id='live'").fetchone()
        assert live["active_turn_id"] == claimed["turn_id"]
        orphan = db.execute("SELECT * FROM app_session_requests WHERE request_id='orphan'").fetchone()
        assert (orphan["state"], orphan["response_status"], orphan["recoverable_json"]) == ("failed", 404, None)
        assert json.loads(orphan["response_json"])["error"]["error_code"] == "session_deleted"
        assert db.execute("SELECT active_turn_id FROM app_sessions WHERE session_id=?",
                          (sid,)).fetchone()["active_turn_id"] is None
        assert journal.claim_next_queued_and_turn(lease_seconds=60, stale_after_s=60) is None
    finally:
        db.close()


def test_revit_session_scope_and_packet_invariants(monkeypatch, tmp_path):
    """Giga Gap 3: Revit session scope avoids rooftop_demo fallback, stays tenant-isolated,
    is bounded in size, bypasses sample_drawing_branch_refused, and feeds ContextPacket."""
    import context_packet
    from routers import agent as agent_router
    import session_store

    monkeypatch.delenv("LEAF_AUTH_ENFORCED", raising=False)
    monkeypatch.setattr(session_store, "DB_PATH", tmp_path / "revit_sessions.db")
    monkeypatch.setattr(session_store, "_conn", None)
    session_store.clear_session_revit_contexts()
    try:
        client = TestClient(app_module.app)
        # 1. Legacy payload stays backward-compatible (no revit_context/target added).
        legacy = client.post("/api/sessions", json={"drawing_id": "rooftop_demo"})
        assert legacy.status_code == 200
        legacy_body = legacy.json()
        assert "revit_context" not in legacy_body
        assert "target" not in legacy_body

        # 2. Revit session scope works without drawing_id and does not fall back to rooftop_demo.
        payload = {
            "target": "revit",
            "model_digest": {"model_id": "giga-dc-01", "levels": ["L1", "L2"], "equipment_count": 14},
            "spec_table": {"columns": ["SpecId", "kVA"], "rows": [["XFMR-3600", 3600]]},
            "spec_mapper_state": {"mapped": 12, "unmapped": 2},
        }
        res = client.post("/api/sessions", json=payload)
        assert res.status_code == 200
        body = res.json()
        assert body["target"] == "revit"
        assert body["scope"]["handle"] == "revit:giga-dc-01"
        assert body["revit_context"]["model_digest"]["model_id"] == "giga-dc-01"
        assert body["revit_context"]["spec_table"]["rows"][0][0] == "XFMR-3600"
        assert body["revit_context"]["spec_mapper_state"]["unmapped"] == 2

        # 3. Tenant isolation on stored Revit context + sample_drawing_branch_refused exemption.
        sid = body["session_id"]
        sess = session_store.get_session(sid)
        assert sess is not None
        assert session_store.get_session_revit_context(sid, sess["tenant_id"]) is not None
        assert session_store.get_session_revit_context(sid, "other-tenant") is None
        fake_sample_revit = {**sess, "drawing_id": "rooftop_demo"}
        assert agent_router.sample_drawing_plan_refusal(
            "propose_build_plan", {"plan": {"target": "branch"}}, fake_sample_revit,
        ) is None
        assert agent_router.sample_drawing_plan_refusal(
            "propose_build_plan", {"plan": {"target": "branch"}},
            {"session_id": "non-revit", "tenant_id": sess["tenant_id"], "drawing_id": "rooftop_demo"},
        ) == agent_router.SAMPLE_DRAWING_BRANCH_REFUSAL

        # 4. Oversized or invalid Revit payloads fail closed with 400.
        bad_target = client.post("/api/sessions", json={"drawing_id": "rooftop_demo", "target": "invalid"})
        assert bad_target.status_code == 400
        oversized = client.post("/api/sessions", json={
            "target": "revit",
            "model_digest": {"blob": "x" * (session_store.MAX_REVIT_CONTEXT_BYTES + 1024)},
        })
        assert oversized.status_code == 400

        # 5. ContextPacket surfaces Revit scope without reading 2D DXF storage.
        pkt = context_packet.build_packet(
            sess["tenant_id"], sess["drawing_id"],
            revit_context=session_store.get_session_revit_context(sid, sess["tenant_id"]),
            grant_timeout_s=0.05,
        )
        assert pkt["target"] == "revit"
        assert pkt["drawing"] is None
        assert pkt["revit_context"]["spec_mapper_state"]["mapped"] == 12

        # 6. Restart/eviction survival: clearing in-memory _revit_contexts preserves Revit scope.
        from routers import sessions as sessions_router
        import turn_runner

        session_store.clear_session_revit_contexts()
        assert session_store.is_revit_session_row(sess) is True
        assert session_store.is_revit_session_row({"drawing_id": "rooftop_demo"}) is False
        baseline = session_store.get_session_revit_context(sid, sess["tenant_id"], sess=sess)
        assert baseline == {"target": "revit", "scope_handle": "revit:giga-dc-01"}
        assert session_store.get_session_revit_context(sid, "other-tenant", sess=sess) is None
        assert agent_router._is_revit_session(sess) is True
        assert agent_router.sample_drawing_plan_refusal(
            "propose_build_plan", {"plan": {"target": "branch"}}, sess,
        ) is None
        pkt_after_restart = context_packet.build_packet(
            sess["tenant_id"], sess["drawing_id"],
            revit_context=None,
            grant_timeout_s=0.05,
        )
        assert pkt_after_restart["target"] == "revit"
        assert pkt_after_restart["drawing"] is None
        assert pkt_after_restart["revit_context"]["scope_handle"] == "revit:giga-dc-01"

        monkeypatch.setattr(turn_runner, "start_turn", lambda *a, **kw: "turn-revit-restart")
        msg_after_restart = client.post(
            f"/api/sessions/{sid}/messages",
            json={"text": "inspect revit panels"},
        )
        assert msg_after_restart.status_code in (200, 202), msg_after_restart.text

        # 7. Two Revit sessions without model_id get distinct revit:session:... handles and never collide.
        r1 = client.post("/api/sessions", json={
            "target": "revit",
            "spec_table": {"columns": ["SpecId"], "rows": [["PANEL-A"]]},
        })
        r2 = client.post("/api/sessions", json={
            "target": "revit",
            "spec_table": {"columns": ["SpecId"], "rows": [["PANEL-B"]]},
        })
        assert r1.status_code == 200 and r2.status_code == 200
        b1, b2 = r1.json(), r2.json()
        assert b1["session_id"] != b2["session_id"]
        assert b1["scope"]["handle"].startswith("revit:session:")
        assert b2["scope"]["handle"].startswith("revit:session:")
        assert b1["scope"]["handle"] != b2["scope"]["handle"]
        s1 = session_store.get_session(b1["session_id"])
        s2 = session_store.get_session(b2["session_id"])
        assert s1["drawing_id"] != s2["drawing_id"]
        ctx1 = session_store.get_session_revit_context(b1["session_id"], s1["tenant_id"], sess=s1)
        ctx2 = session_store.get_session_revit_context(b2["session_id"], s2["tenant_id"], sess=s2)
        assert ctx1["spec_table"]["rows"] == [["PANEL-A"]]
        assert ctx2["spec_table"]["rows"] == [["PANEL-B"]]
        assert sessions_router._revit_default_drawing_id(
            None, None, project_id="11111111-1111-1111-1111-111111111111",
        ) == "revit:project:11111111-1111-1111-1111-111111111111"

        # 8. Sending target="revit" / revit_context in post_message to a non-Revit session fails closed.
        legacy_sid = legacy_body["session_id"]
        legacy_sess = session_store.get_session(legacy_sid)
        assert legacy_sess is not None
        hijack = client.post(
            f"/api/sessions/{legacy_sid}/messages",
            json={
                "text": "try to mutate 2d session",
                "target": "revit",
                "revit_context": {"spec_table": {"rows": [["BAD"]]}},
            },
        )
        assert hijack.status_code == 400
        assert session_store.is_revit_session_row(session_store.get_session(legacy_sid)) is False
        assert session_store.get_session_revit_context(
            legacy_sid, legacy_sess["tenant_id"], sess=legacy_sess,
        ) is None
    finally:
        session_store.clear_session_revit_contexts()


def test_project_scoped_session_binds_active_drawing_and_preserves_tenancy(conversation_client, monkeypatch):
    client, sessions, _ = conversation_client
    org_id, other_org = str(uuid.uuid4()), str(uuid.uuid4())
    pid_tpl, pid_empty = str(uuid.uuid4()), str(uuid.uuid4())
    dwg_id, ver_id = str(uuid.uuid4()), str(uuid.uuid4())
    client.app.dependency_overrides[sessions.deps.require_active_tenant] = lambda: org_id
    monkeypatch.setattr(sessions.request_journal, "enabled", lambda: True)
    monkeypatch.setattr(sessions.request_journal, "active_counts", lambda *a, **kw: {"executing": 0, "queued": 0})
    monkeypatch.setattr(sessions.request_journal, "admit_request", lambda **kw: ({"state": "admitted"}, True))
    monkeypatch.setattr(sessions.instant_execution, "prepare_session", lambda *_: {"ready": False, "reason": "test"})
    monkeypatch.setattr(sessions.session_policy, "get_policy", lambda *_: "confirm_all")

    def require_access(tenant, project_id, *, write=False):
        if str(tenant) != org_id or project_id not in (pid_tpl, pid_empty):
            raise sessions.platform_link.ProjectSessionForbidden()
        return org_id

    monkeypatch.setattr(sessions.platform_link, "require_project_access", require_access)
    stored: dict[str, dict] = {}

    def fake_get_or_create(tenant_id, drawing_id, model=None, *, org_id=None, project_id=None, **kw):
        row = stored.setdefault(project_id, {
            "session_id": f"sess-{project_id[:8]}", "tenant_id": tenant_id, "drawing_id": drawing_id,
            "status": "active", "created_at": 1.0, "model": model, "org_id": org_id, "project_id": project_id,
            "scope_kind": kw.get("scope_kind"), "scope_handle": kw.get("scope_handle"), "deleted_at": None,
        })
        return row

    monkeypatch.setattr(sessions.session_store, "get_or_create_session", fake_get_or_create)
    monkeypatch.setattr(sessions.session_store, "get_session", lambda sid, **kw: next(
        (r for r in stored.values() if r["session_id"] == sid), None))
    monkeypatch.setattr(sessions.platform_link, "require_project_session_access",
                        lambda sess, tenant, *, write=False: sess if sess and sess["org_id"] == str(tenant) else None)

    class _FakeCur:
        def __init__(self): self.row = None
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def execute(self, sql, params):
            o, p = str(params[0]), str(params[1])
            self.row = {"drawing_id": dwg_id, "version_id": ver_id} if (o, p) == (org_id, pid_tpl) else None
        def fetchone(self): return self.row

    class _FakeDb:
        def run_transaction(self, fn, **kw):
            return fn(type("C", (), {"cursor": lambda self: _FakeCur()})())

    monkeypatch.setattr(sessions.platform_link, "platform_db", lambda: _FakeDb())

    # 1. Template project binds its active drawing_id (!= "default") on project-scoped attach.
    r_tpl = client.post("/api/sessions", json={"project_id": pid_tpl, "scope": {"kind": "project", "handle": pid_tpl}})
    assert r_tpl.status_code == 200
    sid_tpl = r_tpl.json()["session_id"]
    assert stored[pid_tpl]["drawing_id"] == dwg_id
    assert stored[pid_tpl]["drawing_id"] != sessions.DEFAULT_SCOPE_DRAWING_ID

    # 2. Empty project keeps DEFAULT_SCOPE_DRAWING_ID cleanly.
    r_empty = client.post("/api/sessions", json={"project_id": pid_empty, "scope": {"kind": "project", "handle": pid_empty}})
    assert r_empty.status_code == 200
    assert stored[pid_empty]["drawing_id"] == sessions.DEFAULT_SCOPE_DRAWING_ID

    # 3. Fail-closed tenancy: foreign org never resolves template project's drawing.
    assert sessions._project_head_drawing(other_org, pid_tpl) is None

    # 4. First message without project_context auto-freezes the project's head drawing for drawing_state.
    expected_binding = {
        "schema": sessions.project_execution_context.SCHEMA, "organization_id": org_id,
        "project_id": pid_tpl, "drawing_id": dwg_id, "input_version_id": ver_id, "intake_sha256": "a" * 64,
    }
    monkeypatch.setattr(sessions.project_execution_context, "freeze",
                        lambda t, s, req, **kw: expected_binding if req == {"project_id": pid_tpl, "input_version_id": ver_id} else None)
    monkeypatch.setattr(sessions.request_journal, "enabled", lambda: False)
    monkeypatch.setattr(sessions.entitlements, "resolve_studio_tier", lambda *_: "lite")
    monkeypatch.setattr(sessions.entitlements, "resolve_roles", lambda *_: ((), False))
    monkeypatch.setattr(sessions.entitlements, "entitlements_for", lambda *a, **kw: {"converse": True})
    captured: dict = {}
    monkeypatch.setattr(sessions.turn_runner, "start_turn",
                        lambda *a, **kw: captured.update(kw) or "turn-tpl-1")
    r_msg = client.post(f"/api/sessions/{sid_tpl}/messages", json={"text": "summarize this drawing"})
    assert r_msg.status_code == 202, r_msg.text
    assert captured.get("project_execution_context") == expected_binding


def test_standalone_revit_durable_target_and_gate_invariants(monkeypatch, tmp_path):
    """T-03 V2: durable `target='revit'` + `revit:` drawing_id governs every
    standalone_drawing_readable gate across restart; spoofed `revit:*` and
    non-`revit:` standalone requests fail closed."""
    from types import SimpleNamespace
    import build_stage_authority
    import drawing_access
    import session_store
    import turn_runner
    from routers import agent as agent_router

    monkeypatch.delenv("LEAF_AUTH_ENFORCED", raising=False)
    monkeypatch.setattr(session_store, "DB_PATH", tmp_path / "revit_gate.db")
    monkeypatch.setattr(session_store, "_conn", None)
    dispatch_token = "unit-test-dispatch-token"
    monkeypatch.setenv("LEAF_APP_DISPATCH_SECRET", dispatch_token)
    monkeypatch.setenv("LEAF_CONVERSE_HARNESS_URL", "http://harness.test")
    monkeypatch.setattr(agent_router.agent_gate, "read_pending_strict", lambda _cid: (None, "missing"))
    monkeypatch.setattr(
        turn_runner.requests, "post",
        lambda *_a, **_k: SimpleNamespace(status_code=200, iter_lines=lambda **_kw: iter([]), close=lambda: None),
    )
    session_store.clear_session_revit_contexts()
    try:
        client = TestClient(app_module.app)

        # 1. Genuine standalone Revit session persists target='revit' and survives restart.
        created = client.post("/api/sessions", json={
            "target": "revit",
            "model_digest": {"model_id": "giga-gate-01"},
            "spec_table": {"columns": ["SpecId"], "rows": [["SWBD-1"]]},
            "spec_mapper_state": {"mapped": 1},
        })
        assert created.status_code == 200, created.text
        sid = created.json()["session_id"]
        sess = session_store.get_session(sid)
        assert sess is not None and sess["target"] == "revit"
        assert sess["drawing_id"] == "revit:giga-gate-01"
        assert drawing_access.standalone_drawing_readable(sess["tenant_id"], sess["drawing_id"]) is False
        assert session_store._pg_session({**sess, "deleted_at": None})["target"] == "revit"
        assert session_store._pg_session({**sess, "target": None, "deleted_at": None})["target"] is None

        # Simulate container restart (in-memory _revit_contexts cleared).
        session_store.clear_session_revit_contexts()
        msg = client.post(f"/api/sessions/{sid}/messages", json={"text": "audit panels"})
        assert msg.status_code in (200, 202), msg.text

        gate_ok = client.post(
            "/internal/agent/gate",
            headers={"X-Dispatch-Secret": dispatch_token},
            json={"tenant_id": sess["tenant_id"], "session_id": sid, "turn_id": "t-revit", "action": "read_drawing"},
        )
        assert gate_ok.status_code != 404, gate_ok.text

        revit_cid = "conf-revit-plan"
        session_store.create_approval(
            revit_cid, sid, sess["tenant_id"], "t-revit", "propose_build_plan",
            {}, "write", "plan", "propose_build_plan", {}, 300,
        )
        approve_ok = client.post(f"/api/agent/approvals/{revit_cid}", json={"approved": True})
        assert approve_ok.status_code == 200, approve_ok.text

        build_stage_authority._require_drawing_access(SimpleNamespace(authority_session_id=sid))

        # 2. Spoofed non-Revit standalone session with drawing_id='revit:spoof' (target=None) fails closed at every gate.
        spoof = session_store.get_or_create_session(sess["tenant_id"], "revit:spoof")
        assert spoof["target"] is None
        assert session_store.is_revit_session_row(spoof) is False
        assert session_store.is_standalone_revit_exemption(spoof) is False

        assert client.post(f"/api/sessions/{spoof['session_id']}/messages", json={"text": "spoof"}).status_code == 404
        with pytest.raises(turn_runner.TurnRejected) as exc_info:
            turn_runner.start_turn(sess["tenant_id"], spoof["session_id"], text="spoof")
        assert exc_info.value.status_code == 404

        gate_spoof = client.post(
            "/internal/agent/gate",
            headers={"X-Dispatch-Secret": dispatch_token},
            json={"tenant_id": sess["tenant_id"], "session_id": spoof["session_id"], "turn_id": "t-spoof", "action": "read_drawing"},
        )
        assert gate_spoof.status_code == 404

        spoof_cid = "conf-spoof-plan"
        session_store.create_approval(
            spoof_cid, spoof["session_id"], sess["tenant_id"], "t-spoof", "propose_build_plan",
            {}, "write", "plan", "propose_build_plan", {}, 300,
        )
        assert client.post(f"/api/agent/approvals/{spoof_cid}", json={"approved": True}).status_code == 404
        with pytest.raises(build_stage_authority.BuildAuthorityDenied, match="drawing_unreadable"):
            build_stage_authority._require_drawing_access(SimpleNamespace(authority_session_id=spoof["session_id"]))

        # 3. Standalone Revit request targeting a non-revit: drawing_id is NOT exempted.
        bypass = client.post("/api/sessions", json={
            "target": "revit",
            "drawing_id": "other-drawing-123",
            "model_digest": {"model_id": "giga-bypass"},
        })
        assert bypass.status_code == 404
        assert session_store.is_standalone_revit_exemption({"target": "revit", "drawing_id": "other-drawing-123"}) is False
    finally:
        session_store.clear_session_revit_contexts()


def test_template_project_drawing_inspect_version_lookup(monkeypatch):
    """T-10 follow-up: drawing_state(what=inspect) resolves frozen project/template
    drawing versions via project-drawing-inspect and GET /api/drawings/{uuid}/inspect,
    failing closed on invalid op, digest mismatch, or foreign tenant."""
    import uuid as _uuid
    from types import SimpleNamespace
    import deps
    import platform_link
    import project_execution_context as pec
    import solar_project_context
    from routers import drawings as drawings_router

    org_id = str(_uuid.uuid4())
    other_org = str(_uuid.uuid4())
    proj_id = str(_uuid.uuid4())
    dwg_id = str(_uuid.uuid4())
    ver_id = str(_uuid.uuid4())
    digest = "b" * 64
    dispatch_token = "unit-test-inspect-token"
    monkeypatch.setenv("LEAF_APP_DISPATCH_SECRET", dispatch_token)

    sample_intake = {
        "insunits": 4,
        "polylines": [{"handle": "10", "layer": "A-WALL", "pts": [[0, 0], [100, 0]]}],
        "texts": [{"handle": "20", "layer": "A-ANNO", "text": "BAY 1 (mm)", "pt": [10, 10]}],
    }
    frozen_binding = {
        "schema": pec.SCHEMA,
        "organization_id": org_id,
        "project_id": proj_id,
        "drawing_id": dwg_id,
        "input_version_id": ver_id,
        "intake_sha256": digest,
    }
    author = deps.TenantContext(org_id, org_id=org_id, tier="lite", subject="auth0|tpl-inspect")
    resolved_ctx = SimpleNamespace(
        intake=sample_intake,
        intake_sha256=digest,
        binding=SimpleNamespace(
            drawing_id=_uuid.UUID(dwg_id),
            input_version_id=_uuid.UUID(ver_id),
            head_version_id=_uuid.UUID(ver_id),
            is_head=True,
            version=SimpleNamespace(seq=1),
        ),
    )

    monkeypatch.setattr(pec, "_resolve_turn_binding",
                        lambda sid, tid, ten, **kw: (frozen_binding, author) if ten == org_id else (None, None))
    monkeypatch.setattr(solar_project_context, "resolve_context",
                        lambda caller, pid, vid, *, drawing_id=None, write=False: resolved_ctx
                        if str(caller) == org_id and str(pid) == proj_id and str(vid) == ver_id
                        else (_ for _ in ()).throw(ValueError("forbidden")))

    client = TestClient(app_module.app)

    # 1. Bound turn inspect returns template drawing layers and texts at pinned version.
    r_ok = client.post(
        "/internal/integrations/project-drawing-inspect",
        headers={"X-Dispatch-Secret": dispatch_token},
        json={"tenant_id": org_id, "session_id": "s-1", "turn_id": "t-1", "op": "texts", "q": "BAY"},
    )
    assert r_ok.status_code == 200, r_ok.text
    body = r_ok.json()
    assert body["drawing_id"] == dwg_id
    assert body["version"] == 1
    assert body["version_id"] == ver_id
    assert body["items"][0]["text"] == "BAY 1 (mm)"

    # 2. Invalid op fails closed with 400.
    r_bad_op = client.post(
        "/internal/integrations/project-drawing-inspect",
        headers={"X-Dispatch-Secret": dispatch_token},
        json={"tenant_id": org_id, "session_id": "s-1", "turn_id": "t-1", "op": "bogus"},
    )
    assert r_bad_op.status_code == 400

    # 3. Digest drift fails closed with 409.
    tampered = SimpleNamespace(**{**resolved_ctx.__dict__, "intake_sha256": "c" * 64})
    monkeypatch.setattr(solar_project_context, "resolve_context", lambda *a, **kw: tampered)
    r_drift = client.post(
        "/internal/integrations/project-drawing-inspect",
        headers={"X-Dispatch-Secret": dispatch_token},
        json={"tenant_id": org_id, "session_id": "s-1", "turn_id": "t-1", "op": "layers"},
    )
    assert r_drift.status_code == 409

    # 4. Direct GET /api/drawings/{uuid}/inspect resolves template/project drawing UUID and fails closed for foreign org.
    monkeypatch.setattr(solar_project_context, "resolve_context",
                        lambda caller, pid, vid, *, drawing_id=None, write=False: resolved_ctx
                        if str(caller) == org_id and str(pid) == proj_id and str(vid) == ver_id
                        else (_ for _ in ()).throw(ValueError("forbidden")))
    monkeypatch.setattr(drawings_router.write_loop, "intake_view",
                        lambda *a, **kw: (_ for _ in ()).throw(KeyError("missing")))
    monkeypatch.setattr(platform_link, "resolve_caller_binding",
                        lambda t: SimpleNamespace(platform_tenant_id=_uuid.UUID(str(t))))

    class _FakeCur:
        def __init__(self): self.row = None
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def execute(self, sql, params):
            if str(params[0]) == org_id and str(params[1]) == dwg_id:
                self.row = {"project_id": _uuid.UUID(proj_id), "version_id": _uuid.UUID(ver_id)}
            else:
                self.row = None
        def fetchone(self): return self.row

    class _FakeDb:
        def run_transaction(self, fn, **kw):
            return fn(type("C", (), {"cursor": lambda self: _FakeCur()})())

    monkeypatch.setattr(platform_link, "platform_db", lambda: _FakeDb())
    app_module.app.dependency_overrides[deps.require_active_tenant] = lambda: author
    try:
        r_direct = client.get(f"/api/drawings/{dwg_id}/inspect?op=layers")
        assert r_direct.status_code == 200, r_direct.text
        assert r_direct.json()["drawing_id"] == dwg_id
        assert r_direct.json()["version_id"] == ver_id
        assert any(row["name"] == "A-ANNO" for row in r_direct.json()["items"])

        foreign = deps.TenantContext(other_org, org_id=other_org, tier="lite", subject="auth0|other")
        app_module.app.dependency_overrides[deps.require_active_tenant] = lambda: foreign
        r_foreign = client.get(f"/api/drawings/{dwg_id}/inspect?op=layers")
        assert r_foreign.status_code == 404
    finally:
        app_module.app.dependency_overrides.pop(deps.require_active_tenant, None)

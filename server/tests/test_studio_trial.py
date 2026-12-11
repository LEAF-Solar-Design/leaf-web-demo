"""New Studio guest trial (P4-S3a): money path and tenancy wall.

Every ledger-touching test runs twice: against an in-memory ledger that keeps
studio_credits' reserve/settle/sweep rules, and against the real
PostgresTrialLedger on a migrated private schema (skips without DATABASE_URL;
CI runs it for real). The harness, provisioning and Turnstile are injected
through ``studio_trial.set_services`` so no test reaches Cloudflare, Anthropic
or the platform project store.

Run: python -P -m pytest -o pythonpath="server;platform" server/tests/test_studio_trial.py -q
"""
from __future__ import annotations

import importlib.util
import logging
import os
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import ROUND_CEILING, Decimal
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest
from fastapi.testclient import TestClient

import app as app_module
import guest_uploads
import session_store
import studio_trial
import turn_runner

ORG_ID = "4f1c2d3e-0000-4000-8000-00000000a11e"
TRIAL_KEY = "sk-ant-trial-test-0123456789abcdefghijklmnop"
GOOD_TOKEN = "turnstile-ok"
MICRO = Decimal("0.000001")
EXHAUSTED = "Your free building is used up. Create an account to keep this project."


def _day() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _micro(value: Decimal) -> int:
    return int(value.scaleb(6))


# --------------------------------------------------------------------------- #
# In-memory ledger with studio_credits' rules
# --------------------------------------------------------------------------- #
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


# --------------------------------------------------------------------------- #
# Backends: one inspection surface over either ledger
# --------------------------------------------------------------------------- #
class MemoryBackend:
    name = "memory"

    def __init__(self):
        self.ledger = MemoryLedger()

    def guest_count(self):
        return len(self.ledger.guests)

    def start_count(self, ip):
        return self.ledger.counters.get(("start", f"{_day()}:{studio_trial.ip_hash(ip)}"), 0)

    def cap_micro(self, name):
        return self.ledger.counters.get(("usd", f"{_day()}:{name}"), 0)

    def account(self, guest_id):
        acct = self.ledger.accounts[guest_id]
        return acct["granted"], acct["settled"]

    def open_holds(self, guest_id):
        return sum(1 for h in self.ledger.holds.values()
                   if h.guest_id == guest_id and h.settled_usd is None)

    def acceptances(self):
        return list(self.ledger.acceptances)


class PostgresBackend:
    name = "postgres"

    def __init__(self, schema):
        self.schema = schema
        self.ledger = studio_trial.PostgresTrialLedger(connect=schema.connect)

    def _one(self, sql, params=()):
        with self.schema.connect() as conn:
            return conn.execute(sql, params).fetchone()

    def guest_count(self):
        return self._one("SELECT count(*) AS n FROM studio_guests")["n"]

    def start_count(self, ip):
        row = self._one(
            "SELECT value FROM studio_credit_counters WHERE namespace = %s AND counter_key = %s",
            (studio_trial.START_NAMESPACE, f"{_day()}:{studio_trial.ip_hash(ip)}"))
        return 0 if row is None else row["value"]

    def cap_micro(self, name):
        row = self._one(
            "SELECT value FROM studio_credit_counters WHERE namespace = %s "
            "AND counter_key LIKE %s",
            ("studio_daily_usd_micro", f"%:{name}"))
        return 0 if row is None else row["value"]

    def account(self, guest_id):
        row = self._one(
            "SELECT granted_usd, settled_usd FROM studio_credit_accounts "
            "WHERE principal_kind = 'guest' AND principal_id = %s", (guest_id,))
        return row["granted_usd"], row["settled_usd"]

    def open_holds(self, guest_id):
        return self._one(
            "SELECT count(*) AS n FROM studio_credit_holds WHERE principal_kind = 'guest' "
            "AND principal_id = %s AND settled_at IS NULL", (guest_id,))["n"]

    def acceptances(self):
        with self.schema.connect() as conn:
            return [dict(row) for row in conn.execute(
                "SELECT principal_kind, principal_id, context, auto_renew_accepted, ip_hash, "
                "terms_version, privacy_version FROM studio_terms_acceptances "
                "ORDER BY accepted_at").fetchall()]


def _load_sibling(name: str):
    """Load a helper beside this file by path, so every pytest import mode finds it."""
    path = Path(__file__).resolve().with_name(name + ".py")
    spec = importlib.util.spec_from_file_location("_studio_trial_" + name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_GRANT_SQL = _load_sibling("migration_fixture_sql")


def _server_conftest(config):
    """The already-registered server/tests/conftest.py plugin (no re-import, no
    reliance on a bare ``conftest`` name that platform/tests also uses)."""
    target = Path(__file__).resolve().with_name("conftest.py")
    for plugin in config.pluginmanager.get_plugins():
        location = getattr(plugin, "__file__", None)
        if location and Path(location).resolve() == target:
            return plugin
    raise AssertionError(f"server test conftest not registered: {target}")


@pytest.fixture(scope="module")
def trial_pg_schema(request):
    """One migrated private schema per module; ``backend`` truncates per test.

    Same isolated_pg_schema helper as the canonical ``pg_isolated_schema``, but
    migrations 0079/0080 hard-code ``public.integration_turn_grants`` and a
    shared role, so the bare fixture creates that table in ``public`` and every
    later schema in the same database fails with DuplicateTable. The test-only
    translator relocates those objects into the private schema under a unique
    role, which is dropped after the schema.
    """
    base_url = os.environ.get("DATABASE_URL", "").strip()
    if not base_url:
        pytest.skip("PostgreSQL test requires DATABASE_URL")
    isolated_pg_schema = _server_conftest(request.config).isolated_pg_schema
    role = None
    try:
        with isolated_pg_schema(base_url, prefix="demo_test_",
                                translate_sql=_GRANT_SQL.translate_migration_sql) as state:
            role = _GRANT_SQL.fixture_grant_role(state.schema)
            yield state
    finally:
        if role is not None:
            import psycopg
            with psycopg.connect(base_url, autocommit=True) as conn:
                conn.execute(f'DROP ROLE IF EXISTS "{role}"')


@pytest.fixture(params=["memory", "postgres"])
def backend(request):
    if request.param == "memory":
        return MemoryBackend()
    schema = request.getfixturevalue("trial_pg_schema")
    schema.truncate()
    return PostgresBackend(schema)


@pytest.fixture
def memory_backend():
    return MemoryBackend()


# --------------------------------------------------------------------------- #
# Fake harness / provisioning / Turnstile
# --------------------------------------------------------------------------- #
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

    def terminal(self, index=-1):
        return self.turns[index]["on_terminal"]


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
def trial(env, backend):
    fakes = _install(backend)
    yield backend, fakes, TestClient(app_module.app)
    studio_trial.set_services(None)


@pytest.fixture
def mtrial(env, memory_backend):
    fakes = _install(memory_backend)
    yield memory_backend, fakes, TestClient(app_module.app)
    studio_trial.set_services(None)


_ACCEPT = {"terms_accepted": True}


def _start(client, ip="198.51.100.7", token=GOOD_TOKEN, cookie=None, terms=_ACCEPT):
    headers = {"x-forwarded-for": ip}
    if cookie:
        headers["cookie"] = f"leaf_trial={cookie}"
    return client.post("/api/trial/start", json={"turnstile_token": token, **terms},
                       headers=headers)


def _cookie_of(response) -> str:
    header = response.headers["set-cookie"]
    return header.split(";", 1)[0].split("=", 1)[1]


def _h(cookie, ip="198.51.100.7"):
    return {"cookie": f"leaf_trial={cookie}", "x-forwarded-for": ip}


def _guest(client, ip="198.51.100.7"):
    response = _start(client, ip=ip)
    assert response.status_code == 201, response.text
    return response.json(), _cookie_of(response)


def _turn(client, cookie, ip="198.51.100.7", **body):
    return client.post("/api/trial/turns", json={"text": "make a tool", **body},
                       headers=_h(cookie, ip))


# --------------------------------------------------------------------------- #
# POST /api/trial/start
# --------------------------------------------------------------------------- #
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


def test_start_creates_guest_credit_workspace_and_cookie(trial):
    backend, fakes, client = trial
    response = _start(client)
    assert response.status_code == 201, response.text
    cookie_header = response.headers["set-cookie"]
    for part in ("leaf_trial=", "HttpOnly", "SameSite=Lax", "Path=/", "Max-Age=604800", "Secure"):
        assert part in cookie_header
    body = response.json()
    guest_id = body["guest_id"]
    assert studio_trial.GUEST_ID_RE.fullmatch(guest_id)
    assert fakes.provisioned == [guest_id]
    assert body["credit"] == {"granted_usd": "0.250000", "settled_usd": "0.000000",
                              "remaining_usd": "0.250000", "open_hold_usd": "0.000000",
                              "exhausted": False}
    assert body["project"]["drawing_id"] == "rooftop_demo"
    assert backend.account(guest_id) == (Decimal("0.25"), Decimal("0"))
    assert backend.start_count("198.51.100.7") == 1
    me = client.get("/api/trial/me", headers=_h(_cookie_of(response))).json()
    assert me["session_id"] == body["session_id"] and me["project"] == body["project"]


@pytest.mark.parametrize("terms", [
    {}, {"terms_accepted": None}, {"terms_accepted": False},
    {"terms_accepted": True, "terms_version": "2025-01-old"},
    {"terms_accepted": True, "privacy_version": "2025-01-old"},
])
def test_start_without_current_terms_acceptance_is_409_and_creates_nothing(trial, terms):
    backend, fakes, client = trial
    response = _start(client, terms=terms)
    assert response.status_code == 409, response.text
    assert response.json()["code"] == "terms_required"
    assert "set-cookie" not in response.headers
    assert fakes.turnstile_calls == []  # refused before Turnstile
    assert backend.start_count("198.51.100.7") == 0  # and before a start slot
    assert backend.guest_count() == 0 and backend.acceptances() == []
    assert fakes.provisioned == []


def test_start_records_the_trial_start_acceptance_with_the_guest(trial):
    backend, fakes, client = trial
    response = _start(client, terms={"terms_accepted": True, "terms_version": "2026-12-launch",
                                     "privacy_version": "2026-12-launch"})
    assert response.status_code == 201, response.text
    guest_id = response.json()["guest_id"]
    assert backend.guest_count() == 1
    assert backend.acceptances() == [{
        "principal_kind": "guest", "principal_id": guest_id, "context": "trial_start",
        "auto_renew_accepted": False, "ip_hash": studio_trial.ip_hash("198.51.100.7"),
        "terms_version": "2026-12-launch", "privacy_version": "2026-12-launch"}]


def test_start_refuses_unknown_and_non_boolean_terms_fields(mtrial):
    backend, fakes, client = mtrial
    for terms in ({"terms_accepted": True, "marketing_opt_in": True},
                  {"terms_accepted": "true"}):
        assert _start(client, terms=terms).status_code == 422
    assert backend.guest_count() == 0 and fakes.turnstile_calls == []


def test_start_with_valid_cookie_is_idempotent(trial):
    backend, fakes, client = trial
    body, cookie = _guest(client)
    again = _start(client, cookie=cookie, terms={})  # an existing guest already accepted
    assert again.status_code == 200
    assert again.json()["guest_id"] == body["guest_id"]
    assert again.json()["project"] == body["project"]
    assert "set-cookie" not in again.headers
    assert len(fakes.provisioned) == 1
    assert backend.start_count("198.51.100.7") == 1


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


def test_forged_leftmost_forwarded_for_shares_the_trusted_hop_cap(trial):
    backend, fakes, client = trial
    hop = "203.0.113.50"  # the ALB-appended (rightmost) entry
    for forged in ("1.1.1.1", "2.2.2.2", "3.3.3.3"):
        assert _start(client, ip=f"{forged}, {hop}").status_code == 201
    fourth = _start(client, ip=f"4.4.4.4, {hop}")
    assert fourth.status_code == 429
    assert "set-cookie" not in fourth.headers
    assert backend.start_count(hop) == 3
    assert [call[1] for call in fakes.turnstile_calls] == [hop] * 4
    guests = getattr(backend.ledger, "guests", None)
    if guests is not None:  # memory ledger: all three guests share one ip_hash
        assert {g["ip_hash"] for g in guests.values()} == {studio_trial.ip_hash(hop)}


def test_failed_provisioning_refunds_the_start_slot(trial):
    backend, fakes, client = trial
    fakes.provision_error = RuntimeError("project store down")
    response = _start(client)
    assert response.status_code == 503
    assert "set-cookie" not in response.headers
    assert backend.start_count("198.51.100.7") == 0


@pytest.mark.parametrize("change", ["no_key", "no_org", "opus_model", "unknown_model"])
def test_misconfigured_trial_fails_closed(mtrial, monkeypatch, change):
    backend, fakes, client = mtrial
    if change == "no_key":
        monkeypatch.delenv("LEAF_TRIAL_ANTHROPIC_API_KEY")
    elif change == "no_org":
        monkeypatch.delenv("LEAF_TRIAL_ORG_ID")
    elif change == "opus_model":
        monkeypatch.setenv("LEAF_TRIAL_MODEL", "claude-opus-4-8")
    else:
        monkeypatch.setenv("LEAF_TRIAL_MODEL", "claude-haiku-9-unknown")
    response = _start(client)
    assert response.status_code == 503
    assert response.json()["code"] == "trial_unavailable"
    assert backend.guest_count() == 0 and backend.start_count("198.51.100.7") == 0


# --------------------------------------------------------------------------- #
# Cookie security
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("kind", ["tampered", "expired", "guest_upload_token", "missing"])
def test_bad_cookies_are_401_on_me_and_turns(mtrial, kind):
    backend, fakes, client = mtrial
    body, cookie = _guest(client)
    guest_id = body["guest_id"]
    if kind == "tampered":
        token = cookie[:-4] + ("0000" if not cookie.endswith("0000") else "1111")
    elif kind == "expired":
        token = studio_trial.sign_cookie(guest_id, int(time.time()) - 1)
    elif kind == "guest_upload_token":
        token = guest_uploads.mint_guest_session(guest_id, int(time.time()) + 600)
    else:
        token = ""
    headers = {"x-forwarded-for": "198.51.100.7"}
    if token:
        headers["cookie"] = f"leaf_trial={token}"
    assert client.get("/api/trial/me", headers=headers).status_code == 401
    turn = client.post("/api/trial/turns", json={"text": "hi"}, headers=headers)
    assert turn.status_code == 401
    assert fakes.turns == []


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


# --------------------------------------------------------------------------- #
# Tenancy wall
# --------------------------------------------------------------------------- #
def test_guest_reaches_only_its_own_workspace(trial, monkeypatch):
    backend, fakes, client = trial
    body_a, cookie_a = _guest(client, ip="198.51.100.1")
    body_b, cookie_b = _guest(client, ip="198.51.100.2")
    read: List[str] = []

    def get_session(session_id):
        ws = fakes.workspaces.get(session_id)
        return None if ws is None else {"session_id": session_id, "tenant_id": ORG_ID,
                                        "project_id": ws.project_id}

    def recent_events(session_id, limit):
        read.append(session_id)
        return [{"session_id": session_id}]

    monkeypatch.setattr(session_store, "get_session", get_session)
    monkeypatch.setattr(session_store, "recent_events", recent_events)
    transcript = client.get(f"/api/trial/transcript?session_id={body_b['session_id']}",
                            headers=_h(cookie_a, "198.51.100.1"))
    assert transcript.status_code == 200
    assert read == [body_a["session_id"]]
    assert client.get("/api/trial/me", headers=_h(cookie_b, "198.51.100.2")).json()[
        "session_id"] == body_b["session_id"]
    versions = client.get(f"/api/trial/versions?project_id={body_b['project']['project_id']}",
                          headers=_h(cookie_a, "198.51.100.1")).json()
    assert versions["seen_project"] == body_a["project"]["project_id"]
    assert _turn(client, cookie_a, "198.51.100.1").status_code == 202
    assert fakes.turns[-1]["session_id"] == body_a["session_id"]
    assert fakes.turns[-1]["tenant_id"] == ORG_ID


@pytest.mark.parametrize("extra", [
    {"project_id": str(uuid.uuid4())}, {"session_id": "sess-other"},
    {"model": "claude-opus-4-8"}, {"budget_usd": 50},
    {"credential_grant": {"kind": "api_key", "api_key": "sk-ant-attacker-000000000000"}},
    {"images": [{"media_type": "image/png", "data": "AAAA"}]},
])
def test_turns_refuse_client_bound_fields(mtrial, extra):
    backend, fakes, client = mtrial
    body, cookie = _guest(client)
    response = _turn(client, cookie, **extra)
    assert response.status_code == 422
    assert fakes.turns == []
    assert backend.open_holds(body["guest_id"]) == 0


def test_raw_routes_refuse_the_trial_cookie(mtrial):
    backend, fakes, client = mtrial
    body, cookie = _guest(client)
    headers = _h(cookie)
    for method, path, payload in (
        ("GET", "/api/projects", None),
        ("POST", "/api/sessions", {"drawing_id": "rooftop_demo"}),
        ("GET", f"/api/sessions/{body['session_id']}/transcript", None),
        ("GET", "/api/drawings/rooftop_demo/upload-status", None),
    ):
        response = client.request(method, path, json=payload, headers=headers)
        assert response.status_code in (401, 403), (path, response.status_code)


# --------------------------------------------------------------------------- #
# Metered turn lifecycle
# --------------------------------------------------------------------------- #
def test_turn_gets_server_key_sonnet_and_hold_budget(trial, caplog):
    backend, fakes, client = trial
    caplog.set_level(logging.DEBUG)
    body, cookie = _guest(client)
    response = _turn(client, cookie, request_id="req-1")
    assert response.status_code == 202, response.text
    sent = fakes.turns[0]
    assert sent["credential_grant"] == {"kind": "api_key", "api_key": TRIAL_KEY,
                                        "model": "claude-sonnet-5-5"}
    assert sent["model"] == "claude-sonnet-5-5"
    assert isinstance(sent["budget_usd"], Decimal) and sent["budget_usd"] == Decimal("0.25")
    assert sent["plan_mode"] is False
    assert sent["entitlement_tier"] == studio_trial.GUEST_TIER_NO_AUTHORING
    assert response.json() == {"turn_id": "turn-1", "session_id": body["session_id"],
                               "hold_usd": "0.250000"}
    assert TRIAL_KEY not in response.text and TRIAL_KEY not in caplog.text
    assert backend.open_holds(body["guest_id"]) == 1


def test_terminal_usage_settles_the_measured_cost(trial):
    backend, fakes, client = trial
    body, cookie = _guest(client)
    assert _turn(client, cookie).status_code == 202
    assert backend.cap_micro("trial_day") == 250000
    fakes.terminal()("turn-1", {"total_cost_usd": 0.08}, "end_turn")
    assert backend.account(body["guest_id"]) == (Decimal("0.25"), Decimal("0.08"))
    assert backend.cap_micro("trial_day") == 80000
    assert backend.cap_micro(f"trial_ip:{studio_trial.ip_hash('198.51.100.7')}") == 80000
    credit = client.get("/api/trial/me", headers=_h(cookie)).json()["credit"]
    assert credit["remaining_usd"] == "0.170000" and credit["settled_usd"] == "0.080000"
    assert backend.open_holds(body["guest_id"]) == 0


def test_missing_usage_settles_the_full_hold_and_alarms(trial, caplog):
    backend, fakes, client = trial
    body, cookie = _guest(client)
    assert _turn(client, cookie).status_code == 202
    fakes.terminal()("turn-1", {"cost_tokens": 12, "usd_est": 0.0}, "error")
    assert backend.account(body["guest_id"])[1] == Decimal("0.25")
    assert "trial_turn_missing_usage" in caplog.text
    me = client.get("/api/trial/me", headers=_h(cookie)).json()
    assert me["credit"]["exhausted"] is True


@pytest.mark.parametrize("error", ["busy", "pre_harness"])
def test_pre_harness_failure_releases_the_hold_at_zero(trial, error):
    backend, fakes, client = trial
    body, cookie = _guest(client)
    fakes.turn_error = (turn_runner.TurnBusy("busy") if error == "busy"
                        else turn_runner.TurnRejected(502, "broker_unreachable", "no harness",
                                                      pre_harness=True))
    response = _turn(client, cookie)
    assert response.status_code == (409 if error == "busy" else 502)
    assert backend.account(body["guest_id"]) == (Decimal("0.25"), Decimal("0"))
    assert backend.open_holds(body["guest_id"]) == 0
    assert backend.cap_micro("trial_day") == 0
    fakes.turn_error = None
    assert _turn(client, cookie).status_code == 202


@pytest.mark.parametrize("status, error_code, expected_status", [
    (401, "grant_required", 503),
    (429, "llm_quota_exhausted", 429),
])
def test_pre_model_rejection_releases_the_hold_at_zero(trial, caplog, status, error_code, expected_status):
    backend, fakes, client = trial
    body, cookie = _guest(client)
    guest_id = body["guest_id"]
    fakes.turn_error = turn_runner.TurnRejected(
        status, error_code, "harness rejection", approval_unredeemed=True,
    )
    response = _turn(client, cookie)
    assert response.status_code == expected_status
    assert response.json() == {
        "code": "trial_turn_rejected",
        "message": "the turn could not start; your credit was not charged",
        "retryable": True,
    }
    if status == 401:
        assert '"event": "trial_turn_rejected_pre_model"' in caplog.text
    assert "trial_turn_dispatch_unknown" not in caplog.text
    assert backend.account(guest_id) == (Decimal("0.25"), Decimal("0"))
    assert backend.open_holds(guest_id) == 0
    assert backend.cap_micro("trial_day") == 0
    assert backend.cap_micro(f"trial_ip:{studio_trial.ip_hash('198.51.100.7')}") == 0
    fakes.turn_error = None
    assert _turn(client, cookie).status_code == 202


def test_ambiguous_dispatch_rejection_charges_the_full_hold(trial, caplog):
    backend, fakes, client = trial
    body, cookie = _guest(client)
    guest_id = body["guest_id"]
    fakes.turn_error = turn_runner.TurnRejected(
        502, "broker_unreachable", "read timeout", pre_harness=False, approval_unredeemed=False,
    )
    response = _turn(client, cookie)
    assert response.status_code == 502
    assert response.json()["code"] == "trial_turn_failed"
    assert backend.account(guest_id) == (Decimal("0.25"), Decimal("0.25"))
    assert backend.open_holds(guest_id) == 0
    assert backend.cap_micro("trial_day") == 250000
    assert '"event": "trial_turn_dispatch_unknown"' in caplog.text


def test_second_turn_while_a_hold_is_open_is_409(trial):
    backend, fakes, client = trial
    body, cookie = _guest(client)
    assert _turn(client, cookie, request_id="same").status_code == 202
    second = _turn(client, cookie, request_id="same")
    assert second.status_code == 409
    assert second.json()["code"] == "turn_in_progress"
    assert len(fakes.turns) == 1
    assert backend.open_holds(body["guest_id"]) == 1


def test_remaining_below_minimum_is_402_with_the_exact_sentence(trial):
    backend, fakes, client = trial
    body, cookie = _guest(client)
    assert _turn(client, cookie).status_code == 202
    fakes.terminal()("turn-1", {"total_cost_usd": "0.21"}, "end_turn")
    response = _turn(client, cookie)
    assert response.status_code == 402
    payload = response.json()
    assert payload["code"] == "trial_exhausted"
    assert payload["message"] == EXHAUSTED
    assert payload["credit"]["remaining_usd"] == "0.040000"
    assert payload["credit"]["exhausted"] is True
    assert len(fakes.turns) == 1


@pytest.mark.parametrize("cap", ["trial_ip", "trial_day"])
def test_daily_caps_refuse_with_429(trial, monkeypatch, cap):
    backend, fakes, client = trial
    if cap == "trial_ip":
        # Default $0.50/IP/day: two $0.25 holds fit, the third guest's does not.
        ips = ["192.0.2.50"] * 3
    else:
        monkeypatch.setenv("LEAF_TRIAL_GLOBAL_DAILY_USD", "0.40")
        ips = ["192.0.2.60", "192.0.2.61"]
    guests = [_guest(client, ip=ip) for ip in ips]
    statuses = [_turn(client, cookie, ip).status_code for (_, cookie), ip in zip(guests, ips)]
    assert statuses == [202] * (len(ips) - 1) + [429]
    refused = _turn(client, guests[-1][1], ips[-1])
    assert refused.json()["code"] == "trial_cap_reached"
    assert backend.open_holds(guests[-1][0]["guest_id"]) == 0


def test_sweep_settles_an_abandoned_hold_at_the_full_hold(trial):
    backend, fakes, client = trial
    body, cookie = _guest(client)
    assert _turn(client, cookie).status_code == 202
    time.sleep(0.01)
    assert studio_trial.sweep_stale_holds(older_than_s=0) == 1
    assert backend.account(body["guest_id"])[1] == Decimal("0.25")
    assert backend.open_holds(body["guest_id"]) == 0
    fakes.terminal()("turn-1", {"total_cost_usd": 0.01}, "end_turn")  # late: replay, no change
    assert backend.account(body["guest_id"])[1] == Decimal("0.25")


def test_sweeper_is_on_by_default_every_120s_and_off_only_at_explicit_zero(env, monkeypatch):
    assert studio_trial.sweep_interval_s() == 120

    class OneTickStop:
        def __init__(self):
            self.waits = []

        def wait(self, timeout=None):
            self.waits.append(timeout)
            return len(self.waits) > 1  # one sweep tick, then stop

    swept = []
    monkeypatch.setattr(studio_trial, "sweep_stale_holds", lambda s=600: swept.append(s) or 0)
    stop = OneTickStop()
    thread = studio_trial.start_sweeper(stop)
    assert thread is not None
    thread.join(timeout=5)
    assert not thread.is_alive()
    assert stop.waits == [120, 120]
    assert swept == [studio_trial.STALE_HOLD_S]

    app_module.stop_trial_sweeper()
    app_module.start_trial_sweeper()
    try:
        assert app_module._trial_sweeper_stop is not None
    finally:
        app_module.stop_trial_sweeper()
    assert app_module._trial_sweeper_stop is None

    monkeypatch.setenv("LEAF_TRIAL_SWEEP_INTERVAL_S", "0")
    assert studio_trial.start_sweeper(OneTickStop()) is None
    monkeypatch.setenv("LEAF_TRIAL_SWEEP_INTERVAL_S", "nonsense")
    assert studio_trial.sweep_interval_s() == 120


def test_usage_parser_accepts_only_finite_non_negative_amounts():
    assert studio_trial.parse_usage_usd(0.08) == Decimal("0.08")
    assert studio_trial.parse_usage_usd("0.08") == Decimal("0.08")
    assert studio_trial.parse_usage_usd(Decimal("0")) == Decimal("0")
    for bad in (None, True, float("nan"), float("inf"), -0.01, "abc", "-1", [], {}):
        assert studio_trial.parse_usage_usd(bad) is None


# --------------------------------------------------------------------------- #
# D15: the guest trial runs on Haiku, turn and authoring alike
# --------------------------------------------------------------------------- #
def test_haiku_trial_model_is_accepted_and_reaches_the_turn(mtrial, monkeypatch):
    assert studio_trial.TRIAL_MODELS <= turn_runner.ALLOWED_MODELS
    backend, fakes, client = mtrial
    monkeypatch.setenv("LEAF_TRIAL_MODEL", "claude-haiku-5-5")
    assert studio_trial.load_config().model == "claude-haiku-5-5"
    body, cookie = _guest(client)
    response = _turn(client, cookie)
    assert response.status_code == 202, response.text
    sent = fakes.turns[0]
    assert sent["model"] == "claude-haiku-5-5"
    # The hold still caps the turn: the budget meter stays authoritative.
    assert sent["budget_usd"] == Decimal("0.25")


def test_trial_turn_author_stage_request_carries_the_trial_model(mtrial, monkeypatch):
    from types import SimpleNamespace

    import requests

    import customization_service
    from routers import author as author_router

    backend, fakes, client = mtrial
    monkeypatch.setenv("LEAF_TRIAL_MODEL", "claude-haiku-5-5")
    body, cookie = _guest(client)
    assert _turn(client, cookie).status_code == 202
    sent = fakes.turns[0]
    session_id, turn_id = sent["session_id"], "turn-1"
    # The app resolves the author sub-call's grant from the active turn, server side.
    turn_runner._register_turn_grant(ORG_ID, session_id, turn_id, sent["credential_grant"])
    try:
        grant = author_router._server_credential_grant(ORG_ID, session_id, turn_id)
    finally:
        turn_runner._drop_turn_grant(ORG_ID, session_id, turn_id)
    assert grant is not None and grant["model"] == "claude-haiku-5-5"

    captured: Dict[str, Any] = {}

    class _Sent(Exception):
        pass

    def fake_post(url, **kwargs):
        captured["url"] = url
        captured["json"] = kwargs["json"]
        raise _Sent()

    monkeypatch.setattr(requests, "post", fake_post)
    monkeypatch.setattr(customization_service, "_harness_config",
                        lambda: ("http://harness.test", "harness-secret"))
    monkeypatch.setattr(customization_service.deps, "active_stage_author_subject",
                        lambda *args: body["guest_id"])
    change = SimpleNamespace(
        tenant_id=ORG_ID, authority_session_id=session_id, authority_turn_id=turn_id,
        author_subject=body["guest_id"], tool_target=None, change_kind="edit",
        request_description="make a tool", plan_json=None, target_tool_name=None,
        change_set_id="cs-trial-1", stage_attempt=1, base_commit="0" * 40,
        desired_platform_release="release-1", workspace_contract_digest="digest-1",
        idempotency_key="idem-1")
    with pytest.raises(Exception):
        customization_service.CustomizationService._harness_stage(
            None, ORG_ID, "make a tool", change,
            budget_usd=Decimal("0.25"), credential_grant=grant)
    assert captured["url"] == "http://harness.test/author/stage"
    assert captured["json"]["model"] == "claude-haiku-5-5"
    assert captured["json"]["credential_grant"]["model"] == "claude-haiku-5-5"
    # A grant that pins no allowlisted model leaves non-trial authoring unchanged.
    assert customization_service.author_model_from_grant(
        {"kind": "api_key", "api_key": TRIAL_KEY}) is None
    assert customization_service.author_model_from_grant(
        {"kind": "api_key", "api_key": TRIAL_KEY, "model": "claude-unknown-1"}) is None


# --------------------------------------------------------------------------- #
# F13 (money path): a guest turn whose tools all fail or are refused settles the
# measured model tokens through the REAL turn_runner relay, never the full hold.
# --------------------------------------------------------------------------- #
_TURN_BUDGET_HELPERS: List[Any] = []


def _turn_budget_helpers():
    """test_turn_budget's turn_runner seams, loaded by path (never re-collected)."""
    if not _TURN_BUDGET_HELPERS:
        _TURN_BUDGET_HELPERS.append(_load_sibling("test_turn_budget"))
    return _TURN_BUDGET_HELPERS[0]


def _failed_tool_stream(total_cost_usd, cost_tokens, terminal):
    stream: List[Dict[str, Any]] = []
    for tool in ("author_tool", "run_capability", "create_blank_drawing"):
        stream.append({"type": "tool_call", "data": {"tool": tool}})
        stream.append({"type": "tool_result", "data": {"tool": tool, "ok": False, "summary": "refused"}})
    stream.append({"type": "turn_usage", "data": {"total_cost_usd": total_cost_usd, "cost_tokens": cost_tokens}})
    if terminal == "error":
        stream.append({"type": "error", "data": {"error": {"error_code": "internal", "message": "failed"}}})
    else:
        stream.append({"type": "turn_complete", "data": {"stop_reason": "end_turn"}})
    return stream


def _real_relay(monkeypatch, backend, streams: List[List[Dict[str, Any]]]):
    """Route trial turns through the real turn_runner.start_turn; each harness
    POST answers the next scripted NDJSON stream."""
    helpers = _turn_budget_helpers()
    pending = list(streams)

    def post(url, *, data=None, **_kw):
        return helpers._NdjsonResponse(pending.pop(0))

    relay = helpers._patch_turn_env(monkeypatch, post, tenant=ORG_ID)
    fakes = Fakes()
    studio_trial.set_services(studio_trial.TrialServices(
        ledger=backend.ledger,
        provision_workspace=fakes.provision,
        verify_turnstile=fakes.verify_turnstile,
        start_turn=turn_runner.start_turn,
        read_versions=lambda cfg, b: {"active_tool_id": None, "built_tools": [],
                                      "seen_project": b.project_id},
        read_drawing=lambda cfg, b: {"intake": {"drawing": b.drawing_id}},
        turn_context=lambda cfg, b, tier: (cfg.org_id, None),
    ))
    return relay


def _dollar_trial_env(monkeypatch):
    monkeypatch.setenv("LEAF_TRIAL_CREDIT_USD", "1.00")
    monkeypatch.setenv("LEAF_TRIAL_IP_DAILY_USD", "2.00")
    monkeypatch.setenv("LEAF_TRIAL_MODEL", "claude-haiku-5-5")


@pytest.mark.parametrize("terminal", ["end_turn", "error"])
def test_failed_tool_guest_turn_settles_model_tokens_through_the_real_relay(trial, monkeypatch, terminal):
    backend, _fakes, client = trial
    _dollar_trial_env(monkeypatch)
    relay = _real_relay(monkeypatch, backend, [_failed_tool_stream(0.045, 26404, terminal)])
    body, cookie = _guest(client)
    guest_id = body["guest_id"]
    ip_cap = f"trial_ip:{studio_trial.ip_hash('198.51.100.7')}"
    response = _turn(client, cookie)
    assert response.status_code == 202, response.text
    assert response.json()["hold_usd"] == "1.000000"
    assert relay.released.wait(5.0), "relay never finalized the turn"
    granted, settled = backend.account(guest_id)
    assert (granted, settled) == (Decimal("1.00"), Decimal("0.045000"))
    assert granted - settled == Decimal("0.955000")
    assert backend.open_holds(guest_id) == 0
    assert backend.cap_micro("trial_day") == 45_000
    assert backend.cap_micro(ip_cap) == 45_000
    credit = client.get("/api/trial/me", headers=_h(cookie)).json()["credit"]
    assert credit["remaining_usd"] == "0.955000" and credit["exhausted"] is False


def test_four_failed_tool_guest_turns_charge_only_their_model_tokens(trial, monkeypatch):
    backend, _fakes, client = trial
    _dollar_trial_env(monkeypatch)
    costs = [0.04, 0.045, 0.035, 0.04]
    relay = _real_relay(monkeypatch, backend,
                        [_failed_tool_stream(cost, 20000, "end_turn") for cost in costs])
    body, cookie = _guest(client)
    guest_id = body["guest_id"]
    for _ in costs:
        response = _turn(client, cookie)
        assert response.status_code == 202, response.text
        assert relay.released.wait(5.0), "relay never finalized the turn"
        relay.released.clear()
        assert backend.open_holds(guest_id) == 0
    assert backend.account(guest_id) == (Decimal("1.00"), Decimal("0.160000"))
    assert backend.open_holds(guest_id) == 0
    assert backend.cap_micro("trial_day") == 160_000
    assert backend.cap_micro(f"trial_ip:{studio_trial.ip_hash('198.51.100.7')}") == 160_000
    credit = client.get("/api/trial/me", headers=_h(cookie)).json()["credit"]
    assert credit["remaining_usd"] == "0.840000" and credit["exhausted"] is False


def test_zero_measured_usage_settles_at_zero_and_releases_every_cap(trial):
    backend, fakes, client = trial
    body, cookie = _guest(client)
    assert _turn(client, cookie).status_code == 202
    assert backend.cap_micro("trial_day") == 250000
    fakes.terminal()("turn-1", {"total_cost_usd": 0}, "error")
    assert backend.account(body["guest_id"]) == (Decimal("0.25"), Decimal("0"))
    assert backend.open_holds(body["guest_id"]) == 0
    assert backend.cap_micro("trial_day") == 0
    assert backend.cap_micro(f"trial_ip:{studio_trial.ip_hash('198.51.100.7')}") == 0

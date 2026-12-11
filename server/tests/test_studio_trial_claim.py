"""New Studio trial claim on sign-up (P4-S4a): ``POST /api/trial/claim``. Tenancy.

The claim moves ONE guest's trial workspace (project, sample drawing, plugin
versions and the change sets they reference; never the conversation) from the
Trial Service Org into the verified caller's org, idempotently, and closes the
guest's open hold at the full hold.

Ledger-touching tests run twice: against an in-memory world that mirrors the
claim rules, and against the real PostgresTrialLedger on a migrated private
schema (skips without DATABASE_URL; CI runs it for real). The Auth0 verifier
is replaced at ``leaf_platform.deps._verified_identity`` so the real
``get_write_actor`` policy (roles, header handling) still runs.

Run: python -P -m pytest -o pythonpath="server;platform" server/tests/test_studio_trial_claim.py -q
"""
from __future__ import annotations

import importlib.util
import sys
import threading
import time
import uuid
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import pytest
from fastapi import HTTPException, Request
from fastapi.testclient import TestClient

import app as app_module
import deps
import guest_uploads
import platform_link
import studio_trial

ORG_ID = "4f1c2d3e-0000-4000-8000-00000000a11e"  # Trial Service Org
ORG_A = "0a0a0a0a-0000-4000-8000-00000000000a"
ORG_B = "0b0b0b0b-0000-4000-8000-00000000000b"
DRAWING = "rooftop_demo"
ALREADY = "This trial project has already been claimed by another account."


def _load_sibling(name: str):
    path = Path(__file__).resolve().with_name(name + ".py")
    spec = importlib.util.spec_from_file_location("_studio_trial_claim_" + name, path)
    module = importlib.util.module_from_spec(spec)
    # @dataclass resolves cls.__module__ through sys.modules, so register first.
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(spec.name, None)
        raise
    return module


_BASE = _load_sibling("test_studio_trial")  # S3a's ledgers and PG schema helpers


def _platform():
    platform_link.platform_db()
    from leaf_platform import deps as platform_deps  # noqa: PLC0415
    from leaf_platform import store as platform_store  # noqa: PLC0415

    return platform_deps, platform_store


# --------------------------------------------------------------------------- #
# In-memory world with the claim rules
# --------------------------------------------------------------------------- #
@dataclass
class World:
    bindings: Dict[tuple, str] = field(default_factory=dict)       # (org, binding) -> role
    projects: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    tools: List[Dict[str, Any]] = field(default_factory=list)
    change_sets: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    members: List[tuple] = field(default_factory=list)            # (org, project, binding)
    drawings: List[Dict[str, Any]] = field(default_factory=list)
    sessions: Dict[str, Dict[str, Any]] = field(default_factory=dict)

    def copy(self, cfg, ws, guest_id, org_id, binding_id, project_name):
        base = (project_name or "").strip() or studio_trial.TRIAL_PROJECT_NAME
        taken = {p["name"].strip().lower() for p in self.projects.values()
                 if p["org_id"] == org_id}
        name = next((c for c in studio_trial._claim_project_names(base, guest_id)
                     if c.strip().lower() not in taken), None)
        if name is None:
            raise studio_trial.TrialError(409, "trial_project_name_taken", "taken")
        if binding_id is not None and (org_id, binding_id) not in self.bindings:
            raise studio_trial.TrialError(403, "trial_claim_forbidden", "forbidden")
        tools = [t for t in self.tools
                 if t["org_id"] == cfg.org_id and t["project_id"] == ws.project_id]
        active = self.projects[ws.project_id]["active"]
        referenced: List[str] = []
        for tool in tools:
            for ref in (tool["source_ref"], tool["manifest"].get("change_set_id")):
                if (isinstance(ref, str) and studio_trial.CHANGE_SET_ID_RE.fullmatch(ref)
                        and ref not in referenced):
                    referenced.append(ref)
        pid = str(uuid.uuid4())
        self.projects[pid] = {"org_id": org_id, "name": name, "active": None}
        if binding_id is not None:
            self.members.append((org_id, pid, binding_id))
        did = studio_trial.claimed_drawing_id(pid, guest_id)
        prefix = f"tenants/{org_id}/projects/{pid}/drawings/{did}"
        self.drawings.append({"org_id": org_id, "project_id": pid, "seq": 1,
                              "drawing_id": did, "oss_object": f"{prefix}/sources/x.dxf",
                              "intake_ref": f"{prefix}/intakes/x.json",
                              "created_by": studio_trial.CLAIM_CREATED_BY,
                              "provenance": {"claimed_from": {"drawing_id": ws.drawing_id,
                                                              "kind": "trial_sample"}}})
        remap = {}
        for old in referenced:
            row = self.change_sets.get(old)
            if row is None or row["tenant_id"] != cfg.org_id:
                continue
            new = studio_trial.claim_change_set_id(guest_id, old)
            self.change_sets[new] = {
                **{c: row.get(c) for c in studio_trial._CLONED_CHANGE_SET_COLUMNS},
                "change_set_id": new, "tenant_id": org_id,
                "idempotency_key": f"trial_claim:{guest_id}:{old}",
                "author_subject": f"trial_claim:{guest_id}", "approver_subject": None,
                "authority_session_id": None, "authority_turn_id": None}
            remap[old] = new
        for tool in tools:
            manifest = dict(tool["manifest"])
            if manifest.get("change_set_id") in remap:
                manifest["change_set_id"] = remap[manifest["change_set_id"]]
            tid = str(uuid.uuid4())
            self.tools.append({
                "tool_id": tid, "org_id": org_id, "project_id": pid, "name": tool["name"],
                "version": tool["version"], "manifest": manifest,
                "source_ref": remap.get(tool["source_ref"], tool["source_ref"]),
                "provenance": {"claimed_from_trial": True,
                               "published": bool((tool["provenance"] or {}).get(
                                   "published", False))}})
            if active is not None and tool["tool_id"] == active:
                self.projects[pid]["active"] = tid
        return pid, name, len(tools)


class ClaimMemoryLedger(_BASE.MemoryLedger):
    world: Optional[World] = None
    close_errors: int = 0
    usage: Optional[List[tuple]] = None

    def settle(self, hold_id, usage_usd):
        already = self.holds[str(hold_id)].settled_usd is not None
        hold = super().settle(hold_id, usage_usd)
        if not already:
            self.usage.append((hold.guest_id, "full_hold" if usage_usd is None
                               else "turn_usage"))
        return hold

    def claim(self, cfg, guest_id, *, org_id, binding_id, project_name):
        guest, ws = self.guests.get(guest_id), self.workspaces.get(guest_id)
        if guest is None or ws is None:
            raise studio_trial._session_required()
        if guest["claimed"] is not None:
            if guest["claimed"] != org_id:
                raise studio_trial._already_claimed()
            project = self.world.projects.get(guest["claimed_project"])
            name = (project["name"] if project and project["org_id"] == org_id
                    else studio_trial.TRIAL_PROJECT_NAME)
            return studio_trial.ClaimResult(
                guest_id, True, guest["claimed_project"], name,
                studio_trial.claimed_drawing_id(guest["claimed_project"], guest_id),
                guest["claimed_versions"])
        if guest["expires"] <= time.time():
            raise studio_trial._session_required()
        pid, name, copied = self.world.copy(cfg, ws, guest_id, org_id, binding_id,
                                            project_name)
        guest.update(claimed=org_id, claimed_project=pid, claimed_versions=copied)
        return studio_trial.ClaimResult(guest_id, False, pid, name,
                                        studio_trial.claimed_drawing_id(pid, guest_id), copied)

    def close_open_hold(self, guest_id):
        if self.close_errors:
            self.close_errors -= 1
            raise RuntimeError("connection reset")
        open_holds = [h for h in self.holds.values()
                      if h.guest_id == guest_id and h.settled_usd is None]
        for hold in open_holds:
            self.settle(hold.hold_id, None)
        return len(open_holds)


class ClaimMemoryBackend(_BASE.MemoryBackend):
    def __init__(self):
        self.world = World()
        self.ledger = ClaimMemoryLedger()
        self.ledger.world = self.world
        self.ledger.usage = []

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

    def seed_tool(self, project_id, *, name, version, manifest, source_ref, provenance):
        tid = str(uuid.uuid4())
        self.world.tools.append({"tool_id": tid, "org_id": ORG_ID, "project_id": project_id,
                                 "name": name, "version": version, "manifest": manifest,
                                 "source_ref": source_ref, "provenance": provenance})
        return tid

    def set_active(self, project_id, tool_id):
        self.world.projects[project_id]["active"] = tool_id

    def seed_change_set(self, csid, state):
        self.world.change_sets[csid] = _change_set_row(csid, state)

    def rename(self, project_id, name):
        self.world.projects[project_id]["name"] = name

    def projects(self, org_id):
        return [{"project_id": pid, "name": p["name"], "active": p["active"]}
                for pid, p in self.world.projects.items() if p["org_id"] == org_id]

    def tools(self, org_id, project_id):
        return sorted((dict(t) for t in self.world.tools
                       if t["org_id"] == org_id and t["project_id"] == project_id),
                      key=lambda t: t["version"])

    def change_sets(self, tenant_id):
        return {k: v for k, v in self.world.change_sets.items() if v["tenant_id"] == tenant_id}

    def members(self, org_id, project_id):
        return {b for o, p, b in self.world.members if o == org_id and p == project_id}

    def drawing_versions(self, org_id, project_id):
        return [d for d in self.world.drawings
                if d["org_id"] == org_id and d["project_id"] == project_id]

    def session_count(self, org_id):
        return sum(1 for s in self.world.sessions.values() if s["org_id"] == org_id)

    def event_count(self, session_id):
        return self.world.sessions[session_id]["events"]

    def usage_sources(self, guest_id):
        return [source for gid, source in self.ledger.usage if gid == guest_id]


def _change_set_row(csid, state):
    return {
        "change_set_id": csid, "tenant_id": ORG_ID, "idempotency_key": f"trial-{csid}",
        "state": state, "version": 3, "base_commit": "a" * 40, "staged_commit": "b" * 40,
        "catalog_digest": "c" * 64, "desired_platform_release": "rel-7",
        "workspace_contract_digest": "d" * 64, "author_subject": "trial-turn-author",
        "approver_subject": "trial-approver", "change_kind": "create",
        "target_tool_name": None, "tool_target": "autocad",
        "compile_summary_json": '{"ok": true}', "request_description": "count layers",
        "authority_session_id": "sess-trial", "authority_turn_id": "turn-trial",
    }


# --------------------------------------------------------------------------- #
# PostgreSQL backend: same inspection surface over the real schema
# --------------------------------------------------------------------------- #
class ClaimPostgresBackend(_BASE.PostgresBackend):
    def _exec(self, sql, params=()):
        with self.schema.connect() as conn:
            conn.execute(sql, params)

    def _all(self, sql, params=()):
        with self.schema.connect() as conn:
            return conn.execute(sql, params).fetchall()

    def seed_org(self, org_id):
        self._exec("INSERT INTO orgs (org_id, name) VALUES (%s, %s) ON CONFLICT DO NOTHING",
                   (org_id, f"org {org_id[:8]}"))

    def seed_binding(self, org_id, role):
        binding_id = str(uuid.uuid4())
        self._exec(
            "INSERT INTO identity_bindings (binding_id, external_authority, external_subject, "
            "platform_tenant_id, platform_user_id, role) VALUES (%s, 'auth0', %s, %s, %s, %s)",
            (binding_id, f"auth0|{binding_id}", org_id, str(uuid.uuid4()), role))
        return binding_id

    def seed_trial_project(self):
        pid = str(uuid.uuid4())
        self._exec("INSERT INTO projects (project_id, org_id, name) VALUES (%s, %s, %s)",
                   (pid, ORG_ID, f"trial {pid[:8]}"))
        return pid

    def seed_session(self, project_id, events):
        from psycopg.types.json import Jsonb  # noqa: PLC0415

        sid = f"sess-{uuid.uuid4().hex}"
        now = time.time()
        with self.schema.connect() as conn:
            conn.execute(
                "INSERT INTO app_sessions (session_id, tenant_id, drawing_id, status, "
                "created_at, updated_at, last_seq, org_id, project_id) "
                "VALUES (%s, %s, %s, 'idle', %s, %s, %s, %s, %s)",
                (sid, f"project:{ORG_ID}:{project_id}", DRAWING, now, now, events,
                 ORG_ID, project_id))
            for seq in range(1, events + 1):
                conn.execute(
                    "INSERT INTO app_session_events (session_id, seq, turn_id, type, "
                    "data_json, created_at) VALUES (%s, %s, 'turn-1', 'text_delta', %s, %s)",
                    (sid, seq, Jsonb({"text": f"private trial chat {seq}"}), now))
        return sid

    def seed_tool(self, project_id, *, name, version, manifest, source_ref, provenance):
        from psycopg.types.json import Jsonb  # noqa: PLC0415

        tid = str(uuid.uuid4())
        self._exec(
            "INSERT INTO built_tools (tool_id, project_id, org_id, name, version, manifest, "
            "source_ref, provenance) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
            (tid, project_id, ORG_ID, name, version, Jsonb(manifest), source_ref,
             Jsonb(provenance) if provenance is not None else None))
        return tid

    def set_active(self, project_id, tool_id):
        self._exec("UPDATE projects SET active_built_tool_id = %s WHERE project_id = %s",
                   (tool_id, project_id))

    def seed_change_set(self, csid, state):
        row = _change_set_row(csid, state)
        cols = list(row)
        self._exec(
            f"INSERT INTO customization_change_sets ({', '.join(cols)}) "
            f"VALUES ({', '.join(['%s'] * len(cols))})", tuple(row[c] for c in cols))

    def rename(self, project_id, name):
        self._exec("UPDATE projects SET name = %s WHERE project_id = %s", (name, project_id))

    def projects(self, org_id):
        return [{"project_id": str(r["project_id"]), "name": r["name"],
                 "active": None if r["active_built_tool_id"] is None
                 else str(r["active_built_tool_id"])}
                for r in self._all(
                    "SELECT project_id, name, active_built_tool_id FROM projects "
                    "WHERE org_id = %s ORDER BY created_at, project_id", (org_id,))]

    def tools(self, org_id, project_id):
        return [{**r, "tool_id": str(r["tool_id"])} for r in self._all(
            "SELECT tool_id, name, version, manifest, source_ref, provenance FROM built_tools "
            "WHERE org_id = %s AND project_id = %s ORDER BY version", (org_id, project_id))]

    def change_sets(self, tenant_id):
        return {r["change_set_id"]: r for r in self._all(
            "SELECT * FROM customization_change_sets WHERE tenant_id = %s", (tenant_id,))}

    def members(self, org_id, project_id):
        return {str(r["binding_id"]) for r in self._all(
            "SELECT binding_id FROM project_member_bindings WHERE org_id = %s "
            "AND project_id = %s AND status = 'active'", (org_id, project_id))}

    def drawing_versions(self, org_id, project_id):
        return [{**r, "drawing_id": str(r["drawing_id"])} for r in self._all(
            "SELECT seq, created_by, provenance, drawing_id, oss_object, intake_ref "
            "FROM drawing_versions WHERE org_id = %s AND project_id = %s ORDER BY seq",
            (org_id, project_id))]

    def session_count(self, org_id):
        return self._one(
            "SELECT count(*) AS n FROM app_sessions WHERE org_id = %s OR tenant_id = %s "
            "OR tenant_id LIKE %s", (org_id, org_id, f"project:{org_id}:%"))["n"]

    def event_count(self, session_id):
        return self._one("SELECT count(*) AS n FROM app_session_events WHERE session_id = %s",
                         (session_id,))["n"]

    def usage_sources(self, guest_id):
        return [r["source"] for r in self._all(
            "SELECT source FROM studio_usage_events WHERE principal_kind = 'guest' "
            "AND principal_id = %s", (guest_id,))]


@pytest.fixture(scope="module")
def claim_pg_schema(request):
    """One migrated private schema per module (same translator and role cleanup
    as S3a's trial_pg_schema); tests truncate it."""
    import os

    base_url = os.environ.get("DATABASE_URL", "").strip()
    if not base_url:
        pytest.skip("PostgreSQL test requires DATABASE_URL")
    isolated_pg_schema = _BASE._server_conftest(request.config).isolated_pg_schema
    role = None
    try:
        with isolated_pg_schema(base_url, prefix="demo_test_",
                                translate_sql=_BASE._GRANT_SQL.translate_migration_sql) as state:
            role = _BASE._GRANT_SQL.fixture_grant_role(state.schema)
            yield state
    finally:
        if role is not None:
            import psycopg
            with psycopg.connect(base_url, autocommit=True) as conn:
                conn.execute(f'DROP ROLE IF EXISTS "{role}"')


@pytest.fixture(params=["memory", "postgres"])
def backend(request):
    if request.param == "memory":
        return ClaimMemoryBackend()
    schema = request.getfixturevalue("claim_pg_schema")
    schema.truncate()
    return ClaimPostgresBackend(schema)


@pytest.fixture
def memory_backend():
    return ClaimMemoryBackend()


class BlobStore:
    """Content store with the upload backend's put_if_absent_or_verify contract."""

    def __init__(self):
        self.blobs: Dict[str, bytes] = {}

    def put_if_absent_or_verify(self, key, data):
        if self.blobs.setdefault(key, bytes(data)) != bytes(data):
            raise ValueError(f"different bytes already stored at {key}")

    def get(self, key):
        return self.blobs[key]


@pytest.fixture(autouse=True)
def blob_store(monkeypatch):
    store = BlobStore()
    monkeypatch.setattr(studio_trial, "claim_blob_backend", lambda org_id: store)
    return store


# --------------------------------------------------------------------------- #
# Environment, identities, services
# --------------------------------------------------------------------------- #
@pytest.fixture
def env(monkeypatch):
    for name in ("LEAF_TRIAL_CREDIT_USD", "LEAF_TRIAL_MIN_TURN_USD",
                 "LEAF_TRIAL_GLOBAL_DAILY_USD", "LEAF_TRIAL_IP_DAILY_USD",
                 "LEAF_TRIAL_STARTS_PER_IP_DAY", "LEAF_TRIAL_MODEL",
                 "LEAF_TRIAL_SAMPLE_DRAWING_ID", "LEAF_TOOL_SANDBOX_PROVIDER",
                 "LEAF_TRIAL_ALLOW_LOCAL_AUTHORING", "LEAF_TRIAL_SWEEP_INTERVAL_S"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("LEAF_AUTH_LIVE", "1")
    monkeypatch.setenv("LEAF_TRUST_FORWARDED_FOR", "1")
    monkeypatch.setenv("LEAF_TRIAL_COOKIE_SECRET", "trial-cookie-secret-for-tests")
    monkeypatch.setenv("LEAF_GUEST_SECRET", "guest-upload-secret-for-tests")
    monkeypatch.setenv("LEAF_GUEST_CAP_HMAC_SECRET", "guest-cap-hmac-for-tests")
    monkeypatch.setenv("LEAF_TURNSTILE_SECRET_KEY", "turnstile-secret-for-tests")
    monkeypatch.setenv("LEAF_TRIAL_ANTHROPIC_API_KEY", "trial-test-key-not-real")
    monkeypatch.setenv("LEAF_TRIAL_ORG_ID", ORG_ID)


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
def claim(env, backend, monkeypatch):
    ids = _install_identities(monkeypatch, backend)
    calls = _install_services(backend)
    yield SimpleNamespace(backend=backend, ids=ids, calls=calls,
                          client=TestClient(app_module.app))
    studio_trial.set_services(None)


@pytest.fixture
def mclaim(env, memory_backend, monkeypatch):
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
    for csid, state in change_sets:
        backend.seed_change_set(csid, state)
    tool_ids = {}
    for spec in tools:
        tool_ids[spec["version"]] = backend.seed_tool(project_id, **spec)
    if active is not None:
        backend.set_active(project_id, tool_ids[active])
    cookie = studio_trial.sign_cookie(guest_id, int(time.time()) + 600)
    return SimpleNamespace(guest_id=guest_id, project_id=project_id, session_id=session_id,
                           cookie=cookie, tool_ids=tool_ids)


def _two_versions(tag, session_id):
    return [
        {"name": f"count-layers-{tag}", "version": "v1", "manifest": {"entry": "main.py"},
         "source_ref": f"cs-{tag}-1",
         "provenance": {"session_id": session_id, "turn_id": "turn-1", "published": True}},
        {"name": f"count-layers-{tag}", "version": "v2",
         "manifest": {"entry": "main.py", "change_set_id": f"cs-{tag}-2"},
         "source_ref": f"mushy/{tag}/v2",
         "provenance": {"session_id": session_id, "turn_id": "turn-2"}},
    ]


def _seeded_guest(backend, tag="a"):
    """Guest with v1 (active) and v2 plus their change sets and one unrelated one."""
    guest = _guest(backend, change_sets=((f"cs-{tag}-1", "published"),
                                         (f"cs-{tag}-2", "staged"),
                                         (f"cs-{tag}-unused", "created")))
    for spec in _two_versions(tag, guest.session_id):
        guest.tool_ids[spec["version"]] = backend.seed_tool(guest.project_id, **spec)
    backend.set_active(guest.project_id, guest.tool_ids["v1"])
    return guest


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


# --------------------------------------------------------------------------- #
# Dual-auth gating
# --------------------------------------------------------------------------- #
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


def test_auth_off_claim_takes_x_org_id_like_post_projects(mclaim, monkeypatch):
    monkeypatch.setenv("LEAF_AUTH_LIVE", "0")
    guest = _guest(mclaim.backend)
    assert _claim(mclaim.client, guest.cookie, token=None).status_code == 400
    response = _claim(mclaim.client, guest.cookie, token=None, headers={"x-org-id": ORG_A})
    assert response.status_code == 200, response.text
    project = response.json()["project"]
    assert [p["project_id"] for p in mclaim.backend.projects(ORG_A)] == [project["project_id"]]
    assert mclaim.backend.members(ORG_A, project["project_id"]) == set()  # no proven actor


def test_claim_into_the_trial_service_org_is_403(mclaim):
    guest = _guest(mclaim.backend)
    response = _claim(mclaim.client, guest.cookie, token="tok-trial")
    assert response.status_code == 403
    assert response.json()["code"] == "trial_org_forbidden"
    assert mclaim.client.get("/api/trial/me", headers={
        "cookie": f"leaf_trial={guest.cookie}"}).status_code == 200


@pytest.mark.parametrize("extra", [
    {"guest_id": "guest-0000000000000000"}, {"guest_ids": ["guest-0000000000000000"]},
    {"project_id": str(uuid.uuid4())}, {"session_id": "sess-other"},
    {"drawing_id": "other_drawing"}, {"org_id": ORG_B}, {"tool_ids": [str(uuid.uuid4())]},
])
def test_claim_refuses_client_bound_fields(mclaim, extra):
    guest = _guest(mclaim.backend)
    response = _claim(mclaim.client, guest.cookie, body=extra)
    assert response.status_code == 422
    assert mclaim.backend.projects(ORG_A) == [] and mclaim.backend.projects(ORG_B) == []


# --------------------------------------------------------------------------- #
# Transfer
# --------------------------------------------------------------------------- #
def test_claim_copies_project_drawing_and_versions_but_never_the_conversation(claim):
    backend = claim.backend
    guest = _seeded_guest(backend)
    trial_sets_before = backend.change_sets(ORG_ID)
    response = _claim(claim.client, guest.cookie)
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    body = response.json()
    project_id = body["project"]["project_id"]
    assert body == {"guest_id": guest.guest_id, "claimed": True, "already_claimed": False,
                    "project": {"project_id": project_id,
                                "name": studio_trial.TRIAL_PROJECT_NAME,
                                "drawing_id": studio_trial.claimed_drawing_id(
                                    project_id, guest.guest_id)},
                    "versions_copied": 2}
    projects = backend.projects(ORG_A)
    assert [p["project_id"] for p in projects] == [project_id]
    assert project_id != guest.project_id
    assert backend.members(ORG_A, project_id) == {claim.ids["tok-a"]}
    [version] = backend.drawing_versions(ORG_A, project_id)
    assert version["seq"] == 1 and version["created_by"] == "trial_claim"
    assert version["provenance"]["claimed_from"] == {"drawing_id": DRAWING,
                                                     "kind": "trial_sample"}
    assert ("drawing", ORG_A, DRAWING) in claim.calls

    tools = backend.tools(ORG_A, project_id)
    assert [t["version"] for t in tools] == ["v1", "v2"]
    assert not {t["tool_id"] for t in tools} & set(guest.tool_ids.values())
    assert projects[0]["active"] == tools[0]["tool_id"]  # v1 stays the active version
    assert tools[0]["provenance"] == {"claimed_from_trial": True, "published": True}
    assert tools[1]["provenance"] == {"claimed_from_trial": True, "published": False}
    new_1 = studio_trial.claim_change_set_id(guest.guest_id, "cs-a-1")
    new_2 = studio_trial.claim_change_set_id(guest.guest_id, "cs-a-2")
    assert tools[0]["source_ref"] == new_1
    assert tools[1]["source_ref"] == "mushy/a/v2"
    assert tools[1]["manifest"] == {"entry": "main.py", "change_set_id": new_2}

    cloned = backend.change_sets(ORG_A)
    assert set(cloned) == {new_1, new_2}  # the unreferenced change set stays behind
    for new, old_state in ((new_1, "published"), (new_2, "staged")):
        row = cloned[new]
        assert studio_trial.CHANGE_SET_ID_RE.fullmatch(new)
        assert row["state"] == old_state and row["version"] == 3
        assert row["base_commit"] == "a" * 40 and row["tool_target"] == "autocad"
        assert row["author_subject"] == f"trial_claim:{guest.guest_id}"
        assert row["approver_subject"] is None
        assert row["authority_session_id"] is None and row["authority_turn_id"] is None
    assert cloned[new_1]["idempotency_key"] == f"trial_claim:{guest.guest_id}:cs-a-1"
    assert backend.change_sets(ORG_ID) == trial_sets_before  # trial rows untouched

    assert backend.session_count(ORG_A) == 0  # no conversation moved or copied
    assert backend.session_count(ORG_ID) == 1
    assert backend.event_count(guest.session_id) == 3
    assert len(backend.tools(ORG_ID, guest.project_id)) == 2


def test_zero_version_claim_creates_the_project_and_sample_drawing(claim):
    backend = claim.backend
    guest = _guest(backend)
    response = _claim(claim.client, guest.cookie, body={})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["versions_copied"] == 0 and body["already_claimed"] is False
    project_id = body["project"]["project_id"]
    assert backend.tools(ORG_A, project_id) == []
    assert backend.projects(ORG_A)[0]["active"] is None
    assert len(backend.drawing_versions(ORG_A, project_id)) == 1


def test_claimed_drawing_is_a_real_uuid_artifact_with_stored_source_and_intake(
        claim, blob_store):
    backend = claim.backend
    guest = _guest(backend)
    first = _claim(claim.client, guest.cookie)
    assert first.status_code == 200, first.text
    project_id = first.json()["project"]["project_id"]
    drawing_id = first.json()["project"]["drawing_id"]
    assert str(uuid.UUID(drawing_id)) == drawing_id  # UUID-only project routes accept it
    [version] = backend.drawing_versions(ORG_A, project_id)
    assert version["drawing_id"] == drawing_id
    prefix = f"tenants/{ORG_A}/projects/{project_id}/drawings/{drawing_id}/"
    assert version["oss_object"].startswith(prefix + "sources/")
    assert version["intake_ref"].startswith(prefix + "intakes/")
    if isinstance(backend, ClaimPostgresBackend):  # the real claim stored both blobs
        assert {version["oss_object"], version["intake_ref"]} <= set(blob_store.blobs)
    again = _claim(claim.client, guest.cookie)
    assert again.status_code == 200, again.text
    assert again.json()["project"] == first.json()["project"]  # same project and drawing


class _RecordingCursor:
    def __init__(self):
        self.calls: List[tuple] = []

    def execute(self, sql, params=()):
        self.calls.append((sql, params))
        return self


def test_published_claim_drawing_passes_the_project_drawing_reader(blob_store):
    import hashlib

    import solar_project_context

    _platform()
    org, project = uuid.UUID(ORG_A), uuid.uuid4()
    binding = studio_trial.Binding("guest-0123456789abcdef", str(uuid.uuid4()), DRAWING,
                                   "sess-x")
    cur = _RecordingCursor()
    drawing_id = studio_trial.publish_claimed_drawing(
        cur, binding, org_id=org, project_id=project, binding_id=str(uuid.uuid4()))
    assert drawing_id == studio_trial.claimed_drawing_id(project, binding.guest_id)
    [(_, artifact), (_, row)] = cur.calls
    assert artifact[:3] == (uuid.UUID(drawing_id), project, org)
    _vid, did, pid, oid, oss_object, intake_ref, created_by, proof, key, _fp = row
    assert (did, pid, oid, created_by) == (uuid.UUID(drawing_id), project, org, "trial_claim")
    assert oss_object and intake_ref
    proof = proof.obj
    for ref, field in ((oss_object, "source"), (intake_ref, "intake")):
        assert hashlib.sha256(blob_store.get(ref)).hexdigest() == proof[field]["sha256"]
    version = SimpleNamespace(org_id=org, project_id=project, drawing_id=did, seq=1,
                              idempotency_key=key, intake_ref=intake_ref,
                              oss_object=oss_object, provenance=proof)
    reader_binding = SimpleNamespace(organization_id=org, project_id=project,
                                     drawing_id=did, version=version)
    assert solar_project_context._initial_reference(reader_binding) == (
        intake_ref, proof["intake"]["sha256"])


def test_project_name_is_chosen_and_disambiguated(claim):
    backend = claim.backend
    first = _claim(claim.client, _guest(backend).cookie, token="tok-a",
                   body={"project_name": "  My Roof  "})
    assert first.status_code == 200, first.text
    assert first.json()["project"]["name"] == "My Roof"
    second_guest = _guest(backend)
    second = _claim(claim.client, second_guest.cookie, token="tok-a-editor",
                    body={"project_name": "my roof"})
    assert second.status_code == 200, second.text
    assert second.json()["project"]["name"] == f"my roof ({second_guest.guest_id[-4:]})"
    assert len(backend.projects(ORG_A)) == 2
    assert backend.members(ORG_A, second.json()["project"]["project_id"]) == {
        claim.ids["tok-a-editor"]}


# --------------------------------------------------------------------------- #
# Idempotency and concurrency
# --------------------------------------------------------------------------- #
def test_second_claim_by_the_same_org_replays_the_recorded_claim(claim):
    backend = claim.backend
    guest = _seeded_guest(backend)
    first = _claim(claim.client, guest.cookie)
    assert first.status_code == 200, first.text
    project_id = first.json()["project"]["project_id"]
    backend.rename(project_id, "Renamed roof")
    again = _claim(claim.client, guest.cookie)
    assert again.status_code == 200, again.text
    assert again.json() == {**first.json(), "already_claimed": True,
                            "project": {**first.json()["project"], "name": "Renamed roof"}}
    assert [p["project_id"] for p in backend.projects(ORG_A)] == [project_id]
    assert len(backend.tools(ORG_A, project_id)) == 2
    assert len(backend.change_sets(ORG_A)) == 2


def test_concurrent_claims_create_exactly_one_project(env, claim_pg_schema, monkeypatch):
    claim_pg_schema.truncate()
    backend = ClaimPostgresBackend(claim_pg_schema)
    ids = _install_identities(monkeypatch, backend)
    _install_services(backend)
    try:
        guest = _seeded_guest(backend)
        cfg = studio_trial.load_config()
        barrier = threading.Barrier(2)
        results: List[Any] = []

        def run():
            barrier.wait()
            try:
                results.append(studio_trial.claim_trial(
                    cfg, guest.cookie, org_id=ORG_A, binding_id=ids["tok-a"],
                    project_name=None))
            except Exception as exc:  # noqa: BLE001 - asserted below
                results.append(exc)

        threads = [threading.Thread(target=run) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        assert all(isinstance(r, studio_trial.ClaimResult) for r in results), results
        assert sorted(r.already_claimed for r in results) == [False, True]
        assert len({r.project_id for r in results}) == 1
        assert len(backend.projects(ORG_A)) == 1
        assert len(backend.tools(ORG_A, results[0].project_id)) == 2
    finally:
        studio_trial.set_services(None)


# --------------------------------------------------------------------------- #
# Tenancy isolation
# --------------------------------------------------------------------------- #
def test_a_cookie_claims_only_its_own_guest(claim):
    backend = claim.backend
    guest_a = _seeded_guest(backend, "a")
    guest_b = _seeded_guest(backend, "b")
    response = _claim(claim.client, guest_a.cookie)
    assert response.status_code == 200, response.text
    project_id = response.json()["project"]["project_id"]
    assert {t["name"] for t in backend.tools(ORG_A, project_id)} == {"count-layers-a"}
    assert set(backend.change_sets(ORG_A)) == {
        studio_trial.claim_change_set_id(guest_a.guest_id, "cs-a-1"),
        studio_trial.claim_change_set_id(guest_a.guest_id, "cs-a-2")}
    assert len(backend.tools(ORG_ID, guest_b.project_id)) == 2
    me_b = claim.client.get("/api/trial/me", headers={"cookie": f"leaf_trial={guest_b.cookie}"})
    assert me_b.status_code == 200 and me_b.json()["guest_id"] == guest_b.guest_id


def test_another_org_gets_409_without_learning_the_owner(claim):
    backend = claim.backend
    guest = _seeded_guest(backend)
    first = _claim(claim.client, guest.cookie, token="tok-a")
    assert first.status_code == 200, first.text
    project_id = first.json()["project"]["project_id"]
    stolen = _claim(claim.client, guest.cookie, token="tok-b")
    assert stolen.status_code == 409
    assert stolen.json()["code"] == "trial_already_claimed"
    assert stolen.json()["message"] == ALREADY
    assert ORG_A not in stolen.text and project_id not in stolen.text
    assert backend.projects(ORG_B) == []
    assert backend.change_sets(ORG_B) == {}


def test_a_claimed_cookie_is_refused_by_every_trial_route(claim):
    guest = _guest(claim.backend)
    assert _claim(claim.client, guest.cookie).status_code == 200
    headers = {"cookie": f"leaf_trial={guest.cookie}", "x-forwarded-for": "198.51.100.7"}
    assert claim.client.get("/api/trial/me", headers=headers).status_code == 401
    assert claim.client.post("/api/trial/turns", json={"text": "hi"},
                             headers=headers).status_code == 401
    assert claim.client.get("/api/trial/transcript", headers=headers).status_code == 401
    assert not [c for c in claim.calls if c[0] == "turn"]


# --------------------------------------------------------------------------- #
# Open hold closure
# --------------------------------------------------------------------------- #
def test_claim_settles_the_open_hold_at_the_full_hold_once(claim):
    backend = claim.backend
    guest = _guest(backend)
    hold = backend.ledger.reserve(guest.guest_id, turn_ref=f"trial:{guest.guest_id}:t1",
                                  daily_caps=[("trial_day", Decimal("20"))],
                                  min_usd=Decimal("0.05"))
    assert getattr(hold, "reason", None) is None
    assert backend.open_holds(guest.guest_id) == 1
    response = _claim(claim.client, guest.cookie)
    assert response.status_code == 200, response.text
    assert backend.open_holds(guest.guest_id) == 0
    assert backend.account(guest.guest_id)[1] == Decimal("0.25")
    assert backend.usage_sources(guest.guest_id) == ["full_hold"]
    # The turn's own terminal settle arrives late: it replays, no double charge.
    studio_trial.terminal_settler(backend.ledger, hold.hold_id)(
        "turn-1", {"total_cost_usd": 0.01}, "end_turn")
    assert backend.account(guest.guest_id)[1] == Decimal("0.25")
    assert backend.usage_sources(guest.guest_id) == ["full_hold"]


def test_a_failed_hold_close_is_503_and_the_retry_finishes_it(mclaim):
    backend = mclaim.backend
    guest = _guest(backend)
    backend.ledger.reserve(guest.guest_id, turn_ref=f"trial:{guest.guest_id}:t1",
                           daily_caps=[("trial_day", Decimal("20"))], min_usd=Decimal("0.05"))
    backend.ledger.close_errors = 1
    failed = _claim(mclaim.client, guest.cookie)
    assert failed.status_code == 503
    assert failed.json()["code"] == "trial_claim_retry" and failed.json()["retryable"] is True
    assert backend.open_holds(guest.guest_id) == 1
    retried = _claim(mclaim.client, guest.cookie)
    assert retried.status_code == 200, retried.text
    assert retried.json()["already_claimed"] is True
    assert backend.open_holds(guest.guest_id) == 0
    assert len(backend.projects(ORG_A)) == 1


# --------------------------------------------------------------------------- #
# Trial project drawing and the fail-closed trial actor (PostgreSQL only)
# --------------------------------------------------------------------------- #
@pytest.fixture(scope="module")
def _trial_pool(claim_pg_schema):
    """Point the real platform pool at the migrated private schema once per
    module; tests reset rows with TRUNCATE, never the pool."""
    patch = pytest.MonkeyPatch()
    patch.setenv("DATABASE_URL", claim_pg_schema.schema_url)
    db = platform_link.platform_db()
    db.reset_pool()  # once per module: rebind to the private schema
    try:
        yield claim_pg_schema
    finally:
        patch.undo()
        db.reset_pool()  # once per module: release the private-schema pool


@pytest.fixture
def trial_db(env, _trial_pool, monkeypatch, blob_store):
    """The real platform pool on the migrated private schema, so the project
    store, lifecycle and trial actor read the same rows as the ledger."""
    import write_loop

    _trial_pool.truncate()
    backend = ClaimPostgresBackend(_trial_pool)
    for org in (ORG_ID, ORG_A):
        backend.seed_org(org)
    monkeypatch.setenv("DATABASE_URL", _trial_pool.schema_url)
    monkeypatch.setattr(write_loop, "upload_backend_for_tenant", lambda org_id: blob_store)
    try:
        yield SimpleNamespace(backend=backend, cfg=studio_trial.load_config(),
                              blobs=blob_store.blobs)
    finally:
        studio_trial.set_services(None)


def _provisioned_guest(trial_db):
    guest_id = studio_trial.new_guest_id()
    trial_db.backend.ledger.create_guest(guest_id, "a" * 64, 600, Decimal("0.25"))
    project_id, drawing_id, version_id = studio_trial.provision_trial_project(
        trial_db.cfg, guest_id)
    session_id = f"sess-{uuid.uuid4().hex}"
    trial_db.backend.ledger.bind_workspace(guest_id, studio_trial.Workspace(
        project_id, studio_trial.TRIAL_PROJECT_NAME, DRAWING, session_id))
    session = {"session_id": session_id, "tenant_id": ORG_ID, "org_id": ORG_ID,
               "project_id": project_id, "drawing_id": DRAWING}
    return SimpleNamespace(guest_id=guest_id, project_id=project_id, drawing_id=drawing_id,
                           version_id=version_id, session_id=session_id, session=session)


def _trial_binding_ids(backend, guest_id):
    return [str(r["binding_id"]) for r in backend._all(
        "SELECT binding_id FROM identity_bindings WHERE external_authority = 'leaf-trial' "
        "AND external_subject = %s AND status = 'active'", (guest_id,))]


def test_concurrent_trial_starts_each_publish_their_own_project_drawing(trial_db):
    backend = trial_db.backend
    guests = [studio_trial.new_guest_id() for _ in range(2)]
    barrier = threading.Barrier(2)
    results: Dict[str, Any] = {}

    def run(guest_id):
        barrier.wait()
        try:
            results[guest_id] = studio_trial.provision_trial_project(trial_db.cfg, guest_id)
        except Exception as exc:  # noqa: BLE001 - asserted below
            results[guest_id] = exc

    threads = [threading.Thread(target=run, args=(g,)) for g in guests]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert all(isinstance(r, tuple) for r in results.values()), results
    assert len({r[0] for r in results.values()}) == 2
    assert len(backend.projects(ORG_ID)) == 2  # no shared-name collision in the trial org
    for guest_id, (project_id, drawing_id, version_id) in results.items():
        [version] = backend.drawing_versions(ORG_ID, project_id)
        assert version["seq"] == 1 and version["created_by"] == "trial_provision"
        assert version["drawing_id"] == drawing_id
        assert {version["oss_object"], version["intake_ref"]} <= set(trial_db.blobs)
        [binding_id] = _trial_binding_ids(backend, guest_id)
        assert backend.members(ORG_ID, project_id) == {binding_id}
        # Idempotent heal: the same head, no second version, binding or membership.
        binding = studio_trial.Binding(guest_id, project_id, DRAWING, "sess-x")
        assert studio_trial.ensure_trial_project_drawing(trial_db.cfg, binding) == (
            drawing_id, version_id)
        assert len(backend.drawing_versions(ORG_ID, project_id)) == 1
        assert _trial_binding_ids(backend, guest_id) == [binding_id]


def test_trial_turn_is_bound_to_its_own_project_drawing_and_nothing_else(
        trial_db, monkeypatch):
    import deps
    import project_execution_context
    import session_store
    import solar_project_context

    a, b = _provisioned_guest(trial_db), _provisioned_guest(trial_db)
    sessions = {a.session_id: a.session, b.session_id: b.session}
    monkeypatch.setattr(session_store, "get_session",
                        lambda sid: dict(sessions[sid]) if sid in sessions else None)
    sent: List[tuple] = []

    def start_turn(tenant, session_id, **kwargs):
        sent.append((tenant, session_id, kwargs))
        return "turn-1"

    studio_trial.set_services(studio_trial.TrialServices(
        ledger=trial_db.backend.ledger,
        provision_workspace=lambda cfg, guest_id: pytest.fail("never provisions"),
        verify_turnstile=lambda token, ip: False, start_turn=start_turn,
        read_versions=lambda cfg, binding: {}, read_drawing=lambda cfg, binding: {}))
    binding = trial_db.backend.ledger.lookup(a.guest_id)
    studio_trial.start_trial_turn(trial_db.cfg, binding, text="What layers are in this drawing?",
                                  request_id=None, ip_digest="a" * 64)
    [(principal, session_id, kwargs)] = sent
    assert str(principal) == ORG_ID and session_id == a.session_id
    assert kwargs["subject"] == a.guest_id
    frozen = project_execution_context.validate_binding(kwargs["project_execution_context"])
    assert (frozen["organization_id"], frozen["project_id"], frozen["drawing_id"],
            frozen["input_version_id"]) == (ORG_ID, a.project_id, a.drawing_id, a.version_id)
    view = solar_project_context.resolve_context(
        principal, uuid.UUID(a.project_id), uuid.UUID(a.version_id),
        drawing_id=uuid.UUID(a.drawing_id))
    assert view.intake_sha256 == frozen["intake_sha256"]
    layers = [e.get("layer") for kind in ("polylines", "inserts", "faces3d")
              for e in view.intake.get(kind) or []]
    assert len(layers) > 0 and any(layers)  # the real sample, never "no drawing"

    # The context /internal/agent/gate builds from the stored turn subject.
    gate = deps.TenantContext(ORG_ID, org_id=ORG_ID, tier=studio_trial.GUEST_TIER_NO_AUTHORING,
                              subject=a.guest_id, authority_resolved=True)
    assert platform_link.require_project_session_access(a.session, gate, write=True) is a.session
    with pytest.raises(platform_link.ProjectSessionForbidden):
        platform_link.require_project_session_access(b.session, gate, write=True)
    with pytest.raises(solar_project_context.ProjectContextError):
        solar_project_context.resolve_context(principal, uuid.UUID(b.project_id),
                                              uuid.UUID(b.version_id))
    # A guest subject never resolves through Auth0 or outside the trial org.
    elsewhere = deps.TenantContext(ORG_A, org_id=ORG_A, subject=a.guest_id,
                                   authority_resolved=True)
    with pytest.raises(platform_link.ProjectSessionForbidden):
        platform_link.resolve_caller_binding(elsewhere)


def test_trial_actor_fails_closed_after_claim(trial_db):
    import trial_actor

    guest = _provisioned_guest(trial_db)
    principal = trial_actor.trial_context(ORG_ID, guest.guest_id)
    actor = trial_actor.resolve_trial_actor(principal)
    assert actor.project_id == uuid.UUID(guest.project_id)
    assert platform_link.require_project_access(principal, guest.project_id, write=True) == ORG_ID
    trial_db.backend.ledger.claim(trial_db.cfg, guest.guest_id, org_id=ORG_A, binding_id=None,
                                  project_name=None)
    with pytest.raises(trial_actor.TrialActorRefused):
        trial_actor.resolve_trial_actor(principal)
    with pytest.raises(platform_link.ProjectSessionForbidden):
        platform_link.require_project_access(principal, guest.project_id, write=False)
    with pytest.raises(trial_actor.TrialActorRefused):
        trial_actor.trial_context(ORG_A, guest.guest_id)


# --------------------------------------------------------------------------- #
# Signed-in empty project sample drawing route (Slice R1, PostgreSQL only)
# --------------------------------------------------------------------------- #
def _authz(token, **extra):
    """Request headers for a fixture token (kept out of literals for the secret scanner)."""
    return {"authorization": f"Bearer {token}", **extra}


def _sample_route_setup(trial_db, monkeypatch):
    ids = _install_identities(monkeypatch, trial_db.backend)
    tenants_by_token = {
        f"Bearer {token}": deps.TenantContext(
            org_id,
            org_id=org_id,
            subject=f"auth0|{ids[token]}",
            authority_resolved=True,
        )
        for token, org_id in (("tok-a", ORG_A), ("tok-viewer", ORG_A), ("tok-b", ORG_B))
    }

    def fake_require_active_tenant(request: Request):
        tenant = tenants_by_token.get(request.headers.get("authorization") or "")
        if tenant is None:
            raise HTTPException(status_code=401, detail="unauthorized")
        return tenant

    monkeypatch.setitem(
        app_module.app.dependency_overrides,
        deps.require_active_tenant,
        fake_require_active_tenant,
    )
    project_id = str(uuid.uuid4())
    trial_db.backend._exec(
        "INSERT INTO projects (project_id, org_id, name) VALUES (%s, %s, %s)",
        (project_id, ORG_A, f"empty-{project_id[:8]}"),
    )
    trial_db.backend._exec(
        "INSERT INTO project_authority_modes (org_id, project_id, authority_mode, selected_by) "
        "VALUES (%s, %s, 'postgres_canonical', 'server')",
        (ORG_A, project_id),
    )
    for binding_id, role in ((ids["tok-a"], "owner"), (ids["tok-viewer"], "read_only")):
        trial_db.backend._exec(
            "INSERT INTO project_member_bindings "
            "(membership_id, org_id, project_id, binding_id, role, invited_by_binding_id) "
            "VALUES (%s, %s, %s, %s, %s, %s)",
            (str(uuid.uuid4()), ORG_A, project_id, binding_id, role, ids["tok-a"]),
        )
    return SimpleNamespace(
        client=TestClient(app_module.app),
        project_id=project_id,
        ids=ids,
    )


def test_project_sample_drawing_rejects_viewer_and_cross_org(trial_db, monkeypatch):
    ctx = _sample_route_setup(trial_db, monkeypatch)
    url = f"/api/projects/{ctx.project_id}/drawing-versions/sample"

    viewer_resp = ctx.client.post(
        url,
        json={},
        headers=_authz("tok-viewer", **{"Idempotency-Key": "sample-viewer"}),
    )
    assert viewer_resp.status_code == 403
    assert viewer_resp.headers.get("cache-control") == "no-store"

    cross_org_resp = ctx.client.post(
        url,
        json={},
        headers=_authz("tok-b", **{"Idempotency-Key": "sample-cross-org"}),
    )
    assert cross_org_resp.status_code in (403, 404)
    assert cross_org_resp.headers.get("cache-control") == "no-store"
    assert trial_db.backend.drawing_versions(ORG_A, ctx.project_id) == []


def test_project_sample_drawing_idempotent_replay_returns_200(trial_db, monkeypatch):
    ctx = _sample_route_setup(trial_db, monkeypatch)
    url = f"/api/projects/{ctx.project_id}/drawing-versions/sample"
    headers = _authz("tok-a", **{"Idempotency-Key": "sample-key-1"})

    first = ctx.client.post(url, headers=headers)
    assert first.status_code == 201, first.text
    assert first.headers.get("cache-control") == "no-store"
    first_body = first.json()
    assert first_body["seq"] == 1
    assert first_body["replayed"] is False

    second = ctx.client.post(url, json={}, headers=headers)
    assert second.status_code == 200, second.text
    assert second.headers.get("cache-control") == "no-store"
    second_body = second.json()
    assert second_body["replayed"] is True
    assert second_body["drawing_id"] == first_body["drawing_id"]
    assert second_body["version_id"] == first_body["version_id"]
    assert second_body["seq"] == 1
    assert len(trial_db.backend.drawing_versions(ORG_A, ctx.project_id)) == 1


def test_project_sample_drawing_conflict_when_project_already_has_drawing(trial_db, monkeypatch):
    ctx = _sample_route_setup(trial_db, monkeypatch)
    url = f"/api/projects/{ctx.project_id}/drawing-versions/sample"

    first = ctx.client.post(
        url,
        json={},
        headers=_authz("tok-a", **{"Idempotency-Key": "sample-key-initial"}),
    )
    assert first.status_code == 201, first.text

    conflict = ctx.client.post(
        url,
        json={},
        headers=_authz("tok-a", **{"Idempotency-Key": "sample-key-other"}),
    )
    assert conflict.status_code == 409, conflict.text
    assert conflict.headers.get("cache-control") == "no-store"
    assert conflict.json()["reason_code"] == "project_already_has_drawing"
    assert len(trial_db.backend.drawing_versions(ORG_A, ctx.project_id)) == 1


def test_project_sample_drawing_context_resolves_rooftop_demo_intake(trial_db, monkeypatch):
    ctx = _sample_route_setup(trial_db, monkeypatch)
    created = ctx.client.post(
        f"/api/projects/{ctx.project_id}/drawing-versions/sample",
        json={},
        headers=_authz("tok-a", **{"Idempotency-Key": "sample-key-ctx"}),
    )
    assert created.status_code == 201, created.text
    body = created.json()

    resp = ctx.client.get(
        f"/api/projects/{ctx.project_id}/drawing-versions/{body['version_id']}/context",
        headers=_authz("tok-a"),
    )
    assert resp.status_code == 200, resp.text
    intake = resp.json()["intake"]
    assert sum(len(intake.get(kind) or []) for kind in ("polylines", "inserts", "faces3d")) > 0


def test_guest_backedge_uses_live_trial_binding_and_head(trial_db, monkeypatch):
    import deps
    import session_store
    import trial_actor

    a, b = _provisioned_guest(trial_db), _provisioned_guest(trial_db)
    monkeypatch.setenv("LEAF_AUTH_LIVE", "1")
    monkeypatch.setenv("LEAF_TRIAL_AUTHORING_SANDBOX", "e2b")
    monkeypatch.setattr(session_store, "active_turn_subject",
                        lambda sid, _turn, org, _max: a.guest_id if org == ORG_ID else None)
    for resolver in (deps.stage_author_identity, deps.backedge_run_identity):
        own = resolver(deps.backedge_tenant(ORG_ID), a.session_id, "turn-a")
        assert own.subject == a.guest_id and own.tier == "hosted_free"
        assert trial_actor.resolve_trial_actor(own).project_id == uuid.UUID(a.project_id)
        assert resolver(deps.backedge_tenant(ORG_ID), b.session_id, "turn-a") is None
        assert resolver(deps.backedge_tenant(ORG_A), a.session_id, "turn-a") is None
    binding = trial_db.backend.ledger.lookup(a.guest_id)
    drawing = studio_trial.read_drawing(trial_db.cfg, binding)
    assert drawing["drawing_id"] == a.drawing_id
    assert drawing["version_id"] == a.version_id
    assert sum(len(drawing["intake"].get(kind) or [])
               for kind in ("polylines", "inserts", "faces3d")) > 0
    trial_db.backend.ledger.claim(trial_db.cfg, a.guest_id, org_id=ORG_A,
                                  binding_id=None, project_name=None)
    assert deps.stage_author_identity(deps.backedge_tenant(ORG_ID), a.session_id, "turn-a") is None
    assert deps.backedge_run_identity(deps.backedge_tenant(ORG_ID), a.session_id, "turn-a") is None
    with pytest.raises(trial_actor.TrialActorRefused):
        studio_trial.read_drawing(trial_db.cfg, binding)

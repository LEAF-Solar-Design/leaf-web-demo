"""Security invariant: Full Studio is closed in production without a database touch.

Needs no DATABASE_URL. The connection factory is replaced so any database use
while the gate is closed fails the test.
"""
from uuid import uuid4

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from leaf_platform import db, deps, studio_full as full

_EVENT = {"event": "shown", "reason": "manual", "request_id": str(uuid4())}


class _Reached(Exception):
    """Raised by the patched connection factory when a route reaches the database."""


@pytest.fixture
def app():
    app = FastAPI()
    app.include_router(full.router)
    return app


@pytest.fixture
def no_db(monkeypatch):
    calls = []

    def _pool():
        calls.append(1)
        raise _Reached("database connection opened")

    def _identity(_authorization):
        calls.append(1)
        raise _Reached("identity lookup reached the database")

    monkeypatch.setattr(db, "get_pool", _pool)
    monkeypatch.setattr(deps, "_verified_identity", _identity)
    monkeypatch.setenv("LEAF_AUTH_LIVE", "1")
    return calls


@pytest.mark.parametrize("env", [
    {},  # LEAF_RUNTIME_ENV unset: closed (fails closed)
    {"LEAF_RUNTIME_ENV": "production"},
    {"LEAF_RUNTIME_ENV": "staging", "LEAF_STUDIO_FULL_ENABLED": "0"},
    {"LEAF_RUNTIME_ENV": "production", "LEAF_STUDIO_FULL_ENABLED": "yes"},
])
def test_closed_gate_answers_404_without_database(app, no_db, monkeypatch, env):
    monkeypatch.delenv("LEAF_STUDIO_FULL_ENABLED", raising=False)
    monkeypatch.delenv("LEAF_RUNTIME_ENV", raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    client = TestClient(app)
    auth = {"Authorization": "Bearer t"}
    assert client.post("/studio/full/activate", json={}, headers=auth).status_code == 404
    assert client.post("/studio/full/events", json=_EVENT, headers=auth).status_code == 404
    assert client.get("/studio/full/access", headers=auth).status_code == 404
    actor = full.Actor(uuid4(), uuid4(), "digest")
    with pytest.raises(HTTPException) as closed:
        full.require_full_studio(actor)
    assert closed.value.status_code == 404
    assert no_db == []


@pytest.mark.parametrize("flag", ["1", "true"])
def test_enabled_gate_reaches_actor_and_database(app, no_db, monkeypatch, flag):
    monkeypatch.setenv("LEAF_RUNTIME_ENV", "production")
    monkeypatch.setenv("LEAF_STUDIO_FULL_ENABLED", flag)
    client = TestClient(app)
    with pytest.raises(_Reached, match="identity"):
        client.post("/studio/full/activate", json={}, headers={"Authorization": "Bearer t"})
    app.dependency_overrides[full._actor] = lambda: full.Actor(uuid4(), uuid4(), "digest")
    with pytest.raises(_Reached, match="database"):
        client.post("/studio/full/activate", json={})
    assert len(no_db) == 2

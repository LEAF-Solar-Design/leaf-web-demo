"""Full Studio access uses the live identity seam and tenant-local trial rows."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException

from leaf_platform import db, deps, studio_full as full


ROOT = "/api/studio/full"
AUTH = {"Authorization": "Bearer signed-in"}


@pytest.fixture
def identity(monkeypatch):
    binding = SimpleNamespace(platform_tenant_id=uuid4(), platform_user_id=uuid4(),
                              binding_id=uuid4())

    def verified(authorization):
        assert authorization == AUTH["Authorization"]
        return binding

    monkeypatch.setattr(deps, "auth_live", lambda: True)
    monkeypatch.setattr(deps, "_verified_identity", verified)
    return binding


def test_only_verified_account_can_start_trial(client, identity, monkeypatch):
    headers = {"X-Actor-Binding-Id": str(identity.binding_id),
               "X-Org-Id": str(identity.platform_tenant_id)}
    assert client.get(ROOT + "/access", headers=headers).status_code == 401
    assert client.post(ROOT + "/activate", headers={"X-Guest-Session": "guest"},
                       json={}).status_code == 401
    assert client.post(ROOT + "/activate", headers=AUTH,
                       json={"plan": "studio_usage"}).status_code == 422
    event = {"event": "paid", "reason": "manual", "request_id": str(uuid4())}
    assert client.post(ROOT + "/events", headers=AUTH, json=event).status_code == 422
    event.update(event="shown", message="never collect this")
    assert client.post(ROOT + "/events", headers=AUTH, json=event).status_code == 422
    monkeypatch.setattr(deps, "auth_live", lambda: False)
    assert client.post(ROOT + "/activate", headers={**headers, **AUTH},
                       json={}).status_code == 401


def test_actor_follows_user_and_tenant_not_binding(client, identity, monkeypatch):
    observed = []

    def read(cur, actor):
        observed.append(actor)
        return full.Access(status="eligible", expires_at=None, dismissed_until=None)

    from contextlib import nullcontext

    monkeypatch.setattr(db, "cursor", nullcontext)
    monkeypatch.setattr(full, "_access", read)
    for change in ({}, {"binding_id": uuid4()}, {"platform_user_id": uuid4()},
                   {"platform_tenant_id": uuid4()}):
        vars(identity).update(change)
        result = client.get(ROOT + "/access", headers={**AUTH, "X-Org-Id": str(uuid4())})
        assert result.status_code == 200
        assert result.headers["cache-control"] == "private, no-store"
        assert observed[-1].org_id == identity.platform_tenant_id
    assert observed[0].subject_digest == observed[1].subject_digest
    assert len({a.subject_digest for a in observed}) == 3


def test_activation_is_atomic_and_expiry_is_final(make_org, client, identity):
    identity.platform_tenant_id = make_org().org_id
    user = identity.platform_user_id
    assert client.get(ROOT + "/access", headers=AUTH).json()["status"] == "eligible"

    def start(_):
        return client.post(ROOT + "/activate", json={}, headers=AUTH).json()

    with ThreadPoolExecutor(max_workers=2) as pool:
        a, b = pool.map(start, range(2))
    assert a == b and a["status"] == "trial"
    remaining = datetime.fromisoformat(a["expires_at"]) - datetime.now(timezone.utc)
    assert timedelta(days=13, hours=23) < remaining <= timedelta(days=14, minutes=1)
    identity.platform_user_id = uuid4()
    assert client.get(ROOT + "/access", headers=AUTH).json()["status"] == "eligible"
    identity.platform_user_id = user
    with db.cursor() as cur:
        assert cur.execute("SELECT * FROM studio_accounts WHERE org_id=%s",
                           (identity.platform_tenant_id,)).fetchone() is None
        cur.execute("UPDATE studio_full_access SET started_at=now()-interval '14 days' "
                    "WHERE org_id=%s", (identity.platform_tenant_id,))
    assert start(0)["status"] == "expired"
    assert client.get(ROOT + "/access", headers=AUTH).json()["status"] == "expired"


def test_dismissal_deduplicates_and_preserves_free_access(client, make_org, identity):
    identity.platform_tenant_id = make_org().org_id
    event = {"event": "irrelevant", "reason": "workflow", "request_id": str(uuid4())}
    for _ in range(2):
        assert client.post(ROOT + "/events", json=event, headers=AUTH).json() == {"accepted": True}
    access = client.get(ROOT + "/access", headers=AUTH).json()
    assert access["status"] == "eligible" and access["dismissed_until"]
    with db.cursor() as cur:
        rows = cur.execute(
            "SELECT * FROM studio_full_events JOIN studio_full_access USING (subject_digest) "
            "WHERE org_id=%s", (identity.platform_tenant_id,),
        ).fetchall()
        assert len(rows) == 1
        assert rows[0]["dismissed_until"] == rows[0]["occurred_at"] + timedelta(days=14)
        assert rows[0]["request_digest"] != event["request_id"]


def test_conversion_requires_workspace_payment(client, make_org, identity):
    org = identity.platform_tenant_id = make_org().org_id
    assert client.post(ROOT + "/activate", json={}, headers=AUTH).json()["status"] == "trial"
    with db.cursor() as cur:
        cur.execute("INSERT INTO studio_accounts(org_id,plan,status) "
                    "VALUES (%s,'studio_usage','active')", (org,))
    assert client.get(ROOT + "/access", headers=AUTH).json()["status"] == "paid"
    with db.cursor() as cur:
        sql = "SELECT conversion_observed_at FROM studio_full_access WHERE org_id=%s"
        assert cur.execute(sql, (org,)).fetchone()["conversion_observed_at"] is None
        cur.execute("UPDATE studio_accounts SET subscription_paid_count=1 WHERE org_id=%s", (org,))
    assert client.get(ROOT + "/access", headers=AUTH).json()["status"] == "paid"
    with db.cursor() as cur:
        assert cur.execute(sql, (org,)).fetchone()["conversion_observed_at"] is not None
        cur.execute("UPDATE studio_accounts SET status='past_due' WHERE org_id=%s", (org,))
    assert client.get(ROOT + "/access", headers=AUTH).json()["status"] == "unavailable"


def test_offboard_purges_grant_and_events_without_recreation(client, make_org, identity):
    from leaf_platform.offboard import _delete_identity

    org = identity.platform_tenant_id = make_org().org_id
    event = {"event": "preview", "reason": "manual", "request_id": str(uuid4())}
    assert client.post(ROOT + "/events", headers=AUTH, json=event).status_code == 200
    with db.cursor() as cur:
        cur.execute("UPDATE orgs SET status='offboarding' WHERE org_id=%s", (org,))
        key = cur.execute("SELECT subject_digest FROM studio_full_access WHERE org_id=%s",
                          (org,)).fetchone()["subject_digest"]
        _delete_identity(cur, {"org_id": org})
        assert cur.execute("SELECT 1 FROM studio_full_events WHERE subject_digest=%s",
                           (key,)).fetchone() is None
    assert client.post(ROOT + "/activate", json={}, headers=AUTH).status_code == 403
    assert client.post(ROOT + "/events", json=event, headers=AUTH).status_code == 403


def test_advanced_gate_only_admits_current_entitlements(monkeypatch):
    actor = full.Actor(uuid4(), uuid4(), "a" * 64)
    for status in ("trial", "paid", "expired", "unavailable", "eligible"):
        state = full.Access(status=status, expires_at=None, dismissed_until=None)
        monkeypatch.setattr(full, "access", lambda _: state)
        if status in ("trial", "paid"):
            assert full.require_full_studio(actor) == actor
        else:
            with pytest.raises(HTTPException) as error:
                full.require_full_studio(actor)
            assert error.value.status_code == 403

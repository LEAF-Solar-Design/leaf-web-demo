from __future__ import annotations

import hashlib
import json
from types import SimpleNamespace

import pytest

import customization_service
import session_store
from customization_models import ChangeState
from customization_service import CUSTOMIZATION_ERROR_MESSAGES
from test_customization_async_stage import queued
from test_customization_stage_recovery import live_turn, recovery  # noqa: F401 (fixtures)
from test_customization_stage_recovery import (
    ALICE, BASE, DESCRIPTION, WORKSPACE, _assert_refusal, _key, _recover, _reserve, _snapshot,
)


@pytest.fixture
def stage_recovery(recovery, monkeypatch):
    monkeypatch.setenv("LEAF_STUDIO_PLAN_MODE", "off")
    monkeypatch.setenv("LEAF_TELEMETRY_DISABLED", "1")
    monkeypatch.delenv("LEAF_STAGE_GRANT_TTL_S", raising=False)
    monkeypatch.setattr(
        recovery.service, "_authority",
        lambda: SimpleNamespace(authorize_stage=lambda **_kwargs: None),
    )
    monkeypatch.setattr(
        recovery.service, "_release",
        lambda: SimpleNamespace(release_id="release-a", workspace_contract_sha256=WORKSPACE),
    )
    monkeypatch.setattr(customization_service, "_harness_misconfigured", lambda: False)
    monkeypatch.setattr(
        recovery.service, "_harness_stage",
        lambda *_args, **_kwargs: pytest.fail("stage admission called the harness"),
    )
    monkeypatch.setattr(customization_service, "_ensure_bare_repo", lambda _tenant: object())
    monkeypatch.setattr(customization_service, "_git", lambda *_args: BASE)
    monkeypatch.setattr(customization_service.author_quota, "enforce", lambda *_args, **_kwargs: None)
    return recovery


def _next_turn(authority):
    session_id, _ = authority
    session_store.end_turn(*authority)
    turn_id = _key()
    assert session_store.try_begin_turn(session_id, turn_id, 60, tier="hosted_pro", subject=ALICE)
    return session_id, turn_id


def _stage(recovery, key, authority, *, description=DESCRIPTION):
    session_id, turn_id = authority
    return recovery.client.post(
        "/api/author/stage",
        json={"description": description, "mode": "build", "idempotency_key": key},
        headers={"X-Authority-Session-Id": session_id, "X-Authority-Turn-Id": turn_id},
    )


def _get_change(recovery, change_set_id):
    return recovery.store.get_change_set(tenant_id=str(recovery.tenant), change_set_id=change_set_id)


def _accept_stage(recovery, key, authority):
    response = _stage(recovery, key, authority)
    assert response.status_code == 202, response.text
    assert response.json()["status"] == "queued"
    return _get_change(recovery, response.json()["change_set_id"])


def _fail_stage(recovery, change):
    owner = "retry-test-worker"
    claimed = recovery.store.claim_stage(owner=owner, lease_seconds=30)
    assert claimed and claimed.change_set_id == change.change_set_id
    failed = recovery.store.fail_stage_claim(
        tenant_id=change.tenant_id, change_set_id=change.change_set_id,
        owner=owner, reason_code="author_job_failed", retryable=False,
    )
    assert failed and failed.state is ChangeState.FAILED
    return failed


def test_new_turn_retries_failed_build(stage_recovery, live_turn):
    key = _key()
    first = _accept_stage(stage_recovery, key, live_turn)
    assert first.idempotency_key.startswith("author-stage:")
    failed = _fail_stage(stage_recovery, first)

    next_turn = _next_turn(live_turn)
    retry = _accept_stage(stage_recovery, key, next_turn)
    assert retry.change_set_id != failed.change_set_id
    assert retry.idempotency_key.startswith("after-failed:")
    assert (retry.authority_session_id, retry.authority_turn_id) == next_turn
    assert _get_change(stage_recovery, failed.change_set_id) == failed

    before = _snapshot(stage_recovery.store)
    assert _accept_stage(stage_recovery, key, next_turn) == retry
    recovered = _recover(stage_recovery, key)
    assert recovered.status_code == 200, recovered.text
    assert recovered.json()["status"] == "found"
    assert recovered.json()["job"]["change_set_id"] == retry.change_set_id
    assert _snapshot(stage_recovery.store) == before


def test_same_turn_replays_failed_build(stage_recovery, live_turn):
    failed = _reserve(stage_recovery, state=ChangeState.FAILED, authority=live_turn)
    before = _snapshot(stage_recovery.store)

    response = _stage(stage_recovery, failed.idempotency_key, live_turn)

    assert response.status_code == 202, response.text
    assert response.json()["status"] == "failed"
    assert response.json()["change_set_id"] == failed.change_set_id
    assert _snapshot(stage_recovery.store) == before


def test_new_turn_refuses_non_failed_replay_with_specific_message(stage_recovery, live_turn):
    prior = _reserve(stage_recovery, authority=live_turn)
    next_turn = _next_turn(live_turn)
    before = _snapshot(stage_recovery.store)

    response = _stage(stage_recovery, prior.idempotency_key, next_turn)

    _assert_refusal(response, 409, "idempotency_replay")
    message = CUSTOMIZATION_ERROR_MESSAGES["idempotency_replay"]
    assert message == (
        "This build request matches an earlier one that is still running or used different details. "
        "Open the existing build, or ask for the build again in different words."
    )
    assert response.json()["error"]["message"] == message
    assert _snapshot(stage_recovery.store) == before


def test_new_turn_refuses_changed_description_after_failure(stage_recovery, live_turn):
    key = _key()
    _fail_stage(stage_recovery, _accept_stage(stage_recovery, key, live_turn))
    next_turn = _next_turn(live_turn)
    before = _snapshot(stage_recovery.store)

    response = _stage(stage_recovery, key, next_turn, description="author a different tool")

    _assert_refusal(response, 409, "idempotency_replay")
    assert _snapshot(stage_recovery.store) == before


def test_author_route_retries_failed_build_and_logs_refusal(stage_recovery, live_turn, caplog):
    key = _key()

    def post_author(authority):
        session_id, turn_id = authority
        return stage_recovery.client.post(
            "/api/author", json={"description": DESCRIPTION, "mode": "build"},
            headers={"Idempotency-Key": key, "X-Authority-Session-Id": session_id,
                     "X-Authority-Turn-Id": turn_id},
        )

    first = post_author(live_turn)
    assert first.status_code == 202, first.text
    assert first.json()["status"] == "queued"
    failed = _fail_stage(stage_recovery, _get_change(stage_recovery, first.json()["change_set_id"]))

    next_turn = _next_turn(live_turn)
    retry = post_author(next_turn)
    assert retry.status_code == 202, retry.text
    assert retry.json()["status"] == "queued"
    assert retry.json()["change_set_id"] != failed.change_set_id

    _assert_refusal(post_author(_next_turn(next_turn)), 409, "idempotency_replay")
    assert (
        "customization_refused: code=idempotency_replay detail=idempotency_request_mismatch "
        "exception_type=None route=author"
    ) in caplog.messages
    assert key not in caplog.text


def test_new_turn_retries_after_two_failures(stage_recovery, live_turn):
    first = _reserve(stage_recovery, state=ChangeState.FAILED, authority=live_turn)
    key = first.idempotency_key
    second_turn = _next_turn(live_turn)
    second = _fail_stage(stage_recovery, _accept_stage(stage_recovery, key, second_turn))

    third_turn = _next_turn(second_turn)
    third = _accept_stage(stage_recovery, key, third_turn)

    assert len({first.change_set_id, second.change_set_id, third.change_set_id}) == 3
    assert third.idempotency_key.startswith("after-failed:")
    assert third.idempotency_key != second.idempotency_key
    assert third.authority_turn_id == third_turn[1]
    assert _get_change(stage_recovery, first.change_set_id) == first
    assert _get_change(stage_recovery, second.change_set_id) == second


def test_retry_refuses_a_successor_owned_by_another_subject(stage_recovery, live_turn, caplog):
    first = _reserve(stage_recovery, state=ChangeState.FAILED, authority=live_turn)
    key = first.idempotency_key
    successor_key = "after-failed:" + hashlib.sha256(
        json.dumps([key, first.change_set_id], separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    successor = queued(stage_recovery.store, tenant=first.tenant_id, key=successor_key)
    assert successor.author_subject != first.author_subject
    _fail_stage(stage_recovery, successor)
    next_turn = _next_turn(live_turn)
    before = _snapshot(stage_recovery.store)

    response = _stage(stage_recovery, key, next_turn)

    _assert_refusal(response, 409, "idempotency_replay")
    assert _snapshot(stage_recovery.store) == before
    assert (
        "customization_refused: code=idempotency_replay detail=idempotency_subject_mismatch "
        "exception_type=None route=author_stage"
    ) in caplog.messages
    assert key not in caplog.text
    assert successor_key not in caplog.text


@pytest.mark.parametrize("authority", [(None, None), ("session-a", None), (None, "turn-a")])
def test_failed_retry_key_stays_unchanged_without_full_authority(recovery, authority):
    failed = _reserve(recovery, state=ChangeState.FAILED)
    assert recovery.service._failed_retry_key(
        failed.tenant_id, failed.idempotency_key, failed.author_subject, *authority,
        request_fingerprint=failed.request_fingerprint, graph_input=failed.request_graph_input,
    ) == failed.idempotency_key

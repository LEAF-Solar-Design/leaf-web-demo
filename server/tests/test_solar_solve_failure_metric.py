"""CloudWatch EMF failure metric tests for project Solve refusals and failures."""
from __future__ import annotations

import json
import logging
from types import SimpleNamespace
from uuid import uuid4

import pytest

import emf_metrics
import leaf_cloud_client as cloud
import solar_project_jobs as service
import solar_project_solve as solve
from leaf_cloud_grants import CloudError
from solar_design_graph import GraphValidationError
from test_w1c_solve_proposal import (  # noqa: F401 - pytest fixtures
    admitted,
    case,
    graph,
    graph_fixture,
    world,
)


@pytest.fixture
def emf_docs(monkeypatch):
    docs = []
    monkeypatch.setattr(emf_metrics, "_DISABLED", False)
    monkeypatch.setattr(emf_metrics, "_write", docs.append)
    return docs


def _solve_docs(docs):
    return [doc for doc in docs if "SolarSolveFailure" in doc]


def test_emit_solar_solve_failure_emf_shape_and_low_cardinality(monkeypatch, emf_docs):
    monkeypatch.setenv("LEAF_METRICS_ENVIRONMENT", "production")
    emf_metrics.emit_solar_solve_failure("cloud_upstream_failure")
    emf_metrics.emit_solar_solve_failure("CLOUD_AUTH_MISSING")
    emf_metrics.emit_solar_solve_failure("timeout")

    emitted = _solve_docs(emf_docs)
    assert len(emitted) == 3
    for doc, expected in zip(emitted, ("CLOUD_UPSTREAM_FAILURE", "CLOUD_AUTH_MISSING", "TIMEOUT")):
        directives = doc["_aws"]["CloudWatchMetrics"]
        assert directives == [{
            "Namespace": "Leaf/Platform/APS",
            "Dimensions": [["environment", "reason_code"]],
            "Metrics": [{"Name": "SolarSolveFailure", "Unit": "Count"}],
        }]
        assert doc["environment"] == "production"
        assert doc["reason_code"] == expected
        assert doc["SolarSolveFailure"] == 1
        assert set(doc) == {"_aws", "environment", "reason_code", "SolarSolveFailure"}

    # High-cardinality or arbitrary inputs clamp to OTHER and never appear in the payload.
    emf_docs.clear()
    hostile_inputs = [
        str(uuid4()),
        "https://api.leafdesign.ai/api/ml/",
        "tenant:acme/project:123",
        "",
        None,
        12345,
    ]
    for raw in hostile_inputs:
        emf_metrics.emit_solar_solve_failure(raw)
    for doc, raw in zip(_solve_docs(emf_docs), hostile_inputs):
        assert doc["reason_code"] == "OTHER"
        serialized = json.dumps(doc)
        if isinstance(raw, str) and raw:
            assert raw not in serialized


def test_emit_solar_solve_failure_respects_disabled_and_environment_clamping(monkeypatch, emf_docs):
    monkeypatch.delenv("LEAF_METRICS_ENVIRONMENT", raising=False)
    emf_metrics.emit_solar_solve_failure("CLOUD_UPSTREAM_FAILURE")
    assert _solve_docs(emf_docs)[-1]["environment"] == "unset"

    monkeypatch.setenv("LEAF_METRICS_ENVIRONMENT", "bogus-env")
    emf_metrics.emit_solar_solve_failure("CLOUD_UPSTREAM_FAILURE")
    assert _solve_docs(emf_docs)[-1]["environment"] == "other"

    monkeypatch.setattr(emf_metrics, "_DISABLED", True)
    before = len(emf_docs)
    emf_metrics.emit_solar_solve_failure("CLOUD_UPSTREAM_FAILURE")
    assert len(emf_docs) == before


def test_emit_solar_solve_failure_swallows_sink_error_with_debug_log(monkeypatch, caplog):
    monkeypatch.setattr(emf_metrics, "_DISABLED", False)

    def broken(*_args, **_kwargs):
        raise OSError("stderr unavailable")

    monkeypatch.setattr(emf_metrics, "_emit", broken)
    with caplog.at_level(logging.DEBUG, logger=emf_metrics.__name__):
        emf_metrics.emit_solar_solve_failure("CLOUD_UPSTREAM_FAILURE")
    assert "emit_solar_solve_failure failed: OSError" in caplog.text


@pytest.mark.parametrize("exc,expected_code", [
    (CloudError("cloud_upstream_failure", 502), "CLOUD_UPSTREAM_FAILURE"),
    (CloudError("cloud_auth_missing", 401), "CLOUD_AUTH_MISSING"),
    (CloudError("cloud_tenant_unauthorized", 403), "CLOUD_TENANT_UNAUTHORIZED"),
    (CloudError("CLOUD_REQUEST_REJECTED", 400), "CLOUD_REQUEST_REJECTED"),
    (CloudError("cloud_response_invalid", 502), "CLOUD_RESPONSE_INVALID"),
    (CloudError("solve_outcome_unknown", 502), "SOLVE_OUTCOME_UNKNOWN"),
    (TimeoutError("solver timed out"), "TIMEOUT"),
])
def test_solve_refusal_emits_one_metric_with_right_code(world, monkeypatch, emf_docs, exc, expected_code):
    monkeypatch.setenv("LEAF_METRICS_ENVIRONMENT", "staging")
    if isinstance(exc, TimeoutError):
        monkeypatch.setattr(cloud, "resolve_grant", lambda *_args: (_ for _ in ()).throw(exc))
    else:
        monkeypatch.setattr(cloud, "post_stringer", lambda *_args, **_kwargs: (_ for _ in ()).throw(exc))

    with pytest.raises(type(exc)):
        solve.prepare_job(world.row, world.guard)

    emitted = _solve_docs(emf_docs)
    assert len(emitted) == 1
    doc = emitted[0]
    assert doc["environment"] == "staging"
    assert doc["reason_code"] == expected_code
    assert doc["SolarSolveFailure"] == 1
    serialized = json.dumps(doc)
    assert str(world.s.org) not in serialized
    assert str(world.s.project) not in serialized
    assert cloud.SOLVER_URL not in serialized


def test_solve_async_poll_timeout_emits_one_timeout_metric(monkeypatch, emf_docs):
    monkeypatch.setenv("LEAF_METRICS_ENVIRONMENT", "production")
    result = solve._async_response(
        store=SimpleNamespace(),
        scope=SimpleNamespace(job_id=uuid4()),
        lease=SimpleNamespace(),
        request=SimpleNamespace(),
        grant=SimpleNamespace(),
        guard=SimpleNamespace(lost=False),
        deadline=0.0,
    )
    assert result is None
    emitted = _solve_docs(emf_docs)
    assert len(emitted) == 1
    assert emitted[0]["environment"] == "production"
    assert emitted[0]["reason_code"] == "TIMEOUT"
    assert emitted[0]["SolarSolveFailure"] == 1


def test_solve_success_and_lost_lease_emit_no_failure_metric(world, monkeypatch, emf_docs):
    result = solve.prepare_job(world.row, world.guard)
    assert result["schema"] == solve.RESULT_SCHEMA
    assert _solve_docs(emf_docs) == []

    world.guard.lost = True
    monkeypatch.setattr(cloud, "resolve_grant",
                        lambda *_args: (_ for _ in ()).throw(CloudError("cloud_auth_missing", 401)))
    world.store.exchange = None
    with pytest.raises(CloudError):
        solve.prepare_job(world.row, world.guard)
    assert _solve_docs(emf_docs) == []


def test_split_solve_refusal_emits_exactly_once(world, monkeypatch, emf_docs):
    def fake_split(*_args, **_kwargs):
        raise CloudError("cloud_upstream_failure", 502)

    monkeypatch.setattr(solve, "_prepare_split", fake_split)
    original_plan = solve._plan
    monkeypatch.setattr(solve, "_plan", lambda job, ctx: {**original_plan(job, ctx), "split_binding": {"pieces": []}})
    with pytest.raises(CloudError):
        solve.prepare_job(world.row, world.guard)
    emitted = _solve_docs(emf_docs)
    assert len(emitted) == 1
    assert emitted[0]["reason_code"] == "CLOUD_UPSTREAM_FAILURE"


def test_metric_emission_failure_never_changes_solve_outcome(world, monkeypatch, caplog):
    def boom(_reason_code):
        raise RuntimeError("metric sink exploded")

    monkeypatch.setattr(emf_metrics, "emit_solar_solve_failure", boom)
    monkeypatch.setattr(cloud, "post_stringer",
                        lambda *_args, **_kwargs: (_ for _ in ()).throw(CloudError("cloud_upstream_failure", 502)))

    recorded = []
    fake_jobs = SimpleNamespace(
        claim_project_graph_job=lambda owner, *, tool_name, lease_seconds: world.row,
        heartbeat_project_graph_job=lambda *args, **kwargs: True,
        fail_project_graph_job=lambda job_id, owner, attempt, error: recorded.append(error) or "failed",
    )
    monkeypatch.setattr(service, "_jobs", lambda: fake_jobs)

    with caplog.at_level(logging.DEBUG, logger=solve.__name__):
        ran = service.run_once("sender", tool_name=solve.TOOL_NAME)

    assert ran is True
    assert world.store.exchange["state"] == "refused"
    assert world.store.exchange["refusal_code"] == "cloud_upstream_failure"
    assert len(recorded) == 1
    assert recorded[0]["error_code"] == "GRAPH_JOB_FAILED"
    assert recorded[0]["reason_code"] == "CLOUD_UPSTREAM_FAILURE"
    assert "solar_solve_failure metric emission failed: RuntimeError" in caplog.text


def test_split_assembly_refusal_emits_invalid_final_grid_order(world, monkeypatch, emf_docs):
    monkeypatch.setattr(solve, "_prepare_split",
                        lambda *_args, **_kwargs: (_ for _ in ()).throw(
                            GraphValidationError("INVALID_FINAL_GRID_ORDER", "split.coverage")))
    original_plan = solve._plan
    monkeypatch.setattr(solve, "_plan", lambda job, ctx: {**original_plan(job, ctx), "split_binding": {"pieces": []}})
    with pytest.raises(GraphValidationError):
        solve.prepare_job(world.row, world.guard)
    emitted = _solve_docs(emf_docs)
    assert len(emitted) == 1
    assert emitted[0]["reason_code"] == "INVALID_FINAL_GRID_ORDER"

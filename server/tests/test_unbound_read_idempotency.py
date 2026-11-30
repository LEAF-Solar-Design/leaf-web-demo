"""RC-C02: a repeated unbound read with the same client key returns the same job.

An unbound read (no X-Project-Id, no solve or proposal scope) has no unique
index on (tenant, NULL project, key), so before this change two submissions
with the same Idempotency-Key created two jobs. Keyed unbound reads now dedupe
per tenant; unkeyed runs and writes keep their original path.

Run:  cd server && python -m pytest tests/test_unbound_read_idempotency.py -q
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

SERVER_DIR = Path(__file__).resolve().parent.parent
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

READ_TOOL = {"name": "count-by-layer", "capabilities": ["drawing.read"]}
WRITE_TOOL = {"name": "delete-marked-panel", "capabilities": ["drawing.write"]}


class _Inert:
    """Executor double that records submissions and never runs them."""

    def __init__(self):
        self.calls = []

    def submit(self, fn, *a, **k):
        self.calls.append((fn, a, k))
        return None


@pytest.fixture
def jobs_env(monkeypatch, tmp_path):
    import jobs
    monkeypatch.delenv("LEAF_JOBS_STORE", raising=False)
    monkeypatch.setattr(jobs, "DB_PATH", tmp_path / "unbound-idem.db")
    monkeypatch.setattr(jobs, "_conn", None)
    monkeypatch.setattr(jobs, "_reaper_started", True)
    fast, slow = _Inert(), _Inert()
    monkeypatch.setattr(jobs, "_executors", {jobs.LANE_FAST: fast, jobs.LANE_SLOW: slow})
    monkeypatch.setattr(jobs.platform_link, "on_submit", lambda *a, **k: None)
    yield jobs, fast, slow
    jobs.reset_connection()


def _rows_for_key(jobs, tenant, key):
    return jobs._query(
        "SELECT job_id FROM jobs WHERE tenant_id = ? AND project_id IS NULL AND idempotency_key = ?",
        (tenant, key))


def test_same_key_same_input_returns_the_same_job_and_one_row(jobs_env):
    jobs, _fast, _slow = jobs_env
    j1 = jobs.submit_job("t", READ_TOOL, {}, "rooftop_demo", aps_live=False, idempotency_key="k1")
    j2 = jobs.submit_job("t", READ_TOOL, {}, "rooftop_demo", aps_live=False, idempotency_key="k1")
    assert j2 == j1
    assert len(_rows_for_key(jobs, "t", "k1")) == 1


def test_same_key_different_input_is_rejected(jobs_env):
    jobs, _fast, _slow = jobs_env
    jobs.submit_job("t", READ_TOOL, {"layer": "A"}, "rooftop_demo", aps_live=False,
                    idempotency_key="k1")
    with pytest.raises(ValueError, match="different run input"):
        jobs.submit_job("t", READ_TOOL, {"layer": "B"}, "rooftop_demo", aps_live=False,
                        idempotency_key="k1")
    with pytest.raises(ValueError, match="different run input"):
        jobs.submit_job("t", READ_TOOL, {"layer": "A"}, "rooftop_demo", aps_live=False,
                        dwg_version=2, idempotency_key="k1")
    assert len(_rows_for_key(jobs, "t", "k1")) == 1


def test_different_keys_create_different_jobs(jobs_env):
    jobs, _fast, _slow = jobs_env
    j1 = jobs.submit_job("t", READ_TOOL, {}, "rooftop_demo", aps_live=False, idempotency_key="k1")
    j2 = jobs.submit_job("t", READ_TOOL, {}, "rooftop_demo", aps_live=False, idempotency_key="k2")
    assert j1 != j2


def test_unkeyed_reads_are_not_deduplicated(jobs_env):
    jobs, _fast, _slow = jobs_env
    j1 = jobs.submit_job("t", READ_TOOL, {}, "rooftop_demo", aps_live=False)
    j2 = jobs.submit_job("t", READ_TOOL, {}, "rooftop_demo", aps_live=False)
    assert j1 != j2


def test_key_scope_is_per_tenant(jobs_env):
    jobs, _fast, _slow = jobs_env
    j1 = jobs.submit_job("t1", READ_TOOL, {}, "rooftop_demo", aps_live=False, idempotency_key="k1")
    j2 = jobs.submit_job("t2", READ_TOOL, {}, "rooftop_demo", aps_live=False, idempotency_key="k1")
    assert j1 != j2
    assert len(_rows_for_key(jobs, "t1", "k1")) == 1
    assert len(_rows_for_key(jobs, "t2", "k1")) == 1


def test_unbound_keyed_writes_keep_the_original_path(jobs_env):
    jobs, _fast, _slow = jobs_env
    params = {"drawing_id": "rooftop_demo", "handle": "1A", "layer": "PANELS"}
    j1 = jobs.submit_job("t", WRITE_TOOL, params, "rooftop_demo", aps_live=False,
                         idempotency_key="w1")
    j2 = jobs.submit_job("t", WRITE_TOOL, params, "rooftop_demo", aps_live=False,
                         idempotency_key="w1")
    assert j1 != j2


def test_executor_is_submitted_once_for_a_repeated_keyed_read(jobs_env):
    jobs, fast, slow = jobs_env
    j1 = jobs.submit_job("t", READ_TOOL, {}, "rooftop_demo", aps_live=False, idempotency_key="k1")
    jobs.submit_job("t", READ_TOOL, {}, "rooftop_demo", aps_live=False, idempotency_key="k1")
    calls = fast.calls + slow.calls
    assert len(calls) == 1
    assert calls[0][1][0] == j1

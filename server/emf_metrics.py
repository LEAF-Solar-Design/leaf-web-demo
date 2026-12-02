"""APS domain metrics via CloudWatch EMF (Embedded Metric Format).

WHY EMF and not a scrape or PutMetricData:
  - The broker runs as an ephemeral Fargate task behind the ALB; there are
    multiple platform tasks and the ledger files (broker_ledger.jsonl, jobs.db)
    are per-task and disappear with the task. A file-scrape sidecar is invalid.
  - EMF needs no AWS SDK and no network call: we print ONE JSON line to stderr,
    the ECS awslogs driver ships it to CloudWatch Logs, and CloudWatch extracts
    the metrics automatically. Zero added dependency, zero added latency, and it
    survives task churn because the metric leaves the container as a log line.

CONTRACT (owned by the unified-observability plane; see CONTRACT.md):
  Namespace  : Leaf/Platform/APS
  Metrics    : BrokerRun (Count), EngineSeconds (Seconds), UsdEst (None),
               JobTerminal (Count), ApprovalGiveBackFailed (Count),
               SubmitLatency (Milliseconds).
  Each metric is published EXACTLY ONCE per emit, under the single dimension set
  its CloudWatch consumer uses (a metric published under two dimension sets would
  double when summed across them):
    BrokerRun    -> {aps_live, status}   (per-status run counts / failure alarms)
    EngineSeconds-> {aps_live}           (avg engine seconds on live runs)
    UsdEst       -> {aps_live}           (daily cost-cap alarm sums live spend)
    JobTerminal  -> {status}             (job outcome counts)
    ApprovalGiveBackFailed -> {reason}   (an approval was consumed by a turn
                                          that never ran and could NOT be
                                          returned — the user's single approval
                                          is destroyed. Alarm on ANY value > 0.)
    SubmitLatency-> {environment, aps_live}
                                         (POST /api/run submit cost. `environment`
                                          is here and NOWHERE ELSE in this module
                                          on purpose: this namespace is shared by
                                          staging and production, so without it an
                                          alarm cannot tell which deployment it is
                                          watching. See _metrics_environment().
                                          ALARM: p99 > 200ms sustained — see the
                                          emitter's docstring.)
  Dimensions are LOW-CARDINALITY ONLY. tenant_id, tool, engine_op, aps_endpoint,
  event_key, execution_path, and job_id are LOG FIELDS, never dimensions.

  `status` is CLAMPED to a bounded allowlist before it becomes a dimension: the
  broker copies a tool-returned envelope's error_code into the ledger status
  verbatim (broker.py), so an arbitrary tool could otherwise make `status` an
  unbounded metric dimension. Any value outside the allowlist becomes "other";
  the raw value is preserved as the status_raw log field.

SAFETY: every public function is best-effort and NEVER raises into the caller.
  The call sites live in broker/job `finally`/terminal paths, so even the
  fallback stderr write is wrapped: nothing here may escape.

Only first-party (server/) imports; the broker image declares no boto3 / SDK.
"""

from __future__ import annotations

import json
import logging
import math
import os
import sys
import time
from typing import Any, Dict, List, Optional

_LOG = logging.getLogger(__name__)

NAMESPACE = "Leaf/Platform/APS"

_DISABLED = os.environ.get("APS_EMF_DISABLED", "") == "1"

# Bounded status allowlist for the BrokerRun `status` dimension. Built from the
# frozen ErrorCode enum plus the non-error terminals; a guarded import keeps this
# in sync with envelopes.py and falls back to a hardcoded copy off the hot path.
try:  # pragma: no cover - envelopes is a sibling module, always importable in server/
    from envelopes import ErrorCode as _EC

    _ENUM = tuple(getattr(_EC, "ALL", ()))
except Exception:  # pragma: no cover - defensive fallback, never expected
    _ENUM = (
        "UNKNOWN_TOOL", "BAD_PARAMS", "APS_UNAVAILABLE", "BROKER_UNREACHABLE",
        "WORKITEM_FAILED", "TIMEOUT", "TENANT_DISABLED", "GRANT_REQUIRED",
        "ENTITLEMENT_REQUIRED", "quota_exceeded", "INTERNAL", "turn_in_progress",
        "session_not_found", "llm_quota_exhausted", "llm_rate_limited",
        "confirmation_expired",
    )
STATUS_ALLOW = frozenset(_ENUM) | {"ok", "unknown", "error"}
JOB_STATUS_ALLOW = frozenset({"complete", "failed", "unknown"})

# Bounded allowlist for the `environment` dimension, same discipline as
# STATUS_ALLOW: the value reaches CloudWatch as a dimension, so a typo in a task
# definition must not be able to mint an unbounded series. Adding a deployment is
# a one-line change here.
ENVIRONMENT_ALLOW = frozenset({"production", "staging", "unset"})


def _metrics_environment() -> str:
    """Which deployment this process belongs to, as a metric dimension value.

    WHY THIS EXISTS: `Leaf/Platform/APS` is ONE namespace shared by staging and
    production in the same account and region, and no directive carried an
    environment dimension. Measured 2026-07-27: every `aps_live="true"` BrokerRun
    datapoint in the account came from STAGING, while the production-named alarms
    scoped to `aps_live="true"` read them as production. An alarm could not tell
    the two apart, so its name was the only thing asserting what it watched.

    WHY ITS OWN VARIABLE, and not `LEAF_RUNTIME_ENV`. That variable selects the
    fail-closed production posture (broker.py::validate_runtime_safety); it does
    not name the deployment, and it is not even consistent within one. Measured
    live 2026-07-27:

        staging   leaf-platform-app:81                    LEAF_RUNTIME_ENV=staging
        staging   leaf-platform-broker:31                 LEAF_RUNTIME_ENV=production
        production leaf-automation-production-platform:69 app    -> ABSENT
        production leaf-automation-production-platform:69 broker -> production

    Two independent reasons it cannot serve as the dimension. It disagrees
    across containers of the SAME deployment (staging's app says staging, its
    broker says production). And on the production APP -- the one container that
    emits SubmitLatency, since jobs.py runs there -- it is not set at all, so
    reading it would yield the empty string in production while yielding a real
    value in staging. That is the worst shape available: it looks correct in the
    environment you test and is blank in the one you page on.

    Read per emit, not pinned at import, so a process that sets the variable
    after this module loads cannot publish under a stale value.

    UNSET PUBLISHES "unset", it does not drop the dimension. A missing dimension
    would make the whole series invisible to an environment-scoped alarm with no
    symptom anywhere — a metric that silently stops being watched. "unset" stays
    visible and is itself alarmable. An out-of-allowlist value becomes "other"
    for the same reason: visible, bounded, not silent.
    """
    value = os.environ.get("LEAF_METRICS_ENVIRONMENT", "").strip().lower()
    if not value:
        return "unset"
    return value if value in ENVIRONMENT_ALLOW else "other"


def _now_ms() -> int:
    return int(time.time() * 1000)


def _write(doc: Dict[str, Any]) -> None:
    # The awslogs driver ships both streams. Keep stdout free for subprocess
    # protocols whose callers parse exact result lines.
    sys.stderr.write(json.dumps(doc, separators=(",", ":"), allow_nan=False) + "\n")
    sys.stderr.flush()


def _emit(directives: List[Dict[str, Any]], root: Dict[str, Any],
          ts_ms: Optional[int] = None) -> None:
    """Write one EMF document. `directives` is the CloudWatchMetrics array (each
    entry pins its own Dimensions + Metrics); `root` supplies every dimension
    value (as a string) and metric value (as a number) plus log fields."""
    doc: Dict[str, Any] = {
        "_aws": {
            "Timestamp": ts_ms if ts_ms is not None else _now_ms(),
            "CloudWatchMetrics": directives,
        }
    }
    doc.update(root)
    _write(doc)


def emit_broker_run(entry: Dict[str, Any]) -> None:
    """Emit the primary per-run APS metrics from a broker ledger entry. Call once
    per ledgered /broker/run (and /broker/extract), right where the ledger line
    is written. BrokerRun is published once under {aps_live, status}; the cost /
    engine gauges under {aps_live} for the rollup alarm + widgets."""
    if _DISABLED:
        return
    try:
        aps_live = "true" if entry.get("aps_live") else "false"
        raw_status = str(entry.get("status") or "unknown")
        status = raw_status if raw_status in STATUS_ALLOW else "other"

        detail_metrics: List[Dict[str, str]] = [{"Name": "BrokerRun", "Unit": "Count"}]
        rollup_metrics: List[Dict[str, str]] = []
        values: Dict[str, Any] = {"BrokerRun": 1}

        eng = entry.get("engine_seconds")
        if isinstance(eng, (int, float)) and not isinstance(eng, bool):
            values["EngineSeconds"] = eng
            rollup_metrics.append({"Name": "EngineSeconds", "Unit": "Seconds"})
        usd = entry.get("usd_est")
        if isinstance(usd, (int, float)) and not isinstance(usd, bool):
            values["UsdEst"] = usd
            rollup_metrics.append({"Name": "UsdEst", "Unit": "None"})

        # BrokerRun (a count) is published ONLY under the detailed set, so it is
        # never double-counted. Gauges that a {aps_live} consumer needs go in the
        # rollup directive (and only there).
        directives: List[Dict[str, Any]] = [
            {"Namespace": NAMESPACE, "Dimensions": [["aps_live", "status"]], "Metrics": detail_metrics},
        ]
        if rollup_metrics:
            directives.append(
                {"Namespace": NAMESPACE, "Dimensions": [["aps_live"]], "Metrics": rollup_metrics}
            )

        tool = entry.get("tool")
        root: Dict[str, Any] = {
            "aps_live": aps_live,
            "status": status,
            "tenant_id": str(entry.get("tenant_id") or ""),
            "engine_op": str(entry.get("engine_op") or ""),
            "aps_endpoint": str(entry.get("aps_endpoint") or ""),
            "tool": str(tool) if tool else "none",
        }
        root.update(values)
        if status != raw_status:
            root["status_raw"] = raw_status
        # Correlation: main threads event_key (broker_usage_ledger.event_key,
        # f"{job_id}:broker-run" from jobs) — emit it so a log/metric record joins
        # to the Postgres ledger and async_jobs.job_id. No separate run_id needed.
        corr = entry.get("event_key") or entry.get("run_id")
        if corr:
            root["event_key"] = str(corr)

        ts = entry.get("ts")
        ts_ms = int(ts * 1000) if isinstance(ts, (int, float)) and not isinstance(ts, bool) else None

        _emit(directives, root, ts_ms)
    except Exception as exc:  # noqa: BLE001 - metrics must never break the request
        try:
            print(f"[emf] emit_broker_run failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        except Exception:  # pragma: no cover - even the stderr write must not raise
            pass


def emit_job_terminal(status: str, execution_path: Optional[str] = None) -> None:
    """Emit one job-lifecycle terminal metric. Call once, when a NEW terminal
    outcome is applied (not on duplicate/conflict/not_owner). JobTerminal is
    published once under {status}; execution_path is a log field, not a
    dimension (nothing consumes it as one, and it keeps the metric single)."""
    if _DISABLED:
        return
    try:
        raw = str(status or "unknown")
        status_s = raw if raw in JOB_STATUS_ALLOW else "unknown"
        directives = [
            {"Namespace": NAMESPACE, "Dimensions": [["status"]], "Metrics": [{"Name": "JobTerminal", "Unit": "Count"}]}
        ]
        root: Dict[str, Any] = {"status": status_s, "JobTerminal": 1}
        if execution_path in {"cloud", "local"}:
            root["execution_path"] = execution_path
        if status_s != raw:
            root["status_raw"] = raw
        _emit(directives, root)
    except Exception as exc:  # noqa: BLE001
        try:
            print(f"[emf] emit_job_terminal failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        except Exception:  # pragma: no cover
            pass


def emit_lab_run_terminal(status: str) -> None:
    """One terminal count under {environment,status}; no entity dimensions."""
    if _DISABLED:
        return
    try:
        if status not in {"finished", "failed", "cancelled"}:
            return
        _emit([{"Namespace": NAMESPACE, "Dimensions": [["environment", "status"]],
                "Metrics": [{"Name": "LabRunTerminal", "Unit": "Count"}]}],
              {"environment": _metrics_environment(), "status": status, "LabRunTerminal": 1})
    except Exception:
        pass


def emit_lab_lease_takeover() -> None:
    """One takeover count under {environment}."""
    if _DISABLED:
        return
    try:
        _emit([{"Namespace": NAMESPACE, "Dimensions": [["environment"]],
                "Metrics": [{"Name": "LabLeaseTakeover", "Unit": "Count"}]}],
              {"environment": _metrics_environment(), "LabLeaseTakeover": 1})
    except Exception:
        pass


def emit_lab_queue_age_max(seconds: float) -> None:
    """Oldest queued age gauge under {environment}, in seconds."""
    if _DISABLED:
        return
    try:
        if isinstance(seconds, bool) or not isinstance(seconds, (int, float)) or not math.isfinite(seconds) or seconds < 0:
            return
        _emit([{"Namespace": NAMESPACE, "Dimensions": [["environment"]],
                "Metrics": [{"Name": "LabQueueAgeMax", "Unit": "Seconds"}]}],
              {"environment": _metrics_environment(), "LabQueueAgeMax": seconds})
    except Exception:
        pass


SOLAR_SOLVE_FAILURE_REASON_ALLOW = frozenset({
    "CLOUD_UPSTREAM_FAILURE",
    "CLOUD_AUTH_MISSING",
    "CLOUD_TENANT_UNAUTHORIZED",
    "CLOUD_REQUEST_INVALID",
    "CLOUD_REQUEST_REJECTED",
    "CLOUD_RESPONSE_INVALID",
    "SOLVE_OUTCOME_UNKNOWN",
    "TIMEOUT",
    "CONNECTION_ERROR",
    "INVALID_FINAL_GRID_ORDER",
    "INVALID_SOLVE_BINDING",
    "INVALID_SOLVE_PROPOSAL",
    "INVALID_SOLVE_CLASSIFICATION",
    "SOLVE_SPLIT_UNSUPPORTED",
    "SIP_R1_STORE_UNAVAILABLE",
    "SIP_R1_CHECKOUT_UNAVAILABLE",
    "SIP_R1_INTAKE_UNAVAILABLE",
    "SIP_R14_EVIDENCE_REJECTED",
    "OTHER",
})


def emit_solar_solve_failure(reason_code: Optional[str]) -> None:
    """One project Solve failure or refusal count under {environment, reason_code}.

    Low cardinality only: `reason_code` is uppercased and clamped to
    SOLAR_SOLVE_FAILURE_REASON_ALLOW (fallback "OTHER"); never emits tenant,
    project, user, or URL values. Never raises into the caller.
    """
    if _DISABLED:
        return
    try:
        raw = reason_code.strip().upper() if isinstance(reason_code, str) and reason_code.strip() else ""
        code = raw if raw in SOLAR_SOLVE_FAILURE_REASON_ALLOW else "OTHER"
        _emit(
            [{"Namespace": NAMESPACE,
              "Dimensions": [["environment", "reason_code"]],
              "Metrics": [{"Name": "SolarSolveFailure", "Unit": "Count"}]}],
            {"environment": _metrics_environment(),
             "reason_code": code,
             "SolarSolveFailure": 1},
        )
    except Exception as exc:  # noqa: BLE001 - metrics must never break Solve
        try:
            _LOG.debug("emit_solar_solve_failure failed: %s", type(exc).__name__)
        except Exception:  # pragma: no cover
            pass


GIVE_BACK_REASON_ALLOW = frozenset({"raised", "not_released"})


def emit_approval_give_back_failed(
    reason: str, confirmation_id: Optional[str] = None,
    session_id: Optional[str] = None,
) -> None:
    """Emit one give-back-failure metric (routers/sessions.py's APPROVAL
    GIVE-BACK path). Call when an approval was consumed for a turn that
    provably never ran and could NOT be put back: the user's single approval is
    destroyed, and without this the only trace is a stderr line nothing alarms
    on.

    `reason` is CLAMPED to GIVE_BACK_REASON_ALLOW ('raised' = the store call
    threw, 'not_released' = it returned False and no row moved) so the
    dimension stays bounded. confirmation_id / session_id are LOG FIELDS, never
    dimensions — they are per-request and would make the metric unbounded."""
    if _DISABLED:
        return
    try:
        raw = str(reason or "unknown")
        reason_s = raw if raw in GIVE_BACK_REASON_ALLOW else "unknown"
        directives = [
            {"Namespace": NAMESPACE, "Dimensions": [["reason"]],
             "Metrics": [{"Name": "ApprovalGiveBackFailed", "Unit": "Count"}]}
        ]
        root: Dict[str, Any] = {"reason": reason_s, "ApprovalGiveBackFailed": 1}
        if confirmation_id:
            root["confirmation_id"] = str(confirmation_id)
        if session_id:
            root["session_id"] = str(session_id)
        if reason_s != raw:
            root["reason_raw"] = raw
        _emit(directives, root)
    except Exception as exc:  # noqa: BLE001
        try:
            print(f"[emf] emit_approval_give_back_failed failed: "
                  f"{type(exc).__name__}: {exc}", file=sys.stderr)
        except Exception:  # pragma: no cover
            pass


def emit_submit_latency(
    ms: Any, aps_live: Any = False, tenant_id: Optional[str] = None,
    tool: Optional[str] = None, job_id: Optional[str] = None,
) -> None:
    """Emit the SUBMIT cost of one POST /api/run, in milliseconds.

    WHAT IT MEASURES: the request's own work — resolve the tool, check the
    catalog digest, gate the entitlement, exchange the checkout capability,
    insert the durable job row — up to the 202. It does NOT include job
    execution: the tool runs on a background worker after the 202 is written,
    so nothing the engine does can land in this number. Keeping those two apart
    is a contract, not an accident (server/tests/test_backbone.py
    ``test_1b_submit_cost_is_independent_of_execution_time``), and this metric
    is the production-side half of it.

    WHY IT EXISTS: `contract/CONTRACT.md` §7 documents POST /api/run as
    returning "**HTTP 202** immediately (<200 ms)". That is a p-latency claim on
    real traffic. A CI test can only bound a MEAN on a shared 2-to-4-core
    runner, which is why test_1b bounds independence rather than the 200ms
    itself. Nothing observable existed for the absolute bound until this metric.

    ALARM INTENT (create in the observability plane, not here):
        metric     Leaf/Platform/APS SubmitLatency
        dimensions environment="production", aps_live="true"
        statistic  p99
        threshold  > 200 (ms)
        treat missing data as `notBreaching` (no traffic is not a breach)
      BOTH dimensions are load-bearing and neither substitutes for the other.
      `environment` selects the deployment, because this namespace is shared and
      an alarm scoped only by aps_live cannot tell staging from production.
      `aps_live` selects real traffic, so demo/mock runs cannot mask or trigger
      it. p99 (not Average) is the documented statistic: a 202 that is fast on
      average and 2 seconds at the tail has already broken the contract for the
      users who hit the tail.

      PERIOD is deliberately NOT specified here. It has to be fitted to the
      deployment's real submit volume, and this docstring cannot know it. An
      earlier version of this block said "> 200 ms for 3 consecutive periods".
      A 3-of-3 alarm DOES evaluate the three most recent periods when data is
      present, so that phrasing is not wrong in general. It is wrong as a spec
      for a SPARSE metric: a default sliding alarm retrieves a range WIDER than
      evaluation_periods to cope with missing data, and once at least
      `evaluation_periods` real datapoints exist anywhere in that range it stops
      applying treat_missing_data and judges the most recent real ones. At a low
      submit rate a 5-minute period can therefore leave the alarm unable to fire
      at all, because the datapoints never land close enough together to fill
      the window. Fit period against measured volume; do not copy a number from
      here. The same statement lives in CONTRACT-ADDENDUM section 7; keep the
      two in step.

    Published ONCE under {environment, aps_live}. tenant_id, tool and job_id are
    LOW-VALUE-AS-DIMENSIONS and high cardinality: they are log fields, so a
    breaching p99 can still be attributed by querying the logs behind the metric.

    A NON-FINITE OR NEGATIVE reading is DROPPED, not floored to 0. A clock that
    produced garbage must not publish a fast sample: that would pull the p99
    down exactly when the measurement is broken, which is the one moment the
    alarm has to be trusted.
    """
    if _DISABLED:
        return
    try:
        if isinstance(ms, bool) or not isinstance(ms, (int, float)):
            return
        value = float(ms)
        if not math.isfinite(value) or value < 0.0:
            return
        directives = [
            {"Namespace": NAMESPACE,
             "Dimensions": [["environment", "aps_live"]],
             "Metrics": [{"Name": "SubmitLatency", "Unit": "Milliseconds"}]}
        ]
        root: Dict[str, Any] = {
            "environment": _metrics_environment(),
            "aps_live": "true" if aps_live else "false",
            "SubmitLatency": value,
        }
        if tenant_id:
            root["tenant_id"] = str(tenant_id)
        root["tool"] = str(tool) if tool else "none"
        if job_id:
            root["job_id"] = str(job_id)
        _emit(directives, root)
    except Exception as exc:  # noqa: BLE001 - metrics must never break the request
        try:
            print(f"[emf] emit_submit_latency failed: {type(exc).__name__}: {exc}",
                  file=sys.stderr)
        except Exception:  # pragma: no cover
            pass


def _emit_lab_mirror_event(event: str) -> None:
    if _DISABLED or event not in {"lab_replay_divergence", "lab_commit_unknown"}:
        return
    try:
        _emit([{"Namespace": NAMESPACE, "Dimensions": [["event"]],
                "Metrics": [{"Name": "LabMirrorEvent", "Unit": "Count"}]}],
              {"event": event, "LabMirrorEvent": 1})
    except Exception:
        pass


def emit_lab_replay_divergence() -> None:
    _emit_lab_mirror_event("lab_replay_divergence")


def emit_lab_commit_unknown() -> None:
    _emit_lab_mirror_event("lab_commit_unknown")


if __name__ == "__main__":
    # Smoke test: emit sample docs; validate they are JSON, single-publish, and
    # that an out-of-allowlist status is clamped.
    emit_broker_run({
        "ts": 1690000000.5, "tenant_id": "acme", "tool": "panelize",
        "engine_op": "solve", "aps_endpoint": "https://developer.api.autodesk.com",
        "aps_live": True, "engine_seconds": 12.3, "usd_est": 0.007, "status": "ok",
        "event_key": "job-abc:broker-run",
    })
    emit_broker_run({
        "ts": 1690000001.0, "tenant_id": "acme", "tool": None, "engine_op": "",
        "aps_endpoint": "https://developer.api.autodesk.com", "aps_live": False,
        "engine_seconds": None, "usd_est": None, "status": "quota_exceeded",
    })
    emit_broker_run({
        "ts": 1690000002.0, "tenant_id": "acme", "tool": "evil", "engine_op": "x",
        "aps_endpoint": "https://developer.api.autodesk.com", "aps_live": True,
        "engine_seconds": 1.0, "usd_est": 0.001, "status": "ARBITRARY_TOOL_CODE",
    })
    emit_job_terminal("failed", "cloud")
    emit_job_terminal("complete")
    emit_submit_latency(11.4, aps_live=True, tenant_id="acme",
                        tool="panelize", job_id="job-abc")
    # Dropped, not floored: a garbage clock must not publish a fast sample.
    emit_submit_latency(float("nan"), aps_live=True)

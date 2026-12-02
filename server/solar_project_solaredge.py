"""SolarEdge sources, reports and tracking in one exact canonical project graph.

The PDF and matching kernels are shared with the legacy drawing route. UUID
provenance stays in this adapter and never crosses its integer-version contract.
"""
from copy import deepcopy
from contextlib import contextmanager
from hashlib import sha256
import json
import math
import re
import sys
from time import monotonic
from uuid import UUID, uuid4

import entitlements
import solar_artifacts
import solar_import_sources as sources
import solar_local_read as local_read
import solar_project_admission as policy
import solar_project_artifacts as artifacts
import solar_project_context as project
import solar_project_graph as graphs
import solar_solaredge_report as reports
import solar_solaredge_revision_compare as revision_compare
import solar_solaredge_tracking as tracking
import store
import write_loop
from envelopes import with_envelope_fields
from leaf_cloud_client import canonical_bytes
from leaf_platform import entitlements as stored
from solar_design_graph import GraphValidationError, require_revision
from solar_sizing_client import advance

SOURCE_SCHEMA = "leaf.solar-project-import-source.v1"
REPORT_SCHEMA = "leaf.solar-project-solaredge-report.v1"
RESULT_SCHEMA = "leaf.solar-project-solaredge-report-result.v1"
STORE_SCHEMA = "leaf.solar-project-solaredge-import.v1"
READ_SCHEMA = "leaf.solar-project-solaredge-tracking-read.v1"
READ_TOOL = "solar-solaredge-tracking-read"
ACCEPT_TOOL = "solar-solaredge-accept"
ASSIGNMENT_CHANGES = "saved_assignment_changes"
FRAME_HISTORY = "saved_frame_history"


class SolarEdgeGridRefusal(GraphValidationError):
    """Validated object and candidate identity for an unresolved reviewed grid."""

    def __init__(self, code, frame_ref, candidate_ids, action):
        valid = (
            code in ("SOLAREDGE_GRID_UNMATCHED", "SOLAREDGE_GRID_AMBIGUOUS")
            and type(frame_ref) is str and len(frame_ref) <= 128
            and re.fullmatch(r"[A-Za-z0-9_.:-]+", frame_ref) is not None
            and type(candidate_ids) is list and len(candidate_ids) <= 20
            and all(type(value) is int and 0 <= value <= tracking.MAX_INDEX for value in candidate_ids)
            and len(set(candidate_ids)) == len(candidate_ids)
            and action == ("redraw_frame" if code == "SOLAREDGE_GRID_UNMATCHED" else "pick_candidate")
            and (not candidate_ids if code == "SOLAREDGE_GRID_UNMATCHED" else bool(candidate_ids))
        )
        if not valid:
            raise GraphValidationError(tracking.REPORT_INVALID)
        super().__init__(code)
        self.frame_ref = frame_ref
        self.candidate_ids = list(candidate_ids)
        self.action = action


def tracking_read_catalog_availability(tool, tenant, input_version_id):
    """Project tracking is a synchronous read, not a worker-backed graph write."""
    import deps
    from solar_project_read import _trusted as trusted_read

    read_tool = False
    try:
        if tool.get("name") == READ_TOOL:
            trusted_read(tenant, READ_TOOL, deps.catalog_tool_digest(tool))
            read_tool = True
    except (GraphValidationError, ValueError, TypeError, KeyError):
        pass
    try:
        exact_version = input_version_id is not None and bool(UUID(str(input_version_id)))
    except (ValueError, TypeError, AttributeError):
        exact_version = False
    state = policy.project_drawing_tool_availability(tool, tenant, read_tool=read_tool,
                                                    exact_version=exact_version)
    # Keep the Solar availability projection. Generic drawing executor markers
    # do not select the canonical /solar-reads route used by this tool.
    return {key: value for key, value in state.items()
            if key not in ("project_read", "project_write")}


_IDENTITY = ("organization_id", "project_id", "drawing_id", "source_version_id",
             "source_intake_sha256", "graph_sha256", "graph_project_id")
_REPORT_KEYS = frozenset(("schema", *_IDENTITY, "source", "request", "row_angle",
                         "counts", "matches", "strings", "unassigned_panel_refs"))
_PRODUCERS = {
    sources.SOURCE_TOOL: {"schema": "leaf.solar-project-solaredge-producer.v1",
        "name": sources.SOURCE_TOOL, "version": "1.0.0", "output_schema": SOURCE_SCHEMA,
        "implementation": "solar_project_solaredge.import_source"},
    reports.REPORT_TOOL: {"schema": "leaf.solar-project-solaredge-producer.v1",
        "name": reports.REPORT_TOOL, "version": "1.0.0", "output_schema": REPORT_SCHEMA,
        "implementation": "solar_solaredge_report.report_from_matrices"},
}


def _fail(code):
    raise GraphValidationError(code)


def _check(condition, code=tracking.REPORT_INVALID):
    if not condition:
        _fail(code)


def producer_digest(tool):
    return "sha256:" + sha256(canonical_bytes(_PRODUCERS[tool])).hexdigest()


def _identity(context):
    return {"organization_id": str(context.organization_id),
        "project_id": str(context.project_id), "drawing_id": str(context.drawing_id),
        "source_version_id": str(context.parent_version_id),
        "source_intake_sha256": context.intake_sha256,
        "graph_sha256": context.graph_sha256, "graph_project_id": context.graph_project_id}


def _result_scope(context):
    result = _identity(context)
    result["input_version_id"] = result.pop("source_version_id")
    return result


def _authorized(tenant, project_id, drawing_id, version_id, capability):
    if not policy.project_runs_enabled():
        _fail("project_execution_disabled")
    tier = entitlements.resolve_tier(tenant)
    roles, elevated = entitlements.resolve_roles(tenant)
    try:
        allowed = entitlements.entitlements_for(tier, roles, elevated).get(capability, False)
    except entitlements.EntitlementsError:
        return None, entitlements.policy_unavailable_response(capability, tier)
    if not allowed:
        return None, entitlements.entitlement_denied_response(capability, tier)
    # The account capability is separate from permission to publish a project artifact.
    verified = project.resolve_context(tenant, project_id, version_id,
        drawing_id=drawing_id, write=True)
    context = graphs.resolve_project_graph_context(verified)
    if context.graph is None:
        _fail("GRAPH_NOT_EMBEDDED")
    graphs.require_project_sizing(context)
    denial, _org = stored.stored_job_entitlement_verdict(context.organization_id, "extract")
    return context, denial


def _recheck(tenant, context):
    verified = project.resolve_context(tenant, context.project_id, context.parent_version_id,
        drawing_id=context.drawing_id, write=True)
    final = graphs.resolve_project_graph_context(verified)
    if _identity(final) != _identity(context):
        _fail("SIP_R6_ARTIFACT_SOURCE_MISMATCH")


def _sink(context, tool, request_sha):
    return artifacts.ProjectArtifactSink(None, artifacts.project_artifact_binding(
        context, tool, producer_digest(tool), request_sha))


def _ref(meta):
    ref = {key: meta[key] for key in artifacts._REF_KEYS}
    ref.update(schema=artifacts.REF_SCHEMA, download=(
        f"/api/projects/{meta['project_id']}/drawings/{meta['drawing_id']}/"
        f"solar-artifacts/{meta['artifact_id']}"))
    return ref


def _read_metadata(context, artifact_id, tool, media_type, filename):
    if not solar_artifacts._hex(artifact_id):
        _fail("ARTIFACT_ID_INVALID")
    backend = artifacts._backend(context.organization_id)
    scope = {key: _identity(context)[key] for key in
             ("organization_id", "project_id", "drawing_id")}
    try:
        raw = backend.get(artifacts._key(scope, artifact_id))
    except KeyError:
        _fail("ARTIFACT_NOT_FOUND")
    except Exception:
        _fail("ARTIFACT_STORE_UNAVAILABLE")
    meta = artifacts._metadata(raw, scope, artifact_id)
    if (meta["tool"] != tool or meta["tool_manifest_sha256"] != producer_digest(tool)
            or meta["media_type"] != media_type or meta["filename"] != filename):
        _fail(tracking.REPORT_KIND_MISMATCH)
    if any(meta[key] != value for key, value in _identity(context).items()
           if key != "graph_project_id"):
        _fail(tracking.REPORT_STALE)
    return backend, meta


def _read(context, artifact_id, tool, media_type, filename):
    backend, meta = _read_metadata(context, artifact_id, tool, media_type, filename)
    scope = {key: _identity(context)[key] for key in
             ("organization_id", "project_id", "drawing_id")}
    try:
        content = backend.get(artifacts._key(scope, meta["content_sha256"], blob=True))
    except KeyError:
        _fail("ARTIFACT_CORRUPT")
    except Exception:
        _fail("ARTIFACT_STORE_UNAVAILABLE")
    if (type(content) is not bytes or len(content) != meta["byte_length"]
            or sha256(content).hexdigest() != meta["content_sha256"]):
        _fail("ARTIFACT_CORRUPT")
    return meta, content


def _reserve(context, content_sha):
    backend = artifacts._backend(context.organization_id)
    prefix = (f"tenants/{context.organization_id}/projects/{context.project_id}/"
        f"drawings/{context.drawing_id}/versions/{context.parent_version_id}/imports/solaredge/")
    mine = canonical_bytes({"schema": "leaf.solar-project-import-slot.v1",
        "kind": sources.SOURCE_KIND, "content_sha256": content_sha})
    for n in range(sources.MAX_SOURCES_PER_DRAWING):
        key = prefix + f"slot-{n}.json"
        try:
            try:
                existing = backend.get(key)
            except KeyError:
                try:
                    backend.put_if_absent_or_verify(key, mine)
                    return
                except store.ImmutableConflict:
                    existing = backend.get(key)
            if existing == mine:
                return
        except (OSError, RuntimeError, ValueError):
            _fail("IMPORT_STORE_UNAVAILABLE")
    _fail("IMPORT_QUOTA_EXCEEDED")


_IMPORT_TRACE_STREAM = None  # Optional inert stream seam; resolve live stderr per event.


def _emit_import_phase(attempt_id, project_id, phase, state, started):
    # The existing application log driver collects stderr. Correlate the
    # project UUID without emitting drawing IDs, content or exception prose.
    try:
        event = {"event": "solar_pdf_intake_phase", "schema": "leaf.solar-pdf-intake-phase.v1",
                 "attempt_id": attempt_id, "project_id": str(project_id), "phase": phase, "state": state,
                 "elapsed_ms": max(0, round((monotonic() - started) * 1000))}
        stream = sys.stderr if _IMPORT_TRACE_STREAM is None else _IMPORT_TRACE_STREAM
        stream.write(json.dumps(event, separators=(",", ":"), allow_nan=False) + "\n")
        stream.flush()
    except Exception:
        pass  # Observability must not change success, denial or refusal behavior.


@contextmanager
def _import_phase(attempt_id, project_id, phase):
    started = monotonic()
    _emit_import_phase(attempt_id, project_id, phase, "started", started)
    state = "failed"
    try:
        yield
        state = "completed"
    finally:
        _emit_import_phase(attempt_id, project_id, phase, state, started)


def import_source(tenant, project_id, drawing_id, input_version_id, data):
    attempt_id = uuid4().hex
    with _import_phase(attempt_id, project_id, "authorization"):
        context, denial = _authorized(tenant, project_id, drawing_id, input_version_id, "upload")
        if denial is not None:
            return denial
        if write_loop.drawing_mutations_refusal() is not None:
            _fail("IMPORT_WRITES_DRAINED")
    with _import_phase(attempt_id, project_id, "inspection"):
        try:
            page_count = reports.inspect_import_source(data)
        except reports.SolarEdgeReportError as exc:
            _fail(exc.code)
    with _import_phase(attempt_id, project_id, "artifact_prepare"):
        content_sha = sha256(data).hexdigest()
        sink = _sink(context, sources.SOURCE_TOOL, content_sha)
        prepared = sink.prepare(solar_artifacts.ArtifactOutput(
            {"page_count": page_count}, sources.SOURCE_MEDIA_TYPE, sources.SOURCE_FILENAME, data))
    with _import_phase(attempt_id, project_id, "authority_recheck"):
        _recheck(tenant, context)
    # Conditional reservations survive store failures. Same bytes reuse the slot.
    with _import_phase(attempt_id, project_id, "slot_reservation"):
        _reserve(context, content_sha)
    with _import_phase(attempt_id, project_id, "artifact_finish"):
        sink.finish(prepared)
    with _import_phase(attempt_id, project_id, "artifact_commit"):
        ref = sink.commit()
    return with_envelope_fields({"schema": SOURCE_SCHEMA, "kind": sources.SOURCE_KIND,
        **_result_scope(context), "page_count": page_count, "source": ref})


def _report_request(request):
    required = {"source_artifact_id", "alignment_tolerance", "selection_order"}
    if (type(request) is not dict or not required <= set(request)
            or not set(request) <= required | {"associations", "matching_policy"}):
        _fail("REPORT_REQUEST_INVALID")
    try:
        normalized = reports.validate_request({key: request[key] for key in required})
    except reports.SolarEdgeReportError as exc:
        _fail(exc.code)
    normalized.pop("project_id")
    if "matching_policy" in request:
        matching = request["matching_policy"]
        if type(matching) is not str or matching not in reports.MATCHING_POLICIES:
            _fail("REPORT_REQUEST_INVALID")
        normalized["matching_policy"] = matching
    if "associations" in request:
        choices = request["associations"]
        if (type(choices) is not dict or len(choices) > tracking.MAX_FRAMES
                or any(not tracking._text(ref, 100) or not tracking._int(index, 0, tracking.MAX_INDEX)
                       for ref, index in choices.items())
                or len(set(choices.values())) != len(choices)):
            _fail("REPORT_ASSOCIATIONS_INVALID")
        if choices:
            normalized["associations"] = {key: choices[key] for key in sorted(choices)}
    return normalized


def _build_report_request(request):
    req = _report_request(request)
    # Old stored requests never acquire a new policy on load. A fresh request
    # uses the new policy, while old clients' explicit choices keep old indexes.
    req.setdefault("matching_policy", reports.ATOMIC_POLICY if req.get("associations")
                   else reports.WHOLE_MATRIX_POLICY)
    return req


def _request_sha(req, source_meta, *, legacy=False):
    schema = "leaf.solar-project-solaredge-report-request.v1" if legacy else "leaf.solar-project-solaredge-report-request.v2"
    return sha256(canonical_bytes({"schema": schema,
        **req, "source_content_sha256": source_meta["content_sha256"]})).hexdigest()


def _bounded_source_matrices(content, *, legacy=False):
    if not reports._PARSE_SLOTS.acquire(blocking=False):
        _fail("REPORT_BUSY")
    try:
        try:
            return reports.parse_source(content, legacy=True) if legacy else reports.parse_source(content)
        except reports.SolarEdgeReportError as error:
            _fail(error.code)
    finally:
        reports._PARSE_SLOTS.release()


def build_report(tenant, project_id, drawing_id, input_version_id, request):
    context, denial = _authorized(tenant, project_id, drawing_id, input_version_id, "run_read")
    if denial is not None:
        return denial
    if write_loop.drawing_mutations_refusal() is not None:
        _fail("REPORT_WRITES_DRAINED")
    req = _build_report_request(request)
    source_meta, content = _read(context, req["source_artifact_id"], sources.SOURCE_TOOL,
        sources.SOURCE_MEDIA_TYPE, sources.SOURCE_FILENAME)
    if source_meta["request_sha256"] != source_meta["content_sha256"]:
        _fail("IMPORT_SOURCE_CORRUPT")
    sink = _sink(context, reports.REPORT_TOOL, _request_sha(req, source_meta))
    artifact_id = sha256(canonical_bytes(sink.binding)).hexdigest()
    try:
        meta, report = _load_report(context, artifact_id)
    except GraphValidationError as exc:
        if exc.code != "ARTIFACT_NOT_FOUND":
            raise
        matrices = _bounded_source_matrices(content)
        try:
            core = reports.report_from_matrices(context.graph, matrices,
                alignment_tolerance=req["alignment_tolerance"], selection_order=req["selection_order"],
                associations=req.get("associations"),
                matching_policy=req.get("matching_policy", reports.ATOMIC_POLICY))
        except reports.SolarEdgeReportError as error:
            _fail(error.code)
        report = {"schema": REPORT_SCHEMA, **_identity(context),
            "source": {key: source_meta[key] for key in
                       ("artifact_id", "content_sha256", "byte_length")},
            "request": {key: value for key, value in req.items() if key != "source_artifact_id"}, **core}
        prepared = sink.prepare(solar_artifacts.ArtifactOutput(report["counts"],
            reports.REPORT_MEDIA_TYPE, reports.REPORT_FILENAME, canonical_bytes(report)))
        _record(context, prepared.meta, report, review=True)
        _recheck(tenant, context)
        sink.finish(prepared)
        sink.commit()
        meta = prepared.meta
    else:
        _recheck(tenant, context)
    return with_envelope_fields({"schema": RESULT_SCHEMA, "kind": reports.REPORT_KIND,
        **_result_scope(context), "source_artifact_id": req["source_artifact_id"],
        "counts": report["counts"], "report": _ref(meta)})


def _load_report(context, artifact_id):
    meta, content = _read(context, artifact_id, reports.REPORT_TOOL,
        reports.REPORT_MEDIA_TYPE, reports.REPORT_FILENAME)
    return meta, _decode_report(context, meta, content)


def _decode_report(context, meta, content):
    try:
        report = json.loads(content.decode("utf-8"), object_pairs_hook=project._object_pairs,
            parse_constant=project._nonfinite, parse_float=project._json_float)
        if canonical_bytes(report) != content:
            raise ValueError()
        source_meta, _ = _read(context, report["source"]["artifact_id"], sources.SOURCE_TOOL,
            sources.SOURCE_MEDIA_TYPE, sources.SOURCE_FILENAME)
        if (report["source"] != {key: source_meta[key] for key in
                ("artifact_id", "content_sha256", "byte_length")}
                or source_meta["request_sha256"] != source_meta["content_sha256"]):
            _fail(tracking.REPORT_CORRUPT)
        req = _report_request({"source_artifact_id": source_meta["artifact_id"], **report["request"]})
        if meta["request_sha256"] not in (_request_sha(req, source_meta), _request_sha(req, source_meta, legacy=True)):
            _fail(tracking.REPORT_CORRUPT)
        _record(context, meta, report, review=True)
    except GraphValidationError:
        raise
    except (ValueError, TypeError, KeyError, IndexError, AttributeError, RecursionError):
        _fail(tracking.REPORT_CORRUPT)
    return report


def _missing_blob(backend, key):
    try:
        backend.get(key)
    except KeyError:
        return True
    except Exception:
        _fail("ARTIFACT_STORE_UNAVAILABLE")
    return False


def _recover_missing_report(context, record):
    """Reproduce exact immutable bytes; never repair storage or forgive corruption."""
    backend, meta = _read_metadata(context, record["report"]["artifact_id"],
        reports.REPORT_TOOL, reports.REPORT_MEDIA_TYPE, reports.REPORT_FILENAME)
    _check(all(record["report"][key] == meta[key] for key in
        ("artifact_id", "content_sha256", "byte_length")), tracking.REPORT_CORRUPT)
    scope = {key: meta[key] for key in ("organization_id", "project_id", "drawing_id")}
    blob_key = artifacts._key(scope, meta["content_sha256"], blob=True)
    # A present bad blob is an integrity failure, not an availability fallback.
    if not _missing_blob(backend, blob_key):
        _fail("ARTIFACT_CORRUPT")
    source_meta, source_bytes = _read(context, record["source"]["artifact_id"],
        sources.SOURCE_TOOL, sources.SOURCE_MEDIA_TYPE, sources.SOURCE_FILENAME)
    _check(record["source"] == {key: source_meta[key] for key in
        ("artifact_id", "content_sha256", "byte_length")}
        and source_meta["request_sha256"] == source_meta["content_sha256"], tracking.REPORT_CORRUPT)
    req = _report_request({"source_artifact_id": source_meta["artifact_id"], **record["request"]})
    legacy = meta["request_sha256"] == _request_sha(req, source_meta, legacy=True)
    _check(legacy or meta["request_sha256"] == _request_sha(req, source_meta), tracking.REPORT_CORRUPT)
    matrices = _bounded_source_matrices(source_bytes, legacy=legacy)
    core = reports.report_from_matrices(context.graph, matrices,
        alignment_tolerance=req["alignment_tolerance"], selection_order=req["selection_order"],
        associations=req.get("associations"),
        matching_policy=req.get("matching_policy", reports.ATOMIC_POLICY))
    report = {"schema": REPORT_SCHEMA, **_identity(context),
        "source": {key: source_meta[key] for key in ("artifact_id", "content_sha256", "byte_length")},
        "request": {key: value for key, value in req.items() if key != "source_artifact_id"}, **core}
    raw = canonical_bytes(report)
    _check(len(raw) == meta["byte_length"] and sha256(raw).hexdigest() == meta["content_sha256"],
           tracking.REPORT_CORRUPT)
    if not _missing_blob(backend, blob_key):
        _fail("ARTIFACT_CORRUPT")
    return meta, _decode_report(context, meta, raw)


def _load_tracking_report(context, record):
    try:
        meta, report = _load_report(context, record["report"]["artifact_id"])
        return meta, report, False
    except GraphValidationError as error:
        if error.code != "ARTIFACT_CORRUPT":
            raise
    meta, report = _recover_missing_report(context, record)
    return meta, report, True


def _record(context, meta, report, *, review=False):
    """Validate provenance and rows; only build/load may retain unresolved review rows.

    Acceptance and historical accepted tracking use the strict default. A bare
    review record is not accepted tracking; matched-only saves add explicit policy
    only after validating real matches and preserving unresolved references.
    """
    try:
        return _validated_record(context, meta, report, review=review)
    except GraphValidationError:
        raise
    except (ValueError, TypeError, KeyError, IndexError, AttributeError, RecursionError):
        _fail(tracking.REPORT_INVALID)


def _validated_record(context, meta, report, *, review=False):
    _check(type(report) is dict and set(report) in (_REPORT_KEYS, _REPORT_KEYS | {"optimizer_measurement"})
           and report["schema"] == REPORT_SCHEMA)
    _check(all(report[key] == value for key, value in _identity(context).items()), tracking.REPORT_STALE)
    graph = context.graph
    _check(type(report["row_angle"]) in (int, float)
        and -tracking.MAX_LABEL <= report["row_angle"] <= tracking.MAX_LABEL
        and math.isfinite(report["row_angle"]))
    counts = report["counts"]
    _check(type(counts) is dict and set(counts) == tracking._COUNT_KEYS
        and all(tracking._int(value, 0, tracking.MAX_LABEL) for value in counts.values()))
    req = _report_request({"source_artifact_id": report["source"]["artifact_id"], **report["request"]})
    _check(report["request"] == {key: value for key, value in req.items() if key != "source_artifact_id"})
    choices = req.get("associations", {})
    frames = graph["frames"]
    _check(0 < len(frames) <= tracking.MAX_FRAMES)
    frame_ids = {frame["id"] for frame in frames}
    _check(set(choices) <= frame_ids)
    handle_of = {p["id"]: p["provenance"].get("source_handle") for p in graph["panels"]}
    frame_of = {ref: frame["id"] for frame in frames for ref in frame["panel_refs"]}
    _check(len(frame_of) <= tracking.MAX_PANELS)
    matches = report["matches"]
    _check(type(matches) is list and 0 < len(matches) <= len(frames))
    if review:
        _check(len(matches) == len(frames))
    matched, seen, frame_rows = set(), set(), []
    for match in matches:
        _check(type(match) is dict)
        ranked = "candidate_overlap_permille" in match
        unresolved_keys = tracking._MATCH_KEYS | {"status"}
        if ranked:
            unresolved_keys |= {"candidate_overlap_permille"}
        unresolved = review and set(match) == unresolved_keys
        _check(not ranked or (unresolved and req.get("matching_policy") == reports.RANKED_REVIEW_POLICY))
        _check(set(match) == tracking._MATCH_KEYS or unresolved)
        ref, candidates = match["frame_ref"], match["candidates"]
        _check(tracking._text(ref, 100) and ref in frame_ids and ref not in seen)
        seen.add(ref)
        if unresolved:
            _check(ref not in choices)
            _check(match["status"] in ("unmatched", "ambiguous")
                and all(match[key] is None for key in ("pdf_grid", "pdf_matrix", "pdf_sub_grid")))
            _check(type(candidates) is list and len(candidates) <= reports.si.MAX_GRIDS
                and all(tracking._int(c, 0, tracking.MAX_INDEX) for c in candidates)
                and len(set(candidates)) == len(candidates)
                and type(match["candidate_count"]) is int and match["candidate_count"] == len(candidates))
            _check((match["status"] == "unmatched" and not candidates)
                or (match["status"] == "ambiguous" and bool(candidates)))
            if ranked:
                overlap = match["candidate_overlap_permille"]
                _check(match["status"] == "ambiguous" and type(overlap) is list
                    and len(overlap) == len(candidates) <= reports.si._REVIEW_MAX_CANDIDATES
                    and all(tracking._int(score, reports.si._REVIEW_MIN_OVERLAP, 1000) for score in overlap)
                    and list(zip(overlap, candidates)) == sorted(zip(overlap, candidates),
                        key=lambda pair: (-pair[0], pair[1])))
            continue
        _check(tracking._int(match["pdf_grid"], 0, tracking.MAX_INDEX)
            and tracking._int(match["pdf_matrix"], 0, tracking.MAX_INDEX)
            and tracking._int(match["pdf_sub_grid"], -1, tracking.MAX_INDEX))
        _check(type(candidates) is list and 0 < len(candidates) <= tracking.MAX_CANDIDATES
            and all(tracking._int(c, 0, tracking.MAX_INDEX) for c in candidates)
            and match["pdf_grid"] in candidates
            and tracking._int(match["candidate_count"], len(candidates), tracking.MAX_INDEX))
        if ref in choices:
            _check(match["pdf_grid"] == choices[ref])
        if match["candidate_count"] > 1 and req["selection_order"] != "recorded" and ref not in choices:
            _fail(tracking.REPORT_AMBIGUOUS)
        matched.add(ref)
        frame_rows.append({key: match[key] for key in ("frame_ref", "pdf_matrix", "pdf_grid", "pdf_sub_grid")})
    strings = report["strings"]
    _check(type(strings) is list and len(strings) <= tracking.MAX_PANELS)
    covered, rows = set(), []
    for position, row in enumerate(strings):
        _check(type(row) is dict and set(row) == tracking._STRING_KEYS
            and type(row["index"]) is int and row["index"] == position)
        kind, ref = row["source"], row["frame_ref"]
        _check(type(kind) is str and ((kind == "group" and ref in matched)
            or (kind == "bridge" and ref is None)))
        _check(tracking._int(row["pdf_matrix"], 0, tracking.MAX_INDEX)
            and tracking._int(row["pdf_inverter_id"], -1, tracking.MAX_LABEL)
            and tracking._int(row["pdf_string_input"], 0, tracking.MAX_LABEL)
            and type(row["partial"]) is bool)
        refs, handles = row["panel_refs"], row["panel_handles"]
        _check(type(refs) is list and type(handles) is list
            and 0 < len(refs) == len(handles) <= tracking.MAX_PANELS)
        for panel_ref, handle in zip(refs, handles):
            _check(tracking._text(panel_ref, 100) and panel_ref in frame_of and panel_ref not in covered
                and (kind == "bridge" or frame_of[panel_ref] == ref)
                and type(handle_of[panel_ref]) is str and handle == handle_of[panel_ref].upper())
            if review:
                _check(frame_of[panel_ref] in matched)
            covered.add(panel_ref)
        rows.append({key: deepcopy(row[key]) for key in row if key != "panel_handles"})
    unassigned = report["unassigned_panel_refs"]
    _check(type(unassigned) is list and len(unassigned) <= tracking.MAX_PANELS)
    for ref in unassigned:
        _check(tracking._text(ref, 100) and ref in frame_of and ref not in covered)
        covered.add(ref)
    _check(len(covered) == len(frame_of))
    expected_counts = {"frames": len(frames), "matched_frames": len(matched),
        "strings": len(strings), "assigned_panels": sum(len(row["panel_refs"]) for row in strings),
        "unassigned_panels": len(unassigned), "partial_strings": sum(row["partial"] for row in strings),
        "group_strings": sum(row["source"] == "group" for row in strings),
        "bridge_strings": sum(row["source"] == "bridge" for row in strings)}
    _check(all(counts[key] == value for key, value in expected_counts.items()))
    measurement = ({"optimizer_measurement": tracking.optimizer_measurement(graph, report)}
                   if "optimizer_measurement" in report else {})
    return {"schema": STORE_SCHEMA, **measurement, "source": deepcopy(report["source"]),
        "report": {**{key: meta[key] for key in ("artifact_id", "content_sha256", "byte_length")},
                   **_identity(context)}, "request": deepcopy(report["request"]),
        "frames": frame_rows, "strings": rows, "unassigned_panel_refs": list(unassigned)}


def _accepted_record(context, meta, report, matched_only=False):
    if not matched_only:
        unresolved = [row for row in report["matches"]
                      if row.get("status") in ("unmatched", "ambiguous")]
        if unresolved:
            # Bind diagnostics only after the report's source and references validate.
            _record(context, meta, report, review=True)
            row = unresolved[0]
            unmatched = row["status"] == "unmatched" or "candidate_overlap_permille" in row
            raise SolarEdgeGridRefusal(
                "SOLAREDGE_GRID_UNMATCHED" if unmatched else "SOLAREDGE_GRID_AMBIGUOUS",
                row["frame_ref"], [] if unmatched else row["candidates"],
                "redraw_frame" if unmatched else "pick_candidate")
        return _record(context, meta, report)
    record = _record(context, meta, report, review=True)
    _check(bool(record["frames"]) and bool(record["strings"]), "SOLAREDGE_MATCHED_TRACKING_REQUIRED")
    unresolved = [row["frame_ref"] for row in report["matches"]
                  if row.get("status") in ("unmatched", "ambiguous")]
    partial = bool(unresolved or record["unassigned_panel_refs"] or any(row["partial"] for row in record["strings"]))
    record["acceptance"] = {"mode": "matched-only", "status": "partial" if partial else "complete",
                            "unresolved_frame_refs": unresolved}
    return record


def accept(context, params):
    tracking.validate_request(params, allow_matched_only=True)
    result = require_revision(context.graph, params["expected_rev"])
    meta, report = _load_report(context, params["report_artifact_id"])
    result["extra"][tracking.STORE_KEY] = _accepted_record(
        context, meta, report, params.get("accept_matched_only", False))
    return advance(result, [], ACCEPT_TOOL)


def _verified_tracking(tenant, context):
    record = context.graph["extra"].get(tracking.STORE_KEY)
    if record is None:
        return None
    try:
        _check(type(record) is dict and record.get("schema") == STORE_SCHEMA)
        source_id = UUID(record["report"]["source_version_id"])
        verified = project.resolve_context(tenant, context.project_id, source_id,
            drawing_id=context.drawing_id, write=False)
        source = graphs.resolve_project_graph_context(verified)
        _check((source.organization_id, source.project_id, source.drawing_id)
            == (context.organization_id, context.project_id, context.drawing_id))
        meta, report, unavailable = _load_tracking_report(source, record)
        choice = record.get("acceptance")
        matched_only = type(choice) is dict and choice.get("mode") == "matched-only"
        _check(record == _accepted_record(source, meta, report, matched_only))
    except GraphValidationError as error:
        if error.code in ("REPORT_RESOURCE_LIMIT", "REPORT_BUSY", "REPORT_PARSE_TIMEOUT", "REPORT_PARSE_UNAVAILABLE"):
            raise
        _fail("SOLAREDGE_IMPORT_RECORD_INVALID")
    except (project.ProjectContextError, ValueError, TypeError,
            KeyError, IndexError, AttributeError):
        _fail("SOLAREDGE_IMPORT_RECORD_INVALID")
    return record, source, meta, unavailable


def _comparison_revision(context, tracking_data):
    record, _, meta, unavailable = tracking_data
    ref = _ref(meta)
    if unavailable:
        ref["download"] = None
    return {"version_id": str(context.parent_version_id), "report": ref,
            "source": record["source"], "report_download_available": not unavailable}


def _read_tracking_comparison(tenant, context, params, invalid):
    offset = params.get("offset", 0)
    _check(set(params) <= {"section", "compare_to_version_id", "offset"}
           and tracking._int(offset, 0, 2 * tracking.MAX_PANELS), invalid)
    try:
        baseline_id = UUID(params["compare_to_version_id"])
    except (AttributeError, KeyError, TypeError, ValueError):
        _fail(invalid)
    baseline = context
    current = _verified_tracking(tenant, context)
    previous = current
    if baseline_id != context.parent_version_id:
        verified = project.resolve_context(tenant, context.project_id, baseline_id,
                                           drawing_id=context.drawing_id, write=False)
        baseline = graphs.resolve_project_graph_context(verified)
        scope = (context.organization_id, context.project_id, context.drawing_id)
        baseline_scope = (baseline.organization_id, baseline.project_id, baseline.drawing_id)
        _check(baseline_scope == scope and baseline.graph is not None
               and baseline.graph_project_id == context.graph_project_id,
               "SOLAREDGE_TRACKING_COMPARISON_GRAPH_MISMATCH")
        previous = _verified_tracking(tenant, baseline)
    _check(previous is not None and current is not None, "SOLAREDGE_TRACKING_COMPARISON_REQUIRES_SAVED_TRACKING")
    before_record, before_source, _, _ = previous
    after_record, after_source, _, _ = current
    return {"schema": READ_SCHEMA, "accepted": True, "labels_only": True,
            "section": ASSIGNMENT_CHANGES,
            "before": _comparison_revision(baseline, previous),
            "after": _comparison_revision(context, current),
            **revision_compare.compare(before_record, before_source.graph,
                                       after_record, after_source.graph, offset)}


def _read_frame_history(tenant, context, params, invalid):
    offset = params.get("offset", 0)
    _check(set(params) <= {"section", "compare_to_version_id", "intermediate_version_id", "offset"}
           and tracking._int(offset, 0, tracking.MAX_PANELS), invalid)
    try:
        version_ids = (UUID(params["compare_to_version_id"]),
                       UUID(params["intermediate_version_id"]), context.parent_version_id)
    except (AttributeError, KeyError, TypeError, ValueError):
        _fail(invalid)
    _check(len(set(version_ids)) == 3, invalid)
    bindings = [project.resolve_context(tenant, context.project_id, version_id,
                    drawing_id=context.drawing_id, write=False) for version_id in version_ids]
    baseline_seq, intermediate_seq, current_seq = (saved.binding.version.seq for saved in bindings)
    _check(baseline_seq < intermediate_seq < current_seq, "SOLAREDGE_TRACKING_HISTORY_VERSION_ORDER")
    baseline, intermediate = (graphs.resolve_project_graph_context(saved) for saved in bindings[:2])
    scope = (context.organization_id, context.project_id, context.drawing_id, context.graph_project_id)
    for snapshot in (baseline, intermediate):
        _check(snapshot.graph is not None and
               (snapshot.organization_id, snapshot.project_id, snapshot.drawing_id,
                snapshot.graph_project_id) == scope, "SOLAREDGE_TRACKING_COMPARISON_GRAPH_MISMATCH")
    _check(bindings[2].intake_sha256 == context.intake_sha256, "SOLAREDGE_TRACKING_COMPARISON_GRAPH_MISMATCH")
    original = _verified_tracking(tenant, baseline)
    _check(original is not None, "SOLAREDGE_TRACKING_COMPARISON_REQUIRES_SAVED_TRACKING")
    return {"schema": READ_SCHEMA, "accepted": True, "labels_only": True, "section": FRAME_HISTORY,
            "version_ids": [str(version_id) for version_id in version_ids],
            **revision_compare.compare_frame_history(original[0], baseline.graph, intermediate.graph,
                                                     context.graph, offset)}


def read_tracking(tenant, context, params):
    module = local_read._load_builtin(READ_TOOL)
    if type(params) is dict and params.get("section") == ASSIGNMENT_CHANGES:
        return _read_tracking_comparison(tenant, context, params, module.INVALID)
    if type(params) is dict and params.get("section") == FRAME_HISTORY:
        return _read_frame_history(tenant, context, params, module.INVALID)
    section, offset = module._request(params)
    verified = _verified_tracking(tenant, context)
    if verified is None:
        items, page = module._page([], offset)
        return {"schema": READ_SCHEMA, "accepted": False, "labels_only": True,
            "provenance": None, "counts": None, "references": None,
            "section": section, "page": page, "items": items}
    record, _, _, unavailable = verified
    choice = record.get("acceptance")
    matched_only = choice is not None
    items, page, references, measured = module.project_page(context.graph, record, section, offset)
    output = {"schema": READ_SCHEMA, "accepted": True, "labels_only": True,
        "provenance": {key: record[key] for key in ("source", "report", "request")},
        "counts": module._counts(record), "references": references,
        "section": section, "page": page, "items": items}
    if measured is not None:
        output["optimizer_measurement"] = measured
    if matched_only:
        output["acceptance"] = {"mode": "matched-only", "status": choice["status"],
                                "unresolved_groups": len(choice["unresolved_frame_refs"])}
        if choice["status"] == "partial":
            output["one_liner"] = "Matched tracking is saved. Remaining groups, panels or partial strings need correction. Labels are not electrical verification."
    if unavailable:
        message = "Report download is unavailable. The saved report hash was reproduced from its original source."
        output["report_download"] = {"available": False, "message": message}
        output["one_liner"] = output.get("one_liner", "Tracking labels are not electrical verification.") + " " + message
    return deepcopy(output)

"""Counts, frame matches and tracking rows from a stored SolarEdge PDF.

The report matches the source against the head graph's frames. Its immutable
JSON binding includes tenant, project, drawing, head version, graph digest and
a request digest over source id, source content digest, tolerance and selection
order. Repeated requests reuse that JSON without parsing. Requests are bounded
to 4096 bytes, tolerance to 1e-6 through 1e6, frames to 10,000, panels to 200,000
and match candidates to the importer's bounded grid list. Parsing runs behind a
per-process limit of MAX_CONCURRENT_PARSES, in a child process (solar_solaredge_parse_worker.py)
under a fixed wall-time deadline of PARSE_DEADLINE_S: at the deadline the child
is killed and reaped before the parse slot is released, and the request is
refused as REPORT_PARSE_TIMEOUT with nothing stored. The report creates no
electrical entity, string, graph revision or Solve state, and fails closed. On
a loaded host the 1 MB fixture's first report took about 9 s (budget 10 s);
reuse took under 1 s (budget 1.5 s).
"""

from collections import Counter, defaultdict
from itertools import chain, zip_longest
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import threading
import write_loop
import solar_solaredge_parse_worker as parse_worker
import solar_artifacts
import solar_import_sources
import solar_solaredge_import as si
import solar_panel_group_kernel as panel_kernel
from leaf_cloud_client import canonical_bytes
from solar_design_graph import GraphValidationError
from solar_graph_context import resolve_graph_context
from solar_sizing_client import digest, units_resolved
from solar_solve_results import require_native_panel_metres

REPORT_TOOL = "solar-solaredge-report"
REPORT_SCHEMA = "leaf.solar-solaredge-report.v1"
ATOMIC_POLICY = "atomic-v1"
WHOLE_MATRIX_POLICY = "whole-matrix-v1"
RANKED_REVIEW_POLICY = "ranked-review-v1"
MATCHING_POLICIES = frozenset({ATOMIC_POLICY, WHOLE_MATRIX_POLICY, RANKED_REVIEW_POLICY})
REQUEST_SCHEMA = "leaf.solar-solaredge-report-request.v1"
RESULT_SCHEMA = "leaf.solar-solaredge-report-result.v1"
REPORT_KIND = "solaredge-report"
REPORT_MEDIA_TYPE = "application/json"
REPORT_FILENAME = "solaredge-report.json"
PARSE_BASE_NAME = parse_worker.PARSE_BASE_NAME
SELECTION_ORDERS = ("unknown", "recorded")
MIN_ALIGNMENT_TOLERANCE = 1e-6
MAX_ALIGNMENT_TOLERANCE = 1e6
MAX_REPORT_FRAMES = 10_000
MAX_REPORT_PANELS = 200_000
MAX_CONCURRENT_PARSES = 2
MAX_REPORT_CANDIDATES = 16
MAX_REPORT_REQUEST_BYTES = 4096
SCHEDULE_RESULT_SCHEMA = "leaf.solar-solaredge-schedule-audit-result.v1"
MAX_SCHEDULE_REQUEST_BYTES = parse_worker.MAX_SCHEDULE_REQUEST_BYTES
MAX_REPLACEMENT_COMPARISONS = 250_000
MAX_AMBIGUOUS_CANDIDATE_SAMPLE = 3
MAX_PAPER_ORIGIN_POINTS = 1_000_000_000
MM_PER_PDF_POINT = 25.4 / 72
# Wall time from starting the parse child to its reaped verdict. The 1 MB C14 fixture took 6.9 to
# 11.1 s through the child on a fully loaded 20-core host (two and four at once); 60 s is more than
# five times the worst case and leaves half of the 120 s load balancer idle timeout for the rest.
PARSE_DEADLINE_S = 60.0
# Intake checks only the page tree. Leave time for authorization and storage.
SOURCE_INSPECTION_DEADLINE_S = 25.0
_REQUEST_KEYS = frozenset(("source_artifact_id", "alignment_tolerance", "selection_order", "project_id"))
_PARSE_SLOTS = threading.BoundedSemaphore(MAX_CONCURRENT_PARSES)


class SolarEdgeReportError(ValueError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def _require_report_panel_metres(graph):
    try:
        require_native_panel_metres(graph)
    except GraphValidationError as exc:
        raise SolarEdgeReportError(exc.code) from None


def _artifact_refusal(code):
    return {
        "ARTIFACT_WRITES_DRAINED": "REPORT_WRITES_DRAINED",
        "ARTIFACT_STORE_UNAVAILABLE": "REPORT_STORE_UNAVAILABLE",
        "ARTIFACT_CONFLICT": "REPORT_ARTIFACT_CONFLICT",
        "ARTIFACT_CORRUPT": "REPORT_ARTIFACT_CORRUPT",
    }.get(code, "REPORT_ARTIFACT_INVALID")


def validate_request(request):
    if (type(request) is not dict or not set(request) <= _REQUEST_KEYS
            or not {"source_artifact_id", "alignment_tolerance"} <= set(request)):
        raise SolarEdgeReportError("REPORT_REQUEST_INVALID")
    source = request["source_artifact_id"]
    tolerance = request["alignment_tolerance"]
    order = request.get("selection_order", "unknown")
    project = request.get("project_id")
    # Compare bounds before finiteness so arbitrarily large JSON integers fail
    # without overflowing math.isfinite's conversion to float.
    if (not isinstance(source, str) or not re.fullmatch(r"[0-9a-f]{64}", source)
            or type(tolerance) not in (int, float)
            or not MIN_ALIGNMENT_TOLERANCE <= tolerance <= MAX_ALIGNMENT_TOLERANCE
            or not math.isfinite(tolerance)
            or not isinstance(order, str) or order not in SELECTION_ORDERS
            or (project is not None and (not isinstance(project, str) or not 1 <= len(project) <= 100))):
        raise SolarEdgeReportError("REPORT_REQUEST_INVALID")
    return {"source_artifact_id": source, "alignment_tolerance": float(tolerance),
            "selection_order": order, "project_id": project}


def _report_candidates(match):
    candidates = list(match["candidates"])
    if "status" in match:
        return candidates
    listed = candidates[:MAX_REPORT_CANDIDATES]
    if match["grid_index"] not in listed:
        listed[-1] = match["grid_index"]
    return listed


def _recorded_import_angle(frames, panels):
    """Only the imported-geometry producer path supplies an independent rotation."""
    if any(frame.get("extra", {}).get("grouping_basis") != "geometry-only"
           or frame.get("provenance", {}).get("created_by") != "solar-panel-groups"
           for frame in frames):
        return None
    angles = []
    for panel in panels:
        angle = panel.get("angle")
        if (panel.get("provenance", {}).get("created_by") != "solar-panels-from-drawing"
                or type(angle) not in (int, float) or not math.isfinite(angle)):
            return None
        angle = math.radians(angle)
        if angles:
            delta = (angle - angles[0] + math.pi / 4) % (math.pi / 2) - math.pi / 4
            if abs(delta) > 1e-6:
                return None
            angle = angles[0] + delta
        angles.append(angle)
    return sorted(angles)[len(angles) // 2] if angles else None


def report_from_matrices(graph, matrices, *, alignment_tolerance, selection_order, associations=None,
                         matching_policy=ATOMIC_POLICY):
    """Review every frame; unresolved rows retain all candidates and null PDF indexes.

    Unique matches keep the existing matched-row format. Unresolved rows also carry
    an explicit status and cannot pass the acceptance path's strict match validation.
    """
    if not units_resolved(graph):
        raise SolarEdgeReportError("REPORT_UNITS_UNRESOLVED")
    _require_report_panel_metres(graph)
    meters_per_unit = graph["project"]["units"]["meters_per_unit"]
    if type(matching_policy) is not str or matching_policy not in MATCHING_POLICIES:
        raise SolarEdgeReportError("REPORT_REQUEST_INVALID")
    frames = graph["frames"]
    if not frames:
        raise SolarEdgeReportError("REPORT_FRAMES_REQUIRED")
    if len(frames) > MAX_REPORT_FRAMES:
        raise SolarEdgeReportError("REPORT_LIMIT_EXCEEDED")
    panels = {p["id"]: p for p in graph["panels"]}
    ref_of, kernel_panels, groups = {}, [], []
    for frame in frames:
        refs = frame["panel_refs"]
        if not refs:
            raise SolarEdgeReportError("REPORT_FRAME_EMPTY")
        if len(kernel_panels) + len(refs) > MAX_REPORT_PANELS:
            raise SolarEdgeReportError("REPORT_LIMIT_EXCEEDED")
        handles = []
        for ref in refs:
            panel = panels[ref]
            handle = panel["provenance"].get("source_handle")
            if not isinstance(handle, str) or not re.fullmatch(r"[0-9A-Fa-f]{1,32}", handle):
                raise SolarEdgeReportError("REPORT_PANEL_HANDLE_INVALID")
            handle = handle.upper()
            if handle in ref_of:
                raise SolarEdgeReportError("REPORT_PANEL_HANDLE_DUPLICATE")
            ref_of[handle] = ref
            handles.append(handle)
            kernel_panels.append({"handle": handle, "x": float(panel["centre"][0]),
                                  "y": float(panel["centre"][1])})
        groups.append({"block": frame["id"], "panels": handles})
    try:
        parse_worker._validate_identities(matrices)
        # The inferred angle has no drawing-unit tolerance. The recorded-angle
        # check and the grid use drawing coordinates, as does raw CAD intake.
        centres = [(p["x"], p["y"]) for p in kernel_panels]
        if meters_per_unit != 1:
            for p in kernel_panels:
                p["x"] /= meters_per_unit
                p["y"] /= meters_per_unit
        try:
            row_angle = si.lattice_row_angle(centres)
        except si.SolarEdgeImportError as exc:
            angle = _recorded_import_angle(frames, [panels[ref_of[p["handle"]]] for p in kernel_panels])
            if exc.code != "lattice-angle-ambiguous" or angle is None:
                raise
            row_angle = si.lattice_row_angle(
                [(p["x"], p["y"]) for p in kernel_panels], recorded_angle=angle,
                coordinate_tolerance=panel_kernel.INTAKE_COORD_QUANTUM)
        whole = {"allow_whole_matrices": True} if matching_policy != ATOMIC_POLICY else {}
        if matching_policy == RANKED_REVIEW_POLICY:
            whole["rank_inexact"] = True
        result = si.run_import(matrices, groups, kernel_panels, row_angle=row_angle,
                               alignment_tolerance=alignment_tolerance, selection_order=selection_order,
                               review=True, associations=associations, **whole)
    except si.SolarEdgeImportError as exc:
        code = {
            "ambiguous-structural-match": "REPORT_AMBIGUOUS_MATCH",
            "no-structural-match": "REPORT_NO_MATCH",
            "bridge-grid-unmatched": "REPORT_BRIDGE_UNRESOLVED",
            "bridge-handle-missing": "REPORT_BRIDGE_UNRESOLVED",
            "duplicate-bridge-seq": "REPORT_BRIDGE_UNRESOLVED",
            "lattice-angle-unavailable": "REPORT_ROW_ANGLE_UNRESOLVED",
            "lattice-angle-ambiguous": "REPORT_ROW_ANGLE_UNRESOLVED",
            "bound-exceeded": "REPORT_LIMIT_EXCEEDED",
            "invalid-associations": "REPORT_ASSOCIATIONS_INVALID",
            "duplicate-panel": "REPORT_PANEL_HANDLE_DUPLICATE",
        }.get(exc.code, "REPORT_PDF_UNSUPPORTED")
        raise SolarEdgeReportError(code) from None
    except (LookupError, TypeError, ValueError, ArithmeticError, RecursionError):
        raise SolarEdgeReportError("REPORT_PDF_UNSUPPORTED") from None
    matches = [{"frame_ref": m["block"], "pdf_grid": m["grid_index"],
                "pdf_matrix": m["original_index"], "pdf_sub_grid": m["sub_grid_id"],
                "candidates": _report_candidates(m),
                "candidate_count": len(m["candidates"]),
                **({"candidate_overlap_permille": m["candidate_overlap_permille"]}
                   if "candidate_overlap_permille" in m else {}),
                **({"status": m["status"]} if "status" in m else {})} for m in result["matches"]]
    strings = []
    for s in result["strings"] + result["bridge_strings"]:
        source = s["source"]
        group = source["kind"] == "group"
        strings.append({"index": len(strings), "source": source["kind"],
                        "frame_ref": source["block"] if group else None,
                        "pdf_matrix": (result["matches"][source["group_index"]]["original_index"]
                                       if group else source["original_index"]),
                        "pdf_inverter_id": s["inverter_id"], "pdf_string_input": s["string_input_number"],
                        "partial": s["partial"], "panel_handles": list(s["panels"]),
                        "panel_refs": [ref_of[h] for h in s["panels"]]})
    unassigned = [ref_of[h] for h in result["unassigned"]]
    counts = {"pdf_matrices": len(matrices),
              "pdf_panels": sum(cell["Code"] == 1 for matrix in matrices
                                for row in matrix["Rows"] for cell in row["Panels"]),
              "matchable_grids": result["matchable_count"], "bridge_grids": result["bridge_grid_count"],
              "frames": len(frames), "matched_frames": sum(m["pdf_grid"] is not None for m in matches),
              "group_strings": len(result["strings"]), "bridge_strings": len(result["bridge_strings"]),
              "strings": len(strings), "assigned_panels": sum(len(s["panel_refs"]) for s in strings),
              "unassigned_panels": len(unassigned), "partial_strings": sum(s["partial"] for s in strings)}
    output = {"row_angle": row_angle, "counts": counts, "matches": matches,
            "strings": strings, "unassigned_panel_refs": unassigned}
    if "optimizer_measurement" in result:
        measured = result["optimizer_measurement"]
        output["optimizer_measurement"] = {"complete": measured["complete"], "optimizers": [
            {**opt, "panel_refs": [ref_of.get(handle) for handle in opt["panel_handles"]]}
            for opt in measured["optimizers"]]}
    return output


def _worker_argv():
    """The parse child: this interpreter running solar_solaredge_parse_worker.py as a script."""
    return [sys.executable, "-B", os.path.abspath(parse_worker.__file__)]


def _run_parse_worker(content, flags, *, prefix=b"", deadline_s=None):
    """The PDF's matrices, parsed in a child process under a hard wall-time deadline.

    Returns only after the child has exited and been reaped, on every path, so a caller holding a
    parse slot never releases it while a parse is still running. A deadline miss kills the child
    (REPORT_PARSE_TIMEOUT); a child that cannot start is REPORT_PARSE_UNAVAILABLE; any other
    failure, including a crash or a malformed verdict, is REPORT_PDF_UNSUPPORTED.
    """
    if not isinstance(content, (bytes, bytearray)) or len(content) > parse_worker.MAX_INPUT_BYTES:
        raise SolarEdgeReportError("REPORT_PDF_UNSUPPORTED")
    source = tempfile.TemporaryFile()
    try:
        # Windows communicate writes pipe input synchronously before applying its timeout.
        source.write(prefix)
        source.write(content)
        source.seek(0)
        try:
            argv = _worker_argv() + flags
            child = subprocess.Popen(argv, stdin=source, stdout=subprocess.PIPE,
                                     stderr=subprocess.DEVNULL)
        except (OSError, ValueError):
            raise SolarEdgeReportError("REPORT_PARSE_UNAVAILABLE") from None
        timed_out = False
        try:
            out, _ = child.communicate(timeout=PARSE_DEADLINE_S if deadline_s is None else deadline_s)
        except subprocess.TimeoutExpired:
            timed_out = True
        finally:
            if child.returncode is None:
                # A killed child always exits; wait for it (no timeout) so the slot outlives it.
                child.kill()
                child.communicate()
    finally:
        source.close()
    if timed_out:
        raise SolarEdgeReportError("REPORT_PARSE_TIMEOUT")
    return child.returncode, out


def inspect_import_source(content):
    if type(content) is not bytes or not content:
        raise SolarEdgeReportError("IMPORT_PDF_EMPTY")
    if len(content) > solar_import_sources.MAX_IMPORT_PDF_BYTES:
        raise SolarEdgeReportError("IMPORT_PDF_TOO_LARGE")
    if not _PARSE_SLOTS.acquire(blocking=False):
        raise SolarEdgeReportError("REPORT_BUSY")
    try:
        returncode, out = _run_parse_worker(
            content, ["--inspect-source"], deadline_s=SOURCE_INSPECTION_DEADLINE_S)
        page_count, refusal = parse_worker.decode_inspection(
            returncode, out, solar_import_sources.MAX_IMPORT_PAGES)
        if refusal is not None:
            raise SolarEdgeReportError(refusal)
        return page_count
    finally:
        _PARSE_SLOTS.release()


def parse_source(content, *, legacy=False):
    returncode, out = _run_parse_worker(content, ["--legacy-matrices"] if legacy else [])
    if parse_worker.decode_refusal(returncode, out) == parse_worker.RESOURCE_REFUSAL:
        raise SolarEdgeReportError(parse_worker.RESOURCE_REFUSAL)
    matrices = parse_worker.decode_verdict(returncode, out)
    if matrices is None:
        raise SolarEdgeReportError("REPORT_PDF_UNSUPPORTED")
    return matrices


def _drawing_context(backend, tenant_id, drawing_id, project_id):
    try:
        return resolve_graph_context(backend, tenant_id, drawing_id, "head", project_id=project_id)
    except GraphValidationError as exc:
        code = {"PROJECT_MISMATCH": "REPORT_PROJECT_MISMATCH",
                "GRAPH_CONTEXT_UNAVAILABLE": "REPORT_DRAWING_NOT_FOUND"}.get(exc.code, "REPORT_GRAPH_REQUIRED")
        raise SolarEdgeReportError(code) from None
    except (OSError, RuntimeError):
        raise SolarEdgeReportError("REPORT_STORE_UNAVAILABLE") from None


def _load_source(backend, tenant_id, drawing_id, artifact_id, project_id):
    try:
        return solar_import_sources.load_import_source(
            backend, tenant_id, drawing_id, artifact_id, project_id=project_id)
    except solar_import_sources.ImportSourceError as exc:
        raise SolarEdgeReportError(exc.code) from None


def _paper_point(value):
    return (type(value) in (int, float)
            and -MAX_PAPER_ORIGIN_POINTS <= value <= MAX_PAPER_ORIGIN_POINTS)


def _valid_position_check(check, approved):
    required = {"tolerance_points", "approved_origins"}
    if (type(check) is not dict or not required <= check.keys()
            or check.keys() - required - {
                "include_replacements", "include_distance_mm", "include_replacement_ambiguity"}
            or type(check.get("include_replacements", False)) is not bool
            or type(check.get("include_distance_mm", False)) is not bool
            or type(check.get("include_replacement_ambiguity", False)) is not bool
            or (check.get("include_replacement_ambiguity") and not check.get("include_replacements"))):
        return False
    tolerance = check["tolerance_points"]
    pages = check["approved_origins"]
    if (not _paper_point(tolerance) or tolerance < 0
            or type(pages) is not list or len(pages) != len(approved)):
        return False
    for origins, tags in zip(pages, approved):
        if type(origins) is not list or len(origins) != len(tags):
            return False
        for origin in origins:
            if (type(origin) is not dict or set(origin) != {"tag", "x", "y"}
                    or type(origin["tag"]) is not str
                    or not _paper_point(origin["x"]) or not _paper_point(origin["y"])):
                return False
        if Counter(origin["tag"] for origin in origins) != Counter(tags):
            return False
    return True


def _compare_tag_origins(approved, painted, tolerance):
    """Compare occurrence order within each tag in physical PDF points."""
    expected_by_tag = defaultdict(list)
    actual_by_tag = defaultdict(list)
    for item in approved:
        expected_by_tag[item["tag"]].append((item["x"], item["y"]))
    for tag, x, y in painted:
        if not _paper_point(x) or not _paper_point(y):
            raise SolarEdgeReportError("REPORT_PDF_UNSUPPORTED")
        actual_by_tag[tag].append((x, y))

    moved = []
    count_mismatches = []
    for tag in dict.fromkeys((*expected_by_tag, *actual_by_tag)):
        expected = expected_by_tag.get(tag, [])
        actual = actual_by_tag.get(tag, [])
        if len(expected) != len(actual):
            # A missing or extra occurrence makes the remaining pairings ambiguous.
            count_mismatches.append({"tag": tag, "expected": len(expected), "observed": len(actual)})
            continue
        for occurrence, (origin, placement) in enumerate(zip(expected, actual), 1):
            distance = math.dist(origin, placement)
            if distance > tolerance:
                moved.append({
                    "tag": tag, "occurrence": occurrence, "expected": origin,
                    "observed": placement, "distance_points": distance,
                })
    return {"moved": moved, "count_mismatches": count_mismatches}


def _compare_replacement_tags(origins, painted, candidates, tolerance, *, include_ambiguity=False):
    """Pair unique same-family observations and optionally explain withheld matches."""
    expected_counts = Counter(item["tag"] for item in origins)
    painted_tags = {tag for tag, _, _ in painted}
    by_family = defaultdict(list)
    for index, (tag, x, y) in enumerate(candidates):
        if not _paper_point(x) or not _paper_point(y):
            raise SolarEdgeReportError("REPORT_PDF_UNSUPPORTED")
        by_family[parse_worker.replacement_tag_family(tag)].append((index, tag, x, y))

    candidate_counts = Counter()
    origin_matches = []
    comparisons = 0
    for origin in origins:
        tag = origin["tag"]
        family = parse_worker.replacement_tag_family(tag)
        if tag in painted_tags or family is None:
            continue
        neighbors = by_family.get(family, ())
        comparisons += len(neighbors)
        if comparisons > MAX_REPLACEMENT_COMPARISONS:
            raise SolarEdgeReportError(parse_worker.RESOURCE_REFUSAL)
        matches = 0
        sample = []
        for index, observed, x, y in neighbors:
            distance = math.dist((origin["x"], origin["y"]), (x, y))
            if distance <= tolerance:
                matches += 1
                candidate_counts[index] += 1
                match = (index, observed, x, y, distance)
                if include_ambiguity and len(sample) < MAX_AMBIGUOUS_CANDIDATE_SAMPLE:
                    sample.append({"tag": observed, "x": x, "y": y, "distance_points": distance})
        if matches and (include_ambiguity or matches == expected_counts[tag] == 1):
            origin_matches.append((origin, matches, match, sample))

    replacements = []
    ambiguities = []
    for origin, count, (index, observed, x, y, distance), sample in origin_matches:
        if count == expected_counts[origin["tag"]] == candidate_counts[index] == 1:
            replacements.append({"expected": origin, "observed": {"tag": observed, "x": x, "y": y},
                                 "distance_points": distance})
        elif include_ambiguity:
            if expected_counts[origin["tag"]] > 1:
                reason = "duplicate_approved_id"
            elif count > 1:
                reason = "multiple_candidates"
            else:
                reason = "shared_candidate"
            ambiguities.append({"expected": origin, "reason": reason, "candidate_count": count,
                                "candidates": sample})
    return replacements, ambiguities


def audit_solaredge_schedule(backend, tenant_id, drawing_id, request):
    """Compare the approved schedule with an immutable PDF source without writing a report."""
    if (type(request) is not dict
            or set(request) - {"source_artifact_id", "approved_pages", "project_id",
                               "include_placements", "position_check", "baseline_source_artifact_id"}):
        raise SolarEdgeReportError("REPORT_REQUEST_INVALID")
    artifact_id = request.get("source_artifact_id")
    approved = request.get("approved_pages")
    project_id = request.get("project_id")
    include_placements = request.get("include_placements", False)
    position_check = request.get("position_check")
    revision = "baseline_source_artifact_id" in request
    baseline_id = request.get("baseline_source_artifact_id")
    if (type(artifact_id) is not str or not re.fullmatch(r"[0-9a-f]{64}", artifact_id)
            or type(include_placements) is not bool
            or (revision and (type(baseline_id) is not str or not re.fullmatch(r"[0-9a-f]{64}", baseline_id)
                              or include_placements or "position_check" in request))
            or not parse_worker.valid_approved_schedule(approved)
            or len(approved) > solar_import_sources.MAX_IMPORT_PAGES
            or ("position_check" in request and not _valid_position_check(position_check, approved))
            or (project_id is not None and (type(project_id) is not str or not 1 <= len(project_id) <= 100))):
        raise SolarEdgeReportError("REPORT_REQUEST_INVALID")
    payload = json.dumps(approved, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(payload) > MAX_SCHEDULE_REQUEST_BYTES:
        raise SolarEdgeReportError("REPORT_REQUEST_TOO_LARGE")
    context = _drawing_context(backend, tenant_id, drawing_id, project_id)
    meta, content = _load_source(backend, tenant_id, drawing_id, artifact_id, context["project_id"])
    needs_placements = include_placements or position_check is not None
    include_replacements = bool(position_check and position_check.get("include_replacements"))
    if not _PARSE_SLOTS.acquire(blocking=False):
        raise SolarEdgeReportError("REPORT_BUSY")
    try:
        mode = "--schedule-placements" if needs_placements else "--schedule-audit"
        if include_replacements:
            mode = "--schedule-replacements"
        prefix = len(payload).to_bytes(4, "big") + payload
        if revision:
            baseline_meta, baseline = _load_source(
                backend, tenant_id, drawing_id, baseline_id, context["project_id"])
            prefix += len(baseline).to_bytes(4, "big") + baseline
            mode = "--schedule-revision"
        returncode, out = _run_parse_worker(content, [mode], prefix=prefix)
    finally:
        _PARSE_SLOTS.release()
    if parse_worker.decode_refusal(returncode, out, schema=parse_worker.SCHEDULE_SCHEMA,
                                  max_output=parse_worker.MAX_SCHEDULE_OUTPUT_BYTES) == parse_worker.RESOURCE_REFUSAL:
        raise SolarEdgeReportError(parse_worker.RESOURCE_REFUSAL)
    decoded = parse_worker.decode_schedule(returncode, out, approved, placements=needs_placements,
                                          include_replacements=include_replacements, revision=revision)
    if decoded is None:
        raise SolarEdgeReportError("REPORT_PDF_UNSUPPORTED")
    result = {"schema": SCHEDULE_RESULT_SCHEMA, "drawing_id": drawing_id,
              "project_id": context["project_id"], "source_artifact_id": artifact_id,
              "source_content_sha256": meta["content_sha256"]}
    if revision:
        sheets, observed = decoded
        result.update(baseline_source_artifact_id=baseline_id,
                      baseline_source_content_sha256=baseline_meta["content_sha256"])
        expected = [approved[number - 1] if number <= len(approved) else None for number in sheets]
        result["pages"] = [
            {"page": number, "expected": tags, "observed": painted, "matches": tags == painted}
            for number, tags, painted in zip(sheets, expected, observed, strict=True)
        ]
        return result
    approved_ids = {tag for tags in approved for tag in tags}
    placement_pages = decoded
    observed = decoded
    if needs_placements:
        if include_replacements:
            placement_pages = [[item for item in page if item[0] in approved_ids] for page in decoded]
        ordered_placements = [sorted(page, key=lambda item: (-item[2], item[1]))
                              for page in placement_pages]
        observed = [[tag for tag, _, _ in page] for page in ordered_placements]
    pages = [{"page": number, "expected": expected, "observed": painted, "matches": expected == painted}
             for number, (expected, painted) in enumerate(zip_longest(approved, observed), 1)]
    if needs_placements:
        expectations = position_check["approved_origins"] if position_check else ()
        for page, placements, ordered, origins, all_placements in zip_longest(
                pages, placement_pages, ordered_placements, expectations, decoded):
            if include_placements:
                page["placements"] = (None if ordered is None else
                                      [{"tag": tag, "x": x, "y": y} for tag, x, y in ordered])
            if position_check is not None:
                page["position_check"] = (None if origins is None else
                                          _compare_tag_origins(origins, placements or (),
                                                               position_check["tolerance_points"]))
                if include_replacements and origins is not None:
                    candidates = [item for item in all_placements or () if item[0] not in approved_ids]
                    include_ambiguity = position_check.get("include_replacement_ambiguity", False)
                    replacements, ambiguities = _compare_replacement_tags(
                        origins, placements or (), candidates, position_check["tolerance_points"],
                        include_ambiguity=include_ambiguity)
                    page["position_check"]["replacements"] = replacements
                    if include_ambiguity:
                        page["position_check"]["replacement_ambiguities"] = ambiguities
                if origins is not None and position_check.get("include_distance_mm"):
                    checks = page["position_check"]
                    for finding in chain(checks["moved"], checks.get("replacements", ())):
                        finding["distance_mm"] = finding["distance_points"] * MM_PER_PDF_POINT
    result["pages"] = pages
    return result


def build_solaredge_report(backend, tenant_id, drawing_id, request):
    if write_loop.drawing_mutations_refusal() is not None:
        raise SolarEdgeReportError("REPORT_WRITES_DRAINED")
    req = validate_request(request)
    context = _drawing_context(backend, tenant_id, drawing_id, req["project_id"])
    _require_report_panel_metres(context["graph"])
    # Hex spellings among panels sent to the kernel are ambiguous evidence.
    # Refuse before source I/O; numeric ties in the kernel's set ordering would
    # otherwise make immutable report bytes depend on the process hash seed.
    framed_panel_refs = {ref for frame in context["graph"]["frames"] for ref in frame["panel_refs"]}
    handle_numbers = set()
    for panel in context["graph"]["panels"]:
        if panel["id"] not in framed_panel_refs:
            continue
        handle = panel["provenance"].get("source_handle")
        if isinstance(handle, str) and re.fullmatch(r"[0-9A-Fa-f]{1,32}", handle):
            number = int(handle, 16)
            if number in handle_numbers:
                raise SolarEdgeReportError("REPORT_HANDLE_ALIAS")
            handle_numbers.add(number)
    meta, content = _load_source(backend, tenant_id, drawing_id, req["source_artifact_id"], context["project_id"])
    request_sha256 = digest({"schema": REQUEST_SCHEMA, "source_artifact_id": req["source_artifact_id"],
                             "source_content_sha256": meta["content_sha256"],
                             "alignment_tolerance": req["alignment_tolerance"],
                             "selection_order": req["selection_order"]})
    try:
        sink = solar_artifacts.ArtifactSink(backend, tenant_id, drawing_id, context,
                                            REPORT_TOOL, request_sha256, False)
        artifact_id = digest(solar_artifacts.artifact_binding(
            tenant_id, drawing_id, context, REPORT_TOOL, request_sha256))
    except GraphValidationError as exc:
        raise SolarEdgeReportError(_artifact_refusal(exc.code)) from None
    try:
        stored_meta, stored = solar_artifacts.read_artifact(backend, tenant_id, drawing_id, artifact_id)
    except GraphValidationError as exc:
        if exc.code != "ARTIFACT_NOT_FOUND":
            raise SolarEdgeReportError(_artifact_refusal(exc.code)) from None
    else:
        try:
            report = json.loads(stored.decode("utf-8"))
            prepared = sink.prepare(solar_artifacts.ArtifactOutput(
                report["counts"], REPORT_MEDIA_TYPE, REPORT_FILENAME, stored))
            if prepared.meta != stored_meta or canonical_bytes(report) != stored:
                raise ValueError()
        except (ValueError, TypeError, LookupError, RecursionError, GraphValidationError):
            raise SolarEdgeReportError("REPORT_ARTIFACT_CORRUPT") from None
        return _result(drawing_id, context, req, report, prepared.ref)
    if not _PARSE_SLOTS.acquire(blocking=False):
        raise SolarEdgeReportError("REPORT_BUSY")
    try:
        matrices = parse_source(content, legacy=True)
    finally:
        _PARSE_SLOTS.release()
    core = report_from_matrices(context["graph"], matrices,
                                alignment_tolerance=req["alignment_tolerance"], selection_order=req["selection_order"])
    report = {"schema": REPORT_SCHEMA, "drawing_id": drawing_id, "project_id": context["project_id"],
              "source_version": context["resolved_version"], "graph_sha256": context["graph_sha256"],
              "source": {"artifact_id": req["source_artifact_id"], "content_sha256": meta["content_sha256"],
                         "byte_length": meta["byte_length"]},
              "request": {"alignment_tolerance": req["alignment_tolerance"], "selection_order": req["selection_order"]},
              **core}
    try:
        prepared = sink.prepare(solar_artifacts.ArtifactOutput(
            report["counts"], REPORT_MEDIA_TYPE, REPORT_FILENAME, canonical_bytes(report)))
        ref = sink.finish(prepared)
    except GraphValidationError as exc:
        raise SolarEdgeReportError(_artifact_refusal(exc.code)) from None
    return _result(drawing_id, context, req, report, ref)


def _result(drawing_id, context, req, report, ref):
    return {"schema": RESULT_SCHEMA, "kind": REPORT_KIND, "drawing_id": drawing_id,
            "project_id": context["project_id"], "source_version": context["resolved_version"],
            "graph_sha256": context["graph_sha256"], "source_artifact_id": req["source_artifact_id"],
            "counts": report["counts"], "report": ref}

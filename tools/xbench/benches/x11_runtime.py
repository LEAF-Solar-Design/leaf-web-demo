"""Admission checks for the X11 foreground browser run."""

import hashlib
import re
from pathlib import Path
from uuid import UUID

from benches.x08_runtime import _retained_binding, navigate, permitted_path
from benches.x11_evidence import UnreadableEvidence, partition
from benches.x11_frames import record_solve_frames
from xbench_session import STAGING_ORIGIN, api_json, signed_in
from xbench_studio import StudioClient


FIXTURE_PINS = {
    "lena": (1_445_687, "b8cd6fa2b0d4f39e29ee34b1f1a618358f9b773892861e043b94d1b900aef9e7"),
    "bensenville-dwg": (14_575_864, "a5e77ffe80d63825c69e0408ab416a1cf2ee7ac120903f51a6d0fecb05187574"),
}

PREPARED_OPTIONS = {
    "retained_org_id", "retained_project_id", "retained_drawing_id",
    "retained_version_id", "retained_intake_sha256",
}
MAXIMUM = "panels_in_sequence"


def preflight(ctx):
    """Return the bounded, verified bytes to use for each private drawing upload."""
    if set(ctx.options) not in ({"expected_source_sha"}, {"expected_source_sha"} | PREPARED_OPTIONS):
        raise UnreadableEvidence("X11 requires an exact expected_source_sha option")
    expected = ctx.options["expected_source_sha"]
    if not re.fullmatch(r"[0-9a-f]{40}", expected) or ctx.source_sha != expected:
        raise UnreadableEvidence("X11 build SHA does not match the expected source")

    fixtures = ctx.manifest["fixtures"]
    by_id = {row["id"]: row for row in fixtures}
    if len(fixtures) != len(FIXTURE_PINS) or by_id.keys() != FIXTURE_PINS.keys():
        raise UnreadableEvidence("X11 requires exactly the two frozen drawing fixtures")

    inputs = {}
    for fixture_id, pin in FIXTURE_PINS.items():
        fixture = by_id[fixture_id]
        size, digest = pin
        if (fixture["bytes"], fixture["sha256"]) != pin:
            raise UnreadableEvidence(f"{fixture_id} manifest does not match its frozen pin")
        try:
            path = permitted_path(fixture["path"])
            if not path.is_file():
                raise FileNotFoundError
            with path.open("rb") as stream:
                data = stream.read(size + 1)
        except (OSError, ValueError) as exc:
            raise UnreadableEvidence(f"cannot read {fixture_id} private drawing") from exc
        if len(data) != size or hashlib.sha256(data).hexdigest() != digest:
            raise UnreadableEvidence(f"{fixture_id} bytes do not match its frozen pin")
        inputs[fixture_id] = data
    return inputs


def _snapshot(client, binding, version_id):
    payload = client.drawing_context(binding["project_id"], version_id, binding["drawing_id"])
    context = payload["context"]
    if context.get("is_head") is not True or any(context.get(key) != value for key, value in {
        "organization_id": binding["org_id"], "project_id": binding["project_id"],
        "drawing_id": binding["drawing_id"], "input_version_id": version_id,
    }.items()):
        raise UnreadableEvidence("Settings drawing is not the admitted current project head")
    intake = payload["intake"]
    graph = intake["solar_design_graph"]
    digest = intake["solar_design_graph_sha256"]
    if (type(graph.get("rev")) is not int or graph["rev"] < 0 or
            not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)):
        raise UnreadableEvidence("Settings graph revision or digest is missing")
    strings = {row["id"]: row["ordered_panel_refs"] for row in graph["strings"]}
    if not strings or len(strings) != len(graph["strings"]):
        raise UnreadableEvidence("Settings drawing lacks an identifiable saved baseline")
    partition(list(strings.values()))
    return {"version_id": version_id, "intake_sha256": context["intake_sha256"],
            "graph_rev": graph["rev"], "graph_sha256": digest,
            "settings": graph["settings"], "strings": strings}


def saved_membership_frames(capture, *, drawing_key, graph_rev, graph_sha256, strings):
    """Read ordered saved memberships in a complete visible draw of the exact graph."""
    if capture.get("error") is not None or not capture.get("frames"):
        raise UnreadableEvidence("no complete saved membership capture")
    matched = []
    for frame in capture["frames"]:
        if (frame.get("drawing_key") != drawing_key or frame.get("graph_rev") != graph_rev or
                frame.get("graph_sha256") != graph_sha256 or frame.get("visible") is not True):
            continue
        rows = [row for row in frame["memberships"] if row.get("phase") == "saved"]
        observed = {row["stringId"]: row["panelRefs"] for row in rows}
        if len(rows) == len(observed) and observed == strings:
            matched.append({"drawing_key": drawing_key, "at_ms": frame["at_ms"],
                            "visible": True, "strings": list(observed.values())})
    if not matched:
        raise UnreadableEvidence("no visible frame matches the committed graph and ordered saved strings")
    return matched


def _settings_reply(response, base):
    request = response.request
    if request.method != "POST" or response.url != base + "/api/run":
        return False
    try:
        body = request.post_data_json
    except ValueError:
        return False
    return isinstance(body, dict) and body.get("tool") == "solar-settings"


def _submit_settings(page, base):
    form = page.get_by_test_id("solar-settings-form")
    if not form.is_visible():
        page.get_by_role("button", name=re.compile(r"^(Solar )?Settings$", re.I)).click(timeout=15_000)
    control = form.get_by_label("Panels in sequence", exact=True)
    if control.input_value(timeout=10_000) != "17":
        raise UnreadableEvidence("Settings control does not show the frozen starting maximum")
    control.fill("16")
    form.locator("form").evaluate("""form => {
        delete window.__xbenchX11SettingsCommit;
        form.addEventListener('submit', event => {
            if (event.isTrusted) window.__xbenchX11SettingsCommit = {
                at: performance.now(), origin: performance.timeOrigin,
            };
        }, {capture: true, once: true});
    }""")
    with page.expect_response(lambda response: _settings_reply(response, base), timeout=30_000) as pending:
        form.get_by_role("button", name="Apply settings", exact=True).click(timeout=10_000)
    response = pending.value
    clock = page.evaluate("""() => {
        const clock = window.__xbenchX11SettingsCommit;
        delete window.__xbenchX11SettingsCommit;
        return clock ?? null;
    }""")
    params = response.request.post_data_json.get("params", {})
    if (response.status != 202 or not clock or type(clock.get("at")) not in (int, float) or
            params.get("changes") != {MAXIMUM: 16}):
        raise UnreadableEvidence("the normal Settings submit was not admitted")
    job_id = response.json().get("job_id")
    if not isinstance(job_id, str) or str(UUID(job_id)) != job_id:
        raise UnreadableEvidence("the Settings submission has no exact job identity")
    return job_id, clock


def capture_settings_edit(ctx):
    """Capture one 17-to-16 commit against a Root-supplied prepared drawing.

    This is post-publication saved-layout evidence. It cannot measure first
    paint of a Solve proposal, replace a cold Solve, or supply five samples.
    """
    binding = _retained_binding(ctx.options)
    if ctx.base != STAGING_ORIGIN or not binding:
        raise UnreadableEvidence("X11 requires an admitted prepared project and exact drawing version")
    repo = Path(__file__).resolve().parents[3]
    with signed_in(repo, ctx.source_sha, origin=ctx.base, headless=False, viewport=(1920, 1080)) as (page, info):
        if info.get("web_build") != ctx.source_sha:
            raise UnreadableEvidence("signed-in workspace source does not match X11 preflight")
        client = StudioClient(lambda method, path, **kw: api_json(page, method, path, origin=ctx.base, **kw))
        project = client.project(binding["project_id"])
        if project.get("org_id") != binding["org_id"]:
            raise UnreadableEvidence("prepared Settings project belongs to a different organization")
        before = _snapshot(client, binding, binding["version_id"])
        if before["intake_sha256"] != binding["intake_sha256"] or before["settings"].get(MAXIMUM) != 17:
            raise UnreadableEvidence("prepared drawing does not match the initial X11 Settings pin")
        prefix = f"project:{binding['org_id']}:{binding['project_id']}:{binding['drawing_id']}:"
        navigate(page, project["name"], before["version_id"], expected_drawing_key=prefix + before["version_id"])
        job_id, clock = _submit_settings(page, ctx.base)
        job = client.wait_job(job_id, timeout_s=90)
        version_id = job.get("output_version_id")
        if (job.get("status") != "complete" or not isinstance(version_id, str) or
                str(UUID(version_id)) != version_id or version_id == before["version_id"] or
                any(job.get(key) != value for key, value in {
                    "job_id": job_id, "org_id": binding["org_id"], "project_id": binding["project_id"],
                    "input_version_id": before["version_id"], "tool_name": "solar-settings",
                }.items()) or job.get("execution_context", {}).get("drawing_id") != binding["drawing_id"]):
            raise UnreadableEvidence("Settings did not publish the admitted drawing from its exact job")
        after = _snapshot(client, binding, version_id)
        if (after["graph_rev"] <= before["graph_rev"] or after["graph_sha256"] == before["graph_sha256"] or
                after["settings"].get(MAXIMUM) != 16):
            raise UnreadableEvidence("Settings publication did not read back the requested maximum")
        drawing_key = prefix + version_id
        page.wait_for_function("""key => document.querySelector('.viewer-canvas')
            ?.__leafViewerObservation?.snapshot()?.drawingKey === key""", arg=drawing_key, timeout=20_000)
        with record_solve_frames(page, page.locator(".viewer-canvas").first,
                                 drawing_key=drawing_key, duration_ms=5_000) as capture:
            page.wait_for_timeout(600)
        frames = saved_membership_frames(capture, drawing_key=drawing_key,
                                        graph_rev=after["graph_rev"], graph_sha256=after["graph_sha256"],
                                        strings=after["strings"])
        if page.evaluate("performance.timeOrigin") != clock["origin"] or frames[0]["at_ms"] <= clock["at"]:
            raise UnreadableEvidence("saved frames do not follow the admitted Settings commit")
        return {"source_sha": ctx.source_sha, "settings_job_id": job_id, "commit_ms": clock["at"],
                "drawing_key": drawing_key, "before": before, "after": after,
                "capture": capture, "saved_frames": frames}

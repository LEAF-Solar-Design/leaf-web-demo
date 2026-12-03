import json
from pathlib import Path

import pytest

from benches.x11 import score_live_observations
from benches.x11_evidence import UnreadableEvidence
from benches.x11_runtime import saved_membership_frames


FIXTURES = Path(__file__).with_name("fixtures")


def _load(name):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def test_retained_rooftop_draw_preserves_the_ordered_saved_membership():
    capture = _load("x11_saved_frames.json")["capture"]
    key = "engine:521dd950-3549-44ef-8e5d-6acc6238d205-v6.dxf"
    digest = "76f29173167ee534d76b5bedd795d3a7540dce0893b3791fee55fc18bf55d67f"
    string = "leaf:string:04cc64ac-1f88-4cf9-8e3d-2c9ff76c0445"
    panel = "leaf:panel:88fae014-8bc6-4e88-a315-e6d648bb192c"
    frames = saved_membership_frames(capture, drawing_key=key, graph_rev=5,
                                    graph_sha256=digest, strings={string: [panel]})
    assert frames == [{"drawing_key": key, "at_ms": 60159, "visible": True, "strings": [[panel]]}]
    with pytest.raises(UnreadableEvidence, match="no visible frame matches"):
        saved_membership_frames(capture, drawing_key=key, graph_rev=6,
                                graph_sha256=digest, strings={string: [panel]})


def test_e05_settings_publication_does_not_qualify_as_a_viewer_capture():
    receipt = _load("x11_settings_publication.json")["receipt"]
    assert receipt["schema"] == "leaf.unified-surface-proof.v1"
    assert receipt["result"]["verdict"] == "pass"
    assert (receipt["result"]["head"], receipt["result"]["graph_rev"]) == (3, 2)
    source = receipt["source_commit"]
    assert receipt["result"]["source_sha"] == source
    assert [step.verdict for step in score_live_observations(
        {"source_sha": source, "settings_publication": receipt}, source
    )] == ["UNREADABLE"] * 6


@pytest.mark.skip(reason="awaiting a Root-released recording of Settings commit and Viewer draw in the same run")
def test_committed_settings_and_viewer_membership_share_one_recording():
    evidence = _load("x11_settings_and_viewer.json")
    before, after = evidence["before"], evidence["after"]
    assert before["version_id"] != after["version_id"]
    assert before["settings"]["panels_in_sequence"] == 17
    assert after["settings"]["panels_in_sequence"] == 16
    assert after["graph_rev"] > before["graph_rev"]
    frames = saved_membership_frames(evidence["capture"], drawing_key=evidence["drawing_key"],
                                    graph_rev=after["graph_rev"], graph_sha256=after["graph_sha256"],
                                    strings=after["strings"])
    assert frames == evidence["saved_frames"]
    assert frames[0]["at_ms"] > evidence["commit_ms"]

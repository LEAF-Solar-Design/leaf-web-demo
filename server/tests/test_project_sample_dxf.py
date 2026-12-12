"""Read a published Studio sample as DXF without replacing its DWG."""
import hashlib
import json
from unittest.mock import Mock
from uuid import uuid4

import pytest

import dxf_intake
import project_drawing_editor as editor
import studio_trial
from routers import project_drawings


@pytest.fixture
def sample(monkeypatch):
    graph = editor.project.graph_store()
    org, project, drawing, actor = (uuid4() for _ in range(4))
    blobs = {}
    backend = Mock(exists=blobs.__contains__, get=blobs.__getitem__,
                   put_if_absent_or_verify=blobs.__setitem__)
    monkeypatch.setattr(editor.project.write_loop, "upload_backend_for_tenant", lambda _: backend)
    monkeypatch.setattr(studio_trial, "_SAMPLE_BLOBS", None)
    cursor = Mock()
    studio_trial.publish_sample_drawing(
        cursor, sample_drawing_id="rooftop_demo", org_id=org, project_id=project,
        actor_binding_id=actor, drawing_id=drawing, request_id=uuid4(),
        created_by="project_sample", extra_proof={"source_kind": "project_sample"})
    # Use the publisher's version insert, including both content-addressed references.
    row = cursor.execute.call_args.args[1]
    version = graph.DrawingVersion(*row[:4], seq=1, oss_object=row[4], intake_ref=row[5],
                                   created_by=row[6], provenance=row[7].obj, idempotency_key=row[8])
    binding = graph.VersionBinding(org, project, drawing, version.version_id, uuid4(), False, version)
    resolve = Mock(return_value=binding)
    monkeypatch.setattr(graph, "resolve_version_binding", resolve)
    monkeypatch.setattr(editor.project, "_access", lambda *a, **kw: (org, actor))
    monkeypatch.setattr(project_drawings, "resolve_demo_actor", lambda _: None)
    return binding, blobs, resolve


def download(binding):
    return project_drawings.project_editor_source_route(
        binding.project_id, binding.drawing_id, binding.input_version_id,
        tenant=str(binding.organization_id), x_org_id=None, x_project_id=None)


def test_export_verified_sample_dwg_as_dxf(sample):
    binding, blobs, resolve = sample
    original = blobs.copy()
    response = download(binding)
    resolve.assert_called_once_with(binding.organization_id, binding.project_id,
                                    binding.input_version_id, drawing_id=binding.drawing_id)
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/dxf"
    assert response.headers["x-leaf-source-sha256"] == hashlib.sha256(response.body).hexdigest()
    parsed = dxf_intake.parse_dxf_bytes(response.body, source_name="drawing.dxf")
    expected = json.loads(blobs[binding.version.intake_ref])
    assert parsed["polylines"] == expected["polylines"]
    assert len(parsed["polylines"]) == 2345
    assert blobs == original

    # The source path used for editing and restoring still refuses binary DWG.
    with pytest.raises(editor.EditorError, match="PROJECT_EDITOR_DXF_INVALID"):
        editor.read_dxf(str(binding.organization_id), binding.project_id, binding.drawing_id,
                        binding.input_version_id)


def test_no_sample_conversion_for_unmarked_source(sample):
    binding, _, _ = sample
    binding.version.provenance.pop("source_kind")
    response = download(binding)
    assert response.status_code == 422
    assert json.loads(response.body)["error"]["reason_code"] == "PROJECT_EDITOR_DXF_INVALID"


def test_sample_export_still_verifies_original_source(sample):
    binding, blobs, _ = sample
    blobs[binding.version.oss_object] += b"tampered"
    response = download(binding)
    assert response.status_code == 409
    assert json.loads(response.body)["error"]["reason_code"] == "PROJECT_EDITOR_SOURCE_INVALID"

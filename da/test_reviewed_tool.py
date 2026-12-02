"""Pin the standalone APS activity and job identity contract."""
from dataclasses import replace
import json

import pytest

from da.reviewed_tool import ENGINE, ReviewedToolJob, activity_spec


@pytest.fixture
def job():
    return ReviewedToolJob("tenant-a", "job-123", "7", "a" * 64, "dwg",
                           "count-by-layer", "1.0.1", "b" * 64)


def test_both_formats_use_the_same_fixed_bundle(job):
    for fmt, suffix in (("dwg", "Dwg"), ("dxf", "Dxf")):
        spec = activity_spec("owner_1", fmt)
        assert spec["id"] == f"LeafRunReviewedToolV1{suffix}"
        assert replace(job, drawing_format=fmt).activity_ref("owner_1") == f"owner_1.{spec['id']}+x13stg"
        assert spec["appbundles"] == ["owner_1.LeafReviewedToolHostV1+x13stg"]
        assert spec["parameters"]["HostDwg"]["localName"] == f"input.{fmt}"
        assert set(spec["parameters"]) == {"HostDwg", "Package", "Envelope", "Revocations", "RunRequest", "Result"}
        assert all(parameter["required"] for parameter in spec["parameters"].values())
        assert spec["parameters"]["Result"]["verb"] == "put"
        assert "LEAFRUNREVIEWEDTOOL" in spec["settings"]["script"]["value"]


def test_request_bound_to_job_and_args(job):
    document = json.loads(job.request_bytes({"layer": "roof"}))
    assert document == {"schema": "leaf.aps.reviewed-tool.request.v1",
                        **job.identity(), "args": {"layer": "roof"}}
    with pytest.raises(ValueError, match="invalid_tool_args"):
        job.request_bytes({"payload": "a" * 65536})


@pytest.fixture
def output(job):
    return {"schema": "leaf.aps.reviewed-tool.result.v1", **job.identity(),
            "bundle_version": "12", "engine": ENGINE, "decision": "accepted",
            "reason": None, "result_truncated": False, "result": {"total": 7}}


def test_normalize_accepted_result(job, output):
    assert job.result(output, bundle_version="12") == {
        "decision": "accepted", "reason": None, "result": {"total": 7},
    }


@pytest.mark.parametrize("field", ["tenant_id", "job_id", "drawing_version",
                                   "drawing_sha256", "drawing_format", "tool",
                                   "version", "package_sha256"])
def test_reject_mismatched_identity(job, output, field):
    output[field] = "other"
    with pytest.raises(ValueError, match=f"result_identity_mismatch:{field}"):
        job.result(output, bundle_version="12")


def test_reject_truncated_or_wrong_runtime(job, output):
    with pytest.raises(ValueError, match="result_runtime_mismatch"):
        job.result(output, bundle_version="13")
    output["result_truncated"] = True
    with pytest.raises(ValueError, match="missing_or_truncated_result"):
        job.result(output, bundle_version="12")


def test_require_named_refusal_with_no_result(job, output):
    output.update(decision="refused", reason="revocations_missing", result=None)
    assert job.result(output, bundle_version="12") == {
        "decision": "refused", "reason": "revocations_missing", "result": None,
    }
    output["reason"] = ""
    with pytest.raises(ValueError, match="unnamed_tool_refusal"):
        job.result(output, bundle_version="12")

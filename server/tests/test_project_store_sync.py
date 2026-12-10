import uuid
import pytest
import project_store_sync as sync

def test_workitem_for():
    # UUID object
    u = uuid.uuid4()
    assert sync.workitem_for(u) == f"{sync.WORKITEM_PREFIX}{str(u).lower()}"
    
    # Upper-case UUID string
    u_str = str(u).upper()
    assert sync.workitem_for(u_str) == f"{sync.WORKITEM_PREFIX}{str(u).lower()}"
    
    # ValueError
    with pytest.raises(ValueError, match="Invalid request_id"):
        sync.workitem_for(None)
    with pytest.raises(ValueError, match="Invalid request_id"):
        sync.workitem_for(5)
    with pytest.raises(ValueError, match="Invalid request_id"):
        sync.workitem_for("nope")

def test_store_source():
    # Valid
    provenance = {
        "schema": "leaf.drawing-import.v1",
        "source": {
            "kind": "account_upload",
            "drawing_id": "abc-1",
            "version": 3
        }
    }
    assert sync.store_source(provenance) == ("abc-1", 3)
    
    # Invalid
    assert sync.store_source(None) is None
    # Wrong schema
    assert sync.store_source({"schema": "wrong"}) is None
    # Wrong kind
    assert sync.store_source({"schema": "leaf.drawing-import.v1", "source": {"kind": "other"}}) is None
    # Bad drawing_id
    assert sync.store_source({"schema": "leaf.drawing-import.v1", "source": {"kind": "account_upload", "drawing_id": "Bad!", "version": 1}}) is None
    # Empty drawing_id
    assert sync.store_source({"schema": "leaf.drawing-import.v1", "source": {"kind": "account_upload", "drawing_id": "", "version": 1}}) is None
    # Version 0
    assert sync.store_source({"schema": "leaf.drawing-import.v1", "source": {"kind": "account_upload", "drawing_id": "a", "version": 0}}) is None
    # Version True (bool)
    assert sync.store_source({"schema": "leaf.drawing-import.v1", "source": {"kind": "account_upload", "drawing_id": "a", "version": True}}) is None
    # Version "3" (str)
    assert sync.store_source({"schema": "leaf.drawing-import.v1", "source": {"kind": "account_upload", "drawing_id": "a", "version": "3"}}) is None
    # source missing
    assert sync.store_source({"schema": "leaf.drawing-import.v1"}) is None

def test_save_workitem_and_linked_entry():
    req, drawing, digest = uuid.uuid4(), uuid.uuid4(), "a" * 64
    work = sync.save_workitem(req, drawing, digest)
    assert work == f"{sync.workitem_for(req)}:{drawing}:{digest}"
    with pytest.raises(ValueError):
        sync.save_workitem(req, drawing, "A" * 64)
    with pytest.raises(ValueError):
        sync.save_workitem(req, "nope", digest)
    manifest = {"versions": [{"v": 4, "workitem_id": work}, {"v": True, "workitem_id": work}]}
    assert sync.linked_store_entry(manifest, work)["v"] == 4
    assert sync.linked_store_entry(manifest, work + "x") is None
    assert sync.linked_store_entry({"versions": None}, work) is None
    assert sync.entry_has_plan({"plan_sha256": "b" * 64}) is True
    assert sync.entry_has_plan({"plan_sha256": None}) is False
    assert sync.entry_has_plan(None) is False


def test_linked_store_version():
    req_a = str(uuid.uuid4())
    req_b = str(uuid.uuid4())
    workitem_a = sync.workitem_for(req_a)
    workitem_b = sync.workitem_for(req_b)
    
    manifest = {
        "versions": [
            {"v": 1, "workitem_id": None},
            {"v": 2, "workitem_id": workitem_a},
            {"v": 3, "workitem_id": workitem_b},
            {"v": True, "workitem_id": workitem_b} # Should be skipped
        ]
    }
    
    assert sync.linked_store_version(manifest, req_a) == 2
    assert sync.linked_store_version(manifest, req_b) == 3
    assert sync.linked_store_version(manifest, str(uuid.uuid4())) is None
    
    # Invalid manifest
    assert sync.linked_store_version(None, req_a) is None
    assert sync.linked_store_version({"versions": "not a list"}, req_a) is None

def test_sync_note():
    project_id = "p" * 500
    parent = "v1"
    note = sync.sync_note(project_id, parent)
    assert len(note) <= 200
    assert note.startswith("Studio project save (project ppppp")

def test_refusal_for_store_response():
    # 409
    ref409 = sync.refusal_for_store_response(409, None)
    assert ref409.code == "STORE_DIVERGED"
    assert ref409.status == 409
    assert ref409.retryable is False
    
    # 422 with detail
    ref422 = sync.refusal_for_store_response(422, {"error": "x"})
    assert ref422.code == "STORE_DIVERGED"
    assert ref422.message.endswith("(x)")
    # The real drawings-route err envelope nests the message.
    env = sync.refusal_for_store_response(422, {"ok": False, "error": {"code": "BAD_PARAMS", "message": "y"}})
    assert env.code == "STORE_DIVERGED" and env.message.endswith("(y)")
    
    # 403
    ref403 = sync.refusal_for_store_response(403, None)
    assert ref403.code == "STORE_LOCKED"
    assert ref403.retryable is True
    
    # 503
    ref503 = sync.refusal_for_store_response(503, None)
    assert ref503.code == "STORE_UNAVAILABLE"
    assert ref503.status == 503
    assert ref503.retryable is True
    
    # 500
    ref500 = sync.refusal_for_store_response(500, None)
    assert ref500.code == "STORE_SYNC_FAILED"
    assert ref500.status == 502
    
    # body not a dict
    ref_bad_body = sync.refusal_for_store_response(500, "not a dict")
    assert ref_bad_body.code == "STORE_SYNC_FAILED"

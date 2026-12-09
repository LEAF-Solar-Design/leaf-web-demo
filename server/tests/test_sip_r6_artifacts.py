"""Project artifact schemas, actual producers, immutable storage and verified downloads."""
from copy import deepcopy
from hashlib import sha256
from io import BytesIO
import json
from uuid import UUID
from xml.etree import ElementTree
from zipfile import ZipFile

import pytest
import solar_artifacts as standalone
import solar_project_artifacts as artifacts
import solar_project_context as project
import solar_project_read as read
from leaf_cloud_client import canonical_bytes
from solar_design_graph import GraphValidationError, _copy_json
import test_sip_r6_read as reads
import test_w1_design_graph as design_cases
import test_w1_equipment as equipment_cases
import test_w1_sizing_groups as sizing_cases
import test_solar_tool_electrical_schedules as schedules_cases


@pytest.fixture
def lane(monkeypatch):
    s = reads.setup(monkeypatch)
    immutable(s, monkeypatch)
    return s


def immutable(s, monkeypatch):
    monkeypatch.setattr(s, "custody_patch", monkeypatch, raising=False)
    def put(key, content):
        s.writes.append(key)
        if key in s.blobs and s.blobs[key] != content:
            raise standalone.store.ImmutableConflict("immutable output")
        s.blobs[key] = content
    monkeypatch.setattr(s, "put_if_absent_or_verify", put)


def string_source(s):
    ctx = reads.tools_cases.assigned_parent(s,
        equipment_cases.case.__wrapped__(design_cases.graph.__wrapped__()))
    ctx = reads.tools_cases.canonical_custody(s, s.custody_patch, ctx.graph)
    ctx = reads.tools_cases.commit(s, "solar-homeruns", {"expected_rev": ctx.graph["rev"]}, ctx)[2]
    s.ctx = reads.tools_cases.commit(s, "solar-schedule",
        {"expected_rev": ctx.graph["rev"], "insertion_point": [0, 0, 0]}, ctx)[2]
    return s.ctx


_I7_GLOBAL_TEMPLATE = None


def global_source(s, monkeypatch):
    global _I7_GLOBAL_TEMPLATE
    if _I7_GLOBAL_TEMPLATE is None:
        recorded = sizing_cases.passing.__wrapped__()
        with monkeypatch.context() as patch:
            sizing_cases.service.__wrapped__(patch, recorded)
            _I7_GLOBAL_TEMPLATE = schedules_cases.build_i7(design_cases.graph.__wrapped__(), recorded)
    original = _copy_json(_I7_GLOBAL_TEMPLATE)
    ctx = reads.tools_cases.canonical_custody(s, monkeypatch, original)
    s.ctx = reads.tools_cases.commit(s, "solar-settings", {"expected_rev": ctx.graph["rev"],
        "project_changes": {"name": original["project"]["name"]}}, ctx)[2]
    return s.ctx


def make(s, *, tool=reads.CALC, value=None, request="c" * 64):
    binding = artifacts.project_artifact_binding(s.ctx, tool, reads.tools_cases.manifest(tool), request)
    sink = artifacts.ProjectArtifactSink(s, binding)
    value = value or standalone.ArtifactOutput({"status": "ok"}, "application/json", "Output.json", b'{"ok":true}')
    prepared = sink.prepare(value)
    sink.finish(prepared)
    return sink, prepared


def save(s, **kwargs):
    sink, prepared = make(s, **kwargs)
    sink.commit()
    return prepared


def download(s, artifact_id, **kwargs):
    return artifacts.read_project_artifact(s.tenant, s.project, s.drawing, artifact_id, **kwargs)


def metadata_key(prepared):
    return artifacts._key(prepared.meta, prepared.meta["artifact_id"])


def blob_key(prepared):
    return artifacts._key(prepared.meta, prepared.meta["content_sha256"], blob=True)


@pytest.mark.parametrize("damage", ["truncated", "replaced", "missing"])
def test_repair_refuses_shared_blob_damage_during_publication(lane, monkeypatch, damage):
    string_source(lane)

    def export(version):
        return reads.output(lane, "solar-string-data", {}, version=version)["artifact"]

    first_version = lane.head
    first = export(first_version)
    _, _, lane.ctx = reads.tools_cases.commit(lane, "solar-settings", {
        "expected_rev": lane.ctx.graph["rev"],
        "project_changes": {"name": "Edited roof"},
    }, lane.ctx)
    second = export(lane.head)
    assert first["artifact_id"] != second["artifact_id"]
    assert first["content_sha256"] == second["content_sha256"]
    blob = artifacts._key(first, first["content_sha256"], blob=True)
    repaired_meta = artifacts._key(first, first["artifact_id"])
    original = dict(lane.blobs)
    content = original[blob]
    del lane.blobs[repaired_meta]
    store_write = lane.put_if_absent_or_verify

    def publish_then_damage(key, data):
        store_write(key, data)
        if key != repaired_meta:
            return
        if damage == "missing":
            del lane.blobs[blob]
        elif damage == "truncated":
            lane.blobs[blob] = content[:-1]
        else:
            lane.blobs[blob] = bytes([content[0] ^ 1]) + content[1:]

    with monkeypatch.context() as patch:
        patch.setattr(lane, "put_if_absent_or_verify", publish_then_damage)
        reads.refused("ARTIFACT_CORRUPT", lambda: export(first_version))
    for ref in (first, second):
        reads.refused("ARTIFACT_CORRUPT", lambda: download(lane, ref["artifact_id"]))
    for key in original.keys() - {blob}:
        assert lane.blobs[key] == original[key]

    lane.blobs[blob] = content
    assert export(first_version) == first
    assert lane.blobs == original
    for ref in (first, second):
        assert download(lane, ref["artifact_id"])[1] == content


def test_sip_r6_artifact_uuid_binding(lane):
    sink, prepared = make(lane)
    assert set(sink.binding) == {"schema", "organization_id", "project_id", "drawing_id",
        "source_version_id", "source_intake_sha256", "graph_sha256", "tool", "tool_manifest_sha256", "request_sha256"}
    assert set(prepared.meta) == set(sink.binding) | {
        "artifact_id", "media_type", "filename", "byte_length", "content_sha256"}
    assert set(prepared.ref) == {"schema", "organization_id", "project_id", "drawing_id",
        "source_version_id", "source_intake_sha256", "graph_sha256", "artifact_id",
        "media_type", "filename", "byte_length", "content_sha256", "download"}
    binding_bytes = json.dumps(sink.binding, sort_keys=True, separators=(",", ":"),
                              ensure_ascii=False, allow_nan=False).encode("utf-8")
    assert prepared.meta["artifact_id"] == sha256(binding_bytes).hexdigest()
    for key in artifacts._IDS:
        assert str(UUID(prepared.ref[key])) == prepared.ref[key]
    assert prepared.ref["source_intake_sha256"] == lane.ctx.intake_sha256
    assert prepared.ref["graph_sha256"] == lane.ctx.graph_sha256
    assert prepared.meta["schema"] == artifacts.ARTIFACT_SCHEMA
    assert prepared.ref["schema"] == artifacts.REF_SCHEMA
    assert prepared.ref["download"] == (
        f"/api/projects/{lane.project}/drawings/{lane.drawing}/solar-artifacts/{prepared.meta['artifact_id']}")
    assert prepared.meta_bytes == canonical_bytes(prepared.meta)
    for field, value in (("source_version_id", "1"), ("source_version_id", "00000000-0000-0000-0000-000000ABCDEF"),
                         ("graph_sha256", "A" * 64), ("tool_manifest_sha256", "a" * 64)):
        binding = {**sink.binding, field: value}
        if value != sink.binding[field]:
            reads.refused("ARTIFACT_INVALID", lambda: artifacts.ProjectArtifactSink(lane, binding))


def test_sip_r6_artifact_producers(lane, monkeypatch):
    string_source(lane)
    tools = [("solar-string-data", "StringData.json", 973)]
    for tool, filename, count in tools:
        expected = reads.local._load_builtin(tool).run(_copy_json(lane.ctx.graph), {})
        result = reads.run(lane, tool, {})["result"]
        reference = result["output"]["artifact"]
        meta, content = download(lane, reference["artifact_id"])
        assert content == expected.content and meta["filename"] == filename and len(content) == count
        assert result["output"]["summary"] == expected.summary
    global_source(lane, monkeypatch)
    for tool, filename, count in (("solar-electrical-schedules", "ElectricalSchedules.json", 19514),
                                 ("solar-cable-export", "CableExport.xlsx", 34559)):
        expected = reads.local._load_builtin(tool).run(_copy_json(lane.ctx.graph), {})
        result = reads.run(lane, tool, {})["result"]
        meta, content = download(lane, result["output"]["artifact"]["artifact_id"], current=True)
        assert content == expected.content and meta["filename"] == filename and len(content) == count
        assert meta["media_type"] == expected.media_type
        assert result["output"]["summary"] == expected.summary
        if filename.endswith("xlsx"):
            with ZipFile(BytesIO(content)) as book:
                rows = [len(ElementTree.fromstring(book.read(f"xl/worksheets/sheet{i}.xml")).findall(
                    ".//{http://schemas.openxmlformats.org/spreadsheetml/2006/main}row")) for i in range(1, 5)]
            assert rows == [520, 37, 179, 1]


def test_sip_r6_solaredge_schedule_binds_saved_version(lane):
    graph = schedules_cases.solaredge_layout(design_cases.graph.__wrapped__(), "partial")
    lane.set_parent(reads.tools_cases.embedded(graph))
    version = lane.parent.version_id
    context = reads.graph_adapter.resolve_project_graph_context(lane.context(version))
    result = reads.run(lane, "solar-electrical-schedules", {}, version=version)["result"]
    reference = result["output"]["artifact"]
    meta, content = download(lane, reference["artifact_id"])
    assert meta["source_version_id"] == reference["source_version_id"] == result["input_version_id"] == str(version)
    assert reference["graph_sha256"] == result["graph_sha256"] == context.graph_sha256
    assert reference["content_sha256"] == sha256(content).hexdigest()
    table, = json.loads(content)["tables"]
    assert {row[0]: row[3] for row in table["cells"][2:]} == {
        graph["strings"][0]["id"]: "Assigned", graph["strings"][1]["id"]: "Unassigned",
    }
    assert result["drawing_changed"] is False


def test_sip_r6_artifact_immutable_storage(lane):
    before = list(lane.writes)
    sink, prepared = make(lane)
    assert lane.writes == before
    sink.commit()
    assert lane.writes[len(before):] == [blob_key(prepared), metadata_key(prepared)]
    saved = deepcopy(lane.blobs)
    sink.commit()
    assert lane.blobs == saved
    assert make(lane)[1].ref == prepared.ref
    changed = {**sink.binding, "source_version_id": str(UUID(int=9001))}
    other = artifacts.ProjectArtifactSink(lane, changed).prepare(
        standalone.ArtifactOutput({}, "application/json", "Output.json", b"{}"))
    assert other.meta["artifact_id"] != prepared.meta["artifact_id"]
    changed["source_intake_sha256"] = "d" * 64
    third = artifacts.ProjectArtifactSink(lane, changed).prepare(
        standalone.ArtifactOutput({}, "application/json", "Output.json", b"{}"))
    assert third.meta["artifact_id"] != other.meta["artifact_id"]
    conflict, _ = make(lane, value=standalone.ArtifactOutput({}, "application/json", "Output.json", b"{}"))
    reads.refused("ARTIFACT_CONFLICT", conflict.commit)
    assert lane.blobs[metadata_key(prepared)] == prepared.meta_bytes


def test_sip_r6_artifact_integrity(lane):
    prepared = save(lane)
    for field, value in (("schema", standalone.ARTIFACT_SCHEMA), ("byte_length", 99),
                         ("byte_length", True), ("content_sha256", "z" * 64),
                         ("source_intake_sha256", "d" * 64), ("source_version_id", "7"),
                         ("media_type", "text/plain"), ("filename", "../Output.json"),
                         ("project_id", str(UUID(int=999))), ("surprise", 1)):
        lane.blobs[metadata_key(prepared)] = canonical_bytes({**prepared.meta, field: value})
        reads.refused("ARTIFACT_CORRUPT", lambda: download(lane, prepared.meta["artifact_id"]))
    for raw in (prepared.meta_bytes + b" ", b'{"schema":1,"schema":2}', b"[]", b"{", b"x" * 4097):
        lane.blobs[metadata_key(prepared)] = raw
        reads.refused("ARTIFACT_CORRUPT", lambda: download(lane, prepared.meta["artifact_id"]))
    lane.blobs[metadata_key(prepared)] = prepared.meta_bytes
    for raw in (b"{}", prepared.content + b" ", b"x" * len(prepared.content)):
        lane.blobs[blob_key(prepared)] = raw
        reads.refused("ARTIFACT_CORRUPT", lambda: download(lane, prepared.meta["artifact_id"]))
    lane.blobs[blob_key(prepared)] = prepared.content
    assert download(lane, prepared.meta["artifact_id"])[1] == prepared.content


@pytest.mark.parametrize("case", ["missing", "truncated", "wrong_source", "valid_unequal",
                                  "missing_blob", "exact_winner", "unequal_winner"])
def test_sip_r6_historical_artifact_metadata_repair(lane, monkeypatch, tmp_path, case):
    string_source(lane)
    backend = standalone.store.FilesystemBackend(str(tmp_path))
    monkeypatch.setattr(artifacts, "_backend", lambda org: backend)
    version = lane.head
    context = lane.ctx
    first = reads.output(lane, "solar-string-data", {}, version=version)["artifact"]
    _, _, lane.ctx = reads.tools_cases.commit(lane, "solar-settings", {
        "expected_rev": context.graph["rev"], "project_changes": {"name": "Edited roof"},
    }, context)
    head = lane.head
    peer = reads.output(lane, "solar-string-data", {}, version=head)["artifact"]
    assert first["artifact_id"] != peer["artifact_id"]
    assert first["content_sha256"] == peer["content_sha256"]

    key = artifacts._key(first, first["artifact_id"])
    peer_key = artifacts._key(peer, peer["artifact_id"])
    blob = artifacts._key(first, first["content_sha256"], blob=True)
    original = backend.get(key)
    peer_metadata = backend.get(peer_key)
    content = backend.get(blob)
    meta = json.loads(original)
    binding = {name: meta[name] for name in artifacts._BINDING_KEYS}
    binding["schema"] = artifacts.BINDING_SCHEMA
    repair = artifacts.ProjectArtifactSink(backend, binding)
    output = reads.local._load_builtin("solar-string-data").run(deepcopy(context.graph), {})
    prepared = repair.prepare(output)
    assert prepared.meta_bytes == original and prepared.content == content
    repair.finish(prepared)
    unequal = canonical_bytes({**meta, "filename": "OtherStringData.json"})

    if case == "missing":
        backend.delete(key)
    else:
        observed = {
            "wrong_source": canonical_bytes({**meta, "source_version_id": str(head)}),
            "valid_unequal": unequal,
        }.get(case, original[:-1])
        backend.put(key, observed)
        reads.refused("ARTIFACT_CONFLICT", repair.commit)
        assert backend.get(key) == observed
    assert download(lane, peer["artifact_id"])[1] == content
    if case == "missing_blob":
        backend.delete(blob)
    if case in {"exact_winner", "unequal_winner"}:
        concurrent = standalone.store.FilesystemBackend(str(tmp_path))
        replace = backend.replace_immutable_if_matches

        def replace_after_winner(key, expected, payload):
            winner = original if case == "exact_winner" else unequal
            assert concurrent.replace_immutable_if_matches(key, expected, winner)
            return replace(key, expected, payload)

        monkeypatch.setattr(backend, "replace_immutable_if_matches", replace_after_winner)

    commit = lambda: repair.commit(repair_damaged_metadata=True)
    if case in {"valid_unequal", "unequal_winner", "missing_blob"}:
        reads.refused("ARTIFACT_CONFLICT", commit)
        assert backend.get(key) == (observed if case == "missing_blob" else unequal)
    else:
        assert commit() == first
        assert commit() == first
        assert backend.get(key) == original
        assert download(lane, first["artifact_id"])[1] == content
    assert backend.get(peer_key) == peer_metadata
    if case == "missing_blob":
        assert not backend.exists(blob)
    else:
        assert backend.get(blob) == content
        assert download(lane, peer["artifact_id"])[1] == content
    assert lane.head == head


def test_sip_r6_artifact_historical_and_current(lane, monkeypatch):
    prepared = save(lane)
    assert download(lane, prepared.meta["artifact_id"], current=True)[1] == prepared.content
    lane.head = next(v.version_id for v in lane.versions.values() if v.seq == 2)
    assert download(lane, prepared.meta["artifact_id"])[1] == prepared.content
    reads.refused("ARTIFACT_STALE", lambda: download(lane, prepared.meta["artifact_id"], current=True))
    global_source(lane, monkeypatch)
    exported = reads.run(lane, "solar-cable-export", {})["result"]["output"]["artifact"]
    assert download(lane, exported["artifact_id"], current=True)[1][:4] == b"PK\x03\x04"
    with monkeypatch.context() as patch:
        def stale(graph):
            raise GraphValidationError("SOLAR_OUTPUT_NOT_CURRENT")
        patch.setattr(artifacts, "require_current_export", stale)
        reads.refused("SOLAR_OUTPUT_NOT_CURRENT", lambda: download(lane, exported["artifact_id"], current=True))
        assert download(lane, exported["artifact_id"])[1][:4] == b"PK\x03\x04"


def test_sip_r6_artifact_limits_and_failures(lane, monkeypatch):
    assert (artifacts.MAX_ARTIFACT_BYTES, artifacts.MAX_META_BYTES) == (16777216, 4096)
    for value, code in ((standalone.ArtifactOutput({}, "application/json", "../Bad.json", b"{}"),
                         "ARTIFACT_FILENAME_INVALID"),
                        (standalone.ArtifactOutput({}, "application/json", "Bad.json", b"bad"),
                         "ARTIFACT_CONTENT_MISMATCH"),
                        (standalone.ArtifactOutput({}, "text/csv", "Large.csv", b"a" * 16777217),
                         "ARTIFACT_TOO_LARGE")):
        reads.refused(code, lambda: make(lane, value=value))
    sink, prepared = make(lane, value=standalone.ArtifactOutput({}, "text/csv", "Limit.csv", b"a" * 16777216))
    assert len(prepared.content) == 16777216
    before = list(lane.writes)
    assert sink.finish(prepared) == prepared.ref and lane.writes == before
    with monkeypatch.context() as patch:
        patch.setattr(artifacts.write_loop, "drawing_mutations_refusal", lambda: {})
        reads.refused("ARTIFACT_WRITES_DRAINED", sink.commit)
    assert lane.writes == before
    reads.refused("ARTIFACT_NOT_FOUND", lambda: download(lane, "0" * 64))
    with monkeypatch.context() as patch:
        def unavailable(*args):
            raise OSError("private backend detail")
        patch.setattr(artifacts.write_loop, "upload_backend_for_tenant", unavailable)
        reads.refused("ARTIFACT_STORE_UNAVAILABLE", lambda: download(lane, "0" * 64))
    sink, prepared = make(lane, request="e" * 64)
    original = lane.put_if_absent_or_verify
    with monkeypatch.context() as patch:
        def metadata_failure(key, raw):
            if key.endswith(".json"):
                raise RuntimeError("private metadata detail")
            return original(key, raw)
        patch.setattr(lane, "put_if_absent_or_verify", metadata_failure)
        reads.refused("ARTIFACT_STORE_UNAVAILABLE", sink.commit)
    assert blob_key(prepared) in lane.blobs and metadata_key(prepared) not in lane.blobs
    reads.refused("ARTIFACT_NOT_FOUND", lambda: download(lane, prepared.meta["artifact_id"]))
    with monkeypatch.context() as patch:
        encode = artifacts.canonical_bytes
        patch.setattr(artifacts, "canonical_bytes", lambda value:
            b"x" * 4097 if value.get("schema") == artifacts.ARTIFACT_SCHEMA else encode(value))
        reads.refused("ARTIFACT_INVALID", lambda: make(lane))
    saved = save(lane)
    with monkeypatch.context() as patch:
        get = lane.get
        def unavailable_blob(key):
            if key == blob_key(saved):
                raise OSError("private blob detail")
            return get(key)
        patch.setattr(lane, "get", unavailable_blob)
        reads.refused("ARTIFACT_STORE_UNAVAILABLE", lambda: download(lane, saved.meta["artifact_id"]))
    monkeypatch.delenv("LEAF_SOLAR_PROJECT_RUN_ENABLED", raising=False)
    before = list(lane.reads)
    reads.refused("project_execution_disabled", lambda: download(lane, saved.meta["artifact_id"]))
    assert lane.reads == before

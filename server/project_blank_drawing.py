"""Free blank DXF publication through the canonical project version chain."""
from __future__ import annotations

import hashlib
import json
from uuid import UUID, uuid5

import intake_dxf
import mutation_plan
import platform_link
import project_drawing_editor as editor
import solar_project_context as project


def build_blank_dxf(name="blank", layers=("0",), insunits=None):
    if not isinstance(name, str) or not 1 <= len(name) <= 120 or any(ord(c) < 32 or ord(c) == 127 for c in name):
        raise ValueError("invalid drawing name")
    if not isinstance(layers, (list, tuple)) or not 1 <= len(layers) <= 32:
        raise ValueError("layers must contain 1..32 names")
    if any(not isinstance(layer, str) or not mutation_plan._LAYER_RE.fullmatch(layer) for layer in layers):
        raise ValueError("invalid layer name")
    if len(set(layer.casefold() for layer in layers)) != len(layers):
        raise ValueError("duplicate layer name")
    names = ["0", *(layer for layer in layers if layer != "0")]
    if len(names) > 32:
        raise ValueError("layers must contain at most 32 names including layer 0")
    if insunits is not None and (type(insunits) is not int or not 0 <= insunits <= 24):
        raise ValueError("invalid insertion units")
    value = {"dwg": name, "layers": names, "polylines": []}
    if insunits is not None:
        value["insunits"] = insunits
    return intake_dxf.intake_to_dxf(value)


def create_in_current_project(tenant, project_id, *, name="blank", layers=("0",), insunits=None,
                              request_id, auto_checkout=False, capability=None):
    org_id, actor = project._access(tenant, project_id, write=True)
    if project.write_loop.drawing_mutations_refusal() is not None:
        project.refuse("WRITES_DRAINED")
    raw = build_blank_dxf(name, layers, insunits)
    database = platform_link.platform_db()

    def replay(conn):
        with conn.cursor() as cur:
            cur.execute("SELECT drawing_id, version_id FROM drawing_versions WHERE org_id=%s "
                        "AND project_id=%s AND idempotency_key=%s AND deleted_at IS NULL LIMIT 1",
                        (org_id, project_id, "sip-r2:" + str(request_id)))
            return cur.fetchone()

    prior = database.run_transaction(replay)
    if prior is not None:
        saved, _digest = editor.read_dxf(tenant, project_id, prior["drawing_id"], prior["version_id"])
        if saved != raw:
            raise project.ProjectContextError("SIP_R2_IDEMPOTENCY_CONFLICT")
        context = project.resolve_context(tenant, project_id, prior["version_id"],
            drawing_id=prior["drawing_id"], write=True)
        return {"ok": True, "target": "current_project", "project_id": str(project_id),
                "drawing_id": str(prior["drawing_id"]),
                "drawing_version": context.binding.version.to_dict(), "drawing_mutated": True}

    def head(conn):
        with conn.cursor() as cur:
            cur.execute("SELECT a.drawing_id, v.version_id FROM drawing_artifacts a "
                        "JOIN drawing_versions v ON v.org_id=a.org_id AND v.project_id=a.project_id "
                        "AND v.drawing_id=a.drawing_id WHERE a.org_id=%s AND a.project_id=%s "
                        "AND a.status='active' AND v.deleted_at IS NULL ORDER BY v.seq DESC LIMIT 1",
                        (org_id, project_id))
            return cur.fetchone()

    current = database.run_transaction(head)
    if current is not None:
        drawing_id, parent_id = current["drawing_id"], current["version_id"]
        token = None
        try:
            if auto_checkout:
                _lease, token = project.acquire_project_checkout(tenant, project_id, drawing_id,
                    holder="leaf-studio-chat", ttl_s=60, takeover=False)
            elif not capability:
                project.refuse("CHECKOUT_REQUIRED")
            receipt = editor.save_dxf(tenant, project_id, drawing_id, parent_id, raw,
                request_id=request_id, capability=token or capability)
        finally:
            if token is not None:
                project.release_project_checkout(tenant, project_id, drawing_id,
                    checkout_capability_token=token)
        return {"ok": True, "target": "current_project", "project_id": str(project_id),
                "drawing_id": str(drawing_id), "drawing_version": receipt["drawing_version"],
                "drawing_mutated": True}

    drawing_id = uuid5(project_id, "blank-drawing:" + str(request_id))
    intake = editor._parse(raw, drawing_id)
    source_sha, intake_sha = editor._sha(raw), editor._sha(intake)
    graph = project.graph_store()
    source_key = graph.publication_source_key(org_id, project_id, drawing_id, source_sha)
    intake_key = graph.publication_intake_key(org_id, project_id, drawing_id, intake_sha)
    backend = editor._backend(org_id)
    params_sha = hashlib.sha256(json.dumps({"name": name, "layers": list(layers),
        "insunits": insunits}, sort_keys=True).encode()).hexdigest()

    def publish(conn):
        def durable():
            backend.put_if_absent_or_verify(source_key, raw)
            backend.put_if_absent_or_verify(intake_key, intake)
            editor._verified_bytes(backend, source_key, source_sha)
            project._load_intake(org_id, intake_key, intake_sha)
        return graph.publish_initial_version(org_id, project_id, drawing_id,
            actor_binding_id=actor, request_id=request_id, intake_sha256=intake_sha,
            source_sha256=source_sha, parameters_sha256=params_sha, conn=conn, before_new=durable)

    with project.write_loop.drawing_mutation_refusal_guard() as refusal:
        if refusal is not None:
            project.refuse("WRITES_DRAINED")
        version = database.run_transaction(publish)
    return {"ok": True, "target": "current_project", "project_id": str(project_id),
            "drawing_id": str(drawing_id), "drawing_version": version.to_dict(),
            "drawing_mutated": True}


def create_as_new_project(tenant, *, name="blank", layers=("0",), insunits=None, request_id):
    from leaf_platform import project_lifecycle
    if getattr(tenant, "verified_demo", False) or platform_link._resolve_trial_actor(tenant) is not None:
        raise platform_link.ProjectSessionForbidden("guest and demo projects cannot be created")
    binding = platform_link.resolve_caller_binding(tenant)
    org_id = UUID(str(tenant))
    if binding is None or binding.platform_tenant_id != org_id:
        raise platform_link.ProjectSessionForbidden("project identity unavailable")
    try:
        created = project_lifecycle.create_blank_project(org_id, binding.binding_id,
            name=name, idempotency_key="blank-proj:" + str(request_id))
    except project_lifecycle.LifecycleForbidden:
        raise platform_link.ProjectSessionForbidden("project creation denied") from None
    project_id = UUID(created["project"]["project_id"])
    result = create_in_current_project(tenant, project_id, name=name, layers=layers,
        insunits=insunits, request_id=uuid5(request_id, "v1"))
    return {**result, "target": "new_project", "project": created["project"],
            "project_created": True}

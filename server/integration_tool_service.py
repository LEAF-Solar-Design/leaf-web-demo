"""Fixed, turn-bound integration reads and recipe saves. No setup at import.

Only trusted application code can inject dependencies. Request data never selects
custody, authority, HTTP clients, origins, or a permission implementation.
"""
from __future__ import annotations

import asyncio
import base64
from contextvars import ContextVar
import hashlib
from dataclasses import dataclass
from functools import lru_cache
import json
import logging
import math
from pathlib import Path
import re
import secrets
import time
import httpx
from urllib.parse import quote, quote_plus, unquote, unquote_plus
from uuid import UUID, uuid4

import deps
import entitlements
import platform_link
import session_store
import turn_runner
import agent_gate
import project_original_structure as original_structure

try:
    from . import integration_turn_grant_crypto as crypto
    from .integration_config import IntegrationConfigError, load_integration_config
except ImportError:
    import integration_turn_grant_crypto as crypto
    from integration_config import IntegrationConfigError, load_integration_config

platform_link._ensure_platform_package()
from leaf_platform.integration_turn_grant_store import (
    Authority, CURRENT_OPERATIONS, IntegrationTurnGrantStore, authority_compatible,
)

REQUEST_CAP = 128 * 1024
RESPONSE_CAP = 256 * 1024
DATASET_ROW_BUDGET = 1000
DATASET_ROW_BYTE_BUDGET = 64 * 1024
DATASET_TOTAL_BYTE_BUDGET = RESPONSE_CAP
CURSOR_BYTE_BUDGET = 1024
_PRIVATE_CATALOG_HTTP = ContextVar("private_catalog_http", default=False)


def _allow_wire_diagnostic(record):
    # HTTPX logs full URLs and reason phrases, and httpcore traces headers
    # and exception details. Only this request's transport diagnostics are private.
    return not _PRIVATE_CATALOG_HTTP.get()


for _wire_logger in ("httpx", "httpcore.connection", "httpcore.http11", "httpcore.http2",
                     "httpcore.proxy", "httpcore.socks"):
    logging.getLogger(_wire_logger).addFilter(_allow_wire_diagnostic)


STATUS = {"invalid_input": 400, "unauthenticated": 401, "denied": 403,
          "unavailable": 503, "conflict": 409, "invalid_response": 502,
          "timeout": 504, "response_too_large": 502, "not_found": 404,
          "outcome_unknown": 502, "deleted_conflict": 409}


class ReadFailure(Exception):
    """Only a fixed category may cross an internal boundary."""


class IncompleteInventory(ReadFailure):
    def __init__(self, pages_read):
        super().__init__("incomplete_inventory")
        self.pages_read = pages_read


class PartialResponse(ReadFailure):
    """The provider disconnected after yielding bytes from this response."""


class DefiniteHTTPFailure(ReadFailure):
    """A save was explicitly rejected by the application service."""


def failure(code):
    return {"error": {"code": code, "correlationId": str(uuid4())}}


def project_gate(verdict):
    """Project the shared gate producer onto the integration wire contract."""
    if type(verdict) is not dict or verdict.get("decision") not in {"allow", "deny", "awaiting_approval"}:
        raise ReadFailure("invalid_response")
    projected = {"decision": verdict["decision"]}
    for key, limit in (("reason", 512), ("policy", 128)):
        value = verdict.get(key)
        if value is not None:
            if type(value) is not str:
                raise ReadFailure("invalid_response")
            projected[key] = value[:limit]
    rung = verdict.get("rung")
    if rung is not None:
        if type(rung) is not int or not 0 <= rung <= 7:
            raise ReadFailure("invalid_response")
        projected["rung"] = rung
    if verdict["decision"] == "awaiting_approval":
        confirmation = verdict.get("confirmation_id")
        if type(confirmation) is not str or not re.fullmatch(r"[a-f0-9]{16}", confirmation):
            raise ReadFailure("invalid_response")
        projected["confirmation_id"] = confirmation
    return projected


def _pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError()
        result[key] = value
    return result


def _nonfinite(_):
    raise ValueError()


def strict_json(raw):
    value = json.loads(raw.decode("utf-8"), object_pairs_hook=_pairs, parse_constant=_nonfinite)
    # Also reject numeric overflow (1e999 is accepted by json.loads).
    json.dumps(value, allow_nan=False)
    return value


def _local_refs(value):
    if isinstance(value, dict):
        if "$ref" in value and (not isinstance(value["$ref"], str)
                                or not value["$ref"].startswith("#/$defs/")):
            raise ValueError()
        for item in value.values():
            _local_refs(item)
    elif isinstance(value, list):
        for item in value:
            _local_refs(item)


@lru_cache(maxsize=4)
def _validator(name):
    # Lazy: startup and disabled integration calls do not read contracts.
    from jsonschema import Draft202012Validator
    document = strict_json((Path(__file__).resolve().parents[1]
                            / "contract/assistant.schema.json").read_bytes())
    _local_refs(document)
    schema = {"$defs": document["$defs"], "$ref": "#/$defs/" + name}
    return Draft202012Validator(schema)


def validate(name, value):
    if not _validator(name).is_valid(value):
        raise ReadFailure("invalid_input")


def normalize(operation, value):
    if type(value) is not dict:
        raise ReadFailure("invalid_input")
    confirmation = value.get("confirmation_id")
    if "confirmation_id" in value and (type(confirmation) is not str
                                        or re.fullmatch(r"[0-9a-f]{16}", confirmation) is None):
        raise ReadFailure("invalid_input")
    if operation in {"datasets", "action_catalog"}:
        if set(value) - {"limit", "after", "confirmation_id"}:
            raise ReadFailure("invalid_input")
        limit = value.get("limit", 50)
        if type(limit) is not int or not 1 <= limit <= 50:
            raise ReadFailure("invalid_input")
        args = {"operation": operation, "limit": limit}
        if "after" in value:
            after = value["after"]
            if (type(after) is not str or not 1 <= len(after) <= CURSOR_BYTE_BUDGET
                    or re.fullmatch(r"[A-Za-z0-9_-]+", after) is None):
                raise ReadFailure("invalid_input")
            args["after"] = after
    elif operation in {"original_inspect", "original_import"}:
        allowed = {"material_id", "confirmation_id"}
        if operation == "original_import":
            allowed |= {"sha256", "definition", "mapping", "selection"}
        if set(value) - allowed or "material_id" not in value:
            raise ReadFailure("invalid_input")
        try:
            canonical_uuid(value["material_id"])
            args = strict_json(json.dumps(value, allow_nan=False).encode("utf-8"))
        except (ValueError, TypeError, UnicodeError, ReadFailure):
            raise ReadFailure("invalid_input") from None
        args.pop("confirmation_id", None)
        if operation == "original_import":
            validate_original_import(args)
    elif operation == "elements":
        if set(value) - {"recipe", "expectedRevision", "confirmation_id"} or "recipe" not in value:
            raise ReadFailure("invalid_input")
        validate("IntegrationElementV1", value["recipe"])
        args = {"recipe": value["recipe"]}
        if "expectedRevision" in value:
            revision = value["expectedRevision"]
            if type(revision) is not int or not 1 <= revision <= 9007199254740991:
                raise ReadFailure("invalid_input")
            args["expectedRevision"] = revision
        # Snapshot the complete recipe before any permission callback runs.
        try:
            args = strict_json(json.dumps(args, allow_nan=False).encode("utf-8"))
        except (TypeError, ValueError, UnicodeError):
            raise ReadFailure("invalid_input") from None
        if len(json.dumps(args, separators=(",", ":")).encode("utf-8")) > REQUEST_CAP:
            raise ReadFailure("invalid_input")
    elif operation == "query":
        if set(value) - {"dataset_ref", "query", "confirmation_id"} or not {"dataset_ref", "query"} <= set(value):
            raise ReadFailure("invalid_input")
        validate("IntegrationRefV1", value["dataset_ref"])
        validate("DatasetQueryV1", value["query"])
        args = {"operation": "query", "dataset_ref": value["dataset_ref"], "query": value["query"]}
    else:
        raise ReadFailure("invalid_input")
    if confirmation is not None:
        args["confirmation_id"] = confirmation
    return args


def canonical_uuid(value):
    if type(value) is not str or len(value) != 36 or str(UUID(value)) != value or UUID(value).int == 0:
        raise ReadFailure("denied")
    return value


def validate_original_import(args):
    if not {"sha256", "definition", "mapping"} <= args.keys():
        raise ReadFailure("invalid_input")
    validate("DatasetDefinitionV1", args["definition"])
    validate("TransformMappingV1", args["mapping"])
    definition, mapping = args["definition"], args["mapping"]
    lineage = definition["lineage"]
    ids = [field["id"] for field in definition["fields"]]
    mapped = [field["field_id"] for field in mapping["fields"]]
    by_id = {field["id"]: field for field in definition["fields"]}
    if (type(args["sha256"]) is not str or re.fullmatch(r"[a-f0-9]{64}", args["sha256"]) is None
            or lineage.get("kind") != "project_material"
            or lineage.get("material_id") != args["material_id"] or lineage.get("sha256") != args["sha256"]
            or len(set(ids)) != len(ids) or sorted(ids) != sorted(mapped)
            or len(set(definition["key_fields"])) != len(definition["key_fields"])):
        raise ReadFailure("invalid_input")
    reserved = {"__proto__", "prototype", "constructor"}
    for entry in mapping["fields"]:
        parts = entry["pointer"][1:].split("/") if entry["pointer"] else []
        if (entry["field_id"] in reserved or len(parts) > 32 or any(
                part.replace("~1", "/").replace("~0", "~") in reserved for part in parts)):
            raise ReadFailure("invalid_input")
    for key in definition["key_fields"]:
        field = by_id.get(key)
        if not field or field["nullable"] or field["type"]["kind"] not in {"identifier", "text", "count"}:
            raise ReadFailure("invalid_input")
    if "time_field" in definition:
        field = by_id.get(definition["time_field"])
        if not field or field["type"]["kind"] not in {"date", "instant"}:
            raise ReadFailure("invalid_input")
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
    try:
        ZoneInfo(definition["reporting_time_zone"])
    except (ValueError, ZoneInfoNotFoundError):
        raise ReadFailure("invalid_input") from None
    if "selection" in args:
        selection = args["selection"]
        pointer = selection.get("records_pointer") if type(selection) is dict else None
        if (type(selection) is not dict or set(selection) != {"records_pointer"}
                or type(pointer) is not str or len(pointer) > 1024
                or (pointer and not pointer.startswith("/")) or re.search(r"~(?:[^01]|$)", pointer)):
            raise ReadFailure("invalid_input")
        parts = pointer[1:].split("/") if pointer else []
        if len(parts) > 32 or any(part.replace("~1", "/").replace("~0", "~") in
                                  {"__proto__", "prototype", "constructor"} for part in parts):
            raise ReadFailure("invalid_input")
        if not pointer:
            del args["selection"]
    body = {key: args[key] for key in ("definition", "mapping", "selection") if key in args}
    if len(json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) > 65536:
        raise ReadFailure("invalid_input")


def original_material(authority, args):
    from leaf_platform import project_reference_materials as metadata
    from leaf_platform.project_lifecycle import LifecycleForbidden, LifecycleUnavailable
    try:
        material = metadata.get_material(authority.tenant_id, authority.project_id,
                                         authority.binding_id, args["material_id"])
    except (LifecycleForbidden, LifecycleUnavailable):
        raise ReadFailure("denied") from None
    if (not material or material.get("org_id") != authority.tenant_id
            or material.get("project_id") != authority.project_id
            or material.get("material_id") != args["material_id"]):
        raise ReadFailure("denied")
    if (material.get("media_type") != "application/json" or type(material.get("byte_size")) is not int
            or not 0 < material["byte_size"] <= original_structure.MAX_BYTES):
        raise ReadFailure("invalid_input")
    if "sha256" in args and args["sha256"] != material.get("sha256"):
        raise ReadFailure("conflict")
    if "definition" in args and args["definition"]["lineage"]["byte_length"] != material["byte_size"]:
        raise ReadFailure("invalid_input")
    return material


def original_gate_args(operation, args):
    # Gate and audit only bounded material/dataset metadata, never file values.
    if operation == "original_inspect":
        projected = {"operation": "datasets", "limit": 1}
    else:
        definition = args["definition"]
        projected = {"material_id": args["material_id"], "sha256": args["sha256"],
                     "dataset_id": definition["id"], "dataset_version": definition["version"],
                     "field_count": len(definition["fields"]),
                     "record_pointer": args.get("selection", {}).get("records_pointer", "")}
    if "confirmation_id" in args:
        projected["confirmation_id"] = args["confirmation_id"]
    return projected


def authority_headers(tenant, session, turn):
    canonical_uuid(tenant)
    for value in (session, turn):
        if (type(value) is not str or not 1 <= len(value) <= 200
                or value != value.strip() or any(ord(c) < 32 or ord(c) == 127 for c in value)):
            raise ReadFailure("invalid_input")
    return tenant, session, turn


@dataclass(frozen=True)
class Current:
    authority: Authority
    tier: str
    capabilities: dict


def resolve_current(tenant_id, session_id, turn_id, *, write=False):
    settings = None
    try:
        settings = load_integration_config()
    except IntegrationConfigError:
        pass
    if settings is None or not settings.enabled:
        raise ReadFailure("unavailable")
    if not deps.auth_live():
        raise ReadFailure("unauthenticated")
    authority_headers(tenant_id, session_id, turn_id)
    session = session_store.get_session(session_id)
    if (not session or session.get("session_id") != session_id
            or session.get("org_id") != tenant_id or not session.get("project_id")):
        raise ReadFailure("denied")
    project = canonical_uuid(session["project_id"])
    subject = session_store.active_turn_subject(
        session_id, turn_id, session["tenant_id"], turn_runner.turn_max_s())
    if not subject:
        raise ReadFailure("conflict")
    tenant, tier = deps.resolve_active_platform_tenant_authority(subject)
    if tenant != tenant_id:
        raise ReadFailure("denied")
    context = deps.TenantContext(tenant_id, org_id=tenant_id, tier=tier,
                               subject=subject, authority_resolved=True)
    binding = platform_link.resolve_caller_binding(context)
    if (binding is None or binding.status != "active" or binding.external_authority != "auth0"
            or binding.external_subject != subject or str(binding.platform_tenant_id) != tenant_id):
        raise ReadFailure("denied")
    allowed = None
    try:
        allowed = platform_link.require_project_session_access(session, context, write=write, binding=binding)
    except (platform_link.ProjectSessionForbidden, LookupError):
        pass
    if allowed is None:
        raise ReadFailure("denied")
    caps = entitlements.entitlements_for(tier)
    if caps.get("converse") is not True:
        raise ReadFailure("denied")
    authority = Authority(tenant_id, project, str(binding.platform_user_id), str(binding.binding_id),
                          "auth0", subject, session_id, turn_id,
                          settings.api_origin,
                          operations=CURRENT_OPERATIONS)
    return Current(authority, tier, caps)


def _check_bound_authority(binding, current, fresh, required, now):
    if (fresh != current or not authority_compatible(binding.authority, fresh.authority)
            or required not in binding.authority.operations
            or required not in fresh.authority.operations
            or not binding.issued_at <= now < binding.expires_at):
        raise ReadFailure("denied")
    return fresh


def _date(value, instant=False):
    pattern = (r"[0-9]{4}-[0-9]{2}-[0-9]{2}T(?:[01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9](?:\.[0-9]+)?Z"
               if instant else r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
    if type(value) is not str or re.fullmatch(pattern, value) is None:
        return False
    year, month, day = map(int, value[:10].split("-"))
    leap = year % 4 == 0 and (year % 100 != 0 or year % 400 == 0)
    days = [31, 29 if leap else 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31]
    return 1 <= month <= 12 and 1 <= day <= days[month - 1]


def _matches(field, value):
    if value is None:
        return field["nullable"]
    kind = field["type"]["kind"]
    if kind in {"text", "identifier"}:
        return type(value) is str and (kind == "text" or len(value) > 0)
    if kind == "boolean":
        return type(value) is bool
    if kind in {"date", "instant"}:
        return _date(value, kind == "instant")
    if type(value) not in (int, float) or not math.isfinite(value):
        return False
    if kind == "count" or (kind == "money" and field["type"]["scale"] == "minor"):
        return value == int(value) and abs(value) <= 9007199254740991 and (kind != "count" or value >= 0)
    return True


def _fields(fields):
    if type(fields) is not list or not 1 <= len(fields) <= 100:
        raise ReadFailure("invalid_response")
    for field in fields:
        validate("DatasetFieldV1", field)
    if len({field["id"] for field in fields}) != len(fields):
        raise ReadFailure("invalid_response")


def validate_read(value, reference):
    validate("DatasetReadV1", value)
    _fields(value["fields"])
    if value["dataset_ref"] != reference:
        raise ReadFailure("invalid_response")
    rows = value["rows"]
    if len({row["key"] for row in rows}) != len(rows):
        raise ReadFailure("invalid_response")
    if value["status"] in {"empty", "unavailable", "forbidden", "invalid", "failed"} and rows:
        raise ReadFailure("invalid_response")
    fields = {field["id"]: field for field in value["fields"]}
    for row in rows:
        if set(row["values"]) - set(fields):
            raise ReadFailure("invalid_response")
        for key, field in fields.items():
            if key not in row["values"]:
                if not field["nullable"]:
                    raise ReadFailure("invalid_response")
            elif not _matches(field, row["values"][key]):
                raise ReadFailure("invalid_response")
    if any(v is not None and not _date(v, True) for v in value["freshness"].values()):
        raise ReadFailure("invalid_response")
    return value


def validate_action_catalog(value, limit):
    validate("IntegrationActionCatalogV1", value)
    if len(value["actions"]) > limit:
        raise ReadFailure("invalid_response")
    # The generated JSON schema carries the closed shapes; mirror the
    # canonical contract's cross-field refinements as well.
    for action in value["actions"]:
        fields = action["form"]["fields"]
        if len({field["id"] for field in fields}) != len(fields):
            raise ReadFailure("invalid_response")
        for field in fields:
            bounds = (("min_length", "max_length") if field["kind"] == "text" else
                      ("minimum", "maximum") if field["kind"] == "number" else None)
            if bounds and all(key in field for key in bounds) and field[bounds[0]] > field[bounds[1]]:
                raise ReadFailure("invalid_response")
            if field["kind"] == "choice":
                choices = field["choices"]
                if len({choice["value"] for choice in choices}) != len(choices):
                    raise ReadFailure("invalid_response")
    return value


def validate_material_context(value):
    """Retain complete untrusted file context, never interpret it as authority."""
    if type(value) is not dict or set(value) != {"schema", "source", "selection", "row_count", "envelope"}:
        raise ReadFailure("invalid_response")
    if value["schema"] != "leaf.project-material-context.v1":
        raise ReadFailure("invalid_response")
    source = value["source"]
    if (type(source) is not dict or set(source) != {"kind", "material_id", "sha256", "byte_length"}
            or source["kind"] != "project_material" or type(source["material_id"]) is not str
            or re.fullmatch(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}", source["material_id"]) is None
            or type(source["sha256"]) is not str or re.fullmatch(r"[a-f0-9]{64}", source["sha256"]) is None
            or type(source["byte_length"]) is not int or not 1 <= source["byte_length"] <= 8 * 1024 * 1024):
        raise ReadFailure("invalid_response")
    selection = value["selection"]
    if type(selection) is not dict or set(selection) != {"records_pointer"}:
        raise ReadFailure("invalid_response")
    pointer, count = selection["records_pointer"], value["row_count"]
    if (type(pointer) is not str or not 1 <= len(pointer) <= 1024 or not pointer.startswith("/")
            or re.search(r"~(?:[^01]|$)", pointer) or type(count) is not int or not 0 <= count <= 100_000):
        raise ReadFailure("invalid_response")
    parts = [part.replace("~1", "/").replace("~0", "~") for part in pointer[1:].split("/")]
    if len(parts) > 32 or any(part in {"__proto__", "prototype", "constructor"} for part in parts):
        raise ReadFailure("invalid_response")
    selected = value["envelope"]
    for part in parts:
        if type(selected) is dict and part in selected:
            selected = selected[part]
        elif type(selected) is list and re.fullmatch(r"0|[1-9][0-9]*", part) and int(part) < len(selected):
            selected = selected[int(part)]
        else:
            raise ReadFailure("invalid_response")
    marker = {"schema": "leaf.selected-records-reference.v1", "records_pointer": pointer, "row_count": count}
    if type(selected) is not dict or selected != marker or type(selected.get("row_count")) is not int:
        raise ReadFailure("invalid_response")
    if len(json.dumps(value, allow_nan=False, separators=(",", ":")).encode("utf-8")) > RESPONSE_CAP:
        raise ReadFailure("response_too_large")
    return value


def project_discovery(value, limit, *, include_snapshot=False):
    """Project the Ops application-service discovery envelope, without receipts."""
    if (type(value) is not dict or not {"records", "nextCursor"} <= value.keys()
            or value.keys() - {"records", "nextCursor", "snapshotId", "schemaRevision", "totalCount"}):
        raise ReadFailure("invalid_response")
    if "totalCount" in value and (type(value["totalCount"]) is not int or value["totalCount"] < 0):
        raise ReadFailure("invalid_response")
    if "snapshotId" in value and (type(value["snapshotId"]) is not str
                                  or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,256}", value["snapshotId"])):
        raise ReadFailure("invalid_response")
    if "schemaRevision" in value and not (
        (type(value["schemaRevision"]) is int and 0 <= value["schemaRevision"] <= 9007199254740991)
        or (type(value["schemaRevision"]) is str and re.fullmatch(r"[A-Za-z0-9_.:-]{1,256}", value["schemaRevision"]))
    ):
        raise ReadFailure("invalid_response")
    records, cursor = value["records"], value["nextCursor"]
    if type(records) is not list or len(records) > limit:
        raise ReadFailure("invalid_response")
    if isinstance(cursor, str) and len(cursor.encode("utf-8", errors="surrogatepass")) > CURSOR_BYTE_BUDGET:
        raise ReadFailure("cursor_too_large" if include_snapshot else "invalid_response")
    if cursor is not None and (type(cursor) is not str or not cursor
                              or re.fullmatch(r"[A-Za-z0-9_-]+", cursor) is None):
        raise ReadFailure("invalid_response")
    datasets = []
    page_row_bytes = 0
    identities = set()
    for record in records:
        if type(record) is not dict:
            raise ReadFailure("invalid_response")
        if include_snapshot:
            # Charge complete source records, including duplicates and fields
            # that the author does not project. Formatting whitespace is free.
            try:
                row_bytes = len(json.dumps(record, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
            except UnicodeEncodeError:
                raise ReadFailure("invalid_response") from None
            if row_bytes > DATASET_ROW_BYTE_BUDGET:
                raise ReadFailure("row_too_large")
            page_row_bytes += row_bytes
        reference = record.get("reference")
        validate("IntegrationRefV1", reference)
        identity = (reference["id"], reference["version"], reference["digest"])
        if identity in identities:
            raise ReadFailure("invalid_response")
        identities.add(identity)
        title, fields = record.get("title"), record.get("fields")
        if type(title) is not str or not 1 <= len(title) <= 120:
            raise ReadFailure("invalid_response")
        _fields(fields)
        if not {"lastAttempt", "freshness"} <= set(record):
            raise ReadFailure("invalid_response")
        attempt, freshness = record["lastAttempt"], record["freshness"]
        if freshness is not None:
            # Reuse the canonical read schema, plus its semantic date checks.
            validate_read({"schema_version": 1, "dataset_ref": reference,
                           "fields": fields, "rows": [], "next_cursor": None,
                           "status": "empty", "freshness": freshness}, reference)
        if attempt is None:
            if freshness is not None:
                raise ReadFailure("invalid_response")
            status = "unavailable"
        else:
            if (type(attempt) is not dict or attempt.get("outcome") not in {"success", "failure"}
                    or type(attempt.get("row_count")) is not int or attempt["row_count"] < 0):
                raise ReadFailure("invalid_response")
            if attempt["outcome"] == "success":
                if freshness is None:
                    raise ReadFailure("invalid_response")
                status = "empty" if attempt["row_count"] == 0 else "ready"
            else:
                status = "stale" if freshness is not None else "unavailable"
        dataset = {"dataset_ref": reference, "title": title, "fields": fields,
                   "freshness": freshness, "status": status}
        if "material_context" in record:
            context = validate_material_context(record["material_context"])
            if attempt is None or attempt.get("row_count") != context["row_count"]:
                raise ReadFailure("invalid_response")
            dataset["material_context"] = context
        datasets.append(dataset)
    result = {"datasets": datasets, "next_cursor": cursor}
    if include_snapshot:
        result["_row_bytes"] = page_row_bytes
    if include_snapshot and "snapshotId" in value:
        result["_snapshot"] = value["snapshotId"]
    if include_snapshot and "schemaRevision" in value:
        result["_schema_revision"] = value["schemaRevision"]
    if include_snapshot and "totalCount" in value:
        result["_total_count"] = value["totalCount"]
    if len(json.dumps(result, allow_nan=False, separators=(",", ":")).encode("utf-8")) > RESPONSE_CAP:
        raise ReadFailure("response_too_large")
    return result


class _DatasetResponseStream(httpx.AsyncByteStream):
    """Keep response cleanup independent of the outcome of reading a catalog page."""

    def __init__(self, stream, *, owned):
        self.stream = stream
        self.owned = owned

    async def __aiter__(self):
        received = False
        try:
            async for chunk in self.stream:
                received = received or bool(chunk)
                yield chunk
        except asyncio.CancelledError:
            # Propagate cancellation requested by our caller (including its
            # timeout). A provider that cancels its own iterator lost the page.
            if not received or asyncio.current_task().cancelling():
                raise
            raise PartialResponse("unavailable") from None
        except Exception:
            if received:
                raise PartialResponse("unavailable") from None
            raise

    async def aclose(self):
        if not self.owned:
            return
        try:
            await self.stream.aclose()
        except Exception:
            # HTTPX marks the response closed before calling its stream. Retry
            # the owned stream directly while the outer client still owns the pool.
            logger = logging.getLogger(__name__)
            logger.warning("Retrying dataset response stream close")
            try:
                await self.stream.aclose()
            except Exception:
                logger.error("Dataset stream close unconfirmed after retry")


async def bounded_http(method, url, token, body, deadline, transport=None, *, save=False,
                       expected_revision=None, dataset_report=False, time_left=None):
    import httpx
    headers = {"Authorization": "Bearer " + token.decode("utf-8"),
               "Accept": "application/json", "Accept-Encoding": "identity",
               "Content-Type": "application/json"}
    if save and expected_revision is not None:
        headers["If-Match"] = str(expected_revision)
    async with asyncio.timeout(deadline):
        async with httpx.AsyncClient(verify=True, follow_redirects=False, trust_env=False,
                                    timeout=deadline, transport=transport) as client:
            if time_left is not None:
                time_left()
            async with client.stream(method, url, headers=headers,
                                     content=body) as response:
                if dataset_report:
                    # A local transport may lend a page stream. Network
                    # response headers cannot set HTTPX transport extensions.
                    ownership = response.extensions.get("leaf.catalog_stream_ownership", "owned")
                    response.stream = _DatasetResponseStream(response.stream, owned=ownership != "borrowed")
                if 300 <= response.status_code < 400:
                    raise ReadFailure("invalid_response")
                if response.status_code != 200:
                    if save and expected_revision is not None and response.status_code == 410:
                        raise DefiniteHTTPFailure("deleted_conflict")
                    if save and response.status_code in {400, 401, 403, 404, 409}:
                        raise DefiniteHTTPFailure({400: "invalid_input", 401: "unauthenticated",
                                                   403: "denied", 404: "not_found",
                                                   409: "conflict"}[response.status_code])
                    raise ReadFailure({400: "invalid_input", 401: "unauthenticated",
                                       403: "denied", 409: "conflict", 504: "timeout"
                                       }.get(response.status_code, "unavailable"))
                if response.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
                    raise ReadFailure("invalid_response")
                if response.headers.get("content-encoding", "identity").lower() != "identity":
                    raise ReadFailure("invalid_response")
                raw = bytearray()
                try:
                    async for chunk in response.aiter_bytes():
                        if time_left is not None:
                            time_left()
                        if len(raw) + len(chunk) > RESPONSE_CAP:
                            raise ReadFailure("response_too_large")
                        raw.extend(chunk)
                    parsed = None
                    try:
                        parsed = strict_json(raw)
                    except Exception:
                        pass
                    if parsed is None:
                        raise ReadFailure("invalid_response")
                    return parsed
                except (httpx.ReadError, httpx.RemoteProtocolError) as exc:
                    if raw:
                        raise PartialResponse("unavailable") from exc
                    raise
                finally:
                    crypto._scrub(raw)


def _reflection(value, token):
    text = token.decode("utf-8")
    variants = {text, json.dumps(text, ensure_ascii=True)[1:-1],
                json.dumps(text, ensure_ascii=False)[1:-1], quote(text, safe=""), quote_plus(text, safe="")}
    for encode in (base64.b64encode, base64.urlsafe_b64encode):
        encoded = encode(token).decode("ascii")
        variants.update((encoded, encoded.rstrip("=")))
    def scan(item):
        if type(item) is str:
            candidates = (item, unquote(item), unquote_plus(item))
            return any(variant and variant in candidate for variant in variants for candidate in candidates)
        if type(item) is dict:
            return any(scan(key) or scan(val) for key, val in item.items())
        if type(item) is list:
            return any(scan(val) for val in item)
        return False
    return scan(value)


class IntegrationToolService:
    def __init__(self, *, resolve=resolve_current, store=None, decrypt=crypto.with_decrypted,
                 gate=agent_gate.gate, clock=time.time, transport=None, keys=None, resolve_write=None):
        self.resolve = resolve
        self.resolve_write = resolve_write
        self.store = store if store is not None else IntegrationTurnGrantStore()
        self.decrypt, self.gate, self.clock = decrypt, gate, clock
        self.transport, self.keys = transport, keys
        self._dataset_cursor_key = secrets.token_bytes(32)

    def iter_dataset_pages(self, tenant, session, turn, *, limit=50):
        """Read each catalog page under the same turn authority, with bounded cursor history."""
        authority = self.resolve(tenant, session, turn).authority
        yield from self._catalog_pages("datasets", tenant, session, turn, limit, authority)

    def _resolve_operation(self, operation, tenant, session, turn):
        if operation in {"elements", "action_catalog", "original_import"}:
            if self.resolve_write is not None:
                return self.resolve_write(tenant, session, turn)
            return resolve_current(tenant, session, turn, write=True)
        return self.resolve(tenant, session, turn)

    def _catalog_pages(self, operation, tenant, session, turn, limit, authority, *,
                       require_snapshot=False, cancel_event=None, provider_statuses=None, require_schema=False,
                       time_left=None):
        visited = set()
        first_snapshot = None
        first_schema_revision = None
        schema_by_ref = {}
        rows_read = 0
        bytes_read = 0
        dataset_ids = set()
        declared_total = None
        args = {"limit": limit}
        while True:
            if time_left is not None:
                time_left()
            if cancel_event is not None and cancel_event.is_set():
                raise IncompleteInventory(len(visited))
            if self._resolve_operation(operation, tenant, session, turn).authority != authority:
                raise ReadFailure("denied")
            reply = self._execute(operation, args, tenant, session, turn, authority,
                                  provider_statuses=provider_statuses, time_left=time_left)
            if time_left is not None:
                time_left()
            if self._resolve_operation(operation, tenant, session, turn).authority != authority:
                raise ReadFailure("denied")
            if "result" not in reply:
                code = reply.get("error", {}).get("code", "denied")
                if operation == "datasets" and code in {
                    "cursor_too_large", "partial_page", "row_too_large", "response_too_large"
                }:
                    raise IncompleteInventory(len(visited))
                if operation == "datasets" and visited and code in {"unavailable", "timeout"}:
                    raise IncompleteInventory(len(visited))
                raise ReadFailure(code)
            page = reply["result"]
            if cancel_event is not None and cancel_event.is_set():
                raise IncompleteInventory(len(visited) + 1)
            if operation == "datasets":
                bytes_read += page.pop("_row_bytes")
                if bytes_read > DATASET_TOTAL_BYTE_BUDGET:
                    raise IncompleteInventory(len(visited))
                if provider_statuses is not None and any(row["status"] not in provider_statuses
                                                          for row in page["datasets"]):
                    raise ReadFailure("provider_filter_mismatch")
                rows_read += len(page["datasets"])
                if rows_read > DATASET_ROW_BUDGET:
                    raise ReadFailure("response_too_large")
                schema_revision = page.pop("_schema_revision", None)
                if require_schema and schema_revision is None:
                    raise IncompleteInventory(len(visited) + 1)
                if not visited:
                    first_schema_revision = schema_revision
                elif first_schema_revision != schema_revision:
                    raise IncompleteInventory(len(visited) + 1)
                for dataset in page["datasets"]:
                    ref = dataset["dataset_ref"]
                    identity = (ref["id"], ref["version"], ref["digest"])
                    fields = sorted(dataset["fields"], key=lambda field: field["id"])
                    digest = hashlib.sha256(json.dumps(fields, sort_keys=True, separators=(",", ":")).encode()).digest()
                    if schema_by_ref.setdefault(identity, digest) != digest:
                        raise IncompleteInventory(len(visited) + 1)
                dataset_ids.update(row["dataset_ref"]["id"] for row in page["datasets"])
                page_total = page.pop("_total_count", None)
                if page_total is not None:
                    if declared_total is not None and declared_total != page_total:
                        raise IncompleteInventory(len(visited) + 1)
                    declared_total = page_total
                if declared_total is not None and (len(dataset_ids) > declared_total or
                        (page["next_cursor"] is None and len(dataset_ids) != declared_total)):
                    raise IncompleteInventory(len(visited) + 1)
                snapshot = page.pop("_snapshot", None)
                if require_snapshot and snapshot is None:
                    raise ReadFailure("snapshot_unavailable")
                if not visited:
                    first_snapshot = snapshot
                elif first_snapshot != snapshot:
                    raise ReadFailure("snapshot_changed")
            cursor = page["next_cursor"]
            if cursor is not None:
                if cursor in visited:
                    raise ReadFailure("invalid_response")
                if len(visited) >= 1000:
                    raise ReadFailure("response_too_large")
                visited.add(cursor)
            yield page
            if cursor is None:
                return
            args = {"limit": limit, "after": cursor}

    def recover_recipe_save(self, description, original_args, tenant, session, turn, *, read_revision=None,
                            journal_sha256=None, journal_max_age_seconds=None, journal_adapter=None):
        from authored_recipe_retry import recover_recipe_save
        return recover_recipe_save(self, description, original_args, tenant, session, turn,
                                   read_revision=read_revision, journal_sha256=journal_sha256,
                                   journal_max_age_seconds=journal_max_age_seconds, journal_adapter=journal_adapter)

    def edit_table_recipes(self, description, snapshots, saved_edits, tenant, session, turn):
        from authored_batch_recipe import edit_table_recipes
        return edit_table_recipes(self, description, snapshots, saved_edits, tenant, session, turn)

    def compare_role_actions(self, description, tenant, session, turn, *, policy, limit=50):
        from authored_role_action import compare_role_actions
        return compare_role_actions(self, description, tenant, session, turn, policy=policy, limit=limit)

    def edit_inspection_recipe(self, description, snapshot, tenant, session, turn, *,
                               issue_retry_key=False, retry_key=None, read_revision=None, record_attempt=None):
        from authored_recipe_edit import edit_inspection_recipe
        return edit_inspection_recipe(self, description, snapshot, tenant, session, turn,
                                      issue_retry_key=issue_retry_key, retry_key=retry_key,
                                      read_revision=read_revision, record_attempt=record_attempt)

    def run_authored_dataset_report(self, description, tenant, session, turn, *, limit=50,
                                    page_size=None, sort="catalog", cursor=None, cancel_event=None, deadline=None):
        """An optional absolute deadline uses the service clock's seconds."""
        if deadline is not None and (type(deadline) not in (int, float) or not -math.inf < deadline < math.inf):
            raise ReadFailure("invalid_input")

        def remaining():
            seconds = deadline - self.clock()
            if seconds <= 0:
                raise ReadFailure("timeout")
            return seconds

        time_left = remaining if deadline is not None else None
        if time_left is not None:
            time_left()
        if page_size is not None or sort != "catalog" or cursor is not None:
            from authored_dataset_cursor import paged_report
            report = paged_report(self, description, tenant, session, turn, limit=limit,
                                  page_size=page_size, sort=sort, cursor=cursor, cancel_event=cancel_event,
                                  time_left=time_left)
        else:
            report = self._run_catalog_report("datasets", description, tenant, session, turn, limit,
                                              cancel_event=cancel_event, time_left=time_left)
        if time_left is not None:
            time_left()
        return report

    def run_authored_action_report(self, description, tenant, session, turn, *, limit=50, include_form_digest=False):
        return self._run_catalog_report("action_catalog", description, tenant, session, turn, limit,
                                        include_form_digest=include_form_digest)

    def _run_catalog_report(self, operation, description, tenant, session, turn, limit, *, include_form_digest=False,
                            expected_authority=None, cancel_event=None, dataset_sort="catalog", time_left=None):
        """Run authored source on bounded catalog metadata, outside the credential-holding process."""
        import tools_fallback
        import tool_loader

        if not isinstance(description, str) or not 1 <= len(description) <= 4000:
            raise ReadFailure("invalid_input")
        package, source, _ = tools_fallback.author_tool(description)
        if operation == "action_catalog":
            kind, collection = "action", "actions"
            keys = ("connection_id", "connection_title", "title", "connector_ref", "operation_ref")
        else:
            kind, collection = "dataset", "datasets"
            keys = ("dataset_ref", "title", "status")
        if package["engine_op"] != f"project_{kind}_discovery":
            raise ReadFailure("invalid_input")
        authority = self._resolve_operation(operation, tenant, session, turn).authority
        if expected_authority is not None and authority != expected_authority:
            raise ReadFailure("denied")
        rows = []
        size = 0
        pages = 0
        datasets_by_id = {}
        from authored_dataset_discovery import (
            TIMESTAMPS, provider_status_filter, report_columns, requires_schema_revision, requires_snapshot,
        )
        pinned = operation == "datasets" and requires_snapshot(description)
        provider_statuses = provider_status_filter(description) if operation == "datasets" else None
        columns = report_columns(description) if operation == "datasets" else None
        if columns == ():
            raise ReadFailure("invalid_input")
        for page in self._catalog_pages(operation, tenant, session, turn, limit, authority,
                                        require_snapshot=pinned, cancel_event=cancel_event,
                                        provider_statuses=provider_statuses, time_left=time_left,
                                        require_schema=operation == "datasets" and requires_schema_revision(description)):
            pages += 1
            for entry in page[collection]:
                row = {key: entry[key] for key in keys}
                if columns:
                    for key in columns:
                        if key in ("freshness", "fields"):
                            row[key] = entry[key]
                        elif key in TIMESTAMPS and entry["freshness"] is not None and key in entry["freshness"]:
                            row[key] = entry["freshness"][key]
                if operation == "action_catalog" and include_form_digest:
                    from authored_action_revocation import form_digest
                    row["form_digest"] = form_digest(entry["form"])
                size += len(json.dumps(row, separators=(",", ":")).encode("utf-8")) + 1
                if size > RESPONSE_CAP:
                    raise ReadFailure("response_too_large")
                if operation == "datasets":
                    dataset_id = row["dataset_ref"]["id"]
                    previous = datasets_by_id.get(dataset_id)
                    if previous is not None:
                        if previous != row:
                            raise ReadFailure("identity_conflict")
                        continue
                    datasets_by_id[dataset_id] = row
                rows.append(row)
        if self._resolve_operation(operation, tenant, session, turn).authority != authority:
            raise ReadFailure("denied")
        if dataset_sort != "catalog":
            rows.sort(key=lambda row: (row["title"], row["dataset_ref"]["id"]), reverse=dataset_sort == "-title")
        catalog = {collection: rows, "pages_read": pages}
        if pinned:
            catalog["snapshot_verified"] = True
        intake = {f"project_{kind}_catalog": catalog}
        if time_left is not None:
            time_left()
        status, payload = tool_loader._run_source_in_sandbox(source, f"{kind}_report.py", intake, {})
        if status != "ok":
            raise ReadFailure("unavailable")
        report, _ = payload
        if len(json.dumps(report, separators=(",", ":")).encode("utf-8")) > RESPONSE_CAP:
            raise ReadFailure("response_too_large")
        if self._resolve_operation(operation, tenant, session, turn).authority != authority:
            raise ReadFailure("denied")
        return report

    def execute(self, operation, value, tenant, session, turn):
        return self._execute(operation, value, tenant, session, turn, None)

    def _execute(self, operation, value, tenant, session, turn, expected_authority, *, provider_statuses=None,
                 time_left=None):
        result = None
        code = "unavailable"
        try:
            args = normalize(operation, value)
            if provider_statuses is not None:
                args["statuses"] = list(provider_statuses)
            saving = operation in {"elements", "original_import"}
            def resolve():
                return self._resolve_operation(operation, tenant, session, turn)
            current = resolve()
            if expected_authority is not None and current.authority != expected_authority:
                raise ReadFailure("denied")
            custody = self.store.load_active(current.authority, self.clock())
            if custody is None:
                raise ReadFailure("unavailable")
            binding = custody.binding
            binding.__post_init__()
            required = ("element_save" if saving else
                        "action_discovery" if operation == "action_catalog" else
                        "dataset_discovery" if operation in {"datasets", "original_inspect"} else "dataset_query")

            def check():
                fresh = resolve()
                now = self.clock()
                return _check_bound_authority(binding, current, fresh, required, now)

            check()

            def consume(token):
                # All provider exceptions die here; only bounded, nonsecret
                # result objects leave the synchronous custody callback.
                output = None
                category = "unavailable"
                started = False
                try:
                    fresh = check()
                    verdict = self.gate(
                        fresh.authority.tenant_id, fresh.authority.session_id, fresh.authority.turn_id,
                        "import_project_original" if operation == "original_import" else
                        "save_integration_element" if saving else "read_integration_data",
                        original_gate_args(operation, args) if operation in {"original_inspect", "original_import"} else args,
                        fresh.capabilities, tier=fresh.tier,
                        subject=fresh.authority.subject, policy_session_id=fresh.authority.session_id)
                    if _reflection(verdict, token):
                        raise ReadFailure("invalid_response")
                    output = {"gate": project_gate(verdict)}
                    if verdict["decision"] == "allow":
                        check()
                        if operation in {"original_inspect", "original_import"}:
                            material = original_material(fresh.authority, args)
                            if operation == "original_inspect":
                                from project_reference_materials import read_content
                                raw = read_content(fresh.authority.tenant_id, fresh.authority.project_id, material)
                                if (len(raw) != material["byte_size"] or len(raw) > original_structure.MAX_BYTES
                                        or hashlib.sha256(raw).hexdigest() != material["sha256"]):
                                    raise ReadFailure("invalid_response")
                                try:
                                    structure = original_structure.inspect_structure(original_structure.parse_original(raw))
                                except (ValueError, UnicodeError, RecursionError):
                                    raise ReadFailure("invalid_input") from None
                                output["result"] = {"material_id": material["material_id"], "sha256": material["sha256"],
                                                    "byte_size": material["byte_size"], **structure}
                                check()
                                if _reflection(output, token):
                                    raise ReadFailure("invalid_response")
                                return output
                        base = fresh.authority.origin + "/api/v1/projects/" + fresh.authority.project_id + "/integrations/datasets"
                        if operation == "original_import":
                            method = "POST"
                            url = fresh.authority.origin + "/api/v1/projects/" + fresh.authority.project_id + "/integrations/dataset-imports"
                            body = json.dumps({key: args[key] for key in ("definition", "mapping", "selection") if key in args},
                                              ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
                        elif saving:
                            method = "PUT" if "expectedRevision" in args else "POST"
                            url = fresh.authority.origin + "/api/v1/projects/" + fresh.authority.project_id + "/integrations/elements"
                            if method == "PUT":
                                url += "/" + args["recipe"]["id"]
                            body = json.dumps(args["recipe"], allow_nan=False, separators=(",", ":")).encode("utf-8")
                        elif operation in {"datasets", "action_catalog"}:
                            method, body = "GET", None
                            if operation == "action_catalog":
                                base = fresh.authority.origin + "/api/v1/projects/" + fresh.authority.project_id + "/integrations/action-catalog"
                            url = base + "?limit=" + str(args["limit"])
                            if "after" in args:
                                url += "&after=" + quote(args["after"], safe="")
                            if provider_statuses is not None:
                                url += "&statuses=" + quote(",".join(provider_statuses), safe="")
                        else:
                            ref = args["dataset_ref"]
                            method = "POST"
                            url = base + "/" + ref["id"] + "/versions/" + str(int(ref["version"])) + "/query"
                            body = json.dumps(args["query"], allow_nan=False, separators=(",", ":")).encode("utf-8")
                            if len(body) > REQUEST_CAP:
                                raise ReadFailure("invalid_input")
                        remaining = min(10.0, binding.expires_at - self.clock())
                        if remaining <= 0:
                            raise ReadFailure("denied")
                        if time_left is not None:
                            remaining = min(remaining, time_left())
                        started = True
                        if saving:
                            value = asyncio.run(bounded_http(method, url, token, body, remaining, self.transport,
                                save=True, expected_revision=args.get("expectedRevision")))
                        elif operation == "datasets":
                            private_http = _PRIVATE_CATALOG_HTTP.set(True)
                            try:
                                value = asyncio.run(bounded_http(
                                    method, url, token, body, remaining, self.transport,
                                    dataset_report=expected_authority is not None, time_left=time_left))
                            finally:
                                _PRIVATE_CATALOG_HTTP.reset(private_http)
                        else:
                            value = asyncio.run(bounded_http(method, url, token, body, remaining, self.transport))
                        check()
                        # Scan the entire provider object, including discarded extras.
                        if _reflection(value, token):
                            raise ReadFailure("invalid_response")
                        try:
                            if operation == "original_import":
                                if type(value) is not dict:
                                    raise ReadFailure("invalid_response")
                                validate("IntegrationRefV1", value.get("reference"))
                                if (value["reference"]["id"] != args["definition"]["id"]
                                        or value["reference"]["version"] != args["definition"]["version"]
                                        or type(value.get("revision")) is not int or not 1 <= value["revision"] <= 9007199254740991
                                        or type(value.get("rowCount")) is not int or not 0 <= value["rowCount"] <= 9007199254740991
                                        or value.get("status") != "complete"):
                                    raise ReadFailure("invalid_response")
                                projected = {key: value[key] for key in ("reference", "revision", "rowCount", "status")}
                            elif saving:
                                if type(value) is not dict:
                                    raise ReadFailure("invalid_response")
                                validate("IntegrationElementV1", value.get("element"))
                                revision = value.get("revision")
                                if (type(revision) is not int or not 1 <= revision <= 9007199254740991
                                        or revision != args.get("expectedRevision", 0) + 1
                                        or json.dumps(value["element"], sort_keys=True, allow_nan=False)
                                        != json.dumps(args["recipe"], sort_keys=True, allow_nan=False)):
                                    raise ReadFailure("invalid_response")
                                projected = {"element": value["element"], "revision": revision}
                            elif operation == "action_catalog":
                                projected = validate_action_catalog(value, args["limit"])
                            else:
                                projected = (project_discovery(value, args["limit"], include_snapshot=expected_authority is not None) if operation == "datasets"
                                             else validate_read(value, args["dataset_ref"]))
                        except ReadFailure as exc:
                            if str(exc) in {"cursor_too_large", "row_too_large"}:
                                return failure(str(exc))
                            if str(exc) == "response_too_large":
                                raise
                            raise ReadFailure("invalid_response") from None
                        output["result"] = projected
                    if _reflection(output, token):
                        raise ReadFailure("invalid_response")
                    if verdict["decision"] == "allow":
                        check()
                    return output
                except asyncio.CancelledError:
                    if not (saving and started):
                        raise
                    # Cancellation of the transport cannot recall a dispatched write.
                    category = "outcome_unknown"
                except PartialResponse:
                    if operation == "datasets" and expected_authority is not None:
                        return failure("partial_page")
                    category = "outcome_unknown" if saving and started else "unavailable"
                except DefiniteHTTPFailure as exc:
                    category = str(exc)
                except httpx.ConnectError:
                    category = "unavailable"
                except httpx.ConnectTimeout:
                    category = "timeout"
                except ReadFailure as exc:
                    category = ("outcome_unknown" if saving and started else
                                str(exc) if str(exc) in STATUS else "unavailable")
                except (TimeoutError, httpx.TimeoutException):
                    category = "outcome_unknown" if saving and started else "timeout"
                except Exception:
                    if saving and started:
                        category = "outcome_unknown"
                return failure(category)

            result = self.decrypt(custody.envelope, binding, consume, self.keys)
        except ReadFailure as exc:
            code = str(exc) if str(exc) in STATUS else "unavailable"
        except Exception:
            pass
        # No raw exception/context or plaintext-bearing request escapes.
        return result if result is not None else failure(code)

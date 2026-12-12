"""Bounded, read-only workspace metadata shared by planning and authoring."""
from collections import Counter
from itertools import islice
import json
import re
from uuid import UUID

import trial_actor
from workspace_integrations_flag import workspace_integrations_enabled

_ID = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
_PRIVATE = re.compile(
    r"auth|bearer|basic |cookie|header|password|passwd|secret|token|credential|api[-_ ]?key|"
    r"private[-_ ]?key|access[-_ ]?key|signature|url|webhook|session|client[-_ ]?id|(?:^|\W)(?:sk|pk|ghp|xox[baprs])[-_]|"
    r"AKIA[A-Z0-9]{16}", re.I)
_TYPES = ("object", "array", "string", "integer", "number", "boolean", "null")


def canonical_uuid(value):
    try:
        return isinstance(value, str) and len(value) == 36 and str(UUID(value)) == value
    except ValueError:
        return False


def workspace(value, subject=None):
    return canonical_uuid(value) and not trial_actor.is_guest_subject(subject or getattr(value, "subject", None))


def _identifier(value, limit):
    return (isinstance(value, str) and len(value) <= limit and _ID.fullmatch(value)
            and not _PRIVATE.search(value))


def clean_text(value, limit):
    if (not isinstance(value, str) or len(value) > 400 or _PRIVATE.search(value)
            or re.search(r"[a-zA-Z0-9]{32,}", value)
            or not re.fullmatch(r"[a-zA-Z0-9 ,()'-]*[.]?", value)):
        return ""
    return value[:limit]


def _node(node, budget, depth=0):
    budget[0] -= 1
    if budget[0] < 0 or not isinstance(node, dict) or depth > 5 or len(node) > 5:
        return False
    kind = node.get("type")
    if kind not in _TYPES:
        return False
    if kind == "array":
        return node.keys() == {"type", "items"} and _node(node["items"], budget, depth + 1)
    if kind != "object":
        return node.keys() == {"type"}
    if node.keys() - {"type", "properties", "required", "additionalProperties"}:
        return False
    props, required = node.get("properties", {}), node.get("required", [])
    return (type(node.get("additionalProperties", False)) is bool
            and isinstance(props, dict) and len(props) <= 32
            and isinstance(required, list) and len(required) <= len(props)
            and all(isinstance(k, str) and len(k) <= 40 and k in props for k in required)
            and len(set(required)) == len(required)
            and all(isinstance(k, str) and len(k) <= 40 and re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]*", k)
                    and not _PRIVATE.search(k) and _node(v, budget, depth + 1) for k, v in props.items()))


def safe_schema(schema):
    if not isinstance(schema, dict) or schema.get("type") != "object" or not _node(schema, [128]):
        return None
    if len(json.dumps(schema, sort_keys=True, separators=(",", ":"), allow_nan=False)) <= 2048:
        return schema
    return None


def _tools(row, definitions):
    config = row.get("config_json")
    if row.get("kind") == "rest_api" and isinstance(config, dict):
        # REST stores endpoint templates. The provider computes schemas and effects
        # locally without making a request or opening the credential.
        from integration_providers import rest_api
        tools = rest_api.build_tools(dict(config, require_approval_for_reads=row.get("require_approval_for_reads")))
    else:
        tools = config.get("tools") if isinstance(config, dict) else row.get("tools")
    if not isinstance(tools, list) or len(tools) > 50:
        return []
    valid = [t for t in tools if isinstance(t, dict) and _identifier(t.get("tool_id"), 64)]
    counts = Counter(t["tool_id"] for t in valid)
    result = []
    for tool in valid:
        name, effect = tool["tool_id"], tool.get("effect")
        if name == "catalog" or counts[name] != 1 or effect not in ("read", "external_read", "external_write"):
            continue
        if effect == "read" and row.get("require_approval_for_reads"):
            effect = "external_read"
        item = dict(tool_id=name, effect=effect,
                    description=clean_text(tool.get("description"), 400 if definitions else 120))
        schema = safe_schema(tool.get("input_schema"))
        if definitions:
            if schema is None:
                continue
            item["input_schema"] = schema
        else:
            props = (schema or {}).get("properties", {})
            item["params_hint"] = ", ".join(f"{k}:{v['type']}" for k, v in props.items())[:120]
        result.append(item)
    return sorted(result, key=lambda t: t["tool_id"])


def definition_tools(row):
    return _tools(row, True)


def _read(org_id):
    import platform_link
    platform_link._ensure_platform_package()
    import leaf_platform.db as db
    from leaf_platform import workspace_integrations_store as store

    with db.get_pool().connection(timeout=0.3) as conn:
        conn.execute("SET LOCAL statement_timeout = '900ms'")
        return list(islice(store.list_integrations(conn, str(org_id)), 25))


def connected_integrations(org_id, *, definitions=False):
    """No credential-bearing lookup, including when the store lacks cached schemas."""
    try:
        if not workspace_integrations_enabled() or not workspace(org_id):
            return []
        out = {}
        for row in _read(org_id):
            if not isinstance(row, dict) or row.get("state") != "connected":
                continue
            slug = row.get("slug")
            if not _identifier(slug, 44) or str(row.get("org_id", org_id)) != org_id:
                continue
            if slug in out:
                return []
            item = dict(slug=slug, tools=_tools(row, definitions))
            if not definitions:
                item["label"] = clean_text(row.get("label"), 80) or slug
            out[slug] = item
        return [out[key] for key in sorted(out)]
    except Exception:
        return []


def summaries(org_id, subject):
    """Re-project even injected summaries at the context boundary."""
    if not workspace(org_id, subject):
        return []
    result = []
    for row in islice(connected_integrations(org_id), 15):
        slug = row["slug"]
        if not _identifier(slug, 44):
            continue
        tools = _tools(row, False)[:10]
        hints = {t["tool_id"]: t.get("params_hint") for t in row["tools"]}
        for tool in tools:
            hint = hints.get(tool["tool_id"])
            if (isinstance(hint, str) and len(hint) <= 120 and not _PRIVATE.search(hint)
                    and all(re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_-]{0,39}:(string|integer|number|boolean|array|object|null)", h)
                            for h in hint.split(", "))):
                tool["params_hint"] = hint
        result.append(dict(slug=slug, label=clean_text(row.get("label"), 80) or slug, tools=tools))
    return result

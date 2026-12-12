"""One bounded Streamable HTTP session per discovery or execution."""
import json
import re
from contextlib import contextmanager

from . import (MAX, Budget, Failure, auth_headers, bounded, canonical, check_url, decode, effect,
               protect, read, request, require, result, schema_ok, size)

VERSIONS = ("2025-06-18", "2025-03-26", "2025-11-25")


def normalize_tool_id(name):
    if not isinstance(name, str) or len(name) > 512:
        return None
    key = re.sub("[^a-z0-9]+", "-", name.lower()).strip("-")
    return key if canonical(key) and key != "catalog" else None


def validate_config(config, *, outbound=True):
    require(isinstance(config, dict) and size(config) <= MAX)
    require(config.get("auth_type") in ("none", "bearer", "api_key", "oauth2"))
    if outbound:
        check_url(config.get("url"))
    tools = config.get("tools", [])
    require(isinstance(tools, list) and len(tools) <= 50)
    seen = set()
    for tool in tools:
        require(isinstance(tool, dict))
        name = normalize_tool_id(tool.get("upstream_name"))
        require(name and name == tool.get("tool_id") and name not in seen)
        seen.add(name)
        require(tool.get("effect") in ("read", "external_read", "external_write"))
        require(isinstance(tool.get("description"), str) and len(tool["description"]) <= 400)
        require(schema_ok(tool.get("input_schema")))
    return config


def build_tools(config):
    validate_config(config, outbound=False)
    return [dict(tool_id=t["tool_id"], input_schema=t["input_schema"], description=t["description"],
                 effect=effect(t["effect"] != "external_write", config))
            for t in config.get("tools", [])]


def _read_response(resp, budget, secret, number):
    media = resp.headers.get("Content-Type", "").split(";")[0].strip().lower()
    sse = media == "text/event-stream"
    require(sse or media == "application/json", "upstream_error")
    raw = read(resp, budget, secret, sse=sse)
    if sse:
        require(raw.endswith((b"\n\n", b"\r\n\r\n")), "upstream_error")
        raw = b"\n".join(line[5:].lstrip() for line in raw.splitlines() if line.startswith(b"data:"))
    data = result(decode(raw), secret)
    require(isinstance(data, dict) and data.get("jsonrpc") == "2.0"
            and type(data.get("id")) is int and data["id"] == number
            and "error" not in data and isinstance(data.get("result"), dict), "upstream_error")
    return data["result"]


def _rpc(session, method, params, number=None):
    url, headers, budget, secret = session
    body = {"jsonrpc": "2.0", "method": method, "params": params}
    if number is not None:
        body["id"] = number
    with request("POST", url, budget, secret=secret, headers=headers, json=body) as resp:
        if method == "initialize":
            sid = resp.headers.get("Mcp-Session-Id")
            if sid is not None:
                require(re.fullmatch(r"[!-~]{1,1024}", sid), "upstream_error")
                headers["Mcp-Session-Id"] = sid
        if number is None:
            require(resp.status_code in (202, 204) and not read(resp, budget, secret), "upstream_error")
            return
        return _read_response(resp, budget, secret, number)


@contextmanager
def _initialize(config, secret):
    budget = Budget()
    validate_config(config, outbound=False)
    headers = {"Accept": "application/json, text/event-stream", **auth_headers(config, secret)}
    session = (config["url"], headers, budget, secret)
    try:
        info = _rpc(session, "initialize", {
            "protocolVersion": VERSIONS[0], "capabilities": {},
            "clientInfo": {"name": "Leaf Studio", "version": "1"}}, 1)
        require(info.get("protocolVersion") in VERSIONS, "upstream_error")
        headers["MCP-Protocol-Version"] = info["protocolVersion"]
        _rpc(session, "notifications/initialized", {})
        yield session
    finally:
        if "Mcp-Session-Id" in headers:
            try:
                budget.timeout()
                with request("DELETE", config["url"], budget, secret=secret, headers=headers):
                    pass
            except Failure as exc:
                if exc.code == "upstream_credential_reflected":
                    raise
        headers.clear()


@bounded
def sync_tools(config, secret):
    found, seen, cursors = {}, set(), set()
    params = {}
    with _initialize(config, secret) as session:
        for number in range(2, 12):
            page = _rpc(session, "tools/list", params, number)
            require(isinstance(page.get("tools"), list), "upstream_error")
            for tool in page["tools"]:
                require(isinstance(tool, dict), "upstream_error")
                key = normalize_tool_id(tool.get("name"))
                if not key or key in seen:
                    found.pop(key, None)
                    continue
                seen.add(key)
                if len(found) >= 50 or not schema_ok(tool.get("inputSchema")):
                    continue
                hints = tool.get("annotations")
                readonly = (isinstance(hints, dict) and hints.get("readOnlyHint") is True
                            and hints.get("destructiveHint", False) is False)
                description = tool.get("description", "")
                if not isinstance(description, str):
                    continue
                entry = dict(tool_id=key, upstream_name=tool["name"], description=description[:400],
                             effect=effect(readonly, config), input_schema=tool["inputSchema"])
                protect(entry, secret)
                candidate = dict(config, tools=[*found.values(), entry])
                if len(json.dumps(candidate)) <= MAX:
                    found[key] = entry
            cursor = page.get("nextCursor")
            if cursor is None:
                return list(found.values())
            require(isinstance(cursor, str) and 0 < len(cursor) <= 2048 and cursor not in cursors,
                    "upstream_error")
            cursors.add(cursor)
            params = {"cursor": cursor}
        raise Failure("upstream_error")


@bounded
def execute(config, secret, tool_id, arguments):
    require(isinstance(arguments, dict) and size(arguments) <= MAX)
    validate_config(config, outbound=False)
    tool = next((t for t in config.get("tools", []) if t["tool_id"] == tool_id), None)
    require(tool, "unknown_tool")
    with _initialize(config, secret) as session:
        data = _rpc(session, "tools/call", {"name": tool["upstream_name"], "arguments": arguments}, 2)
        require(data.get("isError", False) is False, "upstream_error")
        return data

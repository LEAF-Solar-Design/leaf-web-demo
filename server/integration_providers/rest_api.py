"""REST endpoints are owner-defined. The method alone determines write authority."""
import re
from urllib.parse import quote, urlsplit

from . import (MAX, Budget, auth_headers, bounded, canonical, check_url, decode, effect, read,
               request, require, result, schema_ok, size)

PARAM = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")


def _path(path):
    require(isinstance(path, str) and path.startswith("/") and "//" not in path)
    require(re.fullmatch(r"[/a-zA-Z0-9_.~-]+", PARAM.sub("x", path)))
    require(not {".", ".."}.intersection(path.split("/")))


def validate_config(config, *, outbound=True):
    require(isinstance(config, dict) and size(config) <= MAX)
    require(config.get("auth_type") in ("none", "bearer", "api_key"))
    base = config.get("base_url")
    if outbound:
        check_url(base)
    _path(urlsplit(base).path or "/")
    endpoints = config.get("endpoints")
    require(isinstance(endpoints, list) and 1 <= len(endpoints) <= 20)
    seen = set()
    for ep in endpoints:
        require(isinstance(ep, dict) and not ep.keys() - {
            "tool_id", "method", "path", "description", "input_schema"})
        name = ep.get("tool_id")
        require(canonical(name) and name != "catalog" and name not in seen)
        seen.add(name)
        require(ep.get("method") in ("GET", "POST", "PATCH", "PUT", "DELETE"))
        require(isinstance(ep.get("description"), str) and len(ep["description"]) <= 400)
        _path(ep.get("path"))
        if "input_schema" in ep:
            require(schema_ok(ep["input_schema"]))
        else:
            require(schema_ok(_schema(ep)))
    return config


def _schema(ep):
    names = sorted(set(PARAM.findall(ep["path"])))
    return ep.get("input_schema", {"type": "object", "required": names,
                                   "properties": {k: {"type": "string"} for k in names}})


def build_tools(config):
    validate_config(config, outbound=False)
    return [dict(tool_id=e["tool_id"], description=e["description"], input_schema=_schema(e),
                 effect=effect(e["method"] == "GET", config)) for e in config["endpoints"]]


def _bind_arguments(path, arguments):
    require(isinstance(arguments, dict) and size(arguments) <= MAX)
    rest = arguments.copy()

    def replace(match):
        key = match[1]
        value = arguments.get(key)
        require(type(value) in (str, int, float) and str(value) not in ("", ".", ".."))
        rest.pop(key, None)
        return quote(str(value), safe="")
    return PARAM.sub(replace, path), rest


@bounded
def execute(config, secret, tool_id, arguments):
    budget = Budget()
    validate_config(config, outbound=False)
    ep = next((e for e in config["endpoints"] if e["tool_id"] == tool_id), None)
    require(ep, "unknown_tool")
    path, rest = _bind_arguments(ep["path"], arguments)
    url = config["base_url"].rstrip("/") + path
    require(urlsplit(url).netloc == urlsplit(config["base_url"]).netloc)
    method = ep["method"]
    query = method in ("GET", "DELETE")
    if query:
        require(all(type(v) in (str, int, float, bool) for v in rest.values()))
    kwargs = {"params": rest} if query else {"json": rest}
    with request(method, url, budget, secret=secret, headers=auth_headers(config, secret), **kwargs) as resp:
        raw = read(resp, budget, secret)
        return result(None if resp.status_code == 204 else decode(raw), secret)


def sync_tools(config, secret):
    tools = build_tools(config)
    first = next((e for e in config["endpoints"] if e["method"] == "GET"), None)
    require(first and not _schema(first).get("required"))
    execute(config, secret, first["tool_id"], {})
    return tools

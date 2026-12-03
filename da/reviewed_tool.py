"""Offline activity and job contracts for standalone reviewed CAD tools."""
from __future__ import annotations

import argparse
import json
import re
from dataclasses import dataclass

from da.lisp import QUIT_SAVED

ENGINE = "Autodesk.AutoCAD+26_0"
ALIAS = "x13stg"
APPBUNDLE = "LeafReviewedToolHostV1"
ACTIVITIES = {"dwg": "LeafRunReviewedToolV1Dwg", "dxf": "LeafRunReviewedToolV1Dxf"}
MAX_ARGS_BYTES = 64 * 1024
MAX_RESULT_BYTES = 256 * 1024


def _activity_id(drawing_format: str) -> str:
    if drawing_format not in ACTIVITIES:
        raise ValueError("unsupported_drawing_format")
    return ACTIVITIES[drawing_format]


def _owner(owner: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", owner):
        raise ValueError("invalid_aps_owner")
    return owner


def activity_spec(owner: str, drawing_format: str) -> dict:
    """Render a definition for the APS publisher without resolving live state."""
    activity_id = _activity_id(drawing_format)
    owner = _owner(owner)
    paths = {
        "HostDwg": f"input.{drawing_format}",
        "Package": "package.zip",
        "Envelope": "envelope.json",
        "Revocations": "revocations.json",
        "RunRequest": "request.json",
    }
    parameters = {name: {"verb": "get", "required": True, "localName": path}
                  for name, path in paths.items()}
    parameters["Result"] = {"verb": "put", "required": True, "localName": "result.json"}
    script = "\r\n".join(['(setvar "CMDECHO" 0)', "LEAFRUNREVIEWEDTOOL", QUIT_SAVED, ""])
    return {
        "id": activity_id,
        "engine": ENGINE,
        "commandLine": [
            r'$(engine.path)\accoreconsole.exe /i "$(args[HostDwg].path)" '
            rf'/al "$(appbundles[{APPBUNDLE}].path)" '
            r'/s "$(settings[script].path)"'
        ],
        "appbundles": [f"{owner}.{APPBUNDLE}+{ALIAS}"],
        "parameters": parameters,
        "settings": {"script": {"value": script}},
        "description": "Run a signed read-only CAD tool package for standalone Studio.",
    }


def _json_bytes(value: object) -> bytes:
    return json.dumps(value, ensure_ascii=False, allow_nan=False,
                      separators=(",", ":")).encode("utf-8")


@dataclass(frozen=True)
class ReviewedToolJob:
    """Identity from the authenticated broker, drawing store, and reviewed catalog."""

    tenant_id: str
    job_id: str
    drawing_version: str
    drawing_sha256: str
    drawing_format: str
    tool: str
    version: str
    package_sha256: str

    def __post_init__(self):
        _activity_id(self.drawing_format)
        for value in (self.tenant_id, self.job_id, self.drawing_version):
            if not isinstance(value, str) or not value.strip() or len(value) > 128:
                raise ValueError("invalid_job_identity")
        for value in (self.drawing_sha256, self.package_sha256):
            if not isinstance(value, str) or not re.fullmatch(r"[a-f0-9]{64}", value):
                raise ValueError("invalid_job_digest")
        if not 3 <= len(self.tool) <= 64 or not re.fullmatch(r"[a-z][a-z0-9]*(?:-[a-z0-9]+)*", self.tool):
            raise ValueError("invalid_tool")
        if not re.fullmatch(r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)", self.version):
            raise ValueError("invalid_version")

    def identity(self) -> dict:
        return {
            "tenant_id": self.tenant_id,
            "job_id": self.job_id,
            "drawing_version": self.drawing_version,
            "drawing_sha256": self.drawing_sha256,
            "drawing_format": self.drawing_format,
            "tool": self.tool,
            "version": self.version,
            "package_sha256": self.package_sha256,
        }

    def request_bytes(self, args: dict) -> bytes:
        if not isinstance(args, dict) or len(_json_bytes(args)) > MAX_ARGS_BYTES:
            raise ValueError("invalid_tool_args")
        return _json_bytes({"schema": "leaf.aps.reviewed-tool.request.v1", **self.identity(), "args": args})

    def activity_ref(self, owner: str) -> str:
        return f"{_owner(owner)}.{_activity_id(self.drawing_format)}+{ALIAS}"

    def result(self, document: dict, *, bundle_version: str) -> dict:
        """Validate output after the caller checks WorkItem correlation and catalog eligibility."""
        if not isinstance(document, dict) or document.get("schema") != "leaf.aps.reviewed-tool.result.v1":
            raise ValueError("invalid_tool_result")
        for field, expected in self.identity().items():
            if document.get(field) != expected:
                raise ValueError(f"result_identity_mismatch:{field}")
        if not bundle_version or document.get("bundle_version") != bundle_version or document.get("engine") != ENGINE:
            raise ValueError("result_runtime_mismatch")
        decision = document.get("decision")
        if decision == "refused":
            reason = document.get("reason")
            if not isinstance(reason, str) or not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", reason):
                raise ValueError("unnamed_tool_refusal")
            if document.get("result") is not None:
                raise ValueError("unexpected_refusal_result")
            return {"decision": decision, "reason": reason, "result": None}
        if decision != "accepted" or document.get("reason") is not None:
            raise ValueError("invalid_tool_decision")
        value = document.get("result")
        if document.get("result_truncated") is not False or value is None or len(_json_bytes(value)) > MAX_RESULT_BYTES:
            raise ValueError("missing_or_truncated_result")
        return {"decision": decision, "reason": None, "result": value}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("owner", help="APS publisher nickname for the rendered activity definitions")
    args = parser.parse_args()
    print(json.dumps([activity_spec(args.owner, ext) for ext in ACTIVITIES], indent=2))


if __name__ == "__main__":
    main()

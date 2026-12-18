"""Server-owned Studio examples. Only registry constants select files on disk."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Annotated, Any, Literal, Mapping, Sequence

from pydantic import BaseModel, ConfigDict, Field

from .project_lifecycle import _validate_content, _validate_path, _validate_project_name


class _Record(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


_Text = Annotated[str, Field(pattern=r"\S")]
_Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class _Drawing(_Record):
    filename: _Text
    dxf: _Text


class _File(_Record):
    path: _Text
    text: str
    sha256: _Digest


class _Evidence(_Record):
    status: Literal["passed"]
    summary: _Text
    sha256: _Digest


class _Build(_Record):
    name: _Text
    manifest: dict[str, Any]
    files: tuple[_File, ...] = Field(min_length=1)
    test_evidence: _Evidence

    def model_post_init(self, context: Any) -> None:
        seen = set()
        for file in self.files:
            if _validate_path(file.path) != file.path or file.path in seen:
                raise ValueError("invalid or duplicate template file path")
            seen.add(file.path)
            content = _validate_content(file.text).encode("utf-8")
            if hashlib.sha256(content).hexdigest() != file.sha256:
                raise ValueError(f"template file digest mismatch: {file.path}")


class _Bundle(_Record):
    template_id: str
    version: int
    name: _Text
    prompt: _Text
    drawing: _Drawing
    build: _Build | None


def _load(template_id: str) -> _Bundle:
    path = Path(__file__).with_name("example_templates") / template_id / "v1" / "bundle.json"
    bundle = _Bundle.model_validate_json(path.read_bytes())
    if bundle.template_id != template_id or bundle.version != 1:
        raise ValueError(f"unexpected template identity in {path}")
    if _validate_project_name(bundle.name) != bundle.name or bundle.drawing.filename != f"{template_id}.dxf":
        raise ValueError(f"invalid template name or drawing filename in {path}")
    return bundle


_BUNDLES = {key: _load(key) for key in ("example-draft-supply", "example-place-blocks")}


def get(template_id: str) -> dict[str, Any] | None:
    """Return an independent snapshot so callers cannot change future copies."""
    bundle = _BUNDLES.get(template_id)
    return bundle.model_dump(mode="json") if bundle is not None else None


TEMPLATE_STAGE_RELEASE_PREFIX = "example-template:"


def stage_release_id(template_id: str, version: int) -> str:
    """Server-owned release marker identifying a template-seeded customization stage."""
    return f"{TEMPLATE_STAGE_RELEASE_PREFIX}{template_id}:v{version}"


def stage_digests(files: Sequence[Mapping[str, Any]]) -> tuple[str, str]:
    """Deterministic ``(staged_commit[40], catalog_digest[64])`` over a template build."""
    normalized = sorted((str(file["path"]), str(file["sha256"])) for file in files)
    digest = hashlib.sha256(
        json.dumps(normalized, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    ).hexdigest()
    return digest[:40], digest


def resolve_template_stage(
    desired_platform_release: str | None,
    staged_commit: str | None,
    catalog_digest: str | None,
    tool_target: str | None,
) -> tuple[str, dict[str, bytes]] | None:
    """Return ``(tool_name, files)`` iff release, target and digests match an immutable template."""
    if (
        not isinstance(desired_platform_release, str)
        or not desired_platform_release.startswith(TEMPLATE_STAGE_RELEASE_PREFIX)
        or not isinstance(staged_commit, str)
        or not isinstance(catalog_digest, str)
    ):
        return None
    rest = desired_platform_release[len(TEMPLATE_STAGE_RELEASE_PREFIX):]
    template_id, sep, ver_part = rest.rpartition(":v")
    if not sep or not template_id or not ver_part.isdigit():
        return None
    bundle = get(template_id)
    if bundle is None or bundle["version"] != int(ver_part):
        return None
    build = bundle["build"]
    if build is None or build["manifest"].get("target") != tool_target:
        return None
    expected_commit, expected_digest = stage_digests(build["files"])
    if staged_commit != expected_commit or catalog_digest != expected_digest:
        return None
    files = {file["path"]: file["text"].encode("utf-8") for file in build["files"]}
    if "tool.json" not in files or "main.csx" not in files:
        return None
    return str(build["name"]), files

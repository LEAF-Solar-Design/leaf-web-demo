"""Server-owned Studio examples. Only registry constants select files on disk."""
from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Annotated, Any, Literal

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

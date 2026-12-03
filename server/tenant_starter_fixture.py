"""Read-only access to the image-shipped tenant starter fixture."""
from __future__ import annotations

import json
import logging
import os
from functools import lru_cache
from pathlib import Path
from typing import Optional, Tuple


SERVER_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = SERVER_DIR.parent
_STARTER_REGISTRY_ERRORS_LOGGED: set[Path] = set()


def starter_fixture_root() -> Optional[Path]:
    root = Path(os.environ.get(
        "LEAF_TENANT_FIXTURE", str(PROJECT_ROOT / "harness" / "tenant-starter")))
    return root.resolve() if root.is_dir() else None


@lru_cache(maxsize=32)
def _starter_registry_ids(root: Path, mtime_ns: Optional[int],
                          size: Optional[int]) -> frozenset[Tuple[str, str, str, str]]:
    """Cache immutable starter identities by fixture root and registry revision.

    Cache failures too; unreadable or malformed registries fail closed, with one
    warning per fixture root rather than one warning per attempted run.
    """
    try:
        raw = json.loads((root / "registry.json").read_text(encoding="utf-8"))
        packages = raw.get("tools") if isinstance(raw, dict) else None
        fields = ("name", "entry", "version", "engine_op")
        if not isinstance(packages, list) or any(
                not isinstance(row, dict) or
                any(not isinstance(row.get(key), str) for key in fields)
                for row in packages):
            raise ValueError("invalid starter registry")
        return frozenset(tuple(row[key] for key in fields) for row in packages)
    except (OSError, ValueError):
        if root not in _STARTER_REGISTRY_ERRORS_LOGGED:
            _STARTER_REGISTRY_ERRORS_LOGGED.add(root)
            logging.getLogger(__name__).warning(
                "tool_loader: starter fallback disabled: unreadable or malformed registry")
        return frozenset()


def is_starter_identity(root: Path, tool: dict) -> bool:
    try:
        stat = (root / "registry.json").stat()
        revision = (stat.st_mtime_ns, stat.st_size)
    except OSError:
        revision = (None, None)
    identity = tuple(tool.get(key) for key in ("name", "entry", "version", "engine_op"))
    return (all(isinstance(value, str) for value in identity) and
            identity in _starter_registry_ids(root, *revision))

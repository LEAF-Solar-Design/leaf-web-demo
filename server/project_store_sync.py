"""G15: pure helpers for committing a Studio project-editor Save to the bound drawing store.

The drawing store (`/api/drawings/{id}/versions` plus a mutation plan per version) is the
source of truth for CAD hosts: AutoCAD Pull reads only it. A project Save records its request
key on the store version it produced (`workitem_id = project-save:<request uuid>`), so a retry
finds that version instead of writing a second one. No I/O here; bounded scans only.
"""
import re
import uuid
from typing import Any, Tuple, Optional

WORKITEM_PREFIX = "project-save:"
STORE_ID_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,62}")
MAX_MANIFEST_SCAN = 10000

class StoreSyncRefusal(Exception):
    def __init__(self, code: str, status: int, message: str, retryable: bool = False):
        super().__init__(message)
        self.code = code
        self.status = status
        self.message = message
        self.retryable = retryable

def workitem_for(request_id: Any) -> str:
    try:
        # uuid.UUID constructor accepts UUID string (with/without hyphens, upper/lower) or UUID object.
        # This will canonicalize it to lower-case hyphenated UUID string.
        uid = uuid.UUID(str(request_id))
        return f"{WORKITEM_PREFIX}{uid}"
    except (ValueError, TypeError, AttributeError):
        raise ValueError("Invalid request_id")

def store_source(provenance: Any) -> Optional[Tuple[str, int]]:
    if not isinstance(provenance, dict):
        return None
    if provenance.get("schema") != "leaf.drawing-import.v1":
        return None
    source = provenance.get("source")
    if not isinstance(source, dict):
        return None
    if source.get("kind") != "account_upload":
        return None
    drawing_id = source.get("drawing_id")
    if not isinstance(drawing_id, str) or not STORE_ID_RE.fullmatch(drawing_id):
        return None
    version = source.get("version")
    # Must be int, not bool, >= 1
    if not isinstance(version, int) or isinstance(version, bool) or version < 1:
        return None
    return (drawing_id, version)

def linked_store_version(manifest: Any, request_id: Any, source_digest: Optional[str] = None) -> Optional[int]:
    # A digest-qualified workitem binds the replay to the exact edited bytes, so a reused
    # request key with different content never reads as already synced.
    workitem = workitem_for(request_id) + (f":{source_digest}" if source_digest else "")
    if not isinstance(manifest, dict):
        return None
    versions = manifest.get("versions")
    if not isinstance(versions, list):
        return None
    # Scan latest MAX_MANIFEST_SCAN entries, backwards (newest first).
    for entry in reversed(versions[-MAX_MANIFEST_SCAN:]):
        if not isinstance(entry, dict):
            continue
        if entry.get("workitem_id") == workitem:
            v = entry.get("v")
            # Must be int, not bool, >= 1
            if isinstance(v, int) and not isinstance(v, bool) and v >= 1:
                return v
    return None

_SHA256 = re.compile(r"[0-9a-f]{64}")


def save_workitem(request_id: Any, project_drawing_id: Any, source_digest: str) -> str:
    """The store version's link to one project save: the request key, the project drawing
    and the exact edited bytes, so a reused key on another drawing or with other bytes never
    reads as already synced. ValueError on a malformed part."""
    if not isinstance(source_digest, str) or not _SHA256.fullmatch(source_digest):
        raise ValueError("Invalid source digest")
    drawing = uuid.UUID(str(project_drawing_id))
    return f"{workitem_for(request_id)}:{drawing}:{source_digest}"


def linked_store_entry(manifest: Any, workitem: str) -> Optional[dict]:
    """The newest manifest entry carrying `workitem`, with an int version >= 1, else None."""
    if not isinstance(manifest, dict) or not isinstance(manifest.get("versions"), list):
        return None
    for entry in reversed(manifest["versions"][-MAX_MANIFEST_SCAN:]):
        if isinstance(entry, dict) and entry.get("workitem_id") == workitem:
            v = entry.get("v")
            if isinstance(v, int) and not isinstance(v, bool) and v >= 1:
                return entry
    return None


def entry_has_plan(entry: Any) -> bool:
    """True when the store version carries a mutation plan AutoCAD can Pull."""
    return isinstance(entry, dict) and isinstance(entry.get("plan_sha256"), str)         and _SHA256.fullmatch(entry["plan_sha256"]) is not None


def sync_note(project_id: Any, parent_version_id: Any) -> str:
    note = f"Studio project save (project {project_id}, parent {parent_version_id})"
    return note[:200]

def refusal_for_store_response(status: int, body: Any) -> StoreSyncRefusal:
    # The drawings routes answer with the err envelope, {"error": {"message": ...}}.
    detail = ""
    if isinstance(body, dict):
        error = body.get("error")
        if isinstance(error, dict) and isinstance(error.get("message"), str):
            detail = error["message"]
        elif isinstance(error, str):
            detail = error
        elif isinstance(body.get("message"), str):
            detail = body["message"]
    detail = detail[:300]
    
    suffix = f" ({detail})" if detail else ""
    
    if status in (409, 422):
        msg = "Saved in Studio, but not sent to AutoCAD: the AutoCAD drawing has changes this save is not based on." + suffix
        return StoreSyncRefusal("STORE_DIVERGED", 409, msg, False)
    elif status == 403:
        return StoreSyncRefusal("STORE_LOCKED", 409, "The drawing is checked out in AutoCAD or another tab. Try again when it is released.", True)
    elif status == 503:
        return StoreSyncRefusal("STORE_UNAVAILABLE", 503, "The drawing store is unavailable. Try again." + suffix, True)
    else:
        msg = "The drawing could not be sent to AutoCAD." + suffix
        return StoreSyncRefusal("STORE_SYNC_FAILED", 502, msg, False)

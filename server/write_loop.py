"""
Write loop (M2): wire the proven drawing.write capability into the PRODUCT loop.

A registered `drawing.write` tool run produces a NEW immutable drawing version in
the versioned store (da/store.py), with undo/redo, working offline (APS_LIVE=0)
and live (APS_LIVE=1). This module is the WRITE BRANCH of the execution chain —
server/broker.py delegates here for any tool whose package declares
`capabilities: ["drawing.write"]`; every read tool takes the unchanged path.

Two representations of a stored version (documented in CONTRACT-ADDENDUM §11):

  * APS_LIVE=0 (mock): a version's payload IS the intake JSON. The write tool's
    `run(intake, params)` returns additive `result.mutations` with `added`,
    `removed`, and/or first-class `transforms`; the chain applies them to the
    CURRENT version's intake -> new intake -> put_drawing.
  * APS_LIVE=1 (live): a version's payload is real DWG bytes; a sibling
    `*.intake.json` cache key holds its source-bound intake. The chain executes
    the authored planner in the sandbox, validates and lowers its mutation data,
    and sends only that closed plan to the fixed LeafApplyMutations Activity.
    That same WorkItem emits the DWG and an inspection intake, so verification
    never starts a second paid AutoCAD process.

Credential discipline: this module NEVER imports da.* at top level. The live
path receives the credential-holding `da` client from the broker (the only
process allowed to hold it), mirroring server/tool_loader.py.
"""
from __future__ import annotations

import copy
import hashlib
import hmac
import json
import logging
import math
import os
import re
import secrets
import sys
import tempfile
import time
from contextlib import contextmanager
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Tuple

from envelopes import DEFAULT_HTTP_STATUS, ErrorCode, err_envelope, ok_envelope
import entity_scope_containment as containment
from mutation_plan import (
    MAX_OPERATIONS,
    canonical_json_bytes,
    emit_plan,
    mutation_scope,
    plan_sha256,
    validate_mutations,
    world_to_ocs,
    world_to_ocs_any,
)
from tenant_id_validator import validate_tenant_id

SERVER_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = SERVER_DIR.parent
CACHED_INTAKE_PATH = PROJECT_ROOT / "data" / "rooftop_demo.intake.json"
DEMO_DWG_PATH = PROJECT_ROOT / "data" / "rooftop_demo.dwg"
LOGGER = logging.getLogger(__name__)

# Make da/store.py importable. APPEND (never front-insert) so a stdlib module is
# never shadowed by a da/ sibling (e.g. da/queue.py); `store` is da-only and still
# resolves. store.py itself front-inserts da/ once imported — the existing,
# accepted behavior of every code path that touches the store.
_DA_DIR = str(PROJECT_ROOT / "da")
if _DA_DIR not in sys.path:
    sys.path.append(_DA_DIR)

# Credential stripper for report urls. Imported eagerly (leaf-pure: stdlib only,
# no da/client import) so no error path can forget it and emit a raw presigned
# url into an envelope, a log line, or a receipt.
import redact  # noqa: E402

# Well-known demo drawing bootstrapped from the cached intake at APS_LIVE=0.
DEMO_DRAWING_ID = "demo"
# Reserved tenant-id namespace for ephemeral guest uploads (server/guest_uploads.py
# mints these; server-side ONLY). The prefix is load-bearing for two fail-closed
# rules: guest tenants store in an isolated, purgeable filesystem root
# (backend_for_tenant), and ensure_demo_drawing NEVER bootstraps a drawing for
# them (a guest has no drawings except what extraction actually produced).
GUEST_TENANT_PREFIX = "guest-"
# Fixed reviewed Activity. Tenant-authored code can produce data only; it can
# never select an Activity or supply executable input to Design Automation.
WRITE_ACTIVITY = "LeafApplyMutations"
DATA_PLAN_TOOL_NAME = "cad-edit-plan"
DATA_PLAN_TOOL_VERSION = "1.0.0"
DATA_PLAN_PROVENANCE_CONTRACT = "leaf.data-plan.v1"
MAX_OUTPUT_INTAKE_BYTES = 64 * 1024 * 1024
# Keep equal to engine/export_fidelity.py's MAX_OUTPUT_BYTES without eager imports.
MAX_ORACLE_DXF_BYTES = 67_108_864
USD_PER_HR = float(os.environ.get("APS_USD_PER_HR", "10"))
_SCOPE_ORACLE = None


def _scope_oracle():
    global _SCOPE_ORACLE
    if _SCOPE_ORACLE is None:
        # Append engine/ only when the opted-in oracle needs its standalone modules.
        engine_dir = str(PROJECT_ROOT / "engine")
        if engine_dir not in sys.path:
            sys.path.append(engine_dir)
        import export_fidelity  # noqa: F401
        from mutation_scope_diff import MutationScope, compare_scoped

        _SCOPE_ORACLE = (MutationScope, compare_scoped)
    return _SCOPE_ORACLE


class ProofStateUnreadable(RuntimeError):
    """A version's cache-proof state could not be READ (transport), so the
    reader can neither trust nor refute the cache. Deliberately NOT a
    ValueError: the route family maps (KeyError, ValueError) to non-retryable
    404/400 ("that version does not exist"), and this is a different answer —
    the version exists, the store is just unreachable right now. Callers
    surface it as a retryable 503."""


# --------------------------------------------------------------------------- #
# tool classification + backend selection
# --------------------------------------------------------------------------- #
def is_write_tool(tool: Dict[str, Any]) -> bool:
    """True iff the tool package declares the drawing.write capability (§2)."""
    caps = (tool or {}).get("capabilities") or []
    return "drawing.write" in caps


def store_dir() -> str:
    """Local filesystem store root (gitignored). Env LEAF_STORE_DIR overrides so
    tests and the app+broker pair can share an isolated directory."""
    return os.environ.get("LEAF_STORE_DIR", str(SERVER_DIR / "drawings"))


def blob_store_mode() -> str:
    """Return the configured durable blob location, independent of APS use."""
    mode = os.environ.get("LEAF_BLOB_STORE", "legacy").strip().lower()
    if mode not in {"legacy", "filesystem", "aps_oss"}:
        raise RuntimeError(
            "LEAF_BLOB_STORE must be 'legacy', 'filesystem', or 'aps_oss'")
    return mode


def _cleanup_scratch_objects(da: Any, scratch_keys) -> None:
    """Best-effort immediate cleanup with nonsecret failure telemetry."""
    if not scratch_keys:
        return
    delete = (
        getattr(da, "delete_scratch_object", None)
        or getattr(da, "delete_object", None)
    )
    if delete is None:
        for key in scratch_keys:
            LOGGER.warning(
                "APS scratch cleanup unavailable",
                extra={
                    "scratch_key_sha256": hashlib.sha256(
                        str(key).encode("utf-8")
                    ).hexdigest(),
                    "error_type": "DeleteMethodUnavailable",
                },
            )
        return
    for key in scratch_keys:
        try:
            delete(key)
        except Exception as exc:  # noqa: BLE001 - cleanup stays best effort
            LOGGER.warning(
                "APS scratch cleanup failed",
                extra={
                    "scratch_key_sha256": hashlib.sha256(
                        str(key).encode("utf-8")
                    ).hexdigest(),
                    "error_type": type(exc).__name__,
                },
            )


# Stable, public reason codes for a refused drawing mutation. They travel to the
# caller as the envelope's ``error.reason_code`` and to the broker log as
# ``reason=``, so a 503 names the precondition that refused it instead of
# costing a log-spelunking round trip across four log groups. Each names a
# CONFIGURATION or FENCE state only: never a tenant, drawing, path, or secret.
MUTATION_REFUSED_ENV_DISABLED = "drawing_mutations_env_disabled"
MUTATION_REFUSED_FENCE_CLOSED = "drawing_mutations_fence_closed"
MUTATION_REFUSED_FENCE_UNREADABLE = "drawing_mutations_fence_unreadable"
MUTATION_REFUSED_LOCK_UNAVAILABLE = "drawing_mutations_fence_lock_unavailable"
MUTATION_REFUSED_UNATTRIBUTED = "drawing_mutations_refused_unattributed"

MUTATION_REFUSAL_MESSAGES: Dict[str, str] = {
    MUTATION_REFUSED_ENV_DISABLED:
        "drawing mutations are disabled by configuration "
        "(LEAF_DRAWING_MUTATIONS_ENABLED is not \"1\")",
    MUTATION_REFUSED_FENCE_CLOSED:
        "drawing mutations are fenced shut for a storage cutover "
        "(LEAF_DRAWING_MUTATIONS_FENCE_FILE does not hold \"1\")",
    MUTATION_REFUSED_FENCE_UNREADABLE:
        "the drawing mutation fence file is unreadable, so mutations fail closed "
        "(LEAF_DRAWING_MUTATIONS_FENCE_FILE)",
    MUTATION_REFUSED_LOCK_UNAVAILABLE:
        "the drawing mutation fence lock is unavailable on this host, "
        "so mutations fail closed",
    MUTATION_REFUSED_UNATTRIBUTED:
        "drawing mutations were refused by the mutation fence",
}


def mutation_refusal_message(reason: Optional[str]) -> str:
    """Public message for a reason code. Unknown codes fail SAFE, never raise:
    an observability path must not be able to turn a 503 into a 500."""
    return MUTATION_REFUSAL_MESSAGES.get(
        reason or "", MUTATION_REFUSAL_MESSAGES[MUTATION_REFUSED_UNATTRIBUTED])


def mutation_refusal_envelope(
    reason: Optional[str], *, error_code: str,
    tool: Optional[str] = None, version: Optional[str] = None,
) -> Dict[str, Any]:
    """The retryable refusal envelope for a closed mutation gate, carrying
    ``error.reason_code``. The caller keeps its own error code and HTTP status,
    so this changes what a refusal SAYS, never whether or how it refuses.

    ``None`` is attributed as unattributed rather than guessed."""
    reason = reason or MUTATION_REFUSED_UNATTRIBUTED
    env = err_envelope(error_code, mutation_refusal_message(reason),
                       retryable=True, tool=tool, version=version)
    env["error"]["reason_code"] = reason
    return env


def log_mutation_refused(logger: logging.Logger, reason: Optional[str], *,
                         surface: str) -> str:
    """Write the one refusal log line on the CALLER's logger; return the
    attributed reason.

    ``surface`` is a fixed literal naming the refusing code path. The line
    carries configuration state only: no tenant, drawing, ledger key, fence
    path, or credential. Written on refusals only, so admitted work is silent.
    """
    reason = reason or MUTATION_REFUSED_UNATTRIBUTED
    logger.warning("drawing_mutation_refused reason=%s surface=%s",
                   reason, surface)
    return reason


def fence_refusal() -> Optional[str]:
    """Typed live cutover state from the shared EFS fence FILE alone.

    ``None`` means open; anything else is the stable reason code that refused.
    ONE read decides and reports, so the reason a caller is told is the reason
    it was actually refused, with no re-read to race the cutover control.

    The fence is the one authority EVERY drawing-authority lane shares, so a
    storage cutover drains already-running app and broker tasks without waiting
    for an ECS rollout. No fence configured means no cutover is in progress.
    Missing, unreadable, or malformed fence state fails CLOSED.
    """
    fence = os.environ.get("LEAF_DRAWING_MUTATIONS_FENCE_FILE", "").strip()
    if not fence:
        return None
    try:
        state = Path(fence).read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        return MUTATION_REFUSED_FENCE_UNREADABLE
    return None if state == "1" else MUTATION_REFUSED_FENCE_CLOSED


def fence_open() -> bool:
    """Boolean view of ``fence_refusal``. The typed form is the ONE rule; this
    is a projection of it, so the two can never disagree."""
    return fence_refusal() is None


def drawing_mutations_refusal() -> Optional[str]:
    """Typed gate for the authored / checkout / broker-run lane: the env default
    AND the fence. ``None`` means admitted, else the reason code that refused.

    Scoped to THAT lane on purpose. The upload/import lane has its own env gate
    (``upload_import_mutations_enabled``) and must not be closed by this one --
    see ``upload_mutation_commit_guard``.

    The env flag is checked FIRST so a deployment-level drain is reported as
    itself rather than as a storage cutover, which is exactly the attribution
    the old boolean gate could not make.
    """
    if os.environ.get("LEAF_DRAWING_MUTATIONS_ENABLED", "1") != "1":
        return MUTATION_REFUSED_ENV_DISABLED
    return fence_refusal()


def drawing_mutations_enabled() -> bool:
    """Boolean view of ``drawing_mutations_refusal`` (see there for the rule)."""
    return drawing_mutations_refusal() is None


@contextmanager
def _fence_held(decide, *, denied):
    """Hold the shared cutover fence across one durable drawing commit.

    Linux tasks take a shared flock.  The protected cutover control takes the
    matching exclusive lock before changing the fence, so it waits for every
    admitted commit and prevents a late old-task write from crossing the drain.

    ``decide`` is the lane's own open/closed rule, evaluated INSIDE the lock so
    the answer cannot go stale between the check and the commit.

    ``denied`` is what a caller is handed when the LOCK ITSELF is unavailable
    (no fcntl), which is a fail-closed refusal rather than the lane's answer.
    Both callers are typed and pass ``MUTATION_REFUSED_LOCK_UNAVAILABLE``, so
    that refusal is never indistinguishable from a drained fence. The boolean
    guards are projections of those typed guards, not further callers.
    """
    fence = os.environ.get("LEAF_DRAWING_MUTATIONS_FENCE_FILE", "").strip()
    if not fence:
        yield decide()
        return
    lock_path = f"{fence}.lock"
    Path(lock_path).parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "a+b") as lock_file:
        try:
            import fcntl  # Linux deployment; unavailable on Windows unit hosts.
        except ImportError:
            yield denied
            return
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_SH)
        try:
            yield decide()
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


@contextmanager
def drawing_mutation_commit_guard():
    """Boolean view of ``drawing_mutation_refusal_guard`` for the authored /
    checkout / broker-run lane: same lock, same single read.

    Never hand the TYPED guard's value to a caller that reads it as a boolean.
    A reason code is a truthy string, so that would invert the gate."""
    with drawing_mutation_refusal_guard() as refusal:
        yield refusal is None


@contextmanager
def drawing_mutation_refusal_guard():
    """Typed sibling of ``drawing_mutation_commit_guard``.

    Yields ``None`` when the commit is admitted, else the stable reason code
    that refused it. Same lock, same rule, ONE fence read taken inside the lock,
    so the reason a route reports is the reason the guard actually refused on
    and cannot be re-read into a different answer by a concurrent cutover.
    """
    with _fence_held(drawing_mutations_refusal,
                     denied=MUTATION_REFUSED_LOCK_UNAVAILABLE) as refusal:
        yield refusal


@contextmanager
def upload_mutation_refusal_guard():
    """Commit guard for the upload / import lane: ONLY the shared fence.

    Yields ``None`` when the commit is admitted, else the reason code that
    refused it: fence closed, fence unreadable, or lock unavailable. Never
    ``MUTATION_REFUSED_ENV_DISABLED``, because this lane never reads that flag.

    That lane's env gate is ``upload_import_mutations_enabled``, checked by the
    caller. Folding ``LEAF_DRAWING_MUTATIONS_ENABLED`` in here would let an
    authored-lane drain silently close uploads too -- exactly the coupling
    ``test_upload_gate_is_independent_from_authored_mutation_gate`` forbids.
    The fence FILE still applies, because a storage cutover really does drain
    every lane.
    """
    with _fence_held(fence_refusal,
                     denied=MUTATION_REFUSED_LOCK_UNAVAILABLE) as refusal:
        yield refusal


@contextmanager
def upload_mutation_commit_guard():
    """Boolean view of ``upload_mutation_refusal_guard`` (see there)."""
    with upload_mutation_refusal_guard() as refusal:
        yield refusal is None


def upload_import_mutations_enabled() -> bool:
    """Fail-closed gate for upload admission and canonical upload import."""
    return os.environ.get("LEAF_UPLOAD_IMPORT_MUTATIONS_ENABLED", "0") == "1"


def default_backend(*, aps_live: bool = False, da: Any = None):
    """Pick storage independently from whether execution uses live APS.

    ``aps_live`` remains for caller compatibility. ``LEAF_BLOB_STORE`` owns
    the storage choice. APS OSS is available only with a broker-side client.
    """
    import store  # lazy (store imports da/client)
    mode = blob_store_mode()
    if mode == "aps_oss" or (mode == "legacy" and aps_live and da is not None):
        if da is None:
            raise RuntimeError(
                "LEAF_BLOB_STORE=aps_oss requires the broker-side APS client")
        return store.OSSBackend()
    return store.FilesystemBackend(store_dir())


def guest_store_dir() -> str:
    """Isolated store root for GUEST tenants only (gitignored, env-overridable).

    Guests get their own filesystem root — never the default backend — because
    the retention promise ("deleted after N hours") is only honest on a store
    the purge job can provably delete from, and the StorageBackend interface
    has no delete: guest_uploads.purge_expired() deletes at the FILESYSTEM
    level, which is only sound when every guest artifact lives under this one
    root and nothing else does."""
    return os.environ.get("LEAF_GUEST_STORE_DIR", str(SERVER_DIR / "guest_drawings"))


def backend_for_tenant(tenant_id: str, *, aps_live: bool = False, da: Any = None):
    """The store backend for ONE tenant: guest tenants -> the isolated local
    guest store (always filesystem, even at APS_LIVE=1 — see guest_store_dir);
    everyone else -> default_backend, byte-identical to before this seam."""
    import store  # lazy (store imports da/client)
    if str(tenant_id).startswith(GUEST_TENANT_PREFIX):
        return store.FilesystemBackend(guest_store_dir())
    return default_backend(aps_live=aps_live, da=da)


def upload_backend_for_tenant(tenant_id: str):
    """Credential-free backend for staged upload state and extracted artifacts.

    The app and broker share ``LEAF_STORE_DIR`` and ``LEAF_GUEST_STORE_DIR`` on
    the durable drawings volume. APS extraction crosses the broker HTTP seam,
    but upload marker, raw file, and intake-cache persistence stays on that
    shared volume. The tenant-facing app must never construct an OSS backend,
    because doing so loads the broker-only APS credential.
    """
    return backend_for_tenant(tenant_id, aps_live=False, da=None)


def _drawing_id(params: Dict[str, Any]) -> str:
    did = (params or {}).get("drawing_id")
    return str(did) if did else DEMO_DRAWING_ID


def target_drawing_id(params: Dict[str, Any]) -> str:
    """The store drawing a run will WRITE, from its params.

    Public because the /api/run route has to resolve the same drawing this
    module will publish to, when it exchanges a checkout capability for the
    lock's identity. It must not re-derive that id: `req.dwg` is the INTAKE
    source (e.g. `rooftop_demo`) and is frequently a different drawing from
    `params.drawing_id`, so a route computing its own answer could verify a
    capability against one drawing and publish to another.
    """
    return _drawing_id(params)


# --------------------------------------------------------------------------- #
# intake representation helpers
# --------------------------------------------------------------------------- #
def intake_cache_key(tenant_id: str, drawing_id: str, version: int) -> str:
    """Sibling key holding a version's cached intake JSON (used on the live path
    where the version blob itself is DWG bytes, not intake)."""
    import store
    v = int(version)
    return (f"tenants/{store.sanitize_id(tenant_id)}/drawings/"
            f"{store.sanitize_id(drawing_id)}/v/{v:08d}.intake.json")


def edited_source_key(tenant_id: str, drawing_id: str, version: int) -> str:
    """Sibling key holding the RAW edited DXF a browser edit saved as this
    version (card F-3). The version's own payload stays intake JSON (the
    chain's mock-writer idiom, viewer-readable with no cache machinery); this
    sidecar preserves the full-fidelity document — every entity the intake
    subset cannot represent — for re-edit, bound by a sibling proof or the
    legacy re-parse fallback."""
    import store
    v = int(version)
    return (f"tenants/{store.sanitize_id(tenant_id)}/drawings/"
            f"{store.sanitize_id(drawing_id)}/v/{v:08d}.edited.dxf")


def edited_source_proof_key(tenant_id: str, drawing_id: str, version: int) -> str:
    """Binding proof for an edited DXF and its version payload."""
    return edited_source_key(tenant_id, drawing_id, version) + ".proof.json"


def version_content_sha256(backend, tenant_id: str, drawing_id: str,
                           version: int) -> Optional[str]:
    """Digest the stored sidecar or DWG source, never synthesized DXF."""
    import store
    v, vkey = store.resolve_version(backend, tenant_id, drawing_id, version)
    skey = edited_source_key(tenant_id, drawing_id, v)
    if backend.exists(skey):
        return hashlib.sha256(backend.get(skey)).hexdigest()
    source = backend.get(vkey)
    if source.startswith(DWG_MAGIC):
        return hashlib.sha256(source).hexdigest()
    return None


def publish_edited_source(backend, tenant_id: str, drawing_id: str, version: int,
                          raw: bytes, payload_bytes: bytes) -> None:
    """Publish the sidecar first; an unavailable proof only costs a re-parse."""
    backend.put(edited_source_key(tenant_id, drawing_id, version), raw)
    proof = {
        "sidecar_sha256": hashlib.sha256(raw).hexdigest(),
        "payload_sha256": hashlib.sha256(payload_bytes).hexdigest(),
    }
    try:
        backend.put(edited_source_proof_key(tenant_id, drawing_id, version),
                    json.dumps(proof, separators=(",", ":")).encode("utf-8"))
    except Exception:  # noqa: BLE001 - the sidecar remains readable by re-parse
        pass


def intake_cache_proof_key(tenant_id: str, drawing_id: str, version: int) -> str:
    """Binding proof for a derived intake cache beside a raw DWG version."""
    return intake_cache_key(tenant_id, drawing_id, version) + ".proof.json"


def dxf_cache_key(tenant_id: str, drawing_id: str, version: int) -> str:
    """W4g-1 (engine reach): the ASCII DXF dwg2dxf derived from a raw DWG
    version, cached beside it so the browser engine's second open of the
    same head costs one blob read, not one caged conversion. Immutable like
    every other version-scoped key; bound to its source by the proof below."""
    import store
    v = int(version)
    return (f"tenants/{store.sanitize_id(tenant_id)}/drawings/"
            f"{store.sanitize_id(drawing_id)}/v/{v:08d}.dxf")


def dxf_cache_proof_key(tenant_id: str, drawing_id: str, version: int) -> str:
    """Binding proof for the derived DXF cache (source digest + cache digest)."""
    return dxf_cache_key(tenant_id, drawing_id, version) + ".proof.json"


def publish_intake_cache(backend, tenant_id: str, drawing_id: str, version: int,
                         source_bytes: bytes, intake: Dict[str, Any]) -> str:
    """Publish derived intake plus a binding to its immutable DWG source.

    A cache that is merely valid JSON can belong to another DWG. The proof
    binds its digest, source digest, key, and version. Readers fail closed if a
    crash leaves the cache without the proof or either artifact is replaced.
    """
    if not isinstance(intake, dict):
        raise ValueError("intake payload is not an object")
    cache_key = intake_cache_key(tenant_id, drawing_id, version)
    cache_bytes = json.dumps(intake, separators=(",", ":")).encode("utf-8")
    proof = {
        "schema": 1,
        "version": int(version),
        "source_sha256": hashlib.sha256(bytes(source_bytes)).hexdigest(),
        "intake_ref": cache_key,
        "intake_sha256": hashlib.sha256(cache_bytes).hexdigest(),
    }
    # The cache is the ordered publication boundary. PR #254 made a missing
    # proof readable through trust-on-first-read plus self-heal, so once these
    # exact cache bytes win the immutable key readers never observe a rejected
    # cache solely because the following proof write was interrupted.
    backend.put_if_absent_or_verify(cache_key, cache_bytes)
    proof_key = intake_cache_proof_key(tenant_id, drawing_id, version)
    proof_bytes = json.dumps(proof, separators=(",", ":")).encode("utf-8")
    try:
        backend.put_if_absent_or_verify(proof_key, proof_bytes)
    except Exception:  # noqa: BLE001
        # Do not guess whether this was transport or a conflicting winner.
        # The one authoritative reader either validates/self-heals the exact
        # source/cache pair or raises with PR #254's proof taxonomy.
        read_intake(backend, tenant_id, drawing_id, version)
    return cache_key


# --------------------------------------------------------------------------- #
# W4g-1: a version as DXF bytes (the browser engine's reach)
# --------------------------------------------------------------------------- #

# The served document is bounded by the SAME ceiling the browser engine
# refuses at (web/src/cadedit/engineSession.js MAX_DOCUMENT_BYTES). A document
# the engine would refuse is refused here with the sentence, never shipped
# only to be refused after the transfer.
MAX_DXF_BYTES = 16 * 1024 * 1024
# Every DWG since R13 starts with its version string ("AC1015", "AC1032", ...).
DWG_MAGIC = b"AC1"


class DxfUnavailable(Exception):
    """A version exists but cannot be served as DXF right now. Carries the
    envelope error code, the HTTP status and the retryable flag so the router
    answers typed, never a raw 500."""

    def __init__(self, error_code: str, message: str, status_code: int, retryable: bool) -> None:
        super().__init__(message)
        self.error_code = error_code
        self.message = message
        self.status_code = int(status_code)
        self.retryable = bool(retryable)


def _json_object_or_none(raw: bytes) -> Optional[Dict[str, Any]]:
    try:
        value = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def _sidecar_bound(raw: bytes, payload: Dict[str, Any], payload_bytes: bytes,
                   *, backend=None, proof_key: Optional[str] = None) -> bool:
    """Bind by saved digests, re-parsing only if the proof cannot be loaded.

    A loaded disagreement refuses the sidecar. This catches corruption and a
    sidecar swapped without its proof. Store writers can replace both proof
    and sidecar, but can also replace the authoritative payload; neither this
    proof nor the legacy re-parse protects against that actor.
    """
    if backend is not None and proof_key is not None:
        try:
            proof = json.loads(backend.get(proof_key).decode("utf-8"))
        except Exception:  # noqa: BLE001 - missing/unreadable proof uses legacy binding
            pass
        else:
            return proof == {
                "sidecar_sha256": hashlib.sha256(raw).hexdigest(),
                "payload_sha256": hashlib.sha256(payload_bytes).hexdigest(),
            }
    import dxf_intake
    try:
        intake = dxf_intake.parse_dxf_bytes(
            raw, source_name=str(payload.get("dwg") or "edited.dxf"),
            include_model_entity_counts="model_entity_counts" in payload,
            include_paper_entity_locations="paper_entity_locations" in payload,
        )
    except dxf_intake.DxfParseError:
        return False
    # New edited saves record this parser's width coverage. Older payloads
    # retain their original bytes and must still bind without the new field.
    if payload.get("polylineWidthCovered") is True:
        intake["polylineWidthCovered"] = True
    comparable = dxf_intake.for_snapshot(intake, payload)
    canonical = json.dumps(comparable, separators=(",", ":")).encode("utf-8")
    return hmac.compare_digest(
        hashlib.sha256(canonical).hexdigest(), hashlib.sha256(payload_bytes).hexdigest())


def read_bound_edited_source(backend, tenant_id: str, drawing_id: str, version: int,
                             payload_bytes: bytes, payload: Dict[str, Any]) -> Optional[bytes]:
    """Read only the full-fidelity edited sidecar bound to this JSON payload."""
    key = edited_source_key(tenant_id, drawing_id, version)
    if not backend.exists(key):
        return None
    raw = backend.get(key)
    if len(raw) <= MAX_DXF_BYTES and _sidecar_bound(
            raw, payload, payload_bytes, backend=backend,
            proof_key=edited_source_proof_key(tenant_id, drawing_id, version)):
        return raw
    return None


def read_dxf(backend, tenant_id: str, drawing_id: str,
             version="head", *, source_binding=None) -> Tuple[int, bytes, str]:
    """Resolve `version` and return (version_int, dxf_bytes, source), where
    `source` names the leg taken: "edited-sidecar" (a browser-edited version's
    own full-fidelity DXF, bound to the payload), "intake-synth" (the payload
    intake synthesized to DXF), "dwg2dxf" (a raw DWG converted now, cached
    digest-bound) or "dwg2dxf-cache" (that cache, proof verified). Each leg
    fails closed on its own terms: an unbound sidecar falls to the payload,
    an unbound cache is refused rather than served, a conversion failure
    carries the converter's own code. Raises KeyError/ValueError for a
    missing drawing or version (the router's 404) and DxfUnavailable for
    every other refusal. A canonical project may supply its immutable source
    binding (ref/sha256/bytes) with an explicit positive version; that path
    verifies the scoped version key and bytes without a legacy manifest."""
    import store
    if source_binding is None:
        v, vkey = store.resolve_version(backend, tenant_id, drawing_id, version)
    else:
        if type(version) is not int or version < 1 or not isinstance(source_binding, dict):
            raise DxfUnavailable("BAD_PARAMS", "the pinned drawing source binding is invalid", 422, False)
        v, vkey = version, store.drawing_version_key(tenant_id, drawing_id, version)
        digest = source_binding.get("sha256")
        if (source_binding.get("ref") != vkey or not isinstance(digest, str)
                or re.fullmatch(r"[0-9a-f]{64}", digest) is None
                or type(source_binding.get("bytes")) is not int or source_binding["bytes"] < 1):
            raise DxfUnavailable("BAD_PARAMS", "the pinned drawing source binding is invalid", 422, False)
    source = backend.get(vkey)
    if source_binding is not None and (not isinstance(source, bytes)
            or len(source) != source_binding["bytes"] or hashlib.sha256(source).hexdigest() != digest):
        raise DxfUnavailable("BAD_PARAMS", "the pinned drawing source bytes do not match their binding", 409, False)
    payload = _json_object_or_none(source)
    if payload is not None:
        raw = read_bound_edited_source(backend, tenant_id, drawing_id, v, source, payload)
        if raw is not None:
            return v, raw, "edited-sidecar"
        import intake_dxf
        try:
            data = intake_dxf.intake_to_dxf(payload)
        except intake_dxf.IntakeDxfError as exc:
            raise DxfUnavailable(
                "BAD_PARAMS", f"this version's intake cannot be expressed as DXF: {exc}",
                422, False) from exc
        if len(data) > MAX_DXF_BYTES:
            raise DxfUnavailable(
                "BAD_PARAMS", f"the DXF for this version is {len(data)} bytes, over the "
                f"{MAX_DXF_BYTES}-byte browser engine ceiling", 413, False)
        return v, data, "intake-synth"

    if not source.startswith(DWG_MAGIC):
        raise DxfUnavailable(
            "BAD_PARAMS", "this version's payload is neither intake JSON nor a DWG",
            422, False)
    ckey = dxf_cache_key(tenant_id, drawing_id, v)
    pkey = dxf_cache_proof_key(tenant_id, drawing_id, v)
    source_digest = hashlib.sha256(source).hexdigest()
    if backend.exists(ckey):
        cached = backend.get(ckey)
        proof = _json_object_or_none(backend.get(pkey)) if backend.exists(pkey) else None
        expected = {
            "schema": 1,
            "version": int(v),
            "source_sha256": source_digest,
            "dxf_ref": ckey,
            "dxf_sha256": hashlib.sha256(cached).hexdigest(),
        }
        if proof == expected and len(cached) <= MAX_DXF_BYTES:
            return v, cached, "dwg2dxf-cache"
        # A cache that is not provably this source's output is never served:
        # a swapped blob would put a different drawing in the drafter's hands.
        raise DxfUnavailable(
            "INTERNAL", "the converted DXF cached for this version is not bound to "
            "its source; refusing to serve it", 503, False)
    import dwg_convert
    fd, tmp = tempfile.mkstemp(suffix=".dwg")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(source)
        try:
            with dwg_convert.converted_dxf(Path(tmp)) as dxf_path:
                data = Path(dxf_path).read_bytes()
        except dwg_convert.ConvertError as exc:
            raise DxfUnavailable(
                exc.error_code, exc.message,
                503 if exc.error_code == "INTERNAL" else 422, exc.retryable) from exc
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass
    if len(data) > MAX_DXF_BYTES:
        raise DxfUnavailable(
            "BAD_PARAMS", f"the converted DXF is {len(data)} bytes, over the "
            f"{MAX_DXF_BYTES}-byte browser engine ceiling", 413, False)
    proof = {
        "schema": 1,
        "version": int(v),
        "source_sha256": source_digest,
        "dxf_ref": ckey,
        "dxf_sha256": hashlib.sha256(data).hexdigest(),
    }
    # Best-effort publication, cache first then proof (the reader above only
    # trusts the pair). dwg2dxf is deterministic, so a concurrent winner wrote
    # the same bytes; any other failure just costs the next read a conversion.
    try:
        backend.put_if_absent_or_verify(ckey, data)
        backend.put_if_absent_or_verify(
            pkey, json.dumps(proof, separators=(",", ":")).encode("utf-8"))
    except Exception:  # noqa: BLE001
        pass
    return v, data, "dwg2dxf"


def upload_marker_key(tenant_id: str, drawing_id: str) -> str:
    """Sibling key holding an uploaded drawing's upload/extraction state
    (server/guest_uploads.py writes it; ensure_demo_drawing consults it as a
    fail-closed guard). Lives next to manifest.json so purge deletes it with
    the drawing directory."""
    import store
    return (f"tenants/{store.sanitize_id(tenant_id)}/drawings/"
            f"{store.sanitize_id(drawing_id)}/upload.state.json")


class IntakeSourceDigestMismatch(ValueError):
    """The bytes read for a version differ from its recorded hash."""

    def __init__(self, observed_sha256: str):
        super().__init__("drawing version source digest mismatch")
        self.observed_sha256 = observed_sha256


def read_intake(backend, tenant_id: str, drawing_id: str,
                version="head", *,
                expected_source_sha256: Optional[str] = None) -> Tuple[int, Dict[str, Any]]:
    """Resolve `version` and return (version_int, intake_dict).

    A JSON-object version blob is its own intake (mock representation). A raw
    DWG version may use a sibling cache only when an upload marker or cache proof
    binds that cache to the exact immutable source bytes. Raises KeyError or
    ValueError on a missing, corrupt, or unbound representation. When the
    caller supplies a manifest digest, check the source before using its intake."""
    import store
    v, vkey = store.resolve_version(backend, tenant_id, drawing_id, version)
    try:
        manifest = store.load_manifest(backend, tenant_id, drawing_id)
        entry = next((e for e in manifest["versions"] if int(e["v"]) == v), {})
    except Exception:  # Optional metadata; source/cache proofs still apply below.
        entry = {}
    is_bundle = (entry.get("note") or "").startswith("solar-bundle:")
    if is_bundle and expected_source_sha256 is None:
        return v, store.read_graph_bundle(backend, tenant_id, drawing_id, v)["intake"]
    source = backend.get(vkey)
    source_digest = None
    if expected_source_sha256 is not None:
        source_digest = hashlib.sha256(source).hexdigest()
        if source_digest != expected_source_sha256:
            raise IntakeSourceDigestMismatch(source_digest)
    if is_bundle:
        return v, store.read_graph_bundle(backend, tenant_id, drawing_id, v)["intake"]
    try:
        direct = json.loads(source.decode("utf-8"))
        if isinstance(direct, dict):
            return v, direct
    except (UnicodeDecodeError, ValueError):
        pass

    ckey = intake_cache_key(tenant_id, drawing_id, v)
    if not backend.exists(ckey):
        raise ValueError("raw DWG version has no intake cache")
    candidate = backend.get(ckey)
    source_digest = source_digest or hashlib.sha256(source).hexdigest()
    intake_digest = hashlib.sha256(candidate).hexdigest()

    # Uploaded v1 already has a durable source/cache proof in its marker.
    import guest_uploads
    marker = guest_uploads.read_marker(backend, tenant_id, drawing_id)
    marker_applies = marker is not None and marker.get("extracted_version") == v
    marker_bound = False
    if marker_applies:
        if (
            marker.get("status") != "ready"
            or marker.get("intake_ref") != ckey
            or not hmac.compare_digest(
                str(marker.get("content_sha256") or ""), source_digest)
        ):
            raise ValueError("ready upload has no source-bound intake proof")
        if not hmac.compare_digest(
            str(marker.get("intake_sha256") or ""), intake_digest
        ):
            raise ValueError("ready upload intake does not match its source proof")
        marker_bound = True

    if not marker_bound:
        pkey = intake_cache_proof_key(tenant_id, drawing_id, v)
        expected = {
            "schema": 1,
            "version": int(v),
            "source_sha256": source_digest,
            "intake_ref": ckey,
            "intake_sha256": intake_digest,
        }
        try:
            proof_exists = backend.exists(pkey)
        except Exception as exc:  # noqa: BLE001 — transport, retryable
            raise ProofStateUnreadable(
                "raw DWG intake cache proof state is unreadable") from exc
        if not proof_exists:
            # PRE-PROOF-ERA version: the sidecar proof was introduced with the
            # restore lane (PR #243) and no backfill exists, so every live DWG
            # version created before it has a cache and NO proof. Refusing
            # here bricked all of them (head reads, write preflights,
            # undo/redo, restore). Trust-on-first-read: accept the cache
            # exactly as every reader did before the proof era — strictly
            # stronger than that status quo, never weaker for new versions —
            # and MINT the missing proof from what we just read, so this
            # version is bound from now on (self-healing backfill). The
            # backfill write is best-effort: a read must not fail because a
            # repair write could not land; the next read retries it.
            # Mint ladder, fail-closed on every DETECTED conflict:
            #  * put_if_absent_or_verify raising store.ImmutableConflict means
            #    a DIFFERENT proof already won this key — that is a detected
            #    conflict, never a transport blip, and must refuse the read.
            #    (A bare ValueError is NOT a conflict signal: OSS credential
            #    parsing or response decoding can raise it for transport
            #    reasons; those fall to the re-read.)
            #  * a transport failure during the mint proves nothing; the key
            #    state is then confirmed by a re-read, where ABSENT means the
            #    pure legacy case (serve, pre-proof status quo), a readable
            #    proof must match, and an UNREADABLE state refuses the read
            #    (retryable blip; serving past a possibly-conflicting proof
            #    is the round-3 reproduction).
            # When the mint returns cleanly it has already get-verified the
            # winner equals our bytes, so no re-read is needed. Note the OSS
            # backend's mint is exists->put->get (no compare-and-swap), so a
            # conflicting proof landing inside that window can be overwritten
            # undetected on the FIRST read of a legacy version; the served
            # intake is still exactly the bytes digested into our proof, and
            # every later read takes the strict path — the same
            # trust-on-first-read bound stated above.
            minted = False
            try:
                backend.put_if_absent_or_verify(
                    pkey,
                    json.dumps(expected, separators=(",", ":")).encode("utf-8"),
                )
                minted = True
            except store.ImmutableConflict as exc:
                raise ValueError(
                    "raw DWG intake cache does not match its source binding"
                ) from exc
            except Exception:  # noqa: BLE001 — transport only; re-read decides
                pass
            if not minted:
                try:
                    raw_proof = backend.get(pkey)
                except KeyError:
                    healed_proof = None  # pure legacy: nothing won the key
                except Exception as exc:  # noqa: BLE001 — transport, retryable
                    raise ProofStateUnreadable(
                        "raw DWG intake cache proof state is unreadable"
                    ) from exc
                else:
                    try:
                        healed_proof = json.loads(raw_proof.decode("utf-8"))
                    except (UnicodeDecodeError, ValueError) as exc:
                        # A READABLE but unparseable proof is corruption, not
                        # transport: fail closed non-retryably as before.
                        raise ValueError(
                            "raw DWG intake cache has no source binding"
                        ) from exc
                if healed_proof is not None and (
                    not isinstance(healed_proof, dict) or any(
                        not hmac.compare_digest(
                            str(healed_proof.get(key)), str(value)
                        )
                        for key, value in expected.items()
                    )
                ):
                    raise ValueError(
                        "raw DWG intake cache does not match its source binding"
                    )
        else:
            # A PRESENT proof is authoritative: corrupt or mismatched fails
            # closed exactly as before (a swapped cache must never be served).
            # Transport failures fetching it are NOT corruption: a backend
            # ValueError (OSS credential/response parsing) or OSError here
            # proves nothing about the proof's content and must stay
            # retryable rather than becoming a permanent refusal.
            try:
                raw_present_proof = backend.get(pkey)
            except Exception as exc:  # noqa: BLE001 — transport, retryable
                raise ProofStateUnreadable(
                    "raw DWG intake cache proof state is unreadable") from exc
            try:
                proof = json.loads(raw_present_proof.decode("utf-8"))
            except (UnicodeDecodeError, ValueError) as exc:
                raise ValueError("raw DWG intake cache has no source binding") from exc
            if not isinstance(proof, dict) or any(
                not hmac.compare_digest(str(proof.get(key)), str(value))
                for key, value in expected.items()
            ):
                raise ValueError("raw DWG intake cache does not match its source binding")

    intake = json.loads(candidate.decode("utf-8"))
    if not isinstance(intake, dict):
        raise ValueError("intake payload is not an object")
    return v, intake


def _live_execution_source_bytes(stored_source: bytes) -> Tuple[bytes, bool]:
    """Return bytes safe to submit as HostDwg and whether they were bridged.

    Early live demo bootstraps stored the tracked rooftop intake JSON as v1.
    Bridge only that exact immutable artifact to its paired tracked DWG. Any
    other JSON object fails closed rather than being mislabeled as HostDwg.
    """
    try:
        decoded = json.loads(stored_source.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return stored_source, False
    if not isinstance(decoded, dict):
        return stored_source, False
    cached = CACHED_INTAKE_PATH.read_bytes()
    if not hmac.compare_digest(
        hashlib.sha256(stored_source).digest(),
        hashlib.sha256(cached).digest(),
    ):
        raise ValueError(
            "live write source is intake JSON without a canonical DWG binding")
    source = DEMO_DWG_PATH.read_bytes()
    if not source:
        raise ValueError("canonical demo DWG source is empty")
    return source, True


def _transform_number(value: Any, field: str, handle: str) -> float:
    """Return one finite transform number, rejecting JSON booleans as numbers."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"transform {handle!r} has non-numeric {field}")
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(f"transform {handle!r} has non-finite {field}")
    return number


def _rounded_coordinate(value: float) -> float:
    """Round transformed XY values and canonicalize both forms of zero."""
    rounded = round(value, 9)
    return 0.0 if rounded == 0 else rounded


def _validated_transforms(intake: Dict[str, Any], mutations: Dict[str, Any]):
    """Validate the complete panel-transform/v1 batch before anything is copied.

    The returned map is keyed by handle, so transform declaration order cannot
    affect the resulting intake.
    """
    if "transforms" not in mutations:
        return {}
    transforms = mutations["transforms"]
    if not isinstance(transforms, list):
        raise ValueError("mutations.transforms must be a list")
    if not transforms:
        raise ValueError("mutations.transforms must not be empty")

    polylines = (intake or {}).get("polylines") or []
    by_handle = {}
    for polyline in polylines:
        if not isinstance(polyline, dict):
            continue
        handle = polyline.get("handle")
        if isinstance(handle, str) and handle:
            if handle in by_handle:
                by_handle[handle] = None
            else:
                by_handle[handle] = polyline

    validated = {}
    for index, transform in enumerate(transforms):
        if not isinstance(transform, dict):
            raise ValueError(f"transform at index {index} must be an object")
        handle = transform.get("handle")
        if not isinstance(handle, str) or not handle:
            raise ValueError(f"transform at index {index} has an invalid handle")
        if handle in validated:
            raise ValueError(f"duplicate transform handle {handle!r}")
        polyline = by_handle.get(handle)
        if polyline is None:
            if handle in by_handle:
                raise ValueError(f"transform handle {handle!r} is ambiguous")
            raise ValueError(f"unknown transform handle {handle!r}")

        if "dx" not in transform or "dy" not in transform:
            raise ValueError(f"transform {handle!r} requires dx and dy")
        dx = _transform_number(transform["dx"], "dx", handle)
        dy = _transform_number(transform["dy"], "dy", handle)
        rotation = _transform_number(
            transform.get("rotation_deg", 0), "rotation_deg", handle)
        if abs(dx) > 10000 or abs(dy) > 10000:
            raise ValueError(f"transform {handle!r} translation exceeds 10000")
        if not -360 <= rotation <= 360:
            raise ValueError(f"transform {handle!r} rotation is outside [-360, 360]")

        points = polyline.get("pts")
        if not isinstance(points, list) or len(points) < 3:
            raise ValueError(f"transform {handle!r} requires at least 3 points")
        for point_index, point in enumerate(points):
            if not isinstance(point, list) or len(point) < 2:
                raise ValueError(
                    f"transform {handle!r} has malformed point {point_index}")
            _transform_number(point[0], f"pts[{point_index}].x", handle)
            _transform_number(point[1], f"pts[{point_index}].y", handle)
        validated[handle] = (dx, dy, rotation)
    return validated


def _block_member_child(intake, handle):
    for field, kind in (("polylines", "LWPOLYLINE"), ("circles", "CIRCLE"), ("arcs", "ARC")):
        for entity in intake.get(field, []):
            if entity.get("handle") != handle:
                continue
            metadata = intake.get("blockMembers", {}).get(handle, {})
            kind = metadata.get("kind", entity.get("kind", kind))
            if (kind == "LWPOLYLINE" and len(entity["pts"]) == 2 and not entity.get("closed")
                    and not metadata and "kind" not in entity):
                kind = "LINE"
            child = {"kind": kind, "layer": entity["layer"],
                     "properties": {**_PROPERTY_DEFAULTS, **copy.deepcopy((intake.get("properties") or {}).get(handle, {}))}}
            if kind == "LINE":
                child["pts"] = [[round(v, 3) for v in p] for p in entity["pts"]]
            elif kind == "LWPOLYLINE":
                # Lower the edited 3-D points even when intake carries its own nrm.
                lowered = (world_to_ocs if entity.get("closed") else world_to_ocs_any)(entity["pts"])
                child.update(pts=[[round(v, 3) for v in p] for p in lowered["points"]],
                             closed=bool(entity.get("closed")), nrm=lowered["normal"],
                             elev=round(lowered["elevation"], 3))
            else:
                child.update(c=[round(v, 3) for v in entity["c"]], r=round(entity["r"], 3),
                             nrm=[0.0, 0.0, 1.0])
                if kind == "ARC":
                    child.update(start_deg=round(entity["start_deg"], 6), end_deg=round(entity["end_deg"], 6))
            return child
    raise ValueError("block member is missing from the committed intake")


def _block_inline_child(record):
    child = {"kind": record["kind"], "layer": record["layer"],
             "properties": {**_PROPERTY_DEFAULTS,
                            **{k: record[k] for k in ("aci", "linetype", "lineweight") if k in record}}}
    if record["kind"] == "LINE":
        child["pts"] = copy.deepcopy(record["pts"])
    elif record["kind"] == "LWPOLYLINE":
        lowered = world_to_ocs_any(record["pts"])
        child.update(pts=lowered["points"], closed=record["closed"],
                     nrm=lowered["normal"], elev=lowered["elevation"])
    else:
        child.update(c=list(record["c"]), r=record["r"], nrm=[0.0, 0.0, 1.0])
        if record["kind"] == "ARC":
            child.update(start_deg=record["start_deg"], end_deg=record["end_deg"])
    return child


def _block_digest(block):
    """01c FNV-1a, length-delimited writer records for the bounded kinds.

    The base uses DxfTextWriter CRLF; written_block_children strips CRLF to
    LF. Identity/ownership are omitted, membership order remains significant.
    """
    from decimal import Decimal

    def pair(code, value, integer=False, newline="\n"):
        if integer:
            value = f"{int(value):6d}"
        elif isinstance(value, (int, float)):
            value = format(Decimal(str(float(value))), "f")
            if "." not in value:
                value += ".0"
        return f"{code:3d}{newline}{value}{newline}"

    def point(values, code=10, newline="\n"):
        return "".join(pair(code + 10 * i, v, newline=newline) for i, v in enumerate(values))

    records = [point(block["base"], newline="\r\n"),
               "false:BlockFlags { anonymous: false, has_attributes: false, is_xref: false, is_xref_overlay: false, is_external: false }:"]
    def nearest_aci(rgb):
        colours = [(0, 0, 0), (255, 0, 0), (255, 255, 0), (0, 255, 0),
                   (0, 255, 255), (0, 0, 255), (255, 0, 255), (255, 255, 255),
                   (128, 128, 128), (192, 192, 192)]
        for hue in range(24):
            sector, offset = divmod(hue, 4)
            ramp = ((4, offset, 0), (4 - offset, 4, 0), (0, 4, offset),
                    (0, 4 - offset, 4), (offset, 0, 4), (4, 0, 4 - offset))[sector]
            for intensity in (255, 165, 127, 76, 38):
                colours.append(tuple(v * intensity // 4 for v in ramp))
                colours.append(tuple((4 + v) * intensity // 8 for v in ramp))
        colours.extend((v, v, v) for v in (51, 91, 132, 173, 214, 255))
        return min(range(1, 256), key=lambda i: sum((a - b) ** 2 for a, b in zip(rgb, colours[i])))

    for child in block["children"]:
        kind = child["kind"]
        props = child["properties"]
        record = pair(0, kind) + pair(100, "AcDbEntity") + pair(8, child["layer"])
        if props.get("linetype", "ByLayer").casefold() != "bylayer":
            record += pair(6, props["linetype"])
        if props.get("aci", 256) != 256 or props.get("rgb") is not None:
            record += pair(62, nearest_aci(props["rgb"]) if props.get("rgb") is not None else props["aci"], True)
        if props.get("rgb") is not None:
            r, g, b = props["rgb"]
            record += pair(420, (r << 16) | (g << 8) | b, True)
        if props.get("lineweight", -1) != -1:
            record += pair(370, props["lineweight"], True)
        if kind == "LINE":
            record += pair(100, "AcDbLine") + point(child["pts"][0]) + point(child["pts"][1], 11)
        elif kind == "LWPOLYLINE":
            record += pair(100, "AcDbPolyline") + pair(90, len(child["pts"]), True)
            record += pair(70, int(child["closed"]), True) + pair(38, child["elev"])
            for p in child["pts"]:
                record += point(p) + pair(40, 0.0) + pair(41, 0.0) + pair(42, 0.0)
        else:
            record += pair(100, "AcDbCircle") + point(child["c"]) + pair(40, child["r"])
            if kind == "ARC":
                record += pair(100, "AcDbArc") + pair(50, child["start_deg"]) + pair(51, child["end_deg"])
        records.append(record)
    digest = 0xcbf29ce484222325
    for record in records:
        data = record.encode("utf-8")
        for byte in len(data).to_bytes(8, "little") + data:
            digest = ((digest ^ byte) * 0x100000001b3) & 0xffffffffffffffff
    return f"{digest:016x}"


def _block_semantics(block):
    def child_key(child):
        row = {k: copy.deepcopy(v) for k, v in child.items() if k not in ("handle", "digest", "properties")}
        # The frozen intake represents LINE and straight two-point open polylines alike.
        if (row.get("kind") == "LWPOLYLINE" and len(row.get("pts", [])) == 2
                and not row.get("closed") and row.get("nrm") == [0, 0, 1]):
            row["kind"] = "LINE"
            row["pts"] = [p[:2] + [row.get("elev", 0)] for p in row["pts"]]
            for key in ("closed", "nrm", "elev"):
                row.pop(key, None)
        row["properties"] = normalize_property_record(child.get("properties"))
        row["properties"]["linetype"] = _linetype_key(row["properties"]["linetype"])
        def quantum(value, key=""):
            if isinstance(value, dict):
                return {k: quantum(v, k) for k, v in value.items()}
            if isinstance(value, list):
                return [quantum(v, key) for v in value]
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                return round(float(value), 6 if key in ("nrm", "start_deg", "end_deg", "rot") else 3)
            return value
        return json.dumps(quantum(row), sort_keys=True, separators=(",", ":"))
    return {"base": [round(v, 3) for v in block["base"]], "count": block.get("count"),
            "complete": block.get("complete"), "baseUnknown": bool(block.get("baseUnknown")),
            "children": sorted(child_key(c) for c in block["children"])}


def apply_mutations(intake: Dict[str, Any], mutations: Dict[str, Any]) -> Dict[str, Any]:
    """Apply additive, remove, and panel-transform/v1 mutations to a copy.

    A transform rotates an existing polyline in XY about its source vertex
    centroid, then translates it. Z coordinates and all other data are retained.
    The entire transform batch is validated before mutation, so failures are
    atomic from the caller's perspective.
    """
    if "transforms" in mutations and mutations.get("transforms") == []:
        raise ValueError("mutations.transforms must not be empty")
    mutations = validate_mutations(
        intake, mutations, allow_transforms=True, allow_xdata=True,
        reject_noop=False)
    transforms = _validated_transforms(intake, mutations)
    new = copy.deepcopy(intake or {})
    consumed = {h for definition in mutations.get("block_defs", []) for h in definition["members"]}
    if consumed:
        members = {e["handle"]: e for field in ("polylines", "circles", "arcs")
                   for e in new.get(field, []) if e.get("handle") in consumed}
        for op in ("set_layer", "set_points", "set_circle", "set_arc"):
            for item in mutations.get(op, []):
                if item["handle"] not in consumed:
                    continue
                entity = members[item["handle"]]
                entity.update({k: copy.deepcopy(v) for k, v in item.items() if k != "handle"})
                if op == "set_points":
                    entity.pop("bulges", None)
                if op == "set_layer" and item["layer"] not in new.setdefault("layers", []):
                    new["layers"].append(item["layer"])
            if op in mutations:
                mutations[op] = [item for item in mutations[op] if item["handle"] not in consumed]
    for definition in mutations.get("block_defs", []):
        refs = (definition["order"] if definition.get("children")
                else [f"H:{h}" for h in definition["members"]])
        children = [(_block_member_child(new, ref[2:]) if ref.startswith("H:") else
                     _block_inline_child(definition["children"][int(ref[2:])])) for ref in refs]
        for child in definition.get("children", []):
            if child["layer"] not in new.setdefault("layers", []):
                new["layers"].append(child["layer"])
        block = {"base": list(definition["base"]), "children": children,
                 "count": len(children), "complete": True}
        block["digest"] = _block_digest(block)
        new.setdefault("blocks", {})[definition["name"]] = block
    if transforms:
        for polyline in new.get("polylines") or []:
            handle = polyline.get("handle")
            if handle not in transforms:
                continue
            dx, dy, rotation = transforms[handle]
            points = polyline["pts"]
            center_x = sum(float(point[0]) for point in points) / len(points)
            center_y = sum(float(point[1]) for point in points) / len(points)
            radians = math.radians(rotation)
            cosine, sine = math.cos(radians), math.sin(radians)
            transformed_points = []
            for point in points:
                relative_x = float(point[0]) - center_x
                relative_y = float(point[1]) - center_y
                transformed = list(point)
                transformed[0] = _rounded_coordinate(
                    center_x + relative_x * cosine - relative_y * sine + dx)
                transformed[1] = _rounded_coordinate(
                    center_y + relative_x * sine + relative_y * cosine + dy)
                transformed_points.append(transformed)
            polyline["pts"] = transformed_points

    removed = {str(h) for h in (mutations.get("removed") or [])}
    if removed:
        for h in (removed if mutations.get("block_defs") else []):
            new.get("properties", {}).pop(h, None)
            new.get("blockMembers", {}).pop(h, None)
        for field in ("polylines", "circles", "arcs", "dimensions", "mleaders"):
            if new.get(field):
                new[field] = [p for p in new[field] if str(p.get("handle")) not in removed]
    # W4g-3 (contract v2): replacements on existing entities, by handle. The
    # validator has already bound each op to an entity of the right kind.
    by_handle = {}
    for field in ("polylines", "circles", "arcs"):
        for entity in new.get(field) or []:
            if isinstance(entity, dict) and entity.get("handle"):
                by_handle[str(entity["handle"])] = entity
    layers = new.setdefault("layers", [])

    def note_layer(name):
        if name and name not in layers:
            layers.append(name)

    for item in mutations.get("set_layer") or []:
        by_handle[item["handle"]]["layer"] = item["layer"]
        note_layer(item["layer"])
    for item in mutations.get("set_points") or []:
        entity = by_handle[item["handle"]]
        same_count = len(entity["pts"]) == len(item["pts"])
        entity["pts"] = [list(point) for point in item["pts"]]
        entity["closed"] = bool(item["closed"])
        if not same_count:
            entity.pop("bulges", None)
            entity.pop("width", None)
    for item in mutations.get("set_circle") or []:
        entity = by_handle[item["handle"]]
        entity["c"] = list(item["c"])
        entity["r"] = item["r"]
    for item in mutations.get("set_arc") or []:
        entity = by_handle[item["handle"]]
        entity["c"] = list(item["c"])
        entity["r"] = item["r"]
        entity["start_deg"] = item["start_deg"]
        entity["end_deg"] = item["end_deg"]
    # W4g-7b-3s: the three common properties, keyed by handle like the EP
    # inspect record (da/intake_parse.py); an existing record is updated in
    # place (a fresh set_color drops any stale `rgb`, since the ACI now wins).
    properties = new.setdefault("properties", {})
    for item in mutations.get("set_color") or []:
        entry = properties.setdefault(item["handle"], {})
        entry["aci"] = item["aci"]
        entry["rgb"] = None
    for item in mutations.get("set_linetype") or []:
        properties.setdefault(item["handle"], {})["linetype"] = item["name"]
    for item in mutations.get("set_lineweight") or []:
        properties.setdefault(item["handle"], {})["lineweight"] = item["weight"]
    added = mutations.get("added") or []
    if mutations.get("added_groups") or mutations.get("block_defs"):
        used = {str(e.get("handle", "")).upper()
                for field in ("polylines", "circles", "arcs", "texts", "inserts", "dimensions", "mleaders")
                for e in new.get(field, [])}
        used.update(e["handle"].upper() for e in added
                    if re.fullmatch(r"[0-9A-Fa-f]+", e["handle"]))
        next_handle = max([255, *(int(h, 16) for h in used
                                  if re.fullmatch(r"[0-9A-Fa-f]+", h))]) + 1
        for entity in added:
            if not re.fullmatch(r"[0-9A-Fa-f]+", entity["handle"]):
                entity["handle"] = format(next_handle, "X")
                next_handle += 1
        new["created"] = [{"ordinal": i, "handle": e["handle"]}
                          for i, e in enumerate(added)]
    if added:
        polys = new.setdefault("polylines", [])
        for e in added:
            kind = e.get("kind", "LWPOLYLINE")
            if kind == "LWPOLYLINE":
                polys.append(e)
            elif kind == "LINE":
                # The intake's idiom: a LINE is a 2-point open polyline.
                polys.append({"handle": e["handle"], "layer": e["layer"], "closed": False,
                              "pts": [list(p) for p in e["pts"]], "xdata": None})
            elif kind == "CIRCLE":
                new.setdefault("circles", []).append({
                    "handle": e["handle"], "layer": e["layer"], "c": list(e["c"]),
                    "r": e["r"], "nrm": [0.0, 0.0, 1.0]})
            elif kind == "INSERT":
                new.setdefault("inserts", []).append({
                    "handle": e["handle"], "name": e["name"], "layer": e["layer"],
                    "x": round(e["pt"][0], 3), "y": round(e["pt"][1], 3),
                    "z": round(e["pt"][2], 3), "rot": round(math.radians(e["rot"]), 6),
                    "scale": [round(value, 4) for value in e["scale"]],
                    "nrm": [0.0, 0.0, 1.0]})
            elif kind == "MLEADER":
                catalogue = next((s for s in new.get("mlstyles", [])
                                  if s["name"].casefold() == e["style"].casefold()), None)
                style = catalogue if catalogue is not None else {
                    "textstyle": "Standard", "height": 0.18, "arrow": 0.18,
                    "dogleg": 0.36, "gap": 0.09, "segments": 1, "name": e["style"]}
                if catalogue is None:
                    # Mock approximation; inspection supplies the console's own values.
                    new.setdefault("mlstyles", []).append(style)
                landing = list(e["pts"][-1])
                new.setdefault("mleaders", []).append({
                    "handle": e["handle"], "layer": e["layer"], "style": style["name"],
                    **{key: style[key] for key in ("textstyle", "height", "arrow", "dogleg")},
                    "attachment": 1, "pts": [list(p) for p in e["pts"]],
                    "landing": landing, "dogleg_dir": [1, 0, 0],
                    # Mock approximation of the command's reported placement.
                    "textpt": [round(landing[0] + style["dogleg"] + style["gap"], 3),
                               round(landing[1] + style["height"] / 2, 3), 0],
                    "text": e["text"]})
            elif kind == "DIMENSION":
                new.setdefault("dimensions", []).append({
                    "type": e["dimtype"], "layer": e["layer"],
                    "p1": list(e["def1"]), "p2": list(e["def2"]),
                    "dimline": list(e["dimline"]),
                    "rotation_deg": e.get("rotation", 0.0), "style": e["style"],
                    "nrm": [0.0, 0.0, 1.0], "measurement": e["measurement"],
                    "handle": e["handle"]})
            else:
                new.setdefault("arcs", []).append({
                    "handle": e["handle"], "layer": e["layer"], "c": list(e["c"]),
                    "r": e["r"], "start_deg": e["start_deg"], "end_deg": e["end_deg"],
                    "nrm": [0.0, 0.0, 1.0]})
            note_layer(e.get("layer"))
            style = {}
            if "color" in e:
                style["aci"] = e["color"]
                style["rgb"] = None
            if "linetype" in e:
                style["linetype"] = e["linetype"]
            if "lineweight" in e:
                style["lineweight"] = e["lineweight"]
            if style:
                properties.setdefault(e["handle"], {}).update(style)
    if not properties:
        new.pop("properties", None)
    if "groups" in intake or mutations.get("added_groups") or mutations.get("removed_groups"):
        removed_names = {n.casefold() for n in mutations.get("removed_groups", [])}
        groups = []
        for group in new.get("groups", []):
            if group["name"].casefold() in removed_names:
                continue
            group["name"] = group["name"].upper()
            group["members"] = [h for h in group["members"]
                                if h.upper() not in {v.upper() for v in removed}]
            groups.append(group)
        for group in mutations.get("added_groups", []):
            groups.append({"name": group["name"].upper(), "flags": 0, "selectable": 1,
                           "members": [m if isinstance(m, str) else added[m["add"]]["handle"]
                                       for m in group["members"]]})
        new["groups"] = groups
    return new


def _put_bytes_version(backend, tenant_id: str, drawing_id: str, data: bytes,
                       parent_version: int, meta: Dict[str, Any], *,
                       holder: Optional[str] = None,
                       fence: Optional[int] = None,
                       require_parent_is_head: bool = False,
                       graph_bundle: Optional[Dict[str, Any]] = None,
                       mutation_plan_bytes: Optional[bytes] = None,
                       prepare_mutation_plan: Optional[Callable[[int], bool]] = None) -> int:
    """put_drawing takes a local path (immutability + sha are computed there), so
    stage `data` to a temp file and append the new version.

    `holder`/`fence` are the caller's single-writer identity, forwarded verbatim
    so the store can refuse a write published under another session's checkout
    (da/store.py put_drawing). `require_parent_is_head` forwards the store's
    compare-and-set for callers whose contract is parent = current head."""
    import store
    fd, tmp = tempfile.mkstemp(suffix=".blob")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(bytes(data))
        return store.put_drawing(backend, tenant_id, drawing_id, tmp,
                                 parent_version=parent_version, meta=meta,
                                 holder=holder, fence=fence,
                                 require_parent_is_head=require_parent_is_head,
                                 graph_bundle=graph_bundle,
                                 mutation_plan_bytes=mutation_plan_bytes,
                                 prepare_mutation_plan=prepare_mutation_plan)
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass


def apply_graph_version(backend, tenant_id: str, drawing_id: str, dwg: bytes,
                        interchange: Dict[str, Any], *, holder: str, fence: int) -> int:
    """Commit a W1-04 result on the existing drawing write and cutover rails.

    Interchange fields: graph, intake, mapping, project_id, apply_id,
    source_version, source_sha256, source_rev. The graph source_hash is the
    output DWG digest; source_sha256 identifies the input drawing version.
    Call only after the existing capability/job entitlement checks.
    """
    if type(dwg) is not bytes or not dwg or len(dwg) > 256 * 1024 * 1024:
        raise ValueError("invalid graph DWG payload")
    if type(interchange) is not dict:
        raise ValueError("invalid graph interchange result")
    with drawing_mutation_commit_guard() as allowed:
        if not allowed:
            raise ValueError("drawing mutations are disabled")
        return _put_bytes_version(
            backend, tenant_id, drawing_id, dwg,
            parent_version=interchange.get("source_version"),
            meta={"tool": "solar.graph.commit"}, holder=holder, fence=fence,
            require_parent_is_head=True, graph_bundle=interchange)


def commit_physical_version(backend, tenant_id, drawing_id, *, project_id, parent_version,
                            physical, holder, fence, apply_id) -> tuple[int, bool]:
    """Append a physical binding on the existing authorized drawing mutation rail."""
    import store
    from leaf_cloud_client import canonical_bytes

    if type(parent_version) is not int or parent_version < 1:
        raise ValueError("invalid parent version")
    if type(apply_id) is not str or re.fullmatch(r"[A-Za-z0-9_-]{1,96}", apply_id) is None:
        raise ValueError("invalid apply id")
    if type(project_id) is not str or not 1 <= len(project_id) <= 100:
        raise ValueError("invalid project identity")
    physical = store.check_physical_reference(physical)
    if (type(holder) is not str or not holder or holder == store.ANONYMOUS_HOLDER
            or type(fence) is not int or fence < 1):
        raise store.CheckoutDenied("physical commits require a holder and checkout fence")
    with drawing_mutation_commit_guard() as allowed:
        if not allowed:
            raise ValueError("drawing mutations are disabled")
        if not store.physical_versioned_enabled():
            raise ValueError("physical version binding is disabled")
        m = store.load_manifest(backend, tenant_id, drawing_id)

        def authorize(manifest):
            checkout = manifest.get("checkout")
            if (not store.checkout_active(checkout) or checkout.get("holder") != holder
                    or checkout.get("fence") != fence):
                raise store.CheckoutDenied("physical commits require a holder and checkout fence")

        authorize(m)
        parent_row = next((e for e in m["versions"] if int(e["v"]) == parent_version), None)
        if parent_row is None:
            raise ValueError("version not in manifest")
        bundle_parent = (parent_row.get("note") or "").startswith("solar-bundle:")
        workitem = ("solar:" if bundle_parent else "solar-physical:") + apply_id

        def replay(manifest):
            for row in manifest["versions"]:
                if row.get("workitem_id") != workitem:
                    continue
                if (row.get("tool") != "solar-physical" or row.get("parent") != parent_version
                        or (not bundle_parent and row.get("note") != store.physical_ref_note(physical))):
                    raise ValueError("apply id was reused with different content")
                try:
                    recorded = store.read_version_physical(
                        backend, tenant_id, drawing_id, int(row["v"]), project_id=project_id)[1]
                except ValueError:
                    raise ValueError("apply id was reused with different content") from None
                if recorded != physical:
                    raise ValueError("apply id was reused with different content")
                return int(row["v"]), False
            return None

        found = replay(m)
        if found is not None:
            return found
        import solar_physical_head as ph
        view, _ = ph.load_physical_entry(backend, tenant_id, drawing_id, physical["head_index"],
                                         project_id=project_id)
        if (view["state"]["artifact_id"] != physical["state_artifact_id"]
                or view["state"]["content_sha256"] != physical["state_content_sha256"]):
            raise store.PhysicalReferenceInvalid("invalid physical reference")
        data = backend.get(store.drawing_version_key(tenant_id, drawing_id, parent_version))
        if len(data) != parent_row["bytes"] or hashlib.sha256(data).hexdigest() != parent_row["sha256"]:
            raise store.PhysicalReferenceInvalid("invalid physical reference")
        graph_bundle = None
        if bundle_parent:
            parent = store.read_graph_bundle(backend, tenant_id, drawing_id, parent_version)
            parent_project = parent["receipt"]["project_id"]
            graph_bundle = {name: parent[name] for name in ("graph", "intake", "mapping")}
            graph_bundle.update(project_id=project_id, apply_id=apply_id,
                                source_version=parent_version, source_sha256=parent_row["sha256"],
                                source_rev=parent["graph"]["rev"], physical=physical,
                                physical_only=True)
            meta = {"tool": "solar-physical"}
        else:
            try:
                parent = json.loads(data)
            except (ValueError, UnicodeError, RecursionError):
                raise ValueError("physical commit requires a graph version") from None
            if type(parent) is not dict or type(parent.get("solar_design_graph")) is not dict:
                raise ValueError("physical commit requires a graph version")
            project = parent["solar_design_graph"].get("project")
            parent_project = project.get("id") if type(project) is dict else None
            data = canonical_bytes(dict(parent, solar_physical=physical))
            meta = {"tool": "solar-physical", "workitem_id": workitem,
                    "note": store.physical_ref_note(physical)}
        if parent_project != project_id:
            raise store.PhysicalReferenceScopeMismatch("physical reference project mismatch")
        if store.read_version_physical(backend, tenant_id, drawing_id, parent_version,
                                       project_id=project_id)[1] == physical:
            return parent_version, False
        latest_before = int(m["latest"])
        try:
            v = _put_bytes_version(backend, tenant_id, drawing_id, data,
                                   parent_version=parent_version, meta=meta, holder=holder,
                                   fence=fence, require_parent_is_head=True, graph_bundle=graph_bundle)
        except ValueError as exc:
            if str(exc).startswith(("stale parent ", "stale drawing head:")):
                fresh = store.load_manifest(backend, tenant_id, drawing_id)
                authorize(fresh)
                found = replay(fresh)
                if found is not None:
                    return found
            raise
        return v, v > latest_before


# --------------------------------------------------------------------------- #
# demo bootstrap
# --------------------------------------------------------------------------- #
def ensure_demo_drawing(backend, tenant_id: str, drawing_id: str) -> None:
    """Bootstrap missing curated demo aliases, preserving their literal IDs.

    Existing tenant drawings remain readable regardless of alias membership.
    Missing guest drawings and pending uploads retain their fail-closed guards;
    other missing IDs raise KeyError before mutation or source-byte work.
    Allowed aliases use the existing ingest path: cached intake offline, or
    bundled DWG with source-bound intake when APS_LIVE=1.

    `drawing_id` must satisfy the ONE shared slug-safe id rule
    (tenant_id_validator.validate_tenant_id — lowercase alnum/`_`/`-`, must start
    alphanumeric, 1..63 chars) so a path-y id (contains `/`, `.`, `..`, uppercase,
    unicode, or is empty) is REJECTED with ValueError up front, before any
    store/filesystem access — defense in depth: this is the auto-provisioning
    gate, not just store.sanitize_id's (later, key-construction-time) rejection
    of the same characters. This never rejects a REAL, already-provisioned
    drawing: every id that can exist in the store was itself sanitize_id-checked
    against this identical pattern at ingest time (store.ingest_drawing /
    put_drawing), so any id reachable via `backend.exists(...)` below already
    passes here too.
    """
    import store
    from drawing_identity import CURATED_DEMO
    validate_tenant_id(drawing_id, kind="drawing id")  # reject path-y / malformed ids, up front
    upload_marker_exists = False
    if store.authority_mode() == "postgres":
        try:
            store.load_manifest(backend, tenant_id, drawing_id)
            return
        except KeyError:
            pass
        # PostgreSQL upload authority lives in drawing_upload_attempts, not in
        # the compatibility filesystem marker. Check the authoritative row
        # before demo bootstrap so an intake read cannot race extraction and
        # publish the bundled rooftop as the uploaded drawing's version 1.
        import guest_uploads
        if guest_uploads.upload_store_mode() == "postgres":
            upload_marker_exists = (
                guest_uploads.read_marker(backend, tenant_id, drawing_id)
                is not None
            )
    elif backend.exists(store.manifest_key(tenant_id, drawing_id)):
        return
    # FAIL-CLOSED GUARDS (guest-upload lane, CONTRACT-ADDENDUM §19): the
    # auto-bootstrap below serves the CACHED DEMO ROOF's geometry. For an
    # uploaded drawing that is fabricated data — worse than an error — so two
    # classes of id must never reach it:
    #   (a) ANY drawing under a guest tenant: guests own nothing except what
    #       extraction actually produced. Unknown -> KeyError (routes 404).
    #   (b) ANY drawing with an upload marker but no manifest: its extraction
    #       is pending or failed. ValueError names the state (routes 404 with
    #       the message; the honest status lives at .../upload-status).
    if str(tenant_id).startswith(GUEST_TENANT_PREFIX):
        raise KeyError(f"unknown drawing {drawing_id!r} for guest tenant "
                       f"(guest drawings exist only via upload + extraction)")
    if (
        upload_marker_exists
        or backend.exists(upload_marker_key(tenant_id, drawing_id))
    ):
        raise ValueError(
            f"drawing {drawing_id!r} was uploaded but extraction has not "
            f"produced geometry (see /api/drawings/{drawing_id}/upload-status); "
            f"refusing the demo-intake bootstrap")
    if drawing_id not in CURATED_DEMO.aliases:
        raise KeyError(f"unknown drawing {drawing_id!r}")
    with drawing_mutation_refusal_guard() as refusal:
        if refusal is not None:
            log_mutation_refused(LOGGER, refusal,
                                 surface="write_loop.ensure_demo_drawing")
            raise ValueError(mutation_refusal_message(refusal))
        if backend.exists(store.manifest_key(tenant_id, drawing_id)):
            return
        live = os.environ.get("APS_LIVE", "0").strip() == "1"
        source_path = DEMO_DWG_PATH if live else CACHED_INTAKE_PATH
        data = source_path.read_bytes()
        fd, tmp = tempfile.mkstemp(suffix=".dwg" if live else ".intake.json")
        ingested = False
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
            store.ingest_drawing(backend, tenant_id, tmp, drawing_id=drawing_id)
            ingested = True
        except ValueError:
            pass  # race: another request bootstrapped it first
        finally:
            try:
                os.remove(tmp)
            except OSError:
                pass
        if ingested and live:
            intake = json.loads(CACHED_INTAKE_PATH.read_text(encoding="utf-8"))
            publish_intake_cache(
                backend, tenant_id, drawing_id, 1, data, intake)


# --------------------------------------------------------------------------- #
# router-facing views (GET intake / POST undo / POST redo)
# --------------------------------------------------------------------------- #
def intake_view(tenant_id: str, drawing_id: str, version="head", *, backend=None) -> Dict[str, Any]:
    import store
    backend = backend or default_backend()
    ensure_demo_drawing(backend, tenant_id, drawing_id)
    v, intake = read_intake(backend, tenant_id, drawing_id, version)
    m = store.load_manifest(backend, tenant_id, drawing_id)
    return {"intake": intake, "version": v, "head": int(m["head"]), "latest": int(m["latest"])}


def undo_view(tenant_id: str, drawing_id: str, *, backend=None,
              holder: Optional[str] = None,
              fence: Optional[int] = None) -> Dict[str, Any]:
    """Step head back, then re-read the intake at the new head.

    ``holder``/``fence`` are the caller's single-writer identity, forwarded
    verbatim to ``store.undo`` — which applies the SAME check as a version
    publish, under the same row lock. Both default to None (no check), the shape
    every non-product caller uses.
    """
    import store
    backend = backend or default_backend()
    ensure_demo_drawing(backend, tenant_id, drawing_id)
    with drawing_mutation_refusal_guard() as refusal:
        if refusal is not None:
            log_mutation_refused(LOGGER, refusal, surface="write_loop.undo")
            raise ValueError(mutation_refusal_message(refusal))
        new_head = store.undo(backend, tenant_id, drawing_id,
                              holder=holder, fence=fence)
    v, intake = read_intake(backend, tenant_id, drawing_id, "head")
    m = store.load_manifest(backend, tenant_id, drawing_id)
    return {"version": new_head, "head": int(m["head"]), "latest": int(m["latest"]), "intake": intake}


def redo_view(tenant_id: str, drawing_id: str, *, backend=None,
              holder: Optional[str] = None,
              fence: Optional[int] = None) -> Dict[str, Any]:
    """Step head forward. Same single-writer forwarding as ``undo_view``."""
    import store
    backend = backend or default_backend()
    ensure_demo_drawing(backend, tenant_id, drawing_id)
    with drawing_mutation_refusal_guard() as refusal:
        if refusal is not None:
            log_mutation_refused(LOGGER, refusal, surface="write_loop.redo")
            raise ValueError(mutation_refusal_message(refusal))
        new_head = store.redo(backend, tenant_id, drawing_id,
                              holder=holder, fence=fence)
    v, intake = read_intake(backend, tenant_id, drawing_id, "head")
    m = store.load_manifest(backend, tenant_id, drawing_id)
    return {"version": new_head, "head": int(m["head"]), "latest": int(m["latest"]), "intake": intake}


# --------------------------------------------------------------------------- #
# the WRITE BRANCH of the execution chain (called by server/broker.py)
# --------------------------------------------------------------------------- #
def _status_for(env: Dict[str, Any]) -> int:
    if env.get("ok"):
        return 200
    code = (env.get("error") or {}).get("error_code", ErrorCode.INTERNAL)
    return DEFAULT_HTTP_STATUS.get(code, 500)


def _named_or_anonymous(store, holder: Optional[str]) -> str:
    """Normalize a MISSING single-writer identity to the reserved anonymous id.

    This is the one chokepoint every product write passes through, so doing it
    here covers every way an identity can go missing rather than one caller at a
    time: a pre-rollout job row recovered after a restart (its execution context
    has no such key), an in-process retry or local fallback, an older app that
    sends no `holder`, and an older broker that drops the field. Each of those
    would otherwise arrive as None and skip the check entirely — publishing under
    whatever lock happened to be open, which is the bug this module closes.

    `None` keeps its meaning for direct `store.put_drawing` callers that are NOT
    product writes (ingest, the offline harness, the store's own tests); they do
    not come through here.

    Anonymous is refused against any ACTIVE lock and publishes normally on an
    unlocked drawing — the honest reading of a write whose submitter never named
    itself."""
    return holder if holder else store.ANONYMOUS_HOLDER


def _checkout_denied(exc: Exception, name: Any, tool_version: Any) -> Tuple[Dict[str, Any], int]:
    """A write refused because the caller does not hold the single-writer lock.

    FORBIDDEN/403 deliberately, matching DELETE .../checkout — the caller is
    authenticated and entitled, it just does not own this drawing right now. It
    is NOT retryable: retrying changes nothing until the lock is taken or the
    lease lapses, so a client that treats retryable errors as transient must not
    spin on it."""
    return (err_envelope(ErrorCode.FORBIDDEN, str(exc), retryable=False,
                         tool=name, version=tool_version),
            DEFAULT_HTTP_STATUS[ErrorCode.FORBIDDEN])


_AUTHORED_PULL_PLAN_HEADERS = frozenset({
    b"LEAF_MUTATION_PLAN|1", b"LEAF_MUTATION_PLAN|2", b"LEAF_MUTATION_PLAN|3"})


def _is_authored_local_tool(tool: Dict[str, Any], tenant_id: str) -> bool:
    """True only for an untrusted tool that declares a local Python body resolving
    outside the server builtins directory (a tenant-authored tool). The trusted
    builtin registry covers read builtins only, so write builtins are excluded by
    their resolved path. Fails closed (False) on any classification error."""
    try:
        import tool_loader
        if not tool_loader._declares_local_python(tool):
            return False
        local = tool_loader.resolve_local_file(tool, tenant_id)
        if local is None:
            return False
        builtin_root = os.path.normpath(os.path.realpath(tool_loader.BUILTIN_DIR))
        local_real = os.path.normpath(os.path.realpath(local))
        if local_real == builtin_root or local_real.startswith(builtin_root + os.sep):
            return False
        return not tool_loader.is_trusted_builtin_tool(tool, tenant_id)
    except Exception:  # noqa: BLE001 - unclassifiable tools keep today's write
        return False


def _authored_mutations_missing(result: Any, name: Any,
                                tool_version: Any) -> Tuple[Dict[str, Any], int]:
    """Refusal for a tenant-authored drawing.write result without a
    result["mutations"] object. Nothing is applied or published. The message
    names only the result's top-level keys (tool-chosen identifiers), never values."""
    keys = sorted(str(k) for k in result)[:12] if isinstance(result, dict) else []
    LOGGER.warning("authored_write_refused reason=mutations_missing result_keys=%r", keys)
    env = err_envelope(
        ErrorCode.BAD_PARAMS,
        'drawing.write tool returned no result["mutations"] object (result keys: '
        + (", ".join(keys) or "none") + '). Return the edit in result["mutations"], '
        'for example {"mutations": {"set_layer": [{"handle": "<handle>", '
        '"layer": "<layer>"}]}}. Nothing was published.',
        retryable=False, tool=name, version=tool_version)
    env["error"]["reason_code"] = "WRITE_RESULT_MUTATIONS_MISSING"
    return env, 422


def _authored_pull_bundle(backend, tenant_id: str, drawing_id: str, head_v: int,
                          cur_intake: Dict[str, Any],
                          mutations: Any) -> Optional[Tuple[bytes, bytes]]:
    """(plan_bytes, sidecar_dxf) that let the AutoCAD Pull replay a mock-written
    authored run, or None. Pure computation, no writes. Fails closed: any doubt
    returns None and the caller persists exactly as it did before this bundle
    existed. The sidecar is the source-faithful splice of the head's own DXF
    (re-parse fidelity checked); a synthesized DXF is never used.

    Every skip logs one WARNING `authored_pull_bundle_skipped reason=<code>` plus
    codes and exception class names; only the mutation validator's own message is
    added (bounded), because its rule text is the diagnosis (G14)."""
    def skip(reason: str, extra: str = "") -> None:
        LOGGER.warning("authored_pull_bundle_skipped reason=%s%s", reason, extra)
        return None

    try:
        import store
        current_head, _ = store.resolve_version(backend, tenant_id, drawing_id, "head")
        if int(current_head) != int(head_v):
            return skip("base_not_head")
    except Exception:  # noqa: BLE001
        return skip("head_unreadable")
    try:
        base_digest = version_content_sha256(backend, tenant_id, drawing_id, head_v)
    except Exception:  # noqa: BLE001
        return skip("base_digest_unreadable")
    if base_digest is None:
        return skip("no_base_digest")
    try:
        v, base_dxf, src = read_dxf(backend, tenant_id, drawing_id, head_v)
    except Exception:  # noqa: BLE001
        return skip("base_dxf_unavailable")
    if src == "intake-synth":
        return skip("base_dxf_synthesized")
    if v != head_v:
        return skip("base_version_mismatch")
    try:
        canonical = validate_mutations(cur_intake, mutations, allow_transforms=True,
                                       allow_xdata=False)
    except Exception as exc:  # noqa: BLE001
        # The validator's message names the broken rule (e.g. "mutations must
        # contain at least one operation"), which a bare class name hid in G14.
        # It carries at most a handle or layer name, never a tenant identifier;
        # %r keeps it on one line and the slice bounds it.
        return skip("mutations_not_plannable",
                    f" error={type(exc).__name__} detail={str(exc)[:200]!r}")
    try:
        plan_bytes = emit_plan(canonical, base_sha256=base_digest, base_intake=cur_intake)
    except Exception as exc:  # noqa: BLE001
        return skip("plan_not_emittable", f" error={type(exc).__name__}")
    if (not isinstance(plan_bytes, bytes)
            or plan_bytes.split(b"\n", 1)[0].rstrip(b"\r") not in _AUTHORED_PULL_PLAN_HEADERS):
        return skip("plan_grammar_unsupported")
    try:
        import project_drawing_write  # lazy: project_drawing_write imports write_loop
    except Exception as exc:  # noqa: BLE001
        return skip("splice_unavailable", f" error={type(exc).__name__}")
    try:
        sidecar = project_drawing_write.splice_authored(base_dxf, cur_intake, canonical)
    except project_drawing_write.ProducerRefused as exc:
        return skip("splice_refused",
                    f" code={exc.code} detail={getattr(exc, 'reason', None) or 'none'}")
    except Exception as exc:  # noqa: BLE001 - any other splice failure
        return skip("splice_refused", f" error={type(exc).__name__}")
    if not isinstance(sidecar, bytes) or len(sidecar) > MAX_DXF_BYTES:
        return skip("sidecar_too_large")
    return plan_bytes, sidecar


def run_write_mock(tool: Dict[str, Any], params: Dict[str, Any], tenant_id: str, *,
                   backend, t0: float, run_tool_dynamic_fn,
                   degraded: bool = False, version="head",
                   holder: Optional[str] = None,
                   fence: Optional[int] = None,
                   entity_scope=None, integration_context=None) -> Tuple[Dict[str, Any], int]:
    """APS_LIVE=0 write: run the tool file for its mutations, apply them to the
    BASE version's intake (``version``; default "head", unchanged), persist a new
    version whose parent is that base, stamp result.new_version.

    ``holder``/``fence`` are the caller's single-writer identity; the persist below
    is refused (403) when another session holds the checkout."""
    import store
    holder = _named_or_anonymous(store, holder)
    name = tool.get("name")
    tool_version = tool.get("version", "1.0.0")
    drawing_id = _drawing_id(params)
    try:
        ensure_demo_drawing(backend, tenant_id, drawing_id)
        head_v, cur_intake = read_intake(backend, tenant_id, drawing_id, version)
        if entity_scope is not None:
            _, source_key = store.resolve_version(backend, tenant_id, drawing_id, head_v)
            stored_source = backend.get(source_key)
            current_head, _ = store.resolve_version(backend, tenant_id, drawing_id, "head")
            containment.check_parent(
                entity_scope, drawing_id=drawing_id, version=head_v,
                head_version=current_head, stored_source=stored_source)
            containment.require_payload_intake(stored_source, cur_intake)
            parent_intake = json.loads(stored_source.decode("utf-8"))
    except containment.ContainmentRefusal as exc:
        if entity_scope is None:
            raise
        return containment.refusal_envelope(exc, tool=name, version=tool_version)
    except ProofStateUnreadable as exc:
        # The base version exists; its proof state is unreachable right now.
        # Retryable — nothing has been written yet at this point.
        return (err_envelope(ErrorCode.INTERNAL, str(exc),
                             retryable=True, tool=name, version=tool_version),
                503)
    except (KeyError, ValueError) as exc:
        return (err_envelope(ErrorCode.BAD_PARAMS, f"drawing/version unavailable: {exc}",
                             retryable=False, tool=name, version=tool_version),
                DEFAULT_HTTP_STATUS[ErrorCode.BAD_PARAMS])

    env = run_tool_dynamic_fn(tool, cur_intake, dict(params or {}),
                              aps_live=False, da=None, t0=t0,
                              tenant_id=tenant_id,
                              **({"integration_context": integration_context}
                                 if integration_context is not None else {}))
    from integration_runtime import Pause
    if isinstance(env, Pause):
        return env, 202
    if not env.get("ok"):
        return env, _status_for(env)

    result = env.get("result") or {}
    authored = _is_authored_local_tool(tool, tenant_id)
    if authored and not isinstance(result.get("mutations"), dict):
        # G14: a tenant-authored body declares its edit ONLY in result["mutations"]
        # (the project write path refuses otherwise). One that returns the edit
        # under another key (string-run-layer-move2 returned "edits") used to
        # publish a byte-identical vN+1 with nothing applied and no Pull plan.
        # Refused before the dry_run return, so the design-time test run fails too.
        return _authored_mutations_missing(result, name, tool_version)
    mutations = result.get("mutations") or {}
    if entity_scope is not None:
        try:
            canonical = validate_mutations(
                parent_intake, mutations, allow_transforms=True, allow_xdata=True,
                reject_noop=False)
        except containment.ContainmentRefusal as exc:
            return containment.refusal_envelope(exc, tool=name, version=tool_version)
        except Exception:  # Preserve the existing apply_mutations error path.
            pass
        else:
            try:
                containment.check_plan(entity_scope, canonical)
            except containment.ContainmentRefusal as exc:
                return containment.refusal_envelope(exc, tool=name, version=tool_version)
    if params.get("dry_run") is True:
        # Design-time validation and user previews must never advance drawing
        # history. Return the deterministic proposal exactly as the tool
        # computed it, but stop before applying mutations or publishing vN+1.
        result["dry_run"] = True
        env["result"] = result
        if degraded:
            env["degraded_mode"] = True
        return env, 200
    # FIX1b: a tenant-authored run on the legacy store also stores the replay plan
    # and its faithful DXF sidecar so the AutoCAD Pull can apply it. None (any
    # doubt) keeps the write exactly as before: no plan, no sidecar.
    pull_bundle = None
    if entity_scope is None and authored:
        pull_bundle = _authored_pull_bundle(
            backend, tenant_id, drawing_id, head_v, cur_intake, mutations)
        if pull_bundle is not None:
            LOGGER.info("authored_pull_bundle_attached")
    try:
        if entity_scope is not None:
            new_intake = apply_mutations(parent_intake, mutations)
            parent_intake_snapshot = json.loads(stored_source.decode("utf-8"))
            containment.check_output_exact(
                entity_scope, parent_intake_snapshot, new_intake)
        else:
            new_intake = apply_mutations(cur_intake, mutations)
        with drawing_mutation_refusal_guard() as refusal:
            if refusal is not None:
                log_mutation_refused(LOGGER, refusal,
                                     surface="write_loop.mock_write_commit")
                return (mutation_refusal_envelope(
                    refusal, error_code=ErrorCode.APS_UNAVAILABLE,
                    tool=name, version=tool_version,
                ), 503)
            payload = json.dumps(new_intake, separators=(",", ":")).encode("utf-8")
            plan_kwargs: Dict[str, Any] = {}
            meta = {"tool": name, "note": "mock write (intake payload)"}
            if pull_bundle is not None:
                plan_bytes, sidecar = pull_bundle

                def prepare_authored_plan(version: int) -> bool:
                    # Sidecar first, bound to the exact payload; False drops the
                    # plan and the write itself still commits (store contract).
                    try:
                        publish_edited_source(backend, tenant_id, drawing_id, version,
                                              sidecar, payload)
                    except Exception as exc:  # noqa: BLE001
                        # The only place the plan is dropped after the bundle was
                        # built; it must not be silent (G12 audit).
                        LOGGER.warning(
                            "authored_pull_bundle_skipped reason=sidecar_publish_failed "
                            "version=%s error=%s", version, type(exc).__name__)
                        return False
                    return True

                meta["plan_sha256"] = plan_sha256(plan_bytes)
                plan_kwargs = {"mutation_plan_bytes": plan_bytes,
                               "prepare_mutation_plan": prepare_authored_plan}
            new_v = _put_bytes_version(
                backend, tenant_id, drawing_id,
                payload,
                parent_version=head_v,
                meta=meta,
                holder=holder, fence=fence,
                **({"require_parent_is_head": True} if entity_scope is not None else {}),
                **plan_kwargs)
    except store.CheckoutDenied as exc:
        # Caught BEFORE the blanket handler below: publishing under another
        # session's lock is an authorization answer (403), not a persist fault
        # (500). The tool already ran, but nothing was written.
        return _checkout_denied(exc, name, tool_version)
    except Exception as exc:  # noqa: BLE001
        if entity_scope is not None and isinstance(exc, containment.ContainmentRefusal):
            return containment.refusal_envelope(exc, tool=name, version=tool_version)
        if (entity_scope is not None and isinstance(exc, ValueError)
                and str(exc).startswith(("stale parent ", "stale drawing head:"))):
            return containment.refusal_envelope(containment.ContainmentRefusal(
                containment.REASON_PARENT,
                "This change was prepared for a different version of the drawing. Nothing was published."),
                tool=name, version=tool_version)
        # INTERNAL guidance tells the user to quote the displayed error id, so
        # the fallback must show one and log the same id (envelopes.py pattern).
        error_id = secrets.token_hex(8)
        LOGGER.exception("write persist failed [error_id=%s] tool=%s: %s", error_id, name, exc)
        return (err_envelope(ErrorCode.INTERNAL,
                             f"write persist failed: {type(exc).__name__}: {exc} (error_id: {error_id})",
                             retryable=False, tool=name, version=tool_version),
                DEFAULT_HTTP_STATUS[ErrorCode.INTERNAL])

    result["new_version"] = {"drawing_id": drawing_id, "version": new_v, "parent": head_v}
    env["result"] = result
    if degraded:
        env["degraded_mode"] = True
    return env, 200


def _accepts_on_submitted(fn: Any) -> bool:
    """Whether `fn` can take an `on_submitted` kwarg.

    Mirrors the broker-side guard. `da` is a test double in most suites, so the
    kwarg is offered only to implementations that declare it (explicitly or via
    **kwargs); an older/stubbed submit_workitem keeps its exact call signature.
    """
    import inspect
    try:
        sig_params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    if "on_submitted" in sig_params:
        return True
    return any(p.kind is inspect.Parameter.VAR_KEYWORD for p in sig_params.values())


def _protected_live_posture() -> bool:
    return (
        os.environ.get("LEAF_RUNTIME_ENV", "").strip().lower() == "production"
        and os.environ.get("LEAF_AUTHORED_EXECUTION", "").strip().lower()
        in {"1", "true", "yes", "on"}
    )


def _valid_microvm_provenance(value: Any) -> bool:
    return (
        isinstance(value, dict)
        and value.get("contract") == "leaf.tool-execution.v1"
        and value.get("provider") == "e2b"
        and value.get("isolation") == "microvm"
        and value.get("passed") is True
        and isinstance(value.get("source_sha256"), str)
        and re.fullmatch(r"[0-9a-f]{64}", value["source_sha256"]) is not None
    )


def _server_held_source_ref(server_digest: Any, provenance: Any,
                            *, tool: Any) -> Optional[str]:
    """The digest a version row may carry as ``source_ref``, or None.

    SERVER-HELD OR ABSENT, on every tier. ``server_digest`` is what THIS process
    measured over the published tool body it resolved for the tool id BEFORE the
    planner ran (``tool_loader.published_tool_source_sha256``). Nothing the sandbox
    returned is ever the value: on the in-process and ``subprocess`` tiers the
    envelope's ``execution_provenance`` is whatever the tool body chose to say, and
    a shape check of a claim the attacker controls is not a fence. Where the loader
    produced a verified microvm receipt it is CROSS-CHECKED here, and a disagreement
    withholds the stamp with a warning rather than trusting either side. An
    unstamped version reads as null, "provenance not established", never as a
    forged authorship claim. Fails closed on a malformed server digest too.
    """
    if not (isinstance(server_digest, str)
            and re.fullmatch(r"[0-9a-f]{64}", server_digest) is not None):
        server_digest = None
    receipt = provenance if _valid_microvm_provenance(provenance) else None
    if server_digest is None:
        if receipt is not None:
            LOGGER.warning(
                "source_ref_withheld tool=%s reason=no_server_held_source receipt=%s",
                tool, receipt["source_sha256"])
        return None
    if receipt is not None and receipt["source_sha256"] != server_digest:
        LOGGER.warning(
            "source_ref_withheld tool=%s reason=receipt_mismatch server=%s receipt=%s",
            tool, server_digest, receipt["source_sha256"])
        return None
    return server_digest


def _scratch_upload_bytes(da: Any, key: str, data: bytes, suffix: str) -> None:
    fd, path = tempfile.mkstemp(suffix=suffix)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
        if hasattr(da, "upload_scratch_object"):
            da.upload_scratch_object(path, key)
        else:
            da.upload_object(path, key)
    finally:
        try:
            os.remove(path)
        except OSError:
            pass


def _scratch_download_url(da: Any, key: str) -> str:
    if hasattr(da, "scratch_signed_download_url"):
        return da.scratch_signed_download_url(key)
    return da.signed_download_url(key)


def _scratch_upload_url(da: Any, key: str):
    if hasattr(da, "scratch_signed_upload_url"):
        return da.scratch_signed_upload_url(key)
    return da.signed_upload_url(key)


def _scratch_download_bytes(da: Any, key: str, upload_key: str) -> bytes:
    if hasattr(da, "finalize_scratch_upload"):
        da.finalize_scratch_upload(key, upload_key)
        return da.download_scratch_object(key)
    da.finalize_upload(key, upload_key)
    return da.download_object(key)


def _point_close(left: Any, right: Any, tolerance: float = 1e-5) -> bool:
    if not isinstance(left, list) or not isinstance(right, list):
        return False
    if len(left) < 2 or len(right) < 2:
        return False
    width = max(len(left), len(right), 3)
    lvals = list(left) + [0.0] * (width - len(left))
    rvals = list(right) + [0.0] * (width - len(right))
    try:
        return all(
            math.isclose(float(lvals[index]), float(rvals[index]),
                         rel_tol=0.0, abs_tol=tolerance)
            for index in range(width)
        )
    except (TypeError, ValueError):
        return False


def _extractor_round(value: float, places: int) -> float:
    # Measured on AutoCAD 2026 W.164.0.0: RTOS mode 2 rounds decimal ties
    # away from zero (10.0625 -> 10.063, -10.0625 -> -10.063).
    quantum = Decimal(1).scaleb(-places)
    return float(Decimal(str(value)).quantize(quantum, rounding=ROUND_HALF_UP))


def _plan_number(value: float) -> float:
    value = 0.0 if abs(value) < 5e-13 else value
    return float(format(value, ".12g"))


def _expected_extracted_points(points: list[list[float]]) -> list[list[float]]:
    """Model the fixed extractor's lossy OCS text round trip for one write."""
    # This pure parser module is copied into both app and broker images. Reuse
    # its arbitrary-axis transform so verification cannot drift from extraction.
    from intake_parse import o2w

    # W4g-3: a LINE-shaped polyline (two points, collinear by construction)
    # takes the +z plane at its elevation, which is exactly what the LN
    # inspection record reports (world coordinates at three decimals).
    lowered = world_to_ocs_any(points)
    normal = tuple(
        _extractor_round(_plan_number(value), 6)
        for value in lowered["normal"])
    elevation = _extractor_round(
        _plan_number(lowered["elevation"]), 3)
    extracted = []
    for point in lowered["points"]:
        x = _extractor_round(_plan_number(point[0]), 3)
        y = _extractor_round(_plan_number(point[1]), 3)
        world = o2w((x, y, elevation), normal)
        extracted.append([round(value, 3) for value in world])
    return extracted


def quantize_intake_like_extractor(intake: dict) -> dict:
    """Deep-copy geometry at the extractor's 3-decimal quantum.

    Quantize polyline points and circle/arc centres and radii. Leave angles,
    layers, handles, texts and non-numeric values untouched.
    """
    quantized = copy.deepcopy(intake)

    def number(value):
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return _extractor_round(_plan_number(value), 3)
        return value

    for entity in quantized.get("polylines") or []:
        if isinstance(entity, dict) and isinstance(entity.get("pts"), list):
            entity["pts"] = [
                [number(value) for value in point]
                if isinstance(point, (list, tuple)) else point
                for point in entity["pts"]
            ]
    for field in ("circles", "arcs"):
        for entity in quantized.get(field) or []:
            if not isinstance(entity, dict):
                continue
            if isinstance(entity.get("c"), (list, tuple)):
                entity["c"] = [number(value) for value in entity["c"]]
            if "r" in entity:
                entity["r"] = number(entity["r"])
    return quantized


# dxf_intake.py and da/intake_parse.py omit +Z within 1e-6; the inspect
# producer in da/lisp.py rounds to 6 decimals, adding at most 5e-7.
# 1e-6 + 5e-7 = 1.5e-6, covered by an absolute 2e-6 per component.
_NORMAL_TOLERANCE = 2e-6


def _effective_normal(entity: Dict[str, Any], key: str = "normal") -> Optional[list]:
    # dxf_intake.py and da/intake_parse.py omit the normal for +Z (polylines'
    # `normal`); CIRCLE/ARC/DIMENSION/INSERT carry the same omission-means-+Z
    # contract under their own `nrm` key, so a caller names which key applies.
    normal = entity.get(key, [0.0, 0.0, 1.0])
    if not isinstance(normal, list) or len(normal) != 3:
        return None
    try:
        if any(not isinstance(value, (int, float)) or isinstance(value, bool)
               or not math.isfinite(value) for value in normal):
            return None
    except OverflowError:
        return None
    return normal


def _polyline_effect_matches(
    expected: Dict[str, Any], actual: Dict[str, Any], *, extracted: bool = False,
    compare_width: bool = False,
) -> bool:
    if expected.get("layer") != actual.get("layer"):
        return False
    if expected.get("space", "model") != actual.get("space", "model"):
        return False
    if expected.get("closed") is not actual.get("closed"):
        return False
    # A bulge is a tangent, not a coordinate: the producers either both carry
    # it or both omit it, compared exactly (no extractor quantum applies).
    if (expected.get("bulges") or None) != (actual.get("bulges") or None):
        return False
    # Omission means zero only when the caller has coverage from both producers.
    if compare_width and bool(expected.get("width")) != bool(actual.get("width")):
        return False
    expected_normal = _effective_normal(expected)
    actual_normal = _effective_normal(actual)
    if (expected_normal is None or actual_normal is None
            or any(abs(left - right) > _NORMAL_TOLERANCE
                   for left, right in zip(expected_normal, actual_normal))):
        return False
    expected_points = expected.get("pts") or []
    actual_points = actual.get("pts") or []
    if extracted:
        try:
            expected_points = _expected_extracted_points(expected_points)
        except (ArithmeticError, IndexError, TypeError, ValueError):
            return False
    return (
        len(expected_points) == len(actual_points)
        and all(_point_close(left, right)
                for left, right in zip(expected_points, actual_points))
    )


def _insert_effect_matches(
    expected: Dict[str, Any], actual: Dict[str, Any], *, rotation_deg: float,
) -> bool:
    # AutoCAD layer names are case-insensitive; the validator already
    # canonicalizes an added INSERT's layer to the intake's existing spelling
    # when one exists, but the actual re-extraction may still legitimately
    # report either spelling, so compare case-insensitively here too.
    if (expected.get("name") != actual.get("name")
            or str(expected.get("layer") or "").lower()
            != str(actual.get("layer") or "").lower()):
        return False
    try:
        return (
            _point_close([expected[axis] for axis in ("x", "y", "z")],
                         [actual[axis] for axis in ("x", "y", "z")], tolerance=1.5e-3)
            and math.isclose(math.radians(rotation_deg), float(actual["rot"]),
                             rel_tol=0.0, abs_tol=1.5e-5)
            and isinstance(actual.get("scale"), list) and len(actual["scale"]) == 3
            and _point_close(expected["scale"], actual["scale"], tolerance=1e-4)
            and _point_close(expected["nrm"], actual.get("nrm"), tolerance=1e-6)
        )
    except (KeyError, TypeError, ValueError, OverflowError):
        return False


def _max_bipartite_match(adjacency: list[list[int]], right_count: int) -> list[Optional[int]]:
    """Exact maximum bipartite matching (Kuhn's augmenting-path algorithm).

    `adjacency[i]` lists every right index left index `i` may match.
    Returns `assignment[i]` = its matched right index, or None when no
    augmenting path exists for it (left `i` is provably unmatchable in ANY
    maximum matching, not merely by this search order). Runs with an
    explicit stack, never Python recursion, so a graph up to MAX_OPERATIONS
    nodes on a side cannot exceed the interpreter's recursion limit.
    """
    left_count = len(adjacency)
    if left_count > MAX_OPERATIONS or right_count > MAX_OPERATIONS:
        raise ValueError("added INSERT matching exceeds the supported operation bound")
    match_right: Dict[int, int] = {}
    for start in range(left_count):
        visited = set()
        frames = [{"node": start, "it": iter(adjacency[start]), "in_edge": None}]
        matched = False
        while frames:
            frame = frames[-1]
            advanced = False
            for candidate in frame["it"]:
                if candidate in visited:
                    continue
                visited.add(candidate)
                if candidate not in match_right:
                    match_right[candidate] = frame["node"]
                    for index in range(len(frames) - 1, 0, -1):
                        match_right[frames[index]["in_edge"]] = frames[index - 1]["node"]
                    matched = True
                else:
                    frames.append({
                        "node": match_right[candidate],
                        "it": iter(adjacency[match_right[candidate]]),
                        "in_edge": candidate,
                    })
                advanced = True
                break
            if matched:
                break
            if not advanced:
                frames.pop()
    assignment: list[Optional[int]] = [None] * left_count
    for right_index, left_index in match_right.items():
        assignment[left_index] = right_index
    return assignment


_PROPERTY_OP_NAMES = {"aci": "set_color", "linetype": "set_linetype", "lineweight": "set_lineweight"}
_PROPERTY_DEFAULTS: Dict[str, Any] = {"aci": 256, "rgb": None, "linetype": "ByLayer", "lineweight": -1}


def _linetype_key(name: Any) -> str:
    """DXF LTYPE names compare case-insensitively (tblsearch does); this is
    the one fold both `normalize_property_record` and `_verify_property_effects`
    use, so the route's default-merge and the verifier's exact-value check
    never drift onto two different notions of "the same linetype"."""
    return str(name if name is not None else "ByLayer").lower()


def normalize_property_record(record: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Merge a possibly-absent properties entry onto the ByLayer/absent
    default (w4g-7b-03s-c R1). da/intake_parse.py's EP block is dense: once
    any of 62/6/370/420 is present it fills every field, defaulting the rest.
    server/dxf_intake.py's reading of an uploaded DXF is sparse: an entity
    with none of those groups gets NO entry at all. Comparing a dense head
    record against a missing upload record raw would 422 every untouched
    entity the instant the EP block ships; normalizing both sides through
    this one default first is the fix. rgb compares as a 3-tuple or None;
    linetype compares case-insensitively via `_linetype_key`."""
    merged = dict(_PROPERTY_DEFAULTS)
    if isinstance(record, dict):
        merged.update(record)
    rgb = merged.get("rgb")
    merged["rgb"] = tuple(rgb) if isinstance(rgb, (list, tuple)) else None
    merged["linetype"] = _linetype_key(merged.get("linetype"))
    return merged


def unchanged_property_effect_ok(
    base_record: Optional[Dict[str, Any]], upload_record: Optional[Dict[str, Any]],
) -> bool:
    """The route's unchanged-property guard (server/routers/drawings.py): an
    entity the plan does not name in set_color / set_linetype /
    set_lineweight, or as a styled add, must keep its properties exactly
    (62 / 6 / 370 at the group level, absent == ByLayer)."""
    return normalize_property_record(base_record) == normalize_property_record(upload_record)


def _styled_add_matches_properties(
    entity: Dict[str, Any], actual_properties: Any, handle: str,
) -> bool:
    """Tie-break only (w4g-7b-03s-c R4): True when the add carries no style
    at all, or every style field it declares equals the candidate output
    entity's own EP record. Used purely to order which of several
    geometrically-identical (coincident) candidates a styled add binds to;
    it never relaxes the geometry match itself, so a mismatch here still
    surfaces downstream as `_verify_property_effects`'s exact refusal."""
    style: Dict[str, Any] = {}
    if "color" in entity:
        style["aci"] = entity["color"]
    if "linetype" in entity:
        style["linetype"] = entity["linetype"]
    if "lineweight" in entity:
        style["lineweight"] = entity["lineweight"]
    if not style:
        return True
    values = actual_properties.get(handle) if isinstance(actual_properties, dict) else None
    if not isinstance(values, dict):
        return False
    for key, expected in style.items():
        found = values.get(key)
        if key == "linetype":
            if _linetype_key(found) != _linetype_key(expected):
                return False
        elif found != expected:
            return False
    return True


def _verify_property_effects(
    actual: Dict[str, Any], canonical: Dict[str, Any], matched_handles: Dict[str, str],
) -> Optional[str]:
    """The colour/linetype/lineweight half: every setter's target, and every
    styled add's matched output entity (`matched_handles`, filled in by the
    geometry passes below), must read back the exact value or this refuses.
    An `actual` with no `properties` at all (a legacy inspect that predates
    the EP record) is tolerated for geometry but cannot be checked here, so
    it is reported back to the caller as an UNVERIFIED note, never silently
    treated as a pass."""
    wants: Dict[str, Dict[str, Any]] = {}
    for item in canonical.get("set_color") or []:
        wants.setdefault(item["handle"], {})["aci"] = item["aci"]
    for item in canonical.get("set_linetype") or []:
        wants.setdefault(item["handle"], {})["linetype"] = item["name"]
    for item in canonical.get("set_lineweight") or []:
        wants.setdefault(item["handle"], {})["lineweight"] = item["weight"]
    for entity in canonical.get("added") or []:
        if not any(field in entity for field in ("color", "linetype", "lineweight")):
            continue
        actual_handle = matched_handles.get(entity["handle"])
        if actual_handle is None:
            continue
        style = wants.setdefault(actual_handle, {})
        if "color" in entity:
            style["aci"] = entity["color"]
        if "linetype" in entity:
            style["linetype"] = entity["linetype"]
        if "lineweight" in entity:
            style["lineweight"] = entity["lineweight"]
    if not wants:
        return None
    actual_properties = actual.get("properties")
    if not isinstance(actual_properties, dict):
        return ("property effects unverified: the re-extracted output carries "
                "no properties record")
    for handle, expected_values in wants.items():
        actual_values = actual_properties.get(handle)
        if not isinstance(actual_values, dict):
            raise ValueError(f"property target {handle!r} is missing from the output properties")
        for key, value in expected_values.items():
            found = actual_values.get(key)
            # w4g-7b-03s-c R2: an admitted linetype whose case differs from
            # the LTYPE table applies fine (tblsearch is case-insensitive)
            # but must not then be refused by an exact string comparison.
            matches = (_linetype_key(found) == _linetype_key(value)
                       if key == "linetype" else found == value)
            if not matches:
                op = _PROPERTY_OP_NAMES[key]
                raise ValueError(
                    f"{op} {handle!r} not applied: expected {value!r}, found {found!r}")
            if key == "aci" and actual_values.get("rgb") is not None:
                # An explicit ACI wins over a true colour only while both are
                # readable; a set_color's contract is to REMOVE 420, so a
                # true colour still present means the interpreter's group-420
                # strip did not happen (or a DXF-upload client never dropped it).
                raise ValueError(
                    f"set_color {handle!r} not applied: a true colour (420) is still present")
    return None


def verify_live_mutation_effects(
    base: Dict[str, Any], actual: Dict[str, Any], canonical: Dict[str, Any],
) -> Optional[str]:
    """Refuse publication unless extraction proves exactly the proposed effects.

    Returns None on a fully-verified pass, or a note string when geometry
    verified but the property effects (colour/linetype/lineweight) could not
    be checked against this `actual` (see `_verify_property_effects`).
    """
    expected = apply_mutations(base, canonical)
    _verify_group_effects(base, actual, canonical)
    if canonical.get("added_groups") or canonical.get("block_defs"):
        canonical = copy.deepcopy(canonical)
        for receipt in expected.get("created", []):
            canonical["added"][receipt["ordinal"]]["handle"] = receipt["handle"]
    matched_handles: Dict[str, str] = {}
    # Unchanged INSERTs retain their complete records by handle. Added ones
    # first bind their temporary handles to the actual name and geometry.
    insert_indexes = []
    for intake in (expected, actual):
        rows = intake.get("inserts", [])
        if not isinstance(rows, list) or any(
            not isinstance(row, dict) or not isinstance(row.get("handle"), str)
            or not row["handle"] for row in rows
        ):
            raise ValueError("every re-extracted INSERT must have a nonempty handle")
        # IN reports radians with RTOS precision 5; DXF intake stores 6.
        # Compare the same reading without changing either intake record.
        index = {row["handle"]: {
            key: _extractor_round(value, 5) if key == "rot" else value
            for key, value in row.items()
        } for row in rows}
        if len(index) != len(rows):
            raise ValueError("re-extracted output contains duplicate INSERT handles")
        insert_indexes.append(index)
    added_inserts = {
        entity["handle"]: entity for entity in canonical.get("added", [])
        if entity.get("kind") == "INSERT"
    }
    base_insert_handles = {entity["handle"] for entity in base.get("inserts", [])}
    unmatched_inserts = [entity for entity in actual.get("inserts", [])
                         if entity["handle"] not in base_insert_handles]
    # Nearest-first (greedy) matching can steal a later add's only fitting
    # candidate even though a different, crossed assignment fits every add
    # within tolerance; an exact maximum bipartite matching never does.
    expected_added_inserts = [
        entity for entity in expected.get("inserts", [])
        if entity["handle"] in added_inserts
    ]
    if expected_added_inserts:
        adjacency = [
            [index for index, candidate in enumerate(unmatched_inserts)
             if _insert_effect_matches(
                 entity, candidate,
                 rotation_deg=added_inserts[entity["handle"]]["rot"])]
            for entity in expected_added_inserts
        ]
        assignment = _max_bipartite_match(adjacency, len(unmatched_inserts))
        for entity, right_index in zip(expected_added_inserts, assignment):
            if right_index is None:
                raise ValueError(f"added INSERT {entity['name']} not found in output")
            matched = unmatched_inserts[right_index]
            insert_indexes[0].pop(entity["handle"])
            insert_indexes[1].pop(matched["handle"])
            matched_handles[entity["handle"]] = matched["handle"]
            entity["handle"] = matched["handle"]
    if insert_indexes[0] != insert_indexes[1]:
        raise ValueError("unchanged INSERT has unexpected output geometry")
    # Old intakes may predate the additive catalogue. Once captured, the
    # definitions (keyed by name, not entity handle) must stay unchanged.
    if canonical.get("block_defs"):
        _verify_block_effects(base, actual, expected, canonical)
    elif "blocks" in expected and expected["blocks"] != actual.get("blocks", {}):
        raise ValueError("unchanged block definitions differ in output")
    if "blocksCapped" in expected and expected["blocksCapped"] != actual.get("blocksCapped"):
        raise ValueError("unchanged block catalogue cap differs in output")
    # W4g-3 (contract v2): circles and arcs verify by the same rule as the
    # polylines (LINE included, as a 2-point polyline): everything the plan
    # names carries its expected geometry, everything else is untouched,
    # every add is matched by kind and geometry, and no extra entity appears.
    _verify_round_effects(base, actual, expected, canonical, matched_handles)
    _verify_dimension_effects(base, actual, canonical, matched_handles)
    _verify_mleader_effects(base, actual, canonical, matched_handles)
    base_polylines = base.get("polylines") or []
    actual_polylines = actual.get("polylines") or []
    actual_width_covered = actual.get("polylineWidthCovered") is True
    compare_width = base.get("polylineWidthCovered") is True and actual_width_covered
    if not isinstance(actual_polylines, list):
        raise ValueError("re-extracted output has no polyline list")
    expected_count = len(expected.get("polylines") or [])
    if len(actual_polylines) != expected_count:
        raise ValueError("re-extracted output entity count does not match the plan")
    if any(
        not isinstance(entity, dict)
        or not isinstance(entity.get("handle"), str)
        or not entity["handle"]
        for entity in actual_polylines
    ):
        raise ValueError(
            "every re-extracted output polyline must have a nonempty handle")
    actual_by_handle = {
        str(entity.get("handle")): entity
        for entity in actual_polylines
        if isinstance(entity, dict) and entity.get("handle") is not None
    }
    actual_handles = [
        str(entity.get("handle")) for entity in actual_polylines
        if isinstance(entity, dict) and entity.get("handle") is not None
    ]
    if len(actual_handles) != len(set(actual_handles)):
        raise ValueError("re-extracted output contains duplicate handles")
    for handle in canonical.get("removed", []):
        if handle in actual_by_handle:
            raise ValueError(f"removed handle {handle!r} remains in output")
    removed = set(canonical.get("removed", []))
    transformed = {
        item["handle"] for item in canonical.get("transforms", [])
    }
    # A v2 replacement (points or layer) reads like a transform: the
    # expected geometry is the plan's, at the extractor's precision.
    replaced = {item["handle"] for item in canonical.get("set_points", [])}
    replaced |= {item["handle"] for item in canonical.get("set_layer", [])}
    expected_by_handle = {
        str(entity.get("handle")): entity
        for entity in expected.get("polylines") or []
        if isinstance(entity, dict) and entity.get("handle") is not None
    }
    for entity in base_polylines:
        if not isinstance(entity, dict) or entity.get("handle") is None:
            continue
        handle = str(entity["handle"])
        if handle not in removed and handle not in actual_by_handle:
            raise ValueError(f"unchanged handle {handle!r} is missing from output")
        if handle in removed:
            continue
        changed = handle in transformed or handle in replaced
        expected_entity = expected_by_handle[handle] if changed else entity
        if not changed:
            base_normal = _effective_normal(entity)
            actual_normal = _effective_normal(actual_by_handle[handle])
            if (base_normal is None or actual_normal is None
                    or any(abs(left - right) > _NORMAL_TOLERANCE
                           for left, right in zip(base_normal, actual_normal))):
                raise ValueError(
                    f"unchanged handle {handle!r} has unexpected output geometry")
            expected_entity = entity.copy()
            if isinstance(entity.get("pts"), list):
                expected_entity["pts"] = [
                    [
                        _extractor_round(_plan_number(value), 3)
                        if isinstance(value, (int, float)) and not isinstance(value, bool)
                        else value
                        for value in point
                    ] if isinstance(point, (list, tuple)) else point
                    for point in entity["pts"]
                ]
        if not _polyline_effect_matches(
                expected_entity, actual_by_handle[handle], extracted=changed,
                compare_width=compare_width):
            effect = (
                "transformed" if handle in transformed
                else "replaced" if handle in replaced else "unchanged")
            raise ValueError(
                f"{effect} handle {handle!r} has unexpected output geometry")
    base_handles = {
        str(entity.get("handle")) for entity in base_polylines
        if isinstance(entity, dict) and entity.get("handle") is not None
    }
    unmatched = [
        entity for entity in actual_polylines
        if isinstance(entity, dict)
        and str(entity.get("handle")) not in base_handles
    ]
    added_polylines = [
        entity for entity in expected.get("polylines") or []
        if str(entity.get("handle")) in {
            item["handle"] for item in canonical.get("added", [])
            if item.get("kind", "LWPOLYLINE") in ("LWPOLYLINE", "LINE")
        }
    ]
    # w4g-7b-03s-c R4: match every styled add before any plain one (stable
    # sort keeps each group's own canonical order), so a plain add can never
    # greedily consume, ahead of a styled add's own turn, the one coincident
    # candidate that actually carries the styled add's properties.
    _styled_add_handles = {
        item["handle"] for item in canonical.get("added", [])
        if any(field in item for field in ("color", "linetype", "lineweight"))
    }
    added_polylines.sort(
        key=lambda entity: str(entity.get("handle")) in _styled_add_handles, reverse=True)
    if len(unmatched) != len(added_polylines):
        raise ValueError("re-extracted output has unexpected new entities")
    for entity in added_polylines:
        expected_points = _expected_extracted_points(entity["pts"])
        match_index = min(
            (index for index, candidate in enumerate(unmatched)
             if isinstance(candidate, dict)
             and _polyline_effect_matches(
                 entity, candidate, extracted=True,
                 # The plan produces zero-width adds even if the base is old.
                 compare_width=actual_width_covered)),
            key=lambda index: (
                max(abs(left - right)
                    for point, candidate_point in zip(expected_points, unmatched[index]["pts"])
                    for left, right in zip(point, candidate_point)),
                # w4g-7b-03s-c R4: on an exact geometric tie (coincident
                # adds), prefer the candidate whose own properties already
                # match this add's declared style over the next tied one.
                0 if _styled_add_matches_properties(
                    entity, actual.get("properties"), unmatched[index]["handle"]) else 1,
            ),
            default=None,
        )
        if match_index is None:
            raise ValueError(f"added polyline {entity['handle']!r} is missing from output")
        matched_handles[entity["handle"]] = unmatched[match_index]["handle"]
        unmatched.pop(match_index)
    if unmatched:
        raise ValueError("re-extracted output has unmatched new entities")
    # Compute the expected representation here as an additional structural
    # check and to keep mock/live validation on one implementation.
    if len(expected.get("polylines") or []) != expected_count:
        raise ValueError("canonical mutation application produced an invalid count")
    return _verify_property_effects(actual, canonical, matched_handles)


def _verify_block_effects(base, actual, expected, canonical):
    if any(str(e).startswith(("BK:", "BKE:", "BKEP:", "CA:")) for e in actual.get("parseErrors", [])):
        raise ValueError("malformed block inspection or created handoff")
    observed = actual.get("blocks", {})
    for name, block in base.get("blocks", {}).items():
        if block != observed.get(name):
            raise ValueError("untouched block definition differs in output")
    created_names = {definition["name"] for definition in canonical["block_defs"]}
    if (set(expected.get("blocks", {})) != set(observed) or
            {n: _block_semantics(expected["blocks"][n]) for n in created_names} != {
                n: _block_semantics(observed[n]) for n in created_names if n in observed}):
        raise ValueError("block definition geometry or child properties differ in output")
    created = {}
    base_handles = {str(e.get("handle", "")).upper() for field in (
        "polylines", "circles", "arcs", "inserts", "dimensions") for e in base.get(field, [])}
    for row in actual.get("created", []):
        ordinal, handle = row.get("ordinal"), row.get("handle")
        if (type(ordinal) is not int or not 0 <= ordinal < len(canonical.get("added", []))
                or not isinstance(handle, str) or not re.fullmatch(r"[0-9A-Fa-f]+", handle)
                or ordinal in created or handle.upper() in created.values() or handle.upper() in base_handles):
            raise ValueError("invalid block INSERT created handoff")
        created[ordinal] = handle.upper()
    for definition in canonical["block_defs"]:
        handle = created.get(definition["insert"])
        rows = [e for e in actual.get("inserts", []) if str(e.get("handle", "")).upper() == handle]
        if len(rows) != 1:
            raise ValueError("block INSERT is missing its CA handoff")
        source = canonical["added"][definition["insert"]]
        expected_insert = {"name": definition["name"], "layer": "0", "rot": 0,
                           "x": source["pt"][0], "y": source["pt"][1], "z": source["pt"][2],
                           "scale": [1, 1, 1], "nrm": [0, 0, 1]}
        if not _insert_effect_matches(expected_insert, rows[0], rotation_deg=0):
            raise ValueError("CA-bound block INSERT placement differs")
    present = {str(e.get("handle", "")).upper() for field in (
        "polylines", "circles", "arcs", "inserts", "dimensions") for e in actual.get(field, [])}
    if present & {h.upper() for h in canonical.get("removed", [])}:
        raise ValueError("removed block member remains in output")


def _verify_group_effects(base, actual, canonical):
    covered = "groups" in base and "groups" in actual
    if (canonical.get("added_groups") or canonical.get("removed_groups")) and "groups" not in actual:
        raise ValueError("group names or exact member sets lack inspection coverage")
    if not (covered or canonical.get("added_groups") or canonical.get("removed_groups")):
        return
    removed = {h.upper() for h in canonical.get("removed", [])}
    if any(str(error).startswith(("GRC:", "GR:", "GM:", "CA:"))
           for error in actual.get("parseErrors", [])):
        raise ValueError("malformed group inspection or created handoff")
    fields = ("polylines", "circles", "arcs", "texts", "inserts", "dimensions", "mleaders", "points", "ellipses")
    actual_handles = {str(e.get("handle", "")).upper()
                      for field in fields for e in actual.get(field, [])}
    non_model_handles = {
        str(e.get("handle", "")).upper()
        for field in fields for e in actual.get(field, [])
        if (e.get("space", "model") not in ("model", "Model", "ModelSpace", 0)
            or e.get("paper_space") or e.get("paperspace"))}
    base_handles = {str(e.get("handle", "")).upper()
                    for field in fields for e in base.get(field, [])}
    removed_names = {n.casefold() for n in canonical.get("removed_groups", [])}
    expected = {g["name"].casefold(): {h.upper() for h in g["members"]} - removed
                for g in (base.get("groups", []) if covered else [])
                if g["name"].casefold() not in removed_names}
    expected_names = {g["name"].casefold(): g["name"].upper() for g in base.get("groups", [])
                      if g["name"].casefold() in expected}
    created = {}
    needs_created = any(isinstance(m, dict) for g in canonical.get("added_groups", [])
                        for m in g["members"])
    for row in (actual.get("created", []) if needs_created else []):
        ordinal, handle = row.get("ordinal"), row.get("handle")
        if (type(ordinal) is not int or not 0 <= ordinal < len(canonical.get("added", []))
                or not isinstance(handle, str) or not re.fullmatch(r"[0-9A-Fa-f]+", handle)
                or ordinal in created or handle.upper() in created.values()
                or handle.upper() not in actual_handles or handle.upper() in base_handles):
            raise ValueError("malformed or duplicate created ordinal handoff")
        created[ordinal] = handle.upper()
    for group in canonical.get("added_groups", []):
        members = set()
        for member in group["members"]:
            if isinstance(member, str):
                handle = member.upper()
            else:
                if member["add"] not in created:
                    raise ValueError("group ordinal is missing its created handoff")
                handle = created[member["add"]]
            if handle in non_model_handles:
                raise ValueError(f"group member {handle!r} must be a model-space entity")
            members.add(handle)
        expected[group["name"].casefold()] = members
        expected_names[group["name"].casefold()] = group["name"].upper()
    observed = {}
    added_names = {g["name"].casefold() for g in canonical.get("added_groups", [])}
    for group in actual.get("groups", []):
        name = group["name"].casefold()
        if name in observed:
            raise ValueError("duplicate group name in output")
        if name in expected_names and group["name"].upper() != expected_names[name]:
            raise ValueError("group name spelling differs in output")
        observed[name] = {h.upper() for h in group["members"]}
        if name in added_names and not observed[name] <= actual_handles:
            raise ValueError("group contains a dangling member handle")
        if (covered or name in added_names) and observed[name] & removed:
            raise ValueError("removed entity remains a group member")
    if not covered:
        observed = {n: members for n, members in observed.items()
                    if n in added_names or n in removed_names}
    if expected != observed:
        raise ValueError("group names or exact member sets differ in output")


def _mleader_effect_matches(expected: Dict[str, Any], actual: Dict[str, Any]) -> bool:
    """Match planned fields at the intake quantum; placement is reported only."""
    if any(expected.get(key) != actual.get(key) for key in ("layer", "style", "text")):
        return False
    try:
        points = []
        for entity in (expected, actual):
            rows = entity["pts"]
            if not isinstance(rows, list) or len(rows) != 2:
                return False
            if any(not isinstance(p, (list, tuple)) or len(p) != 3 for p in rows):
                return False
            points.append([[round(_plan_number(v), 3) for v in p] for p in rows])
        return points[0] == points[1]
    except (KeyError, TypeError, ValueError, OverflowError):
        return False


def _verify_mleader_effects(base, actual, canonical, matched_handles):
    """Keep covered records exact; legacy bases prove adds and raw removals."""
    rows = actual.get("mleaders", [])
    if not isinstance(rows, list):
        raise ValueError("re-extracted output has no mleaders list")
    if any(not isinstance(e, dict) or not isinstance(e.get("handle"), str)
           or not e["handle"] for e in rows):
        raise ValueError("every re-extracted MLEADER must have a nonempty handle")
    by_handle = {e["handle"]: e for e in rows}
    if len(by_handle) != len(rows):
        raise ValueError("re-extracted output contains duplicate MLEADER handles")
    removed = set(canonical.get("removed", []))
    unsupported = set(actual.get("mleaders_unsupported_handles", []))
    raw_handles = unsupported | set(by_handle)
    for handle in removed & raw_handles:
        raise ValueError(f"removed MLEADER {handle!r} remains in output")
    if "mleaders_unsupported" in base or "mleaders_unsupported_handles" in base:
        base_unsupported = set(base.get("mleaders_unsupported_handles", []))
        if ("mleaders_unsupported_handles" in base
                and unsupported != base_unsupported - removed):
            raise ValueError("unsupported MULTILEADER inventory changed")
        expected_count = base.get("mleaders_unsupported", len(base_unsupported))
        expected_count -= len(base_unsupported & removed)
        if actual.get("mleaders_unsupported", len(unsupported)) != expected_count:
            raise ValueError("re-extracted output carries an unsupported MULTILEADER the base did not, or an unsupported record vanished")
    legacy_base = "mleaders" not in base
    base_handles = set()
    for entity in base.get("mleaders", []):
        handle = entity["handle"]
        base_handles.add(handle)
        if handle in removed:
            if handle in by_handle:
                raise ValueError(f"removed MLEADER {handle!r} remains in output")
        else:
            candidate = by_handle.get(handle)
            if candidate is not None and "arrow_tips" not in entity:
                candidate = {key: value for key, value in candidate.items() if key != "arrow_tips"}
            if entity != candidate:
                raise ValueError(f"unchanged MLEADER {handle!r} differs in output")
    unmatched = [e for e in rows if e["handle"] not in base_handles]
    for entity in canonical.get("added", []):
        if entity.get("kind") != "MLEADER":
            continue
        index = next((i for i, candidate in enumerate(unmatched)
                      if _mleader_effect_matches(entity, candidate)), None)
        if index is None:
            raise ValueError(f"added MLEADER {entity['handle']!r} not found in output")
        matched_handles[entity["handle"]] = unmatched.pop(index)["handle"]
    if not legacy_base and unmatched:
        raise ValueError("re-extracted output has unmatched new MLEADER entities")


def _dimension_effect_matches(expected: Dict[str, Any], actual: Dict[str, Any]) -> bool:
    """One dimension against its re-extracted record: same type, style,
    layer (case-insensitive, like INSERT's) and extrusion normal (`nrm`, the
    same omission-means-+Z contract and 2e-6 tolerance as a polyline's
    `normal`), definition/dimline points within the extractor's 3-decimal
    quantum, and rotation within a microdegree (LINEAR only; ALIGNED both
    read 0). The measurement is checked separately, never as part of the
    match itself, so a geometry match with a wrong measurement is a distinct
    refusal.

    A legacy record on either side predates the `layer` field entirely and
    carries no `layer` at all; when either is missing that one comparison is
    unknown (skipped), never forced to mismatch, so an already-verified
    pre-migration base or actual stays green."""
    if expected.get("type") != actual.get("type") or expected.get("style") != actual.get("style"):
        return False
    expected_layer = expected.get("layer")
    actual_layer = actual.get("layer")
    if (expected_layer is not None and actual_layer is not None
            and str(expected_layer).lower() != str(actual_layer).lower()):
        return False
    expected_normal = _effective_normal(expected, key="nrm")
    actual_normal = _effective_normal(actual, key="nrm")
    if (expected_normal is None or actual_normal is None
            or any(abs(left - right) > _NORMAL_TOLERANCE
                   for left, right in zip(expected_normal, actual_normal))):
        return False
    for key in ("p1", "p2", "dimline"):
        if not _point_close(list(expected.get(key) or []), list(actual.get(key) or []), 1.5e-3):
            return False
    try:
        delta = (float(expected.get("rotation_deg", 0.0))
                 - float(actual.get("rotation_deg", 0.0))) % 360.0
        if min(delta, 360.0 - delta) > 1e-6:
            return False
    except (TypeError, ValueError):
        return False
    return True


def _verify_dimension_effects(
    base: Dict[str, Any], actual: Dict[str, Any],
    canonical: Dict[str, Any], matched_handles: Dict[str, str],
) -> None:
    """The dimension half of verify_live_mutation_effects: an unchanged
    dimension keeps its exact record, an added one is matched by geometry and
    style with its ACTUAL handle bound, and its measurement is checked
    against the canonical (computed) record, never the extraction's own
    cache, within the projection rule's 1e-3 tolerance.

    A LEGACY base (no `dimensions` key at all — LeafExtract's plain
    build_scr, which never emits DM rows, unlike the mutation-inspect
    variant that produces `actual`) cannot tell its own pre-existing
    dimensions apart from this plan's adds by handle, so it verifies ONLY
    the adds against the full actual set and records nothing about anything
    else the actual carries. A base that DOES carry the key (even an empty
    list) keeps the strict unchanged-by-handle comparison."""
    legacy_base = "dimensions" not in base
    removed = set(canonical.get("removed", []))
    base_rows = base.get("dimensions") or []
    actual_rows = actual.get("dimensions") or []
    if not isinstance(actual_rows, list):
        raise ValueError("re-extracted output has no dimensions list")
    if any(not isinstance(e, dict) or not isinstance(e.get("handle"), str) or not e["handle"]
           for e in actual_rows):
        raise ValueError("every re-extracted output DIMENSION must have a nonempty handle")
    actual_by_handle = {str(e["handle"]): e for e in actual_rows}
    if len(actual_by_handle) != len(actual_rows):
        raise ValueError("re-extracted output contains duplicate handles")
    adds = [e for e in canonical.get("added", []) if e.get("kind") == "DIMENSION"]
    if legacy_base:
        unmatched = list(actual_rows)
    else:
        base_handles = set()
        for entity in base_rows:
            if not isinstance(entity, dict) or entity.get("handle") is None:
                continue
            handle = str(entity["handle"])
            base_handles.add(handle)
            if handle in removed:
                if handle in actual_by_handle:
                    raise ValueError(f"removed handle {handle!r} remains in output")
                continue
            if handle not in actual_by_handle:
                raise ValueError(f"unchanged handle {handle!r} is missing from output")
            if not _dimension_effect_matches(entity, actual_by_handle[handle]):
                raise ValueError(f"unchanged handle {handle!r} has unexpected output geometry")
        unmatched = [e for h, e in actual_by_handle.items() if h not in base_handles]
        if len(unmatched) > len(adds):
            raise ValueError("re-extracted output has unexpected new entities")
    for entity in adds:
        reference = {
            "type": entity["dimtype"], "style": entity["style"], "layer": entity["layer"],
            "p1": entity["def1"], "p2": entity["def2"], "dimline": entity["dimline"],
            "rotation_deg": entity.get("rotation", 0.0),
        }
        match_index = min(
            (index for index, candidate in enumerate(unmatched)
             if _dimension_effect_matches(reference, candidate)),
            key=lambda index: max(
                abs(left - right)
                for point in ("p1", "p2", "dimline")
                for left, right in zip(reference[point], unmatched[index][point])),
            default=None,
        )
        if match_index is None:
            raise ValueError(f"added DIMENSION {entity['handle']!r} not found in output")
        matched = unmatched[match_index]
        if abs(float(matched.get("measurement", 0.0)) - float(entity["measurement"])) > 1e-3:
            raise ValueError(
                f"added DIMENSION {entity['handle']!r} has an unexpected measurement")
        matched_handles[entity["handle"]] = matched["handle"]
        unmatched.pop(match_index)
    if not legacy_base and unmatched:
        raise ValueError("re-extracted output has unmatched new entities")


def _round_effect_matches(expected: Dict[str, Any], actual: Dict[str, Any], *, arc: bool) -> bool:
    """One circle or arc against its re-extracted record: same layer, the
    extrusion normal (`nrm`, the same omission-means-+Z contract and 2e-6
    tolerance as a polyline's `normal`), the centre and radius within the
    extractor's 3-decimal quantum, and for an arc its angles within a
    millidegree (modulo a turn)."""
    if expected.get("layer") != actual.get("layer"):
        return False
    expected_normal = _effective_normal(expected, key="nrm")
    actual_normal = _effective_normal(actual, key="nrm")
    if (expected_normal is None or actual_normal is None
            or any(abs(left - right) > _NORMAL_TOLERANCE
                   for left, right in zip(expected_normal, actual_normal))):
        return False
    if not _point_close(list(expected.get("c") or []), list(actual.get("c") or []), 1.5e-3):
        return False
    try:
        if abs(float(expected.get("r")) - float(actual.get("r"))) > 1.5e-3:
            return False
        if arc:
            for key in ("start_deg", "end_deg"):
                delta = (float(expected.get(key)) - float(actual.get(key))) % 360.0
                if min(delta, 360.0 - delta) > 1e-3:
                    return False
    except (TypeError, ValueError):
        return False
    return True


def _verify_round_effects(
    base: Dict[str, Any], actual: Dict[str, Any], expected: Dict[str, Any],
    canonical: Dict[str, Any], matched_handles: Dict[str, str],
) -> None:
    """The circle and arc half of verify_live_mutation_effects."""
    removed = set(canonical.get("removed", []))
    replaced = {item["handle"] for item in canonical.get("set_circle", [])}
    replaced |= {item["handle"] for item in canonical.get("set_arc", [])}
    replaced |= {item["handle"] for item in canonical.get("set_layer", [])}
    # w4g-7b-03s-c R4: styled adds match before plain ones within each kind
    # (same reasoning as the polyline/LINE matcher above).
    added_by_kind = {
        "CIRCLE": sorted(
            (e for e in canonical.get("added", []) if e.get("kind") == "CIRCLE"),
            key=lambda e: any(field in e for field in ("color", "linetype", "lineweight")),
            reverse=True),
        "ARC": sorted(
            (e for e in canonical.get("added", []) if e.get("kind") == "ARC"),
            key=lambda e: any(field in e for field in ("color", "linetype", "lineweight")),
            reverse=True),
    }
    for field, kind in (("circles", "CIRCLE"), ("arcs", "ARC")):
        base_rows = base.get(field) or []
        actual_rows = actual.get(field) or []
        if not isinstance(actual_rows, list):
            raise ValueError(f"re-extracted output has no {field} list")
        if any(not isinstance(e, dict) or not isinstance(e.get("handle"), str) or not e["handle"]
               for e in actual_rows):
            raise ValueError(f"every re-extracted output {kind} must have a nonempty handle")
        actual_by_handle = {str(e["handle"]): e for e in actual_rows}
        if len(actual_by_handle) != len(actual_rows):
            raise ValueError("re-extracted output contains duplicate handles")
        expected_by_handle = {
            str(e.get("handle")): e for e in expected.get(field) or []
            if isinstance(e, dict) and e.get("handle") is not None
        }
        base_handles = set()
        for entity in base_rows:
            if not isinstance(entity, dict) or entity.get("handle") is None:
                continue
            handle = str(entity["handle"])
            base_handles.add(handle)
            if handle in removed:
                if handle in actual_by_handle:
                    raise ValueError(f"removed handle {handle!r} remains in output")
                continue
            if handle not in actual_by_handle:
                raise ValueError(f"unchanged handle {handle!r} is missing from output")
            reference = expected_by_handle[handle] if handle in replaced else entity
            if not _round_effect_matches(reference, actual_by_handle[handle], arc=(kind == "ARC")):
                effect = "replaced" if handle in replaced else "unchanged"
                raise ValueError(f"{effect} handle {handle!r} has unexpected output geometry")
        unmatched = [e for h, e in actual_by_handle.items() if h not in base_handles]
        adds = added_by_kind[kind]
        if len(unmatched) > len(adds):
            raise ValueError("re-extracted output has unexpected new entities")
        for entity in adds:
            match_index = min(
                (index for index, candidate in enumerate(unmatched)
                 if _round_effect_matches(entity, candidate, arc=(kind == "ARC"))),
                key=lambda index: (
                    max(abs(left - right) for left, right in
                        zip(entity["c"], unmatched[index]["c"])),
                    max(min((entity[key] - unmatched[index][key]) % 360.0,
                            (unmatched[index][key] - entity[key]) % 360.0)
                        for key in ("start_deg", "end_deg")) if kind == "ARC" else 0.0,
                    abs(entity["r"] - unmatched[index]["r"]),
                    # w4g-7b-03s-c R4: same coincident-add tie-break as the
                    # polyline/LINE matcher above.
                    0 if _styled_add_matches_properties(
                        entity, actual.get("properties"), unmatched[index]["handle"]) else 1,
                ), default=None,
            )
            if match_index is None:
                raise ValueError(f"added {kind} {entity['handle']!r} is missing from output")
            matched_handles[entity["handle"]] = unmatched[match_index]["handle"]
            unmatched.pop(match_index)
        if unmatched:
            raise ValueError("re-extracted output has unmatched new entities")


def _run_write_live_legacy(tool: Dict[str, Any], params: Dict[str, Any], tenant_id: str, *,
                   backend, da: Any, t0: float,
                   ledger_entry: Optional[Dict[str, Any]] = None,
                   version="head", holder: Optional[str] = None,
                   fence: Optional[int] = None,
                   on_submitted=None) -> Tuple[Dict[str, Any], int]:
    """Retired pre-authored-plan live write implementation.

    APS_LIVE=1 write formerly ran a fixed probe Activity on the BASE
    version's DWG (``version``; default "head", unchanged), store output.dwg as a
    new version whose parent is that base, re-extract for the intake cache, stamp
    result.new_version. `da` is the credential-holding client.

    ``holder``/``fence`` are the caller's single-writer identity. They are checked
    TWICE: once up front (below, before the WorkItem is submitted, so an
    unauthorized writer never reaches a billable engine second) and again inside
    put_drawing at commit time, which is the authoritative check because it runs
    under the store's row lock."""
    raise RuntimeError("retired live write path must never be called")
    import store
    holder = _named_or_anonymous(store, holder)
    name = tool.get("name")
    tool_version = tool.get("version", "1.0.0")
    drawing_id = _drawing_id(params)
    scratch_keys = []
    try:
        try:
            store.load_manifest(backend, tenant_id, drawing_id)
        except KeyError:
            return (err_envelope(ErrorCode.BAD_PARAMS,
                                 f"drawing not in store: {tenant_id}/{drawing_id} "
                                 f"(ingest it before a live write)", retryable=False,
                                 tool=name, version=tool_version),
                    DEFAULT_HTTP_STATUS[ErrorCode.BAD_PARAMS])
        # §19 fail-closed guard (review round 3, MAJOR): a live write signs the
        # version blob as HostDwg — that is only truthful when the blob IS DWG
        # bytes. An UPLOADED drawing records its source format in the upload
        # marker; anything non-.dwg (a DXF's intake-JSON mock blob) must refuse
        # honestly here rather than hand APS a mislabeled file.
        import guest_uploads
        marker = guest_uploads.read_marker(
            backend, tenant_id, drawing_id)
        if (
            marker is None
            and guest_uploads.upload_store_mode() == "legacy"
            and backend.exists(upload_marker_key(tenant_id, drawing_id))
        ):
            # A present legacy marker that cannot be decoded is not the same
            # as no upload marker. Its source format is unknown, so refuse it
            # before any paid APS work instead of treating the drawing as a
            # trusted native DWG.
            marker = {}
        if marker is not None:
            source_ext = str(marker.get("source_ext") or "")
            if not source_ext:
                # Pre-round-4 markers (schema 1, no source_ext field): fall
                # back to the recorded filename's extension — present in every
                # marker since the feature commit — instead of bricking live
                # writes on already-persisted DWG uploads (review round 4,
                # MINOR: compatibility path for old markers).
                source_ext = os.path.splitext(
                    str(marker.get("filename") or ""))[1].lower()
            if source_ext != ".dwg":
                return (err_envelope(
                    ErrorCode.BAD_PARAMS,
                    f"live writes need a DWG source; drawing {drawing_id!r} was "
                    f"uploaded as {source_ext or 'an unknown format'} (its store "
                    f"blob is the extracted intake, not DWG bytes)",
                    retryable=False, tool=name, version=tool_version),
                    DEFAULT_HTTP_STATUS[ErrorCode.BAD_PARAMS])
        # Authorize BEFORE spending. Everything past this point costs money:
        # scratch uploads, signed URLs, a submitted WorkItem, polled engine
        # seconds. The commit inside _put_bytes_version re-checks under the
        # store's row lock and is the authoritative guard; this one exists so a
        # write published under another session's checkout is refused for free
        # instead of billed and then rejected.
        store.authorize_checkout(backend, tenant_id, drawing_id, holder, fence)
        ts = int(time.time())
        run_nonce = secrets.token_hex(8)
        head_v, vkey = store.resolve_version(backend, tenant_id, drawing_id, version)
        stored_source = backend.get(vkey)
        execution_source, bridged_legacy_bootstrap = (
            _live_execution_source_bytes(stored_source))
        if isinstance(backend, store.OSSBackend) and not bridged_legacy_bootstrap:
            in_url = da.signed_download_url(vkey)
        else:
            # The persistent drawing blob lives on shared EFS. Stage only this
            # WorkItem input in broker-owned APS scratch storage, then keep the
            # resulting immutable version in the configured persistent backend.
            input_key = (
                da.ephemeral_input_key(
                    f"{store.sanitize_id(drawing_id)}_v{head_v}_{run_nonce}.dwg",
                    tenant_id=tenant_id,
                    ts=ts,
                )
                if hasattr(da, "ephemeral_input_key")
                else f"t/{store.sanitize_id(tenant_id)}/in/{ts}_"
                     f"{store.sanitize_id(drawing_id)}_v{head_v}_{run_nonce}.dwg"
            )
            fd, staged_input = tempfile.mkstemp(suffix=".dwg")
            try:
                with os.fdopen(fd, "wb") as fh:
                    fh.write(execution_source)
                if hasattr(da, "upload_scratch_object"):
                    da.upload_scratch_object(staged_input, input_key)
                else:
                    da.upload_object(staged_input, input_key)
                scratch_keys.append(input_key)
            finally:
                try:
                    os.remove(staged_input)
                except OSError:
                    pass
            in_url = (
                da.scratch_signed_download_url(input_key)
                if hasattr(da, "scratch_signed_download_url")
                else da.signed_download_url(input_key)
            )
        output_name = f"{store.sanitize_id(drawing_id)}_write_{run_nonce}"
        out_key = (
            da.ephemeral_output_key(
                output_name, tenant_id=tenant_id, ts=ts, suffix=".dwg")
            if hasattr(da, "ephemeral_output_key")
            else f"t/{store.sanitize_id(tenant_id)}/out/{ts}_{output_name}.dwg"
        )
        scratch_keys.append(out_key)
        up_key, out_url = (
            da.scratch_signed_upload_url(out_key)
            if hasattr(da, "scratch_signed_upload_url")
            else da.signed_upload_url(out_key)
        )
        activity_id = da.activity_qualified(WRITE_ACTIVITY)
        w_args = {"HostDwg": {"url": in_url, "verb": "get"},
                  "Result": {"url": out_url, "verb": "put"}}
        submit_kwargs: Dict[str, Any] = {"dry_run": False, "poll": True,
                                         "tenant_id": tenant_id}
        # Report the live WorkItem id before the poll blocks, so a tab closed
        # mid-write has something to cancel (see broker._record_active_workitem).
        if on_submitted is not None and _accepts_on_submitted(da.submit_workitem):
            submit_kwargs["on_submitted"] = on_submitted
        status = da.submit_workitem(activity_id, w_args, **submit_kwargs)
        if status.get("status") != "success":
            return (err_envelope(ErrorCode.WORKITEM_FAILED,
                                 f"write WorkItem {status.get('id')} status={status.get('status')} "
                                 f"report={redact.redact_url(status.get('reportUrl'))}", retryable=True,
                                 tool=name, version=tool_version),
                    DEFAULT_HTTP_STATUS[ErrorCode.WORKITEM_FAILED])
        if hasattr(da, "finalize_scratch_upload"):
            da.finalize_scratch_upload(out_key, up_key)
            out_bytes = da.download_scratch_object(out_key)
        else:
            da.finalize_upload(out_key, up_key)
            out_bytes = da.download_object(out_key)
        if not out_bytes:
            return (err_envelope(ErrorCode.WORKITEM_FAILED, "write produced 0-byte output.dwg",
                                 retryable=True, tool=name, version=tool_version),
                    DEFAULT_HTTP_STATUS[ErrorCode.WORKITEM_FAILED])

        # re-extract the new version's DWG for the intake cache
        fd, tmp = tempfile.mkstemp(suffix=".dwg")
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(out_bytes)
            intake = da.extract(tmp)
        finally:
            try:
                os.remove(tmp)
            except OSError:
                pass
        wi_id = status.get("id")
        # Everything fallible that is not publication belongs before the
        # immutable commit. Once new_v exists, retrying can repeat paid work.
        eng_s = da._engine_seconds(status)
        cost = None if eng_s is None else {
            "engine_seconds": eng_s,
            "usd_est": round(eng_s / 3600.0 * USD_PER_HR, 4)}
        if ledger_entry is not None and isinstance(cost, dict):
            ledger_entry["engine_seconds"] = cost["engine_seconds"]
            ledger_entry["usd_est"] = cost["usd_est"]

        with drawing_mutation_refusal_guard() as refusal:
            if refusal is not None:
                log_mutation_refused(LOGGER, refusal,
                                     surface="write_loop.live_write_commit")
                return (mutation_refusal_envelope(
                    refusal, error_code=ErrorCode.APS_UNAVAILABLE,
                    tool=name, version=tool_version,
                ), 503)
            new_v = _put_bytes_version(
                backend, tenant_id, drawing_id, out_bytes,
                parent_version=head_v,
                meta={"tool": name, "workitem_id": wi_id,
                      "note": "live write (output.dwg)"},
                holder=holder, fence=fence)
            new_version_readable = False
            try:
                publish_intake_cache(
                    backend, tenant_id, drawing_id, new_v, out_bytes, intake)
                read_intake(backend, tenant_id, drawing_id, new_v)
                new_version_readable = True
            except Exception:  # noqa: BLE001
                # The immutable version is already the head. Report that
                # committed truth as success and let the product enter its
                # recovery-only lock. A retry could repeat the paid WorkItem.
                new_version_readable = False

        result = {
            "new_version": {"drawing_id": drawing_id, "version": new_v, "parent": head_v},
            "new_version_readable": new_version_readable,
            "workitem_id": wi_id,
            "retired_probe_layer": "retired",
            "output_dwg_bytes": len(out_bytes),
        }
        env = ok_envelope(name, tool_version, result,
                          overlay=None,
                          timing_ms=int((time.perf_counter() - t0) * 1000),
                          cost=cost, degraded_mode=False)
        return env, 200
    except store.CheckoutDenied as exc:
        # BEFORE both handlers below. CheckoutDenied is deliberately not a
        # ValueError, but ordering it explicitly here keeps the 403 answer from
        # depending on that fact: publishing under another session's lock is an
        # authorization result, never a 400 bad-drawing or a 502 WorkItem fault.
        return _checkout_denied(exc, name, tool_version)
    except FileNotFoundError as exc:  # creds missing
        return (err_envelope(ErrorCode.APS_UNAVAILABLE, str(exc), retryable=False,
                             tool=name, version=tool_version),
                DEFAULT_HTTP_STATUS[ErrorCode.APS_UNAVAILABLE])
    except (KeyError, ValueError) as exc:
        # unknown drawing/BASE version (da/store.py resolve_version, or a missing
        # manifest key on a race) — a CLIENT input error, not a WorkItem failure.
        # MUST be caught here, before the broad Exception handler below, so an
        # unknown `version` surfaces as BAD_PARAMS/non-retryable (review 2026-07-22
        # finding: it was previously falling through to WORKITEM_FAILED/retryable,
        # i.e. an HTTP 502 for what is really a 400) — matches run_write_mock's own
        # (KeyError, ValueError) -> BAD_PARAMS surfacing exactly.
        return (err_envelope(ErrorCode.BAD_PARAMS, f"drawing/version unavailable: {exc}",
                             retryable=False, tool=name, version=tool_version),
                DEFAULT_HTTP_STATUS[ErrorCode.BAD_PARAMS])
    except Exception as exc:  # noqa: BLE001
        return (err_envelope(ErrorCode.WORKITEM_FAILED, f"{type(exc).__name__}: {exc}",
                             retryable=True, tool=name, version=tool_version),
                DEFAULT_HTTP_STATUS[ErrorCode.WORKITEM_FAILED])
    finally:
        # Best effort only. The dedicated transient bucket still expires a copy
        # if an immediate delete is interrupted.
        _cleanup_scratch_objects(da, scratch_keys)


class LiveMutationEffectMismatch(RuntimeError):
    pass


def _apply_plan_live(*, tenant_id: str, drawing_id: str, head_v: int,
                     vkey: str, execution_source: bytes,
                     bridged_legacy_bootstrap: bool, base_intake: Dict[str, Any],
                     canonical: Dict[str, Any], plan_bytes: bytes,
                     plan_digest: str, backend, da: Any, name: str,
                     tool_version: str, t0: float,
                     ledger_entry: Optional[Dict[str, Any]],
                     holder: Optional[str], fence: Optional[int], on_submitted,
                     source_ref: Optional[str], meta_note: str,
                     envelope: Dict[str, Any], result: Dict[str, Any],
                     provenance: Dict[str, Any], planner_ms: Optional[int],
                     drawing_fetch_ms: Optional[int],
                     scratch_keys) -> Tuple[Dict[str, Any], int]:
    """Apply one validated plan, verify its WorkItem output, and publish it."""
    import store
    import mutation_apply
    oracle_enabled = os.environ.get("LEAF_MUTATION_DXF_ORACLE") == "1"
    contract = int(plan_bytes.splitlines()[0].split(b"|")[1])
    if contract == 1:
        contract = 2
    if oracle_enabled and contract in (2, 3):
        contract = 4
    if contract in (3, 4):
        try:
            ready = mutation_apply.readiness(contract=contract).get("ready") is True
        except Exception:
            ready = False
        if not ready:
            return (err_envelope(
                ErrorCode.APS_UNAVAILABLE,
                f"mutation Activity not ready: contract v{contract} Activity is not provisioned",
                retryable=True, tool=name, version=tool_version,
            ), 503)
    output_inspection_ms = None
    version_write_ms = None
    publish_ms = None
    aps_timing = None
    ts = int(time.time())
    run_nonce = secrets.token_hex(8)
    if isinstance(backend, store.OSSBackend) and not bridged_legacy_bootstrap:
        in_url = da.signed_download_url(vkey)
    else:
        input_key = (
            da.ephemeral_input_key(
                f"{store.sanitize_id(drawing_id)}_v{head_v}_{run_nonce}.dwg",
                tenant_id=tenant_id, ts=ts,
            ) if hasattr(da, "ephemeral_input_key")
            else f"t/{store.sanitize_id(tenant_id)}/in/{ts}_"
                 f"{store.sanitize_id(drawing_id)}_v{head_v}_{run_nonce}.dwg"
        )
        _scratch_upload_bytes(da, input_key, execution_source, ".dwg")
        scratch_keys.append(input_key)
        in_url = _scratch_download_url(da, input_key)

    plan_key = (
        da.ephemeral_input_key(
            f"{store.sanitize_id(drawing_id)}_{run_nonce}_mutation-plan.txt",
            tenant_id=tenant_id, ts=ts,
        ) if hasattr(da, "ephemeral_input_key")
        else f"t/{store.sanitize_id(tenant_id)}/in/{ts}_"
             f"{store.sanitize_id(drawing_id)}_{run_nonce}_mutation-plan.txt"
    )
    _scratch_upload_bytes(da, plan_key, plan_bytes, ".txt")
    scratch_keys.append(plan_key)
    plan_url = _scratch_download_url(da, plan_key)

    output_name = f"{store.sanitize_id(drawing_id)}_write_{run_nonce}"
    out_key = (
        da.ephemeral_output_key(
            output_name, tenant_id=tenant_id, ts=ts, suffix=".dwg")
        if hasattr(da, "ephemeral_output_key")
        else f"t/{store.sanitize_id(tenant_id)}/out/{ts}_{output_name}.dwg"
    )
    scratch_keys.append(out_key)
    upload_key, out_url = _scratch_upload_url(da, out_key)
    intake_key = (
        da.ephemeral_output_key(
            f"{output_name}_intake", tenant_id=tenant_id, ts=ts,
            suffix=".txt")
        if hasattr(da, "ephemeral_output_key")
        else f"t/{store.sanitize_id(tenant_id)}/out/{ts}_{output_name}_intake.txt"
    )
    scratch_keys.append(intake_key)
    intake_upload_key, intake_url = _scratch_upload_url(da, intake_key)
    arguments = {
        "HostDwg": {"url": in_url, "verb": "get"},
        "Plan": {"url": plan_url, "verb": "get"},
        "Result": {"url": out_url, "verb": "put"},
        "Intake": {"url": intake_url, "verb": "put"},
    }
    oracle_outputs = {}
    if oracle_enabled:
        for artifact, suffix in (("BeforeDxf", "before"), ("AfterDxf", "after")):
            key = (
                da.ephemeral_output_key(
                    f"{output_name}_{suffix}", tenant_id=tenant_id, ts=ts,
                    suffix=".dxf")
                if hasattr(da, "ephemeral_output_key")
                else f"t/{store.sanitize_id(tenant_id)}/out/{ts}_{output_name}_{suffix}.dxf"
            )
            scratch_keys.append(key)
            token, url = _scratch_upload_url(da, key)
            oracle_outputs[artifact] = (key, token)
            arguments[artifact] = {"url": url, "verb": "put"}
    submit_kwargs: Dict[str, Any] = {
        "dry_run": False, "poll": True, "tenant_id": tenant_id,
    }
    if on_submitted is not None and _accepts_on_submitted(da.submit_workitem):
        submit_kwargs["on_submitted"] = on_submitted
    submitted_at = time.time()
    status = da.submit_workitem(
        da.activity_qualified(mutation_apply.CONTRACTS[contract].activity_id),
        arguments, **submit_kwargs)
    if hasattr(da, "_workitem_timing"):
        aps_timing = da._workitem_timing(
            status, submitted_at=submitted_at)
    if status.get("status") != "success":
        return (err_envelope(
            ErrorCode.WORKITEM_FAILED,
            "APS write WorkItem did not succeed", retryable=True,
            tool=name, version=tool_version,
        ), DEFAULT_HTTP_STATUS[ErrorCode.WORKITEM_FAILED])
    output_inspection_started = time.perf_counter()
    out_bytes = _scratch_download_bytes(da, out_key, upload_key)
    if not out_bytes:
        raise LiveMutationEffectMismatch("write produced 0-byte output.dwg")
    if not out_bytes.startswith(b"AC10"):
        raise LiveMutationEffectMismatch(
            "write produced an invalid output.dwg header")
    try:
        intake_bytes = _scratch_download_bytes(
            da, intake_key, intake_upload_key)
        if not intake_bytes:
            raise LiveMutationEffectMismatch(
                "write produced no output inspection intake")
        if len(intake_bytes) > MAX_OUTPUT_INTAKE_BYTES:
            raise LiveMutationEffectMismatch(
                "output inspection intake exceeds the size limit")
        from intake_parse import parse_text
        output_intake = parse_text(
            intake_bytes.decode("utf-8", "replace"), drawing_id)
    except ValueError as exc:
        raise LiveMutationEffectMismatch(
            "output inspection intake is malformed") from exc
    if not isinstance(output_intake, dict):
        raise LiveMutationEffectMismatch(
            "output inspection is not an intake object")
    if output_intake.get("parseErrors"):
        raise LiveMutationEffectMismatch(
            "output inspection intake contains malformed records")
    output_intake["dwg"] = drawing_id
    normalized_base = copy.deepcopy(base_intake)
    normalized_base["dwg"] = drawing_id
    # The console inspection reports vertices at the intake quantum.
    for entity in normalized_base.get("mleaders", []):
        entity.pop("arrow_tips", None)
    try:
        properties_note = verify_live_mutation_effects(normalized_base, output_intake, canonical)
    except ValueError as exc:
        raise LiveMutationEffectMismatch(str(exc)) from exc
    if properties_note:
        # w4g-7b-03s-c R3: the route's DXF preflight refuses on this same
        # note (server/routers/drawings.py); the live leg must fail closed
        # too rather than publish a version whose property effects were
        # never actually confirmed.
        raise LiveMutationEffectMismatch(properties_note)
    oracle_result = None
    if oracle_enabled:
        MutationScope, compare_scoped = _scope_oracle()
        artifacts = {}
        for artifact, (key, token) in oracle_outputs.items():
            try:
                raw = _scratch_download_bytes(da, key, token)
            except Exception as exc:
                raise LiveMutationEffectMismatch(
                    f"oracle {artifact} download failed") from exc
            if not raw:
                raise LiveMutationEffectMismatch(f"oracle {artifact} is missing or empty")
            if not isinstance(raw, (bytes, bytearray)):
                raise LiveMutationEffectMismatch(f"oracle {artifact} is not DXF bytes")
            if len(raw) > MAX_ORACLE_DXF_BYTES:
                raise LiveMutationEffectMismatch(f"oracle {artifact} exceeds the size limit")
            artifacts[artifact] = raw
        declared_scope = mutation_scope(canonical, base_intake)
        scope = MutationScope.from_iterables(
            touched=declared_scope["touched"],
            removed=declared_scope["removed"],
            added_layers=declared_scope["added_layers"],
            changed_blocks=declared_scope["changed_blocks"],
        )
        try:
            verdict = compare_scoped(
                artifacts["BeforeDxf"], artifacts["AfterDxf"], scope,
                source_name=drawing_id)
        except ValueError as exc:
            raise LiveMutationEffectMismatch("oracle DXF artifacts are malformed") from exc
        if not verdict["ok"]:
            reasons = [key for key in (
                "untouched_changed", "unexpected_removed", "unexpected_added",
                "expected_removed_missing", "unexpected_blocks_changed",
                "expected_blocks_missing", "handleless_changed", "unsupported_changed",
            ) if verdict.get(key)]
            raise LiveMutationEffectMismatch(
                "oracle mismatch: " + (", ".join(reasons) or "ok=false"))
        oracle_result = {
            "ok": True, "untouched_total": verdict["untouched_total"],
            "touched_changed": len(verdict["touched_changed"]),
        }
    output_inspection_ms = int(
        (time.perf_counter() - output_inspection_started) * 1000)

    engine_seconds = da._engine_seconds(status)
    cost = None if engine_seconds is None else {
        "engine_seconds": engine_seconds,
        "usd_est": round(engine_seconds / 3600.0 * USD_PER_HR, 4),
    }
    if ledger_entry is not None and isinstance(cost, dict):
        ledger_entry.update(cost)
    with drawing_mutation_refusal_guard() as refusal:
        if refusal is not None:
            log_mutation_refused(LOGGER, refusal,
                                 surface="write_loop.plan_live_commit")
            return (mutation_refusal_envelope(
                refusal, error_code=ErrorCode.APS_UNAVAILABLE,
                tool=name, version=tool_version,
            ), 503)
        version_write_started = time.perf_counter()
        new_v = _put_bytes_version(
            backend, tenant_id, drawing_id, out_bytes,
            parent_version=head_v,
            meta={"tool": name, "workitem_id": status.get("id"),
                  "plan_sha256": plan_digest,
                  "source_ref": source_ref,
                  "note": meta_note},
            holder=holder, fence=fence, require_parent_is_head=True,
            mutation_plan_bytes=plan_bytes,
        )
        version_write_ms = int(
            (time.perf_counter() - version_write_started) * 1000)
        readable = False
        publish_started = time.perf_counter()
        try:
            publish_intake_cache(
                backend, tenant_id, drawing_id, new_v, out_bytes, output_intake)
            read_intake(backend, tenant_id, drawing_id, new_v)
            readable = True
        except Exception:  # noqa: BLE001
            readable = False
        publish_ms = int((time.perf_counter() - publish_started) * 1000)

    result.update({
        "new_version": {
            "drawing_id": drawing_id, "version": new_v, "parent": head_v,
        },
        "new_version_readable": readable,
        "workitem_id": status.get("id"),
        "output_dwg_bytes": len(out_bytes),
    })
    if oracle_result is not None:
        result["oracle"] = oracle_result
    envelope["result"] = result
    envelope["cost"] = cost
    total_ms = int((time.perf_counter() - t0) * 1000)
    envelope["timing_ms"] = total_ms
    aps_spans = (
        aps_timing.get("spans_ms", {})
        if isinstance(aps_timing, dict) else {}
    )
    cad_spans = {
        "planner": planner_ms,
        "submit": aps_spans.get("submit"),
        "queue": aps_spans.get("queue"),
        "task_start": aps_spans.get("task_start"),
        "image_pull": None,
        "drawing_fetch": drawing_fetch_ms,
        "engine": aps_spans.get("engine"),
        "output_upload": aps_spans.get("output_upload"),
        "output_inspection": output_inspection_ms,
        "version_write": version_write_ms,
        "publish": publish_ms,
        "client_delivery": None,
    }
    provenance["cad_timing"] = {
        "contract": "leaf.cad-timing.v1",
        "total_ms": total_ms,
        "spans_ms": cad_spans,
        "provider_accounted_ms": (
            aps_timing.get("accounted_ms")
            if isinstance(aps_timing, dict) else None
        ),
        "unavailable_spans": [
            name for name, duration in cad_spans.items()
            if duration is None
        ],
    }
    envelope["degraded_mode"] = False
    return envelope, 200


def apply_client_delivery(cad_timing, finished_at, delivered_at) -> dict:
    """Add first-delivery timing to a served copy of an execution-time record."""
    result = copy.deepcopy(cad_timing) if isinstance(cad_timing, dict) else {}
    if (result.get("contract") != "leaf.cad-timing.v1"
            or not isinstance(result.get("spans_ms"), dict)):
        return result
    if any(isinstance(value, bool) or not isinstance(value, (int, float))
           or not math.isfinite(value) for value in (finished_at, delivered_at)):
        return result
    if delivered_at < finished_at:
        return result
    spans = result["spans_ms"]
    spans["client_delivery"] = int(round((delivered_at - finished_at) * 1000))
    result["unavailable_spans"] = [name for name, value in spans.items() if value is None]
    return result


def run_write_live(tool: Dict[str, Any], params: Dict[str, Any], tenant_id: str, *,
                   backend, da: Any, t0: float, run_tool_dynamic_fn=None,
                   ledger_entry: Optional[Dict[str, Any]] = None,
                   version="head", holder: Optional[str] = None,
                   fence: Optional[int] = None,
                   on_submitted=None, entity_scope=None, integration_context=None) -> Tuple[Dict[str, Any], int]:
    """Execute an authored planner, then apply its validated data plan in APS."""
    import store
    holder = _named_or_anonymous(store, holder)
    name = tool.get("name")
    tool_version = tool.get("version", "1.0.0")
    drawing_id = _drawing_id(params)
    scratch_keys = []
    timing_started = time.perf_counter()
    drawing_fetch_started = timing_started
    drawing_fetch_ms = None
    planner_ms = None
    try:
        try:
            store.load_manifest(backend, tenant_id, drawing_id)
        except KeyError:
            return (err_envelope(
                ErrorCode.BAD_PARAMS,
                f"drawing not in store: {tenant_id}/{drawing_id} "
                f"(ingest it before a live write)", retryable=False,
                tool=name, version=tool_version,
            ), DEFAULT_HTTP_STATUS[ErrorCode.BAD_PARAMS])

        import guest_uploads
        marker = guest_uploads.read_marker(backend, tenant_id, drawing_id)
        if (marker is None and guest_uploads.upload_store_mode() == "legacy"
                and backend.exists(upload_marker_key(tenant_id, drawing_id))):
            marker = {}
        if marker is not None:
            source_ext = str(marker.get("source_ext") or "")
            if not source_ext:
                source_ext = os.path.splitext(
                    str(marker.get("filename") or ""))[1].lower()
            if source_ext != ".dwg":
                return (err_envelope(
                    ErrorCode.BAD_PARAMS,
                    f"live writes need a DWG source; drawing {drawing_id!r} was "
                    f"uploaded as {source_ext or 'an unknown format'}",
                    retryable=False, tool=name, version=tool_version,
                ), DEFAULT_HTTP_STATUS[ErrorCode.BAD_PARAMS])

        # Both controls precede tenant execution and every APS-capable call.
        # ONE read decides and reports.
        live_refusal = drawing_mutations_refusal()
        if live_refusal is not None:
            log_mutation_refused(LOGGER, live_refusal,
                                 surface="write_loop.live_write")
            return (mutation_refusal_envelope(
                live_refusal, error_code=ErrorCode.APS_UNAVAILABLE,
                tool=name, version=tool_version,
            ), 503)
        store.authorize_checkout(backend, tenant_id, drawing_id, holder, fence)

        head_v, vkey = store.resolve_version(
            backend, tenant_id, drawing_id, version)
        base_v, base_intake = read_intake(
            backend, tenant_id, drawing_id, head_v)
        if base_v != head_v:
            raise ValueError("base intake resolved to a different version")
        stored_source = backend.get(vkey)
        if entity_scope is not None:
            current_head, _ = store.resolve_version(backend, tenant_id, drawing_id, "head")
            containment.check_parent(
                entity_scope, drawing_id=drawing_id, version=head_v,
                head_version=current_head, stored_source=stored_source)
        execution_source, bridged_legacy_bootstrap = (
            _live_execution_source_bytes(stored_source))
        base_sha = hashlib.sha256(execution_source).hexdigest()
        drawing_fetch_ms = int(
            (time.perf_counter() - drawing_fetch_started) * 1000)

        if run_tool_dynamic_fn is None:
            raise ValueError("live authored write requires a sandboxed planner")
        # Version-row provenance is measured HERE, by this process, over the
        # published tool body it holds for the tool id, and BEFORE the planner
        # runs so the digest names the body the sandbox is about to be fed.
        # `_server_held_source_ref` says why the envelope is never the source.
        import tool_loader
        server_source_sha256 = tool_loader.published_tool_source_sha256(
            tool, tenant_id)
        planner_started = time.perf_counter()
        planner_env = run_tool_dynamic_fn(
            tool, base_intake, dict(params or {}), aps_live=False, da=None,
            t0=t0, tenant_id=tenant_id,
            **({"integration_context": integration_context}
               if integration_context is not None else {}),
        )
        from integration_runtime import Pause
        if isinstance(planner_env, Pause):
            return planner_env, 202
        planner_ms = int((time.perf_counter() - planner_started) * 1000)
        if not isinstance(planner_env, dict) or not planner_env.get("ok"):
            if isinstance(planner_env, dict):
                return planner_env, _status_for(planner_env)
            return (err_envelope(
                ErrorCode.INTERNAL, "authored planner returned no envelope",
                retryable=False, tool=name, version=tool_version,
            ), DEFAULT_HTTP_STATUS[ErrorCode.INTERNAL])
        provenance = planner_env.get("execution_provenance")
        if not isinstance(provenance, dict):
            provenance = {}
            planner_env["execution_provenance"] = provenance
        if _protected_live_posture() and not _valid_microvm_provenance(provenance):
            return (err_envelope(
                ErrorCode.INTERNAL,
                "protected live write requires successful E2B microvm provenance",
                retryable=False, tool=name, version=tool_version,
            ), DEFAULT_HTTP_STATUS[ErrorCode.INTERNAL])
        planner_result = planner_env.get("result")
        if not isinstance(planner_result, dict):
            raise ValueError("authored planner result must be an object")
        canonical = validate_mutations(
            base_intake, planner_result.get("mutations"),
            allow_transforms=True, allow_xdata=False,
        )
        if entity_scope is not None:
            containment.check_plan(entity_scope, canonical)
        # Planar lowering happens during emission, still before any APS call.
        plan_bytes = emit_plan(
            canonical, base_sha256=base_sha, base_intake=base_intake)
        plan_digest = plan_sha256(plan_bytes)
        tool_definition = {
            key: value for key, value in tool.items()
            if key not in {"catalog_digest", "tool_manifest_sha256"}
        }
        tool_digest = hashlib.sha256(
            canonical_json_bytes(tool_definition)).hexdigest()
        binding = {
            "drawing_id": drawing_id,
            "base_version": head_v,
            "base_source_sha256": base_sha,
            "tool_manifest_sha256": tool_digest,
            # Server-measured over the published body (above); the planner's
            # own claim about its source is not a binding fact and is not
            # recorded anywhere.
            "tool_source_sha256": server_source_sha256,
            "plan_sha256": plan_digest,
        }
        planner_result["mutations"] = canonical
        planner_result["mutation_binding"] = binding
        if params.get("dry_run") is True:
            planner_result["dry_run"] = True
            planner_env["result"] = planner_result
            return planner_env, 200

        if entity_scope is not None:
            raise containment.uncheckable()

        # SERVER-HELD OR ABSENT, on every tier. The stamp is the digest
        # this process measured over the published tool body it resolved
        # for the tool id before the planner ran; the planner envelope is
        # never the source. On the in-process and `subprocess` sandbox
        # tiers (LEAF_SANDBOX != e2b-microvm, which broker.py permits for
        # tenant-authored tools outside production) `execution_provenance`
        # is whatever the tool body chose to say, since tool_loader adopts
        # a tool's own {ok, result} return whole, so a forged 64-hex digest
        # there must never reach the version chain. A verified microvm
        # receipt, where one exists, is only cross-checked against the
        # server's digest; a mismatch withholds the stamp with a warning.
        # Null reads as "provenance not established", never as a forged
        # authorship claim.
        source_ref = _server_held_source_ref(
            server_source_sha256, provenance, tool=name)
        return _apply_plan_live(
            tenant_id=tenant_id, drawing_id=drawing_id, head_v=head_v, vkey=vkey,
            execution_source=execution_source,
            bridged_legacy_bootstrap=bridged_legacy_bootstrap,
            base_intake=base_intake, canonical=canonical, plan_bytes=plan_bytes,
            plan_digest=plan_digest, backend=backend, da=da, name=name,
            tool_version=tool_version, t0=t0, ledger_entry=ledger_entry,
            holder=holder, fence=fence, on_submitted=on_submitted,
            source_ref=source_ref, meta_note="live authored mutation plan",
            envelope=planner_env, result=planner_result, provenance=provenance,
            planner_ms=planner_ms, drawing_fetch_ms=drawing_fetch_ms,
            scratch_keys=scratch_keys,
        )
    except store.CheckoutDenied as exc:
        return _checkout_denied(exc, name, tool_version)
    except ProofStateUnreadable as exc:
        return (err_envelope(ErrorCode.INTERNAL, str(exc), retryable=True,
                             tool=name, version=tool_version), 503)
    except LiveMutationEffectMismatch as exc:
        return (err_envelope(
            ErrorCode.WORKITEM_FAILED, str(exc), retryable=False,
            tool=name, version=tool_version,
        ), DEFAULT_HTTP_STATUS[ErrorCode.WORKITEM_FAILED])
    except FileNotFoundError as exc:
        return (err_envelope(ErrorCode.APS_UNAVAILABLE, str(exc), retryable=False,
                             tool=name, version=tool_version),
                DEFAULT_HTTP_STATUS[ErrorCode.APS_UNAVAILABLE])
    except (KeyError, ValueError) as exc:
        return (err_envelope(
            ErrorCode.BAD_PARAMS, f"drawing/mutation unavailable: {exc}",
            retryable=False, tool=name, version=tool_version,
        ), DEFAULT_HTTP_STATUS[ErrorCode.BAD_PARAMS])
    except Exception as exc:  # noqa: BLE001
        if entity_scope is not None and isinstance(exc, containment.ContainmentRefusal):
            return containment.refusal_envelope(exc, tool=name, version=tool_version)
        # Transport exceptions can contain signed APS or object-store URLs.
        # Keep their text out of the client envelope. The exception class is
        # enough to group the failure without persisting credential-shaped data.
        LOGGER.error("live authored write failed: %s", type(exc).__name__)
        return (err_envelope(
            ErrorCode.WORKITEM_FAILED, "live drawing mutation failed",
            retryable=True, tool=name, version=tool_version,
        ), DEFAULT_HTTP_STATUS[ErrorCode.WORKITEM_FAILED])
    finally:
        _cleanup_scratch_objects(da, scratch_keys)


def run_data_plan_live(plan: Dict[str, Any], tenant_id: str, *, backend, da: Any,
                       t0: float, ledger_entry: Optional[Dict[str, Any]] = None,
                       holder: Optional[str] = None, fence: Optional[int] = None,
                       on_submitted=None) -> Tuple[Dict[str, Any], int]:
    """Apply a browser's validated DATA plan without running caller code.

    Only the broker's plan endpoint may reach this entrypoint, never a tool
    record. No planner or sandbox runs, so the protected-posture microvm
    check does not apply. This process builds provenance from the revalidated
    plan and its parent, never from caller-supplied provenance.
    """
    import store
    holder = _named_or_anonymous(store, holder)
    name = DATA_PLAN_TOOL_NAME
    tool_version = DATA_PLAN_TOOL_VERSION
    scratch_keys = []
    drawing_fetch_started = time.perf_counter()
    try:
        if da is None:
            return (err_envelope(
                ErrorCode.APS_UNAVAILABLE,
                "a live browser edit needs the APS client; there is no "
                "degraded writer for a data plan",
                retryable=True, tool=name, version=tool_version,
            ), 503)
        if not isinstance(plan, dict):
            raise ValueError("data plan must be an object")
        drawing_id = plan.get("drawing_id")
        if not isinstance(drawing_id, str) or not drawing_id.strip():
            raise ValueError("data plan drawing_id must be a nonempty string")
        parent_version = plan.get("parent_version")
        if type(parent_version) is not int or parent_version < 1:
            raise ValueError("data plan parent_version must be a positive integer")
        if not isinstance(plan.get("mutations"), dict):
            raise ValueError("data plan mutations must be an object")
        for field in ("plan_sha256", "source_sha256"):
            digest = plan.get(field)
            if (not isinstance(digest, str)
                    or re.fullmatch(r"[0-9a-fA-F]{64}", digest) is None):
                raise ValueError(f"data plan {field} must be a 64-hex digest")

        try:
            store.load_manifest(backend, tenant_id, drawing_id)
        except KeyError:
            return (err_envelope(
                ErrorCode.BAD_PARAMS,
                f"drawing not in store: {tenant_id}/{drawing_id} "
                f"(ingest it before a live write)", retryable=False,
                tool=name, version=tool_version,
            ), DEFAULT_HTTP_STATUS[ErrorCode.BAD_PARAMS])

        import guest_uploads
        marker = guest_uploads.read_marker(backend, tenant_id, drawing_id)
        if (marker is None and guest_uploads.upload_store_mode() == "legacy"
                and backend.exists(upload_marker_key(tenant_id, drawing_id))):
            marker = {}
        if marker is not None:
            source_ext = str(marker.get("source_ext") or "")
            if not source_ext:
                source_ext = os.path.splitext(
                    str(marker.get("filename") or ""))[1].lower()
            if source_ext != ".dwg":
                return (err_envelope(
                    ErrorCode.BAD_PARAMS,
                    f"live writes need a DWG source; drawing {drawing_id!r} was "
                    f"uploaded as {source_ext or 'an unknown format'}",
                    retryable=False, tool=name, version=tool_version,
                ), DEFAULT_HTTP_STATUS[ErrorCode.BAD_PARAMS])

        # ONE read decides and reports.
        plan_refusal = drawing_mutations_refusal()
        if plan_refusal is not None:
            log_mutation_refused(LOGGER, plan_refusal,
                                 surface="write_loop.data_plan_live")
            return (mutation_refusal_envelope(
                plan_refusal, error_code=ErrorCode.APS_UNAVAILABLE,
                tool=name, version=tool_version,
            ), 503)
        store.authorize_checkout(backend, tenant_id, drawing_id, holder, fence)

        head_v, vkey = store.resolve_version(
            backend, tenant_id, drawing_id, "head")
        if int(head_v) != int(parent_version):
            return (err_envelope(
                ErrorCode.BAD_PARAMS,
                f"stale parent: the drawing head is now v{head_v} and the plan "
                f"was computed against v{parent_version}; reopen the drawing "
                "and save again",
                retryable=True, tool=name, version=tool_version,
            ), 409)
        base_v, base_intake = read_intake(
            backend, tenant_id, drawing_id, head_v)
        if base_v != head_v:
            raise ValueError("base intake resolved to a different version")
        stored_source = backend.get(vkey)
        execution_source, bridged_legacy_bootstrap = (
            _live_execution_source_bytes(stored_source))
        base_sha = hashlib.sha256(execution_source).hexdigest()
        drawing_fetch_ms = int(
            (time.perf_counter() - drawing_fetch_started) * 1000)

        try:
            canonical = validate_mutations(
                base_intake, plan["mutations"],
                allow_transforms=True, allow_xdata=False,
            )
            plan_bytes = emit_plan(
                canonical, base_sha256=base_sha, base_intake=base_intake)
        except ValueError as exc:
            return (err_envelope(
                ErrorCode.BAD_PARAMS, f"the edit plan was refused: {exc}",
                retryable=False, tool=name, version=tool_version,
            ), 422)
        plan_digest = plan_sha256(plan_bytes)
        if plan_digest != plan["plan_sha256"]:
            return (err_envelope(
                ErrorCode.BAD_PARAMS,
                "the plan re-emitted against its parent no longer matches "
                "the submitted plan digest",
                retryable=False, tool=name, version=tool_version,
            ), 422)

        binding = {
            "drawing_id": drawing_id,
            "base_version": head_v,
            "base_source_sha256": base_sha,
            "plan_sha256": plan_digest,
            "source_sha256": plan["source_sha256"],
        }
        provenance = {
            "contract": DATA_PLAN_PROVENANCE_CONTRACT,
            "isolation": "none-needed",
            **binding,
        }
        result = {
            "mutations": canonical,
            "mutation_binding": binding,
            "commit": "dwg-plan",
            "plan_sha256": plan_digest,
            "source_sha256": plan["source_sha256"],
        }
        envelope = ok_envelope(
            tool=name, version=tool_version, result=result, overlay=None,
            timing_ms=0, cost=None)
        envelope["execution_provenance"] = provenance
        return _apply_plan_live(
            tenant_id=tenant_id, drawing_id=drawing_id, head_v=head_v, vkey=vkey,
            execution_source=execution_source,
            bridged_legacy_bootstrap=bridged_legacy_bootstrap,
            base_intake=base_intake, canonical=canonical, plan_bytes=plan_bytes,
            plan_digest=plan_digest, backend=backend, da=da, name=name,
            tool_version=tool_version, t0=t0, ledger_entry=ledger_entry,
            holder=holder, fence=fence, on_submitted=on_submitted,
            source_ref=None, meta_note="live browser edit plan",
            envelope=envelope, result=result, provenance=provenance,
            planner_ms=None, drawing_fetch_ms=drawing_fetch_ms,
            scratch_keys=scratch_keys,
        )
    except store.CheckoutDenied as exc:
        return _checkout_denied(exc, name, tool_version)
    except ProofStateUnreadable as exc:
        return (err_envelope(ErrorCode.INTERNAL, str(exc), retryable=True,
                             tool=name, version=tool_version), 503)
    except LiveMutationEffectMismatch as exc:
        return (err_envelope(
            ErrorCode.WORKITEM_FAILED, str(exc), retryable=False,
            tool=name, version=tool_version,
        ), DEFAULT_HTTP_STATUS[ErrorCode.WORKITEM_FAILED])
    except FileNotFoundError as exc:
        return (err_envelope(ErrorCode.APS_UNAVAILABLE, str(exc), retryable=False,
                             tool=name, version=tool_version),
                DEFAULT_HTTP_STATUS[ErrorCode.APS_UNAVAILABLE])
    except (KeyError, ValueError) as exc:
        return (err_envelope(
            ErrorCode.BAD_PARAMS, f"drawing/mutation unavailable: {exc}",
            retryable=False, tool=name, version=tool_version,
        ), DEFAULT_HTTP_STATUS[ErrorCode.BAD_PARAMS])
    except Exception as exc:  # noqa: BLE001
        # Transport exceptions can contain signed APS or object-store URLs.
        # Keep their text out of the client envelope. The exception class is
        # enough to group the failure without persisting credential-shaped data.
        LOGGER.error("live data plan write failed: %s", type(exc).__name__)
        return (err_envelope(
            ErrorCode.WORKITEM_FAILED, "live drawing mutation failed",
            retryable=True, tool=name, version=tool_version,
        ), DEFAULT_HTTP_STATUS[ErrorCode.WORKITEM_FAILED])
    finally:
        _cleanup_scratch_objects(da, scratch_keys)

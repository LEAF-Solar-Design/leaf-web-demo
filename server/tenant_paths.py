"""
Tenant -> mushy-repo directory resolution, SHARED by deps.py (the catalog fold)
and tool_loader.py (entry resolution) so both agree, byte-for-byte, on where a
given tenant's repo lives.

Wave 4 (multi-tenant Build lane): a tenant's authored tools live in their OWN
mushy repo at ``$LEAF_TENANTS_DIR/<tenant_id>``. ``$LEAF_TENANT_REPO`` is kept as
a BACK-COMPAT override for the demo tenant only (the proven wave-3 single-tenant
loop set exactly that env). Both envs are read at CALL time so a subprocess/test
override applies.

OFF-BY-DEFAULT invariant: with NEITHER env set this returns ``None`` (no tenant
fold, no tenant entry resolution), so a demo with neither knob is BYTE-IDENTICAL
to the pre-wave-4 world. The ``C:/tmp/leaf-tenants`` default lives ONLY in the TS
harness provider (which provisions repos), never here — so the Python fold never
silently activates just because that directory happens to exist on disk.

PATH SAFETY: a tenant_id is treated as a single path component. Anything that
looks like traversal or contains a separator resolves to ``None`` (no repo) so a
crafted tenant_id can never escape ``$LEAF_TENANTS_DIR``.
"""
from __future__ import annotations

import os
import re
import sys
from pathlib import Path
from typing import Optional

from customization_flags import RolloutMode, enabled, mode
from tenant_id_validator import is_valid_tenant_id  # F13: the ONE shared reject-don't-collapse rule

# The generic env-resolution core moved to the vendored mushy-code library
# (mushy-code extraction, 2026-08-06). This module keeps the platform-specific
# authority layering (effective-pin override, rollout flags) and injects the
# F13 validator + historical LEAF_* env names into the generic resolver.
from _vendor.mushy_fold.paths import (
    resolve_consumer_repo_dir as _resolve_consumer_repo_dir,
    safe_component as _generic_safe_component,
)

DEFAULT_TENANT = "demo-tenant"


def _safe_component(tenant_id: str) -> Optional[str]:
    """Return tenant_id iff it is a single, traversal-free component that also matches
    the ONE shared tenant-id rule (server/tenant_id_validator, security-audit F13), else None.

    Previously permitted ``.`` / ``_`` / unicode, DISAGREEING with da/store.py's
    (then-collapsing) ``sanitize_id`` — a distinct tenant differing only in those
    chars could resolve to its own repo dir here yet COLLIDE with another tenant on a
    single store key. Now both accept exactly the same charset (``[a-z0-9_-]``).
    """
    tid = "" if tenant_id is None else str(tenant_id)
    if _generic_safe_component(tid, validator=is_valid_tenant_id) is None:
        return None
    # Inline LITERAL restatement of tenant_id_validator.TENANT_ID_PATTERN
    # (pinned equal by server/tests/test_codeql_barrier_literals.py): the
    # generic check above already decided, but only a literal fullmatch is a
    # taint barrier static analysis can prove for the path built from this.
    m = re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,62}", tid)
    if m is None:
        return None
    return str(m.group(0))


def resolve_tenant_repo_dir(tenant_id: Optional[str]) -> Optional[Path]:
    """Resolve a tenant to its mushy-repo checkout root, or None (fold/resolution off).

    Two modes, chosen by which env is set:

      * MULTI-TENANT (``$LEAF_TENANTS_DIR`` set) -> per-tenant dir ``<base>/<tenant_id>``
        (path-safe). ``$LEAF_TENANT_REPO`` additionally OVERRIDES the demo tenant to a
        specific path. This is the wave-4 isolation mode: tenant A and tenant B resolve
        to DIFFERENT dirs, so their authored tools never mingle.
      * LEGACY SINGLE-REPO (only ``$LEAF_TENANT_REPO`` set) -> that ONE repo serves EVERY
        tenant (the proven wave-3 single-tenant demo — one repo, one grant). No isolation
        by design; this is the demo/back-compat mode.
      * NEITHER set -> None (fold + entry resolution OFF; byte-identical to pre-wave-3).

    A ``None``/empty tenant_id is treated as the demo tenant (legacy no-tenant calls).
    """
    tid = str(tenant_id).strip() if tenant_id is not None else ""
    if not tid:
        tid = DEFAULT_TENANT
    comp = _safe_component(tid)
    if comp is None:
        return None
    tid = comp

    # Fast-path when customization_service is not yet imported, both R5/R6 rollout
    # flags are globally off, the store mode is sqlite, and no customization DB
    # file exists on disk: effective_catalog_pin(tid) is guaranteed to return None,
    # avoiding importing customization_service/psycopg/deps on offline CLI paths.
    if (
        "customization_service" not in sys.modules
        and mode("LEAF_CUSTOMIZATION_R5_MODE") is RolloutMode.OFF
        and mode("LEAF_CUSTOMIZATION_R6_MODE") is RolloutMode.OFF
        and os.environ.get("LEAF_CUSTOMIZATION_STORE", "sqlite").strip().lower() == "sqlite"
    ):
        raw_db = os.environ.get("LEAF_CUSTOMIZATION_DB", "").strip()
        db_path = Path(raw_db) if raw_db else (Path(__file__).resolve().parent / "customization.db")
        if not db_path.exists():
            return _resolve_consumer_repo_dir(
                tid,
                consumers_dir_env="LEAF_TENANTS_DIR",
                single_repo_env="LEAF_TENANT_REPO",
                default_consumer=DEFAULT_TENANT,
                validator=is_valid_tenant_id,
            )

    # An effective pin, when present, is the only runtime authority. Imports
    # are lazy to avoid a dependency cycle during startup. Once customization
    # rollout is enabled, a tenant without a first published pin receives only
    # the shared catalog. It must never fall through to a mutable checkout.
    from customization_service import effective_catalog_dir, effective_catalog_pin
    if effective_catalog_pin(tid) is not None:
        return effective_catalog_dir(tid)
    if enabled(5, tid) or enabled(6, tid):
        return None

    # Generic core (vendored mushy-fold): multi-tenant / legacy-single-repo /
    # off-by-default env resolution, read at CALL time, with the F13 validator
    # and this repo's historical env names injected.
    return _resolve_consumer_repo_dir(
        tid,
        consumers_dir_env="LEAF_TENANTS_DIR",
        single_repo_env="LEAF_TENANT_REPO",
        default_consumer=DEFAULT_TENANT,
        validator=is_valid_tenant_id,
    )

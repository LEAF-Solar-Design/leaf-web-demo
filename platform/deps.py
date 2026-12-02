"""FastAPI dependencies — org resolution (the tenant boundary at the edge).

TWO behaviors, selected by ``LEAF_AUTH_LIVE`` (read at call time, default off) —
the SAME env toggle the server uses (server/deps.py ``auth_live``):

  OFF (default) -> DEV SEAM: the caller's org is the client-supplied ``X-Org-Id``
      header (documented demo behavior). Byte-identical to the pre-hardening stub.

  ON  (=1)      -> the caller's org is derived from the VERIFIED Auth0 RS256
      session (server/auth.py's RS256-pinned verifier), NOT the header. A
      client-supplied ``X-Org-Id`` is IGNORED, so it can never name another
      tenant's org (F6). No/invalid token -> 401; a verified subject without an
      active durable binding -> 403. Org claims grant no platform membership.

Isolating that swap here keeps store.py and api.py org-scoped by construction.
"""
from __future__ import annotations

import importlib.util
import os
import sys
import uuid
from pathlib import Path
from typing import Any, NamedTuple, Optional

from fastapi import Header, HTTPException, Request, status

# --------------------------------------------------------------------------- #
# live-auth wiring — reuse server/auth.py's RS256-pinned Auth0 verifier
# --------------------------------------------------------------------------- #
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
_SERVER_AUTH_FILE = _PROJECT_ROOT / "server" / "auth.py"


# Spellings of LEAF_AUTH_LIVE that mean "authentication is ON". MUST stay
# byte-identical to server/deps.py `_AUTH_LIVE_ON` (a name-collision minefield —
# ``import deps`` here could resolve to this very module or server/deps.py
# depending on sys.path, so the set is mirrored instead of imported; a drift
# guard in server/tests/test_hardening_1c.py compares the two). An exact-"1"
# copy here once meant `LEAF_AUTH_LIVE=true` secured the server while this
# tenant boundary kept trusting the caller-supplied ``X-Org-Id`` header.
_AUTH_LIVE_ON = frozenset({"1", "true", "yes", "on"})


def auth_live() -> bool:
    """``LEAF_AUTH_LIVE`` gate (the SAME env the server reads). Read at call time
    so a single process can be toggled in tests and subprocess env overrides
    apply."""
    return os.environ.get("LEAF_AUTH_LIVE", "0").strip().lower() in _AUTH_LIVE_ON


def _server_auth():
    """Load server/auth.py (the held-solid RS256 verifier) by explicit file path.

    Loaded lazily via importlib so (a) PyJWT is only required when auth is
    actually live — matching server/deps.py's import discipline — and (b) we
    neither pollute sys.path nor risk re-shadowing the stdlib ``platform`` module
    that platform/tests/conftest.py works hard to defend. Cached in sys.modules.
    """
    mod = sys.modules.get("leaf_server_auth")
    if mod is not None:
        return mod
    spec = importlib.util.spec_from_file_location("leaf_server_auth", _SERVER_AUTH_FILE)
    if spec is None or spec.loader is None:  # pragma: no cover - defensive
        raise HTTPException(status_code=500, detail="auth module unavailable")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    sys.modules["leaf_server_auth"] = mod
    return mod


def _verified_identity(authorization: Optional[str]) -> Any:
    """Derive the canonical org UUID from a verified subject binding.

    Verify the token (401 on absent/invalid token), then resolve its subject's
    active durable binding. An unbound subject is refused with 403. An org
    claim neither grants membership nor overrides the durable binding.
    """
    auth = _server_auth()
    payload = auth.verify_platform_token(authorization)   # -> 401 on bad/absent token
    subject = payload.get("sub")
    if not subject:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="token verified but carries no external subject",
        )
    from .store import resolve_active_identity_binding
    binding = resolve_active_identity_binding("auth0", str(subject))
    if binding is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="verified subject has no active platform identity binding",
        )
    return binding


def _verified_org(authorization: Optional[str]) -> uuid.UUID:
    return _verified_identity(authorization).platform_tenant_id


def get_verified_external_identity(
    authorization: str | None = Header(default=None),
    x_demo_session: str | None = Header(default=None),
    request: Request = None,
) -> tuple[str, str]:
    """Verify a platform JWT without requiring membership, only for invite accept.

    Always verifies, including auth-off development; headers cannot invent subjects.
    """
    _check_demo(x_demo_session, authorization, request, deny=True)
    payload = _server_auth().verify_platform_token(authorization)
    subject = payload.get("sub")
    if not subject:
        raise HTTPException(status_code=403, detail="token verified but carries no external subject")
    return "auth0", str(subject)


def _demo_sessions():
    """Load the ONE shared resolver without a platform/server deps collision."""
    module = sys.modules.get("demo_sessions")
    if module is None:
        spec = importlib.util.spec_from_file_location(
            "demo_sessions", _PROJECT_ROOT / "server" / "demo_sessions.py")
        if spec is None or spec.loader is None:
            raise HTTPException(503, "demo resolver unavailable")
        module = importlib.util.module_from_spec(spec)
        sys.modules["demo_sessions"] = module
        spec.loader.exec_module(module)
    return module


def resolve_demo_org(token: str) -> uuid.UUID:
    """Identity only: no binding is invented, and no route is admitted."""
    record = _demo_sessions().resolve_demo_session(auth_live=auth_live(), demo=token)
    return uuid.UUID(str(record.org_id))


def _check_demo(x_demo_session, authorization, request, *, deny=False):
    # Precedence is defined and implemented in server/demo_sessions.py:
    # auth-off rejects demo; dispatch rejects demo; ANY Authorization selects
    # Bearer only; guest+demo is 400; only demo alone resolves demo identity.
    demo = x_demo_session if isinstance(x_demo_session, str) else None
    authorization = authorization if isinstance(authorization, str) else None
    guest = dispatch = None
    if request is not None:
        demo = request.headers.get("x-demo-session", demo)
        authorization = request.headers.get("authorization", authorization)
        guest = request.headers.get("x-guest-session")
        dispatch = request.headers.get("x-dispatch-secret")
    if demo is None:
        return None
    module = _demo_sessions()
    record = module.resolve_demo_session(
        auth_live=auth_live(), demo=demo, authorization=authorization,
        guest=guest, dispatch_leg=dispatch is not None)
    if record is not None:
        if deny:
            raise HTTPException(403, "demo sessions have no platform binding or write authority")
        if request is not None:
            module.require_demo_route(request)
    return record


def get_org_id(
    x_org_id: str | None = Header(default=None),
    authorization: str | None = Header(default=None),
    x_demo_session: str | None = Header(default=None),
    request: Request = None,
) -> uuid.UUID:
    """Resolve the caller's org.

    OFF (auth off): the ``X-Org-Id`` header (dev seam). 400 if absent/malformed.
    ON  (auth live): a verified session's active identity binding. Header ignored.
    """
    record = _check_demo(x_demo_session, authorization, request)
    if record is not None:
        return uuid.UUID(str(record.org_id))
    if not auth_live():
        # DEV SEAM — client-supplied X-Org-Id (documented demo behavior).
        if not x_org_id:
            raise HTTPException(status_code=400, detail="missing X-Org-Id")
        try:
            return uuid.UUID(x_org_id)
        except (ValueError, AttributeError):
            raise HTTPException(status_code=400, detail="invalid X-Org-Id")
    # LIVE AUTH — verified session wins; a client-supplied X-Org-Id is NOT trusted.
    return _verified_org(authorization)


class WriteActor(NamedTuple):
    """The org a mutation writes to, plus the actor that is accountable for it.

    ``binding_id`` is the VERIFIED actor under live auth, and is None only on the
    auth-off dev seam where no identity was proven. A route that must record who
    created a row (project membership, audit actor) takes this instead of the
    bare org so it never pays a second token verification for the same request.
    """

    org_id: uuid.UUID
    binding_id: Optional[uuid.UUID]


def get_write_actor(
    x_org_id: str | None = Header(default=None),
    x_actor_binding_id: str | None = Header(default=None),
    authorization: str | None = Header(default=None),
    x_demo_session: str | None = Header(default=None),
    request: Request = None,
) -> WriteActor:
    """Resolve org AND the accountable actor in ONE verification pass.

    THE policy seam behind get_write_org_id (which delegates here), so the two
    can never drift. Auth off keeps the permissive header-scoped demo seam; the
    optional ``X-Actor-Binding-Id`` is accepted there only as a dev convenience
    and is absent by default, so an existing caller behaves exactly as before.
    Live auth IGNORES both headers: org, role, and actor all come from the
    verified Auth0 subject, and no client claim can select any of them.
    """
    _check_demo(x_demo_session, authorization, request, deny=True)
    if not auth_live():
        org_id = get_org_id(x_org_id=x_org_id, authorization=authorization)
        # DEV SEAM ONLY. With auth off the org itself is already client-supplied,
        # so this header grants no authority the caller did not already hold.
        if not x_actor_binding_id:
            return WriteActor(org_id, None)
        try:
            return WriteActor(org_id, uuid.UUID(x_actor_binding_id))
        except (ValueError, AttributeError):
            raise HTTPException(status_code=400, detail="invalid X-Actor-Binding-Id") from None
    binding = _verified_identity(authorization)
    from .store import active_identity_role
    role = active_identity_role(binding.platform_tenant_id, binding.binding_id)
    if role not in {"owner", "editor"}:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                            detail="platform role does not permit mutation")
    return WriteActor(binding.platform_tenant_id, binding.binding_id)


def get_write_org_id(
    x_org_id: str | None = Header(default=None),
    authorization: str | None = Header(default=None),
    x_demo_session: str | None = Header(default=None),
    request: Request = None,
) -> uuid.UUID:
    """Resolve the org for a mutation and enforce the server-owned live role.

    The auth-off demo seam deliberately remains header-scoped and permissive.
    In live mode, the role is read from the verified subject's tenant-scoped
    binding; no client claim, header, or request body can select it.
    """
    return get_write_actor(
        x_org_id=x_org_id, x_actor_binding_id=None, authorization=authorization,
        x_demo_session=x_demo_session, request=request,
    ).org_id


def get_owner_write_org_id(
    x_org_id: str | None = Header(default=None),
    authorization: str | None = Header(default=None),
    x_demo_session: str | None = Header(default=None),
    request: Request = None,
) -> uuid.UUID:
    """Require a workspace owner for live add-on writes; preserve the dev seam."""
    actor = get_write_actor(
        x_org_id=x_org_id, x_actor_binding_id=None, **{"authorization": authorization},
        x_demo_session=x_demo_session, request=request,
    )
    if auth_live():
        from .store import active_identity_role
        if active_identity_role(actor.org_id, actor.binding_id) != "owner":
            raise HTTPException(403, "only a workspace owner may change add-ons")
    return actor.org_id


def get_write_binding_id(
    x_actor_binding_id: str | None = Header(default=None),
    authorization: str | None = Header(default=None),
    x_demo_session: str | None = Header(default=None),
    request: Request = None,
) -> uuid.UUID:
    """Resolve the audited actor binding for a project mutation.

    Live mode ignores the client header and derives the binding from the
    verified subject. The auth-off development seam requires an explicit UUID,
    which the store still validates against the target organization and role.
    """
    _check_demo(x_demo_session, authorization, request, deny=True)
    if not auth_live():
        if not x_actor_binding_id:
            raise HTTPException(status_code=400, detail="missing X-Actor-Binding-Id")
        try:
            return uuid.UUID(x_actor_binding_id)
        except (ValueError, AttributeError):
            raise HTTPException(status_code=400, detail="invalid X-Actor-Binding-Id")
    binding = _verified_identity(authorization)
    from .store import active_identity_role
    role = active_identity_role(binding.platform_tenant_id, binding.binding_id)
    if role not in {"owner", "editor"}:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                            detail="platform role does not permit mutation")
    return binding.binding_id


def get_review_binding_id(
    x_actor_binding_id: str | None = Header(default=None),
    authorization: str | None = Header(default=None),
    x_demo_session: str | None = Header(default=None),
    request: Request = None,
) -> uuid.UUID:
    """Resolve a professional-review actor; live mode permits owner/reviewer only."""
    _check_demo(x_demo_session, authorization, request, deny=True)
    if not auth_live():
        if not x_actor_binding_id:
            raise HTTPException(status_code=400, detail="missing X-Actor-Binding-Id")
        try:
            return uuid.UUID(x_actor_binding_id)
        except (ValueError, AttributeError):
            raise HTTPException(status_code=400, detail="invalid X-Actor-Binding-Id")
    binding = _verified_identity(authorization)
    from .store import active_identity_role
    role = active_identity_role(binding.platform_tenant_id, binding.binding_id)
    if role not in {"owner", "reviewer"}:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                            detail="platform role does not permit professional review")
    return binding.binding_id


def require_auth_when_live(
    authorization: str | None = Header(default=None),
    x_demo_session: str | None = Header(default=None),
    request: Request = None,
) -> Optional[Any]:
    """Gate for the otherwise-open bootstrap endpoint ``POST /api/orgs`` (F6).

    OFF: no-op — the demo keeps its open org-bootstrap endpoint (byte-identical),
         which is required for the chicken/egg first-org mint.
    ON:  the caller MUST present a VERIFIED Auth0 session (401 otherwise); org
         creation becomes a side effect of a real authenticated identity and a
         client-supplied identity is never trusted. Only token verification is
         required here; the route checks durable membership and an org hint
         before allowing first-workspace bootstrap or returning a handoff.
    """
    _check_demo(x_demo_session, authorization, request, deny=True)
    if not auth_live():
        return None
    return _server_auth().verify_platform_token(authorization)  # -> 401 on bad/absent token

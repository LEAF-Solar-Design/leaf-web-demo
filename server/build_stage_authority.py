"""Build-scoped stage authority for worker-dispatched builds.

An assistant build is admitted inside the conversation turn that
consumed the approval, and that turn normally ends a few seconds later.
The harness attaches standard services only when its author run starts, so
borrowing the live turn races the turn's end and loses (409 turn_inactive,
customization_author_job_failed).

Instead the build carries its own authority id, ``bsa.<change_set_id>.<attempt>``.
The id is a name, not a credential: every check re-reads durable state and
fails closed. It authorizes exactly one change set's current stage attempt and
only while all of these hold:

- the change set is STAGING for this tenant, on the named attempt, under a
  live stage lease;
- it is either a plan build whose stored plan bytes hash to its plan digest,
  and that plan's approval was granted and consumed in the change's origin
  turn, by the change's author, with the same plan digest; or a fingerprinted
  non-plan request backed by project-scoped studio_direct policy, an exact
  consumed CAD confirmation, or a dedicated active CAD authority turn;
- the origin turn is active for the author or an ordinary conversation
  turn that ended cleanly with ``end_turn`` (a Stop refuses);
- the absolute deadline ``created_at + turn_max_s + harness stage timeout``
  has not passed;
- the author still resolves to the same platform tenant, and the live stage
  checks the queued-grant path uses (rollout on, ``authorize_stage``, the
  ``build`` entitlement of the CURRENT tier, project write access) still pass,
  so a downgrade or role change applies at once.
- a standalone session's stored drawing remains readable to its tenant.

It never widens an ended turn: the turn id itself stays inactive everywhere,
and only the internal attachment exchange accepts a build id.
"""
from __future__ import annotations

import json
import logging
import re
import sys
import time
from datetime import datetime, timezone
from typing import Any, Optional

_LOG = logging.getLogger(__name__)

PREFIX = "bsa."
_TOKEN = re.compile(
    r"^bsa\.([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\.(0|[1-9][0-9]{0,5})$"
)


class BuildAuthorityDenied(Exception):
    """A closed refusal code; never carries identities or secrets."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def is_build_authority_id(value: Any) -> bool:
    """True for anything in the build namespace, well formed or not."""
    return isinstance(value, str) and value.startswith(PREFIX)


def authority_id_for(change: Any) -> str:
    return f"{PREFIX}{change.change_set_id}.{int(change.stage_attempt)}"


def _parse(value: Any) -> tuple[str, int]:
    match = _TOKEN.fullmatch(value) if isinstance(value, str) else None
    if match is None:
        raise BuildAuthorityDenied("malformed")
    return match.group(1), int(match.group(2))


def _created_ms(created_at: Any) -> Optional[int]:
    if isinstance(created_at, datetime):
        parsed = created_at
    elif isinstance(created_at, str) and created_at:
        try:
            parsed = datetime.fromisoformat(created_at.replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return int(parsed.timestamp() * 1000)


def deadline_ms(change: Any) -> Optional[int]:
    """The build's own absolute deadline; None (no authority) when unreadable."""
    import turn_runner
    from customization_service import _harness_stage_timeout_s

    created = _created_ms(getattr(change, "created_at", None))
    if created is None:
        return None
    return created + int((turn_runner.turn_max_s() + _harness_stage_timeout_s()) * 1000)


def _origin_turn_refusal(change: Any, started: dict) -> Optional[str]:
    """None when the origin turn may back this build, else a closed code."""
    import customization_stage_grants
    import session_store
    import turn_runner

    session_id, turn_id, tenant_id = (
        change.authority_session_id, change.authority_turn_id, change.tenant_id)
    if started.get("stage_authority") is True:
        from customization_service import _CAD_PACKAGE_ROOTS

        if change.tool_target not in _CAD_PACKAGE_ROOTS:
            return "origin_turn_stage_authority"
        _LOG.info("build_stage_authority_dedicated_turn change_set=%s attempt=%s",
                  change.change_set_id, change.stage_attempt)
    active = session_store.active_turn_subject(
        session_id, turn_id, tenant_id, turn_runner.turn_max_s())
    if active is not None:
        return None if active == change.author_subject else "origin_turn_other_subject"
    if started.get("stage_authority") is True:
        return "origin_turn_stage_authority"
    if customization_stage_grants.turn_ended_cleanly(session_id, turn_id, tenant_id):
        return None
    return "origin_turn_not_clean"


def _require_drawing_access(change: Any) -> None:
    """No standalone plan may fall back to another authority for an unreadable drawing."""
    import drawing_access
    import session_store

    try:
        session = session_store.get_session(change.authority_session_id)
        if session is None:
            raise BuildAuthorityDenied("not_found")
        # Standalone plans inherit their drawing from the durable session;
        # project plans retain the project authorization in live_check.
        if (session.get("org_id") is None and session.get("project_id") is None
                and not session_store.is_standalone_revit_exemption(session)
                and not drawing_access.standalone_drawing_readable(
                    session["tenant_id"], session.get("drawing_id"),
                )):
            raise BuildAuthorityDenied("drawing_unreadable")
    except BuildAuthorityDenied:
        raise
    except Exception as exc:  # noqa: BLE001 - unreadable authority grants nothing
        raise BuildAuthorityDenied("unavailable") from exc


def eligible(change: Any) -> bool:
    """A worker CAD dispatch must mint even if its evidence is incomplete."""
    from customization_service import _CAD_PACKAGE_ROOTS
    from customization_store import is_sync_stage_owner

    owner = getattr(change, "stage_lease_owner", None)
    if is_sync_stage_owner(owner):
        _LOG.info("build_stage_authority_sync_owner change_set=%s attempt=%s",
                  change.change_set_id, change.stage_attempt)
        return False
    if getattr(change, "plan_confirmation_id", None):
        return True
    if not owner:
        _LOG.info("build_stage_authority_no_worker_lease change_set=%s attempt=%s",
                  change.change_set_id, change.stage_attempt)
        return False
    if getattr(change, "tool_target", None) in _CAD_PACKAGE_ROOTS:
        return True
    import agent_gate

    return bool(change.tenant_id and change.authority_session_id and change.authority_turn_id
                and agent_gate._studio_direct_session(change.tenant_id, change.authority_session_id))


def _bind_confirmation(change: Any, cid: str, args: dict) -> None:
    """Each store accepts only the checked request or its identical prior claim."""
    import session_store

    mode = session_store._store_mode()
    key = (cid, change.tenant_id, change.authority_session_id, change.author_subject)
    request = dict(args)
    request.pop("consumed_by_change_set", None)
    claim = {**request, "consumed_by_change_set": change.change_set_id}
    bound = json.dumps(claim)
    if mode != "postgres":
        with session_store._lock, session_store._db() as conn:
            row = conn.execute(
                "SELECT payload_json FROM approvals WHERE confirmation_id = ?", (cid,)
            ).fetchone()
            if not row or json.loads(row[0]) not in (request, claim):
                raise BuildAuthorityDenied("confirmation_mismatch")
            updated = conn.execute(
                "UPDATE approvals SET payload_json = ? WHERE confirmation_id = ?"
                " AND tenant_id = ? AND session_id = ? AND decided_by = ?"
                " AND kind = 'author_tool' AND decided AND approved AND consumed AND payload_json IN (?, ?)",
                (bound, *key, row[0], bound),
            )
            if updated.rowcount != 1:
                raise BuildAuthorityDenied("confirmation_invalid")
    if mode == "postgres" or mode in session_store._DUAL_WRITE_MODES:
        with session_store._platform_db().transaction() as conn:
            updated = conn.execute(
                "UPDATE app_approvals SET payload_json = %s::jsonb WHERE confirmation_id = %s"
                " AND tenant_id = %s AND session_id = %s AND decided_by = %s"
                " AND kind = 'author_tool' AND decided AND approved AND consumed"
                " AND payload_json IN (%s::jsonb, %s::jsonb)",
                (bound, *key, json.dumps(request), bound),
            )
            if updated.rowcount != 1:
                raise BuildAuthorityDenied("confirmation_invalid")


def _require_non_plan_build(change: Any, started: dict) -> Optional[tuple[str, dict]]:
    import agent_gate
    import session_store
    from customization_service import _CAD_PACKAGE_ROOTS, _stage_request_details, _stage_request_matches

    if not _stage_request_matches(change):
        raise BuildAuthorityDenied("request_fingerprint_mismatch")
    if change.tool_target in _CAD_PACKAGE_ROOTS:
        if started.get("stage_authority") is True:
            # _origin_turn_refusal requires this held turn to remain active.
            return
        confirm = started.get("confirm")
        if confirm is not None:
            # The resume route consumes the card once and records its id on
            # the new turn. Recheck that same decision at mint and attachment.
            if not isinstance(confirm, dict) or confirm.get("approved") is not True:
                raise BuildAuthorityDenied("confirmation_invalid")
            cid = confirm.get("confirmation_id")
            row = session_store.get_approval(cid) if isinstance(cid, str) and cid else None
            if (not row or row.get("kind") != "author_tool"
                    or row.get("tenant_id") != change.tenant_id
                    or row.get("session_id") != change.authority_session_id
                    or row.get("decided_by") != change.author_subject
                    or row.get("decided") is not True or row.get("approved") is not True
                    or row.get("consumed") is not True):
                raise BuildAuthorityDenied("confirmation_invalid")
            args = row.get("payload")
            description, create_name = _stage_request_details(change)
            # Match converseLoop's whitespace normalization and named creates.
            if (not isinstance(args, dict) or args.get("target") != change.tool_target
                    or args.get("mode", "build") != "build"
                    or not isinstance(args.get("description"), str)
                    or " ".join(args["description"].split()) != description
                    or not isinstance(args.get("target_tool_name") or "", str)
                    or (args.get("target_tool_name") or "").strip()
                    != (create_name or change.target_tool_name or "")):
                raise BuildAuthorityDenied("confirmation_mismatch")
            _LOG.info("build_stage_authority_confirmed change_set=%s attempt=%s",
                      change.change_set_id, change.stage_attempt)
            return cid, args
    if not agent_gate._studio_direct_session(change.tenant_id, change.authority_session_id):
        _LOG.info("build_stage_authority_non_direct change_set=%s attempt=%s",
                  change.change_set_id, change.stage_attempt)
        raise BuildAuthorityDenied("not_a_plan_build")
    # The policy row alone never qualifies: the session must also be bound to a
    # project of this tenant (routers/agent.py _studio_direct_scoped).
    session = session_store.get_session(change.authority_session_id)
    if (not isinstance(session, dict)
            or str(session.get("tenant_id")) != str(change.tenant_id)
            or session.get("project_id") is None or session.get("org_id") is None):
        raise BuildAuthorityDenied("not_a_plan_build")


def check(change: Any, *, service: Any, now_ms: Optional[int] = None,
          minting: bool = False) -> tuple[str, str]:
    """Return (author_subject, current tier) or raise BuildAuthorityDenied."""
    import agent_gate
    import build_plan
    import customization_stage_grants
    import deps
    import session_store
    from customization_models import ChangeState

    now = int(time.time() * 1000) if now_ms is None else now_ms
    try:
        if change.state is not ChangeState.STAGING:
            raise BuildAuthorityDenied("not_staging")
        if not (change.author_subject and change.authority_session_id
                and change.authority_turn_id):
            raise BuildAuthorityDenied("not_a_plan_build")
        started = session_store.turn_started_data(
            change.authority_session_id, change.authority_turn_id, change.tenant_id)
        if not isinstance(started, dict):
            raise BuildAuthorityDenied("origin_turn_missing")
        plan_fields = (change.plan_confirmation_id, change.plan_digest, change.plan_json)
        is_plan_build = any(plan_fields)
        confirmation = None
        if is_plan_build:
            # A half-populated plan build never falls through to studio_direct.
            if not all(plan_fields):
                raise BuildAuthorityDenied("not_a_plan_build")
        else:
            confirmation = _require_non_plan_build(change, started)
        from customization_store import is_sync_stage_owner

        # Only a worker lease backs build authority; a synchronous stage keeps
        # its live turn's authority and never mints a build-scoped one.
        if not change.stage_lease_owner or is_sync_stage_owner(change.stage_lease_owner) \
                or not isinstance(change.stage_lease_expires_at, int) \
                or change.stage_lease_expires_at <= now:
            raise BuildAuthorityDenied("lease_not_held")
        deadline = deadline_ms(change)
        if deadline is None or deadline <= now:
            raise BuildAuthorityDenied("expired")
        if is_plan_build:
            if build_plan.plan_digest(json.loads(change.plan_json)) != change.plan_digest:
                raise BuildAuthorityDenied("plan_digest_mismatch")
            record = agent_gate.consumed_build_plan(
                change.tenant_id, change.authority_session_id, change.authority_turn_id,
                change.author_subject, change.plan_confirmation_id,
            )
            if record is None:
                raise BuildAuthorityDenied("plan_not_approved")
            if (record.get("confirmation_id") != change.plan_confirmation_id
                    or build_plan.plan_digest(record["args"]["plan"]) != change.plan_digest):
                raise BuildAuthorityDenied("plan_approval_mismatch")
        origin = _origin_turn_refusal(change, started)
        if origin is not None:
            raise BuildAuthorityDenied(origin)
        import trial_actor
        if trial_actor.is_guest_subject(change.author_subject):
            try:
                tenant_id, tier, _actor = trial_actor.resolve_trial_turn_authority(
                    change.tenant_id, change.author_subject,
                    session_id=change.authority_session_id,
                )
            except trial_actor.TrialActorRefused as exc:
                raise BuildAuthorityDenied("tenant_changed") from exc
            except trial_actor.TrialActorUnavailable as exc:
                raise BuildAuthorityDenied("unavailable") from exc
        else:
            tenant_id, tier = deps.resolve_active_platform_tenant_authority(change.author_subject)
        if tenant_id != change.tenant_id or not isinstance(tier, str) or not tier:
            raise BuildAuthorityDenied("tenant_changed")
        if customization_stage_grants.live_check(service, change) != tier:
            raise BuildAuthorityDenied("entitlement_changed")
        _require_drawing_access(change)
        if confirmation:
            cid, args = confirmation
            if args.get("consumed_by_change_set") != change.change_set_id and (
                    not minting or "consumed_by_change_set" in args):
                raise BuildAuthorityDenied("confirmation_mismatch")
            if minting:
                # Repeat both writes on retry if a dual write stopped halfway.
                _bind_confirmation(change, cid, args)
            elif session_store._store_mode() == "dual_write":
                # Unlike dual_write_shadow, this mode normally reads only SQLite.
                replica = session_store._pg_get_approval(cid)
                if not replica or replica.get("payload") != args:
                    raise BuildAuthorityDenied("confirmation_mismatch")
        return change.author_subject, tier
    except BuildAuthorityDenied:
        raise
    except Exception as exc:  # noqa: BLE001 - any read failure grants nothing
        raise BuildAuthorityDenied("unavailable") from exc


def refusal_detail(exc: BuildAuthorityDenied) -> str:
    """The closed code, plus the exception TYPE (never its message) for unavailable."""
    cause = exc.__cause__
    if exc.code == "unavailable" and cause is not None:
        return f"code=unavailable cause={type(cause).__name__}"
    return f"code={exc.code}"


def path_line(path: str, change: Any) -> None:
    """One shipped stderr line naming the authority path a build dispatch took."""
    try:
        print(f"[leaf-author] stage_authority_path={path} change_set={change.change_set_id} "
              f"attempt={int(change.stage_attempt)}", file=sys.stderr, flush=True)
    except Exception:  # noqa: BLE001 - observability never changes the path
        pass


def mint(service: Any, change: Any, *, dispatch: bool = False) -> Optional[str]:
    """Name this exact claimed attempt's authority, or None on refusal.

    Re-reads the row so a stale claim snapshot (another attempt, a released
    lease) can never mint. An unreadable standalone drawing raises the existing
    stage_authority_invalid refusal rather than allowing a fallback dispatch.
    """
    from customization_service import CustomizationServiceError

    try:
        fresh = service.store.get_change_set(
            tenant_id=change.tenant_id, change_set_id=change.change_set_id)
        if (fresh.stage_attempt != change.stage_attempt
                or fresh.stage_lease_owner != change.stage_lease_owner
                or fresh.tenant_id != change.tenant_id or fresh.change_set_id != change.change_set_id
                or fresh.author_subject != change.author_subject
                or fresh.authority_session_id != change.authority_session_id
                or fresh.authority_turn_id != change.authority_turn_id
                or fresh.request_fingerprint != change.request_fingerprint):
            raise BuildAuthorityDenied("attempt_changed")
        check(fresh, service=service, minting=True)
    except BuildAuthorityDenied as exc:
        _LOG.warning("build_stage_authority_not_minted change_set=%s attempt=%s %s",
                     change.change_set_id, change.stage_attempt, refusal_detail(exc))
        if exc.code == "unavailable":
            refusal = CustomizationServiceError("stage_grant_unavailable", 503)
            refusal.harness_not_called = True
            raise refusal from exc
        if exc.code == "drawing_unreadable" or (dispatch and exc.code != "origin_turn_stage_authority"):
            refusal = CustomizationServiceError("stage_authority_invalid", 409)
            refusal.harness_not_called = True
            raise refusal from exc
        return None
    except Exception as exc:  # noqa: BLE001 - fail closed
        _LOG.warning("build_stage_authority_not_minted change_set=%s attempt=%s code=unavailable cause=%s",
                     change.change_set_id, change.stage_attempt, type(exc).__name__)
        refusal = CustomizationServiceError("stage_grant_unavailable", 503)
        refusal.harness_not_called = True
        raise refusal from exc
    path_line("build", fresh)
    return authority_id_for(fresh)


def resolve(tenant_id: str, authority_session_id: str, authority_id: str,
            *, service: Any = None) -> tuple[str, str]:
    """Resolve a build authority id for the internal attachment exchange."""
    from customization_models import ChangeSetNotFoundError

    change_set_id, attempt = _parse(authority_id)
    try:
        if service is None:
            from customization_service import CustomizationService
            service = CustomizationService.configured()
        change = service.store.get_change_set(tenant_id=tenant_id, change_set_id=change_set_id)
    except ChangeSetNotFoundError as exc:
        raise BuildAuthorityDenied("not_found") from exc
    except Exception as exc:  # noqa: BLE001
        raise BuildAuthorityDenied("unavailable") from exc
    if change.tenant_id != tenant_id or change.change_set_id != change_set_id:
        raise BuildAuthorityDenied("not_found")
    if change.stage_attempt != attempt:
        raise BuildAuthorityDenied("attempt_changed")
    if change.authority_session_id != authority_session_id:
        raise BuildAuthorityDenied("session_mismatch")
    return check(change, service=service)

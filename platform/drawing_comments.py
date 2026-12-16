"""Drawing comment pins (Full Studio COL-02) inside the project membership boundary.

Contract:
- Every function takes the server-resolved scope (org_id, project_id,
  drawing_id, actor binding). No selector ever comes from a request body.
- Membership is re-read inside the same transaction as the read or write, and
  writes hold the active membership row FOR SHARE, so a revocation cannot race
  an insert. Fails closed: an unknown project or drawing raises
  ``LifecycleUnavailable`` (404), a missing or insufficient role raises
  ``LifecycleForbidden`` (403), an archived project or a full drawing raises
  ``LifecycleConflict`` (409), malformed input raises ``ValueError`` (422).
- Every read is bounded: page size, pins per drawing, replies per pin.
- Roles: every project member who can view the drawing may read, create a
  pin and reply (COMMENT_ROLES). Resolve and reopen need a drawing write role
  (RESOLVE_ROLES: owner or editor). Deleting a pin or reply is the author's
  alone, checked by author binding id regardless of role.
"""
from __future__ import annotations

import math
import re
import uuid
from typing import Any, Dict, List, Optional

from . import project_lifecycle as lifecycle
from .db import run_transaction

COMMENT_ROLES = lifecycle.PROJECT_ROLES
RESOLVE_ROLES = lifecycle.WRITE_ROLES
MAX_BODY = 2000
MAX_LABEL = 120
MAX_COORD = 1e15
PAGE_DEFAULT = 50
PAGE_MAX = 100
MAX_PINS_PER_DRAWING = 500
MAX_REPLIES_PER_PIN = 100
FILTERS = ("open", "resolved", "all")
DEFAULT_AUTHOR = "Project member"
_HANDLE = re.compile(r"(?:0[xX])?([0-9A-Fa-f]{1,16})")

_PIN_SELECT = (
    "SELECT p.pin_id, p.number, p.status, p.anchor_kind, p.anchor_handle, p.anchor_x, "
    "p.anchor_y, p.anchor_label, p.body, p.author_binding_id, a.display_name AS author_name, "
    "p.created_at, p.updated_at, p.resolved_at, r.display_name AS resolver_name "
    "FROM drawing_comment_pins p "
    "LEFT JOIN identity_bindings a ON a.platform_tenant_id = p.org_id "
    "AND a.binding_id = p.author_binding_id "
    "LEFT JOIN identity_bindings r ON r.platform_tenant_id = p.org_id "
    "AND r.binding_id = p.resolved_by_binding_id "
    "WHERE p.org_id = %(org)s AND p.project_id = %(project)s AND p.drawing_id = %(drawing)s "
)


def clean_body(value: Any) -> str:
    if not isinstance(value, str):
        raise ValueError("comment body must be text")
    text = value.strip()
    if not text or len(text) > MAX_BODY or "\x00" in text:
        raise ValueError(f"comment body must be 1 to {MAX_BODY} characters")
    return text


def _coord(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("anchor coordinates must be numbers")
    number = float(value)
    if not math.isfinite(number) or abs(number) > MAX_COORD:
        raise ValueError("anchor coordinates must be finite drawing coordinates")
    return number


def clean_anchor(anchor: Any) -> Dict[str, Any]:
    """Validate an anchor in drawing world coordinates, never screen pixels."""
    if not isinstance(anchor, dict):
        raise ValueError("anchor must be an object")
    kind = anchor.get("kind")
    x, y = _coord(anchor.get("x")), _coord(anchor.get("y"))
    if kind == "point":
        if anchor.get("handle") is not None or anchor.get("label") is not None:
            raise ValueError("a point anchor carries no handle or label")
        return {"kind": "point", "handle": None, "x": x, "y": y, "label": None}
    if kind != "object":
        raise ValueError("anchor kind must be object or point")
    handle = anchor.get("handle")
    match = _HANDLE.fullmatch(handle) if isinstance(handle, str) else None
    if match is None:
        raise ValueError("an object anchor needs a hex entity handle")
    label = anchor.get("label")
    if label is not None:
        if not isinstance(label, str) or "\x00" in label:
            raise ValueError("anchor label must be text")
        label = label.strip()[:MAX_LABEL] or None
    return {"kind": "object", "handle": match.group(1).upper(), "x": x, "y": y, "label": label}


def _iso(value: Any) -> Optional[str]:
    return value.isoformat() if value is not None else None


def _reply(row: Dict[str, Any], actor: uuid.UUID) -> Dict[str, Any]:
    return {"id": str(row["reply_id"]), "body": row["body"],
            "author": row["author_name"] or DEFAULT_AUTHOR,
            "authorId": str(row["author_binding_id"]),
            "mine": str(row["author_binding_id"]) == str(actor),
            "createdAt": _iso(row["created_at"])}


def _pin(row: Dict[str, Any], replies: List[Dict[str, Any]], actor: uuid.UUID) -> Dict[str, Any]:
    resolved = row["status"] == "resolved"
    return {
        "id": str(row["pin_id"]), "number": row["number"], "status": row["status"],
        "anchor": {"kind": row["anchor_kind"], "handle": row["anchor_handle"],
                   "x": row["anchor_x"], "y": row["anchor_y"], "label": row["anchor_label"]},
        "body": row["body"], "author": row["author_name"] or DEFAULT_AUTHOR,
        "authorId": str(row["author_binding_id"]),
        "mine": str(row["author_binding_id"]) == str(actor),
        "createdAt": _iso(row["created_at"]), "updatedAt": _iso(row["updated_at"]),
        "resolvedAt": _iso(row["resolved_at"]) if resolved else None,
        "resolvedBy": (row["resolver_name"] or DEFAULT_AUTHOR) if resolved else None,
        "replies": replies,
    }


def _scope(org_id, project_id, drawing_id) -> Dict[str, Any]:
    return {"org": org_id, "project": project_id, "drawing": drawing_id}


def _authorize(cur, scope: Dict[str, Any], actor, *, roles=None) -> str:
    """Re-read membership and drawing visibility in the caller's transaction.

    ``roles`` None is a read. Any role set marks a mutation: the project must
    not be archived and the membership row is held until commit.
    """
    write = roles is not None
    project = lifecycle._project_row(cur, scope["org"], scope["project"], lock=False)
    role = lifecycle._require_project_role(
        cur, scope["org"], scope["project"], actor, write=False, lock=write, project=project)
    if write:
        if role not in roles:
            raise lifecycle.LifecycleForbidden("project role does not permit comments")
        if project.get("status") == "archived":
            raise lifecycle.LifecycleConflict("project is archived")
        # Hold the membership so a concurrent revocation waits for this write.
        cur.execute(
            "SELECT role FROM project_member_bindings WHERE org_id = %s AND project_id = %s "
            "AND binding_id = %s AND status = 'active' FOR SHARE",
            (scope["org"], scope["project"], actor))
        held = cur.fetchone()
        if held is None or held["role"] not in roles:
            raise lifecycle.LifecycleForbidden("project role does not permit comments")
    cur.execute(
        "SELECT 1 FROM drawing_artifacts WHERE org_id = %(org)s AND project_id = %(project)s "
        "AND drawing_id = %(drawing)s AND status = 'active'" + (" FOR KEY SHARE" if write else ""),
        scope)
    if cur.fetchone() is None:
        raise lifecycle.LifecycleUnavailable("drawing not found")
    return role


def _replies_for(cur, scope, pin_ids: List[Any], actor) -> Dict[str, List[Dict[str, Any]]]:
    grouped: Dict[str, List[Dict[str, Any]]] = {str(pin_id): [] for pin_id in pin_ids}
    if not pin_ids:
        return grouped
    # Bounded: at most PAGE_MAX pins times MAX_REPLIES_PER_PIN rows.
    cur.execute(
        "SELECT r.reply_id, r.pin_id, r.body, r.author_binding_id, a.display_name AS author_name, "
        "r.created_at FROM drawing_comment_replies r "
        "LEFT JOIN identity_bindings a ON a.platform_tenant_id = r.org_id "
        "AND a.binding_id = r.author_binding_id "
        "WHERE r.org_id = %s AND r.project_id = %s AND r.pin_id = ANY(%s) "
        "ORDER BY r.pin_id, r.created_at, r.reply_id",
        (scope["org"], scope["project"], list(pin_ids)))
    for row in cur.fetchall():
        grouped[str(row["pin_id"])].append(_reply(row, actor))
    return grouped


def _load_pin(cur, scope, pin_id, actor, *, lock: bool) -> Dict[str, Any]:
    if lock:
        cur.execute(
            "SELECT pin_id FROM drawing_comment_pins WHERE org_id = %(org)s "
            "AND project_id = %(project)s AND drawing_id = %(drawing)s AND pin_id = %(pin)s "
            "FOR UPDATE", {**scope, "pin": pin_id})
        if cur.fetchone() is None:
            raise lifecycle.LifecycleUnavailable("comment not found")
    cur.execute(_PIN_SELECT + "AND p.pin_id = %(pin)s", {**scope, "pin": pin_id})
    row = cur.fetchone()
    if row is None:
        raise lifecycle.LifecycleUnavailable("comment not found")
    return _pin(row, _replies_for(cur, scope, [row["pin_id"]], actor)[str(row["pin_id"])], actor)


def list_pins(org_id, project_id, drawing_id, actor, *, status: str = "open",
              cursor: Optional[int] = None, limit: int = PAGE_DEFAULT) -> Dict[str, Any]:
    if status not in FILTERS:
        raise ValueError("status must be open, resolved or all")
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= PAGE_MAX:
        raise ValueError(f"limit must be between 1 and {PAGE_MAX}")
    if cursor is not None and (isinstance(cursor, bool) or not isinstance(cursor, int)
                               or not 0 <= cursor <= 1_000_000):
        raise ValueError("cursor is invalid")
    scope = _scope(org_id, project_id, drawing_id)

    def operation(conn):
        with conn.cursor() as cur:
            _authorize(cur, scope, actor)
            filter_sql = "" if status == "all" else "AND p.status = %(status)s "
            cur.execute(_PIN_SELECT + filter_sql + "AND p.number > %(after)s "
                        "ORDER BY p.number LIMIT %(limit)s",
                        {**scope, "status": status, "after": cursor or 0, "limit": limit + 1})
            rows = cur.fetchall()
            page = rows[:limit]
            replies = _replies_for(cur, scope, [row["pin_id"] for row in page], actor)
            cur.execute("SELECT status, count(*) AS n FROM drawing_comment_pins "
                        "WHERE org_id = %(org)s AND project_id = %(project)s "
                        "AND drawing_id = %(drawing)s GROUP BY status", scope)
            counts = {"open": 0, "resolved": 0}
            for row in cur.fetchall():
                counts[row["status"]] = int(row["n"])
            counts["all"] = counts["open"] + counts["resolved"]
            return {"pins": [_pin(row, replies[str(row["pin_id"])], actor) for row in page],
                    "next_cursor": str(page[-1]["number"]) if len(rows) > limit else None,
                    "counts": counts, "filter": status}
    return run_transaction(operation, isolation="repeatable read", read_only=True)


def create_pin(org_id, project_id, drawing_id, actor, *, anchor: Any, body: Any) -> Dict[str, Any]:
    clean = clean_anchor(anchor)
    text = clean_body(body)
    scope = _scope(org_id, project_id, drawing_id)
    pin_id = uuid.uuid4()

    def operation(conn):
        with conn.cursor() as cur:
            _authorize(cur, scope, actor, roles=COMMENT_ROLES)
            # Serializes numbering per drawing without blocking foreign-key readers.
            cur.execute("SELECT drawing_id FROM drawing_artifacts WHERE org_id = %(org)s "
                        "AND project_id = %(project)s AND drawing_id = %(drawing)s "
                        "FOR NO KEY UPDATE", scope)
            cur.execute("SELECT count(*) AS n, COALESCE(max(number), 0) AS top "
                        "FROM drawing_comment_pins WHERE org_id = %(org)s "
                        "AND project_id = %(project)s AND drawing_id = %(drawing)s", scope)
            stats = cur.fetchone()
            if stats["n"] >= MAX_PINS_PER_DRAWING:
                raise lifecycle.LifecycleConflict("drawing comment limit reached")
            cur.execute(
                "INSERT INTO drawing_comment_pins (pin_id, org_id, project_id, drawing_id, number, "
                "anchor_kind, anchor_handle, anchor_x, anchor_y, anchor_label, body, "
                "author_binding_id) VALUES (%(pin)s, %(org)s, %(project)s, %(drawing)s, "
                "%(number)s, %(kind)s, %(handle)s, %(x)s, %(y)s, %(label)s, %(body)s, %(actor)s)",
                {**scope, "pin": pin_id, "number": int(stats["top"]) + 1, "kind": clean["kind"],
                 "handle": clean["handle"], "x": clean["x"], "y": clean["y"],
                 "label": clean["label"], "body": text, "actor": actor})
            return _load_pin(cur, scope, pin_id, actor, lock=False)
    return run_transaction(operation, isolation="read committed")


def add_reply(org_id, project_id, drawing_id, actor, pin_id, *, body: Any) -> Dict[str, Any]:
    text = clean_body(body)
    scope = _scope(org_id, project_id, drawing_id)
    reply_id = uuid.uuid4()

    def operation(conn):
        with conn.cursor() as cur:
            _authorize(cur, scope, actor, roles=COMMENT_ROLES)
            _load_pin(cur, scope, pin_id, actor, lock=True)
            cur.execute("SELECT count(*) AS n FROM drawing_comment_replies WHERE org_id = %s "
                        "AND project_id = %s AND pin_id = %s",
                        (scope["org"], scope["project"], pin_id))
            if cur.fetchone()["n"] >= MAX_REPLIES_PER_PIN:
                raise lifecycle.LifecycleConflict("comment reply limit reached")
            cur.execute(
                "INSERT INTO drawing_comment_replies (reply_id, pin_id, org_id, project_id, body, "
                "author_binding_id) VALUES (%s, %s, %s, %s, %s, %s)",
                (reply_id, pin_id, scope["org"], scope["project"], text, actor))
            cur.execute("UPDATE drawing_comment_pins SET updated_at = clock_timestamp() "
                        "WHERE pin_id = %s", (pin_id,))
            pin = _load_pin(cur, scope, pin_id, actor, lock=False)
            reply = next(item for item in pin["replies"] if item["id"] == str(reply_id))
            return {"pin": pin, "reply": reply}
    return run_transaction(operation, isolation="read committed")


def set_status(org_id, project_id, drawing_id, actor, pin_id, status: str) -> Dict[str, Any]:
    if status not in ("open", "resolved"):
        raise ValueError("status must be open or resolved")
    scope = _scope(org_id, project_id, drawing_id)

    def operation(conn):
        with conn.cursor() as cur:
            _authorize(cur, scope, actor, roles=RESOLVE_ROLES)
            _load_pin(cur, scope, pin_id, actor, lock=True)
            # Idempotent: resolving a resolved pin keeps the first resolver.
            cur.execute(
                "UPDATE drawing_comment_pins SET status = %(status)s, updated_at = clock_timestamp(), "
                "resolved_at = CASE WHEN %(status)s = 'resolved' THEN clock_timestamp() END, "
                "resolved_by_binding_id = CASE WHEN %(status)s = 'resolved' THEN %(actor)s::uuid END "
                "WHERE pin_id = %(pin)s AND status <> %(status)s",
                {"status": status, "actor": actor, "pin": pin_id})
            return _load_pin(cur, scope, pin_id, actor, lock=False)
    return run_transaction(operation, isolation="read committed")


def delete_pin(org_id, project_id, drawing_id, actor, pin_id) -> Dict[str, Any]:
    """Delete the actor's own pin and its thread. Others' pins are refused."""
    scope = _scope(org_id, project_id, drawing_id)

    def operation(conn):
        with conn.cursor() as cur:
            _authorize(cur, scope, actor, roles=COMMENT_ROLES)
            pin = _load_pin(cur, scope, pin_id, actor, lock=True)
            if not pin["mine"]:
                raise lifecycle.LifecycleForbidden("only the author may delete a comment")
            cur.execute("DELETE FROM drawing_comment_pins WHERE org_id = %(org)s "
                        "AND project_id = %(project)s AND drawing_id = %(drawing)s "
                        "AND pin_id = %(pin)s", {**scope, "pin": pin_id})
            return {"id": pin["id"], "deleted": True}
    return run_transaction(operation, isolation="read committed")


def delete_reply(org_id, project_id, drawing_id, actor, pin_id, reply_id) -> Dict[str, Any]:
    """Delete the actor's own reply. Others' replies are refused."""
    scope = _scope(org_id, project_id, drawing_id)

    def operation(conn):
        with conn.cursor() as cur:
            _authorize(cur, scope, actor, roles=COMMENT_ROLES)
            _load_pin(cur, scope, pin_id, actor, lock=True)
            cur.execute("SELECT author_binding_id FROM drawing_comment_replies WHERE org_id = %s "
                        "AND project_id = %s AND pin_id = %s AND reply_id = %s FOR UPDATE",
                        (scope["org"], scope["project"], pin_id, reply_id))
            row = cur.fetchone()
            if row is None:
                raise lifecycle.LifecycleUnavailable("reply not found")
            if str(row["author_binding_id"]) != str(actor):
                raise lifecycle.LifecycleForbidden("only the author may delete a reply")
            cur.execute("DELETE FROM drawing_comment_replies WHERE reply_id = %s", (reply_id,))
            return {"id": str(reply_id), "deleted": True}
    return run_transaction(operation, isolation="read committed")

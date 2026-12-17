"""Studio support storage on the platform transaction pool."""

import threading
import time
from uuid import uuid4

from fastapi import HTTPException

from studio_ticket_intake import classify, normalize

_ATTEMPTS_LOCK = threading.Lock()
_ATTEMPTS: dict[str, list[float]] = {}
_ATTEMPT_WINDOW_SECONDS = 3600.0
_MAX_ATTEMPTS_PER_WINDOW = 30
_MAX_ATTEMPT_OWNERS = 2048


def _record_attempt(owner: str) -> None:
    now = time.monotonic()
    cutoff = now - _ATTEMPT_WINDOW_SECONDS
    with _ATTEMPTS_LOCK:
        hits = [t for t in _ATTEMPTS.get(owner, ()) if t > cutoff]
        if len(hits) >= _MAX_ATTEMPTS_PER_WINDOW:
            _ATTEMPTS[owner] = hits
            raise HTTPException(429, "Please try again in an hour")
        if owner not in _ATTEMPTS and len(_ATTEMPTS) >= _MAX_ATTEMPT_OWNERS:
            oldest = next(iter(_ATTEMPTS))
            del _ATTEMPTS[oldest]
        hits.append(now)
        _ATTEMPTS[owner] = hits


def transaction():
    # Lazy platform import keeps DB-less demos independent of the pool.
    import platform_link

    return platform_link.platform_db().connection()


PUBLIC = "id,report,status,version,instructions,comment,updated_at"
WORK = PUBLIC + ",candidate,submission,lease_until"


def record(db, ticket, detail=""):
    db.execute(
        "INSERT INTO studio_ticket_history SELECT id,version,status,updated_at,%s FROM studio_tickets WHERE id=%s",
        (detail, ticket),
    )


def inbox(owner):
    with transaction() as db:
        return [
            dict(r)
            for r in db.execute(
                f"SELECT {PUBLIC} FROM studio_tickets WHERE owner=%s ORDER BY updated_at DESC,id",
                (owner,),
            )
        ]


def create(owner, body):
    _record_attempt(owner)
    with transaction() as db:
        # Serialize the per-account rate limit and retry check across API tasks.
        db.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (owner,))
        key = (owner, str(body.request_id))
        row = db.execute(
            f"SELECT {PUBLIC} FROM studio_tickets WHERE owner=%s AND request_id=%s", key
        ).fetchone()
        if row:
            if row["report"] != body.report:
                raise HTTPException(409, "Request already used")
            return dict(row)
        status = classify(body.report)
        now = int(time.time())
        recent = db.execute(
            f"""SELECT {PUBLIC} FROM studio_tickets WHERE owner=%s AND created_at>%s""",
            (owner, now - 3600),
        ).fetchall()
        for item in recent:
            if normalize(item["report"]) == normalize(body.report):
                return dict(item)
        if len(recent) >= 10:
            raise HTTPException(429, "Please try again in an hour")
        ticket = str(uuid4())
        db.execute(
            """INSERT INTO studio_tickets(id,owner,request_id,report,status,version,updated_at)
               VALUES(%s,%s,%s,%s,%s,1,%s)""",
            (ticket, *key, body.report, status, now),
        )
        record(db, ticket)
        return dict(
            db.execute(
                f"SELECT {PUBLIC} FROM studio_tickets WHERE id=%s", (ticket,)
            ).fetchone()
        )


def feedback(owner, ticket, body):
    with transaction() as db:
        row = db.execute(
            "SELECT status,version FROM studio_tickets WHERE id=%s AND owner=%s FOR UPDATE",
            (ticket, owner),
        ).fetchone()
        if not row:
            raise HTTPException(404, "Unknown ticket")
        if row["status"] != "ready" or body.version != row["version"]:
            raise HTTPException(409, "Refresh this ticket")
        status = "closed" if body.worked else "open"
        db.execute(
            """UPDATE studio_tickets SET status=%s,version=version+1,comment=%s,updated_at=%s,
               candidate='',submission='',instructions='' WHERE id=%s""",
            (status, body.comment, int(time.time()), ticket),
        )
        record(db, ticket, body.comment)
        return dict(
            db.execute(
                f"SELECT {PUBLIC} FROM studio_tickets WHERE id=%s", (ticket,)
            ).fetchone()
        )


def queue():
    with transaction() as db:
        return [
            dict(r)
            for r in db.execute(
                f"""SELECT {WORK} FROM studio_tickets WHERE status='submitted' OR status='open'
                OR (status='working' AND lease_until<=%s) ORDER BY updated_at,id LIMIT 100""",
                (int(time.time()),),
            )
        ]


def advance(ticket, body):
    now = int(time.time())
    with transaction() as db:
        row = db.execute(
            "SELECT * FROM studio_tickets WHERE id=%s FOR UPDATE", (ticket,)
        ).fetchone()
        if not row:
            raise HTTPException(404, "Unknown ticket")
        state = row["status"]
        expired = state == "working" and row["lease_until"] <= now
        if row["version"] != body.version:
            raise HTTPException(409, "Stale ticket")
        lease, candidate, submission, instructions = 0, "", "", ""
        if body.action == "claim" and (state == "open" or expired):
            status, lease = "working", now + 7200
        elif body.action == "submit" and state == "working" and not expired:
            if not body.submission or not body.candidate:
                raise HTTPException(422, "Provide change reference and source commit")
            status, candidate, submission = "submitted", body.candidate, body.submission
        elif body.action == "release" and state == "submitted":
            if not (
                body.candidate == row["candidate"]
                and body.live_sha
                and body.evidence
                and body.instructions
            ):
                raise HTTPException(
                    422, "Link the submitted fix, verified release and retest steps"
                )
            status, candidate = "ready", row["candidate"]
            submission, instructions = row["submission"], body.instructions
        elif (
            body.action == "goal"
            and state == "working"
            and not expired
            and body.evidence
        ):
            status = "goal"
        elif (
            body.action == "return"
            and state in ("working", "submitted")
            and body.evidence
            and not expired
        ):
            status = "open"
        else:
            raise HTTPException(409, "Invalid ticket transition")
        db.execute(
            """UPDATE studio_tickets SET status=%s,version=version+1,updated_at=%s,lease_until=%s,
               candidate=%s,submission=%s,instructions=%s WHERE id=%s""",
            (status, now, lease, candidate, submission, instructions, ticket),
        )
        record(db, ticket, body.model_dump_json())
        return dict(
            db.execute(
                f"SELECT {WORK} FROM studio_tickets WHERE id=%s", (ticket,)
            ).fetchone()
        )


def goals():
    with transaction() as db:
        return [
            dict(r)
            for r in db.execute(
                f"""SELECT {PUBLIC} FROM studio_tickets WHERE status IN ('goal','planned','deferred')
                ORDER BY updated_at DESC,id"""
            )
        ]


def review(ticket, body):
    with transaction() as db:
        result = db.execute(
            """UPDATE studio_tickets SET status=%s,version=version+1,updated_at=%s
               WHERE id=%s AND version=%s AND status IN ('goal','planned','deferred')""",
            (body.decision, int(time.time()), ticket, body.version),
        )
        if not result.rowcount:
            raise HTTPException(409, "Refresh the goals list")
        record(db, ticket, body.note)
        return dict(
            db.execute(
                f"SELECT {PUBLIC} FROM studio_tickets WHERE id=%s", (ticket,)
            ).fetchone()
        )

"""Operator-gated notifications for admitted Studio waitlist accounts."""
from html import escape
import os
import threading
import time

import requests

import platform_link


_SUBJECT = "Your Leaf Automation Studio trial is ready"
_BODY = ("Your free trial of Leaf Automation Studio is ready. "
         "You have $1.00 of AI to build your first tools.")
_lock = threading.Lock()
_cached = ("", "", 0.0)


def _resend_key(secret_id):
    from leaf_platform import studio_stripe

    global _cached
    with _lock:
        name, key, expires = _cached
        if name == secret_id and time.monotonic() < expires:
            return key
        key = studio_stripe.load_secret(secret_id)
        if key:
            _cached = (secret_id, key, time.monotonic() + 600)
        return key


def _send(org, generation, address, sender, link, key):
    safe_link = escape(link)
    try:
        with requests.post(
            "https://api.resend.com/emails",
            headers={"Authorization": f"Bearer {key}",
                     "Idempotency-Key": f"trial-ready:{org}:{generation}"},
            json={"from": sender, "to": [address], "subject": _SUBJECT,
                  "text": f"{_BODY}\n\nSign in to start: {link}",
                  "html": f'<p>{_BODY}</p><p>Sign in to start: <a href="{safe_link}">{safe_link}</a></p>'},
            timeout=10, allow_redirects=False, stream=True,
        ) as response:
            return response.status_code
    except requests.RequestException:
        # Exception text and response bodies can contain credentials or recipients.
        return None


def send_pending():
    """Called after admission by the enabled free-grant sweep."""
    secret_id = os.getenv("LEAF_STUDIO_RESEND_SECRET_ID", "").strip()
    sender = os.getenv("LEAF_STUDIO_TRIAL_EMAIL_FROM", "").strip()
    link = os.getenv("LEAF_STUDIO_TRIAL_EMAIL_LINK", "").strip()
    if not (secret_id and sender and link):
        return
    db = platform_link.platform_db()
    from leaf_platform import studio_free_grants as grants

    with db.connection() as conn:
        if grants.email_settings(conn)["admission_emails_paused"]:
            return
        pending = grants.pending_admission_emails(conn, limit=20)
    if not pending:
        return
    key = _resend_key(secret_id)
    if not key:
        return
    for row in pending:
        org = row["org_id"]
        with db.connection() as conn:
            attempt = grants.claim_admission_email(conn, org)
        if not attempt or not attempt["email"]:
            continue
        status = _send(org, attempt["email_generation"], attempt["email"], sender, link, key)
        with db.connection() as conn:
            if status is not None and 200 <= status < 300:
                grants.mark_emailed(
                    conn, org, generation=attempt["email_generation"],
                    attempted_at=attempt["email_attempted_at"],
                )
            else:
                grants.record_admission_email_failure(
                    conn, org, generation=attempt["email_generation"],
                    attempted_at=attempt["email_attempted_at"],
                    http_status=status,
                )

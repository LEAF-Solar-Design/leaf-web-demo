"""Studio retries preserve the audit trail without resending a rejected draft."""
import copy
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import turn_runner  # noqa: E402


def test_grant_rejection_is_not_a_previous_instruction(monkeypatch):
    events = []

    def event(turn, kind, **data):
        events.append({"turn_id": turn, "type": kind, "data": data})

    event("first", "turn_started", text="Keep this")
    event("first", "turn_complete")
    event("failed", "turn_started", text="Never submitted to the provider")
    event("failed", "error", error={"error_code": "GRANT_REQUIRED"}, stop_reason="error")
    event("retry", "turn_started", text="Keep this")
    event("retry", "text_delta", text="OK")
    event("retry", "turn_complete")
    event("partial", "turn_started", text="Partial response")
    event("partial", "text_delta", text="Started")
    event("partial", "error", error={"error_code": "GRANT_REQUIRED"})
    event("other", "turn_started", text="Other error")
    event("other", "error", error={"error_code": "OTHER"})
    event("current", "turn_started", text="Current")
    original = copy.deepcopy(events)
    monkeypatch.setattr(turn_runner.session_store, "recent_events", lambda *_: events)
    assert turn_runner._prior_messages("session", "current") == [
        {"role": "user", "text": "Keep this"},
        {"role": "user", "text": "Keep this"},
        {"role": "assistant", "text": "OK"},
        {"role": "user", "text": "Partial response"},
        {"role": "assistant", "text": "Started"},
        {"role": "user", "text": "Other error"},
    ]
    assert events == original

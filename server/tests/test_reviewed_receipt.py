"""Receipt lookup follows the verified publication, even when review changes tool.json."""
from contextlib import closing
from datetime import datetime, timezone
import sqlite3
from types import SimpleNamespace
from unittest.mock import Mock

import customization_service as service
from branch_tools import run_receipts


def test_stage_reports_only_reviewed_package_activity(monkeypatch):
    change = SimpleNamespace(
        tenant_id="workspace", state=service.ChangeState.PUBLISHED, change_set_id="stage",
        staged_commit="commit", catalog_digest="catalog", target_tool_name="roof-grid",
        tool_target="branch", change_kind="create", stage_attempt=1, updated_at="now",
        stage_started_at=None, plan_json=None, compile_summary_json=None,
    )
    monkeypatch.setattr(service, "_stage_request_details", lambda _: (None, None))
    studio = Mock()
    studio._change_deleted.return_value = False
    studio.store.get_review_decision.return_value = None
    studio._stage_model.return_value = None
    studio._raw_receipt.return_value = {"package_path": "branch/roof-grid"}
    studio._staged_tool.return_value = {"version": "1.0.0"}
    studio._published_branch_result.return_value = {
        "name": "roof-grid", "version": "1.0.0", "package_digest": "a" * 64,
    }
    status = service.CustomizationService.stage_status_change
    with closing(sqlite3.connect(":memory:")) as db:
        db.row_factory = sqlite3.Row
        studio.store._connection.return_value = studio.store._transaction.return_value = db
        for digest in ("b", "a"):
            run_receipts.append(studio.store, "workspace", "user", "roof-grid", "1.0.0", {
                "receipt_id": digest * 32, "package_digest": digest * 64,
                "kind": "arrived", "plugin_version": "1.1.4",
                "at": datetime.now(timezone.utc).isoformat(),
            })
            result = status(studio, change)
            if digest == "b":
                assert "branch" not in result
            else:
                assert result["branch"]["last_event"] == "synced"
        studio._published_branch_result.side_effect = OSError("unavailable")
        assert "branch" not in status(studio, change)

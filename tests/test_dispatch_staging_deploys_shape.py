#!/usr/bin/env python3
"""PR-time contract for .github/workflows/dispatch-staging-deploys.yml.

Runs from .github/workflows/contract.yml on every pull_request, next to
test_contract_workflow_shape.py. The relay's concurrency, trigger, gate and
fleet-executor shape are pinned once, in
scripts/test_build_platform_images_workflow.py (the 2026-12-16 pruning removed
the duplicate copies here). This file keeps the terminal-receipt boundary and
the fleet switch-off path.
"""

from pathlib import Path
import re

import pytest

import yaml


def _load(text):
    return yaml.safe_load(text)

REPO_ROOT = Path(__file__).resolve().parent.parent
RELAY = REPO_ROOT / ".github" / "workflows" / "dispatch-staging-deploys.yml"

def _relay_text() -> str:
    return RELAY.read_text(encoding="utf-8")


# --------------------------------------------------------------------------
# Green control: the checked-in workflow.
# --------------------------------------------------------------------------

def check_terminal_receipt_uses_frozen_contract(text: str) -> None:
    """Later contract drift cannot veto receipts for terminal child results."""
    steps = _load(text)["jobs"]["dispatch"]["steps"]
    script = next(step["run"] for step in steps if step.get("id") == "deploy")
    watch_loop = (
        'for SERVICE in $SERVICES; do\n'
        '  watch_service "$SERVICE"\n'
        'done\n'
    )
    assert script.count(watch_loop) == 1, "terminal child-result loop must be explicit"
    before_receipt, receipt = script.split(watch_loop)
    # Keep the live contract guard immediately before digest-aware dispatch.
    assert (
        'if [ "$SUPPLY_SCHEMA" = "leaf.staging-supply-set.v3" ]; then\n'
        '    require_contract_still_latest\n'
        '    dispatch_args+=('
    ) in before_receipt
    assert "require_contract_still_latest" not in receipt, (
        "contract drift after terminal child results cannot veto receipt generation"
    )
    assert 'schema: "leaf.staging-converged.v2"' in receipt
    assert "surface-results/web.json surface-results/app.json > staging-converged.json" in receipt
    assert 'echo "converged=true" >> "$GITHUB_OUTPUT"' in receipt


def test_terminal_receipt_survives_contract_drift_after_child_success():
    check_terminal_receipt_uses_frozen_contract(_relay_text())


@pytest.mark.parametrize("regression", ["post-success-check", "missing-dispatch-check"])
def test_terminal_receipt_contract_boundary_regressions_are_caught(regression):
    if regression == "post-success-check":
        mutant = _mutate(
            "            # settled child deployments. Contract freshness gates dispatch,\n"
            "            # not publication of the frozen results already verified above.\n",
            "            # settled child deployments. Contract freshness gates dispatch,\n"
            "            # not publication of the frozen results already verified above.\n"
            "            require_contract_still_latest\n",
        )
    else:
        mutant = _mutate("              require_contract_still_latest\n", "")
    with pytest.raises(AssertionError):
        check_terminal_receipt_uses_frozen_contract(mutant)


def test_switch_off_preserves_the_web_app_product_path():
    wf = _load(_relay_text())
    wf["env"]["RELAY_FLEET_CONVERGENCE_ENABLED"] = "false"
    steps = wf["jobs"]["dispatch"]["steps"]
    deploy = next(s for s in steps if s.get("id") == "deploy")
    assert "RELAY_FLEET_CONVERGENCE_ENABLED" not in deploy["if"]
    assert set(re.findall(r'SERVICES="([^"]*)"', deploy["run"])) == {"web app", "app web"}
    assert 'automatic_surfaces: ["web", "app"]' in deploy["run"]
    assert 'full_fleet_identity_stamped: false' in deploy["run"]
    for step in steps:
        if step.get("id") in {"fleet", "fleet_result"} or step.get("uses") == "actions/checkout@v4":
            assert "env.RELAY_FLEET_CONVERGENCE_ENABLED == 'true'" in step["if"]
    for step in steps:
        if step["name"].startswith("Publish "):
            assert "RELAY_FLEET_CONVERGENCE_ENABLED" not in step["if"]


# --------------------------------------------------------------------------
# Mutation battery: each fixture is the real file with ONE regression applied,
# and the same check must report it.
# --------------------------------------------------------------------------

def _mutate(old: str, new: str) -> str:
    text = _relay_text()
    pattern = re.compile("^" + re.escape(old), re.MULTILINE)
    assert len(pattern.findall(text)) == 1, f"battery fixture drifted: {old!r}"
    return pattern.sub(lambda match: new, text)


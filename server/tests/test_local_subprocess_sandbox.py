"""The offline tool tier requires an explicit local runtime and offline opt-in."""
from __future__ import annotations

import sys
from pathlib import Path

from pytest import MonkeyPatch

SERVER_DIR = Path(__file__).resolve().parent.parent
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

import tool_loader  # noqa: E402


def test_local_subprocess_requires_both_flags(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setenv("LEAF_TOOL_SANDBOX_PROVIDER", " local-subprocess ")
    monkeypatch.delenv("LEAF_SANDBOX", raising=False)
    monkeypatch.setenv("LEAF_OFFLINE_MODE", " 1 ")
    monkeypatch.setenv("LEAF_RUNTIME_ENV", " LOCAL ")
    assert tool_loader._sandbox_tier() == "subprocess"

    monkeypatch.delenv("LEAF_OFFLINE_MODE")
    assert tool_loader._sandbox_tier() == "invalid"
    monkeypatch.setenv("LEAF_OFFLINE_MODE", "1")
    monkeypatch.delenv("LEAF_RUNTIME_ENV")
    assert tool_loader._sandbox_tier() == "invalid"
    monkeypatch.setenv("LEAF_RUNTIME_ENV", "production")
    assert tool_loader._sandbox_tier() == "invalid"


def test_existing_tool_tiers_are_unchanged(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setenv("LEAF_TOOL_SANDBOX_PROVIDER", "e2b")
    assert tool_loader._sandbox_tier() == "microvm"
    monkeypatch.delenv("LEAF_TOOL_SANDBOX_PROVIDER")
    monkeypatch.delenv("LEAF_SANDBOX", raising=False)
    assert tool_loader._sandbox_tier() == "off"

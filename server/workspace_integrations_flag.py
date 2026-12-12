"""Call-time switch for workspace integrations."""
import os


def workspace_integrations_enabled() -> bool:
    return os.environ.get("LEAF_WORKSPACE_INTEGRATIONS_ENABLED", "").strip().lower() in {
        "1", "true", "yes", "on",
    }

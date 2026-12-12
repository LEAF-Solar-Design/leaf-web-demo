"""Call-time switch for workspace integrations."""
import os


def is_staging() -> bool:
    return os.environ.get("LEAF_RUNTIME_ENV", "").strip().lower() == "staging"


def workspace_integrations_enabled() -> bool:
    value = os.environ.get("LEAF_WORKSPACE_INTEGRATIONS_ENABLED")
    if value is None:
        return is_staging()
    return value.strip().lower() in {"1", "true", "yes", "on"}

from __future__ import annotations

import os


def preferred_environment_value(preferred: str, legacy: str, default: str = "") -> str:
    """Return the preferred setting when present, otherwise its supported legacy alias."""
    preferred_value = os.getenv(preferred, "").strip()
    if preferred_value:
        return preferred_value
    return os.getenv(legacy, default).strip()

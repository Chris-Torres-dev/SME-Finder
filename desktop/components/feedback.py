from __future__ import annotations

import logging
import uuid


LOGGER = logging.getLogger("sme_finder")


def safe_error(exc: Exception, *, action: str) -> str:
    """Log technical detail and return a non-sensitive, traceable user message."""
    write_diagnostic_id = getattr(exc, "_sme_diagnostic_id", "")
    diagnostic_id = write_diagnostic_id or uuid.uuid4().hex[:10]
    if not write_diagnostic_id:
        LOGGER.error(
            "%s failed [diagnostic_id=%s exception_type=%s]",
            action,
            diagnostic_id,
            type(exc).__name__,
        )
    return f"{action} could not be completed. Try again. Diagnostic ID: {diagnostic_id}"

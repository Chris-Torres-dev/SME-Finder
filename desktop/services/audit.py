from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from security.redaction import scrub_metadata


@dataclass(frozen=True)
class AuditEvent:
    company_id: str | None
    actor_user_id: str | None
    action: str
    target_type: str = ""
    target_id: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))


class AuditLogger:
    def __init__(self) -> None:
        self.events: list[AuditEvent] = []

    def record(
        self,
        action: str,
        *,
        company_id: str | None = None,
        actor_user_id: str | None = None,
        target_type: str = "",
        target_id: str = "",
        metadata: dict[str, Any] | None = None,
    ) -> AuditEvent:
        event = AuditEvent(
            company_id=company_id,
            actor_user_id=actor_user_id,
            action=action,
            target_type=target_type,
            target_id=target_id,
            metadata=scrub_metadata(metadata or {}),
        )
        self.events.append(event)
        return event

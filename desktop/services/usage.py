from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from security.redaction import scrub_metadata


@dataclass(frozen=True)
class UsageEvent:
    company_id: str
    user_id: str | None
    event_type: str
    quantity: float = 1
    metadata: dict[str, Any] = field(default_factory=dict)
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))


class UsageTracker:
    def __init__(self) -> None:
        self.events: list[UsageEvent] = []

    def track(self, company_id: str, event_type: str, *, user_id: str | None = None, quantity: float = 1, metadata: dict[str, Any] | None = None) -> UsageEvent:
        event = UsageEvent(company_id, user_id, event_type, quantity, scrub_metadata(metadata or {}))
        self.events.append(event)
        return event

    def totals(self, company_id: str) -> dict[str, float]:
        totals: dict[str, float] = {}
        for event in self.events:
            if event.company_id != company_id:
                continue
            totals[event.event_type] = totals.get(event.event_type, 0) + event.quantity
        return totals

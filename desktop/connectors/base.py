from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol


@dataclass(frozen=True)
class SyncChange:
    external_id: str
    operation: str
    payload: dict


@dataclass(frozen=True)
class SyncResult:
    changes: list[SyncChange] = field(default_factory=list)
    next_state: dict = field(default_factory=dict)


class Connector(Protocol):
    connector_type: str

    def preview(self, state: dict) -> SyncResult:
        ...


class MockConnector:
    connector_type = "mock"

    def __init__(self, rows: list[dict] | None = None) -> None:
        self.rows = rows or []

    def preview(self, state: dict) -> SyncResult:
        last_seen = int(state.get("last_seen", 0) or 0)
        changes = [
            SyncChange(str(index), "upsert", row)
            for index, row in enumerate(self.rows, start=1)
            if index > last_seen
        ]
        return SyncResult(changes=changes, next_state={"last_seen": last_seen + len(changes)})

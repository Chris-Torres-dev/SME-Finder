from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from models.saas import ProviderKind


@dataclass(frozen=True)
class ProviderConfig:
    provider: ProviderKind = ProviderKind.NONE
    model: str = ""
    base_url: str = ""
    configured: bool = False
    extraction_model: str = ""
    chat_model: str = ""
    key_last4: str = ""
    last_tested_at: str = ""
    last_test_status: str = ""
    last_error_code: str = ""


class AIProvider(Protocol):
    kind: ProviderKind

    def test_connection(self) -> bool:
        ...

    def extract_candidate_json(self, text: str, *, filename: str = "") -> dict:
        ...

    def suggest_schema_mapping(self, headers: list[str], sample_rows: list[dict]) -> dict[str, str]:
        ...


class NoAIProvider:
    kind = ProviderKind.NONE

    def test_connection(self) -> bool:
        return True

    def extract_candidate_json(self, text: str, *, filename: str = "") -> dict:
        raise RuntimeError("AI extraction requires a configured company provider.")

    def suggest_schema_mapping(self, headers: list[str], sample_rows: list[dict]) -> dict[str, str]:
        return {}

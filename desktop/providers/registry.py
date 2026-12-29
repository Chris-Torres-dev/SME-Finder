from __future__ import annotations

from dataclasses import dataclass

from models.saas import ProviderKind
from providers.base import NoAIProvider, ProviderConfig
from providers.gemini import GeminiProvider


@dataclass
class MockProvider:
    kind: ProviderKind
    valid: bool = True

    def test_connection(self) -> bool:
        return self.valid

    def extract_candidate_json(self, text: str, *, filename: str = "") -> dict:
        if not self.valid:
            raise RuntimeError("Provider connection failed.")
        first_line = next((line.strip() for line in text.splitlines() if line.strip()), "")
        return {
            "candidate_name": first_line,
            "source_type": "AI Extracted",
            "resume_information": text[:500],
            "linkedin_information": "",
            "notes": "",
            "review_flag": "" if first_line else "Needs attention",
            "review_reason": "" if first_line else "Candidate name missing",
        }

    def suggest_schema_mapping(self, headers: list[str], sample_rows: list[dict]) -> dict[str, str]:
        mapping = {}
        for header in headers:
            key = header.strip().lower()
            if key in {"name", "candidate name", "full name"}:
                mapping[header] = "Name"
            elif "linkedin" in key:
                mapping[header] = "LinkedIn Info"
            elif "resume" in key:
                mapping[header] = "Resume Info"
            elif "note" in key:
                mapping[header] = "Notes"
        return mapping


def provider_for_config(config: ProviderConfig):
    if config.provider == ProviderKind.NONE or not config.configured:
        return NoAIProvider()
    if config.provider == ProviderKind.GEMINI:
        return GeminiProvider(
            api_key="",
            extraction_model=config.extraction_model or config.model or "gemini-2.5-flash",
            chat_model=config.chat_model or "gemini-2.5-flash-lite",
        )
    return MockProvider(config.provider)

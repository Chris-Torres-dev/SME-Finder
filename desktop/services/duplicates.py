from __future__ import annotations

import re
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from typing import Any

import roster_service


@dataclass(frozen=True)
class DuplicateMatch:
    existing_candidate: dict[str, Any]
    reasons: list[str] = field(default_factory=list)
    score: float = 0


EMAIL_RE = re.compile(r"\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b", re.IGNORECASE)
PHONE_RE = re.compile(r"(?:\+?1[\s.-]?)?(?:\(?\d{3}\)?[\s.-]?)\d{3}[\s.-]?\d{4}")


def _norm(value: str) -> str:
    return roster_service.normalize_name(value)


def _signals(candidate: dict[str, Any]) -> dict[str, set[str]]:
    text = "\n".join(str(candidate.get(field, "")) for field in ("canonical_name", "linkedin_info", "resume_info", "notes"))
    linkedin = {
        roster_service.normalize_linkedin_profile(match.group(0))
        for match in roster_service.LINKEDIN_PROFILE_RE.finditer(text)
    }
    linkedin.add(roster_service.normalize_linkedin_profile(candidate.get("linkedin_url")))
    text = roster_service.LINKEDIN_PROFILE_RE.sub(" ", text)
    return {
        "emails": {item.lower() for item in EMAIL_RE.findall(text)},
        "linkedin": linkedin - {""},
        "phones": {re.sub(r"\D+", "", item)[-10:] for item in PHONE_RE.findall(text)},
    }


def find_duplicates(incoming: dict[str, Any], existing: list[dict[str, Any]]) -> list[DuplicateMatch]:
    incoming_name = _norm(incoming.get("canonical_name") or incoming.get("Name") or "")
    incoming_signals = _signals(incoming)
    matches: list[DuplicateMatch] = []
    for candidate in existing:
        reasons: list[str] = []
        score = 0.0
        signals = _signals(candidate)
        if incoming_signals["emails"] & signals["emails"]:
            reasons.append("Exact email match")
            score += 100
        if incoming_signals["linkedin"] & signals["linkedin"]:
            reasons.append("Exact LinkedIn URL match")
            score += 100
        if incoming_signals["phones"] & signals["phones"]:
            reasons.append("Exact phone match")
            score += 80
        existing_name = _norm(candidate.get("canonical_name", ""))
        if incoming_name and incoming_name == existing_name:
            reasons.append("Exact normalized name match")
            score += 65
        elif incoming_name and existing_name:
            similarity = SequenceMatcher(None, incoming_name, existing_name).ratio()
            if similarity >= 0.88:
                reasons.append("Similar name")
                score += similarity * 50
        if reasons:
            matches.append(DuplicateMatch(candidate, reasons, score))
    return sorted(matches, key=lambda item: item.score, reverse=True)


def merge_candidate(existing: dict[str, Any], incoming: dict[str, Any]) -> dict[str, Any]:
    merged = dict(existing)
    for field in ("linkedin_info", "resume_info", "notes", "review_reason"):
        current = roster_service.clean_value(merged.get(field))
        new = roster_service.clean_value(incoming.get(field) or incoming.get(field.replace("_info", " information"), ""))
        if new and new not in current:
            merged[field] = f"{current}\n{new}".strip() if current else new
    evidence = list(existing.get("candidate_evidence") or [])
    seen = {(item.get("source_type"), item.get("content")) for item in evidence if isinstance(item, dict)}
    for item in incoming.get("candidate_evidence") or []:
        if not isinstance(item, dict):
            continue
        key = (item.get("source_type"), item.get("content"))
        if key not in seen:
            evidence.append(item)
            seen.add(key)
    merged["candidate_evidence"] = evidence
    return merged

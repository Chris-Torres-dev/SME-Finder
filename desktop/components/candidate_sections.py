"""Single source of truth for the seven user-facing candidate sections.

The candidate schema stores structured, typed fields (``skills_json``,
``education_json``, ``current_title`` ...). Users see exactly seven clean
sections: Name, Source, Information, Title, Experience, Education, Skills.

Every surface that needs to know which database fields make up a section --
People Database detail/edit, manual creation, Review, Scout evidence labels,
import mapping, and export -- imports this module instead of re-deriving its
own list. That is the whole point of this module: one definition, not seven
surfaces quietly drifting apart.

This module has no dependency on Streamlit, Supabase, or any other project
module, so every other layer (roster_service, cloud_db, ai_service, pages/*)
can import it without risk of a circular import.
"""

from __future__ import annotations

import json
import re
from typing import Any


NOT_PROVIDED = "Not provided"

# The exact seven sections, in the exact required order.
SECTION_ORDER: list[str] = [
    "Name",
    "Source",
    "Information",
    "Title",
    "Experience",
    "Education",
    "Skills",
]

# Scalar (single-value text) database fields that belong to each section.
SECTION_SCALAR_FIELDS: dict[str, list[str]] = {
    "Name": ["canonical_name", "preferred_name"],
    "Source": ["source_type", "linkedin_pdf", "resume_pdf", "zip_linkedin_source_path", "zip_resume_source_paths"],
    "Information": ["email", "phone", "linkedin_url", "portfolio_url", "github_url", "location"],
    "Title": ["current_title", "current_company"],
    "Experience": [],
    "Education": [],
    "Skills": [],
}

# JSON list-valued database fields that belong to each section.
SECTION_LIST_FIELDS: dict[str, list[str]] = {
    "Name": [],
    "Source": ["source_documents_json", "evidence_records_json"],
    "Information": ["professional_links_json"],
    "Title": [],
    "Experience": ["work_experience_json", "projects_json", "roles_json"],
    "Education": ["education_json", "certifications_json", "licenses_json"],
    "Skills": ["skills_json", "languages_json"],
}

# Fields that exist on a candidate but do not belong to any of the seven
# sections. They remain stored and searchable; the UI renders them in a
# clearly separate "Additional information" area rather than forcing them
# into one of the seven sections (which would misattribute their content).
ADDITIONAL_INFO_FIELDS: list[str] = [
    "professional_summary",
    "personal_biography",
    "resume_info",
    "linkedin_info",
    "notes",
]

# Contact-PII fields that must never be placed in an external provider prompt,
# logged, or included in usage metadata, even though they are fully visible to
# an authorized user inside the application (Information section, search).
CONTACT_PII_FIELDS: frozenset[str] = frozenset({"email", "phone"})


def section_fields(section: str) -> list[str]:
    """All database fields (scalar + list) that belong to ``section``."""
    return list(SECTION_SCALAR_FIELDS.get(section, [])) + list(SECTION_LIST_FIELDS.get(section, []))


def all_section_fields() -> list[str]:
    """Every database field belonging to any of the seven sections, in order."""
    fields: list[str] = []
    for section in SECTION_ORDER:
        for field in section_fields(section):
            if field not in fields:
                fields.append(field)
    return fields


def all_searchable_fields() -> list[str]:
    """Fields Standard Search / Scout evidence-building should scan.

    Includes every seven-section field plus the additional-information
    fields that remain outside the seven sections but stay searchable.
    """
    return all_section_fields() + list(ADDITIONAL_INFO_FIELDS)


def filter_candidate_search(query: str, candidates: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Require every nonempty comma-separated substring to match a searchable field."""
    terms = [term.strip() for term in (query or "").lower().split(",") if term.strip()]
    if not terms:
        return candidates
    fields = tuple(dict.fromkeys(all_searchable_fields() + ["review_flag", "review_reason"]))
    return [
        candidate
        for candidate in candidates
        if all(any(term in str(candidate.get(field, "")).lower() for field in fields) for term in terms)
    ]


def json_list(value: Any) -> list[str]:
    """Best-effort parse of a JSON list column into a list of clean strings."""
    if isinstance(value, list):
        items = value
    else:
        try:
            items = json.loads(value or "[]")
        except (TypeError, ValueError):
            return []
        if not isinstance(items, list):
            return []
    result = []
    for item in items:
        if isinstance(item, dict):
            # Structured list entries (e.g. an evidence/source record) are
            # rendered as their most informative text value rather than a
            # raw Python repr of the dict.
            text = str(item.get("text") or item.get("entry") or item.get("value") or item.get("url") or item.get("filename") or "").strip()
            if not text:
                text = "; ".join(f"{k}: {v}" for k, v in item.items() if v not in (None, "", [], {}))
        else:
            text = str(item).strip()
        if text:
            result.append(text)
    return result


def _clean(value: Any) -> str:
    text = str(value or "").strip()
    return "" if text.lower() in {"", "nan", "none", "null"} else text


_SOURCE_TYPE_TOKENS = {
    "resume", "cv", "linkedin", "linkedin_profile", "linkedin_export",
    "combined", "narrative_profile", "master_roster", "manual",
}
_SOURCE_URL_RE = re.compile(r"(?:https?://\S+|zip://.+)", re.IGNORECASE)
_SOURCE_FILE_RE = re.compile(
    r"^(?:[A-Za-z]:[\\/])?[^|<>\r\n]+\.(?:pdf|docx?|rtf|txt|csv|xlsx?|json|zip)\s*$",
    re.IGNORECASE,
)
_SOURCE_LABEL_RE = re.compile(
    r"^(?:(?:linkedin|resume|cv)\s+source|(?:original|uploaded)\s+(?:source\s+)?(?:file|filename|path|url)|source(?:\s+(?:file|filename|path|url))?)\s*:\s*(.+)$",
    re.IGNORECASE,
)


def _dedupe_lines(lines: list[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for line in lines:
        clean = _clean(line)
        key = " ".join(clean.casefold().split())
        if key and key not in seen:
            seen.add(key)
            result.append(clean)
    return result


def _source_value_parts(value: Any) -> list[str]:
    if isinstance(value, list):
        return [_clean(item) for item in value if _clean(item)]
    text = _clean(value)
    if not text:
        return []
    try:
        parsed = json.loads(text)
    except (TypeError, ValueError):
        parsed = None
    if isinstance(parsed, list):
        return [_clean(item) for item in parsed if _clean(item)]
    return [_clean(part) for part in re.split(r"[\r\n;]+", text) if _clean(part)]


def _is_source_reference(line: str) -> bool:
    clean = _clean(line)
    if not clean or len(clean) > 500:
        return False
    token = clean.casefold().replace("-", "_").replace(" ", "_")
    if token in _SOURCE_TYPE_TOKENS:
        return True
    if _SOURCE_URL_RE.fullmatch(clean) or _SOURCE_FILE_RE.fullmatch(clean):
        return True
    label_match = _SOURCE_LABEL_RE.match(clean)
    return bool(label_match and _is_source_reference(label_match.group(1)))


def _source_lines(candidate: dict[str, Any]) -> list[str]:
    """Render provenance references only; never render evidence/profile text."""
    lines: list[str] = []
    source_type = _clean(candidate.get("source_type"))
    if source_type:
        lines.append(source_type)

    for field in ("linkedin_pdf", "resume_pdf", "zip_linkedin_source_path", "zip_resume_source_paths"):
        lines.extend(part for part in _source_value_parts(candidate.get(field)) if _is_source_reference(part))

    structured_document_lines: list[str] = []
    evidence_reference_lines: list[str] = []
    authoritative_structured_reference = False
    for field in ("source_documents_json", "evidence_records_json"):
        target_lines = structured_document_lines if field == "source_documents_json" else evidence_reference_lines
        value = candidate.get(field)
        if isinstance(value, list):
            items = value
        else:
            try:
                items = json.loads(value or "[]")
            except (TypeError, ValueError):
                items = []
        if not isinstance(items, list):
            continue
        for item in items:
            if isinstance(item, dict):
                label = _clean(item.get("label"))
                reference_key = next(
                    (
                        key
                        for key in ("url", "source_url", "path", "filename", "original_filename")
                        if _clean(item.get(key))
                    ),
                    "",
                )
                if field == "source_documents_json" and label and set(item) == {"label"}:
                    # A spreadsheet Source can be a plain attribution without a file or URL.
                    target_lines.append(label)
                    continue
                if label and reference_key:
                    labelled_reference = f"{label.rstrip(':')}: {_clean(item.get(reference_key))}"
                    if _is_source_reference(labelled_reference):
                        target_lines.append(labelled_reference)
                        if field == "source_documents_json":
                            authoritative_structured_reference = True
                for key in ("filename", "original_filename", "path", "url", "label", "source", "text"):
                    if label and reference_key and key in {"label", reference_key}:
                        continue
                    for part in _source_value_parts(item.get(key)):
                        if _is_source_reference(part):
                            target_lines.append(part)
                            if field == "source_documents_json" and key in {"url", "path"}:
                                authoritative_structured_reference = True
            else:
                for part in _source_value_parts(item):
                    if _is_source_reference(part):
                        target_lines.append(part)
                        if field == "source_documents_json" and _SOURCE_URL_RE.fullmatch(part):
                            authoritative_structured_reference = True
    # Structured source-document records are authoritative for clean display.
    # Raw/mechanical evidence remains stored, but its physically wrapped path
    # fragments must not leak into Source when complete structured references
    # are already available.
    lines.extend(structured_document_lines)
    if not authoritative_structured_reference:
        lines.extend(evidence_reference_lines)
    return _dedupe_lines(lines)


def _experience_lines(candidate: dict[str, Any]) -> list[str]:
    primary = _dedupe_lines(json_list(candidate.get("work_experience_json")))
    result = list(primary)
    normalized_primary = [" ".join(line.casefold().split()) for line in primary]
    for field in ("projects_json", "roles_json"):
        for line in json_list(candidate.get(field)):
            clean = _clean(line)
            normalized = " ".join(clean.casefold().split())
            if not normalized or any(normalized in existing for existing in normalized_primary):
                continue
            result.append(clean)
            normalized_primary.append(normalized)
    return _dedupe_lines(result)


def section_lines(candidate: dict[str, Any], section: str) -> list[str]:
    """Every populated line belonging to ``section``, in a stable order.

    Each line is independently traceable to the database field it came from
    -- no section blends more than one candidate's data, and nothing is
    invented: a field that is blank contributes no line at all.
    """
    if section == "Source":
        return _source_lines(candidate)
    if section == "Title":
        # current_title/current_company are joined on one line with the same
        # unambiguous " at " separator the import parser looks for, so an
        # export/reimport round trip recovers both fields rather than
        # mashing them across two lines with no recoverable separator.
        title = _clean(candidate.get("current_title"))
        company = _clean(candidate.get("current_company"))
        if title and company:
            return [f"{title} at {company}"]
        return [value for value in (title, company) if value]
    if section == "Experience":
        return _experience_lines(candidate)
    lines: list[str] = []
    for field in SECTION_SCALAR_FIELDS.get(section, []):
        value = _clean(candidate.get(field))
        if value:
            lines.append(value)
    for field in SECTION_LIST_FIELDS.get(section, []):
        lines.extend(json_list(candidate.get(field)))
    return _dedupe_lines(lines)


def section_text(candidate: dict[str, Any], section: str) -> str:
    """Human-readable multi-line text for one section, or ``Not provided``."""
    lines = section_lines(candidate, section)
    return "\n".join(lines) if lines else NOT_PROVIDED


def all_sections_text(candidate: dict[str, Any]) -> dict[str, str]:
    """``section_text`` for every one of the seven sections, in order."""
    return {section: section_text(candidate, section) for section in SECTION_ORDER}


def searchable_text(candidate: dict[str, Any]) -> str:
    """All section + additional-information text concatenated for local search.

    This is local-search text only. It legitimately includes contact PII
    (email/phone) so an authorized user can find a candidate by those
    fields -- it must never be forwarded verbatim into a provider prompt.
    See ``provider_safe_evidence`` for the redacted counterpart.
    """
    parts: list[str] = []
    for section in SECTION_ORDER:
        parts.extend(section_lines(candidate, section))
    for field in ADDITIONAL_INFO_FIELDS:
        value = _clean(candidate.get(field))
        if value:
            parts.append(value)
    return "\n".join(parts)


def has_any_section_content(candidate: dict[str, Any]) -> bool:
    return any(section_lines(candidate, section) for section in SECTION_ORDER if section != "Name")


def field_section_map() -> dict[str, str]:
    """Reverse lookup: database field name -> the one section it belongs to."""
    mapping: dict[str, str] = {}
    for section in SECTION_ORDER:
        for f in SECTION_SCALAR_FIELDS.get(section, []) + SECTION_LIST_FIELDS.get(section, []):
            mapping[f] = section
    return mapping


def section_for_field(field_name: str) -> str:
    """The section a database field belongs to, or "" if it is outside all seven."""
    return field_section_map().get(field_name, "")

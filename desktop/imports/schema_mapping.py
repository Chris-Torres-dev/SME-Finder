from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import pandas as pd


# The seven exact user-facing sections (Part 3 of the seven-section contract)
# plus the legacy internal fields that must keep working for older workbooks.
# "Name" is shared with the legacy list; every other legacy target maps to a
# database field that sits outside the seven sections (Notes, Include,
# Review Flag/Reason) or to the raw resume/LinkedIn text columns that Part 2
# explicitly preserves.
SEVEN_SECTION_FIELDS = ["Name", "Source", "Information", "Title", "Experience", "Education", "Skills"]

# Common directory/contact-list fields that do not map one-to-one onto the
# seven user-facing sections.  They remain explicit mapping targets so several
# useful source columns can be preserved without forcing multiple columns into
# one destination in the review UI.  ``normalize_tabular_import`` composes
# these fields into Source/Information/Title after mapping.
DIRECTORY_FIELDS = ["Participant Type", "Company", "LinkedIn", "Instagram", "Facebook", "Twitter"]

NORMALIZED_FIELDS = SEVEN_SECTION_FIELDS + DIRECTORY_FIELDS + [
    "Source Type",
    "LinkedIn Info preview",
    "Resume Info preview",
    "Notes",
    "Include",
    "Review Flag",
    "Review Reason",
]

IGNORE_FIELD = "__ignore__"
IGNORE_LABEL = "Ignore / do not import"
IGNORED_MAPPING_VALUES = {"", IGNORE_FIELD, IGNORE_LABEL, None}

# NOTE on the historical "Source" -> "Source Type" bug: a column literally
# named "Source" used to auto-suggest the "Source Type" target, which the
# importer then discarded and replaced with a hardcoded "master_roster"
# category. The mapping preview looked successful while real provenance was
# silently thrown away. "Source Type" now recognizes only the unambiguous
# phrase "source type"; a bare "source" (or "sources"/"source files"/
# "provenance"/"source documents"/"evidence") suggests the real "Source"
# section instead, whose content is preserved verbatim (see
# roster_service.normalize_seven_section_frame).
HEADER_ALIASES = {
    "Name": {"name", "candidate name", "full name", "candidate"},
    "Source": {"source", "sources", "source files", "source documents", "provenance", "evidence"},
    "Information": {"information", "contact", "contact information", "contact info"},
    "Title": {"title", "job title", "current title", "current role", "role"},
    "Experience": {"experience", "work experience", "practical experience"},
    "Education": {"education", "education and certifications", "learning"},
    "Skills": {"skills", "abilities"},
    "Source Type": {"source type"},
    "LinkedIn Info preview": {"linkedin info", "linked in resume info", "linkedin resume info"},
    "Resume Info preview": {"resume", "resume info", "normal resume info", "cv"},
    "Notes": {"notes", "note", "comments"},
    "Include": {"include", "include status", "active"},
    "Review Flag": {"review flag", "flag"},
    "Review Reason": {"review reason", "reason"},
    "Participant Type": {"participant type", "participant_type", "company type", "organization type", "organisation type"},
    "Company": {"company", "organization", "organisation", "employer"},
    "LinkedIn": {"linkedin", "linked in", "linkedin url", "linkedin profile", "linkedin profile url"},
    "Instagram": {"instagram", "instagram url", "instagram profile"},
    "Facebook": {"facebook", "facebook url", "facebook profile"},
    "Twitter": {"twitter", "twitter url", "twitter profile", "x", "x url", "x profile"},
}


@dataclass(frozen=True)
class MappingPreview:
    headers: list[str]
    sample_rows: list[dict[str, Any]]
    suggested_mapping: dict[str, str]


def suggest_mapping(headers: list[str]) -> dict[str, str]:
    mapping: dict[str, str] = {}
    for header in headers:
        normalized = " ".join(header.strip().lower().replace("&", "and").split())
        mapping[header] = IGNORE_FIELD
        for target, aliases in HEADER_ALIASES.items():
            if normalized in aliases:
                mapping[header] = target
                break
    return mapping


def preview_dataframe(df: pd.DataFrame, max_rows: int = 5) -> MappingPreview:
    sample = df.head(max_rows).fillna("").to_dict("records")
    return MappingPreview(list(df.columns), sample, suggest_mapping([str(col) for col in df.columns]))


def is_ignored_mapping(target: str | None) -> bool:
    return target in IGNORED_MAPPING_VALUES


def validate_mapping(mapping: dict[str, str | None]) -> list[str]:
    destinations: dict[str, list[str]] = {}
    for source, target in mapping.items():
        if is_ignored_mapping(target):
            continue
        if target not in NORMALIZED_FIELDS:
            continue
        destinations.setdefault(target, []).append(source)

    errors = []
    for target, sources in destinations.items():
        if len(sources) > 1:
            joined = ", ".join(sources)
            errors.append(f"Multiple source columns map to {target}: {joined}. Choose one or set extras to Ignore.")
    return errors


def populated_ignored_columns(df: pd.DataFrame, mapping: dict[str, str]) -> list[str]:
    """Columns mapped to Ignore that actually contain data in this file.

    A populated column mapped to Ignore must block import (or require an
    explicit confirmation) rather than silently disappearing -- this is what
    let real Source provenance vanish behind a "successful" preview before.
    An empty/unmapped column is safe to ignore.
    """
    blocked: list[str] = []
    for source, target in mapping.items():
        if not is_ignored_mapping(target):
            continue
        if source not in df.columns:
            continue
        column = df[source]
        if column.astype(str).str.strip().replace({"nan": "", "None": ""}).ne("").any():
            blocked.append(source)
    return blocked


def apply_mapping(df: pd.DataFrame, mapping: dict[str, str]) -> pd.DataFrame:
    errors = validate_mapping(mapping)
    if errors:
        raise ValueError(" ".join(errors))

    rows = []
    for _, row in df.iterrows():
        output = {field: "" for field in NORMALIZED_FIELDS}
        for source, target in mapping.items():
            if source in df.columns and not is_ignored_mapping(target) and target in output:
                output[target] = row.get(source, "")
        rows.append(output)
    return pd.DataFrame(rows, columns=NORMALIZED_FIELDS)

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import unquote

import pandas as pd

import db
import parser
from components.candidate_sections import SECTION_ORDER


NO_INFO = "No info provided"

ROSTER_ALIASES = {
    "Candidate Name": "Name",
    "Full Name": "Name",
    "Linked in Resume PDF": "LinkedIn PDF",
    "LinkedIn Resume PDF": "LinkedIn PDF",
    "LinkedIn PDF Link": "LinkedIn PDF",
    "Linked in Resume info": "LinkedIn Info",
    "LinkedIn Resume Info": "LinkedIn Info",
    "Normal Resume": "Resume PDF",
    "Normal Resume PDF": "Resume PDF",
    "Resume PDF Link": "Resume PDF",
    "Normal Resume Info": "Resume Info",
    "Resume Info": "Resume Info",
}

FAKE_CANDIDATE_NAMES = {
    "Job Simulation",
    "Managed Servers",
    "Generative AI",
    "National Merit Scholar",
    "Dean's Honor List",
    "Impact Investing Fellowship",
    "Identity Governance",
    "Prompt Engineering",
    "Life Sciences",
    "Feature Engineering",
    "Power Plant Reliability",
    "IT Services",
    "Chief Marketing Officer",
    "Student Welfare",
    "Hazardous Substances",
    "Problem Solving",
    "Interface Club",
    "MIPS Assembly",
    "Staff Occupational Therapist",
}

_NAME_TOKEN_RE = re.compile(r"[^\W\d_][^\W\d_.'’\-]*", re.UNICODE)


def clean_value(value: Any, default: str = "") -> str:
    if value is None:
        return default
    try:
        if pd.isna(value):
            return default
    except (TypeError, ValueError):
        pass
    text = str(value).strip()
    if text.lower() in {"", "nan", "none", "null"}:
        return default
    return text


def normalize_name(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", clean_value(name).lower()).strip()


def is_blocked_name(name: str) -> bool:
    clean = " ".join(clean_value(name).split())
    if not clean:
        return True
    if clean in FAKE_CANDIDATE_NAMES:
        return True
    if db.blocked_candidate_name(clean):
        return True
    if parser.is_fake_name(clean):
        return True
    return False


def is_plausible_candidate_name(name: str) -> bool:
    clean = " ".join(clean_value(name).split())
    if is_blocked_name(clean):
        return False
    parts = _NAME_TOKEN_RE.findall(clean.replace(",", " "))
    return 2 <= len(parts) <= 6


# ---------------------------------------------------------------------------
# Seven-section import (Name / Source / Information / Title / Experience /
# Education / Skills). This is additive: ``normalize_roster_frame`` above is
# untouched and keeps serving the legacy internal column names exactly as
# before. This section is used only when a workbook is mapped to one or more
# of the new headings (see imports/processing.py).
# ---------------------------------------------------------------------------

_EMAIL_RE = re.compile(r"\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b", re.IGNORECASE)
_PHONE_RE = re.compile(r"(?<!\d)(?:\+?1[\s.-]?)?(?:\(?\d{3}\)?[\s.-]?)\d{3}[\s.-]?\d{4}(?:\s*(?:x|ext\.?)\s*\d{1,6})?")
_LINKEDIN_PROFILE = (
    r"(?ai:(?:https?://)?(?:(?:www|[a-z]{2})\.)?linkedin\.com/in/)"
    r"(?P<slug>(?:[\w-]|%[0-9a-fA-F]{2})+)/*(?:[?#][^\s<>]*)?"
)
LINKEDIN_PROFILE_RE = re.compile(
    rf"(?<![\w./:@%?=&-]){_LINKEDIN_PROFILE}(?=$|[\s,;)>\]]|\.(?=\s|$))",
)
_URL_RE = re.compile(rf"https?://[^\s,;]+|{LINKEDIN_PROFILE_RE.pattern}", re.IGNORECASE)
_LABEL_PREFIX_RE = re.compile(r"^[A-Za-z][A-Za-z /]{0,30}:\s*")
_INLINE_LOCATION_RE = re.compile(
    r"^[A-Za-z][A-Za-z .'-]{1,60},\s*[A-Za-z]{2,30}(?:\s+\d{5}(?:-\d{4})?)?$"
)
_CONTACT_LABELS = {
    "phone", "mobile", "cell", "email", "e-mail", "linkedin", "github",
    "portfolio", "website", "web", "location", "city", "city / state", "city/state",
}
_SOURCE_TYPE_ALIASES = {
    "resume": "resume",
    "cv": "resume",
    "linkedin": "linkedin_profile",
    "linkedin_profile": "linkedin_profile",
    "linkedin_export": "linkedin_profile",
    "combined": "combined",
    "merged": "combined",
    "resume_linkedin": "combined",
    "linkedin_resume": "combined",
    "narrative_profile": "narrative_profile",
    "profile": "narrative_profile",
    "manual": "narrative_profile",
    "master_roster": "master_roster",
}
_SOURCE_REFERENCE_LABEL_RE = re.compile(
    r"^(linkedin\s+source|resume\s+source|cv\s+source|source\s+file|source\s+url)\s*:\s*(.+)$",
    re.IGNORECASE,
)
_SOURCE_REFERENCE_URL_RE = re.compile(r"^(?:https?://|zip://).+", re.IGNORECASE)


def _split_lines(text: str) -> list[str]:
    """Split a cell into entries: one per newline, or one per ';' if no newline exists."""
    if not text:
        return []
    if "\n" in text:
        parts = text.splitlines()
    else:
        parts = text.split(";") if ";" in text else [text]
    # A numbered-list marker requires whitespace after its punctuation. Without
    # that boundary, decimal text such as ``4.00`` was mistaken for item ``4.``
    # and corrupted to ``00``.
    return [re.sub(r"^[\-*•]\s*|^\d+[.)]\s+", "", part).strip() for part in parts if part.strip()]


def _split_explicit_entries(text: str) -> list[str]:
    """Split only explicit lines/bullets; semicolons remain descriptive text."""
    if not text:
        return []
    parts = text.splitlines() if "\n" in text else [text]
    return [re.sub(r"^[\-*•]\s*|^\d+[.)]\s+", "", part).strip() for part in parts if part.strip()]


def _dedupe_preserve_order(values: list[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for value in values:
        key = value.strip().lower()
        if key and key not in seen:
            seen.add(key)
            result.append(value.strip())
    return result


def _is_unambiguous_source_reference(value: str) -> bool:
    clean = value.strip()
    if _SOURCE_REFERENCE_URL_RE.match(clean):
        return True
    match = _SOURCE_REFERENCE_LABEL_RE.match(clean)
    return bool(match and match.group(2).strip())


def _split_source_references(text: str) -> list[str]:
    """Split only lines whose pipe parts are all explicit source references."""
    references: list[str] = []
    raw_lines = text.splitlines() if "\n" in text else (text.split(";") if ";" in text else [text])
    for line in raw_lines:
        clean_line = line.strip()
        if not clean_line:
            continue
        pipe_parts = [part.strip() for part in clean_line.split("|") if part.strip()]
        if len(pipe_parts) > 1 and all(_is_unambiguous_source_reference(part) for part in pipe_parts):
            references.extend(pipe_parts)
        else:
            references.append(clean_line)
    return _dedupe_preserve_order(references)


@dataclass
class ParsedSection:
    source_documents: list[dict[str, str]] = field(default_factory=list)
    evidence_records: list[dict[str, str]] = field(default_factory=list)
    email: str = ""
    phone: str = ""
    linkedin_url: str = ""
    github_url: str = ""
    portfolio_url: str = ""
    location: str = ""
    professional_links: list[str] = field(default_factory=list)
    current_title: str = ""
    current_company: str = ""
    work_experience: list[str] = field(default_factory=list)
    education: list[str] = field(default_factory=list)
    certifications: list[str] = field(default_factory=list)
    licenses: list[str] = field(default_factory=list)
    skills: list[str] = field(default_factory=list)
    languages: list[str] = field(default_factory=list)


def parse_source_cell(raw: str) -> tuple[list[dict[str, str]], list[dict[str, str]]]:
    """Preserve the Source cell verbatim while extracting individual references.

    The complete original text is always kept in ``evidence_records`` so
    nothing is lost even when a reference cannot be cleanly split out. Split
    entries are only created where separators are unambiguous (newline or
    semicolon) -- never on a bare comma, which could belong to a title.
    """
    text = clean_value(raw)
    if not text:
        return [], []
    documents: list[dict[str, str]] = []
    seen_documents: set[tuple[str, str]] = set()
    for ref in _split_source_references(text):
        label_match = _SOURCE_REFERENCE_LABEL_RE.match(ref)
        if label_match:
            label = label_match.group(1).strip()
            value = label_match.group(2).strip()
            reference_key = "url" if _SOURCE_REFERENCE_URL_RE.match(value) else "filename"
            document = {"label": label, reference_key: value}
        elif _SOURCE_REFERENCE_URL_RE.match(ref):
            document = {"url": ref}
        elif _URL_RE.search(ref):
            document = {"url": ref}
        elif re.search(r"\.(pdf|docx?|csv|xlsx?|txt|zip)$", ref, re.IGNORECASE):
            document = {"filename": ref}
        else:
            document = {"label": ref}
        marker = (
            str(document.get("label") or "").casefold(),
            str(document.get("url") or document.get("filename") or "").casefold(),
        )
        if marker not in seen_documents:
            seen_documents.add(marker)
            documents.append(document)
    evidence = [{"text": text, "source": "import"}]
    return documents, evidence


def source_type_from_cell(raw: str) -> str:
    """Read an explicit normalized source-type token from a Source cell."""
    for line in clean_value(raw).splitlines():
        token = line.strip().casefold().replace("-", "_").replace(" ", "_")
        if token in _SOURCE_TYPE_ALIASES:
            return _SOURCE_TYPE_ALIASES[token]
    return ""


def parse_information_cell(raw: str) -> ParsedSection:
    """Extract clearly recognizable contact fields; preserve everything else verbatim."""
    result = ParsedSection()
    text = clean_value(raw)
    if not text:
        return result
    seen_emails: set[str] = set()
    seen_phones: set[str] = set()
    seen_urls: set[str] = set()
    raw_lines = text.splitlines() if "\n" in text else [text]
    for raw_line in raw_lines:
        segments = [segment.strip() for segment in raw_line.split("|") if segment.strip()]
        if len(segments) > 1 and not result.location:
            first_segment = segments[0]
            later_labels = []
            for segment in segments[1:]:
                match = _LABEL_PREFIX_RE.match(segment)
                if match:
                    later_labels.append(match.group(0).split(":", 1)[0].strip().lower())
            if (
                any(label in _CONTACT_LABELS for label in later_labels)
                and _INLINE_LOCATION_RE.fullmatch(first_segment)
                and not _EMAIL_RE.search(first_segment)
                and not _PHONE_RE.search(first_segment)
                and not _URL_RE.search(first_segment)
                and not _LABEL_PREFIX_RE.match(first_segment)
            ):
                result.location = first_segment
                segments = segments[1:]

        for line in segments:
            handled = False
            # URLs are checked on the raw segment first: the label-prefix strip
            # below would otherwise mistake the "https:" scheme for a label.
            for match in _URL_RE.finditer(line):
                url = match.group(0)
                key = url.casefold()
                if key in seen_urls:
                    handled = True
                    continue
                seen_urls.add(key)
                domain = re.sub(r"^https?://(www\.)?", "", url, flags=re.IGNORECASE).split("/", 1)[0].lower()
                if normalize_linkedin_profile(url) and not result.linkedin_url:
                    result.linkedin_url = url
                elif "github.com" in domain and not result.github_url:
                    result.github_url = url
                elif not result.portfolio_url and "linkedin.com" not in domain and "github.com" not in domain:
                    result.portfolio_url = url
                else:
                    result.professional_links.append(url)
                handled = True

            label_match = _LABEL_PREFIX_RE.match(line)
            label = label_match.group(0).split(":", 1)[0].strip().lower() if label_match else ""
            candidate_value = _LABEL_PREFIX_RE.sub("", line).strip()
            # Profile URLs can legitimately contain 10- or 11-digit runs.
            # Exclude URL spans before contact-token extraction so those IDs
            # never become invented phone numbers (or URL text become email).
            contact_value = _URL_RE.sub(" ", candidate_value)
            for email in _EMAIL_RE.findall(contact_value):
                key = email.casefold()
                if key in seen_emails:
                    handled = True
                    continue
                seen_emails.add(key)
                if not result.email:
                    result.email = email
                else:
                    result.professional_links.append(email)
                handled = True
            for phone_match in _PHONE_RE.finditer(contact_value):
                phone = phone_match.group(0)
                key = re.sub(r"\D", "", phone)
                if key in seen_phones:
                    handled = True
                    continue
                seen_phones.add(key)
                if not result.phone:
                    result.phone = phone
                else:
                    result.professional_links.append(phone)
                handled = True
            if label in {"location", "city", "city / state", "city/state"} and candidate_value and not result.location:
                result.location = candidate_value
                handled = True
            if label in {"company", "current company", "employer", "organization", "organisation"} and candidate_value:
                if not result.current_company:
                    result.current_company = candidate_value
                # Company is still an Information value in directory imports;
                # also retain the labelled line for round-trip display/search.
                result.professional_links.append(line)
                handled = True
            if not handled:
                result.professional_links.append(line)
    result.professional_links = _dedupe_preserve_order(result.professional_links)
    return result


def parse_title_cell(raw: str) -> tuple[str, str]:
    """Preserve the full Title text; split off a current employer only when unambiguous."""
    text = clean_value(raw)
    if not text:
        return "", ""
    labelled_title = ""
    labelled_company = ""
    for line in _split_lines(text):
        label_match = _LABEL_PREFIX_RE.match(line)
        if not label_match:
            continue
        label = label_match.group(0).split(":", 1)[0].strip().lower()
        value = _LABEL_PREFIX_RE.sub("", line).strip()
        if label in {"title", "current title", "role", "current role"} and value:
            labelled_title = labelled_title or value
        elif label in {"company", "current company", "employer", "current employer"} and value:
            labelled_company = labelled_company or value
    if labelled_title or labelled_company:
        return labelled_title, labelled_company
    separators = list(re.finditer(r"\s+at\s+|\s*@\s*", text, re.IGNORECASE))
    if len(separators) == 1:
        match = separators[0]
        title = text[: match.start()].strip()
        company = text[match.end() :].strip()
        if title and company:
            return title, company
    return text, ""


def parse_experience_cell(raw: str) -> list[str]:
    return _split_explicit_entries(clean_value(raw))


def parse_education_cell(raw: str) -> tuple[list[str], list[str], list[str]]:
    """Split Education into education/certifications/licenses only when explicitly labelled."""
    education, certifications, licenses = [], [], []
    for line in _split_lines(clean_value(raw)):
        low = line.lower()
        if low.startswith(("certification:", "cert:")):
            certifications.append(re.sub(r"^(certification|cert):\s*", "", line, flags=re.IGNORECASE).strip())
        elif low.startswith("license:"):
            licenses.append(re.sub(r"^license:\s*", "", line, flags=re.IGNORECASE).strip())
        else:
            education.append(line)
    return education, certifications, licenses


def parse_skills_cell(raw: str) -> tuple[list[str], list[str]]:
    """Split Skills into individual stated skills; route explicitly labelled languages."""
    text = clean_value(raw)
    if not text:
        return [], []
    skills, languages = [], []
    semicolon_delimited = ";" in text
    for line in _split_lines(text):
        language_match = re.match(r"^languages?\s*:\s*(.+)$", line, re.IGNORECASE)
        if language_match:
            languages.extend(
                part.strip()
                for part in re.split(r"[;,]", language_match.group(1))
                if part.strip()
            )
            continue
        delimiter = ";" if semicolon_delimited else ","
        pieces = [part.strip() for part in line.split(delimiter) if part.strip()]
        for piece in pieces:
            nested_language = re.match(r"^languages?\s*:\s*(.+)$", piece, re.IGNORECASE)
            if nested_language:
                languages.extend(
                    part.strip()
                    for part in nested_language.group(1).split(",")
                    if part.strip()
                )
            else:
                skills.append(piece)
    return _dedupe_preserve_order(skills), _dedupe_preserve_order(languages)


@dataclass
class ImportReport:
    """Reconciliation counters and per-row detail for a seven-section import.

    Every row is accounted for exactly once: accepted, blank name, blocked
    name, duplicate-normalized-name collision, or a per-row parsing failure.
    A bad row never removes other rows from the batch -- it is caught and
    recorded here instead of raising out of the whole import.
    """

    input_rows: int = 0
    blank_name_rows: list[dict[str, Any]] = field(default_factory=list)
    blocked_name_rows: list[dict[str, Any]] = field(default_factory=list)
    duplicate_collision_rows: list[dict[str, Any]] = field(default_factory=list)
    failed_rows: list[dict[str, Any]] = field(default_factory=list)
    header_footer_rows: list[dict[str, Any]] = field(default_factory=list)
    malformed_rows: list[dict[str, Any]] = field(default_factory=list)
    review_required_rows: list[dict[str, Any]] = field(default_factory=list)
    accepted_rows: int = 0

    @property
    def skipped_rows(self) -> int:
        return (
            len(self.blank_name_rows)
            + len(self.blocked_name_rows)
            + len(self.duplicate_collision_rows)
            + len(self.failed_rows)
            + len(self.header_footer_rows)
            + len(self.malformed_rows)
        )

    def summary(self) -> dict[str, int]:
        return {
            "input_rows": self.input_rows,
            "accepted_rows": self.accepted_rows,
            "blank_name_rows": len(self.blank_name_rows),
            "blocked_name_rows": len(self.blocked_name_rows),
            "duplicate_collision_rows": len(self.duplicate_collision_rows),
            "failed_rows": len(self.failed_rows),
            "header_footer_rows": len(self.header_footer_rows),
            "malformed_rows": len(self.malformed_rows),
            "review_required_rows": len(self.review_required_rows),
            "skipped_rows": self.skipped_rows,
        }


def normalize_linkedin_profile(value: Any) -> str:
    url = clean_value(value).rstrip(".)]>")
    match = LINKEDIN_PROFILE_RE.fullmatch(url)
    if not match:
        return ""
    try:
        slug = unquote(match["slug"], errors="strict")
    except UnicodeDecodeError:
        return ""
    if not re.fullmatch(r"[\w-]+", slug):
        return ""
    slug = re.sub(r"[A-Z]", lambda letter: letter[0].lower(), slug)
    return f"linkedin.com/in/{slug}"


def _import_identity_marker(candidate: dict[str, Any]) -> str:
    linkedin = normalize_linkedin_profile(candidate.get("linkedin_url"))
    if linkedin:
        return f"linkedin:{linkedin}"
    email = clean_value(candidate.get("email")).casefold()
    return f"email:{email}" if email else ""


def _import_exact_marker(candidate: dict[str, Any]) -> str:
    ignored = {"row", "normalized_name", "review_flag", "review_reason"}
    material = {
        key: value
        for key, value in candidate.items()
        if key not in ignored and clean_value(value)
    }
    serialized = json.dumps(material, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def _strong_identity_conflicts(left: dict[str, Any], right: dict[str, Any]) -> bool:
    for field in ("email", "linkedin_url", "phone"):
        first = clean_value(left.get(field))
        second = clean_value(right.get(field))
        if field == "linkedin_url":
            first, second = (
                normalize_linkedin_profile(value)
                for value in (first, second)
            )
        elif field == "phone":
            first, second = (re.sub(r"\D", "", value) for value in (first, second))
        else:
            first, second = first.casefold(), second.casefold()
        if first and second and first != second:
            return True
    return bool(_job_conflict_fields(left, right))


JOB_FIELDS = ("current_title", "current_company")
SAME_PERSON_QUESTION = "Possible same person with a different job. Answer the question on the Review page."
_KEPT_SEPARATE_REASONS = (
    SAME_PERSON_QUESTION,
    "Same name with different identity evidence. Kept separate for review.",
    "Same-name source records lacked enough identical identity evidence to merge automatically",
)
_OTHER_JOB_NOTE = {"current_title": "Other job title on file: ", "current_company": "Other employer on file: "}


def _known_job_values(candidate: dict[str, Any], field: str) -> set[str]:
    """The current job value plus any the owner already confirmed for this person."""
    prefix = _OTHER_JOB_NOTE[field]
    notes = str(candidate.get("notes") or "").splitlines()
    values = [clean_value(candidate.get(field))] + [line[len(prefix):] for line in notes if line.startswith(prefix)]
    return {normalize_name(value) for value in values if normalize_name(value)}


def _job_conflict_fields(left: dict[str, Any], right: dict[str, Any]) -> list[str]:
    conflicts = []
    for field in JOB_FIELDS:
        first, second = _known_job_values(left, field), _known_job_values(right, field)
        if first and second and not first & second:
            conflicts.append(field)
    return conflicts


def same_person_with_different_job(left: dict[str, Any], right: dict[str, Any]) -> bool:
    """Same name and same LinkedIn or email, no clashing contact, but a different job."""
    marker = _import_identity_marker(left)
    without_job = [{**row, "current_title": "", "current_company": "", "notes": ""} for row in (left, right)]
    return bool(
        marker
        and marker == _import_identity_marker(right)
        and normalize_name(left.get("canonical_name", "")) == normalize_name(right.get("canonical_name", ""))
        and not _strong_identity_conflicts(*without_job)
        and _job_conflict_fields(left, right)
    )


def without_kept_separate_reasons(reason: Any) -> str:
    text = str(reason or "")
    for answered in _KEPT_SEPARATE_REASONS:
        text = text.replace(answered, "")
    return "; ".join(part.strip() for part in re.split(r"[;\n]", text) if part.strip())


def add_other_job_note(candidate: dict[str, Any], other: dict[str, Any]) -> None:
    """Keep the job that was not chosen, so it is neither lost nor asked about again."""
    lines = [line for line in str(candidate.get("notes") or "").splitlines() if line.strip()]
    for field, prefix in _OTHER_JOB_NOTE.items():
        value = clean_value(other.get(field))
        if value and normalize_name(value) not in _known_job_values(candidate, field):
            lines.append(f"{prefix}{value}")
    candidate["notes"] = "\n".join(lines)


def _append_import_review(candidate: dict[str, Any], reason: str) -> None:
    candidate["review_flag"] = "Needs attention"
    existing = clean_value(candidate.get("review_reason"))
    if reason not in existing:
        candidate["review_reason"] = "; ".join(part for part in (existing, reason) if part)


def _merge_import_candidate_rows(left: dict[str, Any], right: dict[str, Any]) -> dict[str, Any]:
    merged = dict(left)
    list_fields = {
        "source_documents_json", "evidence_records_json", "professional_links_json",
        "work_experience_json", "education_json", "certifications_json", "licenses_json",
        "skills_json", "languages_json",
    }
    conflicts: list[str] = []
    for field, value in right.items():
        if field in {"row", "normalized_name"}:
            continue
        if field in list_fields:
            items: list[Any] = []
            seen: set[str] = set()
            for raw in (merged.get(field), value):
                try:
                    parsed = raw if isinstance(raw, list) else json.loads(raw or "[]")
                except (TypeError, ValueError):
                    parsed = []
                for item in parsed if isinstance(parsed, list) else []:
                    marker = json.dumps(item, ensure_ascii=False, sort_keys=True)
                    if marker not in seen:
                        seen.add(marker)
                        items.append(item)
            merged[field] = json.dumps(items, ensure_ascii=False)
            continue
        current = clean_value(merged.get(field))
        incoming = clean_value(value)
        if not current and incoming:
            merged[field] = value
        elif current and incoming and normalize_name(current) != normalize_name(incoming) and field in {
            "canonical_name", "email", "phone", "linkedin_url", "current_title", "current_company"
        }:
            conflicts.append(field)
    if conflicts:
        merged["review_flag"] = "Needs attention"
        existing_reason = clean_value(merged.get("review_reason"))
        conflict_reason = "Conflicting duplicate source values require review: " + ", ".join(sorted(set(conflicts)))
        merged["review_reason"] = "; ".join(part for part in (existing_reason, conflict_reason) if part)
    return merged


def normalize_seven_section_frame(df: pd.DataFrame) -> tuple[pd.DataFrame, ImportReport]:
    """Normalize a workbook mapped onto the seven sections, with a full row report.

    Returns ``(accepted_rows_frame, report)``. The frame's columns are the
    same structured candidate fields ``upsert_roster`` expects (JSON list
    columns are JSON-encoded strings, matching ``_prepare_candidate_payload``'s
    contract). Same-name rows are resolved only by strong LinkedIn/email
    evidence or exact source equality. Company alone never proves identity.
    Repeated strong identities and exact rows merge; distinct or ambiguous
    same-name records receive stable disambiguated keys and remain reviewable.
    """
    report = ImportReport(input_rows=len(df))
    for column in SECTION_ORDER + ["Source Type"]:
        if column not in df.columns:
            df = df.assign(**{column: ""})

    candidates: list[dict[str, Any]] = []
    for row_index, row in df.reset_index(drop=True).iterrows():
        try:
            raw_name = clean_value(row.get("Name"))
            if clean_value(row.get("_skip_kind")) == "header_footer":
                report.header_footer_rows.append({"row": int(row_index)})
                continue
            if clean_value(row.get("_skip_kind")) == "malformed":
                report.malformed_rows.append({"row": int(row_index)})
                continue
            if not raw_name:
                report.blank_name_rows.append({"row": int(row_index)})
                continue
            from imports.processing import clean_name_with_review

            name, name_review_reason = clean_name_with_review(raw_name)
            if raw_name == raw_name.upper() and not name_review_reason:
                name = raw_name
            if not name:
                # Defense in depth for the core invariant: an accepted nonblank
                # source identity is never erased by later cleanup.
                name = raw_name
                name_review_reason = "Name cleanup could not parse the accepted value; original name was preserved"
            if is_blocked_name(name):
                report.blocked_name_rows.append({"row": int(row_index), "name": name})
                continue

            source_documents, evidence_records = parse_source_cell(row.get("Source"))
            info = parse_information_cell(row.get("Information"))
            current_title, current_company = parse_title_cell(row.get("Title"))
            current_company = current_company or info.current_company
            work_experience = parse_experience_cell(row.get("Experience"))
            education, certifications, licenses = parse_education_cell(row.get("Education"))
            skills, languages = parse_skills_cell(row.get("Skills"))
            source_type = (
                clean_value(row.get("Source Type"))
                or source_type_from_cell(row.get("Source"))
                or "master_roster"
            )

            candidate = {
                    "row": int(row_index),
                    "canonical_name": name,
                    "normalized_name": normalize_name(name),
                    "include_status": "active",
                    "source_type": source_type,
                    "source_documents_json": json.dumps(source_documents, ensure_ascii=False),
                    "evidence_records_json": json.dumps(evidence_records, ensure_ascii=False),
                    "email": info.email,
                    "phone": info.phone,
                    "linkedin_url": info.linkedin_url,
                    "github_url": info.github_url,
                    "portfolio_url": info.portfolio_url,
                    "location": info.location,
                    "professional_links_json": json.dumps(_dedupe_preserve_order(info.professional_links), ensure_ascii=False),
                    "current_title": current_title,
                    "current_company": current_company,
                    "work_experience_json": json.dumps(work_experience, ensure_ascii=False),
                    "education_json": json.dumps(education, ensure_ascii=False),
                    "certifications_json": json.dumps(certifications, ensure_ascii=False),
                    "licenses_json": json.dumps(licenses, ensure_ascii=False),
                    "skills_json": json.dumps(skills, ensure_ascii=False),
                    "languages_json": json.dumps(languages, ensure_ascii=False),
                    "resume_info": NO_INFO,
                    "linkedin_info": NO_INFO,
                    "notes": "",
                    "review_flag": clean_value(row.get("Review Flag")),
                    "review_reason": clean_value(row.get("Review Reason")),
                }
            if name_review_reason:
                _append_import_review(candidate, name_review_reason)
            if re.search(r"\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b", current_title, re.IGNORECASE):
                _append_import_review(candidate, "Title contains an email-like value and requires review")
            if re.match(r"^@\s*[A-Z0-9_.-]", current_company, re.IGNORECASE):
                _append_import_review(candidate, "Employer contains a social handle and requires review")
            if re.search(r"(?:Ã.|Â.|â..|\ufffd)", " ".join((name, current_title, current_company))):
                _append_import_review(candidate, "Possible text-encoding artifacts require review")
            candidates.append(candidate)
        except Exception as exc:  # noqa: BLE001 - one bad row must not sink the batch
            report.failed_rows.append({"row": int(row_index), "error": str(exc)})
            continue

    by_norm: dict[str, list[dict[str, Any]]] = {}
    for candidate in candidates:
        by_norm.setdefault(candidate["normalized_name"], []).append(candidate)

    accepted: list[dict[str, Any]] = []
    for normalized_name, group in by_norm.items():
        if len(group) == 1:
            accepted.append(group[0])
            continue

        # First suppress byte-for-byte-equivalent normalized source rows.
        exact_groups: dict[str, list[dict[str, Any]]] = {}
        for candidate in group:
            exact_groups.setdefault(_import_exact_marker(candidate), []).append(candidate)
        unique_rows: list[dict[str, Any]] = []
        for identity_group in exact_groups.values():
            unique_rows.append(identity_group[0])
            for duplicate in identity_group[1:]:
                report.duplicate_collision_rows.append(
                    {"row": duplicate["row"], "name": duplicate["canonical_name"], "normalized_name": normalized_name}
                )

        # Strong identical identifiers may still dedupe rows whose supporting
        # evidence differs. Marker-less rows remain distinct.
        strong_groups: dict[str, list[dict[str, Any]]] = {}
        markerless: list[dict[str, Any]] = []
        for candidate in unique_rows:
            marker = _import_identity_marker(candidate)
            if marker:
                strong_groups.setdefault(marker, []).append(candidate)
            else:
                markerless.append(candidate)

        resolved: list[tuple[str, dict[str, Any]]] = []
        for marker, identity_group in strong_groups.items():
            compatible_groups: list[list[dict[str, Any]]] = []
            for candidate in identity_group:
                cluster = next(
                    (items for items in compatible_groups if all(not _strong_identity_conflicts(item, candidate) for item in items)),
                    None,
                )
                if cluster is None:
                    compatible_groups.append([candidate])
                else:
                    cluster.append(candidate)
            for identity_cluster in compatible_groups:
                merged_candidate = identity_cluster[0]
                for duplicate in identity_cluster[1:]:
                    merged_candidate = _merge_import_candidate_rows(merged_candidate, duplicate)
                    report.duplicate_collision_rows.append(
                        {"row": duplicate["row"], "name": duplicate["canonical_name"], "normalized_name": normalized_name}
                    )
                resolved_marker = marker
                if len(compatible_groups) > 1:
                    resolved_marker = f"{marker}|evidence:{_import_exact_marker(merged_candidate)}"
                resolved.append((resolved_marker, merged_candidate))
        resolved.extend((f"evidence:{_import_exact_marker(candidate)}", candidate) for candidate in markerless)

        if len(resolved) == 1:
            accepted.append(resolved[0][1])
        else:
            for marker, candidate in resolved:
                digest = hashlib.sha256(marker.encode("utf-8")).hexdigest()[:12]
                candidate["normalized_name"] = f"{normalized_name} identity {digest}"
                _append_import_review(
                    candidate,
                    "Same-name source records lacked enough identical identity evidence to merge automatically",
                )
                accepted.append(candidate)

    for candidate in accepted:
        candidate.pop("row", None)
        if clean_value(candidate.get("review_flag")) or clean_value(candidate.get("review_reason")):
            report.review_required_rows.append({"name": candidate.get("canonical_name", "")})
    report.accepted_rows = len(accepted)
    return pd.DataFrame(accepted), report


def normalize_roster_frame(df: pd.DataFrame) -> pd.DataFrame:
    canonical_columns = [ROSTER_ALIASES.get(str(col).strip(), str(col).strip()) for col in df.columns]
    if "Name" not in canonical_columns:
        raise ValueError("Roster import requires a Name column.")
    normalized_input = pd.DataFrame()
    for target in sorted(set(canonical_columns)):
        matching = [source for source, canonical in zip(df.columns, canonical_columns) if canonical == target]
        if len(matching) == 1:
            normalized_input[target] = df[matching[0]]
            continue
        normalized_input[target] = df[matching].bfill(axis=1).iloc[:, 0]
    renamed = normalized_input
    for col in [
        "Name",
        "LinkedIn PDF",
        "LinkedIn Info",
        "Resume PDF",
        "Resume Info",
        "Notes",
        "Include Status",
        "Review Flag",
        "Review Reason",
    ]:
        if col not in renamed.columns:
            renamed[col] = ""
    rows = []
    for _, row in renamed.iterrows():
        name = clean_value(row.get("Name"))
        if not name or is_blocked_name(name):
            continue
        rows.append(
            {
                "canonical_name": name,
                "normalized_name": normalize_name(name),
                "include_status": clean_value(row.get("Include Status"), "active") or "active",
                "source_type": "master_roster",
                "linkedin_pdf": clean_value(row.get("LinkedIn PDF")),
                "linkedin_info": clean_value(row.get("LinkedIn Info"), NO_INFO),
                "resume_pdf": clean_value(row.get("Resume PDF")),
                "resume_info": clean_value(row.get("Resume Info"), NO_INFO),
                "notes": clean_value(row.get("Notes")),
                "review_flag": clean_value(row.get("Review Flag")),
                "review_reason": clean_value(row.get("Review Reason")),
                "zip_linkedin_source_path": clean_value(row.get("zip_linkedin_source_path")),
                "zip_resume_source_paths": clean_value(row.get("zip_resume_source_paths")),
            }
        )
    return pd.DataFrame(rows)


def read_upload(uploaded) -> pd.DataFrame:
    suffix = uploaded.name.rsplit(".", 1)[-1].lower()
    if suffix == "csv":
        return pd.read_csv(uploaded)
    return pd.read_excel(uploaded)


def roster_export_frame(candidates: list[dict[str, Any]]) -> pd.DataFrame:
    """Full internal-schema export. An advanced/compatibility option, kept
    separate from the default seven-section export (see
    ``seven_column_export_frame``).

    Includes ``portfolio_url``, ``github_url``, ``licenses_json``, and
    ``professional_links_json`` -- their earlier omission here was a
    round-trip data-loss bug: exporting and reimporting a candidate silently
    dropped those four fields.
    """
    columns = [
        "id",
        "canonical_name",
        "normalized_name",
        "include_status",
        "source_type",
        "linkedin_pdf",
        "linkedin_info",
        "resume_pdf",
        "resume_info",
        "notes",
        "review_flag",
        "review_reason",
        "zip_linkedin_source_path",
        "zip_resume_source_paths",
        "preferred_name",
        "email",
        "phone",
        "linkedin_url",
        "portfolio_url",
        "github_url",
        "location",
        "current_title",
        "current_company",
        "professional_summary",
        "personal_biography",
        "skills_json",
        "roles_json",
        "education_json",
        "work_experience_json",
        "certifications_json",
        "licenses_json",
        "projects_json",
        "languages_json",
        "professional_links_json",
        "resume_structured_json",
        "linkedin_structured_json",
        "source_documents_json",
        "evidence_records_json",
        "confidence_by_section_json",
        "review_state",
        "review_reasons_json",
    ]
    return pd.DataFrame([{col: c.get(col, "") for col in columns} for c in candidates])


def seven_column_export_frame(candidates: list[dict[str, Any]]) -> pd.DataFrame:
    """The default clean export: exactly Name / Source / Information / Title /
    Experience / Education / Skills.

    Built from ``components.candidate_sections`` so this never drifts from
    the detail view, the import mapping, or Scout's evidence labels. Every
    populated section is a multiline cell that a matching seven-section
    import can read back without meaningful loss. No tenant ID, internal ID,
    audit metadata, secret, token, provider key, or join code is included.
    """
    from components.candidate_sections import SECTION_ORDER, json_list, section_text

    rows = []
    for candidate in candidates:
        row = {section: section_text(candidate, section) for section in SECTION_ORDER}
        skill_lines = json_list(candidate.get("skills_json"))
        if any("," in line for line in skill_lines):
            # A semicolon signals the shared parser to preserve commas inside
            # an individual skill during an export/reimport round trip.
            language_lines = [f"Language: {value}" for value in json_list(candidate.get("languages_json"))]
            row["Skills"] = "; ".join([*skill_lines, *language_lines])
        rows.append(row)
    return pd.DataFrame(rows, columns=SECTION_ORDER)

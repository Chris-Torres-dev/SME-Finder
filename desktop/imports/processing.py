from __future__ import annotations

from pathlib import Path
from typing import Any
import json
import re
import unicodedata

import pandas as pd

import ai_service
import parser
import roster_service
from components.candidate_sections import SECTION_ORDER
from imports.document_extraction import DocumentExtractionService, ExtractedCandidate
from imports.schema_mapping import DIRECTORY_FIELDS, SEVEN_SECTION_FIELDS, apply_mapping, preview_dataframe
from providers.base import AIProvider, NoAIProvider
from providers.gemini import ProviderFailure


LEGACY_DIRECTORY_IMPORT_COLUMNS = {"Name", "LinkedIn Info preview", "Resume Info preview"}
PROTECTED_SOURCE_TEXT_FIELD = "_protected_source_text"


def normalize_tabular_candidates(df: pd.DataFrame, mapping: dict[str, str] | None = None) -> pd.DataFrame:
    """Legacy tabular import path (Name / LinkedIn Info / Resume Info / ...).

    Preserved unchanged and unconditionally supported so previously working
    legacy directory workbook formats keep working. New workbooks using the
    seven-section headings should use ``normalize_tabular_import`` instead.
    """
    if LEGACY_DIRECTORY_IMPORT_COLUMNS <= set(df.columns):
        source = df.rename(
            columns={
                "LinkedIn Info preview": "LinkedIn Info",
                "Resume Info preview": "Resume Info",
                "Include": "Include Status",
            }
        )
    else:
        selected_mapping = mapping if mapping is not None else preview_dataframe(df).suggested_mapping
        mapped = apply_mapping(df, selected_mapping)
        source = mapped.rename(
            columns={
                "LinkedIn Info preview": "LinkedIn Info",
                "Resume Info preview": "Resume Info",
                "Include": "Include Status",
            }
        )
    return roster_service.normalize_roster_frame(source)


def mapping_uses_seven_sections(mapping: dict[str, str]) -> bool:
    """True when the mapping selects any seven-section heading other than Name.

    Name alone is shared with the legacy format, so it cannot distinguish
    which pipeline a workbook wants; Source/Information/Title/Experience/
    Education/Skills are unique to the new contract.
    """
    return any(
        (target in SEVEN_SECTION_FIELDS and target != "Name") or target in DIRECTORY_FIELDS
        for target in mapping.values()
    )


_DIRECTORY_TITLE_START_RE = re.compile(
    r"\b(?:chief|ceo|cfo|cio|cto|coo|president|founder|co-founder|partner|director|manager|"
    r"head|vice\s+president|vp|svp|evp|officer|advisor|consultant|engineer|designer|"
    r"operations|marketing|sales|product|strategy|analyst|specialist)\b",
    re.IGNORECASE,
)
_COMBINED_PERSON_RE = re.compile(r"\s(?:&|and)\s", re.IGNORECASE)
_EMAIL_LIKE_RE = re.compile(r"\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b", re.IGNORECASE)
_SOCIAL_HANDLE_RE = re.compile(r"^@\s*[A-Z0-9_.-]", re.IGNORECASE)
_CATEGORY_SUFFIXES = {
    "enterprise", "inc", "inc.", "investor", "participant", "pbc", "service provider", "sponsor",
    "startup", "testbed",
}
_SAFE_MOJIBAKE_REPLACEMENTS = {
    "Â·": "·", "â€¢": "•", "â€“": "–", "â€”": "—", "â€˜": "‘", "â€™": "’",
    "â€œ": "“", "â€�": "”", "Â®": "®", "Â©": "©",
    "\u200b": "", "\u1160": "", "\uf0a7": "•",
}
_MOJIBAKE_MARKER_RE = re.compile(r"(?:Ã.|Â.|â..|\ufffd)")


def _directory_header_like(row: pd.Series) -> bool:
    name = roster_service.clean_value(row.get("Name")).casefold()
    participant = roster_service.clean_value(row.get("Participant Type")).casefold()
    company = roster_service.clean_value(row.get("Company")).casefold()
    return name in {"name", "full name", "candidate name"} and (
        participant in {"participant type", "participant_type", "company type", "organization type"}
        or company in {"company", "organization", "employer", "title", "job title"}
    )


def _linkedin_slug_tokens(url: str) -> list[str]:
    slug = roster_service.normalize_linkedin_profile(url).rpartition("/")[2]
    return [token for token in re.split(r"[^a-z]+", slug.casefold()) if len(token) > 1]


def _recover_collapsed_directory_identity(name_cell: str, linkedin_url: str) -> tuple[str, str, str, str] | None:
    """Conservatively recover ``person / marker / role / company`` rows.

    Recovery requires an explicit ``@ company`` boundary, a recognizable role,
    and exactly one non-empty directory/source marker token between a plausible
    two- to four-token human name and that role. A matching LinkedIn slug is
    corroboration, not a requirement: directory exports can contain a missing
    or stale profile URL while their collapsed structure remains deterministic.
    """
    text = " ".join(roster_service.clean_value(name_cell).split())
    if text.count(" @ ") != 1:
        return None
    left, company = [part.strip() for part in text.split(" @ ", 1)]
    if not left or not company:
        return None
    role_match = _DIRECTORY_TITLE_START_RE.search(left)
    if not role_match or role_match.start() == 0:
        return None
    prefix_tokens = left[: role_match.start()].strip(" ,-|").split()
    role = left[role_match.start() :].strip()
    if len(prefix_tokens) < 3:
        return None
    marker = prefix_tokens[-1].strip(" ,-|")
    person_tokens = prefix_tokens[:-1]
    person = " ".join(person_tokens)
    if not marker or not role or len(person_tokens) not in {2, 3, 4}:
        return None
    if not roster_service.is_plausible_candidate_name(person):
        return None
    return person, marker, role, company


def _repair_mojibake(value: Any) -> tuple[str, bool, bool]:
    """Repair only fixed, reversible artifacts and report unresolved markers."""
    original = roster_service.clean_value(value)
    repaired = original
    for artifact, replacement in _SAFE_MOJIBAKE_REPLACEMENTS.items():
        repaired = repaired.replace(artifact, replacement)
    return repaired, repaired != original, bool(_MOJIBAKE_MARKER_RE.search(repaired))


def _strip_directory_category_suffix(name: str, participant_type: str) -> tuple[str, bool, bool]:
    """Remove a category suffix only across an explicit punctuation boundary."""
    match = re.match(r"^(.+?)(?:\s+[-|–—]\s*|,\s*|\s+\(\s*)([^()|–—-]+)\)?$", name)
    if not match:
        return name, False, False
    prefix, suffix = match.group(1).strip(), match.group(2).strip()
    suffix_key = " ".join(suffix.casefold().split())
    participant_key = " ".join(participant_type.casefold().split())
    if suffix_key not in _CATEGORY_SUFFIXES and (not participant_key or suffix_key != participant_key):
        return name, False, False
    if not roster_service.is_plausible_candidate_name(prefix):
        return name, True, False
    return prefix, True, True


def _directory_to_seven_sections(mapped: pd.DataFrame, *, source_name: str = "") -> pd.DataFrame:
    rows: list[dict[str, str]] = []
    for _, raw in mapped.iterrows():
        if _directory_header_like(raw):
            rows.append({"Name": "", "Review Reason": "Skipped repeated header/footer row", "_skip_kind": "header_footer"})
            continue

        original_values = {
            label: roster_service.clean_value(raw.get(label))
            for label in ("Name", "Participant Type", "Title", "Company", "LinkedIn", "Instagram", "Facebook", "Twitter")
        }
        repaired_values: dict[str, str] = {}
        mojibake_repaired = False
        mojibake_unresolved = False
        for label, value in original_values.items():
            repaired, changed, unresolved = _repair_mojibake(value)
            repaired_values[label] = repaired
            mojibake_repaired = mojibake_repaired or changed
            mojibake_unresolved = mojibake_unresolved or unresolved

        name = repaired_values["Name"]
        participant_type = repaired_values["Participant Type"]
        title = repaired_values["Title"]
        company = repaired_values["Company"]
        linkedin = repaired_values["LinkedIn"]
        instagram = repaired_values["Instagram"]
        facebook = repaired_values["Facebook"]
        twitter = repaired_values["Twitter"]
        review_reasons: list[str] = []

        name, detected_category_suffix, removed_category_suffix = _strip_directory_category_suffix(name, participant_type)
        if removed_category_suffix:
            review_reasons.append("Directory category suffix was removed from the candidate name; raw source was retained")
        elif detected_category_suffix:
            review_reasons.append("Directory category suffix in the candidate name requires review; raw source was retained")
        if mojibake_repaired:
            review_reasons.append("Recoverable text-encoding artifacts were normalized; raw source was retained")
        if mojibake_unresolved:
            review_reasons.append("Possible text-encoding artifacts require review; raw source was retained")

        collapsed = _recover_collapsed_directory_identity(name, linkedin)
        if collapsed:
            name, source_marker, title, company = collapsed
            review_reasons.append("Structured values were conservatively recovered from a collapsed directory row")
        ambiguous_collapsed = bool(
            name and not participant_type and not title and not company and " @ " in name and not collapsed
        )
        if ambiguous_collapsed:
            review_reasons.append("Ambiguous collapsed directory row was preserved verbatim for review")

        if _COMBINED_PERSON_RE.search(name):
            review_reasons.append("Combined-person entry preserved as one reviewable source record")
        if participant_type.casefold() == "company type":
            review_reasons.append("Participant Type contains an unverified category placeholder")
        if _EMAIL_LIKE_RE.search(title):
            review_reasons.append("Title contains an email-like value and requires review")
        if _SOCIAL_HANDLE_RE.fullmatch(company):
            review_reasons.append("Employer contains a social handle and requires review")

        source_lines = []
        if source_name:
            source_lines.append(f"Source file: {source_name}")
        raw_evidence = {label: value for label, value in original_values.items() if value}
        if raw_evidence:
            source_lines.append("Raw directory row: " + json.dumps(raw_evidence, ensure_ascii=False, sort_keys=True))
        if linkedin:
            source_lines.append(f"LinkedIn source: {linkedin}")
        if collapsed:
            source_lines.append(f"Directory source: {source_marker}")

        information_lines = []
        for label, value in (
            ("Participant Type", participant_type),
            ("Company", company),
            ("LinkedIn", linkedin),
            ("Instagram", instagram),
            ("Facebook", facebook),
            ("Twitter", twitter),
        ):
            if value:
                information_lines.append(f"{label}: {value}")

        title_lines = []
        if title:
            title_lines.append(f"Title: {title}")
        if company:
            title_lines.append(f"Company: {company}")

        rows.append(
            {
                "Name": name,
                "Source": "\n".join(source_lines),
                "Information": "\n".join(information_lines),
                "Title": "\n".join(title_lines),
                "Experience": roster_service.clean_value(raw.get("Experience")),
                "Education": roster_service.clean_value(raw.get("Education")),
                "Skills": roster_service.clean_value(raw.get("Skills")),
                "Source Type": "spreadsheet",
                "Review Flag": "Needs attention" if review_reasons else roster_service.clean_value(raw.get("Review Flag")),
                "Review Reason": "; ".join(review_reasons) or roster_service.clean_value(raw.get("Review Reason")),
                "_skip_kind": "",
            }
        )
    return pd.DataFrame(rows)


def normalize_tabular_import(
    df: pd.DataFrame, mapping: dict[str, str] | None = None, *, source_name: str = ""
) -> tuple[pd.DataFrame, roster_service.ImportReport | None]:
    """Route a tabular import to the seven-section pipeline or the legacy one.

    Returns ``(accepted_rows_frame, report)``. ``report`` is ``None`` for the
    legacy path, which has always been all-or-nothing for a whole file (row
    counts there come from ``Backend.upsert_roster``'s return value). The
    seven-section path always returns a populated ``ImportReport`` so blank
    names, blocked names, duplicate-normalized-name collisions, and per-row
    failures are reported rather than silently dropped.
    """
    selected_mapping = mapping if mapping is not None else preview_dataframe(df).suggested_mapping
    # The explicit seven-section mapping wins before the legacy Demo Organization
    # column fast path.  This makes a workbook containing legacy-looking
    # columns plus an intentionally mapped new section unambiguous.
    if mapping_uses_seven_sections(selected_mapping):
        mapped = apply_mapping(df, selected_mapping)
        if any(target in DIRECTORY_FIELDS for target in selected_mapping.values()):
            mapped = _directory_to_seven_sections(mapped, source_name=source_name)
        return roster_service.normalize_seven_section_frame(mapped)

    if LEGACY_DIRECTORY_IMPORT_COLUMNS <= set(df.columns):
        return normalize_tabular_candidates(df, mapping), None
    return normalize_tabular_candidates(df, selected_mapping), None


def row_from_document_text(
    text: str,
    *,
    filename: str,
    suffix: str,
    skip_review: bool,
    provider: AIProvider | None = None,
    structured_text: str | None = None,
    on_provider_failure=None,
) -> dict[str, Any]:
    # Some PDFs store "é" as two characters, which name matching cannot read.
    text = unicodedata.normalize("NFC", text or "")
    structured_text = unicodedata.normalize("NFC", structured_text) if structured_text is not None else None
    clean_text = roster_service.clean_value(text)
    labeled_text = roster_service.clean_value(structured_text) if structured_text is not None else clean_text
    source_type = suffix.upper().lstrip(".") or "Document"
    if provider is not None and not isinstance(provider, NoAIProvider):
        try:
            extracted = DocumentExtractionService(provider).extract(clean_text, filename=filename)
        except ProviderFailure:
            if on_provider_failure is not None:
                on_provider_failure()
            extracted = deterministic_extract_candidate(
                clean_text,
                filename=filename,
                source_type=source_type,
                ai_unavailable=True,
                structured_text=structured_text,
            )
        if parser.is_document_heading(extracted.candidate_name):
            extracted.candidate_name = ""
        labelled = _extract_labeled_candidate(labeled_text, filename=filename, source_type=source_type)
        if labelled is not None:
            extracted = _apply_labeled_precedence(extracted, labelled)
        if not clean_user_field(extracted.candidate_name):
            # A valid provider response can still omit the identity field. Keep
            # the provider's other extracted facts, but recover an explicit
            # document identity so the import can create a reviewable record.
            deterministic = deterministic_extract_candidate(
                clean_text,
                filename=filename,
                source_type=source_type,
                ai_unavailable=True,
                structured_text=structured_text,
            )
            if deterministic.candidate_name:
                extracted.candidate_name = deterministic.candidate_name
                extracted.review_flag = extracted.review_flag or "Needs attention"
                extracted.review_reason = extracted.review_reason or "Provider returned no candidate name; deterministic identity fallback used"
                extracted.review_state = "needs_attention"
                extracted.review_reasons = list(extracted.review_reasons or [])
                if "Provider returned no candidate name" not in " ".join(extracted.review_reasons):
                    extracted.review_reasons.append("Provider returned no candidate name; deterministic identity fallback used")
        # Keep contacts in dedicated fields even when the provider only returns
        # a redacted preview. Never guess between several people or contacts.
        if labelled is None and (not extracted.email or not extracted.phone):
            local = deterministic_extract_candidate(
                clean_text, filename=filename, source_type=source_type,
                ai_unavailable=True, structured_text=structured_text,
            )
            if local.candidate_name and roster_service.normalize_name(local.candidate_name) == roster_service.normalize_name(extracted.candidate_name):
                if not extracted.email and len(set(EMAIL_RE.findall(clean_text))) == 1:
                    extracted.email = local.email
                if not extracted.phone and len(set(PHONE_RE.findall(clean_text))) == 1:
                    extracted.phone = local.phone
        row = extracted.compatible_roster_row()
        payload = {
            "canonical_name": row["Name"],
            "normalized_name": roster_service.normalize_name(row["Name"]),
            "source_type": _normalized_extracted_source_type(
                row["Source Type"],
                fallback=source_type,
                filename=filename,
                text=clean_text,
            ),
            "include_status": normalize_include_status(row["Include"]),
            "resume_info": clean_user_field(row["Resume Info preview"]) or roster_service.NO_INFO,
            "linkedin_info": clean_user_field(row["LinkedIn Info preview"]) or roster_service.NO_INFO,
            "notes": clean_user_field(row["Notes"]),
            "review_flag": _normalized_review_flag(row["Review Flag"], row["Review Reason"], skip_review=skip_review, has_name=bool(row["Name"])),
            "review_reason": _normalized_review_reason(row["Review Flag"], row["Review Reason"], skip_review=skip_review, has_name=bool(row["Name"])),
        }
        if labelled is None:
            payload["source_type"] = _combined_source_type(payload)
        payload["canonical_name"] = clean_name(payload["canonical_name"])
        payload["normalized_name"] = roster_service.normalize_name(payload["canonical_name"])
        payload.update(_json_structured_fields(extracted))
        _preserve_complete_source_text(payload, clean_text)
        return payload
    extracted = deterministic_extract_candidate(
        clean_text,
        filename=filename,
        source_type=source_type,
        ai_unavailable=True,
        structured_text=structured_text,
    )
    payload = {
        "canonical_name": extracted.candidate_name,
        "normalized_name": roster_service.normalize_name(extracted.candidate_name),
        "source_type": _normalized_extracted_source_type(
            extracted.source_type,
            fallback=source_type or Path(filename).suffix.upper().lstrip("."),
            filename=filename,
            text=clean_text,
        ),
        "include_status": "active",
        "resume_info": clean_user_field(extracted.resume_information) or roster_service.NO_INFO,
        "linkedin_info": clean_user_field(extracted.linkedin_information) or roster_service.NO_INFO,
        "notes": "",
        "review_flag": extracted.review_flag,
        "review_reason": clean_user_field(extracted.review_reason),
    }
    payload["canonical_name"] = clean_name(payload["canonical_name"])
    payload["normalized_name"] = roster_service.normalize_name(payload["canonical_name"])
    payload.update(_json_structured_fields(extracted))
    _preserve_complete_source_text(payload, clean_text)
    return payload


DISCLAIMER_RE = re.compile(r"synthetic test record|not a real person|synthetic linkedin-like profile|import test expectation", re.I)
NAME_PREFIX_RE = re.compile(r"^(?:candidate|name)\s*:\s*(.+)$", re.I)
EMAIL_RE = re.compile(r"\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b", re.I)
PHONE_RE = re.compile(r"(?:\+?1[\s.-]?)?(?:\(?\d{3}\)?[\s.-]?)\d{3}[\s.-]?\d{4}")
GITHUB_RE = re.compile(r"https?://(?:www\.)?github\.com/[^\s,;]+", re.I)
PROFESSIONAL_URL_RE = re.compile(r"https?://[^\s,;]+", re.I)
LINKEDIN_SECTION_HEADING_RE = re.compile(
    r"^(linkedin profile|profile|contact|about|summary|experience|education|skills|top skills|"
    r"certifications|licenses(?:\s*&\s*certifications)?|languages|publications|honors(?:[-\s]+awards)?|"
    r"recommendations|accomplishments)$",
    re.I,
)
LABELED_SECTION_HEADING_RE = re.compile(
    rf"^\s*({'|'.join(re.escape(section) for section in SECTION_ORDER)})\s*[:.;\-–—]?\s*$",
    re.I,
)
TRUSTED_SOURCE_TYPE_LABELS = {
    "resume", "cv", "linkedin", "linkedin_profile", "linkedin_pdf", "linkedin_export",
    "combined", "merged", "resume_linkedin", "linkedin_resume", "narrative_profile",
    "profile", "manual",
}

_SOFT_WRAP_SECTIONS = {"title", "experience", "education", "skills"}
_EXPLICIT_ENTRY_RE = re.compile(r"^\s*(?:[-*•]|\d+[.)])\s+")
_TITLE_FIELD_RE = re.compile(
    r"^\s*(?:title|current title|role|current role|company|current company|employer|current employer)\s*:",
    re.I,
)
_ATOMIC_SOURCE_TOKEN_RE = re.compile(
    r"(?:https?|zip)://|\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b|"
    r"\b[A-Z]:[\\/]|\.(?:pdf|docx?|rtf|txt|csv|xlsx?|json|zip)\s*$",
    re.I,
)
_EXPERIENCE_ENTRY_RE = re.compile(
    r"^.{0,80}\b(?:engineer|developer|manager|lead|director|analyst|consultant|specialist|"
    r"coordinator|designer|architect|officer|administrator|associate|intern)\s+(?:at|@)\s+\S+",
    re.I,
)
_EDUCATION_ENTRY_RE = re.compile(
    r"^(?:.+\b(?:university|college|school|institute|academy)\b|"
    r"(?:associate|bachelor|master|doctor|phd|certificate|diploma)\b)",
    re.I,
)
_KNOWN_WRAPPED_SKILL_PHRASES = frozenset({"public speaking"})
_LINKEDIN_MAIN_CONTEXT_HEADINGS = frozenset({"summary", "experience", "education"})
_LINKEDIN_SIDEBAR_HEADINGS = frozenset({
    "contact", "top skills", "skills", "certifications", "languages", "publications",
    "honors awards", "licenses", "licenses & certifications",
})
_NON_NAME_SECTION_HEADINGS = frozenset({
    "contact", "top skills", "skills", "certifications", "languages", "publications",
    "honors awards", "experience", "education", "summary", "about", "profile",
    "linkedin profile", "recommendations", "accomplishments",
})
_GENERIC_IDENTITY_PHRASES = frozenset({
    "business strategy", "ai governance", "project planning", "artificial intelligence",
    "artificial intelligence ai", "human resources", "corporate governance",
    "organizational culture", "e commerce", "office software", "succession planning",
})
# A name often follows these headings; it does not follow "Skills" or "Education".
_IDENTITY_HEADING_RE = re.compile(
    r"\b(?:curriculum|curriculumvitae|resume|cv|lebenslauf|hoja|personal|personales|pessoais|personnelles|"
    r"personliche|personali|contact|contacts|kontakt|contacto|contato|contatti|coordonnees)\b|^r e s u m e$"
)
_CITY_STATE_RE = re.compile(r"[a-z],\s*[A-Z]{2}$")
_JOB_TITLE_RE = re.compile(
    r"\b(?:analyst|developer|engineer|programmer|manager|director|coordinator|specialist|administrator|"
    r"architect|designer|consultant|technician|scientist|researcher|recruiter|accountant|auditor|"
    r"bookkeeper|nurse|therapist|pharmacist|physician|teacher|professor|lecturer|tutor|instructor|"
    r"assistant|associate|representative|receptionist|supervisor|officer|president|founder|ceo|cto|cfo|"
    r"coo|attorney|lawyer|paralegal|electrician|mechanic|cashier|barista|bartender|driver|editor|"
    r"journalist|copywriter|photographer|translator|intern|apprentice|fellow|lead|strategist|planner|"
    r"operator|owner|sales\s+executive|account\s+executive|"
    r"analista|gerente|ingenier[oa]|engenheir[oa]|desarrollador(?:a)?|desenvolvedor(?:a)?|profesora?|"
    r"enfermer[oa]|contador(?:a)?|ingénieure?|développeu(?:r|se)|infirmi(?:er|ère)|comptable|"
    r"ingenieur(?:in)?|entwickler(?:in)?|softwareentwickler(?:in)?|buchhalter(?:in)?|ingegnere)\b",
    re.I,
)
_NOT_A_JOB_RE = re.compile(
    r"^(?:dear|led|managed|worked|built|ran|supported|developed|created|designed|helped|assisted|trained|"
    r"responsible|reported|reporting|hired|graduated|studied|studying|student|available|aspiring|"
    r"seeking|looking|future|former|recognized|promoted|collaborated|partnered|presented|spoke|"
    r"volunteered|interned|enrolled|attended|awarded|published)\b|"
    r"\b(?:bachelor|master|associate\s+(?:of|degree|in)|degree|diploma|certificate|ph\.?d|b\.?s\.?c?|m\.?s\.?c?|"
    r"mba|thesis|gpa|major|minor|student|seeking|aspiring)\b", re.I,
)
_ORGANIZATION_RE = re.compile(
    r"\b(?:inc|llc|llp|ltd|limited|corp|corporation|company|co|gmbh|plc|group|holdings|partners|labs?|"
    r"laboratories|studios?|agency|bank|university|college|school|institute|hospital|clinic|foundation|"
    r"technologies|solutions|systems|consulting|industries|enterprises|associates|ventures|pharmacy|"
    r"airlines|insurance|museum|library|restaurant|hotel|universidad|universität|université|"
    r"krankenhaus|banco)\b|\bS\.?A\.?(?:\s|$)|\bAG$", re.I,
)
_TITLE_CONNECTORS = frozenset({"of", "and", "the", "for", "to", "in", "de", "del", "la", "y", "et", "und", "für", "&"})
_MONTH = (
    r"(?:(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec|january|february|march|april|june|july|"
    r"august|september|october|november|december)\.?\s+|\d{1,2}[/.])?"
)
_CURRENT = r"(?:present|current|now|today|actualidad|actual|presente|heute|aujourd['’]hui|présent)"
_DATE_RANGE_RE = re.compile(
    rf"\(?\b{_MONTH}(?:19|20)\d{{2}}(?:\s*(?:-|–|—|to|until|bis|a)\s*(?:{_MONTH}(?:19|20)\d{{2}}|{_CURRENT}))?\b\)?", re.I
)
_CURRENT_DATE_RE = re.compile(rf"(?:19|20)\d{{2}}\s*(?:-|–|—|to|until|bis|a)\s*{_CURRENT}\b|\b(?:since|seit|desde|depuis)\s+(?:19|20)\d{{2}}", re.I)
_TITLE_LABEL_RE = re.compile(
    r"(?:^|\|\s*)(?:(?:current|job|professional)\s+)?(?:role|headline|title|position)\s*:\s*"
    r"(?P<title>.+?)(?:\s+at\s+(?P<company>.+))?$", re.I,
)
_EMPLOYER_LABEL_RE = re.compile(r"^(?:current\s+)?(?:company|employer|organi[sz]ation)\s*:\s*(?P<company>.+)$", re.I)
_EXPERIENCE_HEADING_RE = re.compile(
    r"\b(?:experience|experiences|experiencia|esperienza|employment|berufserfahrung|werdegang|parcours|laboral|"
    r"(?:work|career)\s+history)\b"
)
_NAME_TOKEN_RE = re.compile(r"(?:[^\W\d_]+(?:[’'-][^\W\d_]+)*|[^\W\d_]\.?)$", re.UNICODE)
_CREDENTIALS = {
    "mba": "MBA", "phd": "PhD", "edd": "Ed.D.", "md": "MD", "jd": "JD",
    "cpa": "CPA", "pmp": "PMP",
}
_HEADLINE_ROLE_RE = re.compile(
    r"\b(?:ceo|cto|cfo|coo|chro|president|founder|officer|chair|leader|executive|engineer|"
    r"developer|manager|director|analyst|consultant|specialist|coordinator|administrator|"
    r"associate|professor|researcher|scientist|member|partner|architect|attorney|recruiter)\b",
    re.I,
)


def _probable_soft_wrap(section: str, previous: str, current: str, *, semicolon_skills: bool) -> bool:
    """Return whether one labeled-section newline is probably a PDF visual wrap.

    This deliberately operates only on the structured parsing copy. URLs,
    contact values, and source paths remain line-atomic, and explicit list
    markers/blank paragraphs are handled as hard boundaries by the caller.
    """
    previous_text = previous.strip()
    current_text = current.strip()
    if not previous_text or not current_text:
        return False
    if _ATOMIC_SOURCE_TOKEN_RE.search(previous_text) or _ATOMIC_SOURCE_TOKEN_RE.search(current_text):
        return False
    if section == "title" and (_TITLE_FIELD_RE.match(previous_text) or _TITLE_FIELD_RE.match(current_text)):
        return False
    if section == "experience" and _EXPERIENCE_ENTRY_RE.match(current_text):
        return False
    if section == "education" and _EDUCATION_ENTRY_RE.match(current_text):
        return False
    if section == "skills" and semicolon_skills and previous_text.endswith(";"):
        return True
    if previous_text.casefold() == "gpa":
        return True
    if previous_text.endswith((",", "/")) or re.search(r"\b(?:and|or)\s*$", previous_text, re.I):
        return True
    if section == "skills":
        return f"{previous_text} {current_text}".casefold() in _KNOWN_WRAPPED_SKILL_PHRASES
    return False


def _normalize_labeled_section(section: str, lines: list[str]) -> str:
    """Normalize probable visual wraps without changing the source document."""
    if section not in _SOFT_WRAP_SECTIONS:
        return clean_user_field("\n".join(lines))

    normalized: list[str] = []
    paragraph_break = True
    semicolon_skills = section == "skills" and any(";" in line for line in lines)
    for line in lines:
        clean_line = line.strip()
        if not clean_line:
            paragraph_break = True
            continue
        explicit_entry = bool(_EXPLICIT_ENTRY_RE.match(clean_line))
        if (
            normalized
            and not paragraph_break
            and not explicit_entry
            and _probable_soft_wrap(
                section,
                normalized[-1],
                clean_line,
                semicolon_skills=semicolon_skills,
            )
        ):
            normalized[-1] = f"{normalized[-1].rstrip()} {clean_line}"
        else:
            normalized.append(clean_line)
        paragraph_break = False
    return clean_user_field("\n".join(normalized))


def _split_labeled_sections(text: str) -> dict[str, str]:
    """Segment a normalized profile only when it has a credible seven-section shape."""
    section_lines: dict[str, list[str]] = {}
    current_section = ""
    for line in roster_service.clean_value(text).splitlines():
        match = LABELED_SECTION_HEADING_RE.fullmatch(line)
        if match:
            current_section = match.group(1).casefold()
            section_lines.setdefault(current_section, [])
            continue
        if current_section:
            section_lines[current_section].append(line)

    # Requiring Name plus three additional standalone headings avoids treating
    # an ordinary sentence or a conventional resume with only Experience and
    # Education headings as a normalized seven-section profile.
    if "name" not in section_lines or len(section_lines) < 4:
        return {}
    return {
        section: _normalize_labeled_section(section, lines)
        for section, lines in section_lines.items()
    }


def _labeled_source_type(source_text: str, *, fallback: str, filename: str, document_text: str) -> str:
    source_lines = [line.strip() for line in source_text.splitlines() if line.strip()]
    has_linkedin_source = any(
        re.search(r"(?:^|\|)\s*linkedin(?:\s+(?:source|profile|export))?\s*:", line, re.I)
        or roster_service.LINKEDIN_PROFILE_RE.search(line)
        for line in source_lines
    )
    has_resume_source = any(
        re.search(r"(?:^|\|)\s*(?:resume|cv)(?:\s+source)?\s*:", line, re.I)
        or re.search(r"\.(?:pdf|docx?|rtf)\b", line, re.I)
        for line in source_lines
    )
    if has_linkedin_source and has_resume_source:
        return "combined"
    first_line = next((line.strip() for line in source_text.splitlines() if line.strip()), "")
    return _normalized_extracted_source_type(
        first_line,
        fallback=fallback,
        filename=filename,
        text=document_text,
    )


def _normalized_extracted_source_type(
    value: Any,
    *,
    fallback: Any,
    filename: str,
    text: str,
) -> str:
    """Trust only supported extracted labels; otherwise normalize the file fallback."""
    source_token = roster_service.clean_value(value).lower().replace("-", "_").replace(" ", "_")
    if source_token in TRUSTED_SOURCE_TYPE_LABELS:
        return normalize_source_type(value, filename=filename, text=text)
    return normalize_source_type(fallback, filename=filename, text=text)


def _extract_labeled_candidate(
    text: str,
    *,
    filename: str,
    source_type: str,
) -> ExtractedCandidate | None:
    sections = _split_labeled_sections(text)
    if not sections:
        return None

    name_line = next(
        (line for line in sections.get("name", "").splitlines() if line.strip() and not parser.is_document_heading(line)),
        "",
    )
    source_documents, source_evidence = roster_service.parse_source_cell(sections.get("source", ""))
    normalized_source = _labeled_source_type(
        sections.get("source", ""),
        fallback=source_type,
        filename=filename,
        document_text=text,
    )
    if filename and not any(item.get("filename") == filename for item in source_documents):
        source_documents.insert(0, {"filename": filename, "source_type": normalized_source})

    info = roster_service.parse_information_cell(sections.get("information", ""))
    current_title, current_company = roster_service.parse_title_cell(sections.get("title", ""))
    experience_entries = roster_service.parse_experience_cell(sections.get("experience", ""))
    education, certifications, licenses = roster_service.parse_education_cell(sections.get("education", ""))
    skills, languages = roster_service.parse_skills_cell(sections.get("skills", ""))
    summary = ""
    projects: list[dict[str, str]] = []
    for entry in experience_entries:
        summary_match = re.match(r"^(?:professional\s+)?summary\s*:\s*(.+)$", entry, re.I)
        project_match = re.match(r"^projects?\s*:\s*(.+)$", entry, re.I)
        if summary_match and not summary:
            summary = clean_user_field(summary_match.group(1))
        if project_match:
            projects.append({"text": clean_user_field(project_match.group(1))})

    section_evidence = [
        {"source": filename, "section": section.title(), "text": value}
        for section, value in sections.items()
        if value
    ]
    return ExtractedCandidate(
        candidate_name=clean_name(name_line),
        source_type=normalized_source,
        resume_information=text if normalized_source != "linkedin_profile" else roster_service.NO_INFO,
        linkedin_information=text if normalized_source == "linkedin_profile" else roster_service.NO_INFO,
        email=info.email,
        phone=info.phone,
        linkedin_url=info.linkedin_url,
        github_url=info.github_url,
        portfolio_url=info.portfolio_url,
        location=info.location,
        current_title=current_title,
        current_company=current_company,
        professional_summary=summary,
        searchable_skills=skills,
        searchable_roles=_extract_roles(experience_entries),
        searchable_education=education,
        searchable_certifications=certifications,
        searchable_experience_evidence=experience_entries,
        work_experience=[{"text": entry} for entry in experience_entries],
        projects=projects,
        languages=languages,
        licenses=licenses,
        professional_links=info.professional_links,
        source_metadata={"filename": filename, "labeled_sections": list(sections)},
        source_documents=source_documents,
        evidence_records=[*source_evidence, *section_evidence],
        confidence_by_section={section: 1.0 for section in sections},
    )


def _dedupe_values(values: list[Any]) -> list[Any]:
    result: list[Any] = []
    seen: set[str] = set()
    for value in values:
        marker = json.dumps(value, ensure_ascii=False, sort_keys=True) if isinstance(value, dict) else str(value).casefold()
        if marker not in seen:
            seen.add(marker)
            result.append(value)
    return result


def _apply_labeled_precedence(base: ExtractedCandidate, labelled: ExtractedCandidate) -> ExtractedCandidate:
    """Overlay explicit section facts; provider/generic results only fill blanks."""
    for field in (
        "candidate_name", "source_type", "email", "phone", "linkedin_url", "github_url",
        "portfolio_url", "location", "current_title", "current_company",
    ):
        value = getattr(labelled, field)
        if clean_user_field(value):
            setattr(base, field, value)

    for field in (
        "searchable_skills", "searchable_roles", "searchable_education",
        "searchable_certifications", "searchable_experience_evidence", "work_experience",
        "projects", "languages", "licenses",
    ):
        value = getattr(labelled, field)
        if value:
            setattr(base, field, value)

    # A normalized profile may populate a summary only through an explicit
    # Summary label inside Experience; do not retain an inferred provider or
    # keyword-fallback summary when the source did not state one.
    base.professional_summary = labelled.professional_summary
    if labelled.source_type == "linkedin_profile":
        base.resume_information = roster_service.NO_INFO
        base.linkedin_information = labelled.linkedin_information
    elif labelled.source_type == "resume":
        base.resume_information = labelled.resume_information
        base.linkedin_information = roster_service.NO_INFO
    elif labelled.source_type in {"combined", "narrative_profile"}:
        base.resume_information = labelled.resume_information
    base.professional_links = _dedupe_values([*labelled.professional_links, *base.professional_links])
    base.source_documents = _dedupe_values([*labelled.source_documents, *base.source_documents])
    base.evidence_records = _dedupe_values([*labelled.evidence_records, *base.evidence_records])
    base.source_metadata = {**base.source_metadata, **labelled.source_metadata}
    base.confidence_by_section = {**base.confidence_by_section, **labelled.confidence_by_section}
    return base


def deterministic_extract_candidate(
    text: str,
    *,
    filename: str,
    source_type: str = "Document",
    ai_unavailable: bool = False,
    structured_text: str | None = None,
) -> ExtractedCandidate:
    labeled_working_text = roster_service.clean_value(text)
    clean_text = clean_user_field(labeled_working_text)
    lines = [line.strip() for line in clean_text.splitlines() if line.strip()]
    name, name_review_reason = _detect_document_identity(lines, filename=filename)
    review_reasons = [name_review_reason] if name_review_reason else []
    if not clean_text:
        review_reasons.append("No extractable text found")
    if not name:
        filename_name = _filename_name(filename)
        if filename_name:
            name = filename_name
            review_reasons.append("Name derived from filename")
        else:
            review_reasons.append("Unable to determine candidate name confidently; owner review required")
    skills = _extract_terms(
        clean_text,
        [
            "Python",
            "SQL",
            "Healthcare",
            "Customer Success",
            "Spanish",
            "Machine Learning",
            "AI Engineering",
            "Responsible AI",
            "JavaFX",
            "Bootstrap",
            "Graphical User Interface",
            "GUI",
            "Terraform",
            "Kubernetes",
            "Power BI",
        ],
    )
    skills = _dedupe_values([*skills, *_explicit_skill_lists(lines)])
    education = _extract_terms(clean_text, ["Associate Degree", "Associate", "Master", "MBA", "Bachelor", "PhD"])
    normalized_source = normalize_source_type(source_type, filename=filename, text=clean_text)
    if normalized_source == "linkedin_profile":
        resume = roster_service.NO_INFO
        linkedin_info = clean_text or roster_service.NO_INFO
    else:
        resume = clean_text or roster_service.NO_INFO
        linkedin_info = roster_service.NO_INFO
    current_title, current_company = _extract_current_role(
        lines,
        candidate_name=name,
        linkedin_profile=normalized_source == "linkedin_profile",
    )
    professional_links = list(dict.fromkeys(match.rstrip(".)]") for match in PROFESSIONAL_URL_RE.findall(clean_text)))
    github_url = GITHUB_RE.search(clean_text)
    linkedin_url = roster_service.LINKEDIN_PROFILE_RE.search(clean_text)
    portfolio_url = next(
        (url for url in professional_links if "linkedin.com/" not in url.lower() and "github.com/" not in url.lower()),
        "",
    )
    extracted = ExtractedCandidate(
        candidate_name=clean_name(name),
        source_type=normalized_source,
        resume_information=resume or roster_service.NO_INFO,
        linkedin_information=linkedin_info or roster_service.NO_INFO,
        current_title=current_title,
        current_company=current_company,
        professional_summary=_extract_profile_summary(lines),
        review_flag="Needs attention" if review_reasons else "",
        review_reason="; ".join(review_reasons),
        searchable_skills=skills,
        searchable_education=education,
        searchable_roles=_extract_roles(lines),
        searchable_experience_evidence=[clean_user_field(line) for line in lines[:12] if clean_user_field(line)],
        email=(EMAIL_RE.search(clean_text).group(0) if EMAIL_RE.search(clean_text) else ""),
        phone=(PHONE_RE.search(clean_text).group(0) if PHONE_RE.search(clean_text) else ""),
        linkedin_url=linkedin_url.group(0) if linkedin_url else "",
        github_url=github_url.group(0) if github_url else "",
        portfolio_url=portfolio_url,
        professional_links=professional_links,
        source_documents=[{"filename": filename, "source_type": normalized_source}],
        evidence_records=[{"source": filename, "text": clean_user_field(line[:240])} for line in lines[:8] if clean_user_field(line)],
        confidence_by_section={"identity": 0.6 if name else 0.0, "deterministic": 1.0},
        review_state="needs_attention" if review_reasons else "pending",
        review_reasons=review_reasons,
    )
    # Keep blank paragraph boundaries available to the labeled-only soft-wrap
    # normalizer. Generic extraction still uses its existing cleaned text.
    labeled_text = roster_service.clean_value(structured_text) if structured_text is not None else labeled_working_text
    labelled = _extract_labeled_candidate(labeled_text, filename=filename, source_type=source_type)
    return _apply_labeled_precedence(extracted, labelled) if labelled is not None else extracted


def _detect_document_name(lines: list[str]) -> str:
    return _detect_document_identity(lines)[0]


def _detect_document_identity(lines: list[str], *, filename: str = "") -> tuple[str, str]:
    """Return the person's name and, when its position is doubtful, a review reason.

    A name normally stands above the first section. In two-column files the
    sidebar can come first, so a phrase below a heading is trusted only when
    the first email address or the filename supports it.
    """
    if _looks_like_linkedin_export_lines(lines):
        return _detect_linkedin_profile_name(lines), ""
    email = next((match.group(0) for line in lines if (match := EMAIL_RE.search(line))), "")
    file_name = roster_service.normalize_name(_filename_name(filename))
    top: list[str] = []
    below: list[str] = []
    title_like: list[str] = []
    in_section = False
    for index, line in enumerate(lines[:80]):
        if DISCLAIMER_RE.search(line):
            continue
        prefixed = NAME_PREFIX_RE.match(line) if index < 20 else None
        candidate = prefixed.group(1).strip() if prefixed else parser.strip_document_title(line)
        if prefixed and _plausible_human_name(candidate):
            return _title_name(candidate), ""
        if parser.is_document_heading(line):
            in_section = in_section or not _IDENTITY_HEADING_RE.search(parser.fold_text(line))
            continue
        candidate = re.sub(r"^(?:dr|prof|mrs?|ms)\.?\s+", "", candidate, flags=re.I)
        if not in_section and "|" in candidate:
            candidate = candidate.split("|", 1)[0].strip()
        if not _plausible_human_name(candidate) or _CITY_STATE_RE.search(candidate):
            continue
        supported = _email_supports_name(email, candidate) or (
            file_name and roster_service.normalize_name(candidate) == file_name
        )
        if supported:
            if top and in_section:
                break
            return _title_name(candidate), ""
        if index < 20:
            group = title_like if _JOB_TITLE_RE.search(candidate) else below if in_section else top
            group.append(candidate)
    if top:
        return _title_name(top[0]), ""
    if below:
        return _title_name(below[0]), "Name was found below a section heading; check that it is the person's name"
    if title_like and not file_name:
        # "Kim Driver" is a person and "Truck Driver" is not; let a person decide.
        return _title_name(title_like[0]), "Name may be a job title; check that it is the person's name"
    return "", ""


def _email_supports_name(email: str, name: str) -> bool:
    local = re.sub(r"[^a-z]", "", parser.fold_text(email.split("@", 1)[0]))
    words = re.findall(r"[a-z]+", parser.fold_text(_split_name_and_credentials(name)[0]))
    if len(words) < 2 or not local:
        return False
    first, last = words[0], words[-1]
    return (len(last) >= 3 and last in local and local[0] == first[0]) or (first in local and last in local) or (
        len(first) >= 4 and local == first
    )


def _normalized_heading(value: str) -> str:
    return re.sub(r"[-\s]+", " ", clean_user_field(value).casefold().strip(" :|–—"))


def _looks_like_linkedin_export_lines(lines: list[str]) -> bool:
    headings = {_normalized_heading(line) for line in lines if LINKEDIN_SECTION_HEADING_RE.fullmatch(line.strip(" :|-–—"))}
    has_linkedin_signal = any("linkedin" in line.casefold() for line in lines[:40])
    if "linkedin profile" in headings:
        return True
    has_main_header_pattern = any(
        _plausible_human_name(line)
        and index + 1 < len(lines)
        and _looks_like_linkedin_headline(lines[index + 1])
        and any(_looks_like_location_or_main_context(value) for value in lines[index + 2:index + 5])
        for index, line in enumerate(lines)
    )
    return bool(
        has_linkedin_signal
        and "contact" in headings
        and ((headings & (_LINKEDIN_SIDEBAR_HEADINGS - {"contact"})) or has_main_header_pattern)
    )


def _looks_like_linkedin_headline(value: str) -> bool:
    text = clean_user_field(value)
    if not text or len(text) > 180 or _is_non_name_identity_line(text):
        return False
    return bool(_HEADLINE_ROLE_RE.search(text) or re.search(r"\s(?:@|at)\s|\|", text, re.I))


def _looks_like_location_or_main_context(value: str) -> bool:
    text = clean_user_field(value)
    normalized = _normalized_heading(text)
    if normalized in _LINKEDIN_MAIN_CONTEXT_HEADINGS:
        return True
    return bool(
        re.search(r"\b(?:united states|area|region)\b", text, re.I)
        or ("," in text and len(text) <= 100 and not _looks_like_linkedin_headline(text))
    )


def _detect_linkedin_profile_name(lines: list[str]) -> str:
    """Find the main LinkedIn profile header instead of a sidebar label."""
    scored: list[tuple[int, int, str]] = []
    for index, line in enumerate(lines):
        candidate = clean_user_field(line)
        prefixed = NAME_PREFIX_RE.match(candidate)
        if prefixed:
            candidate = prefixed.group(1).strip()
        if not _plausible_human_name(candidate):
            continue

        previous = lines[index - 1] if index else ""
        following = lines[index + 1:index + 5]
        score = 12 if prefixed else 0
        if _normalized_heading(previous) == "linkedin profile":
            score += 10
        if following and _looks_like_linkedin_headline(following[0]):
            score += 8
        if any(_looks_like_location_or_main_context(value) for value in following[1:]):
            score += 4
        if any(_normalized_heading(value) in _LINKEDIN_MAIN_CONTEXT_HEADINGS for value in following):
            score += 3
        if any(_normalized_heading(value) in _LINKEDIN_SIDEBAR_HEADINGS for value in lines[:index]):
            score += 1
        # Certification/category text often looks name-like but is followed by
        # the actual name rather than a professional headline.
        if following and _plausible_human_name(following[0]):
            score -= 6
        if score >= 8:
            scored.append((score, -index, _title_name(candidate)))
    return max(scored)[2] if scored else ""


def _recognized_credentials(value: str) -> list[str] | None:
    parts = [part.strip() for part in re.split(r"[/;]", value) if part.strip()]
    if not parts:
        return None
    credentials: list[str] = []
    for part in parts:
        key = re.sub(r"[^a-z]", "", part.casefold())
        if key not in _CREDENTIALS:
            return None
        credentials.append(_CREDENTIALS[key])
    return credentials


def _split_name_and_credentials_diagnostic(value: str) -> tuple[str, list[str], bool]:
    """Parse only unambiguous name forms; preserve uncertain punctuation."""
    text = re.sub(r"\s+", " ", clean_user_field(value)).strip()
    if not text:
        return "", [], False

    parenthetical = re.fullmatch(r"(.+?)\s*\(([^()]*)\)", text)
    if parenthetical:
        credentials = _recognized_credentials(parenthetical.group(2))
        if credentials is not None:
            return parenthetical.group(1).strip(), credentials, False
        return text, [], True

    slash_suffix = re.fullmatch(r"(.+?)\s+/\s*([A-Za-z. -]+(?:\s*/\s*[A-Za-z. -]+)+)", text)
    if slash_suffix:
        credentials = _recognized_credentials(slash_suffix.group(2))
        if credentials is not None:
            return slash_suffix.group(1).strip(), credentials, False
        return text, [], True

    chunks = [chunk.strip() for chunk in text.split(",")]
    if len(chunks) == 1:
        return text, [], False

    suffix_credentials: list[str] = []
    suffixes_supported = True
    for chunk in chunks[1:]:
        parsed = _recognized_credentials(chunk)
        if parsed is None:
            suffixes_supported = False
            break
        suffix_credentials.extend(parsed)
    if suffixes_supported:
        return chunks[0], suffix_credentials, False

    # Last, First [Middle], optionally followed by recognized credentials.
    family = chunks[0].split()
    given = chunks[1].split()
    remaining_credentials: list[str] = []
    remaining_supported = True
    for chunk in chunks[2:]:
        parsed = _recognized_credentials(chunk)
        if parsed is None:
            remaining_supported = False
            break
        remaining_credentials.extend(parsed)
    if (
        len(family) == 1
        and 1 <= len(given) <= 3
        and all(_NAME_TOKEN_RE.fullmatch(part) for part in [*family, *given])
        and remaining_supported
    ):
        return " ".join([*given, *family]), remaining_credentials, False

    # An unsupported or malformed suffix is review-worthy, but never grounds
    # for erasing a name that the earlier import layer already accepted.
    return text, [], True


def _split_name_and_credentials(value: str) -> tuple[str, list[str]]:
    main, credentials, _uncertain = _split_name_and_credentials_diagnostic(value)
    return main, credentials


def _is_non_name_identity_line(value: str) -> bool:
    text = re.sub(r"\s+", " ", clean_user_field(value)).strip(" :-|")
    normalized = _normalized_heading(text)
    low = text.casefold()
    return bool(
        not text
        or normalized in _NON_NAME_SECTION_HEADINGS
        or normalized in _GENERIC_IDENTITY_PHRASES
        or DISCLAIMER_RE.search(text)
        or EMAIL_RE.search(text)
        or PHONE_RE.search(text)
        or re.search(r"https?://|www\.|\b\S+\.com\b|\b\S+\.io\b", text, re.I)
        or re.search(r"\((?:linkedin|company|other)\)", text, re.I)
        or any(marker in low for marker in ("linkedin profile", "phone", "email"))
    )


def _plausible_human_name(value: str) -> bool:
    text = re.sub(r"\s+", " ", (value or "").strip(" :-|"))
    if not text or len(text) > 60:
        return False
    if _is_non_name_identity_line(text):
        return False
    low = text.lower()
    if any(marker in low for marker in ("experience", "education", "skills", "summary", "engineer", "manager", "director", "consultant", "new york", "san francisco")):
        return False
    main, credentials = _split_name_and_credentials(text)
    if not main:
        return False
    parts = main.split()
    if len(parts) not in {2, 3, 4, 5}:
        return False
    if not all(_NAME_TOKEN_RE.fullmatch(part) for part in parts):
        return False
    return roster_service.is_plausible_candidate_name(" ".join(parts)) and len(credentials) <= 3


def _title_name_diagnostic(value: str) -> tuple[str, bool]:
    main, credentials, uncertain = _split_name_and_credentials_diagnostic(value)
    if uncertain:
        return main, True

    def title_token(token: str) -> str:
        return "".join(
            piece if piece in {"'", "’", "-"} else piece[:1].upper() + piece[1:].lower()
            for piece in re.split(r"([’'-])", token)
        )

    titled = " ".join(title_token(part) for part in main.split())
    return (f"{titled}, {', '.join(credentials)}" if credentials else titled), False


def _title_name(value: str) -> str:
    return _title_name_diagnostic(value)[0]


def clean_name_with_review(value: Any) -> tuple[str, str]:
    original = roster_service.clean_value(value)
    cleaned, uncertain = _title_name_diagnostic(original)
    if original and not cleaned:
        return original, "Name cleanup could not parse the accepted value; original name was preserved"
    if uncertain:
        return cleaned, "Name suffix or punctuation was preserved because parsing was uncertain"
    return cleaned, ""


def clean_name(value: Any) -> str:
    return clean_name_with_review(value)[0]


def clean_user_field(value: Any) -> str:
    text = roster_service.clean_value(value)
    if not text:
        return ""
    lines = [line.strip(" -:|") for line in text.splitlines() if line.strip() and not DISCLAIMER_RE.search(line)]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def normalize_include_status(value: Any) -> str:
    normalized = roster_service.clean_value(value).lower().replace("_", "-").strip()
    aliases = {
        "active": "active",
        "include": "active",
        "included": "active",
        "yes": "active",
        "true": "active",
        "1": "active",
        "inactive": "inactive",
        "exclude": "excluded",
        "excluded": "excluded",
        "no": "excluded",
        "false": "excluded",
        "archived": "archived",
        "delete": "deleted",
        "deleted": "deleted",
        "remove": "removed",
        "removed": "removed",
    }
    return aliases.get(normalized, "active")


def normalize_source_type(value: Any, *, filename: str = "", text: str = "") -> str:
    raw = roster_service.clean_value(value).lower().replace("-", "_").replace(" ", "_")
    filename_text = filename.lower()
    if raw in {"combined", "merged", "resume_linkedin", "linkedin_resume"}:
        return "combined"
    if raw in {"linkedin", "linkedin_profile", "linkedin_pdf", "linkedin_export"} or _looks_like_linkedin_profile(text):
        return "linkedin_profile"
    if raw in {"resume", "cv"} or "resume" in filename_text or raw in {"pdf", "doc", "docx"}:
        return "resume"
    if raw in {"narrative_profile", "profile", "txt", "document", "ai_extracted", "manual"}:
        return "narrative_profile"
    return raw if raw in {"resume", "linkedin_profile", "narrative_profile", "combined", "spreadsheet"} else "narrative_profile"


def _looks_like_linkedin_profile(text: str) -> bool:
    """Require corroborating export structure; a LinkedIn URL alone is ordinary contact data."""
    clean_text = roster_service.clean_value(text)
    clean_lines = [line.strip() for line in clean_text.splitlines() if line.strip()]
    if _looks_like_linkedin_export_lines(clean_lines):
        return True
    heading_positions: dict[str, int] = {}
    for index, line in enumerate(clean_text.splitlines()):
        match = LINKEDIN_SECTION_HEADING_RE.fullmatch(line.strip(" :|-"))
        if match:
            heading_positions.setdefault(match.group(1).casefold(), index)

    if "linkedin profile" in heading_positions:
        return True

    core_headings = {"experience", "education", "skills"} & heading_positions.keys()
    distinctive_headings = {
        "top skills",
        "licenses",
        "licenses & certifications",
        "recommendations",
        "accomplishments",
    } & heading_positions.keys()

    ordered_profile = all(
        heading in heading_positions for heading in ("profile", "experience", "education", "skills")
    ) and (
        heading_positions["profile"]
        < heading_positions["experience"]
        < heading_positions["education"]
        < heading_positions["skills"]
    )
    if ordered_profile:
        return True

    if roster_service.LINKEDIN_PROFILE_RE.search(clean_text):
        return len(core_headings) >= 2 and bool(distinctive_headings)
    return len(core_headings) >= 2 and len(distinctive_headings) >= 2


def _preserve_complete_source_text(payload: dict[str, Any], source_text: str) -> None:
    """Keep a useful redacted preview and hand raw text to protected provenance."""
    complete_text = clean_user_field(source_text)
    if not complete_text:
        return

    # Candidate preview fields feed the profile and export surfaces. Always use
    # the complete document-level redaction here rather than trusting a partial
    # provider response or comparing a redacted preview with the raw document.
    target = "linkedin_info" if payload.get("source_type") == "linkedin_profile" else "resume_info"
    redacted_complete_text = clean_user_field(ai_service.redact_pii(complete_text)) or roster_service.NO_INFO
    payload[target] = redacted_complete_text
    structured_target = (
        "linkedin_structured_json" if target == "linkedin_info" else "resume_structured_json"
    )
    payload[structured_target] = json.dumps({"text": redacted_complete_text}, ensure_ascii=False)

    # This transient field is filtered out of the candidate payload by
    # cloud_db._prepare_candidate_payload. Backend.upsert_roster consumes it
    # only as the raw_text override for the existing protected, tenant-scoped
    # profile_source_contents record.
    payload[PROTECTED_SOURCE_TEXT_FIELD] = complete_text


def _combined_source_type(payload: dict[str, Any]) -> str:
    has_resume = roster_service.clean_value(payload.get("resume_info")) not in {"", roster_service.NO_INFO}
    has_linkedin = roster_service.clean_value(payload.get("linkedin_info")) not in {"", roster_service.NO_INFO}
    return "combined" if has_resume and has_linkedin else normalize_source_type(payload.get("source_type"))


GENERIC_REVIEW_REASONS = {"review imported document", "pending", "review document"}


def _normalized_review_reason(flag: Any, reason: Any, *, skip_review: bool, has_name: bool) -> str:
    if skip_review and has_name:
        return ""
    clean = clean_user_field(reason)
    if clean.lower() in GENERIC_REVIEW_REASONS:
        return ""
    return clean


def _normalized_review_flag(flag: Any, reason: Any, *, skip_review: bool, has_name: bool) -> str:
    if skip_review and has_name:
        return ""
    reason_text = _normalized_review_reason(flag, reason, skip_review=skip_review, has_name=has_name)
    clean = roster_service.clean_value(flag)
    if clean.lower() in GENERIC_REVIEW_REASONS or (clean.lower() == "pending" and not reason_text):
        return ""
    if reason_text and not clean:
        return "Needs attention"
    return clean


def _filename_name(filename: str) -> str:
    stem = Path(filename or "").stem
    stem = re.sub(r"[_-]+", " ", stem)
    stem = re.sub(r"\b(resume|cv|profile|linkedin)\b", "", stem, flags=re.I)
    return _title_name(stem) if _plausible_human_name(stem) else ""


def _explicit_skill_lists(lines: list[str]) -> list[str]:
    """Keep short, explicitly delimited lists even for unfamiliar technologies."""
    skills = []
    for index, line in enumerate(lines):
        match = re.fullmatch(r"(?:(?:technical|top|core)\s+)?skills\s*(?:[:|]\s*(.*))?", line, re.I)
        if not match:
            continue
        value = match.group(1) or (lines[index + 1] if index + 1 < len(lines) else "")
        if not re.search(r"[,;|]", value) or _ATOMIC_SOURCE_TOKEN_RE.search(value) or PHONE_RE.search(value):
            continue
        parts = [part.strip() for part in re.split(r"[,;|]", value) if part.strip()]
        if 2 <= len(parts) <= 50 and all(
            len(part) <= 60 and len(part.split()) <= 6 and not part.endswith(".") and ":" not in part
            for part in parts
        ):
            skills.extend(parts)
    return skills


def _extract_terms(text: str, terms: list[str]) -> list[str]:
    # A substring match labels PostgreSQL as SQL and "guide" as GUI.
    return [term for term in terms if re.search(rf"\b{re.escape(term)}\b", text, re.I)]


def _clean_job_title(value: str) -> str:
    """Return a job title only when the text reads as one, not as a sentence."""
    text = clean_user_field(value).strip(" ,")
    words = text.split()
    if not words or len(words) > 8 or not text[0].isupper() or re.search(r"[.;:?!@]|\d{2}", text):
        return ""
    if _NOT_A_JOB_RE.search(text) or not _JOB_TITLE_RE.search(text):
        return ""
    loose = [word for word in words[1:] if word[0].islower() and word not in _TITLE_CONNECTORS]
    return "" if loose and len(words) > 4 else text


def _clean_employer(value: str) -> str:
    """Trim dates, places and trailing prose; return "" when no name remains."""
    text = _DATE_RANGE_RE.sub("", clean_user_field(value)).split("|", 1)[0]
    text = re.sub(r",\s*[A-Z][\w .'’-]+,\s*[A-Z]{2}\s*$", "", text.strip(" ,()|–—-"))
    words = text.split()
    if not words or (words[0][0].islower() and len(words) > 1):
        return ""
    for index, word in enumerate(words):
        if index and word[0].islower() and word not in _TITLE_CONNECTORS:
            words = words[:index]
            break
    while len(words) > 1 and words[-1] in _TITLE_CONNECTORS:
        words.pop()
    return "" if len(words) > 8 else " ".join(words).strip(" ,()–—-")


def has_job_title(text: str) -> bool:
    return any(len(line.split()) <= 8 and _JOB_TITLE_RE.search(line) for line in (text or "").splitlines())


def _role_at_employer(line: str) -> tuple[str, str]:
    clean = clean_user_field(line)
    match = re.search(r"^(?P<title>[A-ZÀ-Þ][\w /&+.,'’-]{1,80}?)\s+(?:at|@)\s+(?P<company>.+)$", clean)
    if not match or _plausible_human_name(clean) and not _JOB_TITLE_RE.search(clean):
        return "", ""
    title = _clean_job_title(match.group("title"))
    if not title:
        # Titles outside the known list ("Volunteer at ...") must be short.
        title = clean_user_field(match.group("title"))
        if len(title.split()) > 4 or _NOT_A_JOB_RE.search(title):
            return "", ""
    company = _clean_employer(match.group("company"))
    return (title, company) if company else ("", "")


def _role_beside_employer(line: str) -> tuple[str, str]:
    """Read "Title, Employer" and "Employer | Title | 2020 - Present" entries."""
    clean = _DATE_RANGE_RE.sub("", clean_user_field(line)).strip(" ,()|–—-")
    if clean.endswith(".") and not _ORGANIZATION_RE.search(clean.rsplit(" ", 1)[-1]):
        return "", ""  # A sentence, not a heading line.
    parts = [part.strip(" ()") for part in re.split(r"\s*\|\s*|\s+[–—-]\s+|\t+|,\s+", clean) if part.strip(" ()")]
    titles = [title for part in parts if (title := _clean_job_title(part)) and not _ORGANIZATION_RE.search(part)]
    if len(titles) != 1 or not any(
        _clean_job_title(part) or _ORGANIZATION_RE.search(part) for part in parts[:1]
    ):
        return "", ""
    # Without a word such as "Labs" or "Inc", a place or team looks the same as
    # an employer, so the employer stays blank.
    employers = [part for part in parts if _ORGANIZATION_RE.search(part) and len(part.split()) <= 8 and part[0].isupper()]
    return titles[0], employers[0] if len(employers) == 1 else ""


def _experience_roles(lines: list[str]) -> list[tuple[str, str, bool]]:
    """Read (title, employer, is current) from the lines of an experience section."""
    roles: list[tuple[str, str, bool]] = []
    for index, line in enumerate(lines):
        title, company = _role_at_employer(line)
        if not title:
            title, company = _role_beside_employer(line)
        if not title:
            continue
        nearby = [
            value for value in lines[max(0, index - 1):index + 3]
            if value is line or not (_role_at_employer(value)[0] or _role_beside_employer(value)[0])
        ]
        if not company:
            employers = [
                name for value in (lines[max(0, index - 1):index] + lines[index + 1:index + 2])
                if value in nearby and not value.rstrip().endswith((".", ";")) and len(value.split()) <= 12
                and (name := _clean_employer(re.split(r"\s+[–—-]\s+|,\s", value)[0]))
                and _ORGANIZATION_RE.search(name)
            ]
            company = employers[0] if len(employers) == 1 else ""
        after = nearby[nearby.index(line):]
        roles.append((title, company, any(_CURRENT_DATE_RE.search(value) for value in after)))
    return roles


def _extract_current_role(
    lines: list[str],
    *,
    candidate_name: str = "",
    linkedin_profile: bool = False,
) -> tuple[str, str]:
    for index, line in enumerate(lines[:30]):
        clean = clean_user_field(line)
        match = _TITLE_LABEL_RE.search(clean)
        if match:
            company = clean_user_field(match.group("company") or "")
            for value in lines[max(0, index - 1):index + 2]:
                employer = _EMPLOYER_LABEL_RE.match(clean_user_field(value))
                company = company or (employer.group("company").strip() if employer else "")
            return clean_user_field(match.group("title")), company

    header: list[str] = []
    experience: list[str] = []
    section = "header"
    for line in lines:
        if parser.is_document_heading(line):
            folded = parser.fold_text(line)
            section = (
                "experience" if _EXPERIENCE_HEADING_RE.search(folded) and "volunteer" not in folded
                else section if section == "header" and _IDENTITY_HEADING_RE.search(folded)
                else "other"
            )
        elif section == "experience":
            experience.append(line)
        elif section == "header":
            header.append(line)
    for line in header[:30]:
        title, company = _role_at_employer(line)
        if title:
            return title, company
    roles = _experience_roles(experience)
    if roles:
        title, company, _current = next((role for role in roles if role[2]), roles[0])
        return title, company

    if linkedin_profile and candidate_name:
        normalized_name = roster_service.normalize_name(candidate_name.split(",", 1)[0])
        for index, line in enumerate(lines[:-1]):
            if roster_service.normalize_name(line.split(",", 1)[0]) != normalized_name:
                continue
            headline = clean_user_field(lines[index + 1])
            if not _looks_like_linkedin_headline(headline):
                continue
            match = re.match(r"^(?P<title>.+?)\s+(?:at|@)\s+(?P<company>[^|]+)", headline, re.I)
            if match:
                return clean_user_field(match.group("title")), clean_user_field(match.group("company"))
            return headline, ""
    if candidate_name:
        normalized_name = roster_service.normalize_name(candidate_name.split(",", 1)[0])
        for index, line in enumerate(header):
            if normalized_name and normalized_name in roster_service.normalize_name(line):
                for value in header[index + 1:index + 4]:
                    title = _clean_job_title(value.split("|", 1)[0])
                    if title:
                        return title, ""
                break
    return "", ""


def _extract_profile_summary(lines: list[str]) -> str:
    for line in lines[:40]:
        clean = clean_user_field(line)
        if not clean or _plausible_human_name(clean):
            continue
        if re.search(r"\b(fellow|engineer|developer|support|intern|mentee|assistant|business development|product)\b", clean, re.I):
            return clean
    return ""


def _extract_roles(lines: list[str]) -> list[str]:
    roles: list[str] = []
    role_markers = (
        "fellow",
        "intern",
        "mentee",
        "assistant",
        "peer model",
        "business development",
        "product",
        "support",
        "engineer",
        "developer",
        "analyst",
        "coordinator",
        "manager",
        "specialist",
    )
    skip_lines = {
        "experience",
        "education",
        "top skills",
        "skills",
        "certifications",
        "languages",
        "summary",
        "linkedin profile",
    }
    for line in lines:
        clean = clean_user_field(line)
        if not clean or clean.lower() in skip_lines:
            continue
        # Short job descriptions can otherwise pass the human-name heuristic.
        if _plausible_human_name(clean) and not re.search(r"\S+\s+at\s+\S+", clean, re.I):
            continue
        if len(clean) > 100:
            continue
        if any(re.search(rf"\b{re.escape(marker)}\b", clean, flags=re.I) for marker in role_markers):
            roles.append(clean)
    return roles


def _json_structured_fields(extracted: ExtractedCandidate) -> dict[str, Any]:
    fields = extracted.structured_fields()
    result: dict[str, Any] = {}
    for key, value in fields.items():
        value = _clean_structured_value(value)
        if key in {"resume_structured_json", "linkedin_structured_json", "evidence_records_json"}:
            value = _redact_structured_pii(value)
        if key.endswith("_json"):
            result[key] = json.dumps(value, ensure_ascii=False)
        else:
            result[key] = clean_user_field(value)
    return result


def _redact_structured_pii(value: Any) -> Any:
    """Apply the preview PII policy to nested free-text provenance copies."""
    if isinstance(value, str):
        return clean_user_field(ai_service.redact_pii(value))
    if isinstance(value, list):
        return [_redact_structured_pii(item) for item in value]
    if isinstance(value, dict):
        return {key: _redact_structured_pii(item) for key, item in value.items()}
    return value


def _clean_structured_value(value: Any) -> Any:
    if isinstance(value, str):
        return clean_user_field(value)
    if isinstance(value, list):
        cleaned = [_clean_structured_value(item) for item in value]
        return [item for item in cleaned if item not in ("", [], {})]
    if isinstance(value, dict):
        return {key: cleaned for key, item in value.items() if (cleaned := _clean_structured_value(item)) not in ("", [], {})}
    return value

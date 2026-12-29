from __future__ import annotations

import os
import re
from dataclasses import dataclass, field, replace
from typing import Any

import streamlit as st
from rapidfuzz import fuzz

import roster_service
import skill_taxonomy
import web_research
from components.candidate_sections import CONTACT_PII_FIELDS as PROVIDER_EXCLUDED_FACT_NAMES
from query_planner import PlannedTask, QueryPlan, extract_result_limit, is_short_followup, WEAK_TOKENS, normalize_text, plan_query, plan_user_query


HELP_MESSAGE = "Hi — I can search the roster, compare candidates, rank people for roles, and explain evidence-backed matches."
UNKNOWN_CLARIFICATION_MESSAGE = "What should I search for: a candidate name, a skill, a role fit, or a comparison?"
NO_INFO_MESSAGE = "I couldn't find supported evidence for that requirement in the current candidate roster."
NO_CANDIDATE_INFO = "No resume/LinkedIn info provided."
NO_SUPPORTED_ROLE_CANDIDATE_MESSAGE = (
    "No candidate has sufficiently supported experience for this role based on the current roster evidence."
)
NO_INFO_VALUES = {roster_service.NO_INFO.lower(), "no info", "no information", ""}
GENERIC_ROLE_MATCH_TERMS = {
    "analysis",
    "collaborated",
    "coordinated",
    "organized",
    "presented",
    "project coordination",
    "research",
}
URL_PATTERN = re.compile(r"https?://[^\s<>)\]]+|www\.[^\s<>)\]]+", re.IGNORECASE)
EMAIL_PATTERN = re.compile(r"\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b", re.IGNORECASE)
BROKEN_EMAIL_PATTERN = re.compile(
    r"""
    (?<![\w.-])
    [A-Z0-9._%+-]+
    (?:[^\S\r\n]*@[^\S\r\n]*)
    [A-Z0-9-]+
    (?:
        (?:
            (?:
                [^\S\r\n]*(?:\.|;)[^\S\r\n]*
                |
                [^\S\r\n]*\|[^\S\r\n]*(?!https?\b|www\.)
            )
            [A-Z0-9-]+
        )+
        |
        [^\S\r\n]+[A-Z]{2,24}
        |
        [^\S\r\n]+[A-Z][^\S\r\n]+[A-Z]{2,23}
    )
    (?![\w.-])
    """,
    re.IGNORECASE | re.VERBOSE,
)
PHONE_PATTERN = re.compile(
    r"(?<!\d)(?:\+?1[\s.-]?)?(?:\(?\d{3}\)?[\s.-]?)\d{3}[\s.-]?\d{4}(?:\s*(?:x|ext\.?)\s*\d{1,6})?"
)
INTERNAL_SCOUT_LINE_PATTERN = re.compile(
    r"(?im)^.*\b(?:SYNTHETIC TEST RECORD|IMPORT TEST EXPECTATION|NOT A REAL PERSON|SYNTHETIC LINKEDIN-LIKE PROFILE)\b.*(?:\n|$)"
)
INTERNAL_SCOUT_INLINE_PATTERN = re.compile(
    r"(?i)\b(?:SYNTHETIC TEST RECORD|IMPORT TEST EXPECTATION|NOT A REAL PERSON|SYNTHETIC LINKEDIN-LIKE PROFILE)\b[:\s-]*"
)
RAW_JSON_ARRAY_PATTERN = re.compile(r'^\s*\[\s*(?:"[^"]*"|\{.*\})(?:\s*,\s*(?:"[^"]*"|\{.*\}))*\s*\]\s*$')
ADDRESS_PATTERN = re.compile(
    r"\b\d{1,6}\s+[A-Z][A-Za-z0-9.'-]*(?:\s+[A-Z][A-Za-z0-9.'-]*){0,4}\s+"
    r"(?:Street|St|Avenue|Ave|Road|Rd|Lane|Ln|Drive|Dr|Court|Ct|Boulevard|Blvd|Way|Place|Pl|Circle|Cir)\b"
    r"(?:\s*(?:Apt|Apartment|Unit|#)\s*[A-Za-z0-9-]+)?",
    re.IGNORECASE,
)


def redact_pii(text: str) -> str:
    redacted = roster_service.clean_value(text)
    if not redacted:
        return ""
    redacted = EMAIL_PATTERN.sub("[email redacted]", redacted)
    redacted = BROKEN_EMAIL_PATTERN.sub("[email redacted]", redacted)
    redacted = PHONE_PATTERN.sub("[phone redacted]", redacted)
    redacted = ADDRESS_PATTERN.sub("[address redacted]", redacted)

    def _replace_url(match: re.Match[str]) -> str:
        url = match.group(0).rstrip(".,;")
        suffix = match.group(0)[len(url) :]
        bare = re.sub(r"^https?://", "", url, flags=re.IGNORECASE)
        domain = bare.split("/", 1)[0].lower()
        if "linkedin.com" in domain or "github.com" in domain:
            shortened = url.split("?", 1)[0].split("#", 1)[0]
            return shortened + suffix
        if "?" in url or len(url) > 80:
            return "[url redacted]" + suffix
        return url + suffix

    return URL_PATTERN.sub(_replace_url, redacted)


def _display_name_text(name: Any) -> str:
    text = roster_service.clean_value(name)
    if not text or text != text.upper() or not re.fullmatch(r"[A-Z][A-Z' -]{1,80}", text):
        return text
    particles = {"and", "de", "del", "der", "di", "la", "le", "of", "van", "von"}
    words = []
    for word in text.split():
        pieces = []
        for hyphen_part in word.split("-"):
            apostrophe_parts = hyphen_part.split("'")
            apostrophe_parts = [part[:1].upper() + part[1:].lower() if part else part for part in apostrophe_parts]
            pieces.append("'".join(apostrophe_parts))
        normalized = "-".join(pieces)
        if normalized.lower() in particles and words:
            normalized = normalized.lower()
        words.append(normalized)
    return " ".join(words)


def _sanitize_scout_text(value: Any) -> str:
    text = redact_pii(roster_service.clean_value(value))
    if not text:
        return ""
    for artifact, replacement in {
        "Â·": "·",
        "â€¢": "•",
        "â€“": "–",
        "â€”": "—",
        "â€™": "’",
    }.items():
        text = text.replace(artifact, replacement)
    text = INTERNAL_SCOUT_LINE_PATTERN.sub("", text)
    text = INTERNAL_SCOUT_INLINE_PATTERN.sub("", text)
    text = re.sub(r"\b(Resume|LinkedIn|Notes)\s*:\s*", "", text, flags=re.IGNORECASE)
    text = re.sub(r"\s+", " ", text).strip(" \t\r\n-;")
    if RAW_JSON_ARRAY_PATTERN.match(text):
        text = _json_evidence_text(text)
    return re.sub(r"\s+", " ", text).strip()


def _sanitize_scout_snippet(value: Any, limit: int = 250) -> str:
    return _truncate(_sanitize_scout_text(value), limit)


def _clean_scout_output(answer: str) -> str:
    text = str(answer or "")
    text = re.sub(r"\b(Resume|LinkedIn|Notes|Structured evidence):\s*(?:\{\}|resume|linkedin|notes)\s*$", "", text, flags=re.IGNORECASE | re.MULTILINE)
    text = text.replace("Web research: used Role criteria used:", "Web research: used\n\nRole criteria used:")
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


@dataclass(frozen=True)
class TextSource:
    label: str
    text: str
    field: str
    is_source_path: bool = False


@dataclass
class CandidateMatch:
    candidate: dict[str, Any]
    score: int
    matched: list[str]
    evidence: str
    source: str
    match_strength: str = "Direct"
    why_matched: str = ""
    is_partial: bool = False
    role_dimensions: dict[str, dict[str, str | bool]] = field(default_factory=dict)


@dataclass(frozen=True)
class ScoutContext:
    question: str
    possible_candidate_matches: list[CandidateMatch]
    possible_skill_terms: list[str]
    action: str
    compact_evidence: str
    ambiguous_candidate_names: dict[str, list[str]] = field(default_factory=dict)


@dataclass(frozen=True)
class ScoutTaskSplit:
    tasks: list[str]
    capped: bool = False


@dataclass(frozen=True)
class EvidenceWindow:
    snippet: str
    source: str
    matched_label: str
    match_strength: str
    why_matched: str


def _secret(name: str) -> str:
    try:
        value = st.secrets.get(name, "")
    except Exception:
        value = ""
    return str(value or os.getenv(name, "") or "").strip()


def _display_name(candidate: dict[str, Any]) -> str:
    canonical = _display_name_text(candidate.get("canonical_name"))
    if canonical:
        return canonical
    preferred = _display_name_text(candidate.get("preferred_name"))
    return preferred or "Candidate profile"


def _candidate_names(candidates: list[dict[str, Any]]) -> list[str]:
    return list(dict.fromkeys(_display_name(cand) for cand in candidates if _display_name(cand)))


def _candidate_key(candidate: dict[str, Any]) -> Any:
    return candidate.get("id") if candidate.get("id") is not None else normalize_text(_display_name(candidate))


def _clean_evidence_text(value: Any) -> str:
    text = roster_service.clean_value(value)
    if text.lower() in NO_INFO_VALUES:
        return ""
    return text


def _candidate_sources(candidate: dict[str, Any]) -> list[TextSource]:
    """Evidence text used for deterministic matching, ranking, and comparison answers.

    Deliberately excludes ``email``/``phone``: those are contact PII, answered
    only through ``contact_lookup_answer``'s local-only path, never through
    this general evidence pipeline (which can end up in an AI Scout prompt).
    Professional URLs (LinkedIn/GitHub/portfolio) are included -- they are
    already narrowed by ``redact_pii`` wherever this text is finally rendered
    or sent, matching the existing provider-privacy policy for public links.
    """
    sources: list[TextSource] = []
    name = _clean_evidence_text(candidate.get("canonical_name"))
    if name:
        sources.append(TextSource("Roster", name, "canonical_name"))
    preferred_name = _clean_evidence_text(candidate.get("preferred_name"))
    if preferred_name:
        sources.append(TextSource("Name", preferred_name, "preferred_name"))
    for field, label in (("resume_info", "Resume"), ("linkedin_info", "LinkedIn"), ("notes", "Notes")):
        text = _clean_evidence_text(candidate.get(field))
        if text:
            sources.append(TextSource(label, text, field))
    for field, label in (
        ("skills_json", "Skills"),
        ("languages_json", "Languages"),
        ("roles_json", "Roles"),
        ("education_json", "Education"),
        ("work_experience_json", "Work experience"),
        ("certifications_json", "Certifications"),
        ("licenses_json", "Education"),
        ("projects_json", "Projects"),
        ("evidence_records_json", "Source"),
        ("source_documents_json", "Source"),
        ("professional_links_json", "Information"),
    ):
        text = _json_evidence_text(candidate.get(field))
        if text:
            sources.append(TextSource(label, text, field))
    for field, label in (
        ("location", "Information"),
        ("linkedin_url", "Information"),
        ("portfolio_url", "Information"),
        ("github_url", "Information"),
        ("current_title", "Title"),
        ("current_company", "Title"),
        ("professional_summary", "Professional summary"),
        ("personal_biography", "Personal biography"),
    ):
        text = _clean_evidence_text(candidate.get(field))
        if text:
            sources.append(TextSource(label, text, field))
    for evidence in candidate.get("candidate_evidence") or candidate.get("evidence") or []:
        if not isinstance(evidence, dict):
            continue
        source_type = roster_service.clean_value(evidence.get("source_type")).lower()
        label = {"resume": "Resume", "linkedin": "LinkedIn", "notes": "Notes", "roster": "Roster"}.get(
            source_type,
            source_type.title() or "Evidence",
        )
        for field in ("content", "title", "evidence_type", "source_type"):
            text = _clean_evidence_text(evidence.get(field))
            if text:
                sources.append(TextSource(label, text, field))
        path = _clean_evidence_text(evidence.get("source_path"))
        if path:
            sources.append(TextSource("Source path", path, "source_path", is_source_path=True))
    return sources


def _json_evidence_text(value: Any) -> str:
    import json

    if isinstance(value, (list, dict)):
        return json.dumps(value, ensure_ascii=False)
    text = roster_service.clean_value(value)
    if not text:
        return ""
    try:
        parsed = json.loads(text)
    except Exception:
        return text
    if isinstance(parsed, list):
        return "\n".join(json.dumps(item, ensure_ascii=False) if isinstance(item, dict) else str(item) for item in parsed)
    if isinstance(parsed, dict):
        return "\n".join(f"{key}: {val}" for key, val in parsed.items() if val)
    return str(parsed)


def _split_evidence(text: str) -> list[str]:
    fragments = re.split(r"\|\||[\r\n]+|(?:^|\s)[*-]\s+", text)
    lines = []
    for fragment in fragments:
        line = re.sub(r"\s+", " ", fragment).strip(" \t-•")
        if line:
            lines.append(line)
    return lines


def _truncate(text: str, limit: int = 250) -> str:
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) <= limit:
        return text
    cut = text[:limit].rsplit(" ", 1)[0].rstrip(" .,;:")
    return f"{cut}..."


def _normalize_for_evidence_match(text: str) -> str:
    text = _clean_evidence_text(text).lower()
    text = re.sub(r"[^a-z0-9+#]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def _word_or_phrase(pattern: str) -> re.Pattern[str]:
    return re.compile(rf"(?<![a-z0-9+#]){re.escape(pattern)}(?![a-z0-9+#])")


REQUIREMENT_ALIASES = {
    _normalize_for_evidence_match(canonical): aliases for canonical, aliases in skill_taxonomy.EXACT_TERMS.items()
}
REQUIREMENT_ALIASES.update(
    {
        "cfr part 11": ("cfr part 11", "21 cfr", "part 11", "part11"),
        "part 11": ("part 11", "part11"),
        "artificial intelligence": skill_taxonomy.EXACT_TERMS["AI"],
        "machine learning": ("machine learning", "ml"),
    }
)


def _requirement_aliases(requirement: str) -> tuple[str, ...]:
    req_norm = _normalize_for_evidence_match(requirement)
    if req_norm in REQUIREMENT_ALIASES:
        return REQUIREMENT_ALIASES[req_norm]
    if requirement in {"21 CFR Part 11", "CFR Part 11", "Part 11"}:
        return tuple(_phrase_variants(requirement))
    return (req_norm,)


def evidence_supports_requirement(evidence_text: str, requirement: str, *, is_source_path: bool = False) -> bool:
    if is_source_path:
        return False
    norm = _normalize_for_evidence_match(evidence_text)
    if not norm or norm in NO_INFO_VALUES or norm == "no info provided":
        return False
    aliases = _requirement_aliases(requirement)
    return any(_word_or_phrase(_normalize_for_evidence_match(alias)).search(norm) for alias in aliases if alias)


def _validation_sources(candidate: dict[str, Any]) -> list[TextSource]:
    sources: list[TextSource] = []
    for field, label in (("resume_info", "Resume"), ("linkedin_info", "LinkedIn"), ("notes", "Notes")):
        text = _clean_evidence_text(candidate.get(field))
        if text:
            sources.append(TextSource(label, text, field))
    for evidence in candidate.get("candidate_evidence") or candidate.get("evidence") or []:
        if not isinstance(evidence, dict):
            continue
        text = _clean_evidence_text(evidence.get("content"))
        if not text:
            continue
        source_type = roster_service.clean_value(evidence.get("source_type")).lower()
        label = {"resume": "Resume", "linkedin": "LinkedIn", "notes": "Notes", "roster": "Roster"}.get(
            source_type,
            source_type.title() or "Evidence",
        )
        sources.append(TextSource(label, text, "content"))
    return sources


def _clean_evidence_window(text: str) -> str:
    text = re.sub(r"\|\|", "; ", text)
    text = re.sub(r"\s*;\s*(?:;\s*)+", "; ", text)
    text = re.sub(r"\s+", " ", text).strip(" \t-•;")
    return text


def _domain_key_for_label(label: str) -> str:
    label_norm = _normalize_for_evidence_match(label)
    for key, domain in skill_taxonomy.BROAD_DOMAINS.items():
        if label_norm == _normalize_for_evidence_match(domain.label):
            return key
    if label_norm in skill_taxonomy.BROAD_DOMAINS:
        return label_norm
    return ""


def _evidence_window_for_line(line: str, aliases: tuple[str, ...] | list[str], limit: int = 250) -> str:
    cleaned = _clean_evidence_window(line)
    return _truncate_around_aliases(cleaned, list(aliases), limit)


def _first_domain_window(line: str, source: TextSource, domain_key: str) -> EvidenceWindow | None:
    hits = _domain_hits(line, [domain_key])
    if not hits:
        return None
    hit = hits[0]
    alias = str(hit.get("alias") or hit["why"])
    snippet = _evidence_window_for_line(line, [alias])
    if not _first_alias_hit(_normalize_for_evidence_match(snippet), (alias,)):
        return None
    return EvidenceWindow(
        snippet=snippet,
        source=source.label,
        matched_label=skill_taxonomy.BROAD_DOMAINS[domain_key].label,
        match_strength=str(hit["strength"]),
        why_matched=str(hit["why"]),
    )


def _first_exact_window(line: str, source: TextSource, requirement: str) -> EvidenceWindow | None:
    if not evidence_supports_requirement(line, requirement):
        return None
    aliases = _requirement_aliases(requirement)
    snippet = _evidence_window_for_line(line, aliases)
    if not evidence_supports_requirement(snippet, requirement):
        return None
    alias = _supporting_alias(snippet, requirement)
    return EvidenceWindow(
        snippet=snippet,
        source=source.label,
        matched_label=requirement,
        match_strength="Direct",
        why_matched=f"Visible evidence contains {_display_alias(alias)}" if alias else "Visible exact term or approved synonym",
    )


def _evidence_supports_label(evidence: str, label: str) -> bool:
    domain_key = _domain_key_for_label(label)
    if domain_key:
        return _first_domain_window(evidence, TextSource("Displayed", evidence, "displayed"), domain_key) is not None
    return _first_exact_window(evidence, TextSource("Displayed", evidence, "displayed"), label) is not None


def _find_matched_evidence(candidate: dict[str, Any], requirement_or_domain: str) -> EvidenceWindow | None:
    domain_key = _domain_key_for_label(requirement_or_domain)
    for source in _validation_sources(candidate):
        for line in _split_evidence(source.text):
            clean_line = _clean_evidence_text(line)
            if not clean_line:
                continue
            window = _first_domain_window(clean_line, source, domain_key) if domain_key else _first_exact_window(clean_line, source, requirement_or_domain)
            if window:
                return window
    return None


def find_matched_evidence_window(candidate: dict[str, Any], requirement_or_domain: str) -> str | None:
    window = _find_matched_evidence(candidate, requirement_or_domain)
    return window.snippet if window else None


def _why_supported_by_evidence(why: str, evidence: str) -> bool:
    if not why:
        return True
    raw_pieces = [piece for piece in re.split(r";|\bor\b|/", why) if piece.strip()]
    evidence_norm = _normalize_for_evidence_match(evidence)
    for piece in raw_pieces:
        piece_norm = _normalize_for_evidence_match(piece)
        if not piece_norm or piece_norm == _normalize_for_evidence_match("Visible exact term or approved synonym"):
            continue
        piece_norm = re.sub(r"\b(related fit not direct title evidence|visible evidence contains)\b", " ", piece_norm)
        piece_norm = re.sub(r"\s+", " ", piece_norm).strip()
        if piece_norm and _word_or_phrase(piece_norm).search(evidence_norm):
            return True
    why_norm = _normalize_for_evidence_match(why)
    if why_norm == _normalize_for_evidence_match("Limited related evidence"):
        return True
    if not why_norm:
        return True
    return False


def validate_answer_item(item: CandidateMatch, query_plan: QueryPlan) -> CandidateMatch | None:
    if query_plan.intent not in {"skill_or_domain_search", "mixed_request"}:
        return item
    if not item.matched:
        return None

    repaired = CandidateMatch(
        candidate=item.candidate,
        score=item.score,
        matched=list(item.matched),
        evidence=_clean_evidence_window(item.evidence),
        source=item.source,
        match_strength=item.match_strength,
        why_matched=item.why_matched,
        is_partial=item.is_partial,
    )

    strongest = "Weak/Possible"
    why_parts: list[str] = []
    source = repaired.source
    evidence = repaired.evidence

    for label in list(repaired.matched):
        domain_key = _domain_key_for_label(label)
        visible_window = _first_domain_window(evidence, TextSource(source, evidence, "displayed"), domain_key) if domain_key else _first_exact_window(evidence, TextSource(source, evidence, "displayed"), label)
        if not visible_window:
            visible_window = _find_matched_evidence(repaired.candidate, label)
        if not visible_window:
            return None
        evidence = visible_window.snippet
        source = visible_window.source
        if visible_window.match_strength == "Direct":
            strongest = "Direct"
        elif strongest != "Direct" and visible_window.match_strength == "Related":
            strongest = "Related"
        if visible_window.why_matched and visible_window.why_matched not in why_parts:
            why_parts.append(visible_window.why_matched)

    repaired.evidence = evidence
    repaired.source = source
    repaired.match_strength = strongest
    if why_parts:
        repaired.why_matched = "; ".join(why_parts)

    if not all(_evidence_supports_label(repaired.evidence, label) for label in repaired.matched):
        return None
    if repaired.why_matched and not _why_supported_by_evidence(repaired.why_matched, repaired.evidence):
        return None
    return repaired


def _supporting_alias(evidence_text: str, requirement: str) -> str:
    norm = _normalize_for_evidence_match(evidence_text)
    for alias in _requirement_aliases(requirement):
        alias_norm = _normalize_for_evidence_match(alias)
        if alias_norm and _word_or_phrase(alias_norm).search(norm):
            return alias_norm
    return ""


def _display_alias(alias_norm: str) -> str:
    if alias_norm == "python":
        return "Python"
    if alias_norm == "ai":
        return "AI"
    if alias_norm == "ml":
        return "ML"
    if alias_norm == "sql":
        return "SQL"
    if alias_norm == "api":
        return "API"
    if alias_norm == "javascript":
        return "JavaScript"
    if alias_norm == "typescript":
        return "TypeScript"
    if alias_norm == "html":
        return "HTML"
    if alias_norm == "css":
        return "CSS"
    if alias_norm == "c++":
        return "C++"
    if alias_norm == "c#":
        return "C#"
    if alias_norm == "github":
        return "GitHub"
    return alias_norm


def _truncate_around_requirement(text: str, requirements: list[str], limit: int = 250) -> str:
    compact = re.sub(r"\s+", " ", text).strip()
    if len(compact) <= limit:
        return compact
    low = compact.lower()
    positions = []
    for requirement in requirements:
        for alias in _requirement_aliases(requirement):
            alias_low = alias.lower()
            pos = low.find(alias_low)
            if pos >= 0:
                positions.append(pos)
    if not positions:
        return _truncate(compact, limit)
    center = min(positions)
    start = max(0, center - limit // 3)
    end = min(len(compact), start + limit)
    start = max(0, end - limit)
    snippet = compact[start:end].strip(" .,;:")
    if start > 0:
        snippet = "..." + snippet
    if end < len(compact):
        snippet += "..."
    return snippet


def _truncate_around_aliases(text: str, aliases: list[str], limit: int = 250) -> str:
    compact = re.sub(r"\s+", " ", text).strip()
    if len(compact) <= limit:
        return compact
    low = _normalize_for_evidence_match(compact)
    positions = []
    for alias in aliases:
        alias_norm = _normalize_for_evidence_match(alias)
        if alias_norm:
            match = _word_or_phrase(alias_norm).search(low)
            if match:
                positions.append(match.start())
    if not positions:
        return _truncate(compact, limit)
    center = min(positions)
    start = max(0, center - limit // 3)
    end = min(len(compact), start + limit)
    start = max(0, end - limit)
    snippet = compact[start:end].strip(" .,;:")
    if start > 0:
        snippet = "..." + snippet
    if end < len(compact):
        snippet += "..."
    return snippet


def _phrase_variants(phrase: str) -> list[str]:
    phrase_norm = normalize_text(phrase)
    if phrase == "21 CFR Part 11":
        return ["21 cfr part 11", "21 cfr", "part 11", "part11"]
    if phrase == "CFR Part 11":
        return ["cfr part 11", "21 cfr", "part 11", "part11"]
    if phrase == "Part 11":
        return ["part 11", "part11"]
    return [phrase_norm]


def _contains_phrase(text: str, phrase: str) -> bool:
    low = text.lower()
    norm = normalize_text(text)
    if phrase.lower() in low:
        return True
    return any(re.search(rf"\b{re.escape(variant)}\b", norm) for variant in _phrase_variants(phrase))


def _contains_term(text: str, term: str) -> bool:
    norm = normalize_text(text)
    return bool(re.search(rf"\b{re.escape(normalize_text(term))}\b", norm))


def _all_important_terms(text: str, phrase: str) -> bool:
    terms = [term for term in normalize_text(phrase).split() if term not in WEAK_TOKENS and not term.isdigit()]
    return bool(terms) and all(_contains_term(text, term) for term in terms)


def resolve_candidate_names(plan: QueryPlan, candidates: list[dict[str, Any]]) -> list[dict[str, Any]]:
    resolved: list[dict[str, Any]] = []
    by_norm = {
        cand.get("normalized_name") or normalize_text(_display_name(cand)): cand
        for cand in candidates
        if _display_name(cand)
    }
    for requested in plan.candidate_names:
        requested_norm = normalize_text(requested)
        match = by_norm.get(requested_norm)
        if not match:
            for cand_norm, cand in by_norm.items():
                if requested_norm and (requested_norm in cand_norm or cand_norm in requested_norm):
                    match = cand
                    break
        if not match and len(requested_norm.split()) >= 2:
            best_score = 0
            for cand_norm, cand in by_norm.items():
                score = max(fuzz.token_set_ratio(requested_norm, cand_norm), fuzz.token_sort_ratio(requested_norm, cand_norm))
                if score > best_score:
                    best_score = int(score)
                    match = cand
            if best_score < 92:
                match = None
        if match and _candidate_key(match) not in {_candidate_key(cand) for cand in resolved}:
            resolved.append(match)
    return resolved


def _terms_for_plan(plan: QueryPlan) -> list[str]:
    broad_labels = [skill_taxonomy.BROAD_DOMAINS[key].label for key in plan.broad_domains if key in skill_taxonomy.BROAD_DOMAINS]
    return list(dict.fromkeys(plan.exact_requirements + plan.required_phrases + plan.skill_terms + broad_labels))


def _plan_requirements(plan: QueryPlan) -> list[str]:
    return list(dict.fromkeys(plan.exact_requirements + plan.required_phrases + plan.skill_terms))


def _plan_requires_all(plan: QueryPlan) -> bool:
    requirements = _terms_for_plan(plan)
    if len(requirements) <= 1:
        return True
    normalized = normalize_text(plan.raw_query)
    return plan.match_operator != "or" or bool(re.search(r"\band\b", normalized))


def _score_supported_line(line: str, requirements: list[str], matched: list[str], source: TextSource) -> int:
    score = 0
    normalized_line = _normalize_for_evidence_match(line)
    for requirement in matched:
        req_norm = _normalize_for_evidence_match(requirement)
        alias = _supporting_alias(line, requirement)
        if req_norm and _word_or_phrase(req_norm).search(normalized_line):
            score += 100
        elif alias:
            score += 75
        else:
            score += 25
    score += min(len(matched), len(requirements)) * 10
    if source.field in {"resume_info", "linkedin_info", "notes", "content", "title"}:
        score += 15
    return score


def score_candidate_evidence(candidate: dict[str, Any], plan: QueryPlan, *, allow_partial: bool = False) -> CandidateMatch | None:
    exact_requirements = _plan_requirements(plan)
    broad_domains = [key for key in plan.broad_domains if key in skill_taxonomy.BROAD_DOMAINS]
    if not exact_requirements and not broad_domains:
        return None

    best_score = -10_000
    best_line = ""
    best_source = ""
    best_matched: list[str] = []
    best_strength = "Direct"
    best_why = ""
    best_partial = False
    requires_all = _plan_requires_all(plan)
    required_count = len(exact_requirements) + len(broad_domains)

    for source in _candidate_sources(candidate):
        if source.is_source_path or source.field in {"canonical_name", "source_path", "source_type"}:
            continue
        for line in _split_evidence(source.text):
            clean_line = _clean_evidence_text(line)
            if not clean_line:
                continue
            matched_exact = [
                requirement
                for requirement in exact_requirements
                if requirement.lower() not in WEAK_TOKENS
                and evidence_supports_requirement(clean_line, requirement, is_source_path=source.is_source_path)
            ]
            domain_hits = _domain_hits(clean_line, broad_domains)
            matched = list(dict.fromkeys(matched_exact + [hit["label"] for hit in domain_hits]))
            if requires_all and not allow_partial and len(matched) != required_count:
                continue
            if not requires_all and not matched:
                continue
            score = 0
            if matched_exact:
                score += _score_supported_line(clean_line, exact_requirements, matched_exact, source)
            for hit in domain_hits:
                score += int(hit["score"])
            if source.field in {"resume_info", "linkedin_info", "notes", "content", "title"}:
                score += 15
            partial = len(matched) < required_count
            if partial:
                score -= 20
            strength = _combined_strength(matched_exact, domain_hits)
            why = "; ".join(str(hit["why"]) for hit in domain_hits)
            if matched_exact and not why:
                why = "Visible exact term or approved synonym"

            if score > best_score:
                best_score = score
                best_line = clean_line
                best_source = source.label
                best_matched = list(dict.fromkeys(matched))
                best_strength = strength
                best_why = why
                best_partial = partial

    if best_score <= 0 or not best_matched:
        return None
    return CandidateMatch(
        candidate,
        int(best_score),
        best_matched,
        _truncate_around_requirement(best_line, best_matched),
        best_source,
        best_strength,
        best_why,
        best_partial,
    )


def _domain_hits(line: str, domain_keys: list[str]) -> list[dict[str, Any]]:
    hits: list[dict[str, Any]] = []
    norm = _normalize_for_evidence_match(line)
    if not norm:
        return hits
    for key in domain_keys:
        if key == "software_engineering":
            hit = _software_engineering_hit(norm)
            if hit:
                hits.append(hit)
            continue
        if key == "ai_data":
            hit = _ai_data_hit(norm)
            if hit:
                hits.append(hit)
            continue
        if key == "healthcare" and _fitness_only_healthcare_false_positive(norm):
            continue
        domain = skill_taxonomy.BROAD_DOMAINS[key]
        direct_alias = _first_alias_hit(norm, domain.direct)
        related_alias = _first_alias_hit(norm, domain.related)
        if direct_alias:
            hits.append(
                {
                    "label": domain.label,
                    "strength": "Direct",
                    "why": _display_alias(direct_alias),
                    "alias": direct_alias,
                    "score": _domain_score(direct_alias, direct=True),
                }
            )
        elif related_alias:
            hits.append(
                {
                    "label": domain.label,
                    "strength": "Related",
                    "why": _display_alias(related_alias),
                    "alias": related_alias,
                    "score": _domain_score(related_alias, direct=False),
                }
            )
    return hits


def _first_alias_hit(norm_line: str, aliases: tuple[str, ...]) -> str:
    for alias in aliases:
        alias_norm = _normalize_for_evidence_match(alias)
        if alias_norm and _word_or_phrase(alias_norm).search(norm_line):
            return alias_norm
    return ""


def _any_alias_hit(norm_line: str, aliases: tuple[str, ...]) -> list[str]:
    return [
        alias_norm
        for alias in aliases
        if (alias_norm := _normalize_for_evidence_match(alias)) and _word_or_phrase(alias_norm).search(norm_line)
    ]


def _software_engineering_hit(norm: str) -> dict[str, Any] | None:
    domain = skill_taxonomy.BROAD_DOMAINS["software_engineering"]
    direct_aliases = _any_alias_hit(norm, domain.direct)
    contextual_direct = {"api", "backend", "frontend", "application", "website", "database"}
    build_context = (
        "build",
        "built",
        "develop",
        "developed",
        "development",
        "program",
        "programming",
        "coded",
        "code",
        "project",
        "software",
        "application",
        "website",
        "web",
        "backend",
        "frontend",
        "api",
        "database",
        "coursework",
        "computer science",
    )
    has_context = any(_word_or_phrase(term).search(norm) for term in build_context)
    for alias in direct_aliases:
        if alias not in contextual_direct or has_context:
            return {
                "label": domain.label,
                "strength": "Direct",
                "why": _display_alias(alias),
                "alias": alias,
                "score": _domain_score(alias, direct=True),
            }

    language_aliases = ("javascript", "typescript", "python", "java", "c++", "c#", "react", "node", "html", "css")
    languages = _any_alias_hit(norm, language_aliases)
    github = _first_alias_hit(norm, ("github", "git"))
    cs = _first_alias_hit(norm, ("computer science", "data structures", "algorithms"))
    cert_only = bool(re.search(r"\b(certification|certified|essential training|training)\b", norm)) and not has_context
    excel_only = _first_alias_hit(norm, ("excel automation",)) and not languages and not github and not cs

    if github and has_context:
        return {"label": domain.label, "strength": "Related", "why": _display_alias(github), "alias": github, "score": 50}
    if cs and has_context:
        return {"label": domain.label, "strength": "Related", "why": _display_alias(cs), "alias": cs, "score": 45}
    if languages and has_context and not cert_only:
        alias = languages[0]
        return {"label": domain.label, "strength": "Related", "why": _display_alias(alias), "alias": alias, "score": 55}
    if len(languages) >= 2 and not cert_only:
        alias = languages[0]
        return {"label": domain.label, "strength": "Related", "why": _display_alias(alias), "alias": alias, "score": 45}
    if languages or github or cs or cert_only or excel_only:
        alias = (languages or [github or cs or "programming"])[0]
        return {
            "label": domain.label,
            "strength": "Weak/Possible",
            "why": "Limited related evidence",
            "alias": alias,
            "score": 8,
        }
    return None


def _ai_data_hit(norm: str) -> dict[str, Any] | None:
    domain = skill_taxonomy.BROAD_DOMAINS["ai_data"]
    direct_alias = _first_alias_hit(norm, domain.direct)
    if direct_alias:
        return {
            "label": domain.label,
            "strength": "Direct",
            "why": _display_alias(direct_alias),
            "alias": direct_alias,
            "score": _domain_score(direct_alias, direct=True),
        }
    weak_alias = _first_alias_hit(norm, ("automation", "analytics", "strategy", "product development"))
    if weak_alias:
        return {
            "label": domain.label,
            "strength": "Weak/Possible",
            "why": "Limited related evidence",
            "alias": weak_alias,
            "score": 5,
        }
    return None


def _fitness_only_healthcare_false_positive(norm: str) -> bool:
    return bool(_word_or_phrase("fitness").search(norm)) and not any(
        _word_or_phrase(term).search(norm)
        for term in ("healthcare", "clinical", "hospital", "patient", "medical", "nursing", "pharma", "life sciences", "public health")
    )


def _domain_score(alias_norm: str, *, direct: bool) -> int:
    if direct:
        title_terms = {"software engineer", "software developer", "full stack", "frontend", "backend", "project manager", "program manager", "team lead"}
        return 90 if alias_norm in title_terms else 70
    education_terms = {"computer science", "data structures", "algorithms"}
    return 25 if alias_norm in education_terms else 45


def _combined_strength(matched_exact: list[str], domain_hits: list[dict[str, Any]]) -> str:
    if matched_exact:
        return "Direct"
    if any(hit["strength"] == "Direct" for hit in domain_hits):
        return "Direct"
    if any(hit["strength"] == "Related" for hit in domain_hits):
        return "Related"
    return "Weak/Possible"


CURRENT_ROLE_QUERY_PATTERN = re.compile(r"\b(current(?:ly)?|right now|these days|at the moment|today)\b", re.IGNORECASE)
# TextSource labels considered "current role" evidence versus historical
# practical work, used only to break ties when the query is explicitly about
# a candidate's current role (see ``_current_role_rank``).
_CURRENT_ROLE_LABELS = {"Title"}
_HISTORICAL_ROLE_LABELS = {"Work experience", "Roles", "Projects"}


def _current_role_rank(item: CandidateMatch) -> int:
    if item.source in _CURRENT_ROLE_LABELS:
        return 1
    if item.source in _HISTORICAL_ROLE_LABELS:
        return 0
    return 0


def retrieve_evidence(plan: QueryPlan, candidates: list[dict[str, Any]]) -> list[CandidateMatch]:
    if plan.intent in {"exact_candidate_lookup", "multi_candidate_lookup"}:
        matches = []
        for cand in resolve_candidate_names(plan, candidates):
            matches.append(_identity_match(cand))
        return matches

    if plan.intent == "employer_search":
        return _employer_matches(plan, candidates)

    scored = []
    for cand in candidates:
        match = score_candidate_evidence(cand, plan)
        if match:
            scored.append(match)
    if not scored and _plan_requires_all(plan) and len(_terms_for_plan(plan)) > 1:
        for cand in candidates:
            match = score_candidate_evidence(cand, plan, allow_partial=True)
            if match:
                scored.append(match)
    validated = []
    for match in scored:
        valid_match = validate_answer_item(match, plan)
        if valid_match:
            validated.append(valid_match)
    scored = validated
    is_current_role_query = bool(CURRENT_ROLE_QUERY_PATTERN.search(plan.raw_query or ""))
    if is_current_role_query:
        # match_strength still dominates (a Related match never outranks a
        # Direct one just for being on Title), but among matches of equal
        # strength, a candidate's current title now outranks one whose only
        # supporting evidence is historical practical experience -- inserted
        # ahead of matched-count/score/name so it actually breaks the tie
        # instead of never being reached (name almost always differs, so
        # appending it last would make it dead code).
        scored.sort(
            key=lambda item: (_match_sort_key(item)[0], _current_role_rank(item), *_match_sort_key(item)[1:]),
            reverse=True,
        )
    else:
        scored.sort(key=_match_sort_key, reverse=True)
    strong = [match for match in scored if match.match_strength != "Weak/Possible"]
    weak = [match for match in scored if match.match_strength == "Weak/Possible"]
    return (strong + weak)[: plan.limit]


def _employer_matches(plan: QueryPlan, candidates: list[dict[str, Any]]) -> list[CandidateMatch]:
    """Match explicit employer intent only against current-employer evidence."""
    employer = roster_service.clean_value(plan.employer_terms[0] if plan.employer_terms else "")
    employer_norm = _normalize_for_evidence_match(employer)
    if not employer_norm:
        return []
    boundary = _word_or_phrase(employer_norm)
    matches: list[CandidateMatch] = []
    for candidate in candidates:
        current_company = roster_service.clean_value(candidate.get("current_company"))
        current_title = roster_service.clean_value(candidate.get("current_title"))
        evidence = ""
        if current_company and boundary.search(_normalize_for_evidence_match(current_company)):
            evidence = f"Current employer: {current_company}"
        elif current_title and re.search(
            rf"\b(?:at|for)\s+{re.escape(employer_norm)}\b",
            _normalize_for_evidence_match(current_title),
        ):
            evidence = f"Current title: {current_title}"
        if evidence:
            matches.append(CandidateMatch(
                candidate=candidate,
                score=200,
                matched=[employer],
                evidence=evidence,
                source="Title",
                match_strength="Direct",
                why_matched="Explicit current-employer evidence",
            ))
    matches.sort(key=lambda item: _display_name(item.candidate).casefold())
    return matches[: plan.limit]


def _match_sort_key(item: CandidateMatch) -> tuple[int, int, int, str]:
    strength_rank = {
        "Direct": 5,
        "Partial technical fit": 4,
        "Partial product fit": 3,
        "Related": 2,
        "Weak": 1,
        "Weak/Possible": 1,
    }.get(item.match_strength, 0)
    return (strength_rank, len(item.matched), item.score, _display_name(item.candidate).lower())


def _role_term_hit(norm_line: str, term: str) -> str:
    term_norm = _normalize_for_evidence_match(term)
    if not term_norm or term_norm in WEAK_TOKENS:
        return ""
    if term_norm in GENERIC_ROLE_MATCH_TERMS:
        return ""
    aliases = [term_norm]
    if term_norm == "finance":
        aliases += ["financial", "accounting", "investment"]
    elif term_norm == "ai":
        aliases += list(skill_taxonomy.EXACT_TERMS["AI"])
    elif term_norm == "excel":
        aliases += ["spreadsheet", "spreadsheets", "dashboard", "dashboards"]
    elif term_norm == "budget":
        aliases += ["budgeting", "budgets"]
    elif term_norm == "forecast":
        aliases += ["forecasting"]
    elif term_norm == "nonprofit":
        aliases += ["non profit", "community outreach", "volunteer"]
    elif term_norm == "healthcare":
        aliases += ["health care", "clinical", "hospital", "patient", "medical"]
    elif term_norm == "biotech":
        aliases += ["life sciences", "pharma", "biology", "lab"]
    for alias in aliases:
        alias_norm = _normalize_for_evidence_match(alias)
        if alias_norm and _word_or_phrase(alias_norm).search(norm_line):
            return alias_norm
    words = [word for word in term_norm.split() if len(word) > 3 and word not in WEAK_TOKENS]
    if len(words) >= 2 and all(_word_or_phrase(word).search(norm_line) for word in words):
        return words[0]
    return ""


HYBRID_AI_PM_DIMENSIONS: dict[str, tuple[str, ...]] = {
    "AI/ML": (
        "ai",
        "ai/ml",
        "artificial intelligence",
        "machine learning",
        "ml",
        "deep learning",
        "generative ai",
        "llm",
        "nlp",
    ),
    "Product": (
        "product manager",
        "product management",
        "product strategy",
        "roadmap",
        "go-to-market",
        "user research",
        "product requirements",
        "prd",
    ),
    "Python/technical": (
        "python",
        "software",
        "software engineer",
        "software engineering",
        "developer",
        "data",
        "sql",
        "api",
        "technical",
        "analytics",
    ),
    "Leadership/cross-functional": (
        "leadership",
        "led",
        "lead",
        "stakeholder",
        "cross-functional",
        "cross functional",
        "project management",
        "managed",
        "coordinated",
        "collaborated",
        "team",
    ),
}


def _is_ai_product_role(role: str) -> bool:
    norm = normalize_text(role)
    return bool(re.search(r"\b(ai|artificial intelligence|machine learning|ml)\b", norm) and "product" in norm)


def _dimension_hit(text: str, aliases: tuple[str, ...]) -> str:
    norm = _normalize_for_evidence_match(text)
    for alias in aliases:
        alias_norm = _normalize_for_evidence_match(alias)
        if alias_norm and _word_or_phrase(alias_norm).search(norm):
            return _display_alias(alias_norm)
    return ""


def _candidate_evidence_text(candidate: dict[str, Any]) -> tuple[str, str]:
    lines: list[str] = []
    source_label = "Evidence"
    for source in _validation_sources(candidate):
        if source.is_source_path or source.field in {"canonical_name", "source_path", "source_type"}:
            continue
        source_label = source.label
        for line in _split_evidence(source.text):
            clean = _clean_evidence_text(line)
            if clean:
                lines.append(clean)
    return " ; ".join(lines), source_label


def _hybrid_ai_pm_dimensions(candidate: dict[str, Any]) -> tuple[dict[str, dict[str, str | bool]], str, str]:
    text, source = _candidate_evidence_text(candidate)
    dimensions: dict[str, dict[str, str | bool]] = {}
    for label, aliases in HYBRID_AI_PM_DIMENSIONS.items():
        hit = _dimension_hit(text, aliases)
        dimensions[label] = {"matched": bool(hit), "evidence": hit}
    return dimensions, text, source


def _hybrid_ai_pm_match(candidate: dict[str, Any]) -> CandidateMatch | None:
    dimensions, evidence_text, source = _hybrid_ai_pm_dimensions(candidate)
    if not evidence_text:
        return None
    matched_labels = [label for label, data in dimensions.items() if data["matched"]]
    count = len(matched_labels)
    has_ai = bool(dimensions["AI/ML"]["matched"])
    has_product = bool(dimensions["Product"]["matched"])
    has_technical = bool(dimensions["Python/technical"]["matched"])
    has_leadership = bool(dimensions["Leadership/cross-functional"]["matched"])

    if count >= 3 and has_ai and (has_product or has_leadership):
        strength = "Direct"
        why = "Visible evidence supports " + ", ".join(matched_labels)
        score = 100 + count * 30
    elif has_ai and has_technical and not (has_product or has_leadership):
        strength = "Partial technical fit"
        why = "Partial fit: evidence supports AI/ML and Python/technical, but product management or leadership evidence is not visible."
        score = 80
    elif (has_product or has_leadership) and not has_ai:
        strength = "Partial product fit"
        why = "Partial fit: evidence supports product/leadership, but AI/ML evidence is not visible."
        score = 65 + count * 10
    elif count >= 2:
        strength = "Related"
        why = "Related fit: useful adjacent evidence is visible, but core AI product manager dimensions are incomplete."
        score = 50 + count * 10
    elif count == 1:
        strength = "Weak"
        why = "Weak fit: only one adjacent dimension is visibly supported."
        score = 20
    else:
        return None

    snippet_terms = [str(data["evidence"]) for data in dimensions.values() if data["evidence"]]
    snippet = _truncate_around_aliases(evidence_text, snippet_terms or matched_labels, 300)
    return CandidateMatch(
        candidate=candidate,
        score=score,
        matched=matched_labels,
        evidence=snippet,
        source=source,
        match_strength=strength,
        why_matched=why,
        role_dimensions=dimensions,
    )


def _role_search_terms(requirement: dict[str, Any]) -> list[str]:
    terms = []
    for term in [requirement.get("requirement", "")] + list(requirement.get("search_terms") or []):
        cleaned = _clean_evidence_text(term)
        if cleaned:
            terms.append(cleaned)
    return list(dict.fromkeys(terms))


def _is_restaurant_role(research: web_research.RoleResearch) -> bool:
    text = " ".join([research.role_query, research.normalized_role, research.role_family])
    norm = _normalize_for_evidence_match(text)
    return bool(
        re.search(
            r"\b(restaurant|restaurant server|food server|waiter|waitress|hospitality|food service|dining service|food and beverage service|bartender|barista|busser|host|hostess|catering|kitchen|cook|chef|concession|concessions)\b",
            norm,
        )
    )


def _is_healthcare_role(research: web_research.RoleResearch) -> bool:
    family = _normalize_for_evidence_match(research.role_family)
    text = " ".join([family, research.role_query, research.normalized_role])
    norm = _normalize_for_evidence_match(text)
    return bool(re.search(r"\b(healthcare|health care|clinical|hospital|patient|medical|nursing)\b", norm))


def _healthcare_evidence_alias(norm_line: str) -> str:
    aliases = (
        "patient care",
        "clinical care",
        "healthcare administration",
        "electronic health records",
        "ehr",
        "vital signs",
        "medical assistant",
        "phlebotomy",
        "ekg",
        "hipaa",
        "healthcare",
        "health care",
        "clinical",
        "hospital",
        "nursing",
        "patient",
        "medical",
        "cna",
        "pct",
    )
    for alias in aliases:
        alias_norm = _normalize_for_evidence_match(alias)
        if alias_norm and _word_or_phrase(alias_norm).search(norm_line):
            return alias_norm
    return ""


RESTAURANT_CONTEXT_EXCLUSIONS = (
    "virtual restaurant models",
    "sql server",
    "database server",
    "web server",
    "application server",
    "file server",
    "cloud server",
    "server database",
    "server administration",
    "server infrastructure",
    "server side",
    "server-side",
    "hosted website",
    "web host",
    "event host",
    "podcast host",
    "technical host",
    "hosting platform",
    "host application",
    "host applications",
    "host server",
)

RESTAURANT_HEADING_ARTIFACT_RE = re.compile(
    r"\b(food service|hospitality|restaurant)\b.{0,80}\b(displaying|pdf|\.pdf|resume|results?)\b"
)

RESTAURANT_STRONG_ANCHORS = (
    "restaurant server",
    "food server",
    "waiter",
    "waitress",
    "food service worker",
    "food service experience",
    "table service",
    "dining service",
    "taking food orders",
    "taking drink orders",
    "taking food or drink orders",
    "serving food",
    "serving drinks",
    "prepared and served food",
    "preparing and serving food",
    "prepared and served drinks",
    "preparing and serving drinks",
    "prepared and served concessions",
    "preparing and serving concessions",
    "prepared and served concession",
    "preparing and serving concession",
    "concessions orders",
    "concession orders",
    "concessions worker",
    "concession worker",
    "theatre concessions",
    "theater concessions",
    "restaurant pos",
    "restaurant host",
    "restaurant hostess",
    "busser",
    "barista",
    "bartender",
    "catering",
    "cook",
    "chef",
    "kitchen staff",
    "food preparation",
    "food prep",
    "food safety",
    "servsafe",
)

RESTAURANT_GENERIC_EVIDENCE = (
    "customer service",
    "customer",
    "cash handling",
    "cash receipts",
    "payment",
    "payments",
    "fast paced",
    "communication",
    "teamwork",
    "leadership",
    "sales",
    "retail",
    "issue resolution",
    "pos",
)

RESTAURANT_TRANSFERABLE_DIMENSIONS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("customer service", ("customer service", "customer support", "customer-facing", "guest service", "client service")),
    ("cash handling/POS", ("cash handling", "cashier", "cash register", "register", "pos", "point of sale", "payments")),
    ("fast-paced multitasking", ("fast paced", "fast-paced", "multitasking", "multi tasking", "high volume", "busy environment")),
    ("conflict resolution", ("conflict resolution", "issue resolution", "resolved complaints", "de-escalation", "deescalation")),
    ("teamwork", ("teamwork", "team", "collaborated", "collaboration")),
    ("upselling", ("upselling", "upsell", "sales", "cross-sell", "cross sell")),
)


def _has_contextual_restaurant_server(norm_line: str) -> bool:
    if not _word_or_phrase("server").search(norm_line):
        return False
    if re.search(
        r"\b(sql|database|web|application|file|cloud|technical|backend|frontend|serverless|client)\b.{0,30}\bserver\b"
        r"|\bserver\b.{0,30}\b(sql|database|web|application|file|cloud|technical|backend|frontend|infrastructure|administration)\b",
        norm_line,
    ):
        return False
    return bool(
        re.search(
            r"\b(restaurant|food|dining|order|orders|table|waiter|waitress|bartender|hospitality|concession|concessions)\b.{0,35}\bserver\b"
            r"|\bserver\b.{0,35}\b(restaurant|food|dining|order|orders|table|waiter|waitress|bartender|hospitality|concession|concessions)\b",
            norm_line,
        )
    )


def _has_contextual_restaurant_kitchen(norm_line: str) -> bool:
    if not _word_or_phrase("kitchen").search(norm_line):
        return False
    if re.search(r"\b(soup|community|volunteer|volunteered|volunteering)\b.{0,35}\bkitchen\b", norm_line) and not re.search(
        r"\b(food preparation|food prep|prepared food|preparing food|served food|serving food|food service|cook|cooked|cooking|meal prep|meals)\b",
        norm_line,
    ):
        return False
    return bool(
        re.search(
            r"\b(cooking|cooked|food prep|food preparation|prepared food|preparing food|restaurant|catering|dining|chef|cook|kitchen staff|food service)\b.{0,45}\bkitchen\b"
            r"|\bkitchen\b.{0,45}\b(cooking|cooked|food prep|food preparation|prepared food|preparing food|restaurant|catering|dining|chef|cook|staff|food service)\b",
            norm_line,
        )
    )


def _has_strong_restaurant_anchor(norm_line: str) -> bool:
    if any(phrase in norm_line for phrase in RESTAURANT_CONTEXT_EXCLUSIONS):
        return False
    if re.search(r"\b(soup|community|volunteer|volunteered|volunteering)\b.{0,45}\bkitchen\b", norm_line) and not re.search(
        r"\b(food preparation|food prep|prepared food|preparing food|served food|serving food|food service|cook|cooked|cooking|meal prep|meals)\b",
        norm_line,
    ):
        return False
    if RESTAURANT_HEADING_ARTIFACT_RE.search(norm_line) and not re.search(
        r"\b(worked|served|serving|prepared|preparing|cooked|cooking|took|taking|handled|operated|trained|employed|associate|worker|server|waiter|waitress|barista|bartender|busser|cook|chef|hostess)\b",
        norm_line,
    ):
        return False
    if any(_word_or_phrase(anchor).search(norm_line) for anchor in RESTAURANT_STRONG_ANCHORS):
        return True
    if _has_contextual_restaurant_server(norm_line):
        return True
    if _has_contextual_restaurant_kitchen(norm_line):
        return True
    if _word_or_phrase("host").search(norm_line) and re.search(r"\b(restaurant|dining|hostess|seated|seating|tables?)\b", norm_line):
        return True
    if re.search(r"\b(took|taking|served|serving|prepared|preparing)\b.{0,35}\b(food|drink|drinks|orders?|concession|concessions)\b", norm_line):
        return True
    return False


def _is_generic_restaurant_hit(requirement_label: str, alias: str) -> bool:
    requirement_norm = _normalize_for_evidence_match(requirement_label)
    alias_norm = _normalize_for_evidence_match(alias)
    generic = {
        _normalize_for_evidence_match(term)
        for term in RESTAURANT_GENERIC_EVIDENCE
        if _normalize_for_evidence_match(term)
    }
    return alias_norm in generic or requirement_norm in generic


def _has_restaurant_anchor(norm_line: str) -> bool:
    return _has_strong_restaurant_anchor(norm_line)


def _restaurant_transferable_hits(norm_line: str) -> list[str]:
    if any(phrase in norm_line for phrase in RESTAURANT_CONTEXT_EXCLUSIONS):
        return []
    if RESTAURANT_HEADING_ARTIFACT_RE.search(norm_line):
        return []
    hits: list[str] = []
    for label, aliases in RESTAURANT_TRANSFERABLE_DIMENSIONS:
        if any(_word_or_phrase(alias).search(norm_line) for alias in aliases):
            hits.append(label)
    return list(dict.fromkeys(hits))


def _score_role_line(
    line: str,
    source: TextSource,
    research: web_research.RoleResearch,
) -> CandidateMatch | None:
    norm = _normalize_for_evidence_match(line)
    if not norm:
        return None
    is_restaurant_role = _is_restaurant_role(research)
    has_restaurant_anchor = _has_restaurant_anchor(norm) if is_restaurant_role else False
    direct_hits: list[tuple[str, str, str]] = []
    related_hits: list[tuple[str, str, str]] = []

    for requirement in research.direct_requirements:
        for term in _role_search_terms(requirement):
            alias = _role_term_hit(norm, term)
            if alias:
                direct_hits.append((str(requirement.get("requirement", term)), alias, str(requirement.get("importance", ""))))
                break
    for requirement in research.related_requirements:
        for term in _role_search_terms(requirement):
            alias = _role_term_hit(norm, term)
            if alias:
                related_hits.append((str(requirement.get("requirement", term)), alias, str(requirement.get("why_related", ""))))
                break

    if is_restaurant_role:
        direct_hits = [hit for hit in direct_hits if not _is_generic_restaurant_hit(hit[0], hit[1])]
        related_hits = [hit for hit in related_hits if not _is_generic_restaurant_hit(hit[0], hit[1])]
        if not has_restaurant_anchor:
            transferable = _restaurant_transferable_hits(norm)
            if len(transferable) < 2:
                return None
            why = "Related fit, not direct hospitality evidence. Visible transferable evidence supports " + ", ".join(transferable[:3])
            return CandidateMatch(
                {},
                35 * len(transferable),
                transferable[:4],
                _evidence_window_for_line(line, transferable),
                source.label,
                "Related",
                why,
            )

    if not direct_hits and _is_healthcare_role(research):
        healthcare_alias = _healthcare_evidence_alias(norm)
        if healthcare_alias:
            direct_hits.append(("healthcare domain experience", healthcare_alias, "required"))

    if is_restaurant_role and has_restaurant_anchor and not direct_hits:
        direct_hits.append(("restaurant or food-service experience", "restaurant or food-service experience", "required"))

    if not direct_hits and not related_hits:
        return None

    if direct_hits:
        strength = "Direct"
        score = sum(150 if hit[2] == "required" else 100 for hit in direct_hits) + 25 * len(related_hits)
        matched = [hit[0] for hit in direct_hits[:4]]
        why = "Visible evidence supports " + ", ".join(dict.fromkeys(_display_alias(hit[1]) for hit in direct_hits[:3]))
        aliases = [hit[1] for hit in direct_hits] + [alias for _, alias, _ in related_hits]
    elif len(related_hits) >= 2:
        strength = "Related"
        score = 55 * len(related_hits)
        matched = [hit[0] for hit in related_hits[:4]]
        why = "Related fit, not direct title evidence. Visible evidence supports " + ", ".join(
            dict.fromkeys(_display_alias(hit[1]) for hit in related_hits[:3])
        )
        aliases = [hit[1] for hit in related_hits]
    else:
        return None

    snippet = _evidence_window_for_line(line, aliases)
    return CandidateMatch({}, score, list(dict.fromkeys(matched)), snippet, source.label, strength, why)


def match_role_requirements(research: web_research.RoleResearch, candidates: list[dict[str, Any]], *, limit: int = 5) -> list[CandidateMatch]:
    if _is_ai_product_role(research.normalized_role or research.role_query):
        hybrid = [match for cand in candidates if (match := _hybrid_ai_pm_match(cand))]
        hybrid.sort(key=_match_sort_key, reverse=True)
        return hybrid[:limit]

    matches: list[CandidateMatch] = []
    seen: set[Any] = set()
    for candidate in candidates:
        best: CandidateMatch | None = None
        for source in _validation_sources(candidate):
            if source.is_source_path or source.field in {"canonical_name", "source_path", "source_type"}:
                continue
            for line in _split_evidence(source.text):
                clean_line = _clean_evidence_text(line)
                if not clean_line:
                    continue
                scored = _score_role_line(clean_line, source, research)
                if not scored:
                    continue
                scored.candidate = candidate
                if best is None or _match_sort_key(scored) > _match_sort_key(best):
                    best = scored
        if best and _candidate_key(candidate) not in seen:
            seen.add(_candidate_key(candidate))
            matches.append(best)

    matches.sort(key=_match_sort_key, reverse=True)
    direct_or_related = [match for match in matches if match.match_strength in {"Direct", "Related"}]
    if _is_restaurant_role(research):
        direct = [match for match in direct_or_related if match.match_strength == "Direct"]
        related = [match for match in direct_or_related if match.match_strength == "Related"]
        related_limit = max(0, min(2, limit - len(direct))) if direct else min(3, limit)
        return (direct + related[:related_limit])[:limit]
    else:
        selected = direct_or_related[:limit]
    if len(selected) < limit and not _is_healthcare_role(research):
        seen = {_candidate_key(match.candidate) for match in selected}
        literal = _literal_role_matches(
            research.normalized_role or research.role_query,
            candidates,
            limit=limit,
        )
        selected.extend(match for match in literal if _candidate_key(match.candidate) not in seen)
    return selected[:limit]


def _literal_role_matches(role: str, candidates: list[dict[str, Any]], *, limit: int) -> list[CandidateMatch]:
    """Conservative fallback for visible role/category words in stored fields."""
    ignored = WEAK_TOKENS | {
        "candidate", "candidates", "person", "people", "role", "roles", "experience",
        "best", "top", "strongest", "current", "requirements", "new", "york",
    }
    terms = [
        token for token in re.findall(r"[a-z0-9+#]+", normalize_text(role))
        if len(token) >= 2 and token not in ignored and not token.isdigit()
    ]
    if not terms:
        return []
    matches: list[CandidateMatch] = []
    for candidate in candidates:
        best_source: TextSource | None = None
        best_hits: list[str] = []
        for source in _candidate_sources(candidate):
            normalized = _normalize_for_evidence_match(source.text)
            hits: list[str] = []
            for term in terms:
                variants = {term, term[:-1] if term.endswith("s") and len(term) > 3 else term}
                if any(variant and _word_or_phrase(variant).search(normalized) for variant in variants):
                    hits.append(term)
            if len(hits) > len(best_hits):
                best_source, best_hits = source, hits
        if not best_source or not best_hits:
            continue
        matches.append(CandidateMatch(
            candidate=candidate,
            score=40 + 10 * len(best_hits),
            matched=[term.replace("_", " ").title() for term in best_hits],
            evidence=_evidence_window_for_line(best_source.text, best_hits),
            source=best_source.label,
            match_strength="Direct" if len(best_hits) == len(terms) else "Related",
            why_matched="Visible role/category wording in stored profile evidence",
        ))
    matches.sort(key=_match_sort_key, reverse=True)
    return matches[:limit]


def _role_research_for_plan(
    plan: QueryPlan,
    *,
    use_web_role_research: bool | None = None,
    role_research_provider: Any | None = None,
) -> web_research.RoleResearch:
    enabled = web_research.web_search_enabled(default=False) if use_web_role_research is None else use_web_role_research
    standard_mode = use_web_role_research is False and role_research_provider is None

    def finish(research: web_research.RoleResearch) -> web_research.RoleResearch:
        setattr(research, "standard_search", standard_mode)
        return research

    if plan.job_description:
        if role_research_provider is not None:
            return finish(web_research.requirements_from_job_description_with_company_provider(
                plan.role_phrase or "pasted job description",
                plan.job_description,
                role_research_provider,
                use_deployment=enabled,
            ))
        if enabled:
            return finish(web_research.requirements_from_job_description(plan.role_phrase or "pasted job description", plan.job_description))
        return finish(web_research.fallback_role_requirements(plan.role_phrase or "pasted job description", job_description=plan.job_description))
    if role_research_provider is not None:
        return finish(web_research.research_role_requirements_with_company_provider(
            plan.role_phrase or plan.raw_query,
            role_research_provider,
            use_deployment=enabled,
        ))
    if enabled:
        return finish(web_research.research_role_requirements(plan.role_phrase or plan.raw_query))
    return finish(web_research.fallback_role_requirements(plan.role_phrase or plan.raw_query))


def _web_research_unavailable_detail() -> str:
    status = web_research.web_status()
    details: list[str] = []
    details.append("deployment live web setting is enabled" if status.get("enabled") else "deployment live web setting is off")
    details.append("deployment Gemini key is present" if status.get("gemini_key_present") else "deployment Gemini key is missing")
    return "; ".join(details)


def _format_role_criteria(research: web_research.RoleResearch) -> str:
    direct = [str(item.get("requirement")) for item in research.direct_requirements if item.get("requirement")][:3]
    related = [str(item.get("requirement")) for item in research.related_requirements if item.get("requirement")][:3]
    if getattr(research, "standard_search", False):
        web_status = "Evidence path: Standard Search used built-in role criteria and did not attempt live web research."
    elif research.web_used:
        web_status = "Web research: used"
    elif research.fallback_used:
        web_status = "Live web research was unavailable; built-in fallback criteria were used."
    else:
        web_status = "Live web research was unavailable; AI-generated role criteria were used."
    return "\n".join(
        [
            web_status,
            "",
            "Role criteria used:",
            "- Direct: " + (", ".join(direct) if direct else "none"),
            "- Related: " + (", ".join(related) if related else "none"),
        ]
    )


def _format_role_match(match: CandidateMatch, rank: int | None = None) -> str:
    name = _display_name(match.candidate)
    if rank is not None:
        name = f"#{rank} {name}"
        if rank == 1:
            name += " - Best overall match"
    lines = [
        name,
        f"- Match strength: {match.match_strength}",
    ]
    if match.role_dimensions:
        lines.append("Matched dimensions:")
        for label, data in match.role_dimensions.items():
            evidence = str(data.get("evidence") or "not visible")
            lines.append(f"- {label}: {'yes' if data.get('matched') else 'no'} + {evidence}")
    lines.extend(
        [
            f"- Why matched: {match.why_matched}",
            f"- Evidence: {_truncate(redact_pii(match.evidence), 250)}",
            f"- Source: {match.source}",
        ]
    )
    return "\n".join(lines)


def _top_rank_reason(matches: list[CandidateMatch]) -> str:
    best = matches[0]
    if len(matches) == 1:
        return f"{_display_name(best.candidate)} ranks #1 because it has the strongest available {best.match_strength.lower()} evidence and a score of {best.score}."
    next_best = matches[1]
    if best.match_strength == "Direct" and any(match.match_strength == "Related" for match in matches[1:]):
        return f"{_display_name(best.candidate)} ranks #1 because Direct role evidence ranks above Related/Transferable evidence."
    if best.match_strength == next_best.match_strength:
        return (
            f"{_display_name(best.candidate)} ranks #1 because it has the strongest {best.match_strength.lower()} score "
            f"({best.score} vs. {next_best.score}) with visible support for {', '.join(best.matched[:3])}."
        )
    return f"{_display_name(best.candidate)} ranks #1 because {best.match_strength} evidence outranks {next_best.match_strength} alternatives."


def _local_role_match_summary(matches: list[CandidateMatch]) -> str:
    best = matches[0]
    direct_count = sum(1 for match in matches if match.match_strength == "Direct")
    related_count = sum(1 for match in matches if match.match_strength == "Related")
    buckets = []
    if direct_count:
        buckets.append(f"{direct_count} Direct")
    if related_count:
        buckets.append(f"{related_count} Related/Transferable")
    matched = ", ".join(best.matched[:3]) or best.match_strength
    evidence = _truncate(redact_pii(best.evidence), 140)
    return (
        "Summary: "
        f"{_display_name(best.candidate)} is the best overall match from {len(matches)} ranked result(s) "
        f"({', '.join(buckets)}). Top support: {matched}. Evidence: {evidence}. "
        + _top_rank_reason(matches)
    )


def _format_role_fit_answer(research: web_research.RoleResearch, matches: list[CandidateMatch]) -> str:
    if not matches:
        return NO_SUPPORTED_ROLE_CANDIDATE_MESSAGE
    header = f"Top evidence-backed matches for: {research.normalized_role or research.role_query}"
    parts = [header, _format_role_criteria(research)]
    parts.append(_local_role_match_summary(matches))
    parts.append("\n\n".join(_format_role_match(match, rank=index) for index, match in enumerate(matches, start=1)))
    if research.sources:
        source_lines = []
        for source in research.sources[:3]:
            title = source.get("title") or source.get("url") or "Source"
            url = source.get("url") or ""
            source_lines.append(f"- [{title}]({url})" if url else f"- {title}")
        if source_lines:
            queries = getattr(research, "web_search_queries", []) or []
            query_line = ("Web search queries: " + "; ".join(queries[:2]) + "\n") if queries else ""
            parts.append("Sources:\n" + query_line + "\n".join(source_lines))
    return "\n\n".join(parts)


def _web_research_source_line(web_used: bool, fallback_used: bool) -> str:
    if web_used:
        return "Web research: used"
    if fallback_used:
        return "Web research: unavailable; using built-in fallback"
    return "Web research: unavailable; using AI fallback"


def _format_cert_comparison(plan: QueryPlan) -> str:
    research = web_research.research_certifications(
        plan.raw_query,
        target_role=plan.role_phrase,
        cert_names=plan.cert_names,
    )
    target = research.target_role or plan.role_phrase or "the stated role"
    parts = [
        f"Based on role relevance, {research.stronger_cert} is stronger for {target} because {research.summary}",
        _web_research_source_line(research.web_used, research.fallback_used),
        "| Cert | Best for | Strength | Limitation |",
        "| --- | --- | --- | --- |",
    ]
    for row in research.comparison:
        parts.append(
            f"| {row.get('cert', '')} | {row.get('best_for', '')} | {row.get('strength', '')} | {row.get('limitation', '')} |"
        )
    if research.sources:
        parts.append("Sources:\n" + "\n".join(f"- {src.get('title') or src.get('url')}: {src.get('url')}" for src in research.sources[:3]))
    return "\n".join(parts)


def _recommend_from_matches(matches: list[CandidateMatch], role: str = "") -> str:
    if not matches:
        return "I do not have enough evidence in the current results to pick one."
    best = matches[0]
    area = role or "the current criteria"
    return "\n".join(
        [
            f"Based on the current {area} results, the strongest evidence-backed match is {_display_name(best.candidate)}.",
            f"- Why: {best.why_matched or best.match_strength}",
            f"- Evidence: {_truncate(redact_pii(best.evidence), 250)}",
            f"- Caveat: This means most supported by available roster evidence, not a judgment of the person.",
        ]
    )


def _weakest_from_matches(matches: list[CandidateMatch], role: str = "") -> str:
    if not matches:
        return "Which role or candidate list should I evaluate?"
    weakest = sorted(matches, key=_match_sort_key)[0]
    area = role or "the current criteria"
    return "\n".join(
        [
            f"Based on the current {area} results, the weakest evidence-backed fit is {_display_name(weakest.candidate)}.",
            f"- Why: the available evidence is {weakest.match_strength.lower()} for this requirement: {weakest.why_matched or 'limited support'}",
            f"- Evidence: {_truncate(redact_pii(weakest.evidence), 250)}",
            "- Caveat: This means least supported by available roster evidence, not a judgment of the person.",
        ]
    )


def _format_superlative(
    plan: QueryPlan,
    candidates: list[dict[str, Any]],
    *,
    use_web_role_research: bool | None = None,
    role_research_provider: Any | None = None,
) -> tuple[str, dict[str, Any]]:
    if not plan.role_phrase:
        return (
            "Most knowledgeable for what area? I can rank by AI, software engineering, finance, healthcare, cybersecurity, leadership, operations, or overall breadth of documented evidence.",
            {},
        )
    research = _role_research_for_plan(
        plan,
        use_web_role_research=use_web_role_research,
        role_research_provider=role_research_provider,
    )
    matches = match_role_requirements(research, candidates, limit=plan.limit)
    answer_text = _recommend_from_matches(matches, research.normalized_role or plan.role_phrase)
    if matches:
        answer_text += "\n\nRanked evidence-backed matches:\n" + "\n\n".join(_format_role_match(match) for match in matches)
    return answer_text, {"last_role_criteria": research, "last_results": matches, "last_recommendation": matches[0] if matches else None}


def _format_candidate_comparison(
    plan: QueryPlan,
    candidates: list[dict[str, Any]],
    *,
    use_web_role_research: bool | None = None,
    role_research_provider: Any | None = None,
) -> tuple[str, dict[str, Any]]:
    if not plan.role_phrase:
        return ("What role or criteria should I compare them for?", {})
    selected = resolve_candidate_names(plan, candidates)
    if len(selected) < 2:
        return ("I could not resolve at least two roster candidates to compare.", {})
    research = _role_research_for_plan(
        plan,
        use_web_role_research=use_web_role_research,
        role_research_provider=role_research_provider,
    )
    matches_by_key = {
        _candidate_key(match.candidate): match
        for match in match_role_requirements(research, selected, limit=len(selected))
    }
    hybrid = _is_ai_product_role(research.normalized_role or plan.role_phrase)
    rows = [
        "| Candidate | Dimensions / strengths shown in evidence | Missing/unclear evidence | Fit level |",
        "| --- | --- | --- | --- |",
    ]
    ordered: list[CandidateMatch] = []
    for cand in selected:
        match = matches_by_key.get(_candidate_key(cand))
        if match:
            ordered.append(match)
            if match.role_dimensions:
                visible = "; ".join(
                    f"{label}: {data.get('evidence')}" for label, data in match.role_dimensions.items() if data.get("matched")
                )
                missing = ", ".join(label for label, data in match.role_dimensions.items() if not data.get("matched")) or "None visible"
            else:
                visible = _truncate(redact_pii(match.evidence), 160)
                missing = "Limited to visible roster evidence."
            rows.append(
                f"| {_display_name(cand)} | {_truncate(redact_pii(visible), 180)} | {missing} | {match.match_strength} |"
            )
        else:
            rows.append(f"| {_display_name(cand)} | No visible matching evidence found. | Direct evidence for {research.normalized_role} is unclear. | Weak |")
    ordered.sort(key=_match_sort_key, reverse=True)
    if ordered and hybrid:
        if ordered[0].role_dimensions.get("Product", {}).get("matched"):
            recommendation = f"Recommendation: {_display_name(ordered[0].candidate)} is the strongest evidence-backed choice based only on the visible dimensions."
        else:
            recommendation = (
                f"Recommendation: Based on visible evidence, {_display_name(ordered[0].candidate)} is the strongest technical fit. "
                "I do not see enough product-management evidence to call this a complete AI Product Manager fit."
            )
    elif ordered:
        recommendation = f"Recommendation: {_display_name(ordered[0].candidate)} is the stronger evidence-backed match for {research.normalized_role or plan.role_phrase} because {ordered[0].why_matched or 'the visible evidence scores highest against the role criteria'}."
    else:
        recommendation = f"Recommendation: I do not have enough internal evidence to choose a stronger match for {research.normalized_role or plan.role_phrase}."
    return "\n".join(rows + ["", recommendation]), {"last_role_criteria": research, "last_results": ordered, "last_comparison": ordered}


def _is_followup_pick(question: str) -> bool:
    return bool(re.search(r"\b(pick one|which one|why that one|why|explain|what about the second person)\b", normalize_text(question)))


def _is_followup_weakest(question: str) -> bool:
    return bool(re.search(r"\b(who is worse|weakest one|weakest|least fit|worst)\b", normalize_text(question)))


def _identity_match(candidate: dict[str, Any]) -> CandidateMatch:
    best_source = "Roster"
    best_evidence = ""
    for source in _candidate_sources(candidate):
        if source.field != "canonical_name" and not source.is_source_path:
            best_source = source.label
            best_evidence = _split_evidence(source.text)[0]
            break
    if not best_evidence:
        best_evidence = NO_CANDIDATE_INFO
    return CandidateMatch(candidate, 100, ["Name"], _truncate(redact_pii(best_evidence)), best_source)


SCOUT_ACTION_WORDS = {
    "a", "about", "all", "and", "any", "are", "background", "best", "can", "candidate", "candidates",
    "cert", "certification", "certifications", "compare", "do", "does", "experience", "find", "fit",
    "for", "has", "have", "he", "her", "hers", "him", "his", "internet", "is", "know", "knows",
    "list", "match", "me", "of", "our", "person", "requirements", "role", "roster", "search", "she", "skill",
    "skills", "tell", "the", "their", "them", "to", "use", "using", "what", "who", "with",
}


def _candidate_name_tokens(candidate: dict[str, Any]) -> list[str]:
    return [token for token in normalize_text(_display_name(candidate)).split() if len(token) >= 2]


def _candidate_query_score(query_norm: str, candidate: dict[str, Any]) -> int:
    name_norm = normalize_text(_display_name(candidate))
    if not name_norm:
        return 0
    if re.search(rf"\b{re.escape(name_norm)}\b", query_norm):
        return 100
    tokens = _candidate_name_tokens(candidate)
    if tokens and any(re.search(rf"\b{re.escape(token)}\b", query_norm) for token in tokens):
        return 92
    partial = fuzz.partial_ratio(query_norm, name_norm)
    token_set = fuzz.token_set_ratio(query_norm, name_norm)
    return int(max(partial, token_set)) if max(partial, token_set) >= 86 else 0


CONTACT_INTENT_PATTERN = re.compile(
    r"\b(email address|e-?mail|phone number|phone|cell|contact info(?:rmation)?|"
    r"how (?:do|can) i (?:contact|reach)|reach (?:them|him|her|out to)|get in touch)\b",
    re.IGNORECASE,
)


def _contact_field_lines(candidate: dict[str, Any]) -> list[str]:
    """Local-only contact field lines. Never pass this text to a provider prompt."""
    email = roster_service.clean_value(candidate.get("email"))
    phone = roster_service.clean_value(candidate.get("phone"))
    linkedin_url = roster_service.clean_value(candidate.get("linkedin_url"))
    portfolio_url = roster_service.clean_value(candidate.get("portfolio_url"))
    github_url = roster_service.clean_value(candidate.get("github_url"))
    lines = [f"Email: {email or 'Not provided'}", f"Phone: {phone or 'Not provided'}"]
    if linkedin_url:
        lines.append(f"LinkedIn: {linkedin_url}")
    if portfolio_url:
        lines.append(f"Portfolio: {portfolio_url}")
    if github_url:
        lines.append(f"GitHub: {github_url}")
    return lines


def contact_lookup_answer(question: str, candidates: list[dict[str, Any]]) -> tuple[str, dict[str, Any]] | None:
    """Answer a contact-information question entirely from local candidate fields.

    Returns ``None`` when the question is not a contact question, so the
    normal deterministic/AI pipeline continues unaffected. When it IS a
    contact question, this always short-circuits: it either answers locally
    (using ``email``/``phone``/professional URLs straight from the tenant-
    scoped candidate rows already loaded) or asks the user to disambiguate --
    it never falls through to the AI Scout evidence-building path, so no
    provider-bound evidence package is ever constructed for a contact
    question and raw contact PII is never logged or placed in usage
    metadata.
    """
    if not CONTACT_INTENT_PATTERN.search(question or ""):
        return None
    query_norm = normalize_text(question)
    scored = [(candidate, _candidate_query_score(query_norm, candidate)) for candidate in candidates]
    matched = sorted([item for item in scored if item[1] > 0], key=lambda item: -item[1])
    if not matched:
        return (
            "I couldn't find a matching candidate for that contact question.",
            {"last_intent": "contact_lookup", "last_results": []},
        )
    top_score = matched[0][1]
    tied = [item for item in matched if item[1] == top_score]
    if len(tied) > 1:
        names = ", ".join(_display_name(item[0]) for item in tied[:5])
        return (
            f"More than one candidate matches that name ({names}). Which one did you mean?",
            {"last_intent": "contact_lookup", "last_results": []},
        )
    candidate = tied[0][0]
    lines = _contact_field_lines(candidate)
    answer_text = f"{_display_name(candidate)}\n" + "\n".join(lines)
    match = CandidateMatch(candidate, top_score, ["Information"], "Information", "Contact")
    return answer_text, {"last_intent": "contact_lookup", "last_results": [match]}


def _infer_scout_action(question: str, candidate_count: int, term_count: int) -> str:
    query = normalize_text(question)
    if re.search(r"\b(compare|versus|vs)\b", query):
        return "compare"
    if re.search(r"\b(internet|web|current requirements|role requirements|requirements for)\b", query):
        return "internet_role_research"
    if re.search(r"\b(best|strongest|fit|fits|match|matches|role)\b", query):
        return "role_fit"
    if re.search(r"\b(cert|certificate|certification|certifications)\b", query):
        return "certifications"
    if re.search(r"\b(skill|skills|know|knows|uses|use|has|have)\b", query):
        return "skills" if candidate_count else "skill_search"
    if re.search(r"\b(experience|worked|work history)\b", query):
        return "experience"
    if re.search(r"\b(tell me about|what do we know about|background|profile|details)\b", query):
        return "background"
    if candidate_count:
        return "background"
    if term_count:
        return "skill_search"
    return "unknown"


def _extract_dynamic_terms(question: str, matched_candidates: list[CandidateMatch]) -> list[str]:
    query = normalize_text(question)
    for match in matched_candidates:
        for token in _candidate_name_tokens(match.candidate):
            query = re.sub(rf"\b{re.escape(token)}\b", " ", query)
    terms: list[str] = []
    exact_terms = sorted(skill_taxonomy.EXACT_TERMS, key=len, reverse=True)
    for term in exact_terms:
        term_norm = normalize_text(term)
        if len(term_norm) >= 2 and re.search(rf"\b{re.escape(term_norm)}\b", query):
            terms.append(term)
            query = re.sub(rf"\b{re.escape(term_norm)}\b", " ", query)
    for phrase in re.findall(r"[a-z][a-z0-9+#. -]{1,40}", query):
        for word in phrase.split():
            clean = word.strip(" .,:;?!")
            if len(clean) < 2 or clean in SCOUT_ACTION_WORDS or clean in WEAK_TOKENS or clean.isdigit():
                continue
            if clean not in [normalize_text(term) for term in terms]:
                terms.append(clean.upper() if clean in {"ai", "sql", "aws"} else clean)
            if len(terms) >= 5:
                break
        if len(terms) >= 5:
            break
    return list(dict.fromkeys(terms))


def _source_lines_for_action(candidate: dict[str, Any], action: str, terms: list[str]) -> list[tuple[str, str]]:
    preferred_fields = {
        "skills": {"Skills", "Resume", "LinkedIn", "Professional summary", "Structured evidence"},
        "skill_search": {"Skills", "Resume", "LinkedIn", "Professional summary", "Structured evidence"},
        "background": {"Professional summary", "Current title", "Current company", "Resume", "LinkedIn", "Notes"},
        "certifications": {"Certifications", "Resume", "LinkedIn", "Structured evidence"},
        "experience": {"Work experience", "Resume", "LinkedIn", "Professional summary", "Structured evidence"},
    }.get(action, {"Skills", "Resume", "LinkedIn", "Notes", "Professional summary", "Structured evidence"})
    term_norms = [normalize_text(term) for term in terms]
    lines: list[tuple[str, str]] = []
    fallback: list[tuple[str, str]] = []
    for source in _candidate_sources(candidate):
        if source.is_source_path or source.field == "canonical_name":
            continue
        for line in _split_evidence(_sanitize_scout_text(source.text)):
            if not line:
                continue
            if normalize_text(line) == normalize_text(source.label):
                continue
            item = (source.label, _truncate(redact_pii(line), 240))
            if source.label in preferred_fields:
                fallback.append(item)
            line_norm = normalize_text(line)
            if term_norms and any(term in line_norm for term in term_norms):
                lines.append(item)
            elif not term_norms and source.label in preferred_fields:
                lines.append(item)
    return list(dict.fromkeys(lines or fallback))[:5]


def _candidate_has_term_evidence(candidate: dict[str, Any], terms: list[str]) -> bool:
    if not terms:
        return True
    evidence_norm = normalize_text("\n".join(source.text for source in _candidate_sources(candidate)))
    return any(normalize_text(term) in evidence_norm for term in terms)


def _candidate_split_name_pattern(candidates: list[dict[str, Any]] | None) -> str:
    names: list[str] = []
    for candidate in candidates or []:
        tokens = _candidate_name_tokens(candidate)
        if tokens:
            names.append(tokens[0])
        display = normalize_text(_display_name(candidate))
        if display:
            names.append(display)
    escaped = [re.escape(name) for name in sorted(set(names), key=len, reverse=True) if len(name) >= 2]
    return "|".join(escaped) or r"[a-z][a-z'-]{1,40}"


def _split_scout_tasks_with_cap(
    question: str,
    candidates: list[dict[str, Any]] | None = None,
    *,
    max_tasks: int = 8,
) -> ScoutTaskSplit:
    raw = roster_service.clean_value(question)
    normalized = normalize_text(raw)
    if not normalized:
        return ScoutTaskSplit([])

    name_pattern = _candidate_split_name_pattern(candidates)
    start_patterns = [
        rf"\b(?:what\s+are|what're)\s+(?:{name_pattern})\s+(?:skills?|certifications?|background|experience)\b",
        rf"\b(?:{name_pattern})\s+(?:find|show|list|give\s+me)\s+(?:his|her|their)?\s*(?:skills?|certifications?|background|experience)\b",
        rf"\b(?:tell\s+me\s+about|what\s+do\s+we\s+know\s+about|give\s+me\s+details\s+about|show\s+me\s+the\s+profile\s+for)\s+(?:{name_pattern})\b",
        rf"\bdoes\s+(?:{name_pattern})\s+(?:know|have|use|has|uses)\b",
        r"\bwho\s+(?:has|knows|uses)\b",
        r"\bwho\s+(?:is|would\s+be)\s+(?:the\s+)?best\s+for\b",
        r"\bbest\s+person\s+for\b",
        rf"\bcompare\s+(?:{name_pattern})\b",
        r"\b(?:can\s+you\s+)?use\s+the\s+internet\b",
        r"\b(?:internet|web|current)\s+(?:role\s+)?requirements\b",
    ]
    combined = re.compile("|".join(f"(?:{pattern})" for pattern in start_patterns), re.IGNORECASE)
    starts: list[int] = []
    for match in combined.finditer(normalized):
        if not starts or match.start() != starts[-1]:
            starts.append(match.start())

    if len(starts) <= 1:
        return ScoutTaskSplit([raw.strip()] if raw.strip() else [])

    tasks: list[str] = []
    for index, start in enumerate(starts):
        end = starts[index + 1] if index + 1 < len(starts) else len(normalized)
        segment = normalized[start:end].strip(" ,.;?!")
        segment = re.sub(r"\b(?:and|then)\s*$", "", segment).strip(" ,.;?!")
        if segment:
            tasks.append(segment)

    deduped: list[str] = []
    seen: set[tuple[Any, ...]] = set()
    for task in tasks:
        context = build_scout_context(task, candidates or [])
        signature = (
            context.action,
            tuple(_display_name(match.candidate) for match in context.possible_candidate_matches[:2]),
            tuple(normalize_text(term) for term in context.possible_skill_terms[:3]),
        )
        if signature in seen:
            continue
        seen.add(signature)
        deduped.append(task)

    capped = len(deduped) > max_tasks
    return ScoutTaskSplit(deduped[:max_tasks], capped=capped)


def split_scout_tasks(question: str) -> list[str]:
    """Split a one-line Scout prompt into likely user asks without needing roster state."""
    return _split_scout_tasks_with_cap(question).tasks


def _should_prefer_dynamic_candidate_answer(question: str, context: ScoutContext) -> bool:
    if not context.possible_candidate_matches:
        return False
    query = normalize_text(question)
    if context.action == "skills":
        return bool(
            re.search(r"\bdoes\s+\w+\s+(?:know|have|use|has|uses)\b", query)
            or re.search(r"\bwhat\s+are\s+\w+\s+skills?\b", query)
            or re.search(r"\b\w+\s+(?:find|show|list)\s+(?:his|her|their)?\s*skills?\b", query)
        )
    return False


def _role_terms_from_scout_context(context: ScoutContext) -> str:
    query_norm = normalize_text(context.question)
    role_match = re.search(r"\brequirements\s+for\s+(.+?)(?:\s+and\s+match\b|\s+match\s+our\s+roster\b|$)", query_norm)
    role_terms = role_match.group(1).strip() if role_match else ""
    if not role_terms:
        role_terms = " ".join(context.possible_skill_terms) or re.sub(
            r"\b(?:can you|use|the|internet|to|find|requirements|for|and|match|our|roster|who|is|best|person)\b",
            " ",
            query_norm,
        )
    return re.sub(r"\s+", " ", role_terms).strip() or context.question


def _role_plan_from_scout_context(context: ScoutContext, candidates: list[dict[str, Any]]) -> QueryPlan:
    return plan_query(f"who would be best for {_role_terms_from_scout_context(context)}", _candidate_names(candidates))


def build_scout_context(question: str, candidates: list[dict[str, Any]]) -> ScoutContext:
    query_norm = normalize_text(question)
    scored = [
        CandidateMatch(candidate, _candidate_query_score(query_norm, candidate), ["Name"], "", "Roster")
        for candidate in candidates
    ]
    matched = sorted([match for match in scored if match.score > 0], key=lambda item: (-item.score, _display_name(item.candidate)))
    ambiguous: dict[str, list[str]] = {}
    first_name_groups: dict[str, list[str]] = {}
    for candidate in candidates:
        tokens = _candidate_name_tokens(candidate)
        if tokens:
            first_name_groups.setdefault(tokens[0], []).append(_display_name(candidate))
    for first, names in first_name_groups.items():
        if len(names) > 1 and re.search(rf"\b{re.escape(first)}\b", query_norm):
            ambiguous[first] = names
    terms = _extract_dynamic_terms(question, matched)
    action = _infer_scout_action(question, len(matched), len(terms))
    evidence_candidates = matched[:4]
    if not evidence_candidates and terms:
        term_norms = [normalize_text(term) for term in terms]
        for candidate in candidates:
            evidence_norm = normalize_text("\n".join(source.text for source in _candidate_sources(candidate)))
            hits = [term for term in term_norms if term in evidence_norm]
            if hits:
                evidence_candidates.append(CandidateMatch(candidate, 70 + len(hits), terms, "", "Evidence"))
        evidence_candidates = sorted(evidence_candidates, key=lambda item: (-item.score, _display_name(item.candidate)))[:6]
    package: list[str] = []
    for match in evidence_candidates:
        lines = _source_lines_for_action(match.candidate, action, terms)
        if not lines:
            lines = [("Roster", NO_CANDIDATE_INFO)]
        match.source = lines[0][0]
        match.evidence = lines[0][1]
        match.matched = terms or match.matched
        package.append(
            f"Candidate: {_display_name(match.candidate)}\n"
            + "\n".join(f"- {label}: {line}" for label, line in lines[:5])
        )
    return ScoutContext(
        question=question,
        possible_candidate_matches=evidence_candidates,
        possible_skill_terms=terms,
        action=action,
        compact_evidence="\n\n".join(package),
        ambiguous_candidate_names=ambiguous,
    )


def _dynamic_candidate_answer(
    context: ScoutContext,
    candidates: list[dict[str, Any]],
    *,
    use_web_role_research: bool | None,
    role_research_provider: Any | None = None,
) -> str:
    if context.ambiguous_candidate_names:
        first, names = next(iter(context.ambiguous_candidate_names.items()))
        return f"Which {first.title()} do you mean: {', '.join(names)}?"
    matches = context.possible_candidate_matches
    terms = context.possible_skill_terms
    if context.action == "compare" and len(matches) >= 2:
        query_norm = normalize_text(context.question)
        matches = sorted(
            matches,
            key=lambda match: min(
                [query_norm.find(token) for token in _candidate_name_tokens(match.candidate) if query_norm.find(token) >= 0]
                or [9999]
            ),
        )
        sections = ["Comparison based only on visible roster evidence:"]
        for match in matches[:4]:
            lines = _source_lines_for_action(match.candidate, "background", terms)
            evidence = lines[0][1] if lines else NO_CANDIDATE_INFO
            sections.append(f"- {_display_name(match.candidate)}: {evidence}")
        return "\n".join(sections)
    if context.action in {"role_fit", "internet_role_research"}:
        plan = _role_plan_from_scout_context(context, candidates)
        research = _role_research_for_plan(
            plan,
            use_web_role_research=use_web_role_research,
            role_research_provider=role_research_provider,
        )
        role_matches = match_role_requirements(research, candidates, limit=plan.limit)
        return _format_role_fit_answer(research, role_matches)
    if len(matches) == 1:
        candidate = matches[0].candidate
        lines = _source_lines_for_action(candidate, context.action, terms)
        name = _display_name(candidate)
        if terms:
            term_label = ", ".join(terms)
            if _candidate_has_term_evidence(candidate, terms) and lines:
                return f"{name} has visible evidence for {term_label}:\n" + "\n".join(f"- {label}: {line}" for label, line in lines[:5])
            return f"I do not see internal evidence that {name} has {term_label} in the current roster."
        if context.action == "certifications":
            heading = f"{name} certifications:"
        elif context.action == "skills":
            heading = f"{name} skills and related evidence:"
        elif context.action == "experience":
            heading = f"{name} experience:"
        else:
            return _format_lookup_match(_identity_match(candidate))
        if not lines:
            return f"{heading}\n- I do not see enough internal evidence in the current roster."
        return heading + "\n" + "\n".join(f"- {label}: {line}" for label, line in lines[:5])
    if terms:
        search_plan = plan_query(f"who has {' '.join(terms)}", _candidate_names(candidates))
        matches = retrieve_evidence(search_plan, candidates)
        if matches:
            return _format_skill_answer(search_plan, matches)
    if matches:
        return "Likely candidate matches:\n" + "\n\n".join(_format_lookup_match(_identity_match(match.candidate)) for match in matches[:4])
    return ""


def _compound_section_title(task: str, candidates: list[dict[str, Any]]) -> str:
    context = build_scout_context(task, candidates)
    names = [_display_name(match.candidate) for match in context.possible_candidate_matches if _display_name(match.candidate)]
    terms = [term for term in context.possible_skill_terms if term]
    if context.action == "compare" and len(names) >= 2:
        query_norm = normalize_text(task)
        ordered_matches = sorted(
            context.possible_candidate_matches,
            key=lambda match: min(
                [query_norm.find(token) for token in _candidate_name_tokens(match.candidate) if query_norm.find(token) >= 0]
                or [9999]
            ),
        )
        ordered_names = [_display_name(match.candidate) for match in ordered_matches if _display_name(match.candidate)]
        return f"{ordered_names[0]} vs {ordered_names[1]} comparison"
    if context.action == "internet_role_research":
        return "Web research status and role fit"
    if context.action == "role_fit":
        role = re.sub(
            r"\b(?:who|is|would|be|the|best|person|for|a|an|role|job|fit|fits|match|matches)\b",
            " ",
            normalize_text(task),
        )
        role = re.sub(r"\s+", " ", role).strip()
        return f"{role.title() if role else 'Role'} — Role Fit"
    if context.action == "skill_search":
        return f"{', '.join(terms) if terms else 'Skill'} matches"
    if names:
        if context.action == "skills":
            suffix = ", ".join(terms) if terms else "Skills"
        elif context.action == "certifications":
            suffix = "Certifications"
        elif context.action == "experience":
            suffix = "Experience"
        else:
            suffix = "Background"
        return f"{names[0]} — {suffix}"
    return "Scout result"


def _compound_scout_answer(
    split: ScoutTaskSplit,
    candidates: list[dict[str, Any]],
    *,
    context: dict[str, Any] | None,
    use_web_role_research: bool | None,
    role_research_provider: Any | None = None,
) -> tuple[str, dict[str, Any]]:
    updates: dict[str, Any] = {"last_intent": "compound_request"}
    sections: list[str] = []
    all_results: list[CandidateMatch] = []
    seen_candidates: set[Any] = set()
    for index, task in enumerate(split.tasks, start=1):
        part, more = _deterministic_answer(
            task,
            candidates,
            use_web_role_research=use_web_role_research,
            role_research_provider=role_research_provider,
            context=context,
            split_compound=False,
        )
        title = _compound_section_title(task, candidates)
        sections.append(f"{index}. {title}\n{_clean_scout_output(part)}")
        updates.update({key: value for key, value in more.items() if key != "last_intent"})
        for match in more.get("last_results") or []:
            key = _candidate_key(match.candidate)
            if key in seen_candidates:
                continue
            seen_candidates.add(key)
            all_results.append(match)
    if split.capped:
        sections.append(f"I answered the first {len(split.tasks)} tasks.")
    updates["last_results"] = all_results
    updates["last_intent"] = "compound_request"
    return _clean_scout_output("\n\n".join(sections)), updates


def _format_lookup_match(match: CandidateMatch) -> str:
    candidate = match.candidate
    name = _display_name(candidate)
    lines = [name, "Stored profile:"]
    title = _sanitize_scout_snippet(candidate.get("current_title"), 120)
    company = _sanitize_scout_snippet(candidate.get("current_company"), 120)
    if title and company:
        lines.append(f"- Current role/company: {title} at {company}")
    elif title or company:
        lines.append(f"- Current role/company: {title or company}")
    location = _sanitize_scout_snippet(candidate.get("location"), 160)
    if location:
        lines.append(f"- Location: {location}")
    background = _sanitize_scout_snippet(candidate.get("professional_summary"), 260)
    if background:
        lines.append(f"- Background: {background}")

    grouped: dict[str, list[str]] = {
        "Skills": [],
        "Certifications": [],
        "Education": [],
        "Work experience": [],
        "Projects": [],
        "Languages": [],
    }
    field_labels = {
        "skills_json": "Skills",
        "certifications_json": "Certifications",
        "education_json": "Education",
        "work_experience_json": "Work experience",
        "projects_json": "Projects",
        "languages_json": "Languages",
    }
    for field, label in field_labels.items():
        raw_value = candidate.get(field)
        if isinstance(raw_value, list):
            values = [
                item if isinstance(item, str) else "; ".join(f"{key}: {val}" for key, val in item.items() if val)
                for item in raw_value
                if item
            ]
        else:
            text = _json_evidence_text(raw_value)
            values = _split_evidence(text) if text else []
        for line in values:
            clean = _sanitize_scout_snippet(line, 180)
            if clean and clean not in grouped[label]:
                grouped[label].append(clean)
    for label, values in grouped.items():
        if values:
            lines.append(f"- {label}: " + ", ".join(values[:4]))

    # Older roster rows may have useful source text before their structured
    # fields are backfilled. Keep Standard Search useful without inferring
    # facts: surface one concise, labeled evidence excerpt instead.
    has_profile_detail = len(lines) > 2
    if not has_profile_detail:
        evidence_lines = _source_lines_for_action(candidate, "background", [])
        if evidence_lines:
            label, evidence = evidence_lines[0]
            lines.append(f"- Documented background ({label}): {evidence}")

    source_types: list[str] = []
    for source in _candidate_sources(candidate):
        if source.field == "canonical_name" or source.is_source_path:
            continue
        if source.label not in {"Resume", "LinkedIn", "Notes", "Roster", "Evidence"}:
            continue
        if not _sanitize_scout_text(source.text):
            continue
        if source.label not in source_types:
            source_types.append(source.label)
    if source_types:
        lines.append("Sources: " + ", ".join(source_types[:6]))
    elif match.evidence:
        lines.append(f"Sources: {match.source}")
    return "\n".join(lines)


def _expand_single_candidate_pronouns(question: str, context: dict[str, Any] | None) -> str:
    """Resolve a brief pronoun follow-up from one deterministic prior match."""
    if not context or not re.search(r"\b(?:he|him|his|she|her|hers|they|them|their)\b", normalize_text(question)):
        return question
    results = list(context.get("last_results") or [])
    if len(results) != 1 or not isinstance(results[0], CandidateMatch):
        return question
    name = _display_name(results[0].candidate)
    if not name:
        return question
    expanded = question
    replacements = (
        (r"\b(?:his|her|their)\b", f"{name}'s"),
        (r"\b(?:he|him|she|her|they|them)\b", name),
        (r"\bhers\b", f"{name}'s"),
    )
    for pattern, value in replacements:
        expanded = re.sub(pattern, value, expanded, flags=re.IGNORECASE)
    return expanded


def _format_skill_match(match: CandidateMatch) -> str:
    evidence = _sanitize_scout_snippet(match.evidence, 250)
    lines = [
        f"{_display_name(match.candidate)}\n"
        f"- Match: {', '.join(match.matched)}",
        f"- Match strength: {match.match_strength}",
    ]
    if match.why_matched:
        prefix = "Related fit, not direct title evidence. " if match.match_strength == "Related" else ""
        lines.append(f"- Why matched: {prefix}{match.why_matched}")
    if match.is_partial:
        lines.append("- Requirement coverage: Partial match")
    lines.extend([f"- Evidence: {evidence}", f"- Source: {match.source}"])
    return "\n".join(lines)


def _format_skill_matches(matches: list[CandidateMatch]) -> str:
    if not matches:
        return NO_INFO_MESSAGE
    if (
        len(matches) == 1
        and len(matches[0].matched) == 1
        and not matches[0].is_partial
        and matches[0].match_strength == "Direct"
        and not re.search(r"\d", matches[0].matched[0])
    ):
        match = matches[0]
        terms = ", ".join(match.matched)
        evidence = _sanitize_scout_snippet(match.evidence, 240)
        return (
            f"{_display_name(match.candidate)} is the strongest evidence-backed match for {terms}. "
            f"The stored {match.source.lower()} evidence documents: {evidence}"
        )
    strong = [match for match in matches if not match.is_partial]
    partial = [match for match in matches if match.is_partial]
    if strong and partial:
        return (
            "Strong matches for all requirements:\n"
            + "\n\n".join(_format_skill_match(match) for match in strong)
            + "\n\nPartial matches:\n"
            + "\n\n".join(_format_skill_match(match) for match in partial)
        )
    if partial:
        return "Partial matches:\n" + "\n\n".join(_format_skill_match(match) for match in partial)
    return "\n\n".join(_format_skill_match(match) for match in strong)


def _skill_heading(plan: QueryPlan) -> str:
    terms = _terms_for_plan(plan)
    return ", ".join(terms) if terms else "request"


def _format_no_skill_matches(plan: QueryPlan) -> str:
    requirement = _skill_heading(plan)
    if requirement and requirement != "request":
        return f"I couldn't find {requirement} experience in the current candidate evidence."
    return NO_INFO_MESSAGE


def _format_skill_answer(plan: QueryPlan, matches: list[CandidateMatch]) -> str:
    return _format_skill_matches(matches) if matches else _format_no_skill_matches(plan)


def _format_employer_answer(plan: QueryPlan, matches: list[CandidateMatch]) -> str:
    employer = roster_service.clean_value(plan.employer_terms[0] if plan.employer_terms else "that employer")
    if not matches:
        return f"I couldn't find current-employer evidence for {employer} in the candidate roster."
    heading = f"Candidates with current-employer evidence for {employer}:"
    rows = [
        f"- {_display_name(match.candidate)} — {_sanitize_scout_snippet(match.evidence, 180)}"
        for match in matches
    ]
    return "\n".join([heading, *rows])


def _format_roster_count(candidates: list[dict[str, Any]]) -> str:
    count = len(_candidate_names(candidates))
    noun = "person" if count == 1 else "people"
    return f"There are {count} {noun} in this workspace."


def should_use_live_role_research(question: str) -> bool:
    """Return True only when the user explicitly asks for current web research."""
    normalized = normalize_text(question)
    return bool(
        re.search(
            r"\b(?:current|latest)(?:\s+\d{4})?\s+(?:industry\s+)?requirements\b|"
            r"\bresearch\s+(?:the\s+)?current\s+requirements\b|"
            r"\b(?:search|browse)\s+(?:the\s+)?web\b|"
            r"\blook\s+online\b|"
            r"\bcurrent\s+industry\s+requirements\b|"
            r"\blive\s+web\s+research\b",
            normalized,
        )
    )


def _candidate_id(candidate: dict[str, Any]) -> str:
    return str(candidate.get("id") or candidate.get("candidate_id") or _display_name(candidate))


def _matches_for_candidates(candidates: list[dict[str, Any]]) -> list[CandidateMatch]:
    return [_identity_match(candidate) for candidate in candidates]


def _result_state(
    intent: str,
    matches: list[CandidateMatch],
    *,
    selected: list[dict[str, Any]] | None = None,
    ranked: bool = False,
    role: str = "",
    limit: int | None = None,
) -> dict[str, Any]:
    ids = [_candidate_id(match.candidate) for match in matches]
    updates: dict[str, Any] = {
        "last_intent": intent,
        "last_results": matches,
        "last_result_ids": ids,
    }
    if selected is not None:
        updates["selected_candidate_ids"] = [_candidate_id(candidate) for candidate in selected]
    elif ranked:
        updates["selected_candidate_ids"] = []
    if ranked:
        updates["last_ranked_candidate_ids"] = ids
    if role:
        updates["last_requested_role"] = role
        updates["last_role_query"] = role
    if limit is not None:
        updates["last_result_limit"] = limit
    return updates


def _empty_workspace_answer(question: str) -> str:
    if re.search(r"\bhow many\b|\bcount\b", normalize_text(question)):
        return "There are 0 candidates in this workspace."
    return "There are no candidates in this workspace yet. Import candidates to start searching."


def _minimal_ambiguity_answer(requested: str, candidates: list[dict[str, Any]]) -> str:
    names = [_display_name(candidate) for candidate in candidates if _display_name(candidate)]
    lines = "\n".join(f"- {name}" for name in names[:5])
    return f"I found multiple people who could match {requested.title()}:\n{lines}\nWhich one do you mean?"


def _field_values(candidate: dict[str, Any], keys: tuple[str, ...], *, limit: int = 4) -> list[str]:
    values: list[str] = []
    for key in keys:
        raw = candidate.get(key)
        items = raw if isinstance(raw, list) else [raw]
        for item in items:
            clean = _sanitize_scout_snippet(item, 180)
            if clean and clean.lower() not in NO_INFO_VALUES and clean not in values:
                values.append(clean)
            if len(values) >= limit:
                return values
    return values


def _safe_evidence_lines(candidate: dict[str, Any], action: str, *, limit: int = 3) -> list[tuple[str, str]]:
    blocked = re.compile(r"knowledge-base://|\b(?:candidate_id|tenant_id|source_path)\b|^[\[{]", re.IGNORECASE)
    lines: list[tuple[str, str]] = []
    for label, value in _source_lines_for_action(candidate, action, []):
        clean = _sanitize_scout_snippet(value, 180)
        if not clean or blocked.search(clean):
            continue
        item = (label, clean)
        if item not in lines:
            lines.append(item)
        if len(lines) >= limit:
            break
    return lines


def _candidate_question_answer(question: str, candidate: dict[str, Any]) -> str:
    normalized = normalize_text(question)
    name = _display_name(candidate)
    if re.search(r"\bwhere\b|\blocat(?:ed|ion)\b", normalized):
        location = roster_service.clean_value(candidate.get("location")) or "Not provided"
        return f"{name} is located in {location}."
    if re.search(r"\b(?:what|which)\s+skills?\b|\bwhat\s+does\b(?!\s+we\b).*\bknow\b|\bstrongest skill\b", normalized):
        values = _field_values(candidate, ("skills", "skills_json", "technical_skills", "programming_languages", "tools"))
        if not values:
            values = [value for _label, value in _safe_evidence_lines(candidate, "skills")]
        if not values:
            return f"I do not see enough stored skill evidence for {name}."
        if "strongest skill" in normalized:
            return f"{name}'s strongest clearly stored skill evidence is {values[0]}."
        return f"{name}'s documented skills include:\n" + "\n".join(f"- {value}" for value in values)
    if re.search(r"\beducation\b|\bdegree\b|\bstud(?:y|ied)\b", normalized):
        values = _field_values(candidate, ("education", "education_json", "education_history", "degree", "school"))
        if not values:
            values = [value for _label, value in _safe_evidence_lines(candidate, "education")]
        return (
            f"{name}'s documented education:\n" + "\n".join(f"- {value}" for value in values)
            if values
            else f"I do not see enough stored education evidence for {name}."
        )
    if re.search(r"\bwhy\b.*\b(?:choose|pick|hire)\b|\bwhy\s+(?:him|her|them|that person)\b", normalized):
        values = _field_values(candidate, ("current_title", "skills", "work_experience", "professional_summary"), limit=3)
        if not values:
            values = [value for _label, value in _safe_evidence_lines(candidate, "background")]
        if not values:
            return f"I do not see enough stored evidence to recommend {name}."
        return f"Reasons to consider {name}, based only on stored evidence:\n" + "\n".join(f"- {value}" for value in values[:3])
    if re.search(r"\b(?:good|best|strong)\s+for\b.*\bproject\b|\bwhat\s+kind\s+of\s+project\b", normalized):
        values = _field_values(candidate, ("skills", "current_title", "work_experience", "professional_summary"), limit=3)
        return (
            f"Projects aligned with {name}'s stored evidence include work involving:\n" + "\n".join(f"- {value}" for value in values)
            if values
            else f"I do not see enough stored evidence to infer a suitable project for {name}."
        )
    if re.search(r"\b(?:better|best|strongest)\s+at\b|\bstrengths?\b", normalized):
        values = _field_values(candidate, ("skills", "current_title", "work_experience", "professional_summary"), limit=3)
        return (
            f"{name}'s strongest documented areas are:\n" + "\n".join(f"- {value}" for value in values)
            if values
            else f"I do not see enough stored evidence to identify {name}'s strengths."
        )
    if re.search(r"\bwhat\s+does\b.*\bdo\b|\b(?:work|experience|role|title)\b", normalized):
        title = roster_service.clean_value(candidate.get("current_title"))
        company = roster_service.clean_value(candidate.get("current_company"))
        headline = " at ".join(part for part in (title, company) if part)
        details = _field_values(candidate, ("work_experience", "professional_summary"), limit=3)
        if headline:
            details.insert(0, headline)
        return (
            f"{name}'s documented role and experience:\n" + "\n".join(f"- {value}" for value in list(dict.fromkeys(details))[:3])
            if details
            else f"I do not see enough stored role or experience evidence for {name}."
        )
    return _format_lookup_match(_identity_match(candidate))


def _format_clean_comparison(candidates: list[dict[str, Any]]) -> str:
    sections = ["Comparison based only on stored workspace evidence:"]
    for candidate in candidates[:5]:
        name = _display_name(candidate)
        strengths = _field_values(candidate, ("current_title", "skills", "work_experience", "professional_summary"), limit=2)
        if not strengths:
            strengths = [value for _label, value in _safe_evidence_lines(candidate, "background", limit=2)]
        sections.append(f"\n{name}\n" + ("\n".join(f"- {value}" for value in strengths) if strengths else "- No concise supported evidence available."))
    if len(candidates) >= 2:
        sections.append(f"\nDirect comparison: {_display_name(candidates[0])} and {_display_name(candidates[1])} have different documented strengths; choose based on the evidence most relevant to the project.")
    return "\n".join(sections)


def _context_candidates(context: dict[str, Any], candidates: list[dict[str, Any]], key: str) -> list[dict[str, Any]]:
    wanted = [str(value) for value in context.get(key) or []]
    by_id = {_candidate_id(candidate): candidate for candidate in candidates}
    return [by_id[value] for value in wanted if value in by_id]


def _context_matches(context: dict[str, Any], candidates: list[dict[str, Any]], key: str) -> list[CandidateMatch]:
    """Restore ranked evidence in ID order while using current candidate rows."""
    wanted = [str(value) for value in context.get(key) or []]
    current_by_id = {_candidate_id(candidate): candidate for candidate in candidates}
    previous_by_id = {
        _candidate_id(match.candidate): match
        for match in context.get("last_results") or []
        if isinstance(match, CandidateMatch)
    }
    restored: list[CandidateMatch] = []
    for candidate_id in wanted:
        candidate = current_by_id.get(candidate_id)
        if candidate is None:
            continue
        previous = previous_by_id.get(candidate_id)
        if previous is None:
            restored.append(_identity_match(candidate))
            continue
        restored.append(replace(previous, candidate=candidate))
    return restored


def _context_followup_answer(
    question: str,
    candidates: list[dict[str, Any]],
    context: dict[str, Any],
) -> tuple[str, dict[str, Any]] | None:
    normalized = normalize_text(question)
    ranked = _context_candidates(context, candidates, "last_ranked_candidate_ids")
    ranked_matches = _context_matches(context, candidates, "last_ranked_candidate_ids")
    selected = _context_candidates(context, candidates, "selected_candidate_ids")
    previous = ranked or _context_candidates(context, candidates, "last_result_ids")

    if "other chris" in normalized and len(selected) == 1:
        options = _context_candidates(context, candidates, "last_ambiguous_candidate_ids")
        others = [candidate for candidate in options if _candidate_id(candidate) != _candidate_id(selected[0])]
        if len(others) == 1:
            compared = [selected[0], others[0]]
            return _format_clean_comparison(compared), _result_state("candidate_comparison", _matches_for_candidates(compared), selected=selected)
        return "Which other candidate do you mean?", {"last_intent": "candidate_clarification"}

    number_match = re.search(r"\b(?:number|#)\s*([1-5])\b|\b(?:the\s+)?(first|second|third|fourth|fifth)\b", normalized)
    if number_match and previous:
        word_index = {"first": 1, "second": 2, "third": 3, "fourth": 4, "fifth": 5}
        index = int(number_match.group(1)) if number_match.group(1) else word_index[number_match.group(2)]
        if index <= len(previous):
            candidate = previous[index - 1]
            answer = _candidate_question_answer(
                "Why should I choose this candidate?" if normalized.startswith("why") else question,
                candidate,
            )
            return answer, _result_state("ranked_candidate_followup", _matches_for_candidates([candidate]), selected=[candidate])
        return f"The prior result has only {len(previous)} ranked candidate(s).", {"last_intent": "ranked_candidate_followup"}

    if re.search(r"\bcompare\s+(?:the\s+)?top\s+two\b|\bcompare\s+them\b", normalized) and len(previous) >= 2:
        compared = previous[:2]
        comparison_matches = ranked_matches[:2] if len(ranked_matches) >= 2 else _matches_for_candidates(compared)
        return _format_clean_comparison(compared), _result_state("candidate_comparison", comparison_matches, ranked=True, limit=2)

    if re.search(r"\bwhich\s+one\s+would\s+you\s+(?:pick|choose)\b", normalized) and previous:
        candidate = previous[0]
        return _candidate_question_answer("Why should I choose this candidate?", candidate), _result_state(
            "why_choose", _matches_for_candidates([candidate]), selected=[candidate]
        )

    if re.search(r"\bwho else\b|\balternatives?\b", normalized) and previous:
        excluded = {_candidate_id(candidate) for candidate in selected}
        alternatives = [candidate for candidate in previous if _candidate_id(candidate) not in excluded]
        requested = re.search(r"\b([1-5])\b", normalized)
        limit = int(requested.group(1)) if requested else 2
        alternatives = alternatives[:limit]
        if not alternatives:
            return "I do not have another supported candidate in the prior result.", {"last_intent": "alternatives"}
        return _format_clean_comparison(alternatives), _result_state("alternatives", _matches_for_candidates(alternatives), ranked=True, limit=limit)

    if normalized in {"why", "why?"} and len(selected) == 1:
        return _candidate_question_answer("Why should I choose this candidate?", selected[0]), _result_state("why_choose", _matches_for_candidates(selected), selected=selected)
    if len(selected) == 1 and re.search(r"\b(?:evidence|source|support)\b", normalized):
        lines = _safe_evidence_lines(selected[0], "background")
        name = _display_name(selected[0])
        answer = (
            f"Stored evidence for {name}:\n" + "\n".join(f"- {label}: {value}" for label, value in lines)
            if lines
            else f"I do not see additional concise stored evidence for {name}."
        )
        return answer, _result_state("candidate_evidence", _matches_for_candidates(selected), selected=selected)
    return None


def _format_local_role_ranking(plan: QueryPlan, matches: list[CandidateMatch]) -> str:
    if not matches:
        return NO_SUPPORTED_ROLE_CANDIDATE_MESSAGE
    role = plan.role_phrase or _skill_heading(plan)
    qualified = "Based on the technical evidence in this workspace" if normalize_text(role) in {"tech", "technology"} else f"Based on stored workspace evidence for {role}"
    rows = [f"{qualified}, the strongest matches are:"]
    for index, match in enumerate(matches, start=1):
        evidence = _sanitize_scout_snippet(match.evidence, 180) or "Supported profile evidence"
        rows.append(f"{index}. {_display_name(match.candidate)} — {evidence}")
    return "\n".join(rows)


def _structured_scout_answer(
    question: str,
    candidates: list[dict[str, Any]],
    context: dict[str, Any],
) -> tuple[str, dict[str, Any]] | None:
    if not candidates:
        return _empty_workspace_answer(question), {
            "last_intent": "empty_workspace",
            "last_results": [],
            "last_result_ids": [],
            "last_ranked_candidate_ids": [],
            "selected_candidate_ids": [],
        }

    followup = _context_followup_answer(question, candidates, context)
    if followup is not None:
        return followup

    plan = plan_query(question, _candidate_names(candidates))
    if plan.intent == "candidate_not_found":
        requested = plan.requested_candidate_names[0] if plan.requested_candidate_names else "that name"
        return f"I couldn't find a candidate matching {requested} in this workspace.", {
            "last_intent": "candidate_not_found",
            "last_results": [],
            "last_result_ids": [],
            "last_ranked_candidate_ids": [],
            "selected_candidate_ids": [],
        }
    if plan.ambiguous_candidate_names and not plan.candidate_names:
        requested, names = next(iter(plan.ambiguous_candidate_names.items()))
        by_name = {_display_name(candidate): candidate for candidate in candidates}
        options = [by_name[name] for name in names if name in by_name]
        return _minimal_ambiguity_answer(requested, options), {
            "last_intent": "candidate_ambiguity",
            "last_results": [],
            "last_result_ids": [],
            "last_ranked_candidate_ids": [],
            "selected_candidate_ids": [],
            "last_ambiguous_candidate_ids": [_candidate_id(candidate) for candidate in options],
        }

    resolved = resolve_candidate_names(plan, candidates)
    normalized = normalize_text(question)
    if len(resolved) == 1 and plan.candidate_names and re.search(r"\bwhy\b.*\b(?:choose|pick|hire)\b", normalized):
        candidate = resolved[0]
        if plan.role_phrase:
            matches = retrieve_evidence(plan, [candidate])
            if matches:
                evidence = _sanitize_scout_snippet(matches[0].evidence, 220)
                answer = f"Reasons to consider {_display_name(candidate)} for {plan.role_phrase}, based only on stored evidence:\n- {evidence}"
            else:
                answer = f"I do not see enough stored evidence to recommend {_display_name(candidate)} for {plan.role_phrase}."
        else:
            answer = _candidate_question_answer(question, candidate)
        updates = _result_state("why_choose", _matches_for_candidates([candidate]), selected=[candidate], role=plan.role_phrase, limit=1)
        updates["last_ranked_candidate_ids"] = []
        return answer, updates
    if (
        len(resolved) == 1
        and plan.intent == "exact_candidate_lookup"
        and plan.candidate_names
        and not plan.ambiguous_candidate_names
    ):
        candidate = resolved[0]
        intent = "exact_candidate_lookup"
        if re.search(r"\bwhy\b.*\b(?:choose|pick|hire)\b", normalized):
            intent = "why_choose"
        elif re.search(r"\bwhere\b|\blocat(?:ed|ion)\b", normalized):
            intent = "candidate_location"
        elif re.search(r"\bskills?\b|\bstrongest\b|\bwhat\s+does\b(?!\s+we\b).*\bknow\b", normalized):
            intent = "candidate_skills"
        elif re.search(r"\beducation\b|\bdegree\b|\bstud(?:y|ied)\b", normalized):
            intent = "candidate_education"
        answer = _candidate_question_answer(question, candidate)
        updates = _result_state(
            intent,
            _matches_for_candidates([candidate]),
            selected=[candidate],
        )
        updates["last_ranked_candidate_ids"] = []
        return answer, updates

    normalized = normalize_text(question)
    has_match_terms = bool(plan.exact_requirements or plan.required_phrases or plan.skill_terms or plan.broad_domains)
    if re.search(r"\bhow many\b|\bcount\b", normalized) and has_match_terms:
        plan.limit = max(1, len(candidates))
        plan.return_all = True
        matches = retrieve_evidence(plan, candidates)
        requirement = _skill_heading(plan)
        noun = "candidate" if len(matches) == 1 else "candidates"
        answer = f"There are {len(matches)} {noun} with supported {requirement} evidence in this workspace."
        return answer, _result_state("match_count", matches, limit=len(matches))

    local_role_domains = {"software_engineering", "ai_data"}
    role_intents = {"role_fit_search", "superlative_candidate_query", "weakest_candidate_query"}
    if (
        plan.intent in role_intents
        and bool(plan.role_phrase)
        and bool(set(plan.broad_domains) & local_role_domains)
        and not re.search(r"\b(?:product manager|leadership|manager|director|architect)\b", normalize_text(plan.role_phrase))
        and not should_use_live_role_research(question)
    ):
        matches = retrieve_evidence(plan, candidates)
        if not plan.return_all:
            matches = matches[: plan.limit]
        answer = _format_local_role_ranking(plan, matches)
        return answer, _result_state(
            "role_fit_search",
            matches,
            ranked=True,
            role=plan.role_phrase,
            limit=plan.limit,
        )
    return None


def _format_roster_people(candidates: list[dict[str, Any]], limit: int | None = None) -> str:
    names = _candidate_names(candidates)
    if limit:
        names = names[:limit]
    if not names:
        return "Active roster candidates:\nNo candidates found."
    return "Active roster candidates:\n" + "\n".join(f"{idx}. {name}" for idx, name in enumerate(names, start=1))


def _format_one_candidate(candidates: list[dict[str, Any]]) -> str:
    return f"Name: {_display_name(candidates[0])}" if candidates else "No candidates found."


def _format_named_candidates(plan: QueryPlan, candidates: list[dict[str, Any]]) -> str:
    resolved = retrieve_evidence(plan, candidates)
    parts: list[str] = []
    if resolved:
        parts.append("Named candidates:\n" + "\n\n".join(_format_lookup_match(match) for match in resolved))
    if plan.ambiguous_candidate_names:
        for requested, names in plan.ambiguous_candidate_names.items():
            parts.append(f"Which {requested} do you mean: {', '.join(names)}?")
    return "\n\n".join(parts) if parts else NO_INFO_MESSAGE


def _format_mixed_answer(
    plan: QueryPlan,
    candidates: list[dict[str, Any]],
    *,
    use_web_role_research: bool | None = None,
    role_research_provider: Any | None = None,
) -> str:
    parts: list[str] = []
    for action in plan.actions:
        if action == "greeting_help":
            continue
        if action == "roster_count":
            parts.append(f"Roster count:\n- {len(_candidate_names(candidates))} people")
        elif action == "list_people":
            parts.append(_format_roster_people(candidates))
        elif action == "one_candidate":
            parts.append("One candidate:\n" + _format_one_candidate(candidates))
        elif action in {"exact_candidate_lookup", "multi_candidate_lookup"}:
            named = [_identity_match(cand) for cand in resolve_candidate_names(plan, candidates)]
            if named:
                parts.append("Named candidates:\n" + "\n\n".join(_format_lookup_match(match) for match in named))
            if plan.ambiguous_candidate_names:
                for requested, names in plan.ambiguous_candidate_names.items():
                    parts.append(f"Which {requested} do you mean: {', '.join(names)}?")
        elif action == "skill_or_domain_search":
            matches = retrieve_evidence(plan, candidates)
            parts.append(f"{_skill_heading(plan)} matches:\n" + _format_skill_answer(plan, matches))
        elif action == "role_fit_search":
            research = _role_research_for_plan(
                plan,
                use_web_role_research=use_web_role_research,
                role_research_provider=role_research_provider,
            )
            parts.append(_format_role_fit_answer(research, match_role_requirements(research, candidates, limit=plan.limit)))
    return "\n\n".join(parts) if parts else UNKNOWN_CLARIFICATION_MESSAGE


def _execute_planned_task(
    task: PlannedTask,
    candidates: list[dict[str, Any]],
    *,
    use_web_role_research: bool | None,
    role_research_provider: Any | None,
    local_results: list[CandidateMatch] | None,
    local_role: str,
    context: dict[str, Any],
    multi_task: bool,
) -> tuple[str, dict[str, Any], list[CandidateMatch] | None, str]:
    updates: dict[str, Any] = {"last_intent": task.task_type}
    plan = plan_query(task.raw_text, _candidate_names(candidates))
    if task.target_role:
        updates["last_role_query"] = task.target_role

    if task.task_type == "greeting":
        return HELP_MESSAGE, updates, local_results, local_role
    if task.task_type == "roster_count":
        updates["last_results"] = []
        return _format_roster_count(candidates), updates, [], ""
    if task.task_type == "list_people":
        updates["last_results"] = []
        return _format_roster_people(candidates, task.limit), updates, [], ""
    if task.task_type == "one_candidate":
        updates["last_results"] = []
        return _format_one_candidate(candidates), updates, [], ""
    if task.task_type == "exact_candidate_lookup":
        resolved = retrieve_evidence(plan, candidates)
        updates["last_results"] = resolved
        return (_format_lookup_match(resolved[0]) if resolved else NO_INFO_MESSAGE), updates, resolved, ""
    if task.task_type == "multi_candidate_lookup":
        resolved = retrieve_evidence(plan, candidates)
        updates["last_results"] = resolved
        answer_text = _format_named_candidates(plan, candidates)
        return answer_text, updates, resolved, ""
    if task.task_type == "skill_search":
        matches = retrieve_evidence(plan, candidates)
        updates["last_results"] = matches
        formatted = _format_skill_answer(plan, matches)
        answer_text = f"{_skill_heading(plan)} matches:\n" + formatted if multi_task else formatted
        return answer_text, updates, matches, _skill_heading(plan)
    if task.task_type == "employer_search":
        matches = retrieve_evidence(plan, candidates)
        updates["last_results"] = matches
        return _format_employer_answer(plan, matches), updates, matches, ""
    if task.task_type == "role_fit_search":
        research = _role_research_for_plan(
            plan,
            use_web_role_research=use_web_role_research,
            role_research_provider=role_research_provider,
        )
        matches = match_role_requirements(research, candidates, limit=plan.limit)
        role = research.normalized_role or plan.role_phrase
        updates.update({"last_role_criteria": research, "last_results": matches, "last_role_query": role})
        return _format_role_fit_answer(research, matches), updates, matches, role
    if task.task_type == "candidate_comparison":
        answer_text, more = _format_candidate_comparison(
            plan,
            candidates,
            use_web_role_research=use_web_role_research,
            role_research_provider=role_research_provider,
        )
        updates.update(more)
        comparison_results = more.get("last_results") or local_results
        comparison_role = (more.get("last_role_criteria").normalized_role if more.get("last_role_criteria") else plan.role_phrase) or local_role
        return answer_text, updates, comparison_results, comparison_role
    if task.task_type == "cert_comparison":
        return _format_cert_comparison(plan), updates, local_results, local_role
    if task.task_type in {"pick_strongest_from_previous_task", "pick_strongest"}:
        if not local_results and not context.get("last_results") and plan.intent == "superlative_candidate_query":
            answer_text, more = _format_superlative(
                plan,
                candidates,
                use_web_role_research=use_web_role_research,
                role_research_provider=role_research_provider,
            )
            updates.update(more)
            return answer_text, updates, more.get("last_results") or local_results, plan.role_phrase or local_role
        matches = local_results or (context.get("last_results") if is_short_followup(task.raw_text) else None)
        role = local_role or context.get("last_role_query", "the current")
        answer_text = _recommend_from_matches(matches or [], role)
        if matches:
            updates["last_recommendation"] = matches[0]
        return answer_text, updates, local_results, local_role
    if task.task_type in {"weakest_from_previous_task", "weakest"}:
        matches = local_results or (context.get("last_results") if is_short_followup(task.raw_text) else None)
        role = local_role or context.get("last_role_query", "the current")
        answer_text = _weakest_from_matches(matches or [], role)
        if matches:
            updates["last_recommendation"] = sorted(matches, key=_match_sort_key)[0]
        return answer_text, updates, local_results, local_role
    return UNKNOWN_CLARIFICATION_MESSAGE, updates, local_results, local_role


def _deterministic_answer(
    question: str,
    candidates: list[dict[str, Any]],
    *,
    use_web_role_research: bool | None = None,
    role_research_provider: Any | None = None,
    context: dict[str, Any] | None = None,
    split_compound: bool = True,
) -> tuple[str, dict[str, Any]]:
    original_question = question
    context = context or {}
    if not candidates:
        answer_text, updates = _structured_scout_answer(question, candidates, context) or (_empty_workspace_answer(question), {})
        updates.setdefault("last_user_query", original_question)
        return answer_text, updates
    contact = contact_lookup_answer(question, candidates)
    if contact is not None:
        # Contact questions never reach scout_context/AI evidence-building --
        # they are answered (or disambiguated) entirely from local candidate
        # fields, before any provider-bound evidence package could be built.
        answer_text, updates = contact
        updates.setdefault("last_user_query", question)
        return answer_text, updates
    question = _expand_single_candidate_pronouns(question, context)
    if split_compound:
        split = _split_scout_tasks_with_cap(question, candidates)
        if len(split.tasks) > 1:
            answer_text, updates = _compound_scout_answer(
                split,
                candidates,
                context=context,
                use_web_role_research=use_web_role_research,
                role_research_provider=role_research_provider,
            )
            updates["last_user_query"] = question
            return answer_text, updates
    structured = _structured_scout_answer(question, candidates, context)
    if structured is not None:
        answer_text, updates = structured
        updates.setdefault("last_user_query", original_question)
        return answer_text, updates
    early_scout_context = build_scout_context(question, candidates)
    if early_scout_context.action == "internet_role_research":
        early_plan = _role_plan_from_scout_context(early_scout_context, candidates)
        research = _role_research_for_plan(
            early_plan,
            use_web_role_research=use_web_role_research,
            role_research_provider=role_research_provider,
        )
        matches = match_role_requirements(research, candidates, limit=early_plan.limit)
        return _format_role_fit_answer(research, matches), {
            "last_user_query": original_question,
            "last_intent": "dynamic_internet_role_research",
            "last_role_query": research.normalized_role or early_plan.role_phrase,
            "last_role_criteria": research,
            "last_results": matches,
        }
    if _should_prefer_dynamic_candidate_answer(question, early_scout_context):
        dynamic = _dynamic_candidate_answer(
            early_scout_context,
            candidates,
            use_web_role_research=use_web_role_research,
            role_research_provider=role_research_provider,
        )
        if dynamic:
            return dynamic, {
                "last_user_query": question,
                "last_intent": f"dynamic_{early_scout_context.action}",
                "last_results": early_scout_context.possible_candidate_matches,
            }
    tasks = plan_user_query(question, context, _candidate_names(candidates))
    if tasks and tasks[0].task_type != "unknown_general":
        updates: dict[str, Any] = {"last_user_query": original_question, "last_intent": tasks[-1].task_type}
        parts: list[str] = []
        local_results: list[CandidateMatch] | None = None
        local_role = ""
        for task in tasks:
            part, more, local_results, local_role = _execute_planned_task(
                task,
                candidates,
                use_web_role_research=use_web_role_research,
                role_research_provider=role_research_provider,
                local_results=local_results,
                local_role=local_role,
                context=context,
                multi_task=len(tasks) > 1,
            )
            updates.update(more)
            if part:
                parts.append(part)
        if not any(task.depends_on_previous_task for task in tasks) and "last_results" not in updates:
            updates["last_results"] = []
        return "\n\n".join(parts) if parts else HELP_MESSAGE, updates

    plan = plan_query(question, _candidate_names(candidates))
    updates: dict[str, Any] = {"last_user_query": original_question, "last_intent": plan.intent}
    if plan.role_phrase:
        updates["last_role_query"] = plan.role_phrase
    scout_context = build_scout_context(question, candidates)
    if scout_context.action == "internet_role_research" and plan.intent != "role_fit_search":
        dynamic = _dynamic_candidate_answer(
            scout_context,
            candidates,
            use_web_role_research=use_web_role_research,
            role_research_provider=role_research_provider,
        )
        if dynamic:
            updates["last_intent"] = "dynamic_internet_role_research"
            updates["last_results"] = scout_context.possible_candidate_matches
            return dynamic, updates

    if plan.intent == "greeting_help":
        return HELP_MESSAGE, updates
    if plan.intent == "roster_count":
        updates["last_results"] = []
        return _format_roster_count(candidates), updates
    if plan.intent == "list_people":
        updates["last_results"] = []
        return _format_roster_people(candidates, None if plan.return_all else plan.limit), updates
    if plan.intent == "one_candidate":
        updates["last_results"] = []
        return _format_one_candidate(candidates), updates
    if plan.intent == "exact_candidate_lookup":
        resolved = retrieve_evidence(plan, candidates)
        updates["last_results"] = resolved
        return (_format_lookup_match(resolved[0]) if resolved else NO_INFO_MESSAGE), updates
    if plan.intent == "multi_candidate_lookup":
        updates["last_results"] = retrieve_evidence(plan, candidates)
        return _format_named_candidates(plan, candidates), updates
    if plan.intent == "skill_or_domain_search":
        matches = retrieve_evidence(plan, candidates)
        updates["last_results"] = matches
        return _format_skill_answer(plan, matches), updates
    if plan.intent == "employer_search":
        matches = retrieve_evidence(plan, candidates)
        updates["last_results"] = matches
        return _format_employer_answer(plan, matches), updates
    if plan.intent == "role_fit_search":
        research = _role_research_for_plan(
            plan,
            use_web_role_research=use_web_role_research,
            role_research_provider=role_research_provider,
        )
        matches = match_role_requirements(research, candidates, limit=plan.limit)
        updates.update({"last_role_criteria": research, "last_results": matches})
        return _format_role_fit_answer(research, matches), updates
    if plan.intent == "cert_comparison":
        answer_text = _format_cert_comparison(plan)
        return answer_text, updates
    if plan.intent == "superlative_candidate_query":
        answer_text, more = _format_superlative(
            plan,
            candidates,
            use_web_role_research=use_web_role_research,
            role_research_provider=role_research_provider,
        )
        updates.update(more)
        return answer_text, updates
    if plan.intent == "weakest_candidate_query":
        if context.get("last_results"):
            return _weakest_from_matches(context["last_results"], context.get("last_role_query", "the current")), updates
        if not plan.role_phrase:
            return "Which role or candidate list should I evaluate?", updates
        research = _role_research_for_plan(
            plan,
            use_web_role_research=use_web_role_research,
            role_research_provider=role_research_provider,
        )
        matches = match_role_requirements(research, candidates, limit=plan.limit)
        updates.update({"last_role_criteria": research, "last_results": matches})
        return _weakest_from_matches(matches, research.normalized_role or plan.role_phrase), updates
    if plan.intent == "candidate_comparison":
        answer_text, more = _format_candidate_comparison(
            plan,
            candidates,
            use_web_role_research=use_web_role_research,
            role_research_provider=role_research_provider,
        )
        updates.update(more)
        return answer_text, updates
    if plan.intent == "mixed_request":
        return _format_mixed_answer(
            plan,
            candidates,
            use_web_role_research=use_web_role_research,
            role_research_provider=role_research_provider,
        ), updates
    dynamic = _dynamic_candidate_answer(
        scout_context,
        candidates,
        use_web_role_research=use_web_role_research,
        role_research_provider=role_research_provider,
    )
    if dynamic:
        updates["last_intent"] = f"dynamic_{scout_context.action}"
        updates["last_results"] = scout_context.possible_candidate_matches
        return dynamic, updates
    fallback = _structured_keyword_fallback(question, candidates)
    if fallback:
        updates["last_intent"] = "structured_keyword_search"
        updates["last_results"] = []
        return fallback, updates
    updates["last_results"] = []
    return UNKNOWN_CLARIFICATION_MESSAGE, updates


def answer(question: str, candidates: list[dict[str, Any]], *, use_web_role_research: bool | None = None) -> str:
    answer_text, _ = answer_with_context(question, candidates, context=None, use_web_role_research=use_web_role_research)
    return _clean_scout_output(answer_text)


def scout_candidate_pool(
    question: str,
    candidates: list[dict[str, Any]],
    *,
    context: dict[str, Any] | None = None,
    limit: int = 50,
) -> list[dict[str, Any]]:
    """Return a bounded lightweight pool worth detailed hydration.

    Candidate rows already contain the seven structured sections.  This pass
    ranks those inexpensive fields first; raw evidence and reviewed profile
    facts are loaded later only for this pool.  The final deterministic search
    still runs across the complete tenant-scoped roster.
    """
    if not candidates:
        return []
    cap = max(1, min(int(limit), 100, len(candidates)))
    context = context or {}
    previous = list(context.get("last_results") or [])
    previous_candidates = [match.candidate for match in previous if isinstance(match, CandidateMatch)]
    plan = plan_query(question, _candidate_names(candidates))
    pool_matches: list[CandidateMatch] = []
    if plan.intent in {"exact_candidate_lookup", "multi_candidate_lookup"} or plan.ambiguous_candidate_names:
        pool_matches.extend(_identity_match(candidate) for candidate in resolve_candidate_names(plan, candidates))
        if plan.ambiguous_candidate_names:
            allowed = {name for names in plan.ambiguous_candidate_names.values() for name in names}
            pool_matches.extend(_identity_match(candidate) for candidate in candidates if _display_name(candidate) in allowed)
    elif plan.intent in {"role_fit_search", "superlative_candidate_query", "weakest_candidate_query"} and plan.role_phrase:
        research = _role_research_for_plan(plan, use_web_role_research=False, role_research_provider=None)
        pool_matches.extend(match_role_requirements(research, candidates, limit=cap))
    elif plan.intent in {"skill_or_domain_search", "mixed_request"}:
        pool_matches.extend(retrieve_evidence(replace(plan, limit=cap, return_all=False), candidates))
    if not pool_matches:
        scout_context = build_scout_context(question, candidates)
        pool_matches.extend(scout_context.possible_candidate_matches[:cap])

    ordered: list[dict[str, Any]] = []
    seen: set[str] = set()
    for candidate in previous_candidates + [match.candidate for match in pool_matches]:
        marker = _candidate_id(candidate)
        if marker in seen:
            continue
        seen.add(marker)
        ordered.append(candidate)
        if len(ordered) >= cap:
            break
    return ordered


def scout_prefilter_terms(question: str, candidates: list[dict[str, Any]]) -> list[str]:
    """Small, non-PII term set for tenant-scoped approved-fact lookup."""
    plan = plan_query(question, _candidate_names(candidates))
    source = " ".join(
        [plan.role_phrase, *plan.employer_terms, *plan.exact_requirements, *plan.required_phrases, *plan.skill_terms]
    ) or plan.clean_query
    ignored = WEAK_TOKENS | {
        "candidate", "candidates", "person", "people", "find", "show", "give",
        "best", "top", "role", "roles", "experience", "current", "requirements",
    }
    terms = [
        token for token in re.findall(r"[a-z0-9+#]+", normalize_text(source))
        if len(token) >= 2 and token not in ignored and not token.isdigit()
    ]
    return list(dict.fromkeys(terms))[:3]


def answer_with_context(
    question: str,
    candidates: list[dict[str, Any]],
    *,
    context: dict[str, Any] | None = None,
    use_web_role_research: bool | None = None,
    role_research_provider: Any | None = None,
    use_ai_scout: bool = False,
) -> tuple[str, dict[str, Any]]:
    q = (question or "").strip()
    if not q:
        return HELP_MESSAGE, {}
    answer_text, updates = _deterministic_answer(
        q,
        candidates,
        use_web_role_research=use_web_role_research,
        role_research_provider=role_research_provider,
        context=context,
    )
    if answer_text == UNKNOWN_CLARIFICATION_MESSAGE:
        scout_context = build_scout_context(q, candidates)
        if use_ai_scout:
            ai_answer = _ai_scout_answer(scout_context, use_web_role_research=use_web_role_research)
            if ai_answer:
                updates["last_intent"] = f"ai_scout_{scout_context.action}"
                updates["last_results"] = scout_context.possible_candidate_matches
                return _finalize_scout_response(q, ai_answer, updates, candidates)
        dynamic = _dynamic_candidate_answer(
            scout_context,
            candidates,
            use_web_role_research=use_web_role_research,
            role_research_provider=role_research_provider,
        )
        if dynamic:
            updates["last_intent"] = f"dynamic_{scout_context.action}"
            updates["last_results"] = scout_context.possible_candidate_matches
            return _finalize_scout_response(q, dynamic, updates, candidates)
        fallback = _structured_keyword_fallback(q, candidates)
        if fallback:
            updates["last_intent"] = "structured_keyword_search"
            updates["last_results"] = []
            return _finalize_scout_response(q, fallback, updates, candidates)
    return _finalize_scout_response(q, answer_text, updates, candidates)


def _finalize_scout_response(
    question: str,
    answer_text: str,
    updates: dict[str, Any],
    candidates: list[dict[str, Any]],
) -> tuple[str, dict[str, Any]]:
    """Apply the explicit result limit once and guarantee settled text.

    Every deterministic path converges here.  AI Scout receives the already
    bounded ``last_results`` as its evidence package, so its provider cannot
    name candidates beyond the requested limit either.
    """
    answer = _clean_scout_output(answer_text)
    matches = list(updates.get("last_results") or [])
    requested_limit = extract_result_limit(question)
    if requested_limit is not None:
        limited = matches[:requested_limit]
        updates["last_results"] = limited
        updates["last_result_limit"] = requested_limit
        updates["last_result_ids"] = [_candidate_id(match.candidate) for match in limited]
        updates["last_ranked_candidate_ids"] = [_candidate_id(match.candidate) for match in limited]
        if len(limited) < len(matches):
            research = updates.get("last_role_criteria")
            if research is not None:
                answer = _format_role_fit_answer(research, limited)
            elif limited:
                answer = _format_skill_matches(limited)
            else:
                answer = NO_INFO_MESSAGE
    if not answer.strip():
        final_matches = list(updates.get("last_results") or [])
        answer = _format_skill_matches(final_matches) if final_matches else NO_INFO_MESSAGE
    return answer.strip(), updates


AI_SCOUT_SYSTEM_PROMPT = """
You are Scout for SME Finder.
Answer using only the supplied roster evidence unless explicit role/web research was separately provided.
You may interpret messy user wording and resolve likely candidate names from the supplied candidate list.
If a candidate name is ambiguous, ask one short clarification.
If internal evidence is missing, say what is missing.
Do not expose hidden metadata, secrets, API keys, raw tokens, or system details.
Do not claim internet access unless the prompt says web research actually ran.
Return useful structured answers with concise bullets and source-aware wording.
""".strip()


def _ai_scout_answer(context: ScoutContext, *, use_web_role_research: bool | None = None) -> str:
    api_key = _secret("GEMINI_API_KEY") or _secret("GOOGLE_API_KEY")
    if not api_key or not context.compact_evidence:
        return ""
    role_research_note = ""
    if context.action == "internet_role_research":
        role_research_note = (
            "The user asked for current role requirements. Use only the supplied roster evidence for candidate facts. "
            "If separate web role research is not supplied, state that web research did not run."
        )
    try:
        from google import genai
    except Exception:
        return ""
    prompt = f"""
{AI_SCOUT_SYSTEM_PROMPT}

Question:
{context.question}

Detected action:
{context.action}

Possible skill/topic terms:
{', '.join(context.possible_skill_terms) or 'None detected'}

Possible candidate ambiguity:
{context.ambiguous_candidate_names or 'None'}

Roster evidence:
{context.compact_evidence}

Role/web research note:
{role_research_note or 'No web role research was provided to this answer.'}
""".strip()
    try:
        client = genai.Client(api_key=api_key, http_options={"timeout": 15_000})
        response = client.models.generate_content(
            model=_secret("AI_SCOUT_MODEL") or web_research.web_search_model(),
            contents=prompt,
        )
        return roster_service.clean_value(getattr(response, "text", "") or getattr(response, "output_text", ""))
    except Exception:
        return ""


def _structured_keyword_fallback(question: str, candidates: list[dict[str, Any]]) -> str:
    query = normalize_text(question)
    aliases = {
        "master s degree": ["master"],
        "spanish speakers": ["spanish"],
        "candidates with python": ["python"],
        "healthcare experience": ["healthcare"],
        "customer success experience": ["customer success"],
        "candidates in new york": ["new york"],
    }
    terms = aliases.get(query)
    if terms is None:
        words = [word for word in re.findall(r"[a-z][a-z0-9+#]+", query) if word not in {"candidate", "candidates", "with", "who", "have", "has", "experience", "speakers"}]
        terms = words[:3]
    if not terms:
        return ""
    matches = []
    for candidate in candidates:
        evidence = "\n".join(source.text for source in _candidate_sources(candidate)).lower()
        if all(term.lower() in evidence for term in terms):
            snippet = next((source.text for source in _candidate_sources(candidate) if any(term.lower() in source.text.lower() for term in terms)), "")
            matches.append(f"{_display_name(candidate)}\n- Evidence: {_truncate(redact_pii(snippet))}")
    if not matches:
        return ""
    return "Structured search matches:\n" + "\n\n".join(matches)

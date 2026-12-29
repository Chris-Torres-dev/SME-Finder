from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from typing import Any

from rapidfuzz import fuzz

import roster_service
import skill_taxonomy


INTENTS = {
    "greeting_help",
    "roster_count",
    "list_people",
    "one_candidate",
    "exact_candidate_lookup",
    "multi_candidate_lookup",
    "skill_or_domain_search",
    "employer_search",
    "role_fit_search",
    "cert_comparison",
    "superlative_candidate_query",
    "weakest_candidate_query",
    "candidate_comparison",
    "candidate_not_found",
    "mixed_request",
    "unknown_general",
}

WEAK_TOKENS = {
    "a",
    "an",
    "and",
    "candidate",
    "candidates",
    "database",
    "experience",
    "find",
    "file",
    "has",
    "have",
    "hello",
    "hi",
    "name",
    "or",
    "part",
    "person",
    "please",
    "ppl",
    "people",
    "roster",
    "show",
    "someone",
    "the",
    "who",
    "with",
    "worked",
    "used",
    "uses",
    "yo",
}

FILLER_PHRASES = (
    "candidate who",
    "candidates who",
    "someone who",
    "looking for",
    "name one person",
    "could you",
    "can you",
    "find me",
    "show me",
    "i need",
    "please",
    "hello",
    "hey",
    "hi",
    "yo",
    "good morning",
    "good afternoon",
    "good evening",
    "find",
    "show",
)

SPELLING_NORMALIZATIONS = {
    "abt": "about",
    "analisis": "analysis",
    "engenering": "engineering",
    "enginering": "engineering",
    "engeneering": "engineering",
    "pyhton": "python",
    "softwere": "software",
    "somone": "someone",
}

NICKNAME_ALIASES = {
    "chris": "christopher",
}

PHRASE_ALIASES = (
    ("21 CFR Part 11", ("21 cfr part 11", "21cfr part 11")),
    ("CFR Part 11", ("cfr part 11",)),
    ("Part 11", ("part 11", "part11")),
    ("Veeva Vault", ("veeva vault",)),
    ("machine learning", ("machine learning",)),
    ("artificial intelligence", ("artificial intelligence",)),
    ("data analysis", ("data analysis",)),
    ("life sciences", ("life sciences",)),
    ("project management", ("project management",)),
    ("GDPR", ("gdpr",)),
    ("HIPAA", ("hipaa",)),
    ("OSHA", ("osha",)),
    ("Veeva", ("veeva",)),
    ("validation", ("validation",)),
    ("compliance", ("compliance",)),
    ("Python", ("python",)),
    ("SQL", ("sql",)),
    ("cybersecurity", ("cybersecurity", "cyber security")),
    ("AI", ("ai",)),
    ("healthcare", ("healthcare", "health care")),
    ("pharma", ("pharma",)),
    ("leadership", ("leadership",)),
    ("cloud", ("cloud",)),
    ("AWS", ("aws",)),
    ("Azure", ("azure",)),
    ("GCP", ("gcp",)),
    ("Linux", ("linux",)),
    ("Ubuntu", ("ubuntu",)),
)

EXACT_TERM_ALIASES = tuple((canonical, aliases) for canonical, aliases in skill_taxonomy.EXACT_TERMS.items())


@dataclass
class QueryPlan:
    raw_query: str
    clean_query: str
    intent: str = "unknown_general"
    candidate_names: list[str] = field(default_factory=list)
    exact_requirements: list[str] = field(default_factory=list)
    broad_domains: list[str] = field(default_factory=list)
    soft_preferences: list[str] = field(default_factory=list)
    named_candidates: list[str] = field(default_factory=list)
    ambiguous_candidate_names: dict[str, list[str]] = field(default_factory=dict)
    requested_candidate_names: list[str] = field(default_factory=list)
    skill_terms: list[str] = field(default_factory=list)
    required_phrases: list[str] = field(default_factory=list)
    optional_terms: list[str] = field(default_factory=list)
    exclude_terms: list[str] = field(default_factory=list)
    excluded_terms: list[str] = field(default_factory=list)
    match_operator: str = "and"
    return_all: bool = False
    limit: int = 5
    needs_evidence: bool = True
    actions: list[str] = field(default_factory=list)
    role_phrase: str = ""
    job_description: str = ""
    cert_names: list[str] = field(default_factory=list)
    employer_terms: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class PlannedTask:
    task_type: str
    raw_text: str
    depends_on_previous_task: bool = False
    target_role: str | None = None
    target_candidates: list[str] = field(default_factory=list)
    target_skill: str | None = None
    limit: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def normalize_text(text: str) -> str:
    return roster_service.normalize_name(text)


def _normalize_common_spellings(text: str) -> str:
    normalized = roster_service.clean_value(text)
    for misspelling, correction in SPELLING_NORMALIZATIONS.items():
        normalized = re.sub(rf"\b{re.escape(misspelling)}\b", correction, normalized, flags=re.IGNORECASE)
    return normalized


def _dedupe(items: list[str]) -> list[str]:
    return list(dict.fromkeys(item for item in items if item))


def _strip_filler(normalized_query: str) -> str:
    cleaned = f" {normalized_query} "
    for phrase in sorted(FILLER_PHRASES, key=len, reverse=True):
        cleaned = re.sub(rf"\b{re.escape(phrase)}\b", " ", cleaned)
    cleaned = re.sub(r"\b(who has|who have|who|has|have|speaks|knows|uses|used|worked|with|experience|experienced|in|for|and|or)\b", " ", cleaned)
    return re.sub(r"\s+", " ", cleaned).strip()


EVIDENCE_REQUEST_SUFFIXES = (
    r"(?:,\s*)?and\s+what\s+evidence\s+supports\s+the\s+match",
    r"(?:,\s*)?and\s+cite\s+evidence",
    r"(?:,\s*)?with\s+evidence",
    r"(?:,\s*)?and\s+why",
)


def _strip_evidence_request_suffix(text: str) -> str:
    cleaned = roster_service.clean_value(text)
    previous = None
    while cleaned and cleaned != previous:
        previous = cleaned
        for suffix in EVIDENCE_REQUEST_SUFFIXES:
            cleaned = re.sub(rf"\s*{suffix}\s*[?.!]*\s*$", "", cleaned, flags=re.IGNORECASE)
            cleaned = cleaned.strip(" ,?.;:")
    return roster_service.clean_value(cleaned)


def _known_candidate_mentions(raw_query: str, candidate_names: list[str]) -> list[str]:
    normalized_query = normalize_text(raw_query)
    mentions: list[tuple[int, int, str]] = []
    seen: set[str] = set()
    for name in candidate_names:
        clean_name = roster_service.clean_value(name)
        normalized_name = normalize_text(clean_name)
        if not clean_name or len(normalized_name.split()) < 2:
            continue
        match = re.search(rf"\b{re.escape(normalized_name)}\b", normalized_query)
        if match and normalized_name not in seen:
            seen.add(normalized_name)
            mentions.append((match.start(), -len(normalized_name), clean_name))
    mentions.sort(key=lambda item: (item[0], item[1]))
    return [name for _, _, name in mentions]


def _lookup_name_chunks(raw_query: str) -> list[str]:
    # A result-count request is a search instruction, not a person's name.
    # Keep this generic so ordinary role/category nouns after ``find`` never
    # become a false candidate lookup (for example, ``find 3 founders``).
    if re.match(
        r"^\s*(?:find|show|give)(?:\s+me)?(?:\s+the)?\s+(?:top\s+)?(?:[1-5]|one|two|three|four|five)\b",
        raw_query,
        flags=re.IGNORECASE,
    ):
        return []
    match = re.search(
        r"\b(?:"
        r"do\s+you\s+know\s+who\s+is|who\s+is|who's|find|show|lookup|look\s+up|pull\s+up|"
        r"tell\s+me\s+about|give\s+me\s+details\s+about|give\s+details\s+about|"
        r"show\s+me\s+the\s+profile\s+for|show\s+the\s+profile\s+for|show\s+me\s+profile\s+for|show\s+profile\s+for|"
        r"what\s+do\s+we\s+know\s+about"
        r")\s+(?P<names>.+)",
        raw_query,
        flags=re.IGNORECASE,
    )
    if not match:
        match = re.search(
            r"\bwhat\s+is\s+(?P<names>.+?)(?:['’]s|\s+is)?\s+background\b",
            raw_query,
            flags=re.IGNORECASE,
        )
    if not match:
        return []
    text = re.split(r"[?.!]", match.group("names"), maxsplit=1)[0]
    text = re.sub(r"\b(?:in|from)\s+(?:the\s+)?(?:roster|database|file)\b.*$", "", text, flags=re.IGNORECASE)
    text = re.sub(r"(?:['’]s)?\s+(?:background|profile|details)\b.*$", "", text, flags=re.IGNORECASE)
    chunks = re.split(r"\s+(?:and|or)\s+|,", text, flags=re.IGNORECASE)
    return [roster_service.clean_value(chunk.strip(" .,:;-")) for chunk in chunks if roster_service.clean_value(chunk.strip(" .,:;-"))]


def _credible_person_name_request(raw_query: str, requested_chunks: list[str]) -> bool:
    """Require person-like syntax before returning ``candidate_not_found``.

    Known full/first names are resolved separately against the roster.  This
    guard is only for unresolved text, where treating arbitrary role nouns as
    people is unsafe and prevents the normal search/taxonomy paths from running.
    """
    if not requested_chunks:
        return False
    if re.match(
        r"^\s*(?:find|show|give)(?:\s+me)?(?:\s+the)?\s+(?:top\s+)?(?:[1-5]|one|two|three|four|five)\b",
        raw_query,
        flags=re.IGNORECASE,
    ):
        return False
    generic_words = {
        "candidate", "candidates", "person", "people", "founder", "founders",
        "investor", "investors", "leader", "leaders", "ceo", "ceos", "experience",
        "startup", "enterprise", "testbed", "role", "roles", "company", "companies",
    }
    for chunk in requested_chunks:
        clean = roster_service.clean_value(chunk)
        words = re.findall(r"[A-Za-z][A-Za-z'’-]*", clean)
        if not words or len(words) > 5:
            continue
        if len(words) >= 2 and all(word[:1].isupper() for word in words):
            return True
        if any(word.casefold() in generic_words for word in words):
            continue
        if all(word[:1].isupper() for word in words):
            return True
    return False


def _is_direct_candidate_lookup_query(raw_query: str) -> bool:
    return bool(re.match(
        r"^\s*(?:who\s+is|who's|find|show|lookup|look\s+up|pull\s+up|tell\s+me\s+about|what\s+do\s+we\s+know\s+about)\b",
        raw_query,
        flags=re.IGNORECASE,
    ))


def _candidate_token_parts(name: str) -> tuple[str, str, list[str]]:
    parts = normalize_text(name).split()
    first = parts[0] if parts else ""
    last = parts[-1] if len(parts) > 1 else ""
    return first, last, parts


def _resolve_candidate_chunk(chunk: str, candidate_names: list[str]) -> tuple[str | None, list[str]]:
    chunk_norm = normalize_text(chunk)
    if not chunk_norm:
        return None, []
    chunk_alias = NICKNAME_ALIASES.get(chunk_norm, chunk_norm)
    exact_full = [name for name in candidate_names if normalize_text(name) == chunk_norm]
    if len(exact_full) == 1:
        return exact_full[0], []

    token_matches = []
    for name in candidate_names:
        first, last, _ = _candidate_token_parts(name)
        if chunk_alias and (chunk_alias == first or chunk_alias == last):
            token_matches.append(name)
    token_matches = _dedupe(token_matches)
    if len(token_matches) == 1:
        return token_matches[0], []
    if len(token_matches) > 1:
        return None, token_matches

    # A roster may contain a longer formal first name while users naturally
    # address the person by an uncommon leading form. Keep this conservative:
    # only a single name token of at least four characters may prefix-match a
    # first name, and ambiguity is surfaced instead of choosing arbitrarily.
    if len(chunk_alias) >= 4 and len(chunk_alias.split()) == 1:
        prefix_matches = _dedupe(
            name
            for name in candidate_names
            if _candidate_token_parts(name)[0].startswith(chunk_alias)
        )
        if len(prefix_matches) == 1:
            return prefix_matches[0], []
        if len(prefix_matches) > 1:
            return None, prefix_matches

    if len(chunk_norm.split()) >= 2:
        scored = sorted(
            ((max(fuzz.token_set_ratio(chunk_norm, normalize_text(name)), fuzz.token_sort_ratio(chunk_norm, normalize_text(name))), name) for name in candidate_names),
            reverse=True,
        )
        if scored and scored[0][0] >= 92 and (len(scored) == 1 or scored[0][0] - scored[1][0] >= 8):
            return scored[0][1], []
        close = [name for score, name in scored if score >= 84]
        if len(close) > 1:
            return None, close[:5]
    return None, []


def _candidate_name_resolution(raw_query: str, candidate_names: list[str]) -> tuple[list[str], dict[str, list[str]]]:
    names = _known_candidate_mentions(raw_query, candidate_names)
    ambiguities: dict[str, list[str]] = {}
    for chunk in _lookup_name_chunks(raw_query):
        resolved, ambiguous = _resolve_candidate_chunk(chunk, candidate_names)
        if resolved:
            names.append(resolved)
        elif ambiguous:
            ambiguities[roster_service.clean_value(chunk)] = ambiguous
    return _dedupe(names), ambiguities


def _extract_known_phrases(normalized_query: str) -> tuple[list[str], list[str]]:
    required: list[str] = []
    skills: list[str] = []
    for canonical, aliases in PHRASE_ALIASES:
        if any(re.search(rf"\b{re.escape(alias)}\b", normalized_query) for alias in aliases):
            if canonical in {"21 CFR Part 11", "CFR Part 11", "Part 11"} or " " in canonical:
                required.append(canonical)
            else:
                skills.append(canonical)
    if "21 CFR Part 11" in required:
        required = [p for p in required if p not in {"CFR Part 11", "Part 11"}]
    elif "CFR Part 11" in required:
        required = [p for p in required if p != "Part 11"]
    return _dedupe(required), _dedupe(skills)


def _extract_exact_requirements(normalized_query: str) -> list[str]:
    exact: list[str] = []
    for canonical, aliases in EXACT_TERM_ALIASES:
        for alias in aliases:
            alias_norm = normalize_text(alias)
            if alias_norm and re.search(rf"\b{re.escape(alias_norm)}\b", normalized_query):
                exact.append(canonical)
                break
    return _dedupe(exact)


def _extract_broad_domains(normalized_query: str) -> list[str]:
    domains: list[str] = []
    for key, domain in skill_taxonomy.BROAD_DOMAINS.items():
        if any(re.search(rf"\b{re.escape(normalize_text(alias))}\b", normalized_query) for alias in domain.aliases):
            domains.append(key)
    if re.search(r"\btechnical background\b|\bsomeone technical\b|\btechnical\b", normalized_query):
        domains.append("software_engineering")
    return _dedupe(domains)


def _extract_soft_preferences(normalized_query: str) -> list[str]:
    return [term for term in skill_taxonomy.SOFT_PREFERENCE_TERMS if term in normalized_query]


def _clean_natural_skill_requirement(requirement: str) -> str:
    cleaned = _strip_evidence_request_suffix(requirement)
    cleaned = re.sub(r"\b(?:experience|background|skill|skills|knowledge)\b\s*$", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"^(?:a|an|the)\s+", "", cleaned.strip(), flags=re.IGNORECASE)
    cleaned = cleaned.strip(" ,?.;:")
    return re.sub(r"\s+", " ", cleaned).strip()


def _extract_natural_skill_requirement(raw_query: str) -> str:
    raw = _strip_evidence_request_suffix(raw_query)
    patterns = (
        r"\bwho\s+speaks\s+(?P<requirement>.+?)\s*[?.!]*$",
        r"\bwho\s+knows\s+(?P<requirement>.+?)\s*[?.!]*$",
        r"\bwho\s+has\s+(?P<requirement>.+?)\s+experience\s*[?.!]*$",
        r"\bwho\s+uses\s+(?P<requirement>.+?)\s*[?.!]*$",
        r"\bwho\s+used\s+(?P<requirement>.+?)\s*[?.!]*$",
        r"\bwho\s+worked\s+with\s+(?P<requirement>.+?)\s*[?.!]*$",
        r"\bwho\s+works?\s+(?:at|for)\s+(?P<requirement>.+?)\s*[?.!]*$",
        r"\bfind\s+candidates?\s+with\s+(?P<requirement>.+?)\s*[?.!]*$",
    )
    for pattern in patterns:
        match = re.search(pattern, raw, flags=re.IGNORECASE)
        if match:
            requirement = _clean_natural_skill_requirement(match.group("requirement"))
            if requirement and not re.search(r"\b(?:candidate|candidates|person|people|someone)\b", normalize_text(requirement)):
                return requirement
    return ""


def _match_operator(normalized_query: str) -> str:
    if re.search(r"\bor\b", normalized_query) and not re.search(r"\band\b", normalized_query):
        return "or"
    return "and"


def _optional_terms(clean_query: str, required_phrases: list[str], skill_terms: list[str]) -> list[str]:
    remove = clean_query
    for phrase in required_phrases + skill_terms:
        remove = re.sub(rf"\b{re.escape(normalize_text(phrase))}\b", " ", remove)
    terms = []
    for token in re.findall(r"[a-z0-9+#.]+", remove.lower()):
        token = token.strip(".")
        if len(token) < 2 or token in WEAK_TOKENS or token.isdigit():
            continue
        terms.append(token)
    return _dedupe(terms)


def _asks_for_all(normalized_query: str) -> bool:
    return bool(re.search(r"\b(all|every|everyone|complete list)\b", normalized_query))


def _asks_count(normalized_query: str) -> bool:
    return bool(
        re.search(r"\bhow many\b", normalized_query)
        or re.search(r"\bcount(?:\s+(?:the|all))?\s+(?:people|ppl|candidates|candidate|rows|roster)\b", normalized_query)
        or re.search(r"\b(?:people|ppl|candidates|candidate|rows)\s+count\b", normalized_query)
    )


def _asks_list_people(normalized_query: str) -> bool:
    words = set(normalized_query.split())
    if re.search(r"\bwho\s+(?:all\s+)?(?:is|are)\s+(?:in|there|on)\b", normalized_query):
        return True
    if re.search(r"\bwho\s+do\s+we\s+have\b", normalized_query):
        return True
    if re.search(r"\bshow\s+(?:the\s+)?roster\b", normalized_query):
        return True
    if re.search(r"\ball\s+(?:people|ppl|candidates|candidate|names)\b", normalized_query):
        return True
    if re.search(r"\bname\s+all\s+(?:people|ppl|candidates|candidate)\b", normalized_query):
        return True
    if re.search(r"\blist\s+(?:all\s+)?(?:people|ppl|candidates|candidate|candidate names|names)\b", normalized_query):
        return True
    if re.search(r"\blist\s+\d{1,2}\s+(?:people|ppl|candidates|candidate|names)\b", normalized_query):
        return True
    if re.search(r"\bshow\s+(?:all\s+|everyone|everybody)\b", normalized_query):
        return True
    if normalized_query in {
        "list everyone",
        "show everyone",
        "all candidates",
        "who is in the database",
        "who is in the file",
        "who is in the roster",
        "who is in database",
        "who is in file",
        "who is in roster",
    }:
        return True
    return "list" in words and "candidate" in words and "name" in words


def _extract_limit(normalized_query: str) -> int | None:
    number_words = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5}
    number_pattern = r"(?P<count>[1-5]|one|two|three|four|five)"
    patterns = (
        rf"\btop\s+{number_pattern}\b",
        rf"\bbest\s+{number_pattern}\s+(?:people|persons?|candidates?|founders?|investors?|leaders?|ceos?)\b",
        rf"\bbest\s+{number_pattern}\s+(?:(?:[a-z][a-z0-9/-]*\s+){{0,4}})(?:people|persons?|candidates?)\b",
        rf"\bfind(?:\s+me)?(?:\s+the)?\s+{number_pattern}\s+(?:people|persons?|candidates?|founders?|investors?|leaders?|ceos?)\b",
        rf"\bfind(?:\s+me)?(?:\s+the)?\s+{number_pattern}\b(?=\s+(?!(?:years?|months?|dollars?|percent|revenue)\b))",
        rf"\b(?:list|show|give)(?:\s+me)?\s+(?:the\s+)?{number_pattern}\s+(?:people|ppl|candidates?|names?)\b",
        rf"\bshow(?:\s+me)?(?:\s+the)?\s+{number_pattern}\s+(?:founders?|investors?|leaders?|ceos?)\b",
        rf"\b(?:give|show)(?:\s+me)?\s+{number_pattern}\b",
    )
    for pattern in patterns:
        match = re.search(pattern, normalized_query)
        if match:
            raw = match.group("count")
            return int(raw) if raw.isdigit() else number_words[raw]
    if re.search(r"\b(?:best person|best candidate|single strongest|single best)\b", normalized_query):
        return 1
    match = re.search(r"\b(?:list|show|name|give)\s+(\d+)\s+(?:people|ppl|candidates|candidate|names)\b", normalized_query)
    if match:
        return max(1, int(match.group(1)))
    words = {**number_words, "ten": 10}
    match = re.search(r"\b(?:list|show|name|give)\s+(one|two|three|four|five|ten)\s+(?:people|ppl|candidates|candidate|names)\b", normalized_query)
    return words.get(match.group(1)) if match else None


def extract_result_limit(raw_query: str) -> int | None:
    """Return an explicitly requested small result count, if present."""
    return _extract_limit(normalize_text(raw_query))


def _asks_one_candidate(normalized_query: str) -> bool:
    return bool(
        normalized_query in {"name one person", "give me one candidate", "show one candidate"}
        or re.search(r"\b(?:name|give|show)\s+me\s+one\s+(?:person|candidate)\b", normalized_query)
        or re.search(r"\b(?:name|give|show)\s+one\s+(?:person|candidate)\b", normalized_query)
        or re.search(r"\b(?:best person|best candidate|single strongest|single best)\b", normalized_query)
    )


def _is_standalone_greeting(normalized_query: str) -> bool:
    return bool(re.fullmatch(r"(?:hello|hi|hey|yo|good morning|good afternoon|good evening)(?: there)?", normalized_query))


ROLE_FIT_PATTERNS = (
    r"\bcurrent(?:\s+\d{4})?\s+requirements\s+for\s+(?:a|an|the\s+)?(?P<role>.+?)(?:,\s*(?:identify|find|rank|show)|[.?!]|$)",
    r"\bcurrent\s+requirements\s+for\s+(?:a|an|the\s+)?(?P<role>.+?)\s+role\b",
    r"\brequirements\s+for\s+(?:a|an|the\s+)?(?P<role>.+?)\s+role\b",
    r"\bjob\s+requirements\s+for\s+(?:a|an|the\s+)?(?P<role>.+?)(?:\s+role)?(?:[.?!]|$)",
    r"\brole\s+requirements\s+for\s+(?:a|an|the\s+)?(?P<role>.+?)(?:[.?!]|$)",
    r"\bresearch\s+(?:this\s+|the\s+)?(?:job\s+|role\s+)?(?P<role>.+?)\s+role\b",
    r"\bbest\s+(?:person|candidate|fit)?\s*(?:for|in)\s+(?P<role>.+)",
    r"\bbest\s+candidate\s+for\s+(?P<role>.+)",
    r"\b(?:find|show|give)(?:\s+me)?\s+(?:the\s+)?top\s+(?:[1-5]|one|two|three|four|five)\s+(?:people|candidates?)\s+for\s+(?P<role>.+)",
    r"\b(?:find|show|give)(?:\s+me)?\s+(?:the\s+)?(?:top\s+)?(?:[1-5]|one|two|three|four|five)\s+(?:people|candidates?)\s+(?:for|with)\s+(?P<role>.+)",
    r"\b(?:find|show|give)(?:\s+me)?\s+(?:the\s+)?(?:top\s+)?(?:[1-5]|one|two|three|four|five)\s+(?P<role>.+)",
    r"\btop\s+(?:[1-5]|one|two|three|four|five)\s+(?:people|candidates?)?\s*(?:for|in)\s+(?P<role>.+)",
    r"\btop\s+(?:[1-5]|one|two|three|four|five)\s+(?P<role>dev|software\s+dev|sw\s+dev|developer|software\s+developer)\b",
    r"\bwho\s+would\s+you\s+(?:choose|pick)\s+(?:for|in)\s+(?P<role>.+)",
    r"\bfind\s+(?:the\s+)?strongest\s+candidates?\s+(?:for|in)\s+(?P<role>.+)",
    r"\bwho\s+would\s+be\s+(?:best|good)\s+(?:for|in)\s+(?P<role>.+)",
    r"\bwho\s+(?:is\s+)?(?:fits?|matches)\s+(?:this\s+)?(?P<role>.+?)(?:\s+role)?$",
    r"\b(?:person|someone)\s+for\s+(?P<role>.+)",
    r"\bfind\s+someone\s+for\s+(?P<role>.+)",
    r"\bcandidate\s+for\s+(?P<role>.+)",
    r"\bhire\s+for\s+(?P<role>.+)",
    r"\binternship\s+in\s+(?P<role>.+)",
    r"\bjob\s+in\s+(?P<role>.+)",
    r"\brole\s+in\s+(?P<role>.+)",
    r"\bposition\s+in\s+(?P<role>.+)",
    r"\bwho\s+should\s+we\s+pick\s+(?:for|in)\s+(?P<role>.+)",
    r"\bwho\s+is\s+strongest\s+(?:for|in)\s+(?P<role>.+)",
    r"\bwho\s+is\s+(?:the\s+)?most\s+(?:knowledgeable|experienced|technical)\s+(?:for|in)\s+(?P<role>.+)",
    r"\bbest\s+(?P<role>dev|software\s+dev|sw\s+dev|developer|software\s+developer)\b",
)

CERT_ALIASES = (
    ("CompTIA Security+", ("security+", "comptia security+", "security plus")),
    ("Google Cybersecurity Certificate", ("google cybersecurity", "google cybersecurity certificate")),
    ("AWS Cloud Practitioner", ("aws cloud practitioner", "aws certified cloud practitioner")),
    ("CISSP", ("cissp",)),
    ("CISA", ("cisa",)),
    ("CISM", ("cism",)),
    ("PMP", ("pmp", "project management professional")),
)


def _is_cert_query(normalized_query: str) -> bool:
    return bool(
        re.search(r"\b(cert|certs|certificate|certification|credential)\b", normalized_query)
        or re.search(r"\bsecurity\+|comptia|cissp|cisa|cism|aws cloud practitioner|google cybersecurity\b", normalized_query)
    ) and bool(re.search(r"\b(better|best|worth|recognized|helps?|stronger|more useful|compare)\b", normalized_query))


def _extract_cert_names(raw_query: str, normalized_query: str) -> list[str]:
    certs: list[str] = []
    for canonical, aliases in CERT_ALIASES:
        if any(re.search(rf"\b{re.escape(alias)}\b", normalized_query) for alias in aliases):
            certs.append(canonical)
    quoted = re.findall(r"['\"]([^'\"]+(?:cert|certificate|certification|security\+|practitioner)[^'\"]*)['\"]", raw_query, flags=re.IGNORECASE)
    certs.extend(roster_service.clean_value(item) for item in quoted)
    return _dedupe(certs)


def _extract_cert_target_role(raw_query: str) -> str:
    for pattern in (
        r"\b(?:for|in)\s+(?P<role>[A-Za-z][A-Za-z0-9 +/#-]+)$",
        r"\bhelps?\s+most\s+for\s+(?P<role>[A-Za-z][A-Za-z0-9 +/#-]+)",
    ):
        match = re.search(pattern, raw_query, flags=re.IGNORECASE)
        if match:
            role = _clean_role_phrase(match.group("role"))
            if role and not re.search(r"\b(cert|certificate|certification)\b", role, flags=re.IGNORECASE):
                return role
    return ""


def _is_superlative_query(normalized_query: str) -> bool:
    if re.search(r"\bbest\s+candidate\s+for\b", normalized_query):
        return False
    return bool(
        re.search(r"\b(most knowledgeable|knows the most|strongest candidate|best candidate|best choice|most experienced|most technical|who should we choose)\b", normalized_query)
        or re.search(r"\b(pick|choose)\s+(?:the\s+)?(?:strongest|best|one best)\b", normalized_query)
    )


def _is_weakest_query(normalized_query: str) -> bool:
    return bool(
        re.search(r"\b(who is worse|who is worst|weakest|least fit|least qualified|who should we not pick|bad choice)\b", normalized_query)
    )


def _is_candidate_comparison_query(normalized_query: str) -> bool:
    return bool(re.search(r"\b(compare|rank these|rank them|choose between|who is better)\b", normalized_query))


def _extract_compare_role(raw_query: str) -> str:
    match = re.search(r"\b(?:for|in)\s+(?P<role>[A-Za-z][A-Za-z0-9 +/#-]+)$", raw_query, flags=re.IGNORECASE)
    if match:
        role = re.split(r"\s+and\s+(?:pick|choose|rank|tell)\b", match.group("role"), maxsplit=1, flags=re.IGNORECASE)[0]
        return _clean_role_phrase(role)
    return ""


def _clean_role_phrase(role: str) -> str:
    role = roster_service.clean_value(role)
    role = re.sub(r"https?://\S+|www\.\S+", " ", role, flags=re.IGNORECASE)
    role = re.sub(r"\b(?:a|an|the|this|that|job|role|position|posting|opening)\b", " ", role, flags=re.IGNORECASE)
    role = re.sub(r"\b(?:please|thanks|candidate|person|someone)\b", " ", role, flags=re.IGNORECASE)
    role = re.split(r"\s+(?:and|then)\s+(?:explain|tell|show|compare|rank)\b", role, maxsplit=1, flags=re.IGNORECASE)[0]
    role = re.sub(r"^(?:for|in|to|as)\s+", "", role.strip(), flags=re.IGNORECASE)
    role = re.sub(r"\s+", " ", role.strip(" .,:;-"))
    role_aliases = {
        "dev": "software development",
        "software dev": "software development",
        "sw dev": "software development",
        "developer": "software development",
        "software developer": "software development",
    }
    return role_aliases.get(normalize_text(role), role).strip()


def _extract_job_description(raw_query: str) -> str:
    if re.search(r"\b(job description|jd|posting|rank candidates for this job|matches this)\b", raw_query, flags=re.IGNORECASE):
        pieces = re.split(r"\b(?:job description|jd|posting)\s*:\s*", raw_query, maxsplit=1, flags=re.IGNORECASE)
        if len(pieces) == 2:
            return roster_service.clean_value(pieces[1])
        if len(raw_query) > 500 or "\n" in raw_query:
            return roster_service.clean_value(raw_query)
    return ""


def _extract_role_phrase(raw_query: str, normalized_query: str) -> str:
    for pattern in ROLE_FIT_PATTERNS:
        match = re.search(pattern, raw_query, flags=re.IGNORECASE)
        if match:
            role = _clean_role_phrase(match.group("role"))
            if role:
                return role
    if _extract_job_description(raw_query):
        url_match = re.search(r"https?://\S+|www\.\S+", raw_query, flags=re.IGNORECASE)
        if url_match:
            return "job posting"
        return "pasted job description"
    return ""


def _is_explicit_role_research_query(normalized_query: str) -> bool:
    return bool(
        re.search(
            r"\b("
            r"job requirements|current requirements|role requirements|"
            r"best candidate for a role|best candidate for the role|"
            r"best candidate for|who fits a role|who fits the role|who fits .* role|"
            r"use live web research|live web research|use web research|"
            r"research this job|research this role|research the job|research the role"
            r")\b",
            normalized_query,
        )
    )


def _query_without_web_research_phrases(normalized_query: str) -> str:
    cleaned = normalized_query
    for pattern in (
        r"\buse\s+live\s+web\s+research\b",
        r"\blive\s+web\s+research\b",
        r"\buse\s+web\s+research\b",
        r"\bweb\s+research\b",
        r"\bresearch\s+this\s+(?:job|role)\b",
        r"\bresearch\s+the\s+(?:job|role)\b",
    ):
        cleaned = re.sub(pattern, " ", cleaned)
    return re.sub(r"\s+", " ", cleaned).strip()


def _extract_employer_terms(raw_query: str) -> list[str]:
    """Recognize explicit current-employer wording without fuzzy expansion."""
    text = roster_service.clean_value(raw_query)
    patterns = (
        r"\bwho\s+(?:currently\s+)?works?\s+(?:at|for)\s+(.+?)(?:[?.!,]|$)",
        r"\b(?:employees?|people|candidates?)\s+(?:currently\s+)?at\s+(.+?)(?:[?.!,]|$)",
    )
    for pattern in patterns:
        match = re.search(pattern, text, re.IGNORECASE)
        if not match:
            continue
        employer = re.sub(r"\s+", " ", match.group(1)).strip(" .?!,;:")
        employer = re.sub(r"^(?:the\s+company\s+)", "", employer, flags=re.IGNORECASE)
        if employer and len(employer) <= 120:
            return [employer]
    return []


def plan_query(raw_query: str, candidate_names: list[str] | None = None) -> QueryPlan:
    raw = _normalize_common_spellings(_strip_evidence_request_suffix(raw_query))
    normalized = normalize_text(raw)
    employer_terms = _extract_employer_terms(raw)
    candidate_names = candidate_names or []
    requested_candidate_names = _lookup_name_chunks(raw)
    names, ambiguous_names = _candidate_name_resolution(raw, candidate_names)
    job_description = _extract_job_description(raw)
    role_phrase = _extract_role_phrase(raw, normalized)
    cert_names = _extract_cert_names(raw, normalized)
    if _is_cert_query(normalized):
        role_phrase = _extract_cert_target_role(raw)
    cleaned = _query_without_web_research_phrases(normalized) if _is_explicit_role_research_query(normalized) else normalized
    for name in names:
        cleaned = re.sub(rf"\b{re.escape(normalize_text(name))}\b", " ", cleaned)
    cleaned = _strip_filler(cleaned)
    query_for_terms = cleaned or normalized
    required_phrases, skill_terms = _extract_known_phrases(query_for_terms)
    exact_requirements = _extract_exact_requirements(query_for_terms)
    broad_domains = _extract_broad_domains(query_for_terms)
    natural_requirement = _extract_natural_skill_requirement(raw)
    if natural_requirement and not (required_phrases or skill_terms or exact_requirements or broad_domains):
        skill_terms.append(natural_requirement)
        cleaned = normalize_text(natural_requirement)
    soft_preferences = _extract_soft_preferences(normalized)
    if "similar" in soft_preferences or "related" in soft_preferences or "adjacent" in soft_preferences:
        if "Python" in exact_requirements and "software_engineering" not in broad_domains:
            broad_domains.append("software_engineering")
    if "AI" in exact_requirements and "ai_data" in broad_domains and broad_domains != ["ai_data"]:
        exact_requirements = [term for term in exact_requirements if term != "AI"]
    elif exact_requirements == ["AI"] and "ai_data" in broad_domains:
        broad_domains = []
        skill_terms = [term for term in skill_terms if term != "AI"] + ["AI"]
    elif "AI" in exact_requirements and "ai_data" in broad_domains:
        broad_domains = [domain for domain in broad_domains if domain != "ai_data"]
    if employer_terms:
        # Employer intent is deliberately separate from skill/domain evidence:
        # a product certification or tool mention must not satisfy "works at".
        required_phrases = []
        skill_terms = []
        exact_requirements = []
        broad_domains = []
        cleaned = normalize_text(employer_terms[0])
    if broad_domains:
        skill_terms = [term for term in skill_terms if term in exact_requirements or term in skill_taxonomy.EXACT_TERMS]
        required_phrases = [phrase for phrase in required_phrases if phrase in exact_requirements or phrase in skill_taxonomy.EXACT_TERMS]
    optional_terms = _optional_terms(cleaned, required_phrases, skill_terms)
    has_skill = bool(required_phrases or skill_terms or exact_requirements or broad_domains)
    return_all = _asks_for_all(normalized)
    explicit_limit = _extract_limit(normalized)
    wants_count = _asks_count(normalized)
    wants_list = _asks_list_people(normalized)
    wants_one = _asks_one_candidate(normalized)
    wants_cert = _is_cert_query(normalized)
    wants_superlative = _is_superlative_query(normalized)
    wants_weakest = _is_weakest_query(normalized)
    wants_comparison = _is_candidate_comparison_query(normalized) and len(names) >= 2
    wants_role_fit = bool(role_phrase) and not wants_comparison
    compare_role = _extract_compare_role(raw)
    if (wants_superlative or wants_weakest) and not role_phrase:
        role_phrase = compare_role
    if wants_comparison:
        role_phrase = compare_role

    if return_all:
        limit = max(1, len(candidate_names))
    elif explicit_limit is not None:
        limit = explicit_limit
    elif wants_role_fit or wants_superlative or wants_weakest:
        limit = 3
    else:
        limit = 5

    actions: list[str] = []
    special_intent = False
    if employer_terms:
        actions.append("employer_search")
        special_intent = True
    elif wants_cert:
        actions.append("cert_comparison")
        special_intent = True
    elif wants_comparison:
        actions.append("candidate_comparison")
        special_intent = True
    elif wants_weakest:
        actions.append("weakest_candidate_query")
        special_intent = True
    elif wants_superlative and role_phrase:
        actions.append("superlative_candidate_query")
        special_intent = True
    elif wants_superlative:
        actions.append("superlative_candidate_query")
        special_intent = True
    if not special_intent and wants_count:
        actions.append("roster_count")
    if not special_intent and wants_list:
        actions.append("list_people")
    if not special_intent and wants_one and not names and not wants_role_fit:
        actions.append("one_candidate")
    if not special_intent and (names or ambiguous_names) and not wants_role_fit:
        actions.append("exact_candidate_lookup" if len(names) == 1 and not ambiguous_names else "multi_candidate_lookup")
    if (
        not special_intent
        and requested_candidate_names
        and _is_direct_candidate_lookup_query(raw)
        and _credible_person_name_request(raw, requested_candidate_names)
        and not (names or ambiguous_names or wants_role_fit or has_skill)
    ):
        actions.append("candidate_not_found")
    if not special_intent and wants_role_fit:
        actions.append("role_fit_search")
    elif not special_intent and has_skill:
        actions.append("skill_or_domain_search")
    actions = _dedupe(actions)

    if len(actions) > 1:
        intent = "mixed_request"
    elif actions:
        intent = actions[0]
    elif not normalized:
        intent = "greeting_help"
    elif _is_standalone_greeting(normalized) or normalized in {"help", "what can you do"}:
        intent = "greeting_help"
    else:
        intent = "unknown_general"

    if not actions and intent in {"greeting_help", "unknown_general"}:
        actions = [intent]
    needs_evidence = "skill_or_domain_search" in actions or "employer_search" in actions or intent in {
        "exact_candidate_lookup",
        "multi_candidate_lookup",
    } or "role_fit_search" in actions
    return QueryPlan(
        raw_query=raw,
        clean_query=cleaned,
        intent=intent if intent in INTENTS else "unknown_general",
        candidate_names=names,
        exact_requirements=exact_requirements,
        broad_domains=broad_domains,
        soft_preferences=soft_preferences,
        named_candidates=names,
        ambiguous_candidate_names=ambiguous_names,
        requested_candidate_names=requested_candidate_names,
        skill_terms=skill_terms,
        required_phrases=required_phrases,
        optional_terms=optional_terms,
        exclude_terms=[],
        excluded_terms=[],
        match_operator=_match_operator(normalized),
        return_all=return_all,
        limit=limit,
        needs_evidence=needs_evidence,
        actions=actions,
        role_phrase=role_phrase,
        job_description=job_description,
        cert_names=cert_names,
        employer_terms=employer_terms,
    )


def _mask_candidate_names(raw_query: str, candidate_names: list[str]) -> tuple[str, dict[str, str]]:
    masked = raw_query
    replacements: dict[str, str] = {}
    for idx, name in enumerate(sorted(candidate_names or [], key=len, reverse=True)):
        clean = roster_service.clean_value(name)
        if not clean or len(normalize_text(clean).split()) < 2:
            continue
        token = f"__CANDIDATE_{idx}__"
        masked = re.sub(re.escape(clean), token, masked, flags=re.IGNORECASE)
        replacements[token] = clean
    return masked, replacements


def _unmask(text: str, replacements: dict[str, str]) -> str:
    for token, value in replacements.items():
        text = text.replace(token, value)
    return text


def _split_task_text(raw_query: str, candidate_names: list[str]) -> list[str]:
    raw = _strip_evidence_request_suffix(raw_query)
    if not raw:
        return []
    normalized = normalize_text(raw)
    if _is_explicit_role_research_query(normalized) and _extract_role_phrase(raw, normalized):
        return [raw]
    if _is_candidate_comparison_query(normalized):
        return [raw]
    if re.search(r"\bwho\s+has\b", normalized) and "," in raw:
        comma_parts = [p.strip(" ,") for p in raw.split(",") if p.strip(" ,")]
        if len(comma_parts) > 1 and not any(
            re.search(
                r"\b(hello|hi|hey|yo|good morning|good afternoon|good evening|how many|name one|list \d+|who has|who would be best|pick|weakest|security\+|google cybersecurity)\b",
                normalize_text(p),
            )
            for p in comma_parts[1:]
        ):
            return [raw]
    masked, replacements = _mask_candidate_names(raw, candidate_names)
    masked = re.sub(r"\?\s+(?=(?:who|what|why|how|which|list|name|pick|tell|compare)\b)", " ?| ", masked, flags=re.IGNORECASE)
    pattern = (
        r"\s*(?:;|\?|"
        r"\bthen\b|\band\s+then\b|\balso\b|\bplus\b|\bafter\s+that\b|\bnext\b|"
        r"\band\s+why\b|"
        r",\s+and\b)"
        r"\s*"
    )
    parts = [part.strip(" ,?.;") for part in re.split(pattern, masked, flags=re.IGNORECASE) if part.strip(" ,?.;")]
    expanded: list[str] = []
    for part in parts:
        text = _unmask(part, replacements)
        low = normalize_text(text)
        if _is_candidate_comparison_query(low):
            expanded.append(text)
            continue
        # Common voice prompts chain simple asks with commas but no explicit "and".
        comma_parts = [p.strip(" ,") for p in text.split(",") if p.strip(" ,")]
        if len(comma_parts) > 1 and re.search(r"\bwho\s+has\b", normalize_text(comma_parts[0])) and not any(
            re.search(r"\b(hello|hi|hey|yo|good morning|good afternoon|good evening|how many|name one|list \d+|who has|who would be best|pick|weakest|security\+|google cybersecurity)\b", normalize_text(p))
            for p in comma_parts[1:]
        ):
            expanded.append(text)
            continue
        if len(comma_parts) > 1 and any(
            re.search(r"\b(hello|hi|hey|yo|good morning|good afternoon|good evening|how many|name one|list \d+|who has|who would be best|pick|weakest|security\+|google cybersecurity)\b", normalize_text(p))
            for p in comma_parts
        ):
            expanded.extend(comma_parts)
        else:
            expanded.append(text)
    return expanded or [raw]


def _contains_new_explicit_task(normalized_query: str) -> bool:
    return bool(
        re.search(
            r"\b(how many|list|who has|who would be best|compare|cert|certificate|certification|security\+|google cybersecurity|finance|software|healthcare|python|ai)\b",
            normalized_query,
        )
    )


def is_short_followup(query: str) -> bool:
    normalized = normalize_text(query)
    if not normalized or _contains_new_explicit_task(normalized):
        return False
    if len(normalized.split()) > 5:
        return False
    return bool(
        re.search(
            r"^(pick one|strongest|weakest|who is worse|who is worst|why that one|compare them|rank them|tell me more|what about second|what about the second|which one)$",
            normalized,
        )
    )


def _task_type_for_plan(plan: QueryPlan, text: str) -> str:
    if is_short_followup(text):
        norm = normalize_text(text)
        if re.search(r"\b(weakest|worse|worst)\b", norm):
            return "weakest_from_previous_task"
        return "pick_strongest_from_previous_task"
    if plan.intent == "weakest_candidate_query":
        return "weakest" if plan.role_phrase else "weakest_from_previous_task"
    if plan.intent == "superlative_candidate_query":
        return "pick_strongest" if plan.role_phrase else "pick_strongest_from_previous_task"
    mapping = {
        "greeting_help": "greeting",
        "skill_or_domain_search": "skill_search",
    }
    return mapping.get(plan.intent, plan.intent)


def _task_skill(plan: QueryPlan) -> str | None:
    terms = plan.exact_requirements + plan.required_phrases + plan.skill_terms
    return terms[0] if terms else None


def plan_user_query(query: str, session_state: dict | None = None, candidate_names: list[str] | None = None) -> list[PlannedTask]:
    del session_state
    names = candidate_names or []
    if is_short_followup(query):
        kind = "weakest_from_previous_task" if re.search(r"\b(weakest|worse|worst)\b", normalize_text(query)) else "pick_strongest_from_previous_task"
        return [PlannedTask(kind, roster_service.clean_value(query), depends_on_previous_task=True)]

    tasks: list[PlannedTask] = []
    for text in _split_task_text(query, names):
        plan = plan_query(text, names)
        if plan.intent == "mixed_request":
            for action in plan.actions:
                task_type = {"greeting_help": "greeting", "skill_or_domain_search": "skill_search"}.get(action, action)
                tasks.append(
                    PlannedTask(
                        task_type=task_type,
                        raw_text=text,
                        target_role=plan.role_phrase or None,
                        target_candidates=list(plan.candidate_names),
                        target_skill=_task_skill(plan) if action == "skill_or_domain_search" else None,
                        limit=_extract_limit(normalize_text(text)) or (plan.limit if action == "list_people" else None),
                    )
                )
            continue
        task_type = _task_type_for_plan(plan, text)
        if task_type == "superlative_candidate_query":
            task_type = "pick_strongest_from_previous_task" if not plan.role_phrase else "pick_strongest"
        if task_type == "weakest_candidate_query":
            task_type = "weakest_from_previous_task" if not plan.role_phrase else "weakest"
        tasks.append(
            PlannedTask(
                task_type=task_type,
                raw_text=text,
                depends_on_previous_task=task_type.endswith("_from_previous_task"),
                target_role=plan.role_phrase or None,
                target_candidates=list(plan.candidate_names),
                target_skill=_task_skill(plan) if task_type == "skill_search" else None,
                limit=_extract_limit(normalize_text(text)) or (plan.limit if plan.intent == "list_people" else None),
            )
        )
    return tasks or [PlannedTask("greeting", roster_service.clean_value(query))]

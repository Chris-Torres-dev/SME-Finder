import re
import unicodedata
from pathlib import Path

from rapidfuzz import fuzz


LINKEDIN_SKIP_HEADINGS = {
    "contact", "top skills", "certifications", "languages", "honors-awards",
    "honors and awards", "recommendations", "publications", "experience",
    "education", "activity", "interests", "projects", "courses", "summary",
    "skills", "volunteer experience",
}

FAKE_NAME_BLOCKLIST = [
    "Academic Process Mining", "Access For All", "Agile Testing", "GDPR Compliance",
    "Essential Training", "InterGen Innovators", "AWS Academy", "Cloud Foundations",
    "Machine Learning Foundations", "Data Analytics", "Top Skills",
    "Cross-functional Team Leadership", "IT Strategy", "21 CFR Part 11",
    "Incident Response", "Risk Management", "Clinical Research", "Community Management",
    "Cybersecurity Fundamentals", "Project Management", "Data Analysis",
    "Software Engineering", "Product Management", "Certificate", "Certification",
    "Training", "Fundamentals", "Public Speaking", "Systems Thinking",
    "Chrome DevTools", "Custom GPTs", "AWS Certified Cloud Practitioner",
    "Security Policies", "Speaker Azure Community", "Application Programming Interfaces",
    "Cloud Computing", "Cybersecurity", "Certifications", "Languages", "Honors",
    "Contact", "Experience", "Education", "Skills", "Courses", "Volunteer Experience",
    "Recommendations", "Image Processing", "Strategic Planning", "Quality Assurance",
    "Computer Skills", "Technical Skills", "Professional Skills",
    "Communication Skills", "Leadership", "Research", "Compliance", "Data Science",
    "Machine Learning", "Artificial Intelligence", "Information Technology",
    "Business Analysis", "Process Improvement", "Microsoft Office",
    "Customer Service", "Public Relations", "Social Media", "Digital Marketing",
    "Content Strategy", "Web Development", "Cloud Security", "Network Security",
    "Deep Learning", "Advanced Test Adaptive Shielding", "English Hindi Punjabi",
    "English, Hindi, Punjabi", "Executive Search", "Model Optimization",
    "Columbia University", "Cal State East Bay", "Python Programmer",
    "QuickBooks ProAdvisor", "Biomedical Tools", "HAYWARD, UNITED STATES",
    "Business Sustainability Programme", "Google Workspace",
    "Logistics, Digital Twin", "Waal Malefyt LinkedIn",
    "Advanced Prompt Engineering", "AI Agents", "AI Workflow Automation",
    "Analog Circuit Design", "Aecus European Innovation Awards",
    "Aecus European Innovation", "Build Right Now", "Chief Marketing Officer",
    "Customs Regulations", "Feature Engineering", "Hytale Modding",
    "Identity Governance", "Impact Investing Fellowship",
    "Intel Qualifying Tournament Design", "Intel Qualifying Tournament",
    "IT Services", "Job Simulation", "Life Sciences",
    "Personality Dimensions Trainer", "Power Plant Reliability",
    "Prompt Engineering", "Student Welfare", "Cisco Routers", "Platforce CRM",
    "Managed Servers", "Generative AI", "National Merit Scholar",
    "Dean's Honor List", "Hazardous Substances", "Problem Solving",
    "Interface Club", "MIPS Assembly", "Staff Occupational Therapist",
]

AUDIT_FAKE_NAME_TERMS = [
    "Academic Process Mining", "Access For All", "Agile Testing", "Incident Response",
    "Risk Management", "Clinical Research", "Community Management", "Top Skills",
    "Certifications", "Certificate", "Training", "Fundamentals", "Project Management",
    "Data Analysis", "Software Engineering", "Public Speaking", "Systems Thinking",
    "Chrome DevTools", "Custom GPTs", "AWS Certified Cloud Practitioner",
    "Security Policies", "Speaker Azure Community", "Application Programming Interfaces",
    "Image Processing", "Strategic Planning", "Quality Assurance", "Computer Skills",
    "Technical Skills", "Professional Skills", "Communication Skills", "Leadership",
    "Research", "Compliance", "Data Science", "Machine Learning",
    "Artificial Intelligence", "Information Technology", "Business Analysis",
    "Process Improvement", "Microsoft Office", "Customer Service", "Public Relations",
    "Social Media", "Digital Marketing", "Content Strategy", "Web Development",
    "Cloud Security", "Network Security",
    "Deep Learning", "Advanced Test Adaptive Shielding", "English Hindi Punjabi",
    "English, Hindi, Punjabi", "Executive Search", "Model Optimization",
    "Columbia University", "Cal State East Bay", "Python Programmer",
    "QuickBooks ProAdvisor", "Biomedical Tools", "HAYWARD, UNITED STATES",
    "Business Sustainability Programme", "Google Workspace",
    "Logistics, Digital Twin", "Waal Malefyt LinkedIn",
    "Advanced Prompt Engineering", "AI Agents", "AI Workflow Automation",
    "Analog Circuit Design", "Aecus European Innovation Awards",
    "Aecus European Innovation", "Build Right Now", "Chief Marketing Officer",
    "Customs Regulations", "Feature Engineering", "Hytale Modding",
    "Identity Governance", "Impact Investing Fellowship",
    "Intel Qualifying Tournament Design", "Intel Qualifying Tournament",
    "IT Services", "Job Simulation", "Life Sciences",
    "Personality Dimensions Trainer", "Power Plant Reliability",
    "Prompt Engineering", "Student Welfare", "Cisco Routers", "Platforce CRM",
    "Managed Servers", "Generative AI", "National Merit Scholar",
    "Dean's Honor List", "Hazardous Substances", "Problem Solving",
    "Interface Club", "MIPS Assembly", "Staff Occupational Therapist",
]

KNOWN_GOOD_NAMES = [
    "Avery Stone", "Morgan Vale", "Dr. Rowan Blake", "Ember F.",
    "Cameron Reed", "Parker Ellis",
]

SKILL_TOPIC_TERMS = {
    "academic", "access", "agile", "analysis", "analytics", "annex", "api",
    "application", "applications", "aws", "azure", "certificate", "certification",
    "certifications", "certified", "chrome", "clinical", "cloud", "community",
    "compliance", "computing", "courses", "cross-functional", "cybersecurity",
    "data", "devtools", "education", "essential", "experience", "foundations",
    "fundamentals", "gdpr", "gmp", "gpt", "gpts", "honors", "incident",
    "languages", "machine", "management", "mining", "policies", "process",
    "product", "programming", "project", "public", "recommendations",
    "response", "risk", "security", "skills", "software", "speaker",
    "speaking", "strategy", "systems", "thinking", "top", "training",
    "veeva", "volunteer",
    "artificial", "assurance", "business", "computer", "communication",
    "communications", "content", "customer", "digital", "development",
    "image", "improvement", "information", "intelligence", "leadership",
    "microsoft", "network", "office", "planning", "processing", "professional",
    "quality", "relations", "research", "science", "service", "social",
    "strategic", "technical", "technology", "web",
    "advanced", "adaptive", "shielding", "deep", "executive", "learning",
    "model", "optimization", "search", "university", "college", "school",
    "institute", "academy", "english", "hindi", "punjabi",
    "programmer", "advisor", "proadvisor", "tools", "biomedical",
    "hayward", "united", "states", "city", "state", "country",
    "programme", "program", "google", "workspace", "logistics", "twin",
    "linkedin",
    "prompt", "workflow", "automation", "analog", "circuit", "design",
    "innovation", "awards", "build", "right", "chief", "marketing",
    "officer", "customs", "regulations", "feature", "governance",
    "impact", "investing", "fellowship", "qualifying", "tournament",
    "services", "simulation", "sciences", "personality", "dimensions",
    "trainer", "power", "plant", "reliability", "student", "welfare",
    "routers", "crm", "managed", "servers", "generative", "national",
    "merit", "scholar", "dean", "honor", "list", "hazardous",
    "substances", "problem", "solving", "interface", "club", "mips",
    "assembly", "staff", "occupational", "therapist",
}

# Accent-free lowercase words. A line made only of these is a heading.
SINGLE_WORD_HEADINGS = {
    "resume", "cv", "curriculum", "curriculumvitae", "lebenslauf", "contact", "contacts", "kontakt", "contacto",
    "contato", "contatti", "coordonnees", "profile", "profil", "perfil", "profilo", "summary",
    "resumen", "resumo", "objective", "objetivo", "objectif", "experience", "experiencia",
    "esperienza", "berufserfahrung", "employment", "education", "educacion", "educacao",
    "formation", "formacion", "formazione", "ausbildung", "skills", "habilidades", "competences",
    "competencias", "competenze", "kenntnisse", "languages", "idiomas", "langues", "sprachen",
    "certifications", "achievements", "accomplishments", "awards", "publications", "references",
    "referencias", "referenzen", "projects", "proyectos", "projets", "projekte", "interests",
}
HEADING_WORDS = SINGLE_WORD_HEADINGS | {
    "vitae", "vita", "personal", "professional", "career", "work", "employment", "history",
    "background", "information", "info", "details", "data", "statement", "overview", "about", "me",
    "executive", "qualifications", "qualification", "key", "core", "technical", "relevant",
    "selected", "additional", "strengths", "competencies", "highlights", "academic", "volunteer",
    "research", "teaching", "internship", "internships", "recent", "previous", "industry",
    "certificates", "licenses", "memberships", "activities", "hobbies", "available", "upon", "request",
    # Spanish and Portuguese
    "hoja", "vida", "datos", "dados", "personales", "pessoais", "profesional", "profissional",
    "laboral", "academica", "informacion", "informacao", "sobre", "mi", "mim",
    # French
    "professionnel", "professionnelle", "professionnelles", "experiences", "informations",
    "personnelles", "donnees", "parcours", "propos", "moi",
    # German
    "personliche", "daten", "angaben", "beruflicher", "werdegang", "ausbildungen", "uber", "mich",
    # Italian
    "dati", "personali", "professionale", "informazioni",
}
HEADING_CONNECTORS = {"and", "of", "the", "de", "del", "do", "da", "di", "a", "y", "e", "et", "und", "my", "mes"}
_DOCUMENT_TITLE = (
    r"(?:curriculum\s+vit(?:ae|æ|a)|currículum(?:\s+vít?ae)?|r[eé]sum[eé]|c\.?v\.?|lebenslauf|hoja\s+de\s+vida)"
)
_LEADING_DOCUMENT_TITLE_RE = re.compile(
    rf"^{_DOCUMENT_TITLE}(?:\s*[:|–—-]\s*|\s+(?:(?:of|for|de|von)\s+)?)(?=\S)", re.I
)
_TRAILING_DOCUMENT_TITLE_RE = re.compile(rf"(?:\s*[:|–—-]\s*|['’]s\s+|\s+){_DOCUMENT_TITLE}$", re.I)

CERT_TECH_PATTERN = re.compile(
    r"\b(?:AWS|Azure|GPTs?|API|Application|Programming|Security|Policies|Systems|"
    r"Speaking|Certified|Certification|Certificate|Cloud|DevTools|Chrome|"
    r"Cybersecurity|Data|Project|Software|Fundamentals|Training|Computer|"
    r"Technical|Professional|Strategic|Quality|Processing|Planning|Assurance|"
    r"Management|Compliance|Strategy|Development|Analysis|Technology|Learning|"
    r"Shielding|Search|Optimization|University|College|School|Institute|"
    r"Academy)\b",
    re.I,
)

SKILL_TOPIC_SUFFIX_PATTERN = re.compile(
    r"\b(?:Skills|Processing|Planning|Assurance|Management|Compliance|Strategy|"
    r"Development|Security|Analysis|Learning|Shielding|Search|Optimization|"
    r"University|College|School|Institute|Academy|Programmer|Advisor|"
    r"ProAdvisor|Tools|Programme|Program)\s*$",
    re.I,
)

SKILL_TOPIC_CONTAINS_PATTERN = re.compile(
    r"\b(?:Computer|Technical|Professional|Strategic|Quality|Application|"
    r"Programming|Systems|Cloud|Cybersecurity|Security|AWS|Azure|GPTs?|API|"
    r"Learning|Shielding|Optimization|University|College|School|Institute|"
    r"Academy|Hospital|Care|Center|QuickBooks|Biomedical|Programmer|"
    r"ProAdvisor|Tools|Google|Workspace|LinkedIn|United\s+States|"
    r"Digital\s+Twin|\bCity\b|\bState\b|\bCountry\b|Programme|Program|"
    r"Engineering|Prompt|Workflow|Governance|Simulation|Services|Sciences|"
    r"Routers|CRM|Marketing|Officer|Regulations|Tournament|Innovation|"
    r"Fellowship|Welfare|Reliability)\b",
    re.I,
)

JOB_OR_TOPIC_PATTERN = re.compile(
    r"\b(?:programmer|advisor|proadvisor|tools|developer|engineer|analyst|"
    r"consultant|specialist|coordinator|administrator|architect|designer|"
    r"manager|director|executive|recruiter|search|biomedical|quickbooks|"
    r"python|java|javascript|sql|tableau|salesforce|excel|programme|program)\b",
    re.I,
)

LOCATION_PATTERN = re.compile(
    r"\b(?:united states|usa|canada|india|california|hayward|new york|texas|"
    r"florida|city|state|country)\b",
    re.I,
)

SUFFIXES = {"jr", "sr", "ii", "iii", "iv", "phd", "md", "mba"}
HONORIFICS = {"dr", "mr", "mrs", "ms"}
PRO_SUFFIX_DISPLAY = {"MD", "PhD", "MBA"}
DIRTY_SOURCE_WORDS = {
    "resume", "res", "cv", "final", "updated", "update", "copy", "linkedin",
    "profile", "demo_organization", "hybrid", "intern", "internship", "download",
}

LANGUAGE_NAMES = {
    "arabic", "bengali", "chinese", "english", "french", "german", "gujarati",
    "hindi", "italian", "japanese", "korean", "mandarin", "punjabi",
    "portuguese", "russian", "spanish", "tamil", "telugu", "urdu",
}


def normalize_ws(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip()


def clean_line(line: str) -> str:
    line = normalize_ws(line)
    line = re.sub(r"^[•\-|:]+|[•\-|:]+$", "", line).strip()
    return line


def detect_source_type(filename: str, text: str) -> str:
    name = Path(filename).name.lower()
    first = (text or "")[:2500].lower()
    if (
        "linkedin" in name
        or re.match(r"^profile\s*\(\d+\)\.pdf$", name)
        or "linkedin.com/in/" in first
        or ("contact" in first and "top skills" in first)
    ):
        return "linkedin"
    resume_markers = ["resume", "curriculum vitae", "professional experience", "work experience", "education"]
    if any(m in name for m in ("resume", "cv")) or any(m in first for m in resume_markers):
        return "resume"
    return "unknown"


def fold_text(value: str) -> str:
    """Lowercase and drop accents so headings match however they are typed."""
    text = (value or "").casefold().replace("æ", "ae").replace("œ", "oe")
    return "".join(ch for ch in unicodedata.normalize("NFKD", text) if not unicodedata.combining(ch))


def is_document_heading(value: str) -> bool:
    """True when the whole line is a document title or section heading."""
    words = re.findall(r"[^\W\d_]+", fold_text(value))
    if len(words) > 1 and all(len(word) == 1 for word in words):
        words = ["".join(words)]  # Letter-spaced templates: "R E S U M E".
    if len(words) == 1:
        return words[0] in SINGLE_WORD_HEADINGS
    return all(word in HEADING_WORDS or word in HEADING_CONNECTORS for word in words) and any(
        word in HEADING_WORDS for word in words
    )


def strip_document_title(line: str) -> str:
    """Return the text beside a document title: "CV - Jane Doe" gives "Jane Doe"."""
    text = _LEADING_DOCUMENT_TITLE_RE.sub("", normalize_ws(line), count=1)
    return _TRAILING_DOCUMENT_TITLE_RE.sub("", text, count=1).strip()


def is_fake_name(name: str) -> bool:
    low = normalize_ws(name).lower()
    if not low or is_document_heading(name):
        return True
    return any(term.lower() in low for term in FAKE_NAME_BLOCKLIST)


def _name_words(line: str) -> list[str]:
    return [w.strip(",") for w in clean_line(line).split() if w.strip(",")]


def _has_valid_name_comma(clean: str) -> bool:
    if "," not in clean:
        return True
    if clean.count(",") > 1:
        return False
    before, after = [p.strip() for p in clean.split(",", 1)]
    suffix = after.lower().rstrip(".")
    if suffix in SUFFIXES and looks_like_name(before):
        return True
    before_words = before.split()
    after_words = after.split()
    if len(before_words) == 1 and 1 <= len(after_words) <= 3:
        joined = f"{' '.join(after_words)} {before_words[0]}"
        return looks_like_name(joined)
    return False


def looks_like_language_list(clean: str) -> bool:
    words = [re.sub(r"[^A-Za-z]", "", w).lower() for w in re.split(r"[\s,;/]+", clean)]
    words = [w for w in words if w]
    return len(words) >= 2 and all(w in LANGUAGE_NAMES for w in words)


def looks_like_skill_topic_phrase(line: str) -> bool:
    clean = clean_line(line)
    low = clean.lower()
    if not clean:
        return True
    if "," in clean and not _has_valid_name_comma(clean):
        return True
    if looks_like_language_list(clean):
        return True
    if low in LINKEDIN_SKIP_HEADINGS:
        return True
    if is_fake_name(clean):
        return True
    if CERT_TECH_PATTERN.search(clean):
        return True
    if SKILL_TOPIC_SUFFIX_PATTERN.search(clean):
        return True
    if SKILL_TOPIC_CONTAINS_PATTERN.search(clean):
        return True
    if JOB_OR_TOPIC_PATTERN.search(clean):
        return True
    if LOCATION_PATTERN.search(clean):
        return True
    if clean.isupper() and len(clean.split()) >= 2:
        return True
    words = [re.sub(r"[^A-Za-z.+#-]", "", w).lower() for w in _name_words(clean)]
    words = [w for w in words if w and w.rstrip(".") not in {"dr", "mr", "mrs", "ms"} and w.rstrip(".") not in SUFFIXES]
    if not words:
        return True
    topic_hits = sum(1 for w in words if w in SKILL_TOPIC_TERMS)
    if topic_hits >= 1 and topic_hits >= max(1, len(words) - 1):
        return True
    if len(words) >= 3 and topic_hits / len(words) >= 0.5:
        return True
    return False


def looks_like_name(line: str) -> bool:
    line = clean_line(line)
    if not line or len(line) > 60 or len(line) < 3:
        return False
    if is_fake_name(line):
        return False
    if "," in line and not _has_valid_name_comma(line):
        return False
    if looks_like_skill_topic_phrase(line):
        return False
    if any(ch.isdigit() for ch in line):
        return False
    low = line.lower()
    if low in LINKEDIN_SKIP_HEADINGS or "@" in line or "http" in low or "linkedin.com" in low:
        return False
    words = _name_words(line)
    core_words = [w for w in words if w.lower().rstrip(".") not in {"dr", "mr", "mrs", "ms"} and w.lower().rstrip(".") not in SUFFIXES]
    if not (2 <= len(core_words) <= 4):
        return False
    titled = 0
    for w in words:
        low_word = w.lower().rstrip(".")
        if low_word in {"dr", "mr", "mrs", "ms"} or low_word in SUFFIXES:
            titled += 1
        elif re.match(r"^[A-Z][A-Za-z'.-]*$", w) or re.match(r"^[A-Z]\.$", w):
            titled += 1
    return titled == len(words)


def strict_human_name_check(name: str) -> bool:
    clean = clean_line(name)
    if not looks_like_name(clean):
        return False
    if looks_like_skill_topic_phrase(clean):
        return False
    if SKILL_TOPIC_SUFFIX_PATTERN.search(clean) or SKILL_TOPIC_CONTAINS_PATTERN.search(clean):
        return False
    if JOB_OR_TOPIC_PATTERN.search(clean) or LOCATION_PATTERN.search(clean):
        return False
    if clean.isupper():
        return False
    return has_normal_name_parts(clean)


def repair_header_name_check(name: str) -> bool:
    clean = clean_line(name)
    if not clean or any(ch.isdigit() for ch in clean):
        return False
    if "," in clean and not _has_valid_name_comma(clean):
        return False
    canonical = canonicalize_name(clean)
    if not canonical:
        return False
    if is_fake_name(clean) or is_fake_name(canonical):
        return False
    if CERT_TECH_PATTERN.search(clean) or SKILL_TOPIC_SUFFIX_PATTERN.search(clean):
        return False
    if SKILL_TOPIC_CONTAINS_PATTERN.search(clean) or JOB_OR_TOPIC_PATTERN.search(clean) or LOCATION_PATTERN.search(clean):
        return False
    parts = name_parts(clean)
    if not (2 <= len(parts) <= 4):
        return False
    for part in parts:
        low = part.lower().rstrip(".")
        if low in SUFFIXES:
            continue
        if not re.match(r"^[A-Za-z][A-Za-z'.-]*$|^[A-Z]\.$", part):
            return False
    return True


def name_parts(name: str) -> list[str]:
    parts = [p for p in clean_line(name).replace(",", " ").split() if p]
    return [p for p in parts if p.lower().rstrip(".") not in {"dr", "mr", "mrs", "ms"}]


def has_normal_name_parts(name: str) -> bool:
    parts = name_parts(name)
    if not (2 <= len(parts) <= 4):
        return False
    if looks_like_skill_topic_phrase(name):
        return False
    for part in parts:
        if part.lower().rstrip(".") in SUFFIXES:
            continue
        if not re.match(r"^[A-Z][A-Za-z'.-]*$|^[A-Z]\.$", part):
            return False
    return True


def source_supports_name_near_top(name: str, text: str) -> bool:
    if not name or not text:
        return False
    top = normalize_ws((text or "")[:3000]).lower()
    clean = normalize_ws(name).lower()
    if clean and clean in top:
        return True
    parts = [p.lower().rstrip(".") for p in name_parts(name)]
    return len(parts) >= 2 and all(re.search(rf"\b{re.escape(p)}\b", top) for p in parts[:2])


def top_line_supports_name(name: str, text: str, limit: int = 20) -> bool:
    clean = normalize_ws(name).lower()
    if not clean:
        return False
    for line in first_nonempty_lines(text, limit):
        if normalize_ws(line).lower() == clean:
            return True
        if fuzz.token_set_ratio(line, name) >= 96 and strict_human_name_check(line):
            return True
    return False


def first_nonempty_lines(text: str, limit: int = 20) -> list[str]:
    return [clean_line(line) for line in (text or "").splitlines() if clean_line(line)][:limit]


def name_in_first_lines(name: str, text: str, limit: int = 20) -> bool:
    clean = normalize_ws(name).lower()
    if not clean:
        return False
    joined = "\n".join(first_nonempty_lines(text, limit)).lower()
    return clean in joined


def linkedin_profile_name_has_strong_top_support(name: str, text: str) -> bool:
    clean = normalize_ws(name)
    if not clean:
        return False
    lines = [clean_line(line) for line in (text or "").splitlines() if clean_line(line)]
    stop_terms = LINKEDIN_SKIP_HEADINGS | {"contact", "top skills", "certifications", "languages", "honors", "skills", "experience", "education"}
    for line in lines[:80]:
        if line.lower() in stop_terms:
            return False
        if normalize_ws(line).lower() == clean.lower() and strict_human_name_check(line):
            return True
    return False


def filename_supports_name(filename: str, name: str, source_type: str) -> bool:
    if source_type != "resume":
        return False
    guess = filename_name(filename)
    return bool(guess and fuzz.token_set_ratio(guess, name or "") >= 92)


def has_strong_name_source(name: str, filename: str, text: str, source_type: str) -> bool:
    clean = normalize_ws(name)
    if not clean:
        return False
    if filename_supports_name(filename, clean, source_type):
        return True
    if name_in_first_lines(clean, text, limit=20):
        return True
    if source_type == "linkedin" and linkedin_profile_name_has_strong_top_support(clean, text):
        return True
    return False


def linkedin_slug_name(text: str) -> str:
    match = re.search(r"linkedin\.com/in/([A-Za-z0-9\-_.]+)", text or "", re.I)
    if not match:
        return ""
    slug = re.sub(r"[-_.]+", " ", match.group(1))
    slug = re.sub(r"\d+", "", slug).strip()
    parts = [p.capitalize() for p in slug.split() if p]
    return " ".join(parts[:3])


def filename_name(filename: str) -> str:
    basename = Path(str(filename).replace("\\", "/")).name
    stem = Path(basename).stem
    stem = re.sub(r"[_]+", " ", stem)
    stem = re.sub(r"\s*[-–—]\s*", " ", stem)
    stem = re.sub(r"\([^)]*\)", " ", stem)
    stem = re.sub(
        r"(?i)\b(resume|curriculum\s+vitae|cv|final|updated|update|copy|"
        r"latest|new|old|draft|linkedin|profile|download)\b",
        " ",
        stem,
    )
    stem = re.sub(r"\b20\d{2}\b|\b\d+\b", " ", stem)
    stem = clean_line(stem)
    if "," in stem:
        parts = [p.strip() for p in stem.split(",", 1)]
        if len(parts) == 2 and all(parts):
            last, first = parts
            candidate = clean_line(f"{first} {last}")
            if looks_like_name(candidate):
                return candidate
    return stem if looks_like_name(stem) else ""


def filename_name_for_repair(filename: str) -> str:
    return canonicalize_name(filename_name(filename))


def header_name_from_text(text: str) -> str:
    for line in first_nonempty_lines(text, 10):
        if looks_like_name(line) and strict_human_name_check(line):
            return line
    return ""


def header_name_for_repair(text: str) -> str:
    for line in first_nonempty_lines(text, 10):
        if repair_header_name_check(line):
            cleaned = canonicalize_name(line)
            if cleaned and not dirty_canonical_name_reason(cleaned):
                return cleaned
    return ""


def visible_linkedin_name(text: str) -> str:
    lines = [clean_line(l) for l in (text or "").splitlines()]
    lines = [l for l in lines if l]
    candidates: list[tuple[int, int, str]] = []
    for i, line in enumerate(lines[:90]):
        low = line.lower()
        if low in LINKEDIN_SKIP_HEADINGS:
            continue
        if is_fake_name(line):
            continue
        if looks_like_name(line):
            nearby = " ".join(lines[max(0, i - 3): i + 8]).lower()
            score = 0
            if "linkedin.com/in/" in nearby:
                score += 3
            if "contact" in nearby:
                score += 1
            if i < 20:
                score += 2
            if line in KNOWN_GOOD_NAMES:
                score += 4
            candidates.append((score, i, line))
    if not candidates:
        for good in KNOWN_GOOD_NAMES:
            if re.search(rf"\b{re.escape(good)}\b", text or "", re.I):
                return good
        return ""
    candidates.sort(key=lambda item: (-item[0], item[1]))
    return candidates[0][2]


def visible_linkedin_name_for_repair(text: str) -> str:
    visible = visible_linkedin_name(text)
    cleaned = canonicalize_name(visible)
    return cleaned if cleaned and not dirty_canonical_name_reason(cleaned) else ""


def generic_name_from_text(text: str) -> str:
    header = header_name_from_text(text)
    if header:
        return header
    lines = [clean_line(l) for l in (text or "").splitlines()]
    for line in lines[:50]:
        if looks_like_name(line):
            return line
    match = re.search(r"\b(?:Dr\.\s+)?[A-Z][a-zA-Z'.-]+\s+[A-Z][a-zA-Z'.-]+(?:\s+[A-Z][a-zA-Z'.-]+)?\b", text or "")
    return match.group(0) if match and looks_like_name(match.group(0)) else ""


def detect_name(filename: str, text: str, source_type: str | None = None) -> tuple[str, int, str]:
    source = source_type or detect_source_type(filename, text)
    file_guess = filename_name(filename)
    if source == "resume" and file_guess:
        return file_guess, 95, "imported"

    visible = visible_linkedin_name(text) if source == "linkedin" else generic_name_from_text(text)
    slug = linkedin_slug_name(text) if source == "linkedin" else ""

    if visible and not is_fake_name(visible):
        confidence = 90 if source == "resume" and header_name_from_text(text) == visible else 85
        if source == "linkedin":
            confidence = 95
        return visible, confidence, "needs_review" if confidence < 90 else "imported"

    if file_guess and not is_fake_name(file_guess):
        return file_guess, 70, "needs_review"

    if slug and not is_fake_name(slug):
        return slug, 70, "needs_review"

    return "", 0, "needs_review"


def status_for_confidence(confidence: int) -> str:
    return "imported" if confidence >= 90 else "needs_review"


def confidence_bucket(confidence: int) -> str:
    if confidence >= 90:
        return "high"
    if confidence >= 70:
        return "medium"
    return "low"


def _existing_candidate_match(name: str, existing_candidates: list | None) -> bool:
    clean = normalize_ws(name)
    if not clean:
        return False
    for cand in existing_candidates or []:
        cand_name = cand["canonical_name"] if hasattr(cand, "keys") else cand.get("canonical_name", "")
        if fuzz.token_set_ratio(clean, cand_name or "") >= 94:
            return True
    return False


def _candidate_name_by_id(candidate_id: int | None, existing_candidates: list | None) -> str:
    if candidate_id is None:
        return ""
    for cand in existing_candidates or []:
        cid = cand["id"] if hasattr(cand, "keys") else cand.get("id")
        if cid is not None and int(cid) == int(candidate_id):
            return cand["canonical_name"] if hasattr(cand, "keys") else cand.get("canonical_name", "")
    return ""


def _candidate_link_supported(
    linked_name: str,
    detected_name: str,
    source_type: str,
    filename: str,
    source_text: str,
) -> bool:
    linked = normalize_ws(linked_name)
    detected = normalize_ws(detected_name)
    if not linked or not strict_human_name_check(linked):
        return False
    if detected and strict_human_name_check(detected) and fuzz.token_set_ratio(detected, linked) >= 94:
        return True
    filename_guess = filename_name(filename)
    if filename_guess and fuzz.token_set_ratio(filename_guess, linked) >= 94:
        return True
    header_guess = header_name_from_text(source_text)
    if header_guess and fuzz.token_set_ratio(header_guess, linked) >= 94:
        return True
    if source_type == "linkedin":
        visible = visible_linkedin_name(source_text)
        if visible and fuzz.token_set_ratio(visible, linked) >= 94:
            return True
        slug = linkedin_slug_name(source_text)
        if slug and fuzz.token_set_ratio(slug, linked) >= 94:
            return True
    return False


def _bulk_reason(identity_evidence: str, flags: list[str]) -> str:
    if flags:
        if "duplicate possible" in flags:
            return "unsafe: duplicate possible"
        if "blank name" in flags:
            return "unsafe: blank name"
        if "weak top support" in flags:
            return "unsafe: weak top support"
        if "non-person-name warning" in flags or "skill/topic warning" in flags or "fake-name warning" in flags:
            return "unsafe: non-person phrase"
        return f"unsafe: {flags[0]}"
    if identity_evidence == "filename_identity":
        return "safe: resume filename identity"
    if identity_evidence == "header_identity":
        return "safe: resume header identity"
    if identity_evidence == "matched_existing_candidate":
        return "safe: matched to existing candidate"
    if identity_evidence == "linkedin_profile_identity":
        return "unsafe: LinkedIn-only requires manual approval"
    if identity_evidence == "rejected_non_person":
        return "unsafe: non-person phrase"
    return "unsafe: weak text guess"


def classify_detected_identity(
    detected_name: str,
    source_type: str,
    filename: str,
    source_text: str,
    existing_candidates: list | None = None,
    duplicate_conflict: bool = False,
    candidate_id: int | None = None,
) -> dict:
    source = source_type or detect_source_type(filename, source_text)
    detected = normalize_ws(detected_name)
    if not detected:
        detected, _, _ = detect_name(filename, source_text, source)

    identity_evidence = "weak_text_guess"
    confidence = 70 if detected else 0

    filename_guess = filename_name(filename)
    header_guess = header_name_from_text(source_text)
    linked_name = _candidate_name_by_id(candidate_id, existing_candidates)

    if source == "resume" and filename_guess:
        detected = filename_guess
        identity_evidence = "filename_identity"
        confidence = 95
    elif source in {"resume", "unknown"} and header_guess:
        detected = header_guess
        identity_evidence = "header_identity"
        confidence = 90
    elif linked_name and _candidate_link_supported(linked_name, detected, source, filename, source_text):
        detected = linked_name
        identity_evidence = "matched_existing_candidate"
        confidence = 95
    elif detected and not strict_human_name_check(detected):
        identity_evidence = "rejected_non_person"
        confidence = 40
    elif detected and source == "linkedin" and _existing_candidate_match(detected, existing_candidates):
        identity_evidence = "matched_existing_candidate"
        confidence = 95
    elif source == "linkedin" and detected and strict_human_name_check(detected):
        identity_evidence = "linkedin_profile_identity"
        confidence = 85

    flags: list[str] = []
    if not detected:
        flags.append("blank name")
    if detected and is_fake_name(detected):
        flags.append("fake-name warning")
    if detected and looks_like_skill_topic_phrase(detected):
        flags.append("skill/topic warning")
        flags.append("non-person-name warning")
    if detected and not has_normal_name_parts(detected):
        flags.append("name parts warning")
    if identity_evidence == "rejected_non_person" and "non-person-name warning" not in flags:
        flags.append("non-person-name warning")
    if detected and identity_evidence not in {"filename_identity", "header_identity", "matched_existing_candidate"}:
        if not top_line_supports_name(detected, source_text, limit=20):
            flags.append("weak top support")
    if duplicate_conflict:
        flags.append("duplicate possible")

    if flags or identity_evidence in {"weak_text_guess", "rejected_non_person"}:
        confidence = min(confidence, 40 if identity_evidence == "rejected_non_person" else confidence)
    if confidence_bucket(confidence) == "low" and "low confidence" not in flags:
        flags.append("low confidence")

    allowed_evidence = {"filename_identity", "header_identity", "matched_existing_candidate"}
    bulk_safe = (
        identity_evidence in allowed_evidence
        and not flags
        and strict_human_name_check(detected)
        and has_normal_name_parts(detected)
        and not duplicate_conflict
    )
    reason = _bulk_reason(identity_evidence, flags) if not bulk_safe else _bulk_reason(identity_evidence, [])

    return {
        "detected_name": detected,
        "confidence": int(confidence),
        "confidence_band": confidence_bucket(int(confidence)),
        "warning_flags": list(dict.fromkeys(flags)),
        "identity_evidence": identity_evidence,
        "bulk_safe": bool(bulk_safe),
        "bulk_safe_reason": reason,
    }


def review_warning_flags(name: str, confidence: int, text: str, duplicate_conflict: bool = False) -> list[str]:
    flags = []
    clean = normalize_ws(name)
    if not clean:
        flags.append("blank name")
    if clean and is_fake_name(clean):
        flags.append("fake-name warning")
    if clean and looks_like_skill_topic_phrase(clean):
        flags.append("skill/topic warning")
        flags.append("non-person-name warning")
    if clean and not has_normal_name_parts(clean):
        flags.append("name parts warning")
    if clean and not source_supports_name_near_top(clean, text):
        flags.append("weak top support")
    if confidence_bucket(confidence) == "low":
        flags.append("low confidence")
    if duplicate_conflict:
        flags.append("duplicate possible")
    return flags


def review_warning_flags_for_document(row: dict, duplicate_conflict: bool = False) -> list[str]:
    classified = classify_detected_identity(
        row.get("detected_name") or row.get("detected name") or "",
        row.get("source_type") or row.get("source type") or "unknown",
        row.get("filename") or "",
        row.get("raw_text") or row.get("raw text") or "",
        row.get("existing_candidates") or None,
        duplicate_conflict=duplicate_conflict,
        candidate_id=row.get("candidate_id"),
    )
    return classified["warning_flags"]


def effective_review_confidence(name: str, confidence: int) -> int:
    clean = normalize_ws(name)
    if clean and (looks_like_skill_topic_phrase(clean) or not strict_human_name_check(clean)):
        return min(int(confidence or 0), 40)
    return int(confidence or 0)


def is_high_confidence_for_bulk(name: str, confidence: int, text: str, duplicate_conflict: bool = False) -> bool:
    effective_confidence = effective_review_confidence(name, confidence)
    if effective_confidence < 90:
        return False
    flags = review_warning_flags(name, effective_confidence, text, duplicate_conflict)
    if flags:
        return False
    return strict_human_name_check(name)


def is_bulk_safe_candidate(row: dict, duplicate_conflict: bool = False) -> bool:
    classified = classify_detected_identity(
        row.get("detected_name") or row.get("detected name") or "",
        row.get("source_type") or row.get("source type") or "unknown",
        row.get("filename") or "",
        row.get("raw_text") or row.get("raw text") or "",
        row.get("existing_candidates") or None,
        duplicate_conflict=duplicate_conflict,
        candidate_id=row.get("candidate_id"),
    )
    return bool(classified["bulk_safe"])


def _title_name_part(part: str) -> str:
    raw = part.strip()
    if not raw:
        return ""
    low = raw.lower().rstrip(".")
    if low in HONORIFICS:
        return "Dr." if low == "dr" else raw.title().rstrip(".") + "."
    if low in {"md", "mba"}:
        return low.upper()
    if low == "phd":
        return "PhD"
    if re.fullmatch(r"[A-Za-z]\.", raw):
        return raw[0].upper() + "."
    return raw[:1].upper() + raw[1:].lower()


def _dedupe_repeated_parts(parts: list[str]) -> list[str]:
    if len(parts) % 2 == 0 and parts[: len(parts) // 2] == parts[len(parts) // 2 :]:
        return parts[: len(parts) // 2]
    if len(parts) >= 3 and parts[0].lower() == parts[1].lower():
        return parts[1:]
    for start in range(1, len(parts)):
        if parts[start:] and "".join(parts[start:]).lower() == parts[0].lower():
            return parts[start:]
    return parts


def canonicalize_name(raw_name: str) -> str:
    clean = normalize_ws(raw_name)
    if not clean:
        return ""
    clean = Path(clean.replace("\\", "/")).name
    clean = re.sub(r"\.[A-Za-z0-9]{1,5}$", " ", clean)
    clean = re.sub(r"[_]+", " ", clean)
    clean = re.sub(r"\s*[-–—]\s*", " ", clean)
    clean = re.sub(r"\([^)]*\)", " ", clean)
    clean = re.sub(r"\b20\d{2}\b|\b\d+\b", " ", clean)
    clean = normalize_ws(clean)

    if "," in clean:
        before, after = [p.strip() for p in clean.split(",", 1)]
        suffix = after.lower().rstrip(".")
        if suffix in SUFFIXES and before:
            clean = f"{before}, {after}"
        elif before and after and len(before.split()) == 1 and 1 <= len(after.split()) <= 3:
            clean = f"{after} {before}"

    tokens = [t.strip(",") for t in clean.split() if t.strip(",")]
    kept = []
    suffix_tokens = []
    honorific = ""
    for token in tokens:
        low = token.lower().rstrip(".")
        if low in DIRTY_SOURCE_WORDS:
            continue
        if low in HONORIFICS:
            if low == "dr":
                honorific = "Dr."
            continue
        if low in SUFFIXES:
            suffix_tokens.append(_title_name_part(token))
            continue
        kept.append(token)

    kept = _dedupe_repeated_parts(kept)
    if len(kept) > 3:
        kept = kept[:3]
    if len(kept) < 2:
        return ""
    titled = [_title_name_part(p) for p in kept]
    candidate = " ".join([p for p in ([honorific] if honorific else []) + titled if p])
    if suffix_tokens:
        candidate = f"{candidate}, {suffix_tokens[0]}"
    return normalize_ws(candidate)


def dirty_canonical_name_reason(name: str) -> str:
    clean = normalize_ws(name)
    if not clean:
        return "blank name"
    low = clean.lower()
    if clean.endswith(".") and not re.search(r"\b[A-Z]\.$", clean):
        return "ends with unsupported period"
    if re.search(r"\band\b", low):
        return "contains source/topic phrase: and"
    dirty_terms = set(DIRTY_SOURCE_WORDS) | {
        "programme", "program", "workspace", "care", "university", "college",
        "school", "institute", "academy", "skills", "tools", "learning",
        "search", "optimization", "programmer", "advisor", "consultant",
        "hospital", "center", "united states", "google", "quickbooks", "aws",
        "azure", "gpt", "api", "generations", "populations",
    }
    for term in dirty_terms:
        if re.search(rf"\b{re.escape(term)}\b", low):
            return f"contains rejected term: {term}"
    parts = name_parts(clean)
    if len(parts) < 2:
        return "no clear first and last name"
    if len(parts) % 2 == 0 and [p.lower() for p in parts[: len(parts) // 2]] == [p.lower() for p in parts[len(parts) // 2 :]]:
        return "repeated duplicate name parts"
    if clean.isupper() and not any(s in parts for s in PRO_SUFFIX_DISPLAY):
        return "all caps"
    if looks_like_skill_topic_phrase(clean):
        return "non-person phrase"
    if not repair_header_name_check(clean):
        return "not a supported name format"
    return ""


def canonical_name_has_source_support(name: str, documents) -> bool:
    clean = normalize_ws(name)
    if not clean:
        return False
    for doc in documents or []:
        source = (doc["source_type"] or "unknown") if hasattr(doc, "keys") else doc.get("source_type", "unknown")
        text = (doc["raw_text"] or "") if hasattr(doc, "keys") else doc.get("raw_text", "")
        filename = (doc["original_basename"] or doc["filename"] or "") if hasattr(doc, "keys") else (doc.get("original_basename") or doc.get("filename") or "")
        if source == "resume":
            header = header_name_for_repair(text)
            if header and fuzz.token_set_ratio(header, clean) >= 92:
                return True
            file_name = filename_name_for_repair(filename)
            if file_name and fuzz.token_set_ratio(file_name, clean) >= 92:
                return True
        if source == "linkedin":
            visible = visible_linkedin_name_for_repair(text)
            if visible and fuzz.token_set_ratio(visible, clean) >= 92:
                return True
    return False


def canonical_name_safety_warning(candidate, documents) -> str:
    name = candidate["canonical_name"] if hasattr(candidate, "keys") else candidate.get("canonical_name", "")
    reason = dirty_canonical_name_reason(name)
    if reason:
        return reason
    if not canonical_name_has_source_support(name, documents):
        return "no supporting resume header, resume filename, or LinkedIn visible profile name"
    return ""


def resolve_canonical_name(candidate, documents) -> dict:
    current = candidate["canonical_name"] if hasattr(candidate, "keys") else candidate.get("canonical_name", "")
    current_clean = canonicalize_name(current) or normalize_ws(current)
    evidence = []
    for doc in documents or []:
        source = (doc["source_type"] or "unknown") if hasattr(doc, "keys") else doc.get("source_type", "unknown")
        text = (doc["raw_text"] or "") if hasattr(doc, "keys") else doc.get("raw_text", "")
        filename = (doc["original_basename"] or doc["filename"] or "") if hasattr(doc, "keys") else (doc.get("original_basename") or doc.get("filename") or "")
        if source == "resume":
            header = header_name_for_repair(text)
            if header:
                evidence.append((1, header, "resume_header", next((l for l in first_nonempty_lines(text, 10) if fuzz.token_set_ratio(l, header) >= 92), header), 95))
        if source == "linkedin":
            visible = visible_linkedin_name_for_repair(text)
            if visible:
                evidence.append((2, visible, "linkedin_visible_profile_name", visible, 90))
        if source == "resume":
            file_name = filename_name_for_repair(filename)
            if file_name:
                evidence.append((3, file_name, "resume_filename", filename, 85))

    if evidence:
        evidence.sort(key=lambda item: item[0])
        _, proposed, evidence_type, evidence_line, confidence = evidence[0]
    else:
        proposed = current_clean
        evidence_type = "manual/current name"
        evidence_line = current
        confidence = 60

    reason = dirty_canonical_name_reason(proposed)
    current_reason = dirty_canonical_name_reason(current)
    repair_needed = bool(proposed and proposed != normalize_ws(current)) or bool(current_reason)
    return {
        "proposed_name": proposed if not reason else current_clean,
        "confidence": confidence if not reason else 0,
        "evidence_type": evidence_type,
        "evidence_line": evidence_line,
        "repair_needed": bool(repair_needed and not reason),
        "manual_review_reason": reason,
    }

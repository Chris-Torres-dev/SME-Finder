from __future__ import annotations

import json
import os
import re
import ipaddress
import socket
from dataclasses import asdict, dataclass, field
from typing import Any

import requests
from urllib.parse import urlsplit
from security.redaction import redact_secret_text

try:
    import streamlit as st
except Exception:  # pragma: no cover - streamlit may be absent in tests
    st = None


VALID_CATEGORIES = {"skill", "tool", "domain", "credential", "experience", "soft_skill"}
VALID_IMPORTANCE = {"required", "preferred", "common"}
LAST_WEB_RESEARCH_ERROR = ""

ROLE_RESEARCH_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "role_query": {"type": "string"},
        "normalized_role": {"type": "string"},
        "role_family": {"type": "string"},
        "seniority": {"type": ["string", "null"]},
        "direct_requirements": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "requirement": {"type": "string"},
                    "category": {"type": "string", "enum": sorted(VALID_CATEGORIES)},
                    "importance": {"type": "string", "enum": sorted(VALID_IMPORTANCE)},
                    "search_terms": {"type": "array", "items": {"type": "string"}},
                    "evidence_rules": {"type": "string"},
                },
                "required": ["requirement", "category", "importance", "search_terms", "evidence_rules"],
            },
        },
        "related_requirements": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "requirement": {"type": "string"},
                    "category": {"type": "string", "enum": sorted(VALID_CATEGORIES)},
                    "why_related": {"type": "string"},
                    "search_terms": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["requirement", "category", "why_related", "search_terms"],
            },
        },
        "disqualifiers_or_not_enough": {"type": "array", "items": {"type": "string"}},
        "common_titles": {"type": "array", "items": {"type": "string"}},
        "summary": {"type": "string"},
        "sources": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "url": {"type": "string"},
                    "snippet": {"type": "string"},
                },
                "required": ["title", "url", "snippet"],
            },
        },
        "web_used": {"type": "boolean"},
        "fallback_used": {"type": "boolean"},
    },
    "required": [
        "normalized_role",
        "role_family",
        "direct_requirements",
        "related_requirements",
        "disqualifiers_or_not_enough",
        "common_titles",
        "summary",
        "sources",
        "web_used",
        "fallback_used",
    ],
}

CERT_RESEARCH_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "cert_query": {"type": "string"},
        "target_role": {"type": "string"},
        "stronger_cert": {"type": "string"},
        "comparison": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "cert": {"type": "string"},
                    "best_for": {"type": "string"},
                    "strength": {"type": "string"},
                    "limitation": {"type": "string"},
                },
                "required": ["cert", "best_for", "strength", "limitation"],
            },
        },
        "summary": {"type": "string"},
        "sources": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "url": {"type": "string"},
                },
                "required": ["title", "url"],
            },
        },
        "web_used": {"type": "boolean"},
        "fallback_used": {"type": "boolean"},
    },
    "required": ["target_role", "stronger_cert", "comparison", "summary", "sources", "web_used", "fallback_used"],
}


@dataclass
class RoleRequirement:
    requirement: str
    category: str
    importance: str = "common"
    search_terms: list[str] = field(default_factory=list)
    evidence_rules: str = ""
    why_related: str = ""


@dataclass
class RoleResearch:
    role_query: str
    normalized_role: str
    role_family: str
    seniority: str | None
    direct_requirements: list[dict[str, Any]]
    related_requirements: list[dict[str, Any]]
    disqualifiers_or_not_enough: list[str]
    common_titles: list[str]
    summary: str
    sources: list[dict[str, str]]
    web_used: bool
    fallback_used: bool
    web_search_queries: list[str] = field(default_factory=list)
    last_error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class CertResearch:
    cert_query: str
    target_role: str
    stronger_cert: str
    comparison: list[dict[str, str]]
    summary: str
    sources: list[dict[str, str]]
    web_used: bool
    fallback_used: bool
    web_search_queries: list[str] = field(default_factory=list)
    last_error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _secret(name: str) -> str:
    value = os.getenv(name, "")
    if value:
        return value.strip()
    if st is None:
        return ""
    try:
        return str(st.secrets.get(name, "") or "").strip()
    except Exception:
        return ""


def web_search_enabled(default: bool = True) -> bool:
    value = _secret("WEB_SEARCH_ENABLED")
    if not value:
        return default
    return value.lower() in {"1", "true", "yes", "on"}


def web_search_provider() -> str:
    return _secret("WEB_SEARCH_PROVIDER") or "gemini_grounding"


def web_search_model() -> str:
    return _secret("WEB_SEARCH_MODEL") or "gemini-3.5-flash"


def web_status() -> dict[str, str | bool]:
    enabled = web_search_enabled(default=False)
    key_present = bool(_secret("GEMINI_API_KEY") or _secret("GOOGLE_API_KEY"))
    provider = web_search_provider()
    return {
        "enabled_present": bool(_secret("WEB_SEARCH_ENABLED")),
        "enabled": enabled,
        "available": enabled and key_present,
        "provider_present": bool(_secret("WEB_SEARCH_PROVIDER")),
        "provider": "Gemini grounding" if provider == "gemini_grounding" else provider,
        "model": web_search_model(),
        "gemini_key_present": key_present,
        "grounding_available": enabled and key_present and provider == "gemini_grounding",
        "last_error": LAST_WEB_RESEARCH_ERROR,
    }


def role_research_status(*, company_gemini_available: bool = False) -> dict[str, str | bool]:
    status = web_status()
    deployment_live = bool(status["grounding_available"])
    if deployment_live:
        return {
            **status,
            "live_role_research": True,
            "company_gemini_available": company_gemini_available,
            "reason": "live role research available",
        }
    if company_gemini_available:
        return {
            **status,
            "live_role_research": False,
            "company_gemini_available": True,
            "reason": "AI-generated role criteria available; live web unavailable",
        }
    return {
        **status,
        "live_role_research": False,
        "company_gemini_available": False,
        "reason": "fallback role criteria only",
    }


def _record_web_error(exc: Exception | str) -> None:
    global LAST_WEB_RESEARCH_ERROR
    text = redact_secret_text(str(exc))
    text = re.sub(r"AIza[0-9A-Za-z_-]+|[A-Za-z0-9_-]{30,}", "[redacted]", text)
    LAST_WEB_RESEARCH_ERROR = text[:180]


def clear_last_web_error() -> None:
    global LAST_WEB_RESEARCH_ERROR
    LAST_WEB_RESEARCH_ERROR = ""


def _field(obj: Any, name: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _as_list(value: Any) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, list):
        return value
    if isinstance(value, tuple):
        return list(value)
    return [value]


def _grounding_web_info(response: Any) -> dict[str, Any]:
    candidates = _as_list(_field(response, "candidates", []))
    metadata = _field(candidates[0], "grounding_metadata") if candidates else None
    if metadata is None and candidates:
        metadata = _field(candidates[0], "groundingMetadata")
    queries = [
        _title(query)
        for query in _as_list(_field(metadata, "web_search_queries", _field(metadata, "webSearchQueries", [])))
        if _title(query)
    ]
    sources: list[dict[str, str]] = []
    for chunk in _as_list(_field(metadata, "grounding_chunks", _field(metadata, "groundingChunks", []))):
        web = _field(chunk, "web")
        if not web:
            continue
        url = _title(_field(web, "uri", _field(web, "url", "")))[:500]
        title = _title(_field(web, "title", ""))[:160]
        if url:
            sources.append({"title": title or url, "url": url, "snippet": ""})
    seen_urls: set[str] = set()
    deduped_sources = []
    for source in sources:
        url = source.get("url", "")
        if url in seen_urls:
            continue
        seen_urls.add(url)
        deduped_sources.append(source)
    return {
        "web_used": bool(queries or deduped_sources),
        "web_search_queries": list(dict.fromkeys(queries)),
        "sources": deduped_sources,
    }


def _interaction_search_queries(interaction: Any) -> list[str]:
    queries: list[str] = []
    for step in _as_list(_field(interaction, "steps", [])):
        if _field(step, "type") != "google_search_call":
            continue
        arguments = _field(step, "arguments", _field(step, "args", {}))
        for query in _as_list(_field(arguments, "queries", [])):
            cleaned = _title(query)
            if cleaned:
                queries.append(cleaned)
    return list(dict.fromkeys(queries))


def _annotation_url(annotation: Any) -> tuple[str, str] | None:
    citation = _field(annotation, "url_citation")
    if citation is None:
        citation = _field(annotation, "urlCitation")
    if citation is None:
        return None
    url = _title(_field(citation, "url", _field(citation, "uri", "")))[:500]
    title = _title(_field(citation, "title", ""))[:160]
    if not url:
        return None
    return title or url, url


def _interaction_citation_sources(interaction: Any) -> list[dict[str, str]]:
    sources: list[dict[str, str]] = []
    for step in _as_list(_field(interaction, "steps", [])):
        if _field(step, "type") != "model_output":
            continue
        annotations = _as_list(_field(step, "annotations", []))
        for output in _as_list(_field(step, "output", [])):
            annotations.extend(_as_list(_field(output, "annotations", [])))
            for content in _as_list(_field(output, "content", [])):
                annotations.extend(_as_list(_field(content, "annotations", [])))
        for annotation in annotations:
            cited = _annotation_url(annotation)
            if cited:
                title, url = cited
                sources.append({"title": title, "url": url, "snippet": ""})
    seen_urls: set[str] = set()
    deduped = []
    for source in sources:
        url = source["url"]
        if url in seen_urls:
            continue
        seen_urls.add(url)
        deduped.append(source)
    return deduped


def _interaction_web_info(interaction: Any) -> dict[str, Any]:
    queries = _interaction_search_queries(interaction)
    return {
        "web_used": bool(queries),
        "web_search_queries": queries,
        "sources": _interaction_citation_sources(interaction),
    }


def _normalize_text(text: str) -> str:
    text = re.sub(r"[^a-z0-9+#/.\s-]+", " ", str(text or "").lower())
    return re.sub(r"\s+", " ", text).strip()


def _title(text: str) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip().strip(" .,:;-")


def _terms(*items: str) -> list[str]:
    seen: list[str] = []
    for item in items:
        cleaned = _title(item)
        if cleaned and cleaned.lower() not in {term.lower() for term in seen}:
            seen.append(cleaned)
    return seen


def _fallback_requirements(role_query: str, *, job_description: str = "") -> RoleResearch:
    role_norm = _normalize_text(role_query or job_description or "general role")
    jd_norm = _normalize_text(job_description)
    combined = f"{role_norm} {jd_norm}".strip()
    seniority = None
    if re.search(r"\b(entry level|junior|intern|internship)\b", combined):
        seniority = "entry-level"
    elif re.search(r"\b(senior|lead|manager|director)\b", combined):
        seniority = "senior/lead"

    direct: list[dict[str, Any]] = []
    related: list[dict[str, Any]] = []

    def add_direct(requirement: str, category: str, *terms: str, importance: str = "common", evidence_rules: str = "") -> None:
        direct.append(
            {
                "requirement": requirement,
                "category": category,
                "importance": importance,
                "search_terms": _terms(requirement, *terms),
                "evidence_rules": evidence_rules or f"Visible evidence should mention {requirement} or close role-specific terms.",
            }
        )

    def add_related(requirement: str, category: str, why_related: str, *terms: str) -> None:
        related.append(
            {
                "requirement": requirement,
                "category": category,
                "why_related": why_related,
                "search_terms": _terms(requirement, *terms),
            }
        )

    role_family = "General"
    common_titles = [_title(role_query) or "General role"]

    if "finance" in combined or "accounting" in combined or "investment" in combined:
        role_family = "Finance"
        common_titles = ["Financial Analyst", "Finance Associate", "Accounting Analyst", "Business Analyst"]
        add_direct("financial analysis", "skill", "finance", "budgeting", "forecasting", "accounting", "investment", importance="required")
        add_direct("budgeting and forecasting", "skill", "budget", "forecast", "variance analysis")
        add_direct("financial modeling", "skill", "financial model", "valuation model")
        add_related("data analysis and reporting", "skill", "Analytics and reporting often support finance work.", "analytics", "dashboard", "dashboards", "SQL", "Tableau", "Excel", "Power BI")
        add_related("business operations", "domain", "Operations evidence can transfer to finance process support.", "business", "operations", "process improvement")
        add_related("compliance or audit", "domain", "Controls, audit, and compliance are adjacent to finance roles.", "audit", "compliance", "risk")
    elif "nonprofit" in combined or "program coordination" in combined or "community outreach" in combined:
        role_family = "Nonprofit/programs"
        common_titles = ["Program Coordinator", "Nonprofit Program Assistant", "Community Outreach Coordinator"]
        add_direct("program coordination", "experience", "program coordinator", "coordinated", "organized", "operations", importance="required")
        add_direct("nonprofit or community outreach", "domain", "nonprofit", "community outreach", "volunteer", "grant")
        add_related("stakeholder communication", "soft_skill", "Communication with partners and participants supports program roles.", "stakeholder", "communication", "collaborated")
        add_related("project management", "skill", "Project management is adjacent to coordinating programs.", "project management", "scheduling", "planning")
    elif "healthcare" in combined or "clinical" in combined or "hospital" in combined or "patient" in combined:
        role_family = "Healthcare"
        common_titles = ["Healthcare Data Analyst", "Clinical Analyst", "Healthcare Operations Analyst"]
        add_direct("healthcare domain experience", "domain", "healthcare", "clinical", "hospital", "patient", "medical", importance="required")
        add_direct("data analysis", "skill", "analytics", "SQL", "dashboard", "reporting")
        add_related("compliance and privacy", "domain", "Healthcare roles often value regulated data and privacy awareness.", "HIPAA", "compliance", "quality")
        add_related("research or public health", "domain", "Research and public health work can be adjacent.", "research", "public health", "study")
    elif re.search(r"\b(ai|artificial intelligence|machine learning|ml|llm)\b", combined) and re.search(
        r"\b(engineer|engineering|developer|software)\b", combined
    ):
        role_family = "AI engineering"
        common_titles = ["AI Engineer", "Machine Learning Engineer", "Software Engineer, AI", "Data/AI Engineer"]
        add_direct("AI or machine learning", "domain", "AI", "machine learning", "ML", "LLM", "generative AI", importance="required")
        add_direct("Python programming", "skill", "Python", importance="required")
        add_direct("software engineering", "skill", "software engineering", "software engineer", "developer", "API", "backend", importance="required")
        add_direct("data engineering or analysis", "skill", "data", "SQL", "pandas", "analytics")
        add_related("cloud or MLOps", "skill", "Cloud deployment and MLOps are adjacent to AI engineering.", "AWS", "Azure", "GCP", "Docker", "MLOps")
        add_related("mathematics or model evaluation", "skill", "Modeling work can be supported by quantitative evidence.", "statistics", "model evaluation", "experiments")
    elif re.search(r"\b(ai|artificial intelligence|machine learning|ml|llm)\b", combined) and (
        "product manager" in combined or "ai product" in combined or role_norm in {"ai", "artificial intelligence"}
    ):
        role_family = "AI product"
        common_titles = ["AI Product Manager", "Product Manager, AI", "Technical Product Manager", "AI Specialist"]
        add_direct("AI or machine learning familiarity", "domain", "AI", "machine learning", "LLM", "generative AI", importance="required")
        if role_norm not in {"ai", "artificial intelligence"}:
            add_direct("product strategy and roadmap", "skill", "product strategy", "roadmap", "product management", importance="required")
        add_direct("stakeholder and cross-functional leadership", "soft_skill", "stakeholder", "cross-functional", "leadership")
        add_related("software or data background", "skill", "Technical fluency helps AI product work.", "software", "data analysis", "Python", "SQL")
    elif "biotech" in combined or "pharma" in combined or "life sciences" in combined:
        role_family = "Biotech/life sciences"
        common_titles = ["Biotech Operations Associate", "Life Sciences Operations Analyst", "Pharma Operations Specialist"]
        add_direct("biotech or life sciences domain", "domain", "biotech", "life sciences", "pharma", "biology", importance="required")
        add_direct("operations and process coordination", "experience", "operations", "process improvement", "coordination")
        add_related("quality, validation, or compliance", "domain", "Regulated biotech operations often involve quality systems.", "quality assurance", "validation", "GxP", "21 CFR")
        add_related("research or lab exposure", "experience", "Research or lab evidence can transfer to biotech operations.", "research", "lab", "experiment")
    elif re.search(
        r"\b(restaurant|server|waiter|waitress|food service|hospitality|host|hostess|busser|barista|bartender|catering|kitchen|cook|chef|dining service)\b",
        combined,
    ):
        role_family = "Restaurant/hospitality"
        common_titles = ["Restaurant Server", "Food Service Worker", "Hospitality Associate", "Cashier"]
        add_direct(
            "restaurant or hospitality service experience",
            "experience",
            "restaurant",
            "server",
            "waiter",
            "waitress",
            "food service",
            "hospitality",
            "customer service",
            "cashier",
            "POS",
            "kitchen",
            "food preparation",
            "food safety",
            "ServSafe",
            "taking orders",
            "handling payments",
            importance="required",
        )
        add_direct("customer service", "soft_skill", "hospitality", "taking orders", "handling payments", "cashier", "POS")
        add_direct("food safety or preparation", "experience", "kitchen", "food preparation", "food safety", "ServSafe")
    else:
        tokens = [token for token in re.findall(r"[a-z0-9+#]+", role_norm) if len(token) > 2 and token not in {"job", "role", "for", "the", "and", "with"}]
        role_family = _title(" ".join(tokens[:3])) or "General"
        for token in tokens[:5]:
            add_direct(token, "domain", importance="common")
        add_related("analysis", "skill", "Analytical evidence can support broad role fit.", "analytics", "reporting", "research")
        add_related("project coordination", "skill", "Coordination evidence can support many operational roles.", "coordinated", "organized", "project management")
        add_related("stakeholder communication", "soft_skill", "Communication evidence supports many collaborative roles.", "stakeholder", "collaborated", "presented")

    if job_description:
        jd_terms = _extract_terms_from_job_description(job_description)
        for term in jd_terms[:8]:
            add_direct(term, "skill", importance="required", evidence_rules="Visible evidence should match this pasted job-description requirement.")
        common_titles = [_title(role_query) or "Pasted job description"]

    return RoleResearch(
        role_query=role_query,
        normalized_role=_title(role_query) or _title(role_family),
        role_family=role_family,
        seniority=seniority,
        direct_requirements=direct[:12],
        related_requirements=related[:8],
        disqualifiers_or_not_enough=["No visible internal evidence for direct or related requirements."],
        common_titles=common_titles,
        summary="Fallback role criteria generated without live web research.",
        sources=[],
        web_used=False,
        fallback_used=True,
        web_search_queries=[],
        last_error=LAST_WEB_RESEARCH_ERROR,
    )


def _extract_terms_from_job_description(job_description: str) -> list[str]:
    text = _normalize_text(job_description)
    priority = (
        "financial analysis",
        "budgeting",
        "forecasting",
        "excel",
        "sql",
        "python",
        "tableau",
        "power bi",
        "healthcare",
        "clinical",
        "patient",
        "ai",
        "machine learning",
        "roadmap",
        "stakeholder",
        "program coordinator",
        "nonprofit",
        "community outreach",
        "operations",
        "compliance",
        "validation",
    )
    found = [term for term in priority if re.search(rf"\b{re.escape(term)}\b", text)]
    if found:
        return found
    words = [word for word in re.findall(r"[a-z][a-z0-9+#]{2,}", text) if word not in {"responsibilities", "requirements", "experience", "candidate"}]
    return list(dict.fromkeys(words[:12]))


def _json_from_text(text: str) -> dict[str, Any] | None:
    text = str(text or "").strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    match = re.search(r"\{.*\}", text, flags=re.DOTALL)
    if not match:
        return None
    try:
        return json.loads(match.group(0))
    except json.JSONDecodeError:
        return None


def _validate_requirement(item: Any, *, related: bool = False) -> dict[str, Any] | None:
    if not isinstance(item, dict):
        return None
    requirement = _title(item.get("requirement"))
    if not requirement:
        return None
    category = str(item.get("category") or "skill").strip()
    if category not in VALID_CATEGORIES:
        category = "skill"
    search_terms = item.get("search_terms")
    if not isinstance(search_terms, list):
        search_terms = [requirement]
    search_terms = [_title(term) for term in search_terms if _title(term)]
    if not search_terms:
        search_terms = [requirement]
    if related:
        return {
            "requirement": requirement,
            "category": category,
            "why_related": _title(item.get("why_related")) or "Related evidence may support this role.",
            "search_terms": search_terms[:12],
        }
    importance = str(item.get("importance") or "common").strip()
    if importance not in VALID_IMPORTANCE:
        importance = "common"
    return {
        "requirement": requirement,
        "category": category,
        "importance": importance,
        "search_terms": search_terms[:12],
        "evidence_rules": _title(item.get("evidence_rules")) or f"Visible evidence should mention {requirement} or close equivalents.",
    }


def _validate_research(data: dict[str, Any], role_query: str) -> RoleResearch | None:
    direct = [_validate_requirement(item) for item in data.get("direct_requirements", []) if isinstance(data.get("direct_requirements"), list)]
    related = [_validate_requirement(item, related=True) for item in data.get("related_requirements", []) if isinstance(data.get("related_requirements"), list)]
    direct = [item for item in direct if item]
    related = [item for item in related if item]
    if not direct:
        return None
    sources = []
    for source in data.get("sources", []) if isinstance(data.get("sources"), list) else []:
        if isinstance(source, dict):
            sources.append(
                {
                    "title": _title(source.get("title"))[:160],
                    "url": _title(source.get("url"))[:500],
                    "snippet": _title(source.get("snippet"))[:300],
                }
            )
    return RoleResearch(
        role_query=role_query,
        normalized_role=_title(data.get("normalized_role")) or _title(role_query),
        role_family=_title(data.get("role_family")) or "General",
        seniority=_title(data.get("seniority")) or None,
        direct_requirements=direct[:3],
        related_requirements=related[:3],
        disqualifiers_or_not_enough=[_title(item) for item in data.get("disqualifiers_or_not_enough", []) if _title(item)][:8]
        if isinstance(data.get("disqualifiers_or_not_enough"), list)
        else [],
        common_titles=[_title(item) for item in data.get("common_titles", []) if _title(item)][:8]
        if isinstance(data.get("common_titles"), list)
        else [],
        summary=_title(data.get("summary")) or "Role requirements researched from web results.",
        sources=sources[:3],
        web_used=bool(data.get("web_used", False)),
        fallback_used=bool(data.get("fallback_used", False)),
        web_search_queries=[_title(item) for item in data.get("web_search_queries", []) if _title(item)][:2]
        if isinstance(data.get("web_search_queries"), list)
        else [],
        last_error=_title(data.get("last_error")),
    )


def _validate_cert_research(data: dict[str, Any], cert_query: str, target_role: str) -> CertResearch | None:
    rows = []
    for item in data.get("comparison", []) if isinstance(data.get("comparison"), list) else []:
        if not isinstance(item, dict):
            continue
        cert = _title(item.get("cert"))
        if not cert:
            continue
        rows.append(
            {
                "cert": cert,
                "best_for": _title(item.get("best_for")) or "Role-dependent",
                "strength": _title(item.get("strength")) or "Recognized credential for relevant skills.",
                "limitation": _title(item.get("limitation")) or "Value depends on target role and employer.",
            }
        )
    if not rows:
        return None
    sources = []
    for source in data.get("sources", []) if isinstance(data.get("sources"), list) else []:
        if isinstance(source, dict):
            sources.append({"title": _title(source.get("title"))[:160], "url": _title(source.get("url"))[:500]})
    stronger = _title(data.get("stronger_cert")) or rows[0]["cert"]
    return CertResearch(
        cert_query=cert_query,
        target_role=_title(data.get("target_role")) or target_role,
        stronger_cert=stronger,
        comparison=rows[:6],
        summary=_title(data.get("summary")) or f"{stronger} appears stronger for {_title(target_role) or 'the stated goal'} based on role relevance.",
        sources=sources[:6],
        web_used=bool(data.get("web_used", False)),
        fallback_used=bool(data.get("fallback_used", False)),
        web_search_queries=[_title(item) for item in data.get("web_search_queries", []) if _title(item)][:8]
        if isinstance(data.get("web_search_queries"), list)
        else [],
        last_error=_title(data.get("last_error")),
    )


def _fallback_cert_research(cert_query: str, target_role: str = "", cert_names: list[str] | None = None) -> CertResearch:
    target = _title(target_role) or "the stated role"
    certs = cert_names or []
    if not certs:
        lowered = _normalize_text(cert_query)
        if "security+" in lowered or "security plus" in lowered:
            certs.append("CompTIA Security+")
        if "google cybersecurity" in lowered:
            certs.append("Google Cybersecurity Certificate")
        if "aws cloud practitioner" in lowered:
            certs.append("AWS Cloud Practitioner")
    if not certs:
        certs = ["Role-relevant certification"]

    def row(cert: str) -> dict[str, str]:
        cert_norm = _normalize_text(cert)
        if "security+" in cert_norm or "comptia" in cert_norm:
            return {
                "cert": "CompTIA Security+",
                "best_for": "Entry-level cybersecurity and security operations",
                "strength": "Broad employer recognition and vendor-neutral security fundamentals.",
                "limitation": "Still entry-level; specialized roles may require deeper cloud, network, or governance credentials.",
            }
        if "google cybersecurity" in cert_norm:
            return {
                "cert": "Google Cybersecurity Certificate",
                "best_for": "Beginner cybersecurity learning and portfolio preparation",
                "strength": "Accessible introduction to security concepts and tools.",
                "limitation": "Generally less established as a standalone employer screen than long-running industry certifications.",
            }
        if "aws cloud practitioner" in cert_norm:
            return {
                "cert": "AWS Cloud Practitioner",
                "best_for": "Cloud literacy, AWS environments, and non-specialist cloud roles",
                "strength": "Recognized AWS entry credential that validates cloud and AWS fundamentals.",
                "limitation": "Not a cybersecurity credential by itself and less technical than associate-level AWS certifications.",
            }
        return {
            "cert": cert,
            "best_for": target,
            "strength": "Potentially useful when it maps directly to the target role's required skills.",
            "limitation": "Recognition and job-market value need current web validation.",
        }

    rows = []
    for cert in certs:
        item = row(cert)
        if item["cert"] not in {existing["cert"] for existing in rows}:
            rows.append(item)
    stronger = rows[0]["cert"]
    if target_role and "cyber" in _normalize_text(target_role):
        for item in rows:
            if item["cert"] == "CompTIA Security+":
                stronger = item["cert"]
                break
    return CertResearch(
        cert_query=cert_query,
        target_role=target,
        stronger_cert=stronger,
        comparison=rows,
        summary="Web research is unavailable, so this is based on built-in general knowledge/fallback.",
        sources=[],
        web_used=False,
        fallback_used=True,
        web_search_queries=[],
        last_error=LAST_WEB_RESEARCH_ERROR,
    )


def _grounded_gemini_cert_research(cert_query: str, target_role: str, cert_names: list[str]) -> CertResearch | None:
    if not web_search_enabled(default=False) or web_search_provider() != "gemini_grounding":
        _record_web_error("Web search disabled or provider is not gemini_grounding.")
        return None
    api_key = _secret("GEMINI_API_KEY") or _secret("GOOGLE_API_KEY")
    if not api_key:
        _record_web_error("Missing Gemini/Google API key.")
        return None
    try:
        from google import genai
    except Exception:
        _record_web_error("Google GenAI package is unavailable.")
        return None
    prompt = f"""
You MUST use Google Search before answering.

Research the current employer recognition and job-market usefulness of these certifications: {', '.join(cert_names) or cert_query}
Target role or field: {target_role or 'not specified'}

Return only valid JSON:
{{
  "target_role": string,
  "stronger_cert": string,
  "summary": string,
  "comparison": [
    {{"cert": string, "best_for": string, "strength": string, "limitation": string}}
  ],
  "sources": [{{"title": string, "url": string}}],
  "web_used": true,
  "fallback_used": false
}}

Research credentials only. Do not mention or evaluate any candidates.
""".strip()
    try:
        client = genai.Client(api_key=api_key, http_options={"timeout": 15_000})
        response = client.interactions.create(
            model=web_search_model(),
            input=prompt,
            tools=[{"type": "google_search"}],
            response_format={
                "type": "text",
                "mime_type": "application/json",
                "schema": CERT_RESEARCH_SCHEMA,
            },
        )
        grounding = _interaction_web_info(response)
        if not grounding["web_used"]:
            _record_web_error("Gemini returned no Google Search call.")
            return None
        data = _json_from_text(_field(response, "output_text", ""))
        if not data:
            _record_web_error("Grounded response was not valid JSON.")
            return None
        data["web_used"] = True
        data["fallback_used"] = False
        data["web_search_queries"] = grounding["web_search_queries"]
        data["sources"] = grounding["sources"] or data.get("sources", [])
        return _validate_cert_research(data, cert_query, target_role)
    except Exception as exc:
        _record_web_error(exc)
        return None


def research_certifications(cert_query: str, *, target_role: str = "", cert_names: list[str] | None = None) -> CertResearch:
    cert_query = _title(cert_query)
    target_role = _title(target_role)
    cert_names = [_title(name) for name in (cert_names or []) if _title(name)]
    grounded = _grounded_gemini_cert_research(cert_query, target_role, cert_names)
    if grounded:
        return grounded
    return _fallback_cert_research(cert_query, target_role, cert_names)


def _grounded_gemini_research(role_query: str) -> RoleResearch | None:
    if not web_search_enabled(default=False) or web_search_provider() != "gemini_grounding":
        _record_web_error("Web search disabled or provider is not gemini_grounding.")
        return None
    api_key = _secret("GEMINI_API_KEY") or _secret("GOOGLE_API_KEY")
    if not api_key:
        _record_web_error("Missing Gemini/Google API key.")
        return None
    try:
        from google import genai
    except Exception:
        _record_web_error("Google GenAI package is unavailable.")
        return None

    prompt = f"""
You MUST use Google Search before answering.

Research current common requirements for this role or field: {role_query}
Use at most 2 Google Search queries. Return at most 3 direct requirements, 3 related requirements, and 3 sources.

Return only valid JSON with this shape:
{{
  "role_query": string,
  "normalized_role": string,
  "role_family": string,
  "seniority": string or null,
  "direct_requirements": [
    {{"requirement": string, "category": "skill|tool|domain|credential|experience|soft_skill", "importance": "required|preferred|common", "search_terms": [string], "evidence_rules": string}}
  ],
  "related_requirements": [
    {{"requirement": string, "category": "skill|tool|domain|credential|experience|soft_skill", "why_related": string, "search_terms": [string]}}
  ],
  "disqualifiers_or_not_enough": [string],
  "common_titles": [string],
  "summary": string,
  "sources": [{{"title": string, "url": string, "snippet": string}}],
  "web_used": true,
  "fallback_used": false
}}

Research the role only. Do not mention any specific candidates.
""".strip()

    try:
        client = genai.Client(api_key=api_key, http_options={"timeout": 15_000})
        response = client.interactions.create(
            model=web_search_model(),
            input=prompt,
            tools=[{"type": "google_search"}],
            response_format={
                "type": "text",
                "mime_type": "application/json",
                "schema": ROLE_RESEARCH_SCHEMA,
            },
        )
        grounding = _interaction_web_info(response)
        if not grounding["web_used"]:
            _record_web_error("Gemini returned no Google Search call.")
            return None
        data = _json_from_text(_field(response, "output_text", ""))
        if not data:
            _record_web_error("Grounded response was not valid JSON.")
            return None
        data["web_used"] = True
        data["fallback_used"] = False
        data["web_search_queries"] = grounding["web_search_queries"]
        data["sources"] = grounding["sources"] or data.get("sources", [])
        return _validate_research(data, role_query)
    except Exception as exc:
        _record_web_error(exc)
        return None


def _role_research_prompt(role_query: str) -> str:
    return f"""
Research current common requirements for this role or field: {role_query}
Use at most 2 Google Search queries when live search is available. Return at most 3 direct requirements, 3 related requirements, and 3 sources.

Return only valid JSON with this shape:
{{
  "role_query": string,
  "normalized_role": string,
  "role_family": string,
  "seniority": string or null,
  "direct_requirements": [
    {{"requirement": string, "category": "skill|tool|domain|credential|experience|soft_skill", "importance": "required|preferred|common", "search_terms": [string], "evidence_rules": string}}
  ],
  "related_requirements": [
    {{"requirement": string, "category": "skill|tool|domain|credential|experience|soft_skill", "why_related": string, "search_terms": [string]}}
  ],
  "disqualifiers_or_not_enough": [string],
  "common_titles": [string],
  "summary": string,
  "sources": [{{"title": string, "url": string, "snippet": string}}],
  "web_used": boolean,
  "fallback_used": false
}}

Research the role only. Do not mention any specific candidates or private roster details.
""".strip()


def _company_gemini_grounded_research(role_query: str, provider: Any) -> RoleResearch | None:
    api_key = str(getattr(provider, "api_key", "") or "")
    model = str(getattr(provider, "chat_model", "") or web_search_model())
    if not api_key:
        _record_web_error("Company Gemini key is unavailable at runtime.")
        return None
    authorize = getattr(provider, "authorize_request", None)
    if callable(authorize):
        try:
            authorize("web_research", model, role_query, "grounded")
        except Exception as exc:
            _record_web_error(exc)
            return None
    if getattr(provider, "response_factory", None) is not None:
        try:
            raw = provider.response_factory(
                model,
                "You MUST use Google Search before answering.\n\n" + _role_research_prompt(role_query),
                {"response_mime_type": "application/json", "response_schema": ROLE_RESEARCH_SCHEMA, "google_search": True},
            )
            data = raw if isinstance(raw, dict) else _json_from_text(str(raw or ""))
            if not data or not data.get("web_used"):
                _record_web_error("Company Gemini returned no Google Search call.")
                return None
            data["web_used"] = True
            data["fallback_used"] = False
            return _validate_research(data, role_query)
        except Exception as exc:
            _record_web_error(exc)
            return None
    try:
        from google import genai
    except Exception:
        _record_web_error("Google GenAI package is unavailable.")
        return None
    try:
        client = genai.Client(api_key=api_key, http_options={"timeout": int(getattr(provider, "timeout_seconds", 30) * 1000)})
        response = client.interactions.create(
            model=model,
            input="You MUST use Google Search before answering.\n\n" + _role_research_prompt(role_query),
            tools=[{"type": "google_search"}],
            response_format={
                "type": "text",
                "mime_type": "application/json",
                "schema": ROLE_RESEARCH_SCHEMA,
            },
        )
        grounding = _interaction_web_info(response)
        if not grounding["web_used"]:
            _record_web_error("Company Gemini returned no Google Search call.")
            return None
        data = _json_from_text(_field(response, "output_text", ""))
        if not data:
            _record_web_error("Company grounded response was not valid JSON.")
            return None
        data["web_used"] = True
        data["fallback_used"] = False
        data["web_search_queries"] = grounding["web_search_queries"]
        data["sources"] = grounding["sources"] or data.get("sources", [])
        return _validate_research(data, role_query)
    except Exception as exc:
        _record_web_error(exc)
        return None


def _company_gemini_generated_research(role_query: str, provider: Any) -> RoleResearch | None:
    prompt = (
        "Generate general role requirement criteria for matching an internal roster. "
        "Do not browse, do not claim web access, and do not mention candidates. "
        "Use general job-market knowledge only.\n\n"
        + _role_research_prompt(role_query)
    )
    try:
        if hasattr(provider, "_generate_json"):
            data = provider._generate_json(getattr(provider, "chat_model", web_search_model()), prompt, ROLE_RESEARCH_SCHEMA)
        elif getattr(provider, "response_factory", None) is not None:
            data = provider.response_factory(
                getattr(provider, "chat_model", web_search_model()),
                prompt,
                {"response_mime_type": "application/json", "response_schema": ROLE_RESEARCH_SCHEMA},
            )
        else:
            return None
    except Exception as exc:
        _record_web_error(exc)
        return None
    if not isinstance(data, dict):
        data = _json_from_text(str(data or ""))
    if not data:
        _record_web_error("Company Gemini role criteria response was not valid JSON.")
        return None
    data["web_used"] = False
    data["fallback_used"] = False
    data["sources"] = []
    data["web_search_queries"] = []
    data["summary"] = _title(data.get("summary")) or "AI-generated role criteria from company Gemini; live web grounding was not available."
    data["last_error"] = LAST_WEB_RESEARCH_ERROR
    return _validate_research(data, role_query)


def _safe_public_url(url: str) -> bool:
    try:
        parsed = urlsplit(url)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password:
            return False
        if parsed.port not in {None, 80, 443}:
            return False
        addresses = {item[4][0] for item in socket.getaddrinfo(parsed.hostname, parsed.port or (443 if parsed.scheme == "https" else 80))}
        return bool(addresses) and all(ipaddress.ip_address(address).is_global for address in addresses)
    except (OSError, ValueError):
        return False


def _fetch_url_text(role_query: str) -> str:
    match = re.search(r"https?://\S+|www\.\S+", role_query, flags=re.IGNORECASE)
    if not match:
        return ""
    url = match.group(0)
    if url.startswith("www."):
        url = "https://" + url
    if not _safe_public_url(url):
        return ""
    try:
        response = requests.get(
            url,
            timeout=(3, 8),
            headers={"User-Agent": "SME Finder role research"},
            allow_redirects=False,
            stream=True,
        )
        response.raise_for_status()
        content_type = response.headers.get("content-type", "").lower()
        if content_type and not any(kind in content_type for kind in ("text/", "html", "json")):
            return ""
        chunks = []
        total = 0
        for chunk in response.iter_content(chunk_size=16_384):
            total += len(chunk)
            if total > 1_000_000:
                return ""
            chunks.append(chunk)
    except Exception:
        return ""
    encoding = response.encoding or "utf-8"
    body = b"".join(chunks).decode(encoding, errors="replace")
    text = re.sub(r"<script.*?</script>|<style.*?</style>", " ", body, flags=re.IGNORECASE | re.DOTALL)
    text = re.sub(r"<[^>]+>", " ", text)
    return re.sub(r"\s+", " ", text).strip()[:6000]


def research_role_requirements(role_query: str) -> RoleResearch:
    role_query = _title(role_query)
    fetched = _fetch_url_text(role_query)
    query_for_research = f"{role_query}\n\nJob posting text:\n{fetched}" if fetched else role_query
    grounded = _grounded_gemini_research(query_for_research)
    if grounded:
        return grounded
    return _fallback_requirements(role_query, job_description=fetched)


def research_role_requirements_with_company_provider(
    role_query: str,
    provider: Any | None,
    *,
    use_deployment: bool = True,
) -> RoleResearch:
    role_query = _title(role_query)
    if use_deployment:
        deployment = research_role_requirements(role_query)
        if deployment.web_used:
            return deployment
    if provider is not None:
        grounded = _company_gemini_grounded_research(role_query, provider)
        if grounded:
            return grounded
        generated = _company_gemini_generated_research(role_query, provider)
        if generated:
            return generated
    fetched = _fetch_url_text(role_query)
    return _fallback_requirements(role_query, job_description=fetched)


def requirements_from_job_description(role_query: str, job_description: str) -> RoleResearch:
    role_query = _title(role_query) or "pasted job description"
    grounded = _grounded_gemini_research(f"{role_query}\n\nUse this pasted job description as the primary source:\n{job_description[:6000]}")
    if grounded:
        return grounded
    return _fallback_requirements(role_query, job_description=job_description)


def requirements_from_job_description_with_company_provider(
    role_query: str,
    job_description: str,
    provider: Any | None,
    *,
    use_deployment: bool = True,
) -> RoleResearch:
    role_query = _title(role_query) or "pasted job description"
    prompt = f"{role_query}\n\nUse this pasted job description as the primary source:\n{job_description[:6000]}"
    if use_deployment:
        grounded = _grounded_gemini_research(prompt)
        if grounded:
            return grounded
    if provider is not None:
        grounded = _company_gemini_grounded_research(prompt, provider)
        if grounded:
            return grounded
        generated = _company_gemini_generated_research(prompt, provider)
        if generated:
            return generated
    return _fallback_requirements(role_query, job_description=job_description)


def fallback_role_requirements(role_query: str, *, job_description: str = "") -> RoleResearch:
    return _fallback_requirements(role_query, job_description=job_description)

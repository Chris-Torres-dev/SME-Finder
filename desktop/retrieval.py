import re
from collections import Counter
from typing import Any

from rapidfuzz import fuzz

import db
import parser


CYBER_TERMS = ["cybersecurity", "security", "soc", "siem", "splunk", "incident response", "risk management", "privacy"]
HEALTH_TERMS = ["healthcare", "hospital", "life sciences", "fda", "gmp", "21 cfr part 11", "annex 11", "veeva", "validation", "clinical", "hipaa", "compliance"]
PRODUCT_TERMS = ["product strategy", "product management", "strategy", "roadmap", "go-to-market", "market", "customer"]
EARLY_TERMS = ["student", "intern", "internship", "graduate", "recent graduate", "junior", "entry level", "capstone", "candidate"]
SENIOR_TERMS = ["executive", "director", "vp", "chief", "cio", "cto", "head of", "principal", "senior", "founder", "manager"]


def candidate_context(candidate_id: int) -> dict[str, Any]:
    cand = db.row("SELECT * FROM candidates WHERE id=?", (candidate_id,))
    docs = db.rows(
        """
        SELECT * FROM documents
        WHERE candidate_id=?
          AND COALESCE(status, '')='approved'
        ORDER BY source_type, filename
        """,
        (candidate_id,),
    )
    body_parts = []
    for d in docs:
        body_parts.append(d["raw_text"] or "")
    text = "\n".join([p for p in body_parts if p])
    return {"candidate": cand, "documents": docs, "text": text}


def all_contexts(include_unapproved: bool = False) -> list[dict[str, Any]]:
    contexts = []
    for c in db.all_candidates(include_unapproved=include_unapproved):
        docs = db.candidate_docs(int(c["id"]))
        if parser.canonical_name_safety_warning(c, docs):
            continue
        contexts.append(candidate_context(int(c["id"])))
    return contexts


def evidence_lines(text: str, terms: list[str], limit: int = 5) -> list[str]:
    lines = [re.sub(r"\s+", " ", l).strip() for l in text.splitlines() if l.strip()]
    normalized_terms = [t.lower() for t in terms if t]
    hits = []
    for line in lines:
        low = line.lower()
        if any(t in low for t in normalized_terms):
            if line not in hits:
                hits.append(line[:350])
        if len(hits) >= limit:
            break
    return hits


def first_source_lines(text: str, limit: int = 5) -> list[str]:
    lines = [re.sub(r"\s+", " ", l).strip() for l in text.splitlines() if l.strip()]
    return lines[:limit]


def score_context(ctx: dict[str, Any], query: str) -> int:
    q = query.lower()
    text = ctx["text"].lower()
    candidate = ctx.get("candidate") or {}
    if hasattr(candidate, "get"):
        name_value = candidate.get("canonical_name") or candidate.get("preferred_name") or ""
    else:
        keys = set(candidate.keys()) if hasattr(candidate, "keys") else set()
        name_value = candidate["canonical_name"] if "canonical_name" in keys else ""
        if not name_value and "preferred_name" in keys:
            name_value = candidate["preferred_name"]
    name = str(name_value or "").lower()
    terms = re.findall(r"[a-z0-9+#.]+(?:\s+[a-z0-9+#.]+){0,3}", q)
    score = fuzz.token_set_ratio(q, text[:12000]) // 5
    if name and (name in q or q in name):
        score += 80
    for term in set(terms):
        if len(term) > 2 and term in text:
            score += 8
    if "intern" in q:
        score += sum(10 for t in EARLY_TERMS if t in text)
        score -= sum(5 for t in SENIOR_TERMS if t in text)
    return int(score)


def retrieve(query: str, include_unapproved: bool = False, limit: int = 8) -> list[dict[str, Any]]:
    scored = []
    for ctx in all_contexts(include_unapproved):
        score = score_context(ctx, query)
        if score > 0:
            ctx = dict(ctx)
            ctx["score"] = score
            scored.append(ctx)
    scored.sort(key=lambda x: x["score"], reverse=True)
    return scored[:limit]


def classify_seniority(text: str) -> str:
    low = text.lower()
    senior_hits = sum(1 for t in SENIOR_TERMS if t in low)
    early_hits = sum(1 for t in EARLY_TERMS if t in low)
    if senior_hits >= 2 and senior_hits > early_hits:
        return "senior/possibly overqualified"
    if early_hits:
        return "student/recent grad/early-career"
    return "unclear"


def source_summary(docs) -> str:
    counts = Counter([d["source_type"] or "unknown" for d in docs])
    return ", ".join(f"{k}: {v}" for k, v in counts.items()) or "no documents"

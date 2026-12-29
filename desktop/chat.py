import os
import re

from dotenv import load_dotenv

from desktop_config import is_packaged
import db
import parser
from retrieval import CYBER_TERMS, HEALTH_TERMS, PRODUCT_TERMS, classify_seniority, evidence_lines, first_source_lines, retrieve, source_summary

if not is_packaged():
    load_dotenv()


def _ask_sme_candidates(include_unapproved: bool):
    clean = []
    for cand in db.all_candidates(include_unapproved=include_unapproved):
        docs = db.candidate_docs(int(cand["id"]))
        if parser.canonical_name_safety_warning(cand, docs):
            continue
        clean.append(cand)
    return clean


def _names(include_unapproved: bool) -> str:
    cands = _ask_sme_candidates(include_unapproved=include_unapproved)
    if not cands:
        return "No candidate records match the current approval filter."
    return "\n".join(f"- {c['canonical_name']}" for c in cands)


def _candidate_name_search(question: str, include_unapproved: bool) -> str | None:
    low = question.lower().strip()
    if len(low) < 3:
        return None
    matches = []
    for cand in _ask_sme_candidates(include_unapproved=include_unapproved):
        name = cand["canonical_name"]
        tokens = [part.lower().strip(".,") for part in name.split()]
        token_hit = any(len(token) >= 3 and re.search(rf"\b{re.escape(token)}\b", low) for token in tokens)
        if low == name.lower() or name.lower() in low or token_hit:
            ctxs = retrieve(name, include_unapproved=include_unapproved, limit=1)
            if ctxs:
                matches.append(ctxs[0])
    if not matches:
        return None
    return _format_matches(matches, [question] + HEALTH_TERMS + CYBER_TERMS + PRODUCT_TERMS, allow_source_fallback=True)


def _source_label(documents) -> str:
    labels = []
    for doc in documents:
        source = (doc["source_type"] or "unknown").strip().lower()
        if source == "linkedin":
            label = "LinkedIn"
        elif source == "resume":
            label = "Resume"
        else:
            label = "Unknown"
        if label not in labels:
            labels.append(label)
    return ", ".join(labels) or "no documents"


def _format_matches(matches, terms: list[str], internship: bool = False, allow_source_fallback: bool = False) -> str:
    if not matches:
        return "I did not find matching evidence in the candidate records."

    merged = {}
    for m in matches:
        cand = m["candidate"]
        key = cand["id"] if cand["id"] is not None else cand["canonical_name"].strip().lower()
        if key not in merged:
            merged[key] = {
                "candidate": cand,
                "documents": [],
                "text": "",
                "evidence": [],
            }
        merged[key]["text"] += "\n" + (m.get("text") or "")
        seen_doc_ids = {d["id"] for d in merged[key]["documents"]}
        for doc in m.get("documents") or []:
            if doc["id"] not in seen_doc_ids:
                merged[key]["documents"].append(doc)
                seen_doc_ids.add(doc["id"])
        for ev in evidence_lines(m.get("text") or "", terms, limit=8):
            if ev not in merged[key]["evidence"]:
                merged[key]["evidence"].append(ev)
        if allow_source_fallback and not merged[key]["evidence"]:
            for ev in first_source_lines(m.get("text") or "", limit=5):
                if ev not in merged[key]["evidence"]:
                    merged[key]["evidence"].append(ev)

    direct = []
    adjacent = []
    for item in merged.values():
        cand = item["candidate"]
        seniority = classify_seniority(item["text"])
        header = f"- {cand['canonical_name']} — {seniority}; {_source_label(item['documents'])}"
        if item["evidence"]:
            evidence = "\n  Evidence:\n" + "\n".join(f"  - {ev}" for ev in item["evidence"][:5])
            direct.append((cand["canonical_name"].lower(), header + evidence))
        elif item["documents"] and not (item["text"] or "").strip():
            adjacent.append(
                (
                    cand["canonical_name"].lower(),
                    header + f"\n  Evidence:\n  - Debug: source text missing for candidate_id {cand['id']}",
                )
            )
        else:
            adjacent.append(
                (
                    cand["canonical_name"].lower(),
                    header + "\n  Evidence:\n  - Matched related profile text but no concise direct evidence line was found.",
                )
            )

    if internship:
        direct.sort(key=lambda item: ("overqualified" in item[1].lower(), item[0]))
    else:
        direct.sort(key=lambda item: item[0])
    adjacent.sort(key=lambda item: item[0])

    parts = []
    if direct:
        parts.append("Direct evidence:\n" + "\n\n".join(item[1] for item in direct))
    if adjacent:
        parts.append("Adjacent/weak evidence:\n" + "\n\n".join(item[1] for item in adjacent))
    return "\n\n".join(parts)


def _compare(question: str, include_unapproved: bool) -> str | None:
    cands = _ask_sme_candidates(include_unapproved=include_unapproved)
    names = [c["canonical_name"] for c in cands]
    mentioned = [n for n in names if n.lower() in question.lower()]
    if len(mentioned) < 2:
        return None
    blocks = []
    for name in mentioned[:2]:
        cand = next(c for c in cands if c["canonical_name"] == name)
        ctx = retrieve(name, include_unapproved=include_unapproved, limit=1)
        text = ctx[0]["text"] if ctx else ""
        docs = ctx[0]["documents"] if ctx else []
        terms = HEALTH_TERMS + CYBER_TERMS + PRODUCT_TERMS
        ev = evidence_lines(text, terms, 6)
        blocks.append(
            f"**{name}**\n"
            f"- Seniority: {cand['seniority'] or classify_seniority(text)}\n"
            f"- Target fit: {cand['target_fit'] or 'Not specified'}\n"
            f"- Tags: {cand['tags'] or 'None'}\n"
            f"- Sources: {source_summary(docs)}\n"
            + ("\n".join(f"- Evidence: {e}" for e in ev) if ev else "- Evidence: No concise matching evidence found.")
        )
    return "\n\n".join(blocks)


def local_answer(question: str, include_unapproved: bool = False) -> str:
    q = (question or "").strip()
    low = q.lower()
    if not q:
        return "Ask a candidate question, for example: who has SOC/SIEM/Splunk experience?"
    name_answer = _candidate_name_search(q, include_unapproved)
    if name_answer:
        return name_answer
    if len(q.split()) <= 2 and not any(x in low for x in ("list", "who", "find", "compare")):
        return "Please clarify the role, skill, domain, or candidate names you want me to search."
    if "list" in low and "candidate" in low and "name" in low:
        return _names(include_unapproved)
    comparison = _compare(q, include_unapproved)
    if comparison:
        return comparison

    if any(t in low for t in ["cybersecurity internship", "cyber internship", "security internship"]):
        matches = retrieve(" ".join(CYBER_TERMS + ["student intern graduate junior"]), include_unapproved, limit=12)
        answer = _format_matches(matches, CYBER_TERMS + ["student", "intern", "graduate"], internship=True)
        return answer + "\n\nInternship note: senior executives are treated as overqualified unless the question asks for strongest overall."
    if any(t in low for t in ["healthcare", "life sciences", "21 cfr", "part 11", "gmp", "annex 11", "veeva", "compliance"]):
        return _format_matches(retrieve(" ".join(HEALTH_TERMS), include_unapproved, limit=12), HEALTH_TERMS)
    if any(t in low for t in ["soc", "siem", "splunk", "incident response"]):
        return _format_matches(retrieve(" ".join(CYBER_TERMS), include_unapproved, limit=12), CYBER_TERMS)
    if "product strategy" in low or ("product" in low and "strategy" in low):
        return _format_matches(retrieve(" ".join(PRODUCT_TERMS), include_unapproved, limit=12), PRODUCT_TERMS)
    if "senior" in low or "overqualified" in low:
        matches = retrieve(" ".join([" ".join(["senior", "executive", "director", "vp", "chief", "principal"])]), include_unapproved, limit=20)
        filtered = [m for m in matches if "overqualified" in classify_seniority(m["text"]) or classify_seniority(m["text"]).startswith("senior")]
        return _format_matches(filtered, ["senior", "executive", "director", "vp", "chief", "principal"])

    matches = retrieve(q, include_unapproved, limit=8)
    if not matches:
        return "I did not find matching evidence in the candidate records. Try a specific skill, domain, or candidate name."
    query_terms = [w for w in re.findall(r"[a-z0-9+#. -]{3,}", low) if w.strip()]
    return _format_matches(matches, query_terms or low.split())


def openai_answer(question: str, include_unapproved: bool = False) -> str | None:
    if not os.getenv("OPENAI_API_KEY"):
        return None
    try:
        from openai import OpenAI
    except Exception:
        return None
    matches = retrieve(question, include_unapproved, limit=8)
    if not matches:
        return None
    context = []
    for m in matches:
        c = m["candidate"]
        context.append(
            f"Candidate: {c['canonical_name']}\n"
            f"Seniority: {c['seniority']}\nTarget Fit: {c['target_fit']}\nTags: {c['tags']}\nNotes: {c['notes']}\n"
            f"Sources: {source_summary(m['documents'])}\nText:\n{m['text'][:9000]}"
        )
    prompt = (
        "Answer using only the candidate context. Do not invent facts. Separate direct evidence from adjacent/weak evidence. "
        "For internships, prioritize students/recent grads/early-career and label senior executives as overqualified unless asked for strongest overall.\n\n"
        + "\n\n---\n\n".join(context)
    )
    try:
        client = OpenAI()
        resp = client.chat.completions.create(
            model=os.getenv("OPENAI_MODEL", "gpt-4o-mini"),
            messages=[{"role": "system", "content": prompt}, {"role": "user", "content": question}],
            temperature=0.1,
        )
        return resp.choices[0].message.content or None
    except Exception:
        return None


def answer(question: str, include_unapproved: bool = False) -> str:
    low = (question or "").lower()
    deterministic = (
        "list" in low and "candidate" in low and "name" in low
    ) or _candidate_name_search(question or "", include_unapproved) is not None
    result = local_answer(question, include_unapproved) if deterministic else (openai_answer(question, include_unapproved) or local_answer(question, include_unapproved))
    db.log_chat(question, result)
    return result

import json
import os

import pandas as pd

import db
import parser
from security.exports import formula_safe_frame


EXPORT_DIR = "exports"


def approved_payload(include_dirty_names: bool = False) -> list[dict]:
    payload = []
    for cand in db.all_candidates(include_unapproved=False):
        docs = db.candidate_docs(int(cand["id"]))
        if not include_dirty_names and parser.canonical_name_safety_warning(cand, docs):
            continue
        payload.append(
            {
                "id": cand["id"],
                "canonical_name": cand["canonical_name"],
                "seniority": cand["seniority"],
                "target_fit": cand["target_fit"],
                "tags": cand["tags"],
                "notes": cand["notes"],
                "documents": [dict(d) for d in docs],
            }
        )
    return payload


def export_all(include_dirty_names: bool = False) -> dict[str, str]:
    os.makedirs(EXPORT_DIR, exist_ok=True)
    data = approved_payload(include_dirty_names=include_dirty_names)
    md_path = os.path.join(EXPORT_DIR, "sme_gem_knowledge_base.md")
    json_path = os.path.join(EXPORT_DIR, "sme_candidates.json")
    csv_path = os.path.join(EXPORT_DIR, "sme_candidates.csv")

    with open(md_path, "w", encoding="utf-8") as f:
        f.write("# SME Finder Candidate Knowledge Base\n\n")
        f.write("Instructions:\n")
        f.write("Each \"Candidate:\" section is one person. Do not mix information across candidates. Use only evidence inside that candidate section.\n\n")
        for item in data:
            f.write(f"Candidate: {item['canonical_name']}\n")
            f.write(f"Seniority: {item['seniority'] or ''}\n")
            f.write(f"Target Fit: {item['target_fit'] or ''}\n")
            f.write(f"Tags: {item['tags'] or ''}\n")
            f.write(f"Notes: {item['notes'] or ''}\n")
            f.write("Source Files:\n\n")
            for d in item["documents"]:
                label = (d.get("source_type") or "Unknown").title()
                f.write(f"* {label}: {d.get('filename') or ''}\n")
            grouped = {"resume": [], "linkedin": [], "unknown": []}
            for d in item["documents"]:
                grouped.setdefault(d.get("source_type") or "unknown", []).append(d.get("raw_text") or "")
            f.write("\nResume Text:\n")
            f.write("\n\n".join(grouped.get("resume", [])) + "\n\n")
            f.write("LinkedIn Text:\n")
            f.write("\n\n".join(grouped.get("linkedin", [])) + "\n\n")
            if grouped.get("unknown"):
                f.write("Other Text:\n" + "\n\n".join(grouped["unknown"]) + "\n\n")

    with open(json_path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)

    rows = []
    for item in data:
        docs = item["documents"]
        rows.append(
            {
                "canonical_name": item["canonical_name"],
                "seniority": item["seniority"],
                "target_fit": item["target_fit"],
                "tags": item["tags"],
                "notes": item["notes"],
                "source_files": "; ".join(f"{d.get('source_type')}: {d.get('filename')}" for d in docs),
                "document_count": len(docs),
            }
        )
    formula_safe_frame(pd.DataFrame(rows)).to_csv(csv_path, index=False)
    return {"markdown": md_path, "json": json_path, "csv": csv_path}

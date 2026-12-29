"""Decide whether imported text is a résumé, before any person is created."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re

import parser


ACCEPT = "accept"
REVIEW = "review"
REJECT = "reject"


@dataclass(frozen=True)
class DocumentCheck:
    decision: str
    reason: str = ""


# Each pattern counts once. They match whole lines or labels, so a résumé that
# only mentions invoices, reports or letters in a sentence does not count.
_NOT_RESUME_MARKERS = {
    "an invoice": (
        r"^(?:tax |sales |commercial |proforma |pro forma )?(?:invoice|rechnung|factura|facture|fattura)\b(?:\s*(?:#|no\.?|number|nr\.?)?\s*:?\s*[\w-]*\d[\w-]*)?$",
        r"^(?:invoice|rechnungs|factura|facture)[ -]*(?:number|no\.?|#|date|nummer|datum)\b",
        r"^(?:bill(?:ed)? to|sold to|remit to)\b",
        r"^(?:amount due|balance due|total due|due date|payment terms|payment due)\b",
        r"^(?:sub-?total|zwischensumme|sous-total)\b",
        r"^(?:purchase order|p\.?o\.?)\s*(?:number|no\.?|#)",
        r"\b(?:qty|quantity)\b.*\b(?:price|rate|amount|total)\b",
    ),
    "a receipt": (
        r"^(?:sales |payment |official |store )?(?:receipt|quittung|recibo|reçu)\b(?:\s*(?:#|no\.?|number)?\s*:?\s*[\w-]*\d[\w-]*)?$",
        r"^(?:receipt|order|transaction)\s*(?:number|no\.?|#|id|date)\b",
        r"^sub-?total\b",
        r"^(?:sales tax|tax|vat|tip|total|total paid|amount paid|change due|cash)\b\s*:?\s*[$€£]?\s*\d+[.,]\d{2}$",
        r"^(?:paid with|payment method|card ending|visa|mastercard)\b",
        r"\bthank you for (?:your (?:purchase|order|payment)|shopping)\b",
    ),
    "a report": (
        r"^(?:[\w&'’-]+ ){0,6}report(?: (?:for|on) .{1,60}| \d{4}| q[1-4].{0,8})?$",
        r"^(?:table of contents|contents)$",
        r"^(?:prepared (?:by|for)|submitted (?:by|to)|report date)\b",
        r"^(?:\d+[.)]?\d*\s+)?(?:abstract|introduction|methodology|methods|findings|key findings|results|discussion|conclusions?|appendix(?: [a-z])?)$",
    ),
    "a letter": (
        r"^(?:dear\b.{0,60}|to whom it may concern)\W?$",
        r"^(?:sehr geehrte|estimad[oa]s?|cher |chère |madame, monsieur|prezad[oa]s?|gentile )",
        r"^(?:(?:yours |very )?(?:sincerely|faithfully|truly)(?: yours)?|(?:kind|best|warm) regards|regards|respectfully(?: yours)?)\W?$",
        r"^(?:mit freundlichen grüßen|atentamente|cordialement|cordialmente|distinti saluti)\W?$",
        r"^(?:re|subject|betreff|asunto|objet)\s*:",
        r"\bi am writing to\b",
    ),
}
_NOT_RESUME_RES = {
    kind: tuple(re.compile(pattern, re.IGNORECASE) for pattern in patterns)
    for kind, patterns in _NOT_RESUME_MARKERS.items()
}

_SECTION_KINDS = {
    "experience": r"experience|experiences|experiencia|esperienza|employment|work history|career history|"
                  r"berufserfahrung|werdegang|parcours|laboral",
    "education": r"education|academic|educacion|educacao|formation|formacion|formacao|formazione|ausbildung|qualifications?",
    "skills": r"skills|competencies|competences|competencias|competenze|habilidades|kenntnisse|strengths",
    "summary": r"summary|profile|profil|perfil|profilo|objective|objetivo|objectif|resumen|resumo|about",
    "extras": r"certifications?|certificates|licenses|languages|idiomas|langues|sprachen|projects|proyectos|"
              r"projets|projekte|awards|publications|volunteer|references|referencias|referenzen|achievements",
}
_SECTION_RES = {kind: re.compile(rf"\b(?:{pattern})\b") for kind, pattern in _SECTION_KINDS.items()}
_TITLE_RE = re.compile(r"\b(?:curriculum vitae|curriculum|resume|cv|lebenslauf|hoja de vida)\b")
_FILENAME_HINT_RE = re.compile(r"(?<![a-z])(?:resume|cv|curriculum|lebenslauf|linkedin)(?![a-z])")
_YEAR_RANGE_RE = re.compile(r"\b(?:19|20)\d{2}\s*(?:-|–|—|to)\s*(?:(?:19|20)\d{2}|present|current|now)\b", re.IGNORECASE)
_WEAK_EVIDENCE_RE = re.compile(
    r"\b(?:experience|experienced|skills?|skilled|degree|bachelor|master|mba|phd|diploma|certified|"
    r"graduate|university|college|linkedin\.com/in/)", re.IGNORECASE,
)


def _section_kinds(line: str) -> set[str]:
    """Match "Skills" and "Skills: Python, SQL" without matching sentences."""
    label = line.split(":", 1)[0]
    if len(label) > 50 or not parser.is_document_heading(label):
        return set()
    folded = parser.fold_text(label)
    if len(folded.split()) > 2 and all(len(word) == 1 for word in folded.split()):
        folded = folded.replace(" ", "")
    return {kind for kind, pattern in _SECTION_RES.items() if pattern.search(folded)}


def check_document(text: str, *, filename: str = "", has_job_title: bool = False) -> DocumentCheck:
    lines = [" ".join(line.split()).strip(" -•*|") for line in (text or "").splitlines()]
    lines = [line for line in lines if line]
    if not lines:
        return DocumentCheck(ACCEPT)  # Empty text has its own message.

    sections: set[str] = set()
    for line in lines:
        sections |= _section_kinds(line)
    titled = any(
        _TITLE_RE.search(parser.fold_text(line)) and parser.is_document_heading(line) for line in lines[:5]
    )
    stem = parser.fold_text(Path(filename).stem)
    named_resume = bool(_FILENAME_HINT_RE.search(stem)) and "letter" not in stem
    # Reports also have summaries and references, so only career sections and a
    # résumé title can outweigh signs of another document type. Several date
    # ranges suggest a work history under headings this module does not know.
    career = len(sections & {"experience", "education", "skills"}) + (2 if titled else 0)
    career += len(_YEAR_RANGE_RE.findall("\n".join(lines))) >= 2

    kind, markers = max(
        ((kind, sum(any(pattern.search(line) for line in lines) for pattern in patterns))
         for kind, patterns in _NOT_RESUME_RES.items()),
        key=lambda item: item[1],
    )
    if markers >= 2 and not career and not named_resume:
        return DocumentCheck(REJECT, f"this looks like {kind}, not a résumé")
    if markers >= 2 or (markers and not career and len(sections) < 2):
        return DocumentCheck(REVIEW, f"This file may be {kind} rather than a résumé")
    joined = "\n".join(lines)
    if not (
        sections or titled or named_resume or has_job_title
        or _YEAR_RANGE_RE.search(joined) or _WEAK_EVIDENCE_RE.search(joined)
    ):
        return DocumentCheck(REVIEW, "This file does not have the usual parts of a résumé")
    return DocumentCheck(ACCEPT)

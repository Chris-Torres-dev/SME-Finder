from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import re
from typing import Any, Callable, Iterable, Mapping

import roster_service
from imports.document_extraction import ExtractedCandidate
from providers.gemini import ProviderFailure
from services.provider_usage import estimate_gemini_cost


EXTRACTION_VERSION = "demo_organization-profile-enrichment-v1"
SCALAR_FIELDS = (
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
)
LIST_FIELDS = (
    "skills_json",
    "roles_json",
    "education_json",
    "work_experience_json",
    "certifications_json",
    "projects_json",
    "languages_json",
    "licenses_json",
    "professional_links_json",
)
OBJECT_FIELDS = (
    "resume_structured_json",
    "linkedin_structured_json",
    "confidence_by_section_json",
)
SUPPORTED_FIELDS = (*SCALAR_FIELDS, *LIST_FIELDS, *OBJECT_FIELDS)
RAW_SOURCE_FIELDS = ("resume_info", "linkedin_info", "notes")
STRUCTURED_SOURCE_FACT_FIELDS = {
    "preferred_name",
    "email",
    "phone",
    "location",
    "current_title",
    "current_employer",
    "professional_summary",
    "personal_biography",
    "linkedin_url",
    "portfolio_url",
    "github_url",
    "skill",
    "role",
    "education",
    "employment_history",
    "certification",
    "license",
    "project",
    "language",
    "professional_link",
}
NO_SOURCE_MESSAGE = "No source information is available for structured enrichment."
_NAME_LINE = re.compile(r"(?im)^(?:candidate\s+name|profile\s+name|name)\s*:\s*(?P<name>[^\r\n]+)\s*$")
_DRIVE_URL = re.compile(r"https?://(?:drive\.google\.com|docs\.google\.com)/[^\s)\]>]+", re.I)


@dataclass(frozen=True)
class SupplementalProfile:
    canonical_name: str
    profile_text: str
    original_pdf_url: str = ""

    @property
    def exact_key(self) -> str:
        return exact_name_key(self.canonical_name)


@dataclass(frozen=True)
class EnrichmentPlan:
    candidate_id: Any
    canonical_name: str
    source_hash: str
    source_text: str
    source_documents: list[dict[str, Any]]
    source_types: list[str]
    existing: dict[str, Any]

    @property
    def has_source(self) -> bool:
        return bool(self.source_text.strip())


def exact_name_key(value: Any) -> str:
    return " ".join(str(value or "").strip().casefold().split())


def _json_value(value: Any, default: Any) -> Any:
    if isinstance(value, (dict, list)):
        return value
    try:
        loaded = json.loads(str(value or ""))
    except (TypeError, ValueError, json.JSONDecodeError):
        return default
    return loaded if isinstance(loaded, type(default)) else default


def is_blank(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, (list, dict)):
        return not value
    text = roster_service.clean_value(value)
    if not text or text == roster_service.NO_INFO:
        return True
    if text.lower() in {
        "null",
        "none",
        "not provided",
        "no information provided",
        "not found in source",
    }:
        return True
    if text in {"[]", "{}"}:
        return True
    return False


def estimate_enrichment_cost_microunits(
    source_text: str,
    model: str,
    *,
    estimated_output_tokens: int = 1500,
) -> int:
    """Return a paid-tier planning estimate in millionths of a USD."""
    if not str(source_text or "").strip():
        return 0
    estimated_input_tokens = max(1, (len(source_text) + 3) // 4)
    estimate = estimate_gemini_cost(
        model,
        input_tokens=estimated_input_tokens,
        output_tokens=max(0, int(estimated_output_tokens)),
    )
    total = estimate.get("estimated_total_cost_usd")
    return max(0, round(float(total) * 1_000_000)) if total is not None else 0


def reported_cost_microunits(provider: Any) -> int:
    usage = getattr(provider, "last_usage_event", None)
    if not isinstance(usage, dict):
        return 0
    total = usage.get("estimated_total_cost_usd")
    return max(0, round(float(total) * 1_000_000)) if total is not None else 0


def parse_supplemental_profiles(text: str) -> list[SupplementalProfile]:
    """Parse named profile records without ever performing fuzzy identity matching."""
    raw = str(text or "")
    matches = list(_NAME_LINE.finditer(raw))
    profiles: list[SupplementalProfile] = []
    for index, match in enumerate(matches):
        start = match.end()
        end = matches[index + 1].start() if index + 1 < len(matches) else len(raw)
        canonical_name = " ".join(match.group("name").strip().split())
        body = raw[start:end].strip("\r\n -=")
        if not canonical_name or not body:
            continue
        url_match = _DRIVE_URL.search(body)
        profiles.append(
            SupplementalProfile(
                canonical_name=canonical_name,
                profile_text=body,
                original_pdf_url=url_match.group(0).rstrip(".,;") if url_match else "",
            )
        )
    return profiles


def index_supplemental_profiles(
    profiles: Iterable[SupplementalProfile],
) -> tuple[dict[str, SupplementalProfile], list[str]]:
    indexed: dict[str, SupplementalProfile] = {}
    conflicts: list[str] = []
    for profile in profiles:
        key = profile.exact_key
        if not key:
            continue
        if key in indexed:
            conflicts.append(profile.canonical_name)
            indexed.pop(key, None)
            continue
        if key not in {exact_name_key(name) for name in conflicts}:
            indexed[key] = profile
    return indexed, sorted(set(conflicts), key=str.casefold)


def _safe_source_document(item: Any) -> dict[str, Any] | None:
    if not isinstance(item, dict):
        return None
    safe = {
        key: item.get(key)
        for key in ("source_type", "filename", "url", "source_url", "document_id", "uploaded_at")
        if item.get(key) not in (None, "")
    }
    return safe or None


def _stored_source_sections(
    source_contents: Iterable[dict[str, Any]],
) -> list[tuple[str, str]]:
    """Return meaningful, persisted source sections for eligibility and planning."""
    sections: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for source in source_contents:
        if not isinstance(source, dict):
            continue
        raw_text = roster_service.clean_value(source.get("raw_text"))
        if not is_blank(raw_text):
            item = ("profile_source", f"[Stored profile source]\n{raw_text}")
            if item not in seen:
                seen.add(item)
                sections.append(item)

        fact_lines: list[str] = []
        for fact in source.get("facts") or []:
            if not isinstance(fact, dict):
                continue
            field_name = str(fact.get("field_name") or "").strip()
            value = fact.get("extracted_value")
            if field_name not in STRUCTURED_SOURCE_FACT_FIELDS or is_blank(value):
                continue
            label = field_name.replace("_", " ").title()
            fact_lines.append(f"{label}: {roster_service.clean_value(value)}")
        if fact_lines:
            content = "[Stored structured profile facts]\n" + "\n".join(dict.fromkeys(fact_lines))
            item = ("profile_source:structured_facts", content)
            if item not in seen:
                seen.add(item)
                sections.append(item)
    return sections


def build_enrichment_plan(
    candidate: dict[str, Any],
    *,
    source_contents: Iterable[dict[str, Any]] = (),
    supplemental: SupplementalProfile | None = None,
) -> EnrichmentPlan:
    candidate_id = candidate.get("id")
    canonical_name = str(candidate.get("canonical_name") or "").strip()
    sections: list[str] = []
    source_types: list[str] = []
    documents = [
        document
        for item in _json_value(candidate.get("source_documents_json"), [])
        if (document := _safe_source_document(item)) is not None
    ]

    for field in RAW_SOURCE_FIELDS:
        value = roster_service.clean_value(candidate.get(field))
        if not value or value == roster_service.NO_INFO:
            continue
        label = field.removesuffix("_info").replace("_", " ").title()
        sections.append(f"[{label} source]\n{value}")
        source_types.append(field)

    for evidence in candidate.get("candidate_evidence") or []:
        if not isinstance(evidence, dict):
            continue
        content = roster_service.clean_value(evidence.get("content"))
        if not content or content == roster_service.NO_INFO:
            continue
        source_type = str(evidence.get("source_type") or "evidence")
        marker = f"[Stored {source_type} source]\n{content}"
        if marker not in sections:
            sections.append(marker)
            source_types.append(f"candidate_evidence:{source_type}")

    for source_type, content in _stored_source_sections(source_contents):
        sections.append(content)
        source_types.append(source_type)

    if supplemental is not None:
        if supplemental.exact_key != exact_name_key(canonical_name):
            raise ValueError("Supplemental profile must exactly match the candidate canonical name.")
        sections.append(f"[Authoritative LinkedIn PDF profile]\n{supplemental.profile_text}")
        source_types.append("supplemental_linkedin_pdf")
        if supplemental.original_pdf_url:
            documents.append(
                {
                    "source_type": "supplemental_linkedin_pdf",
                    "url": supplemental.original_pdf_url,
                }
            )

    source_text = "\n\n".join(sections)
    hash_payload = json.dumps(
        {
            "candidate_id": str(candidate_id),
            "canonical_name": canonical_name,
            "source_text": source_text,
            "source_documents": documents,
            "version": EXTRACTION_VERSION,
        },
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return EnrichmentPlan(
        candidate_id=candidate_id,
        canonical_name=canonical_name,
        source_hash=hashlib.sha256(hash_payload.encode("utf-8")).hexdigest(),
        source_text=source_text,
        source_documents=documents,
        source_types=sorted(set(source_types)),
        existing=dict(candidate),
    )


def has_usable_enrichment_source(
    candidate: dict[str, Any],
    *,
    supplemental_keys: Iterable[str] = (),
    source_contents: Iterable[dict[str, Any]] = (),
) -> bool:
    """Return whether a candidate has source material safe to use for enrichment."""
    if any(not is_blank(candidate.get(field)) for field in RAW_SOURCE_FIELDS):
        return True
    if any(
        isinstance(item, dict) and not is_blank(item.get("content"))
        for item in candidate.get("candidate_evidence") or []
    ):
        return True
    if _stored_source_sections(source_contents):
        return True
    return exact_name_key(candidate.get("canonical_name")) in set(supplemental_keys)


def profile_population_counts(candidates: Iterable[dict[str, Any]]) -> dict[str, int]:
    rows = list(candidates)
    return {
        field: sum(1 for candidate in rows if not is_blank(candidate.get(field)))
        for field in SUPPORTED_FIELDS
    }


def audit_candidates(
    candidates: Iterable[dict[str, Any]],
    supplemental_profiles: Iterable[SupplementalProfile] = (),
    *,
    source_contents_by_candidate: Mapping[str, Iterable[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    rows = list(candidates)
    supplemental = list(supplemental_profiles)
    indexed, supplemental_conflicts = index_supplemental_profiles(supplemental)
    names: dict[str, list[dict[str, Any]]] = {}
    for candidate in rows:
        names.setdefault(exact_name_key(candidate.get("canonical_name")), []).append(candidate)
    duplicate_names = sorted(
        [str(group[0].get("canonical_name") or "") for group in names.values() if len(group) > 1],
        key=str.casefold,
    )
    candidate_keys = set(names)
    exact_matches = sorted(
        [indexed[key].canonical_name for key in indexed if key in candidate_keys],
        key=str.casefold,
    )
    unmatched = sorted(
        [profile.canonical_name for key, profile in indexed.items() if key not in candidate_keys],
        key=str.casefold,
    )
    usable_source = 0
    no_source_names: list[str] = []
    for candidate in rows:
        source_contents = (source_contents_by_candidate or {}).get(str(candidate.get("id")), ())
        if has_usable_enrichment_source(
            candidate,
            supplemental_keys=indexed,
            source_contents=source_contents,
        ):
            usable_source += 1
        else:
            no_source_names.append(str(candidate.get("canonical_name") or ""))
    population = profile_population_counts(rows)
    enriched = sum(1 for candidate in rows if any(not is_blank(candidate.get(field)) for field in SUPPORTED_FIELDS))
    return {
        "total_candidates": len(rows),
        "candidates_with_usable_source": usable_source,
        "candidates_already_enriched": enriched,
        "candidates_needing_enrichment": sum(
            1
            for candidate in rows
            if has_usable_enrichment_source(
                candidate,
                supplemental_keys=indexed,
                source_contents=(source_contents_by_candidate or {}).get(str(candidate.get("id")), ()),
            )
            and any(is_blank(candidate.get(field)) for field in SUPPORTED_FIELDS)
        ),
        "candidates_without_source_information": len(rows) - usable_source,
        "candidate_names_without_source": sorted(no_source_names, key=str.casefold),
        "structured_field_population": population,
        "duplicate_candidate_names": duplicate_names,
        "duplicate_supplemental_names": supplemental_conflicts,
        "exact_name_matches": exact_matches,
        "unmatched_supplemental_profiles": unmatched,
    }


def _clean_extracted_fields(extracted: ExtractedCandidate) -> dict[str, Any]:
    raw = extracted.structured_fields()
    cleaned: dict[str, Any] = {}
    for field in SUPPORTED_FIELDS:
        value = raw.get(field)
        if field in LIST_FIELDS:
            value = _json_value(value, [])
        elif field in OBJECT_FIELDS:
            value = _json_value(value, {})
        else:
            value = roster_service.clean_value(value)
        if not is_blank(value):
            cleaned[field] = value
    return cleaned


def prepare_enrichment_patch(
    plan: EnrichmentPlan,
    provider_result: dict[str, Any],
) -> dict[str, Any]:
    extracted = ExtractedCandidate.model_validate(provider_result)
    provider_name = exact_name_key(extracted.candidate_name)
    expected_name = exact_name_key(plan.canonical_name)
    review_reasons = list(extracted.review_reasons or [])
    identity_conflict = bool(provider_name and provider_name != expected_name)
    if identity_conflict:
        review_reasons.append("Provider identity did not exactly match the candidate canonical name.")
        return {
            "patch": {},
            "fields_to_fill": [],
            "fields_to_skip": list(SUPPORTED_FIELDS),
            "evidence": [],
            "sources": plan.source_documents,
            "review_required": True,
            "review_reasons": review_reasons,
        }

    extracted_fields = _clean_extracted_fields(extracted)
    patch: dict[str, Any] = {}
    fields_to_fill: list[str] = []
    fields_to_skip: list[str] = []
    evidence: list[dict[str, Any]] = []

    for field in SUPPORTED_FIELDS:
        if not is_blank(plan.existing.get(field)):
            fields_to_skip.append(field)
            continue
        value = extracted_fields.get(field)
        if is_blank(value):
            fields_to_skip.append(field)
            continue
        patch[field] = value
        fields_to_fill.append(field)
        evidence.append(
            {
                "field": field,
                "candidate_id": str(plan.candidate_id),
                "source_hash": plan.source_hash,
                "source_types": plan.source_types,
                "extraction_version": EXTRACTION_VERSION,
            }
        )

    review_required = (
        extracted.review_state == "needs_attention"
        or bool(review_reasons)
        or bool(extracted.review_flag)
    )
    return {
        "patch": patch,
        "fields_to_fill": fields_to_fill,
        "fields_to_skip": fields_to_skip,
        "evidence": evidence,
        "sources": plan.source_documents,
        "review_required": review_required,
        "review_reasons": review_reasons,
    }


class EnrichmentRunner:
    """Bounded, resumable orchestration. The backend owns all tenant checks and writes."""

    def __init__(self, backend: Any, provider: Any, *, batch_size: int = 10) -> None:
        self.backend = backend
        self.provider = provider
        self.batch_size = max(1, min(int(batch_size), 25))

    def run(
        self,
        candidate_ids: Iterable[Any],
        *,
        supplemental_profiles: Iterable[SupplementalProfile] = (),
        progress: Callable[[dict[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        selected_ids = list(dict.fromkeys(candidate_ids))
        if not selected_ids:
            raise ValueError("Select at least one candidate before starting enrichment.")
        candidates = {
            str(candidate.get("id")): candidate
            for candidate in self.backend.list_candidates()
            if str(candidate.get("id")) in {str(value) for value in selected_ids}
        }
        if len(candidates) != len(selected_ids):
            raise ValueError("Every selected candidate must belong to the active company.")

        supplemental, conflicts = index_supplemental_profiles(supplemental_profiles)
        if conflicts:
            raise ValueError("Conflicting supplemental profile names require manual review.")

        provider_status = self.backend.ai_provider_status()
        model_identifier = str(getattr(provider_status, "extraction_model", "") or "")
        load_source_material = getattr(self.backend, "candidate_source_material_for_candidates", None)
        source_material = (
            load_source_material(selected_ids)
            if callable(load_source_material)
            else {str(candidate_id): self.backend.candidate_source_material(candidate_id) for candidate_id in selected_ids}
        )
        plans: dict[str, EnrichmentPlan] = {}
        for candidate_id in selected_ids:
            candidate = candidates[str(candidate_id)]
            exact_supplemental = supplemental.get(exact_name_key(candidate.get("canonical_name")))
            plans[str(candidate_id)] = build_enrichment_plan(
                candidate,
                source_contents=source_material.get(str(candidate_id), []),
                supplemental=exact_supplemental,
            )
        estimated_cost = sum(
            estimate_enrichment_cost_microunits(plan.source_text, model_identifier)
            for plan in plans.values()
        )
        job_id = self.backend.create_enrichment_job(
            selected_ids,
            schema_version=EXTRACTION_VERSION,
            provider_identifier="gemini",
            model_identifier=model_identifier,
            estimated_cost_microunits=estimated_cost,
        )
        counters = {
            "job_id": job_id,
            "processed": 0,
            "updated": 0,
            "unchanged": 0,
            "skipped": 0,
            "needs_attention": 0,
            "provider_failures": 0,
            "database_failures": 0,
            "remaining": len(selected_ids),
            "estimated_cost_microunits": estimated_cost,
        }

        for batch_start in range(0, len(selected_ids), self.batch_size):
            for candidate_id in selected_ids[batch_start : batch_start + self.batch_size]:
                plan = plans[str(candidate_id)]
                item_estimated_cost = estimate_enrichment_cost_microunits(plan.source_text, model_identifier)
                registration = self.backend.register_enrichment_item(
                    job_id,
                    candidate_id,
                    source_hash=plan.source_hash,
                    enrichment_version=EXTRACTION_VERSION,
                    estimated_cost_microunits=item_estimated_cost,
                )
                item_id = registration.get("item_id")
                if registration.get("duplicate"):
                    counters["skipped"] += 1
                elif not plan.has_source:
                    self.backend.mark_enrichment_item(
                        item_id,
                        status="skipped",
                        failure_category="no_source_information",
                    )
                    counters["skipped"] += 1
                else:
                    try:
                        provider_result = self.provider.extract_candidate_json(
                            plan.source_text,
                            filename=f"candidate-{candidate_id}-stored-sources",
                        )
                        prepared = prepare_enrichment_patch(plan, provider_result)
                        result = self.backend.apply_enrichment_item(
                            item_id,
                            patch=prepared["patch"],
                            fields_to_fill=prepared["fields_to_fill"],
                            fields_to_skip=prepared["fields_to_skip"],
                            evidence=prepared["evidence"],
                            sources=prepared["sources"],
                            review_required=prepared["review_required"],
                            review_reasons=prepared["review_reasons"],
                            actual_cost_microunits=reported_cost_microunits(self.provider),
                        )
                        if prepared["review_required"]:
                            counters["needs_attention"] += 1
                        elif result.get("fields_filled"):
                            counters["updated"] += 1
                        else:
                            counters["unchanged"] += 1
                    except ProviderFailure as exc:
                        self.backend.mark_enrichment_item(
                            item_id,
                            status="provider_failed",
                            failure_category=exc.code,
                        )
                        counters["provider_failures"] += 1
                    except Exception:
                        self.backend.mark_enrichment_item(
                            item_id,
                            status="database_failed",
                            failure_category="database_update_failed",
                            actual_cost_microunits=reported_cost_microunits(self.provider),
                        )
                        counters["database_failures"] += 1
                counters["processed"] += 1
                counters["remaining"] -= 1
                if progress is not None:
                    progress(dict(counters))

        final = self.backend.finish_enrichment_job(job_id)
        return {**counters, **final}

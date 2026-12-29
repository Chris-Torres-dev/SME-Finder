from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from pydantic import BaseModel, Field, ValidationError

import ai_service
import roster_service
from providers.base import AIProvider, NoAIProvider


class ExtractedCandidate(BaseModel):
    candidate_name: str = ""
    preferred_name: str = ""
    email: str = ""
    phone: str = ""
    linkedin_url: str = ""
    portfolio_url: str = ""
    github_url: str = ""
    location: str = ""
    current_title: str = ""
    current_company: str = ""
    professional_summary: str = ""
    personal_biography: str = ""
    source_type: str = "Document"
    include: str = "active"
    linkedin_information: str = ""
    resume_information: str = ""
    notes: str = ""
    review_flag: str = ""
    review_reason: str = ""
    searchable_skills: list[str] = Field(default_factory=list)
    searchable_roles: list[str] = Field(default_factory=list)
    searchable_education: list[str] = Field(default_factory=list)
    searchable_certifications: list[str] = Field(default_factory=list)
    searchable_experience_evidence: list[str] = Field(default_factory=list)
    work_experience: list[dict[str, Any]] = Field(default_factory=list)
    projects: list[dict[str, Any]] = Field(default_factory=list)
    languages: list[str] = Field(default_factory=list)
    licenses: list[str] = Field(default_factory=list)
    professional_links: list[str] = Field(default_factory=list)
    contact_information: dict[str, str] = Field(default_factory=dict)
    source_metadata: dict[str, Any] = Field(default_factory=dict)
    source_documents: list[dict[str, Any]] = Field(default_factory=list)
    evidence_records: list[dict[str, Any]] = Field(default_factory=list)
    confidence_by_section: dict[str, Any] = Field(default_factory=dict)
    review_state: str = "pending"
    review_reasons: list[str] = Field(default_factory=list)

    def compatible_roster_row(self) -> dict[str, str]:
        review_flag = self.review_flag
        review_reason = self.review_reason
        if not self.candidate_name:
            review_flag = review_flag or "Needs attention"
            review_reason = review_reason or "Candidate name missing"
        return {
            "Name": self.candidate_name,
            "Source Type": self.source_type,
            "Include": self.include,
            "LinkedIn Info preview": ai_service.redact_pii(self.linkedin_information),
            "Resume Info preview": ai_service.redact_pii(self.resume_information),
            "Notes": ai_service.redact_pii(self.notes),
            "Review Flag": review_flag,
            "Review Reason": review_reason,
        }

    def structured_fields(self) -> dict[str, Any]:
        return {
            "preferred_name": self.preferred_name,
            "email": self.email or self.contact_information.get("email", ""),
            "phone": self.phone or self.contact_information.get("phone", ""),
            "linkedin_url": self.linkedin_url or self.contact_information.get("linkedin_url", ""),
            "portfolio_url": self.portfolio_url or self.contact_information.get("portfolio_url", ""),
            "github_url": self.github_url or self.contact_information.get("github_url", ""),
            "location": self.location,
            "current_title": self.current_title,
            "current_company": self.current_company,
            "professional_summary": self.professional_summary,
            "personal_biography": self.personal_biography,
            "skills_json": self.searchable_skills,
            "roles_json": self.searchable_roles,
            "education_json": self.searchable_education,
            "work_experience_json": self.work_experience,
            "certifications_json": self.searchable_certifications,
            "projects_json": self.projects,
            "languages_json": self.languages,
            "licenses_json": self.licenses,
            "professional_links_json": self.professional_links,
            "resume_structured_json": {"text": self.resume_information},
            "linkedin_structured_json": {"text": self.linkedin_information},
            "source_documents_json": self.source_documents,
            "evidence_records_json": self.evidence_records,
            "confidence_by_section_json": self.confidence_by_section,
            "review_state": self.review_state,
            "review_reasons_json": self.review_reasons,
        }


@dataclass
class DocumentExtractionService:
    provider: AIProvider = field(default_factory=NoAIProvider)

    def extract(self, text: str, *, filename: str = "") -> ExtractedCandidate:
        clean_text = roster_service.clean_value(text)
        if not clean_text:
            return ExtractedCandidate(
                source_type="Document",
                review_flag="Needs attention",
                review_reason="No extractable text found",
                source_metadata={"filename": filename},
            )
        data = self.provider.extract_candidate_json(clean_text, filename=filename)
        try:
            candidate = ExtractedCandidate.model_validate(data)
        except ValidationError as exc:
            return ExtractedCandidate(
                source_type="Document",
                resume_information=clean_text[:1000],
                review_flag="Needs attention",
                review_reason=f"AI output failed validation: {exc.errors()[0]['msg']}",
                source_metadata={"filename": filename},
            )
        candidate.source_metadata.setdefault("filename", filename)
        return candidate

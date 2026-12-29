from __future__ import annotations

import hashlib
import io
import json
import logging
import re
import sqlite3
import uuid
from dataclasses import dataclass
from typing import Any, Mapping

import httpx
import pandas as pd
from postgrest.exceptions import APIError
from postgrest.types import ReturnMethod

import db
import roster_service
import supabase_client
from components.candidate_sections import filter_candidate_search
from models.saas import ProviderKind
from providers.base import ProviderConfig
from providers.gemini import SAFE_FAILURE_MESSAGES, GeminiProvider, ProviderFailure
from services.provider_keys import validate_gemini_model
from services.provider_keys import _fernet_from_secret, default_key_secret
from services.request_control import RequestDecision, governor
from security.exports import formula_safe_frame
from security.redaction import scrub_metadata


CANDIDATE_FIELDS = [
    "canonical_name",
    "normalized_name",
    "include_status",
    "source_type",
    "linkedin_pdf",
    "linkedin_info",
    "resume_pdf",
    "resume_info",
    "notes",
    "review_flag",
    "review_reason",
    "zip_linkedin_source_path",
    "zip_resume_source_paths",
    "preferred_name",
    "email",
    "phone",
    "linkedin_url",
    "location",
    "current_title",
    "current_company",
    "professional_summary",
    "personal_biography",
    "portfolio_url",
    "github_url",
    "skills_json",
    "roles_json",
    "education_json",
    "work_experience_json",
    "certifications_json",
    "projects_json",
    "languages_json",
    "licenses_json",
    "professional_links_json",
    "resume_structured_json",
    "linkedin_structured_json",
    "source_documents_json",
    "evidence_records_json",
    "confidence_by_section_json",
    "review_state",
    "review_reasons_json",
]
# Columns that carry review, inclusion, or authorization meaning. A Company
# Member may never write these directly: approving their own records, or
# soft-deleting one through include_status, is a Company Owner action.
# ``tenant_id``/``approved`` are not in CANDIDATE_FIELDS at all and are always
# set server-side, but they are listed here so the scrub is explicit.
PROTECTED_CANDIDATE_FIELDS = frozenset({
    "tenant_id",
    "company_id",
    "id",
    "approved",
    "review_state",
    "review_flag",
    "review_reason",
    "review_reasons_json",
    "include_status",
})
# The explicit allowlist of candidate/profile columns a Member may set.
MEMBER_EDITABLE_CANDIDATE_FIELDS = [
    field for field in CANDIDATE_FIELDS if field not in PROTECTED_CANDIDATE_FIELDS
]
SUPABASE_PAGE_SIZE = 500
# The People Database table must never require source documents, raw evidence,
# or large structured profile payloads. Keep this list deliberately small and
# shared by the paginated browse query.
PEOPLE_DATABASE_LIST_FIELDS = (
    "id", "canonical_name", "preferred_name", "email", "phone", "current_title",
    "current_company", "location", "skills_json", "education_json",
    "certifications_json", "languages_json", "source_type", "review_state",
    "review_flag", "review_reason", "created_at", "updated_at",
)
LOGGER = logging.getLogger("sme_finder.audit")
_SUPABASE_WRITE_OPERATIONS = frozenset({
    "candidate_insert",
    "profile_source_insert",
    "profile_source_content_insert",
    "extracted_facts_insert",
    "import_batch_insert",
    "usage_event_insert",
    "profile_fact_source_insert",
    "profile_fact_insert",
})
_WRITE_DIAGNOSTIC_ID_ATTR = "_sme_diagnostic_id"
_WRITE_OPERATION_ATTR = "_sme_write_operation"
_LOCAL_VAULT_SECRET = default_key_secret()
HIDDEN_INCLUDE_STATUSES = {"excluded", "archived", "deleted", "removed", "inactive"}
PROTECTED_SOURCE_TEXT_FIELD = "_protected_source_text"
PROFILE_SOURCE_TYPES = {
    "resume_pdf", "resume_docx", "linkedin", "personal_profile", "manual_entry",
    "spreadsheet", "website", "uploaded_document", "notes", "other",
}
PROFILE_SCALAR_FACT_FIELDS = {
    "canonical_name": "full_name",
    "preferred_name": "preferred_name",
    "email": "email",
    "phone": "phone",
    "location": "location",
    "current_title": "current_title",
    "current_company": "current_employer",
    "professional_summary": "professional_summary",
    "personal_biography": "personal_biography",
    "linkedin_url": "linkedin_url",
    "portfolio_url": "portfolio_url",
    "github_url": "github_url",
    "resume_info": "resume_text",
    "linkedin_info": "linkedin_profile",
    "notes": "uploaded_notes",
}
PROFILE_LIST_FACT_FIELDS = {
    "skills_json": "skill",
    "roles_json": "role",
    "education_json": "education",
    "work_experience_json": "employment_history",
    "certifications_json": "certification",
    "licenses_json": "license",
    "projects_json": "project",
    "languages_json": "language",
    "professional_links_json": "professional_link",
}
APPROVED_SCALAR_FACT_FIELDS = {fact_name: field for field, fact_name in PROFILE_SCALAR_FACT_FIELDS.items()}
APPROVED_LIST_FACT_FIELDS = {fact_name: field for field, fact_name in PROFILE_LIST_FACT_FIELDS.items()}


def _normalized_profile_source_type(value: Any, filename: str = "") -> str:
    source = str(value or "").strip().lower().replace("-", "_").replace(" ", "_")
    suffix = str(filename or "").lower().rsplit(".", 1)[-1] if "." in str(filename or "") else ""
    if "linkedin" in source:
        return "linkedin"
    if "personal" in source:
        return "personal_profile"
    if "manual" in source:
        return "manual_entry"
    if "note" in source:
        return "notes"
    if "website" in source or source == "url":
        return "website"
    if "spreadsheet" in source or suffix in {"csv", "xls", "xlsx"}:
        return "spreadsheet"
    if suffix in {"doc", "docx"} or source in {"doc", "docx"}:
        return "resume_docx"
    if suffix == "pdf" or source in {"resume", "pdf"}:
        return "resume_pdf"
    return "uploaded_document" if filename else "other"


def _source_mime_type(filename: str) -> str:
    suffix = str(filename or "").lower().rsplit(".", 1)[-1] if "." in str(filename or "") else ""
    return {
        "pdf": "application/pdf",
        "doc": "application/msword",
        "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "csv": "text/csv",
        "xls": "application/vnd.ms-excel",
        "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "txt": "text/plain",
    }.get(suffix, "")


def _profile_payload_records(
    payload: dict[str, Any],
    *,
    source_name: str = "",
    review_status_override: str = "",
    raw_source_text: str = "",
) -> tuple[dict[str, Any], list[dict[str, Any]], str]:
    source_documents = _json_load(payload.get("source_documents_json"), [])
    first_source = source_documents[0] if isinstance(source_documents, list) and source_documents and isinstance(source_documents[0], dict) else {}
    filename = str(first_source.get("filename") or source_name or "")
    original_url = str(first_source.get("url") or first_source.get("source_url") or "")
    source_type = _normalized_profile_source_type(payload.get("source_type"), filename)
    raw_review = str(review_status_override or payload.get("review_state") or "pending").strip().lower()
    review_status = raw_review if raw_review in {"approved", "rejected"} else "pending"
    verification_status = "verified" if review_status == "approved" else "rejected" if review_status == "rejected" else "pending"
    confidence_map = _json_load(payload.get("confidence_by_section_json"), {})
    numeric_confidences = [float(value) for value in confidence_map.values() if isinstance(value, int | float) and 0 <= float(value) <= 1]
    source_confidence = sum(numeric_confidences) / len(numeric_confidences) if numeric_confidences else None
    evidence_records = _json_load(payload.get("evidence_records_json"), [])
    evidence_excerpt = ""
    if isinstance(evidence_records, list):
        for record in evidence_records:
            if isinstance(record, dict) and record.get("text"):
                evidence_excerpt = str(record["text"])[:500]
                break
    raw_parts = []
    for field in ("resume_info", "linkedin_info", "notes"):
        value = roster_service.clean_value(payload.get(field))
        if value and value != roster_service.NO_INFO:
            raw_parts.append(value)
    source = {
        "source_type": source_type,
        "original_filename": filename,
        "original_url": original_url,
        "mime_type": _source_mime_type(filename),
        "extractor_version": "smi-finder-phase3-v1",
        "verification_status": verification_status,
        "confidence": source_confidence,
        "status": "active",
    }
    facts: list[dict[str, Any]] = []
    for candidate_field, fact_name in PROFILE_SCALAR_FACT_FIELDS.items():
        value = roster_service.clean_value(payload.get(candidate_field))
        if not value or value == roster_service.NO_INFO:
            continue
        facts.append({
            "field_name": fact_name,
            "extracted_value": value,
            "evidence_excerpt": evidence_excerpt or value[:500],
            "confidence": source_confidence,
            "review_status": review_status,
            "preferred": False,
            "ai_inferred": False,
        })
    for candidate_field, fact_name in PROFILE_LIST_FACT_FIELDS.items():
        values = _json_load(payload.get(candidate_field), [])
        if not isinstance(values, list):
            continue
        for value in values:
            clean_value = json.dumps(value, ensure_ascii=False, sort_keys=True) if isinstance(value, dict) else roster_service.clean_value(value)
            if clean_value:
                facts.append({
                    "field_name": fact_name,
                    "extracted_value": clean_value,
                    "evidence_excerpt": evidence_excerpt or clean_value[:500],
                    "confidence": source_confidence,
                    "review_status": review_status,
                    "preferred": False,
                    "ai_inferred": False,
                })
    protected_raw_text = roster_service.clean_value(raw_source_text)
    return source, facts, protected_raw_text or "\n\n".join(raw_parts)


@dataclass(frozen=True)
class TenantContext:
    id: str
    slug: str
    name: str


def _now() -> str:
    return db.now()


def _data(request):
    response = request.execute()
    return getattr(response, "data", None) or []


def _api_error_http_status(exc: APIError) -> int | None:
    """Return a numeric HTTP status only when the client exposes one directly."""
    for attribute in ("status_code", "status"):
        value = getattr(exc, attribute, None)
        if isinstance(value, int) and not isinstance(value, bool):
            return value
    return None


def _write_data(request, *, operation: str):
    """Execute a known Supabase write with safe, operation-level diagnostics.

    PostgREST's ``APIError`` includes message, details, and hint fields which
    may reflect request or database content.  Never format the exception or
    request here: the log line is deliberately limited to stable operational
    metadata needed to correlate the UI diagnostic.
    """
    if operation not in _SUPABASE_WRITE_OPERATIONS:
        raise ValueError("Unsupported Supabase write diagnostic operation.")
    try:
        return _data(request)
    except APIError as exc:
        diagnostic_id = uuid.uuid4().hex[:10]
        setattr(exc, _WRITE_DIAGNOSTIC_ID_ATTR, diagnostic_id)
        setattr(exc, _WRITE_OPERATION_ATTR, operation)
        LOGGER.error(
            "Supabase write failed [diagnostic_id=%s operation=%s exception_type=%s postgrest_code=%s http_status=%s]",
            diagnostic_id,
            operation,
            type(exc).__name__,
            getattr(exc, "code", None),
            _api_error_http_status(exc),
        )
        raise


class PartialImportError(RuntimeError):
    """Sanitized reconciliation for a failure after candidate rows committed."""

    def __init__(self, reconciliation: dict[str, Any], cause: Exception):
        super().__init__("Import stopped after candidate records were confirmed; review the reconciliation.")
        self.reconciliation = reconciliation
        self.__cause__ = cause
        diagnostic_id = getattr(cause, _WRITE_DIAGNOSTIC_ID_ATTR, "") or uuid.uuid4().hex[:10]
        self._sme_diagnostic_id = diagnostic_id


def _count(request) -> int:
    response = request.execute()
    count = getattr(response, "count", None)
    if count is not None:
        return int(count)
    return len(getattr(response, "data", None) or [])


def get_backend() -> "Backend":
    cfg = supabase_client.get_config()
    if cfg.configured:
        try:
            tenant = supabase_client.get_tenant(cfg.tenant_slug)
            if tenant:
                return Backend("supabase", TenantContext(id=tenant.id, slug=tenant.slug, name=tenant.name))
        except Exception:
            tenant = None
        raise RuntimeError("Supabase is configured, but the active tenant could not be resolved.")
    _ensure_sqlite_roster_schema()
    slug = cfg.tenant_slug or supabase_client.DEFAULT_TENANT_SLUG
    name = cfg.tenant_name or supabase_client.DEFAULT_TENANT_NAME
    return Backend("sqlite", TenantContext(id=slug, slug=slug, name=name))


class Backend:
    def __init__(
        self, kind: str, tenant: TenantContext, *, read_only: bool = False,
        audit_logger: Any | None = None, actor_user_id: str = "", allow_platform_enrichment: bool = False,
        can_manage: bool = False,
    ):
        self.kind = kind
        self.tenant = tenant
        self.tenant_id = tenant.id
        # ``read_only`` blocks every write (audited support, developer preview).
        self.read_only = read_only
        # ``can_manage`` additionally gates the Company Owner surface: review,
        # merge, delete, and provider credential management. A Company Member
        # is writable but not manageable.
        self.can_manage = can_manage
        self.audit_logger = audit_logger
        self.actor_user_id = actor_user_id
        self.allow_platform_enrichment = allow_platform_enrichment

    def _assert_mutable(self) -> None:
        if self.read_only:
            raise PermissionError("Audited support mode is read-only.")

    def _assert_manageable(self, operation: str = "This action") -> None:
        """Guard Company Owner operations that a Member must never perform."""
        self._assert_mutable()
        if not self.can_manage:
            raise PermissionError(f"{operation} requires a Company Owner.")

    def _assert_enrichment_mutable(self) -> None:
        if self.read_only and not self.allow_platform_enrichment:
            raise PermissionError("Only a Company Owner or Platform Owner can run profile enrichment.")

    def _writable_candidate_fields(self) -> list[str]:
        """Candidate columns the current actor may set directly."""
        if self.can_manage:
            return list(CANDIDATE_FIELDS)
        return list(MEMBER_EDITABLE_CANDIDATE_FIELDS)

    def _scrub_protected_candidate_fields(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Drop review/authorization columns a Member may never write."""
        if self.can_manage:
            return payload
        return {key: value for key, value in payload.items() if key not in PROTECTED_CANDIDATE_FIELDS}

    def _audit(self, action: str, *, target_type: str = "", target_id: Any = "", metadata: dict | None = None) -> None:
        if self.audit_logger is not None:
            try:
                self.audit_logger.record(
                    action,
                    company_id=self.tenant_id,
                    actor_user_id=self.actor_user_id or None,
                    target_type=target_type,
                    target_id=str(target_id or ""),
                    metadata=metadata or {},
                )
            except Exception as exc:
                LOGGER.error("Audit write failed [action=%s exception_type=%s]", action, type(exc).__name__)

    def record_export(self, export_format: str) -> None:
        self._audit("export_candidates", target_type="workspace", metadata={"format": export_format})

    def consume_request_budget(self, action: str, request_hash: str = "") -> RequestDecision:
        if self.kind == "supabase":
            data = _data(
                self._sb(admin=False).rpc(
                    "smi_consume_request_budget",
                    {"company_uuid": self.tenant_id, "request_action": action, "request_hash": request_hash},
                )
            )
            result = data if isinstance(data, dict) else {}
            decision = RequestDecision(
                allowed=bool(result.get("allowed")),
                remaining=int(result.get("remaining") or 0),
                retry_after_seconds=int(result.get("retry_after_seconds") or 0),
                duplicate=bool(result.get("duplicate")),
                reason=str(result.get("reason") or ""),
            )
        else:
            decision = governor.consume(self.tenant_id, self.actor_user_id or "local-user", action, request_hash)
        LOGGER.info(
            "Request budget decision [action=%s allowed=%s duplicate=%s reason=%s backend=%s]",
            action,
            decision.allowed,
            decision.duplicate,
            decision.reason or "none",
            self.kind,
        )
        return decision

    @property
    def label(self) -> str:
        return "Cloud Supabase connected" if self.kind == "supabase" else "SQLite fallback"

    @property
    def tenant_label(self) -> str:
        return f"{self.tenant.name} ({self.tenant.slug})"

    @property
    def short_tenant_id(self) -> str:
        return self.tenant_id[:8]

    def _sb(self, admin: bool = False):
        if admin:
            raise ValueError("Privileged Supabase access is not available to the application.")
        return supabase_client.get_client(admin=False)

    def list_candidates(self) -> list[dict[str, Any]]:
        candidates = self.list_candidates_for_scout()
        self.hydrate_candidates_for_scout(candidates)
        return candidates

    def list_candidate_page(
        self,
        *,
        page: int = 1,
        page_size: int = 25,
        sort_key: str = "canonical_name",
        ascending: bool = True,
        source_types: list[str] | None = None,
        review_state: str | None = None,
    ) -> tuple[list[dict[str, Any]], int]:
        """Return a lightweight, tenant-scoped People Database page.

        This is intentionally separate from ``list_candidates``: Scout and
        full exports still need a hydrated complete tenant, while ordinary
        browsing needs only one compact page.  No source/evidence/profile
        hydration is performed here.
        """
        page = max(1, int(page))
        page_size = max(1, min(int(page_size), 100))
        allowed_sorts = {"canonical_name", "created_at", "updated_at"}
        sort_key = sort_key if sort_key in allowed_sorts else "canonical_name"
        offset = (page - 1) * page_size
        hidden = tuple(sorted(HIDDEN_INCLUDE_STATUSES))
        sources = [str(value) for value in (source_types or []) if str(value)]
        review = str(review_state or "").strip().lower()

        if self.kind == "supabase":
            # RLS applies to both count and row query. The explicit tenant
            # predicate is defense in depth and matches every existing path.
            request = (
                self._sb(admin=False).table("candidates")
                .select(",".join(PEOPLE_DATABASE_LIST_FIELDS), count="exact")
                .eq("tenant_id", self.tenant_id)
                .not_.in_("include_status", hidden)
            )
            if sources:
                request = request.in_("source_type", sources)
            if review:
                request = request.eq("review_state", review)
            response = request.order(sort_key, desc=not ascending).range(offset, offset + page_size - 1).execute()
            # Do not call ``_candidate_defaults`` here: it materializes the
            # complete schema, including the heavyweight fields this query is
            # deliberately avoiding.
            rows = [dict(row) for row in (getattr(response, "data", None) or [])]
            return rows, int(getattr(response, "count", None) or 0)

        _ensure_sqlite_roster_schema()
        clauses = ["tenant_id=?", "lower(coalesce(include_status, 'active')) NOT IN ({})".format(",".join("?" for _ in hidden))]
        params: list[Any] = [self.tenant_id, *hidden]
        if sources:
            clauses.append("source_type IN ({})".format(",".join("?" for _ in sources)))
            params.extend(sources)
        if review:
            clauses.append("lower(coalesce(nullif(review_state, ''), 'pending'))=?")
            params.append(review)
        where = " AND ".join(clauses)
        columns = ", ".join(PEOPLE_DATABASE_LIST_FIELDS)
        with db.get_conn() as conn:
            total = int(conn.execute(f"SELECT COUNT(*) FROM candidates WHERE {where}", params).fetchone()[0])
            rows = conn.execute(
                f"SELECT {columns} FROM candidates WHERE {where} ORDER BY {sort_key} {'ASC' if ascending else 'DESC'}, id ASC LIMIT ? OFFSET ?",
                [*params, page_size, offset],
            ).fetchall()
        return [dict(row) for row in rows], total

    def list_candidates_for_scout(self) -> list[dict[str, Any]]:
        """Load tenant-scoped structured candidate rows without raw evidence."""
        if self.kind == "supabase":
            rows: list[dict[str, Any]] = []
            offset = 0
            while True:
                request = (
                    self._sb(admin=False)
                .table("candidates")
                .select("*")
                .eq("tenant_id", self.tenant_id)
                .order("canonical_name")
                )
                supports_range = hasattr(request, "range")
                if supports_range:
                    request = request.range(offset, offset + SUPABASE_PAGE_SIZE - 1)
                page = _data(request)
                rows.extend(page)
                if not supports_range or len(page) < SUPABASE_PAGE_SIZE:
                    break
                offset += SUPABASE_PAGE_SIZE
            candidates = [_candidate_defaults(r) for r in rows]
            return [cand for cand in candidates if _candidate_is_included(cand)]
        _ensure_sqlite_roster_schema()
        with db.get_conn() as conn:
            rows = conn.execute(
                "SELECT * FROM candidates WHERE tenant_id=? ORDER BY canonical_name",
                (self.tenant_id,),
            ).fetchall()
        candidates = [_candidate_defaults(dict(r)) for r in rows]
        return [cand for cand in candidates if _candidate_is_included(cand)]

    def hydrate_candidates_for_scout(self, candidates: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Attach detailed evidence only to a bounded Scout ranking pool."""
        candidates = [candidate for candidate in candidates if candidate.get("id") is not None]
        if not candidates:
            return candidates
        self._attach_candidate_evidence(candidates)
        self._materialize_approved_profile_facts(candidates)
        return candidates

    def scout_profile_fact_candidate_ids(self, terms: list[str], *, limit: int = 50) -> list[str]:
        """Find candidates by approved fact values without returning fact text."""
        clean_terms = [
            re.sub(r"[%_]", "", str(term or "").strip())
            for term in terms[:3]
            if len(str(term or "").strip()) >= 2
        ]
        if not clean_terms:
            return []
        found: list[str] = []
        cap = max(1, min(int(limit), 100))
        if self.kind == "supabase":
            for term in clean_terms:
                request = (
                    self._sb(admin=False)
                    .table("extracted_facts")
                    .select("candidate_id")
                    .eq("company_id", self.tenant_id)
                    .eq("review_status", "approved")
                    .ilike("extracted_value", f"%{term}%")
                    .limit(cap)
                )
                for row in _data(request):
                    candidate_id = str(row.get("candidate_id") or "")
                    if candidate_id and candidate_id not in found:
                        found.append(candidate_id)
                        if len(found) >= cap:
                            return found
            return found
        _ensure_sqlite_roster_schema()
        with db.get_conn() as conn:
            for term in clean_terms:
                rows = conn.execute(
                    """
                    SELECT DISTINCT candidate_id
                    FROM extracted_facts
                    WHERE tenant_id=? AND review_status='approved' AND extracted_value LIKE ?
                    LIMIT ?
                    """,
                    (self.tenant_id, f"%{term}%", cap),
                ).fetchall()
                for row in rows:
                    candidate_id = str(row["candidate_id"])
                    if candidate_id not in found:
                        found.append(candidate_id)
                        if len(found) >= cap:
                            return found
        return found

    def _materialize_approved_profile_facts(self, candidates: list[dict[str, Any]]) -> None:
        """Apply approved facts at read time without lowering tenant or review boundaries."""
        if not candidates:
            return
        try:
            grouped = self.list_profile_sources_for_candidates(
                [candidate.get("id") for candidate in candidates],
                approved_only=True,
            )
        except Exception as exc:
            # Candidate retrieval must remain available during rolling deploys
            # and for lightweight repository test doubles that predate the
            # reviewed-profile tables.
            LOGGER.warning(
                "Approved profile fact materialization unavailable [exception_type=%s]",
                type(exc).__name__,
            )
            return
        for candidate in candidates:
            scalar_values: dict[str, tuple[bool, str]] = {}
            list_values: dict[str, list[Any]] = {}
            for source in grouped.get(str(candidate.get("id")), []):
                for fact in source.get("facts") or []:
                    fact_name = str(fact.get("field_name") or "")
                    raw_value = fact.get("extracted_value")
                    if fact_name in APPROVED_SCALAR_FACT_FIELDS:
                        field = APPROVED_SCALAR_FACT_FIELDS[fact_name]
                        preferred = bool(fact.get("preferred"))
                        current = scalar_values.get(field)
                        if current is None or (preferred and not current[0]):
                            scalar_values[field] = (preferred, str(raw_value or ""))
                    elif fact_name in APPROVED_LIST_FACT_FIELDS:
                        field = APPROVED_LIST_FACT_FIELDS[fact_name]
                        value = _json_load(raw_value, raw_value)
                        values = list_values.setdefault(field, [])
                        marker = json.dumps(value, sort_keys=True, ensure_ascii=False, default=str)
                        if all(json.dumps(item, sort_keys=True, ensure_ascii=False, default=str) != marker for item in values):
                            values.append(value)
            for field, (_preferred, value) in scalar_values.items():
                # Facts enrich an incomplete profile; they must not silently
                # replace a persisted business value during a normal read or
                # export.  Explicit preferred-fact review already updates the
                # underlying scalar field through the reviewed write path.
                if value and not str(candidate.get(field) or "").strip():
                    candidate[field] = value
            for field, values in list_values.items():
                existing = _json_load(candidate.get(field), candidate.get(field))
                # As above, approved list facts are a fallback for an absent
                # structured value, not an implicit full-record overwrite.
                if values and not existing:
                    candidate[field] = json.dumps(values, ensure_ascii=False)

    def _attach_candidate_evidence(self, candidates: list[dict[str, Any]]) -> None:
        ids = [cand.get("id") for cand in candidates if cand.get("id") is not None]
        if not ids:
            return
        if self.kind == "supabase":
            rows = []
            for start in range(0, len(ids), 200):
                rows.extend(_data(
                    self._sb(admin=False)
                    .table("candidate_evidence")
                    .select("candidate_id,source_type,content")
                    .eq("tenant_id", self.tenant_id)
                    .in_("candidate_id", ids[start : start + 200])
                ))
        else:
            _ensure_sqlite_roster_schema()
            placeholders = ", ".join("?" for _ in ids)
            with db.get_conn() as conn:
                rows = [
                    dict(r)
                    for r in conn.execute(
                        """
                        SELECT candidate_id, source_type, content
                        FROM candidate_evidence
                        WHERE tenant_id=?
                          AND candidate_id IN ({placeholders})
                        """.format(placeholders=placeholders),
                        [self.tenant_id] + ids,
                    ).fetchall()
                ]
        by_id: dict[Any, list[dict[str, Any]]] = {}
        for row in rows:
            by_id.setdefault(row.get("candidate_id"), []).append(row)
        for cand in candidates:
            cand["candidate_evidence"] = by_id.get(cand.get("id"), [])

    def search_candidates(self, query: str, *, candidates: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
        """Match all comma-separated substrings across the seven sections.

        Field list comes from ``components.candidate_sections`` so Source
        (source_documents_json, source_type, ...) and Information (email,
        phone, linkedin_url, ...) are searchable, not only Title/Experience/
        Education/Skills. This is local search: Information legitimately
        includes contact PII here so an authorized user can find a candidate
        by it -- see ``ai_service.contact_lookup_answer`` for why that same
        PII must never be forwarded into a provider prompt.
        """
        candidates = self.list_candidates() if candidates is None else candidates
        return filter_candidate_search(query, candidates)

    def tenant_diagnostics(self) -> dict[str, Any]:
        if self.kind == "supabase":
            candidates_count = _count(
                self._sb(admin=False)
                .table("candidates")
                .select("id", count="exact")
                .eq("tenant_id", self.tenant_id)
            )
            evidence_count = _count(
                self._sb(admin=False)
                .table("candidate_evidence")
                .select("id", count="exact")
                .eq("tenant_id", self.tenant_id)
            )
            names = _data(
                self._sb(admin=False)
                .table("candidates")
                .select("canonical_name")
                .eq("tenant_id", self.tenant_id)
                .order("canonical_name")
                .limit(10)
            )
            return {
                "backend": self.label,
                "tenant": self.tenant_label,
                "tenant_id": self.short_tenant_id,
                "candidates_count": candidates_count,
                "candidate_evidence_count": evidence_count,
                "first_candidate_names": [row.get("canonical_name", "") for row in names],
            }
        _ensure_sqlite_roster_schema()
        with db.get_conn() as conn:
            candidates_count = conn.execute(
                "SELECT COUNT(*) n FROM candidates WHERE tenant_id=?",
                (self.tenant_id,),
            ).fetchone()["n"]
            evidence_count = conn.execute(
                "SELECT COUNT(*) n FROM candidate_evidence WHERE tenant_id=?",
                (self.tenant_id,),
            ).fetchone()["n"]
            names = conn.execute(
                "SELECT canonical_name FROM candidates WHERE tenant_id=? ORDER BY canonical_name LIMIT 10",
                (self.tenant_id,),
            ).fetchall()
        return {
            "backend": self.label,
            "tenant": self.tenant_label,
            "tenant_id": self.short_tenant_id,
            "candidates_count": candidates_count,
            "candidate_evidence_count": evidence_count,
            "first_candidate_names": [row["canonical_name"] for row in names],
        }

    def upsert_roster(self, rows: list[dict[str, Any]], uploaded_name: str) -> int:
        self._assert_mutable()
        if not rows:
            return 0
        # Company Members can be write-only under the least-privilege policy;
        # never add a SELECT prerequisite to their import path. Company Owners
        # may read the tenant roster and receive the richer evidence-aware
        # identity/merge protection below.
        existing_candidates = self.list_candidates() if self.can_manage else []
        existing_by_norm = {
            str(candidate.get("normalized_name") or roster_service.normalize_name(candidate.get("canonical_name", ""))): candidate
            for candidate in existing_candidates
        }
        claimed_by_identity: dict[str, dict[str, dict[str, Any]]] = {}
        for norm, candidate in existing_by_norm.items():
            marker = _candidate_identity_marker(candidate)
            if marker:
                claimed_by_identity.setdefault(marker, {})[norm] = candidate
        existing_by_evidence = {
            evidence: candidate
            for candidate in existing_candidates
            if (evidence := _candidate_evidence_marker(candidate))
        }
        claimed_norm_markers = {
            norm: (_candidate_identity_marker(candidate) or f"evidence:{_candidate_evidence_marker(candidate)}")
            for norm, candidate in existing_by_norm.items()
        }
        identity_to_norm = {
            f"evidence:{marker}": str(candidate.get("normalized_name") or roster_service.normalize_name(candidate.get("canonical_name", "")))
            for marker, candidate in existing_by_evidence.items()
        }
        protected_source_text_by_norm: dict[str, str] = {}
        prepared_rows: list[dict[str, Any]] = []
        for row in rows:
            protected_source_text = roster_service.clean_value(row.get(PROTECTED_SOURCE_TEXT_FIELD))
            prepared = _prepare_candidate_payload(self._scrub_protected_candidate_fields(row))
            normalized_name = prepared.get("normalized_name") or roster_service.normalize_name(
                prepared.get("canonical_name", "")
            )
            strong_marker = _candidate_identity_marker(prepared)
            evidence_marker = _candidate_evidence_marker(prepared)
            marker = strong_marker or f"evidence:{evidence_marker}"
            matched = existing_by_evidence.get(evidence_marker)
            if strong_marker and matched is None:
                compatible = [
                    candidate
                    for candidate in claimed_by_identity.get(strong_marker, {}).values()
                    if not _candidate_identity_conflicts(candidate, prepared)
                ]
                # Never attach a sparse record to the first of multiple people
                # sharing a contact. Exact evidence above can still resolve it.
                matched = compatible[0] if len(compatible) == 1 else None
                if matched is None:
                    marker = f"{strong_marker}|evidence:{evidence_marker}"
            if matched is not None:
                normalized_name = str(
                    matched.get("normalized_name")
                    or roster_service.normalize_name(matched.get("canonical_name", ""))
                )
            elif marker in identity_to_norm:
                normalized_name = identity_to_norm[marker]
            elif normalized_name in claimed_norm_markers and marker != claimed_norm_markers[normalized_name]:
                normalized_name = _disambiguated_normalized_name(normalized_name, marker)
                if self.can_manage:
                    roster_service._append_import_review(
                        prepared, "Same name with different identity evidence. Kept separate for review."
                    )
            prepared["normalized_name"] = normalized_name
            existing = existing_by_norm.get(normalized_name)
            if self.can_manage and strong_marker and existing is None and any(
                norm != normalized_name and roster_service.same_person_with_different_job(candidate, prepared)
                for norm, candidate in claimed_by_identity.get(strong_marker, {}).items()
            ):
                roster_service._append_import_review(prepared, roster_service.SAME_PERSON_QUESTION)
            if existing is not None:
                prepared = _merge_candidate_values(existing, prepared)
            if protected_source_text and normalized_name:
                protected_source_text_by_norm[normalized_name] = protected_source_text
            prepared_rows.append(prepared)
            claimed_norm_markers.setdefault(normalized_name, marker)
            identity_to_norm.setdefault(marker, normalized_name)
            if strong_marker:
                claims = claimed_by_identity.setdefault(strong_marker, {})
                previous = claims.get(normalized_name)
                claims[normalized_name] = _merge_candidate_values(previous, prepared) if previous else prepared
        # Suppress exact/strong duplicate inputs before either persistence
        # backend sees them. Distinct same-name evidence has already received a
        # stable disambiguated key above and therefore remains separate.
        rows_by_norm: dict[str, dict[str, Any]] = {}
        for prepared in prepared_rows:
            norm = str(prepared.get("normalized_name") or "")
            if norm in rows_by_norm:
                rows_by_norm[norm] = _merge_candidate_values(rows_by_norm[norm], prepared)
            else:
                rows_by_norm[norm] = prepared
        rows = list(rows_by_norm.values())
        batch_id = str(uuid.uuid4())
        writable_fields = self._writable_candidate_fields()
        if self.kind == "supabase":
            payload_by_norm: dict[str, dict[str, Any]] = {}
            for row in rows:
                item = {field: _supabase_candidate_value(field, row.get(field, "")) for field in writable_fields}
                item["normalized_name"] = item.get("normalized_name") or roster_service.normalize_name(item.get("canonical_name", ""))
                item["tenant_id"] = self.tenant_id
                payload_by_norm[item["normalized_name"]] = item
            payload = list(payload_by_norm.values())
            saved: list[dict[str, Any]] = []
            for start in range(0, len(payload), 200):
                saved.extend(_write_data(
                    self._sb(admin=False)
                    .table("candidates")
                    .upsert(payload[start : start + 200], on_conflict="tenant_id,normalized_name"),
                    operation="candidate_insert",
                ))
            by_norm = {r.get("normalized_name"): r for r in saved}
            expected_norms = {p.get("normalized_name") for p in payload}
            if not expected_norms.issubset(by_norm):
                fetched = []
                normalized_names = [p["normalized_name"] for p in payload]
                for start in range(0, len(normalized_names), 200):
                    fetched.extend(_data(
                        self._sb(admin=False)
                        .table("candidates")
                        .select("id,normalized_name")
                        .eq("tenant_id", self.tenant_id)
                        .in_("normalized_name", normalized_names[start : start + 200])
                    ))
                by_norm.update({r.get("normalized_name"): r for r in fetched})
            missing = expected_norms.difference(by_norm)
            if missing:
                raise RuntimeError("Candidate upsert did not return all imported records.")
            provenance_complete = 0
            try:
                evidence = []
                for row in payload:
                    candidate = by_norm.get(row["normalized_name"])
                    if not candidate:
                        continue
                    for source_type, field in (("resume", "resume_info"), ("linkedin", "linkedin_info")):
                        evidence.append({
                            "tenant_id": self.tenant_id, "candidate_id": candidate["id"],
                            "source_type": source_type, "content": row.get(field) or roster_service.NO_INFO,
                        })
                if evidence:
                    self._replace_mechanical_evidence(evidence)
                for row in payload:
                    candidate = by_norm.get(row["normalized_name"])
                    if candidate:
                        self._persist_profile_payload(
                            candidate["id"],
                            row,
                            source_name=uploaded_name,
                            raw_source_text=protected_source_text_by_norm.get(row["normalized_name"], ""),
                        )
                        provenance_complete += 1
                _write_data(
                    self._sb(admin=False).table("import_batches").insert(
                        {"id": batch_id, "tenant_id": self.tenant_id, "source_name": uploaded_name, "row_count": len(payload)},
                        returning=ReturnMethod.minimal,
                    ), operation="import_batch_insert",
                )
                self._audit("import_candidates", target_type="workspace", metadata={"row_count": len(payload)})
            except Exception as exc:
                confirmed = len(by_norm)
                raise PartialImportError({
                    "attempted_candidate_rows": len(payload),
                    "candidate_records_confirmed": confirmed,
                    "candidate_records_not_confirmed": max(0, len(payload) - confirmed),
                    "provenance_complete_rows": provenance_complete,
                    "provenance_incomplete_rows": max(0, confirmed - provenance_complete),
                    "failed_operation_category": getattr(exc, _WRITE_OPERATION_ATTR, "post_candidate_write"),
                    "diagnostic_id": getattr(exc, _WRITE_DIAGNOSTIC_ID_ATTR, "") or uuid.uuid4().hex[:10],
                    "partial": True,
                }, exc) from None
            return len(payload)
        count = _sqlite_upsert_roster(self.tenant_id, rows, uploaded_name, batch_id)
        candidates_by_norm = {candidate.get("normalized_name"): candidate for candidate in self.list_candidates()}
        for row in rows:
            candidate = candidates_by_norm.get(row.get("normalized_name"))
            if candidate:
                self._persist_profile_payload(
                    candidate["id"],
                    row,
                    source_name=uploaded_name,
                    raw_source_text=protected_source_text_by_norm.get(row.get("normalized_name", ""), ""),
                )
        self._audit("import_candidates", target_type="workspace", metadata={"row_count": count})
        return count

    def _replace_mechanical_evidence(self, evidence: list[dict[str, Any]]) -> None:
        """Replace the regenerated resume/LinkedIn evidence for imported people.

        Re-importing a person rebuilds exactly those two mechanical rows. The
        client holds no DELETE grant on candidate_evidence; the replacement runs
        inside ``smi_replace_candidate_mechanical_evidence``, a SECURITY DEFINER
        RPC that re-derives authorization from auth.uid(), refuses a candidate
        outside the caller's company, touches only source_type in
        ('resume','linkedin'), and never removes reviewed provenance.
        """
        # The candidate id keeps its original type; the RPC casts it server-side.
        grouped: dict[Any, dict[str, str]] = {}
        for item in evidence:
            candidate_id = item["candidate_id"]
            grouped.setdefault(candidate_id, {})[str(item["source_type"])] = str(item.get("content") or "")
        payload = [
            {
                "candidate_id": candidate_id,
                "resume_content": contents.get("resume", roster_service.NO_INFO),
                "linkedin_content": contents.get("linkedin", roster_service.NO_INFO),
            }
            for candidate_id, contents in grouped.items()
        ]
        for start in range(0, len(payload), 200):
            _data(
                self._sb(admin=False).rpc(
                    "smi_replace_candidate_mechanical_evidence",
                    {"company_uuid": self.tenant_id, "replacements": payload[start : start + 200]},
                )
            )

    def update_candidates(self, edited: pd.DataFrame) -> int:
        self._assert_mutable()
        rows = edited.to_dict("records")
        changed = 0
        for row in rows:
            candidate_id = row.get("id")
            if not candidate_id:
                continue
            existing = self.get_candidate(candidate_id)
            payload = _prepare_candidate_payload(
                {field: row.get(field) for field in self._writable_candidate_fields() if field in row}
            )
            payload = self._scrub_protected_candidate_fields(payload)
            if not payload:
                continue
            if "canonical_name" in payload:
                if roster_service.is_blocked_name(payload["canonical_name"]):
                    raise ValueError("Candidate name needs review before it can be saved.")
                payload["normalized_name"] = roster_service.normalize_name(payload["canonical_name"])
            if self.kind == "supabase":
                row_changed = len(_data(
                    self._sb(admin=False)
                    .table("candidates")
                    .update(payload)
                    .eq("tenant_id", self.tenant_id)
                    .eq("id", candidate_id)
                ))
            else:
                row_changed = int(_sqlite_update_candidate(self.tenant_id, candidate_id, payload))
            changed += row_changed
            if row_changed and existing:
                provenance_delta = {
                    field: value
                    for field, value in payload.items()
                    if field in PROFILE_SCALAR_FACT_FIELDS | PROFILE_LIST_FACT_FIELDS
                    and value not in (None, "", [], {})
                    and str(existing.get(field, "")) != str(value)
                }
                if provenance_delta:
                    provenance_delta["source_type"] = "manual_entry"
                    self._persist_profile_payload(
                        candidate_id,
                        provenance_delta,
                        source_name="Manual edit",
                        # A Member's manual edit is recorded as evidence awaiting
                        # review; only a Company Owner's edit self-approves.
                        review_status_override="approved" if self.can_manage else "pending",
                    )
        if changed:
            self._audit("update_candidates", target_type="candidate", metadata={"row_count": changed})
        return changed

    def create_candidate(self, row: dict[str, Any]) -> Any:
        self._assert_mutable()
        payload = _prepare_candidate_payload({field: row.get(field) for field in self._writable_candidate_fields()})
        payload = self._scrub_protected_candidate_fields(payload)
        payload["canonical_name"] = payload.get("canonical_name") or roster_service.clean_value(row.get("Name"))
        payload["normalized_name"] = payload.get("normalized_name") or roster_service.normalize_name(payload["canonical_name"])
        payload["include_status"] = payload.get("include_status") or "active"
        payload["source_type"] = payload.get("source_type") or "narrative_profile"
        payload["resume_info"] = payload.get("resume_info") or roster_service.NO_INFO
        payload["linkedin_info"] = payload.get("linkedin_info") or roster_service.NO_INFO
        if not payload["canonical_name"]:
            raise ValueError("Candidate name is required.")
        if roster_service.is_blocked_name(payload["canonical_name"]):
            raise ValueError("Candidate name needs review before import.")
        payload["tenant_id"] = self.tenant_id
        provenance_payload = {
            **payload,
            "source_type": row.get("source_type") or payload.get("source_type"),
        }
        if self.kind == "supabase":
            saved = _write_data(
                self._sb(admin=False).table("candidates").insert(payload),
                operation="candidate_insert",
            )
            if not saved or saved[0].get("id") is None:
                raise RuntimeError("Candidate creation did not return a created record.")
            candidate_id = saved[0].get("id")
            self._persist_profile_payload(candidate_id, provenance_payload, source_name=str(row.get("source_filename") or ""))
            self._audit("create_candidate", target_type="candidate", target_id=candidate_id)
            return candidate_id
        _ensure_sqlite_roster_schema()
        with db.get_conn() as conn:
            payload["approved"] = 1
            payload["created_at"] = _now()
            payload["updated_at"] = _now()
            fields = list(payload)
            cur = conn.execute(
                f"INSERT INTO candidates ({', '.join(fields)}) VALUES ({', '.join('?' for _ in fields)})",
                [payload[field] for field in fields],
            )
            conn.executemany(
                "INSERT INTO candidate_evidence (tenant_id, candidate_id, source_type, content, created_at) VALUES (?, ?, ?, ?, ?)",
                [
                    (self.tenant_id, cur.lastrowid, "resume", payload.get("resume_info") or roster_service.NO_INFO, _now()),
                    (self.tenant_id, cur.lastrowid, "linkedin", payload.get("linkedin_info") or roster_service.NO_INFO, _now()),
                ],
            )
            conn.commit()
            candidate_id = cur.lastrowid
            self._persist_profile_payload(candidate_id, provenance_payload, source_name=str(row.get("source_filename") or ""))
            self._audit("create_candidate", target_type="candidate", target_id=candidate_id)
            return candidate_id

    def update_candidate(self, row: dict[str, Any]) -> int:
        if not row.get("id"):
            raise ValueError("Candidate id is required.")
        return self.update_candidates(pd.DataFrame([row]))

    def patch_candidate_fields(
        self,
        candidate_id: Any,
        patch: dict[str, Any],
        *,
        allowed_fields: set[str],
        derive_normalized_name: bool = True,
        record_manual_provenance: bool = False,
    ) -> int:
        """Apply an allowlisted, tenant-scoped candidate patch without a full-row write.

        ``record_manual_provenance`` is opt-in for normal Candidate Details
        edits.  When enabled, it creates facts solely for the fields in this
        exact patch; it never derives provenance from a hydrated full record.
        """
        self._assert_mutable()
        if not candidate_id or not patch or set(patch) - allowed_fields:
            raise ValueError("Candidate patch contains a disallowed or missing field.")
        # A field patch must never be influenced by read-time profile-fact
        # hydration.  It operates on the persisted candidate row only.
        existing = self.get_candidate(candidate_id, hydrate=False)
        if not existing:
            return 0
        payload = {key: patch[key] for key in patch}
        if "canonical_name" in payload:
            name = roster_service.clean_value(payload["canonical_name"])
            if roster_service.is_blocked_name(name):
                raise ValueError("Candidate name needs review before it can be saved.")
            payload["canonical_name"] = name
            if derive_normalized_name and "normalized_name" not in payload:
                payload["normalized_name"] = roster_service.normalize_name(name)
        if "source_type" in payload:
            payload["source_type"] = _normalize_source_type(payload["source_type"])
        if self.kind == "supabase":
            changed = len(_data(self._sb(admin=False).table("candidates").update(payload).eq("tenant_id", self.tenant_id).eq("id", candidate_id)))
        else:
            changed = int(_sqlite_update_candidate(self.tenant_id, candidate_id, payload))
        if changed != 1:
            return 0
        if record_manual_provenance:
            provenance_delta = {
                field: value
                for field, value in payload.items()
                if field in PROFILE_SCALAR_FACT_FIELDS | PROFILE_LIST_FACT_FIELDS
                and value not in (None, "", [], {})
                and str(existing.get(field, "")) != str(value)
            }
            if provenance_delta:
                provenance_delta["source_type"] = "manual_entry"
                self._persist_profile_payload(
                    candidate_id,
                    provenance_delta,
                    source_name="Manual edit",
                    review_status_override="approved" if self.can_manage else "pending",
                )
        self._audit("patch_candidate_fields", target_type="candidate", target_id=candidate_id, metadata={"fields": sorted(payload)})
        return changed

    def get_candidate(self, candidate_id: Any, *, hydrate: bool = True) -> dict[str, Any] | None:
        """Fetch and hydrate exactly one candidate in the active tenant."""
        if candidate_id is None:
            return None
        if self.kind == "supabase":
            rows = _data(
                self._sb(admin=False).table("candidates").select("*")
                .eq("tenant_id", self.tenant_id).eq("id", candidate_id).limit(1)
            )
            if not rows:
                return None
            candidate = _candidate_defaults(rows[0])
        else:
            _ensure_sqlite_roster_schema()
            with db.get_conn() as conn:
                row = conn.execute(
                    "SELECT * FROM candidates WHERE tenant_id=? AND id=? LIMIT 1",
                    (self.tenant_id, candidate_id),
                ).fetchone()
            if row is None:
                return None
            candidate = _candidate_defaults(dict(row))
        if hydrate:
            self.hydrate_candidates_for_scout([candidate])
        return candidate

    def merge_candidates(self, keep_id: Any, merge_id: Any) -> dict[str, Any]:
        self._assert_manageable("Merging candidates")
        if str(keep_id) == str(merge_id):
            raise ValueError("Choose two different candidates to merge.")
        keep = self.get_candidate(keep_id)
        incoming = self.get_candidate(merge_id)
        if not keep or not incoming:
            raise ValueError("Both candidates must exist in the active workspace.")
        merged = _merge_candidate_values(keep, incoming)
        # The owner chose which record to keep, so its job is not a conflict.
        # Other differences, such as a second email, still ask for review.
        reasons = [part for row in (keep, incoming)
                   if (part := roster_service.without_kept_separate_reasons(row.get("review_reason")))]
        differing = [field for field in ("canonical_name", "email", "phone", "linkedin_url", "location")
                     if keep.get(field) and incoming.get(field)
                     and roster_service.normalize_name(keep[field]) != roster_service.normalize_name(incoming[field])]
        if differing:
            reasons.append("Merged records had different values: "
                           + ", ".join(f"{field} ({incoming[field]})" for field in differing))
        merged["review_reason"] = "; ".join(dict.fromkeys(reasons))
        merged["review_flag"] = "Needs attention" if reasons else ""
        roster_service.add_other_job_note(merged, incoming)
        # The kept record holds on to its own key. Recomputing it from the name
        # can collide with another person who has the same name.
        patch = {field: merged[field] for field in CANDIDATE_FIELDS if field in merged and field != "normalized_name"}
        if self.patch_candidate_fields(
            keep_id, patch, allowed_fields=set(CANDIDATE_FIELDS), derive_normalized_name=False
        ) != 1:
            raise RuntimeError("The combined record could not be saved. Nothing was deleted.")
        for evidence in incoming.get("candidate_evidence") or []:
            content = roster_service.clean_value(evidence.get("content"))
            if not content:
                continue
            self.add_candidate_evidence(keep["id"], evidence.get("source_type") or "merged", content)
        if self.kind == "sqlite":
            # Keep the other record's stored documents instead of orphaning them.
            with db.get_conn() as conn:
                conn.execute("UPDATE profile_sources SET candidate_id=? WHERE tenant_id=? AND candidate_id=?",
                             (keep["id"], self.tenant_id, incoming["id"]))
                conn.execute("UPDATE extracted_facts SET candidate_id=? WHERE tenant_id=? AND candidate_id=? "
                             "AND field_name NOT IN ('current_title', 'current_company', 'canonical_name')",
                             (keep["id"], self.tenant_id, incoming["id"]))
                conn.commit()
        self.delete_candidate(merge_id)
        self._audit("merge_candidates", target_type="candidate", target_id=keep_id, metadata={"merged_candidate_id": str(merge_id)})
        return self.get_candidate(keep_id) or merged

    def same_person_questions(self) -> list[tuple[dict[str, Any], list[dict[str, Any]]]]:
        """People awaiting an answer, each with the records they may match."""
        candidates = self.list_candidates()
        questions = []
        for row in candidates:
            if roster_service.SAME_PERSON_QUESTION not in str(row.get("review_reason") or ""):
                continue
            others = [other for other in candidates if other.get("id") != row.get("id")
                      and roster_service.same_person_with_different_job(other, row)]
            if others:
                questions.append((row, others))
        return questions

    def keep_separate(self, candidate_ids: list[Any]) -> None:
        """Record that these are to stay separate records, and stop asking."""
        self._assert_manageable("Keeping candidates separate")
        for candidate_id in candidate_ids:
            row = self.get_candidate(candidate_id, hydrate=False)
            if row is None:
                raise ValueError("Candidate does not exist in the active workspace.")
            before = str(row.get("review_reason") or "")
            reason = roster_service.without_kept_separate_reasons(before)
            if reason == before:
                continue
            self.patch_candidate_fields(
                candidate_id,
                {"review_reason": reason, "review_flag": row.get("review_flag") if reason else ""},
                allowed_fields={"review_reason", "review_flag"},
            )
        self._audit("keep_candidates_separate", target_type="candidate", metadata={"candidate_ids": [str(i) for i in candidate_ids]})

    def add_candidate_evidence(self, candidate_id: Any, source_type: str, content: str) -> None:
        self._assert_mutable()
        if self.get_candidate(candidate_id) is None:
            raise ValueError("Candidate does not exist in the active workspace.")
        if self.kind == "supabase":
            _data(
                self._sb(admin=False)
                .table("candidate_evidence")
                .insert(
                    {
                        "tenant_id": self.tenant_id,
                        "candidate_id": candidate_id,
                        "source_type": source_type,
                        "content": content,
                    }
                )
            )
            self._audit("add_candidate_evidence", target_type="candidate", target_id=candidate_id, metadata={"source_type": source_type})
            return
        _ensure_sqlite_roster_schema()
        with db.get_conn() as conn:
            conn.execute(
                "INSERT INTO candidate_evidence (tenant_id, candidate_id, source_type, content, created_at) VALUES (?, ?, ?, ?, ?)",
                (self.tenant_id, candidate_id, source_type, content, _now()),
            )
            conn.commit()
        self._audit("add_candidate_evidence", target_type="candidate", target_id=candidate_id, metadata={"source_type": source_type})

    def _persist_profile_payload(
        self,
        candidate_id: Any,
        payload: dict[str, Any],
        *,
        source_name: str = "",
        review_status_override: str = "",
        raw_source_text: str = "",
    ) -> str | None:
        source, facts, raw_text = _profile_payload_records(
            payload,
            source_name=source_name,
            review_status_override=review_status_override,
            raw_source_text=raw_source_text,
        )
        if not facts:
            return None
        source_id = str(uuid.uuid4())
        source_row = {
            "id": source_id,
            "company_id": self.tenant_id,
            "candidate_id": candidate_id,
            **source,
            "uploaded_by": self.actor_user_id or None,
            "extracted_at": _now(),
        }
        fact_rows = [
            {
                "id": str(uuid.uuid4()),
                "company_id": self.tenant_id,
                "candidate_id": candidate_id,
                "source_id": source_id,
                **fact,
            }
            for fact in facts
        ]
        if self.kind == "supabase":
            _write_data(
                self._sb(admin=False)
                .table("profile_sources")
                .insert(source_row, returning=ReturnMethod.minimal),
                operation="profile_source_insert",
            )
            if raw_text:
                _write_data(
                    self._sb(admin=False)
                    .table("profile_source_contents")
                    .insert({
                        "source_id": source_id,
                        "company_id": self.tenant_id,
                        "raw_text": raw_text,
                    }, returning=ReturnMethod.minimal),
                    operation="profile_source_content_insert",
                )
            for start in range(0, len(fact_rows), 200):
                _write_data(
                    self._sb(admin=False)
                    .table("extracted_facts")
                    .insert(fact_rows[start : start + 200], returning=ReturnMethod.minimal),
                    operation="extracted_facts_insert",
                )
        else:
            _ensure_sqlite_roster_schema()
            with db.get_conn() as conn:
                conn.execute(
                    "INSERT INTO profile_sources (id, tenant_id, candidate_id, source_type, original_filename, original_url, mime_type, uploaded_at, extracted_at, extractor_version, verification_status, confidence, status) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        source_id,
                        self.tenant_id,
                        candidate_id,
                        source["source_type"],
                        source["original_filename"],
                        source["original_url"],
                        source["mime_type"],
                        _now(),
                        _now(),
                        source["extractor_version"],
                        source["verification_status"],
                        source["confidence"],
                        source["status"],
                    ),
                )
                if raw_text:
                    conn.execute(
                        "INSERT INTO profile_source_contents (source_id, tenant_id, raw_text, secured_source_ref, created_at, updated_at) VALUES (?, ?, ?, '', ?, ?)",
                        (source_id, self.tenant_id, raw_text, _now(), _now()),
                    )
                conn.executemany(
                    "INSERT INTO extracted_facts (id, tenant_id, candidate_id, source_id, field_name, extracted_value, evidence_excerpt, confidence, review_status, preferred, ai_inferred, reviewed_at, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '', ?)",
                    [
                        (
                            fact["id"],
                            self.tenant_id,
                            candidate_id,
                            source_id,
                            fact["field_name"],
                            fact["extracted_value"],
                            fact["evidence_excerpt"],
                            fact["confidence"],
                            fact["review_status"],
                            int(fact["preferred"]),
                            int(fact["ai_inferred"]),
                            _now(),
                        )
                        for fact in fact_rows
                    ],
                )
                conn.commit()
        self._audit(
            "record_profile_provenance",
            target_type="profile_source",
            target_id=source_id,
            metadata={"candidate_id": str(candidate_id), "source_type": source["source_type"], "fact_count": len(fact_rows)},
        )
        return source_id

    def list_profile_sources(self, candidate_id: Any, *, approved_only: bool = False) -> list[dict[str, Any]]:
        return self.list_profile_sources_for_candidates([candidate_id], approved_only=approved_only).get(str(candidate_id), [])

    def list_profile_sources_for_candidates(
        self,
        candidate_ids: list[Any],
        *,
        approved_only: bool = False,
    ) -> dict[str, list[dict[str, Any]]]:
        requested_ids = list(dict.fromkeys(candidate_id for candidate_id in candidate_ids if candidate_id is not None))
        if not requested_ids:
            return {}
        sources: list[dict[str, Any]] = []
        facts: list[dict[str, Any]] = []
        if self.kind == "supabase":
            valid_candidates: list[dict[str, Any]] = []
            for start in range(0, len(requested_ids), 200):
                valid_candidates.extend(_data(
                    self._sb(admin=False)
                    .table("candidates")
                    .select("id")
                    .eq("tenant_id", self.tenant_id)
                    .in_("id", requested_ids[start : start + 200])
                ))
            valid_ids = [row.get("id") for row in valid_candidates if row.get("id") is not None]
            for start in range(0, len(valid_ids), 200):
                source_request = (
                    self._sb(admin=False)
                    .table("profile_sources")
                    .select("id,company_id,candidate_id,source_type,original_filename,original_url,mime_type,uploaded_at,extracted_at,extractor_version,verification_status,confidence,status")
                    .eq("company_id", self.tenant_id)
                    .in_("candidate_id", valid_ids[start : start + 200])
                    .order("uploaded_at", desc=True)
                )
                if approved_only:
                    source_request = source_request.eq("status", "active")
                sources.extend(_data(source_request))
            source_ids = [row.get("id") for row in sources if row.get("id")]
            for start in range(0, len(source_ids), 200):
                fact_request = (
                    self._sb(admin=False)
                    .table("extracted_facts")
                    .select("id,company_id,candidate_id,source_id,field_name,extracted_value,evidence_excerpt,confidence,review_status,preferred,ai_inferred,reviewed_at,created_at")
                    .eq("company_id", self.tenant_id)
                    .in_("source_id", source_ids[start : start + 200])
                    .order("field_name")
                )
                if approved_only:
                    fact_request = fact_request.eq("review_status", "approved")
                facts.extend(_data(fact_request))
        else:
            _ensure_sqlite_roster_schema()
            with db.get_conn() as conn:
                placeholders = ",".join("?" for _ in requested_ids)
                valid_ids = [row["id"] for row in conn.execute(
                    f"SELECT id FROM candidates WHERE tenant_id=? AND id IN ({placeholders})",
                    (self.tenant_id, *requested_ids),
                ).fetchall()]
                if not valid_ids:
                    return {}
                valid_placeholders = ",".join("?" for _ in valid_ids)
                source_where = f"tenant_id=? AND candidate_id IN ({valid_placeholders})"
                if approved_only:
                    source_where += " AND status='active'"
                sources = [dict(row) for row in conn.execute(
                    f"SELECT id, tenant_id AS company_id, candidate_id, source_type, original_filename, original_url, mime_type, uploaded_at, extracted_at, extractor_version, verification_status, confidence, status FROM profile_sources WHERE {source_where} ORDER BY uploaded_at DESC",
                    (self.tenant_id, *valid_ids),
                ).fetchall()]
                fact_where = f"tenant_id=? AND candidate_id IN ({valid_placeholders})"
                if approved_only:
                    fact_where += " AND review_status='approved'"
                facts = [dict(row) for row in conn.execute(
                    f"SELECT id, tenant_id AS company_id, candidate_id, source_id, field_name, extracted_value, evidence_excerpt, confidence, review_status, preferred, ai_inferred, reviewed_at, created_at FROM extracted_facts WHERE {fact_where} ORDER BY field_name, created_at",
                    (self.tenant_id, *valid_ids),
                ).fetchall()]
        facts_by_source: dict[str, list[dict[str, Any]]] = {}
        for fact in facts:
            fact["preferred"] = bool(fact.get("preferred"))
            fact["ai_inferred"] = bool(fact.get("ai_inferred"))
            facts_by_source.setdefault(str(fact.get("source_id") or ""), []).append(fact)
        for source in sources:
            source["facts"] = facts_by_source.get(str(source.get("id") or ""), [])
        grouped: dict[str, list[dict[str, Any]]] = {str(candidate_id): [] for candidate_id in requested_ids}
        for source in sources:
            if approved_only and not source.get("facts"):
                continue
            grouped.setdefault(str(source.get("candidate_id")), []).append(source)
        return grouped

    def add_profile_fact(
        self,
        candidate_id: Any,
        *,
        source_type: str,
        field_name: str,
        value: str,
        evidence_excerpt: str = "",
        confidence: float | None = None,
        ai_inferred: bool = False,
        original_filename: str = "",
        original_url: str = "",
    ) -> str:
        self._assert_mutable()
        if self.get_candidate(candidate_id) is None:
            raise ValueError("Candidate does not exist in the active workspace.")
        normalized_source = str(source_type or "").strip().lower()
        if normalized_source not in PROFILE_SOURCE_TYPES:
            raise ValueError("Unsupported profile source type.")
        clean_field = str(field_name or "").strip()
        clean_value = str(value or "").strip()
        if not clean_field or not clean_value:
            raise ValueError("Field and source-backed value are required.")
        if confidence is not None and not 0 <= confidence <= 1:
            raise ValueError("Confidence must be between 0 and 1.")
        source_id = str(uuid.uuid4())
        fact_id = str(uuid.uuid4())
        if self.kind == "supabase":
            _write_data(
                self._sb(admin=False)
                .table("profile_sources")
                .insert({
                    "id": source_id,
                    "company_id": self.tenant_id,
                    "candidate_id": candidate_id,
                    "source_type": normalized_source,
                    "original_filename": original_filename,
                    "original_url": original_url,
                    "uploaded_by": self.actor_user_id or None,
                    "verification_status": "pending",
                }, returning=ReturnMethod.minimal),
                operation="profile_fact_source_insert",
            )
            _write_data(
                self._sb(admin=False)
                .table("extracted_facts")
                .insert({
                    "id": fact_id,
                    "company_id": self.tenant_id,
                    "candidate_id": candidate_id,
                    "source_id": source_id,
                    "field_name": clean_field,
                    "extracted_value": clean_value,
                    "evidence_excerpt": str(evidence_excerpt or "").strip(),
                    "confidence": confidence,
                    "review_status": "pending",
                    "ai_inferred": bool(ai_inferred),
                }, returning=ReturnMethod.minimal),
                operation="profile_fact_insert",
            )
        else:
            _ensure_sqlite_roster_schema()
            with db.get_conn() as conn:
                conn.execute(
                    "INSERT INTO profile_sources (id, tenant_id, candidate_id, source_type, original_filename, original_url, verification_status, status, uploaded_at) VALUES (?, ?, ?, ?, ?, ?, 'pending', 'active', ?)",
                    (source_id, self.tenant_id, candidate_id, normalized_source, original_filename, original_url, _now()),
                )
                conn.execute(
                    "INSERT INTO extracted_facts (id, tenant_id, candidate_id, source_id, field_name, extracted_value, evidence_excerpt, confidence, review_status, preferred, ai_inferred, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending', 0, ?, ?)",
                    (fact_id, self.tenant_id, candidate_id, source_id, clean_field, clean_value, evidence_excerpt, confidence, int(ai_inferred), _now()),
                )
                conn.commit()
        self._audit("add_profile_fact", target_type="candidate", target_id=candidate_id, metadata={"source_type": normalized_source, "field_name": clean_field, "ai_inferred": bool(ai_inferred)})
        return fact_id

    def review_profile_fact(self, fact_id: str, review_status: str, *, preferred: bool = False) -> None:
        self._assert_manageable("Reviewing source-backed facts")
        normalized_status = str(review_status or "").strip().lower()
        if normalized_status not in {"approved", "rejected", "hidden"}:
            raise ValueError("Unsupported review status.")
        if preferred and normalized_status != "approved":
            raise ValueError("Only an approved fact can be preferred.")
        if self.kind == "supabase":
            result = _data(self._sb(admin=False).rpc("smi_review_extracted_fact", {
                "fact_uuid": fact_id,
                "new_review_status": normalized_status,
                "make_preferred": bool(preferred),
            }))
            if not result:
                raise ValueError("Profile fact was not found in the active workspace.")
        else:
            _ensure_sqlite_roster_schema()
            with db.get_conn() as conn:
                fact = conn.execute(
                    "SELECT candidate_id, source_id, field_name, extracted_value FROM extracted_facts WHERE id=? AND tenant_id=?",
                    (fact_id, self.tenant_id),
                ).fetchone()
                if fact is None:
                    raise ValueError("Profile fact was not found in the active workspace.")
                if preferred:
                    conn.execute("UPDATE extracted_facts SET preferred=0 WHERE tenant_id=? AND candidate_id=? AND field_name=?", (self.tenant_id, fact["candidate_id"], fact["field_name"]))
                conn.execute(
                    "UPDATE extracted_facts SET review_status=?, preferred=?, reviewed_at=? WHERE id=? AND tenant_id=?",
                    (normalized_status, int(preferred), _now(), fact_id, self.tenant_id),
                )
                if normalized_status == "approved":
                    conn.execute(
                        "UPDATE profile_sources SET verification_status='verified' WHERE id=? AND tenant_id=? AND status='active'",
                        (fact["source_id"], self.tenant_id),
                    )
                preferred_candidate_fields = {
                    "full_name": "canonical_name",
                    "preferred_name": "preferred_name",
                    "email": "email",
                    "phone": "phone",
                    "location": "location",
                    "current_title": "current_title",
                    "current_employer": "current_company",
                    "professional_summary": "professional_summary",
                    "personal_biography": "personal_biography",
                    "linkedin_url": "linkedin_url",
                    "portfolio_url": "portfolio_url",
                    "github_url": "github_url",
                }
                candidate_field = preferred_candidate_fields.get(str(fact["field_name"]))
                if preferred and candidate_field:
                    conn.execute(
                        f"UPDATE candidates SET {candidate_field}=?, updated_at=? WHERE id=? AND tenant_id=?",
                        (fact["extracted_value"], _now(), fact["candidate_id"], self.tenant_id),
                    )
                conn.commit()
        self._audit("review_profile_fact", target_type="profile_fact", target_id=fact_id, metadata={"review_status": normalized_status, "preferred": bool(preferred)})

    def delete_profile_source(self, source_id: str) -> None:
        self._assert_manageable("Deleting a source record")
        if self.kind == "supabase":
            rows = _data(
                self._sb(admin=False)
                .table("profile_sources")
                .update({"status": "deleted", "verification_status": "rejected", "updated_at": _now()})
                .eq("id", source_id)
                .eq("company_id", self.tenant_id)
                .select("id")
            )
            if not rows:
                raise ValueError("Profile source was not found in the active workspace.")
        else:
            _ensure_sqlite_roster_schema()
            with db.get_conn() as conn:
                row = conn.execute("SELECT id FROM profile_sources WHERE id=? AND tenant_id=?", (source_id, self.tenant_id)).fetchone()
                if row is None:
                    raise ValueError("Profile source was not found in the active workspace.")
                conn.execute(
                    "UPDATE profile_sources SET status='deleted', verification_status='rejected' WHERE id=? AND tenant_id=?",
                    (source_id, self.tenant_id),
                )
                conn.commit()
        self._audit("delete_profile_source", target_type="profile_source", target_id=source_id)

    def delete_candidate(self, candidate_id: Any) -> None:
        self._assert_manageable("Deleting a candidate")
        if self.get_candidate(candidate_id) is None:
            raise ValueError("Candidate does not exist in the active workspace.")
        if self.kind == "supabase":
            _data(self._sb(admin=False).table("candidate_evidence").delete().eq("tenant_id", self.tenant_id).eq("candidate_id", candidate_id))
            _data(self._sb(admin=False).table("candidates").delete().eq("tenant_id", self.tenant_id).eq("id", candidate_id))
            self._audit("delete_candidate", target_type="candidate", target_id=candidate_id)
            return
        _ensure_sqlite_roster_schema()
        with db.get_conn() as conn:
            conn.execute("DELETE FROM candidate_evidence WHERE tenant_id=? AND candidate_id=?", (self.tenant_id, candidate_id))
            conn.execute("DELETE FROM candidates WHERE tenant_id=? AND id=?", (self.tenant_id, candidate_id))
            conn.commit()
        self._audit("delete_candidate", target_type="candidate", target_id=candidate_id)

    def flagged_rows(self) -> list[dict[str, Any]]:
        candidates = self.list_candidates()
        counts: dict[str, int] = {}
        for cand in candidates:
            counts[cand["normalized_name"]] = counts.get(cand["normalized_name"], 0) + 1
        flagged = []
        for cand in candidates:
            flags = []
            if counts.get(cand["normalized_name"], 0) > 1:
                flags.append("duplicate normalized names")
            source_type = _normalize_source_type(cand.get("source_type"))
            resume_missing = cand.get("resume_info") == roster_service.NO_INFO
            linkedin_missing = cand.get("linkedin_info") == roster_service.NO_INFO
            if resume_missing and source_type in {"resume", "combined"}:
                flags.append("no resume info")
            if linkedin_missing and source_type in {"linkedin_profile", "combined"}:
                flags.append("no LinkedIn info")
            if not _searchable_text(cand):
                flags.append("no searchable info")
            if cand.get("review_flag"):
                flags.append("review_flag present")
            if cand.get("review_reason"):
                flags.append("review_reason present")
            if cand.get("fake_parser_name_blocked"):
                flags.append("fake parser name blocked")
            if flags:
                row = dict(cand)
                row["select"] = False
                row["flags"] = "; ".join(flags)
                flagged.append(row)
        return flagged

    def mark_reviewed(self, ids: list[Any]) -> int:
        self._assert_manageable("Approving candidates")
        if not ids:
            return 0
        requested = {str(candidate_id) for candidate_id in ids}
        eligible_ids = [
            candidate.get("id")
            for candidate in self.list_candidates()
            if str(candidate.get("id")) in requested
            and (candidate.get("review_flag") or candidate.get("review_reason"))
        ]
        if not eligible_ids:
            return 0
        if self.kind == "supabase":
            _data(
                self._sb(admin=False)
                .table("candidates")
                .update({"review_flag": "", "review_reason": ""})
                .eq("tenant_id", self.tenant_id)
                .in_("id", eligible_ids)
            )
        else:
            with db.get_conn() as conn:
                conn.executemany(
                    "UPDATE candidates SET review_flag='', review_reason='', updated_at=? WHERE tenant_id=? AND id=?",
                    [(_now(), self.tenant_id, candidate_id) for candidate_id in eligible_ids],
                )
                conn.commit()
        count = len(eligible_ids)
        self._audit("clear_review_flags", target_type="candidate", metadata={"row_count": count})
        return count

    def export_payloads(self, *, candidates: list[dict[str, Any]] | None = None) -> dict[str, bytes | str]:
        candidates = self.list_candidates() if candidates is None else candidates
        return {
            "csv": self.export_full_schema_csv(candidates=candidates),
            "json": self.export_full_schema_json(candidates=candidates),
            "markdown": self.export_evidence_markdown(candidates=candidates),
            "excel": self.export_full_schema_xlsx(candidates=candidates),
        }

    def export_full_schema_csv(self, *, candidates: list[dict[str, Any]] | None = None) -> str:
        candidates = self.list_candidates() if candidates is None else candidates
        return formula_safe_frame(roster_service.roster_export_frame(candidates)).to_csv(index=False)

    def export_full_schema_json(self, *, candidates: list[dict[str, Any]] | None = None) -> str:
        candidates = self.list_candidates() if candidates is None else candidates
        return json.dumps(candidates, indent=2, ensure_ascii=False)

    def export_evidence_markdown(self, *, candidates: list[dict[str, Any]] | None = None) -> str:
        candidates = self.list_candidates() if candidates is None else candidates
        md = ["# SME Finder Candidate Knowledge Base", ""]
        for cand in candidates:
            md.extend([
                f"Candidate: {cand['canonical_name']}",
                f"Resume Info: {cand.get('resume_info') or roster_service.NO_INFO}",
                f"LinkedIn Info: {cand.get('linkedin_info') or roster_service.NO_INFO}",
                f"Notes: {cand.get('notes') or ''}",
                "",
            ])
        return "\n".join(md)

    def export_full_schema_xlsx(self, *, candidates: list[dict[str, Any]] | None = None) -> bytes:
        candidates = self.list_candidates() if candidates is None else candidates
        frame = formula_safe_frame(roster_service.roster_export_frame(candidates))
        xlsx = io.BytesIO()
        with pd.ExcelWriter(xlsx, engine="openpyxl") as writer:
            frame.to_excel(writer, index=False, sheet_name="Candidates")
        return xlsx.getvalue()

    def seven_section_export_frame(self, *, candidates: list[dict[str, Any]] | None = None) -> pd.DataFrame:
        """Default clean export: exactly Name/Source/Information/Title/Experience/Education/Skills.

        No tenant ID, internal ID, audit metadata, secret, token, provider
        key, or join code is included -- only the seven user-facing sections.
        """
        candidates = self.list_candidates() if candidates is None else candidates
        return formula_safe_frame(roster_service.seven_column_export_frame(candidates))

    def upsert_roster_with_report(
        self, frame: pd.DataFrame, report: "roster_service.ImportReport | None", uploaded_name: str
    ) -> dict[str, Any]:
        """Write accepted seven-section import rows and return a full reconciliation.

        ``report`` (from ``roster_service.normalize_seven_section_frame``)
        already accounts for blank/blocked/duplicate/failed rows; this adds
        the actual written-row count so the caller can show input, accepted,
        imported, and every skip category in one reconciled summary.
        """
        rows = frame.to_dict("records")
        summary = report.summary() if report is not None else {
            "input_rows": len(rows),
            "accepted_rows": len(rows),
            "blank_name_rows": 0,
            "blocked_name_rows": 0,
            "duplicate_collision_rows": 0,
            "failed_rows": 0,
            "skipped_rows": 0,
        }
        try:
            imported = self.upsert_roster(rows, uploaded_name) if rows else 0
        except PartialImportError as exc:
            reconciliation = dict(summary)
            reconciliation.update(exc.reconciliation)
            reconciliation["source_rows"] = reconciliation["input_rows"]
            reconciliation["imported_rows"] = 0
            reconciliation["reconciled"] = False
            reconciliation["warning"] = (
                "This batch may be partial. Do not retry blindly; review the existing records before retrying."
            )
            raise PartialImportError(reconciliation, exc) from None
        summary["imported_rows"] = imported
        summary["source_rows"] = summary["input_rows"]
        summary["reconciled"] = imported == summary["accepted_rows"]
        return summary

    def compatible_roster_export_frame(self, *, candidates: list[dict[str, Any]] | None = None) -> pd.DataFrame:
        candidates = self.list_candidates() if candidates is None else candidates
        return formula_safe_frame(pd.DataFrame(
            [
                {
                    "Name": cand.get("canonical_name", ""),
                    "Source Type": cand.get("source_type", ""),
                    "Include": cand.get("include_status", ""),
                    "LinkedIn Info preview": cand.get("linkedin_info", ""),
                    "Resume Info preview": cand.get("resume_info", ""),
                    "Notes": cand.get("notes", ""),
                    "Review Flag": cand.get("review_flag", ""),
                    "Review Reason": cand.get("review_reason", ""),
                }
                for cand in candidates
            ],
            columns=[
                "Name",
                "Source Type",
                "Include",
                "LinkedIn Info preview",
                "Resume Info preview",
                "Notes",
                "Review Flag",
                "Review Reason",
            ],
        ))

    def recent_imports(self, limit: int | None = 8) -> list[dict[str, Any]]:
        if self.kind == "supabase":
            def request_page():
                return (
                    self._sb(admin=False)
                    .table("import_batches")
                    .select("source_name,row_count,created_at")
                    .eq("tenant_id", self.tenant_id)
                    .order("created_at", desc=True)
                )

            if limit is not None:
                return _data(request_page().limit(limit))
            rows: list[dict[str, Any]] = []
            offset = 0
            while True:
                request = request_page()
                supports_range = hasattr(request, "range")
                if supports_range:
                    request = request.range(offset, offset + SUPABASE_PAGE_SIZE - 1)
                page = _data(request)
                rows.extend(page)
                if not supports_range or len(page) < SUPABASE_PAGE_SIZE:
                    return rows
                offset += SUPABASE_PAGE_SIZE
        _ensure_sqlite_roster_schema()
        with db.get_conn() as conn:
            query = "SELECT source_name, row_count, created_at FROM import_batches WHERE tenant_id=? ORDER BY created_at DESC"
            params: tuple[Any, ...] = (self.tenant_id,)
            if limit is not None:
                query += " LIMIT ?"
                params += (limit,)
            return [
                dict(row)
                for row in conn.execute(query, params).fetchall()
            ]

    def candidate_source_material(self, candidate_id: Any) -> list[dict[str, Any]]:
        """Load raw source material only after proving the candidate is in the active tenant."""
        return self.candidate_source_material_for_candidates([candidate_id]).get(str(candidate_id), [])

    def candidate_source_material_for_candidates(self, candidate_ids: list[Any]) -> dict[str, list[dict[str, Any]]]:
        """Load raw text and structured facts for active-tenant candidates in bounded batches."""
        requested_ids = list(dict.fromkeys(candidate_id for candidate_id in candidate_ids if candidate_id is not None))
        material: dict[str, list[dict[str, Any]]] = {str(candidate_id): [] for candidate_id in requested_ids}
        if not requested_ids:
            return material
        if self.kind == "supabase":
            valid_ids: list[Any] = []
            for start in range(0, len(requested_ids), 200):
                valid_ids.extend(
                    row.get("id")
                    for row in _data(
                        self._sb(admin=False).table("candidates").select("id")
                        .eq("tenant_id", self.tenant_id).in_("id", requested_ids[start : start + 200])
                    )
                    if row.get("id") is not None
                )
            if len({str(candidate_id) for candidate_id in valid_ids}) != len({str(candidate_id) for candidate_id in requested_ids}):
                raise ValueError("Every candidate must belong to the active workspace.")
            sources_by_candidate = self.list_profile_sources_for_candidates(valid_ids)
            sources = [source for values in sources_by_candidate.values() for source in values]
            source_ids = [source.get("id") for source in sources if source.get("id")]
            rows: list[dict[str, Any]] = []
            for start in range(0, len(source_ids), 200):
                rows.extend(_data(
                    self._sb(admin=False).table("profile_source_contents")
                    .select("source_id,raw_text")
                    .eq("company_id", self.tenant_id)
                    .in_("source_id", source_ids[start : start + 200])
                ))
            candidate_by_source = {
                str(source.get("id")): str(source.get("candidate_id"))
                for source in sources if source.get("id") and source.get("candidate_id") is not None
            }
            raw_text_by_source = {
                str(row.get("source_id")): row.get("raw_text")
                for row in rows if row.get("source_id")
            }
            for source in sources:
                candidate_id = candidate_by_source.get(str(source.get("id")))
                raw_text = raw_text_by_source.get(str(source.get("id")), "")
                facts = list(source.get("facts") or [])
                has_structured_material = any(
                    str(fact.get("field_name") or "") != "full_name"
                    and roster_service.clean_value(fact.get("extracted_value"))
                    not in {"", roster_service.NO_INFO, "No information provided"}
                    for fact in facts if isinstance(fact, dict)
                )
                if candidate_id in material and (raw_text or has_structured_material):
                    material[candidate_id].append({
                        "source_id": source.get("id"),
                        "source_type": source.get("source_type"),
                        "raw_text": raw_text,
                        "facts": facts,
                    })
            return material
        _ensure_sqlite_roster_schema()
        with db.get_conn() as conn:
            placeholders = ",".join("?" for _ in requested_ids)
            valid_ids = [row["id"] for row in conn.execute(
                f"SELECT id FROM candidates WHERE tenant_id=? AND id IN ({placeholders})",
                (self.tenant_id, *requested_ids),
            ).fetchall()]
            if len({str(candidate_id) for candidate_id in valid_ids}) != len({str(candidate_id) for candidate_id in requested_ids}):
                raise ValueError("Every candidate must belong to the active workspace.")
            rows = [dict(row) for row in conn.execute(
                f"""
                SELECT sources.candidate_id, contents.source_id, contents.raw_text
                FROM profile_source_contents contents
                JOIN profile_sources sources ON sources.id = contents.source_id
                WHERE contents.tenant_id=? AND sources.tenant_id=? AND sources.candidate_id IN ({placeholders})
                """,
                (self.tenant_id, self.tenant_id, *valid_ids),
            ).fetchall()]
        sources_by_candidate = self.list_profile_sources_for_candidates(valid_ids)
        sources = [source for values in sources_by_candidate.values() for source in values]
        raw_text_by_source = {
            str(row.get("source_id")): row.get("raw_text")
            for row in rows if row.get("source_id")
        }
        for source in sources:
            candidate_id = str(source.get("candidate_id"))
            raw_text = raw_text_by_source.get(str(source.get("id")), "")
            facts = list(source.get("facts") or [])
            has_structured_material = any(
                str(fact.get("field_name") or "") != "full_name"
                and roster_service.clean_value(fact.get("extracted_value"))
                not in {"", roster_service.NO_INFO, "No information provided"}
                for fact in facts if isinstance(fact, dict)
            )
            if candidate_id in material and (raw_text or has_structured_material):
                material[candidate_id].append({
                    "source_id": source.get("id"),
                    "source_type": source.get("source_type"),
                    "raw_text": raw_text,
                    "facts": facts,
                })
        return material

    def profile_enrichment_audit(self, supplemental_profiles: list[Any] | None = None) -> dict[str, Any]:
        from services.profile_enrichment import audit_candidates

        return audit_candidates(self.list_candidates(), supplemental_profiles or [])

    def create_enrichment_job(
        self,
        candidate_ids: list[Any],
        *,
        schema_version: str,
        provider_identifier: str,
        model_identifier: str,
        estimated_cost_microunits: int = 0,
    ) -> str:
        self._assert_enrichment_mutable()
        if self.kind == "supabase":
            data = _data(self._sb(admin=False).rpc("smi_create_enrichment_job", {
                "company_uuid": self.tenant_id,
                "candidate_ids": candidate_ids,
                "schema_version": schema_version,
                "provider_identifier": provider_identifier,
                "model_identifier": model_identifier,
                "estimated_cost_microunits": int(max(0, estimated_cost_microunits)),
            }))
            job_id = data[0] if isinstance(data, list) and data else data
            if not job_id:
                raise RuntimeError("Enrichment job was not created.")
            return str(job_id)
        _ensure_sqlite_roster_schema()
        existing_ids = {str(candidate.get("id")) for candidate in self.list_candidates()}
        if any(str(candidate_id) not in existing_ids for candidate_id in candidate_ids):
            raise ValueError("Every selected candidate must belong to the active company.")
        job_id = str(uuid.uuid4())
        with db.get_conn() as conn:
            conn.execute(
                """
                INSERT INTO enrichment_jobs(
                    id, company_id, requested_by, status, started_at, candidate_count,
                    provider, model_identifier, extraction_schema_version,
                    estimated_provider_calls, estimated_cost_microunits, created_at, updated_at
                ) VALUES (?, ?, ?, 'running', ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    job_id, self.tenant_id, self.actor_user_id or "local-user", _now(), len(candidate_ids),
                    provider_identifier, model_identifier, schema_version, len(candidate_ids),
                    int(max(0, estimated_cost_microunits)), _now(), _now(),
                ),
            )
            conn.commit()
        self._audit("start_profile_enrichment", target_type="enrichment_job", target_id=job_id, metadata={"candidate_count": len(candidate_ids), "schema_version": schema_version})
        return job_id

    def register_enrichment_item(
        self,
        job_id: str,
        candidate_id: Any,
        *,
        source_hash: str,
        enrichment_version: str,
        estimated_cost_microunits: int = 0,
    ) -> dict[str, Any]:
        self._assert_enrichment_mutable()
        if self.kind == "supabase":
            data = _data(self._sb(admin=False).rpc("smi_register_enrichment_item", {
                "enrichment_job_uuid": job_id,
                "candidate_bigint": candidate_id,
                "candidate_source_hash": source_hash,
                "requested_version": enrichment_version,
                "estimated_cost_microunits": int(max(0, estimated_cost_microunits)),
            }))
            return data if isinstance(data, dict) else {}
        _ensure_sqlite_roster_schema()
        with db.get_conn() as conn:
            job = conn.execute(
                "SELECT id FROM enrichment_jobs WHERE id=? AND company_id=?", (job_id, self.tenant_id)
            ).fetchone()
            candidate = conn.execute(
                "SELECT id FROM candidates WHERE id=? AND tenant_id=?", (candidate_id, self.tenant_id)
            ).fetchone()
            if not job or not candidate:
                raise ValueError("Enrichment job and candidate must belong to the active company.")
            existing = conn.execute(
                """
                SELECT id, status FROM enrichment_job_items
                WHERE company_id=? AND candidate_id=? AND source_hash=? AND enrichment_version=?
                """,
                (self.tenant_id, candidate_id, source_hash, enrichment_version),
            ).fetchone()
            if existing and existing["status"] in {"updated", "unchanged", "skipped", "needs_attention"}:
                return {"item_id": existing["id"], "duplicate": True, "status": existing["status"]}
            item_id = existing["id"] if existing else str(uuid.uuid4())
            if existing:
                conn.execute(
                    "UPDATE enrichment_job_items SET job_id=?, status='running', provider_failure_category='', redacted_error_summary='', updated_at=? WHERE id=?",
                    (job_id, _now(), item_id),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO enrichment_job_items(
                        id, job_id, company_id, candidate_id, status, source_hash,
                        enrichment_version, estimated_cost_microunits, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, 'running', ?, ?, ?, ?, ?)
                    """,
                    (item_id, job_id, self.tenant_id, candidate_id, source_hash, enrichment_version, int(max(0, estimated_cost_microunits)), _now(), _now()),
                )
            conn.commit()
        return {"item_id": item_id, "duplicate": False, "status": "running"}

    def apply_enrichment_item(
        self,
        item_id: str,
        *,
        patch: dict[str, Any],
        fields_to_fill: list[str],
        fields_to_skip: list[str],
        evidence: list[dict[str, Any]],
        sources: list[dict[str, Any]],
        review_required: bool,
        review_reasons: list[str] | None = None,
        actual_cost_microunits: int = 0,
    ) -> dict[str, Any]:
        self._assert_enrichment_mutable()
        safe_review_reasons = [str(reason).strip() for reason in (review_reasons or []) if str(reason).strip()]
        if self.kind == "supabase":
            data = _data(self._sb(admin=False).rpc("smi_apply_candidate_enrichment", {
                "enrichment_item_uuid": item_id,
                "candidate_patch": patch,
                "fields_to_fill": fields_to_fill,
                "fields_to_skip": fields_to_skip,
                "evidence_to_append": evidence,
                "sources_to_append": sources,
                "review_reasons_to_append": safe_review_reasons,
                "review_required": bool(review_required),
                "actual_cost_microunits": int(max(0, actual_cost_microunits)),
            }))
            result = data if isinstance(data, dict) else {}
            if not result.get("ok"):
                raise RuntimeError("Candidate enrichment was not applied.")
            return result
        _ensure_sqlite_roster_schema()
        from services.profile_enrichment import SUPPORTED_FIELDS, is_blank

        with db.get_conn() as conn:
            item = conn.execute(
                "SELECT * FROM enrichment_job_items WHERE id=? AND company_id=?", (item_id, self.tenant_id)
            ).fetchone()
            if not item:
                raise ValueError("Enrichment item does not belong to the active company.")
            candidate = conn.execute(
                "SELECT * FROM candidates WHERE id=? AND tenant_id=?", (item["candidate_id"], self.tenant_id)
            ).fetchone()
            if not candidate:
                raise ValueError("Candidate does not belong to the active company.")
            candidate_row = dict(candidate)
            applied: list[str] = []
            skipped = list(fields_to_skip)
            updates: dict[str, Any] = {}
            for field in fields_to_fill:
                if field not in SUPPORTED_FIELDS:
                    raise ValueError("Unsupported candidate enrichment field.")
                if not is_blank(candidate_row.get(field)) or is_blank(patch.get(field)):
                    skipped.append(field)
                    continue
                updates[field] = _prepare_candidate_payload({field: patch[field]})[field]
                applied.append(field)
            existing_evidence = _json_load(candidate_row.get("evidence_records_json"), [])
            existing_sources = _json_load(candidate_row.get("source_documents_json"), [])
            existing_review_reasons = _json_load(candidate_row.get("review_reasons_json"), [])
            updates["evidence_records_json"] = json.dumps(_dedupe_json_records(existing_evidence + evidence), ensure_ascii=False)
            updates["source_documents_json"] = json.dumps(_dedupe_json_records(existing_sources + sources), ensure_ascii=False)
            updates["review_reasons_json"] = json.dumps(
                list(dict.fromkeys([*map(str, existing_review_reasons), *safe_review_reasons])),
                ensure_ascii=False,
            )
            if review_required:
                updates["review_state"] = "needs_attention"
            assignments = ", ".join(f"{field}=?" for field in updates)
            conn.execute(
                f"UPDATE candidates SET {assignments}, updated_at=? WHERE id=? AND tenant_id=?",
                [*updates.values(), _now(), item["candidate_id"], self.tenant_id],
            )
            status = "needs_attention" if review_required else "updated" if applied else "unchanged"
            conn.execute(
                """
                UPDATE enrichment_job_items
                SET status=?, fields_filled=?, fields_skipped=?, review_required=?,
                    actual_cost_microunits=?, enriched_at=?, updated_at=?
                WHERE id=? AND company_id=?
                """,
                (status, json.dumps(applied), json.dumps(sorted(set(skipped))), int(review_required), int(max(0, actual_cost_microunits)), _now(), _now(), item_id, self.tenant_id),
            )
            conn.commit()
        return {"ok": True, "candidate_id": item["candidate_id"], "fields_filled": applied, "fields_skipped": sorted(set(skipped)), "review_required": review_required}

    def mark_enrichment_item(
        self,
        item_id: str,
        *,
        status: str,
        failure_category: str = "",
        actual_cost_microunits: int = 0,
    ) -> dict[str, Any]:
        self._assert_enrichment_mutable()
        allowed = {"skipped", "provider_failed", "database_failed", "needs_attention", "unchanged"}
        if status not in allowed:
            raise ValueError("Unsupported enrichment item status.")
        if self.kind == "supabase":
            data = _data(self._sb(admin=False).rpc("smi_mark_enrichment_item", {
                "enrichment_item_uuid": item_id,
                "new_status": status,
                "failure_category": failure_category,
                "actual_cost_microunits": int(max(0, actual_cost_microunits)),
            }))
            return data if isinstance(data, dict) else {}
        _ensure_sqlite_roster_schema()
        with db.get_conn() as conn:
            cursor = conn.execute(
                """
                UPDATE enrichment_job_items
                SET status=?, provider_failure_category=?, actual_cost_microunits=?, enriched_at=?, updated_at=?
                WHERE id=? AND company_id=?
                """,
                (
                    status,
                    failure_category,
                    int(max(0, actual_cost_microunits)),
                    _now(),
                    _now(),
                    item_id,
                    self.tenant_id,
                ),
            )
            conn.commit()
        if cursor.rowcount != 1:
            raise ValueError("Enrichment item does not belong to the active company.")
        return {"ok": True, "status": status}

    def finish_enrichment_job(self, job_id: str) -> dict[str, Any]:
        self._assert_enrichment_mutable()
        if self.kind == "supabase":
            data = _data(self._sb(admin=False).rpc("smi_finish_enrichment_job", {"enrichment_job_uuid": job_id}))
            return data if isinstance(data, dict) else {}
        _ensure_sqlite_roster_schema()
        with db.get_conn() as conn:
            job = conn.execute("SELECT id, candidate_count FROM enrichment_jobs WHERE id=? AND company_id=?", (job_id, self.tenant_id)).fetchone()
            if not job:
                raise ValueError("Enrichment job does not belong to the active company.")
            rows = conn.execute("SELECT status, actual_cost_microunits FROM enrichment_job_items WHERE job_id=? AND company_id=?", (job_id, self.tenant_id)).fetchall()
            duplicate_skipped = max(0, int(job["candidate_count"] or 0) - len(rows))
            processed = sum(row["status"] in {"updated", "unchanged", "skipped", "needs_attention", "provider_failed", "database_failed"} for row in rows) + duplicate_skipped
            updated = sum(row["status"] == "updated" for row in rows)
            skipped = sum(row["status"] in {"unchanged", "skipped"} for row in rows) + duplicate_skipped
            failed = sum(row["status"] in {"provider_failed", "database_failed"} for row in rows)
            needs_attention = sum(row["status"] == "needs_attention" for row in rows)
            actual_cost = sum(int(row["actual_cost_microunits"] or 0) for row in rows)
            status = "completed_with_errors" if failed else "completed"
            conn.execute(
                """
                UPDATE enrichment_jobs SET status=?, completed_at=?, processed_count=?, updated_count=?,
                    skipped_count=?, failed_count=?, needs_attention_count=?, actual_cost_microunits=?, updated_at=?
                WHERE id=? AND company_id=?
                """,
                (status, _now(), processed, updated, skipped, failed, needs_attention, actual_cost, _now(), job_id, self.tenant_id),
            )
            conn.commit()
        return {"job_id": job_id, "processed": processed, "updated": updated, "skipped": skipped, "failed": failed, "needs_attention": needs_attention, "actual_cost_microunits": actual_cost}

    def list_enrichment_jobs(self, *, limit: int = 50) -> list[dict[str, Any]]:
        safe_limit = max(1, min(int(limit), 500))
        if self.kind == "supabase":
            return _data(
                self._sb(admin=False).table("enrichment_jobs").select("*")
                .eq("company_id", self.tenant_id).order("created_at", desc=True).limit(safe_limit)
            )
        _ensure_sqlite_roster_schema()
        with db.get_conn() as conn:
            return [dict(row) for row in conn.execute(
                "SELECT * FROM enrichment_jobs WHERE company_id=? ORDER BY created_at DESC LIMIT ?",
                (self.tenant_id, safe_limit),
            ).fetchall()]

    def list_enrichment_job_items(self, job_id: str) -> list[dict[str, Any]]:
        if self.kind == "supabase":
            return _data(
                self._sb(admin=False).table("enrichment_job_items")
                .select("id,job_id,company_id,candidate_id,status,fields_filled,fields_skipped,review_required,provider_failure_category,source_hash,enrichment_version,estimated_cost_microunits,actual_cost_microunits,enriched_at")
                .eq("company_id", self.tenant_id).eq("job_id", job_id).order("candidate_id")
            )
        _ensure_sqlite_roster_schema()
        with db.get_conn() as conn:
            return [dict(row) for row in conn.execute(
                "SELECT * FROM enrichment_job_items WHERE company_id=? AND job_id=? ORDER BY candidate_id",
                (self.tenant_id, job_id),
            ).fetchall()]

    def latest_candidate_enrichment(self, candidate_id: Any) -> dict[str, Any] | None:
        if self.kind == "supabase":
            rows = _data(
                self._sb(admin=False).table("enrichment_job_items")
                .select("status,review_required,provider_failure_category,enrichment_version,enriched_at,fields_filled")
                .eq("company_id", self.tenant_id).eq("candidate_id", candidate_id)
                .order("enriched_at", desc=True).limit(1)
            )
            return rows[0] if rows else None
        _ensure_sqlite_roster_schema()
        with db.get_conn() as conn:
            row = conn.execute(
                """
                SELECT status, review_required, provider_failure_category, enrichment_version, enriched_at, fields_filled
                FROM enrichment_job_items
                WHERE company_id=? AND candidate_id=?
                ORDER BY enriched_at DESC LIMIT 1
                """,
                (self.tenant_id, candidate_id),
            ).fetchone()
        return dict(row) if row else None

    def ai_provider_status(self) -> ProviderConfig:
        if self.kind == "supabase":
            rows = _data(
                self._sb(admin=False)
                .rpc("smi_company_ai_provider_status", {"company_uuid": self.tenant_id})
            )
            row = rows[0] if isinstance(rows, list) and rows else rows if isinstance(rows, dict) else {}
            return _provider_config_from_row(row or {})
        _ensure_sqlite_roster_schema()
        with db.get_conn() as conn:
            row = conn.execute(
                "SELECT * FROM ai_provider_configs WHERE company_id=?",
                (self.tenant_id,),
            ).fetchone()
        return _provider_config_from_row(dict(row) if row else {})

    def save_ai_provider_config(
        self,
        *,
        api_key: str,
        extraction_model: str,
        chat_model: str,
        tester: Any | None = None,
    ) -> ProviderConfig:
        self._assert_manageable("Managing company AI credentials")
        key = (api_key or "").strip()
        if not key:
            raise ValueError("A Gemini API key is required.")
        extraction_model = validate_gemini_model(extraction_model)
        chat_model = validate_gemini_model(chat_model)
        tester = tester or GeminiProvider(
            key,
            extraction_model=extraction_model,
            chat_model=chat_model,
            request_guard=lambda action, request_hash: self.consume_request_budget(action, request_hash),
            usage_reporter=lambda metadata: self.record_usage_event("ai_provider_request", metadata=metadata),
        )
        try:
            tester.test_connection()
            last_status = "success"
            last_error = ""
        except ProviderFailure as exc:
            self.record_usage_event(
                "ai_connection_test",
                metadata={"provider": "gemini", "model": chat_model, "success": False, "failure_category": exc.code},
            )
            raise
        if self.kind == "supabase":
            row = _data(
                self._sb(admin=False).rpc(
                    "smi_save_company_gemini_provider",
                    {
                        "company_uuid": self.tenant_id,
                        "gemini_api_key": key,
                        "extraction_model": extraction_model,
                        "chat_model": chat_model,
                    },
                )
            )
            self.record_usage_event("ai_connection_test", metadata={"provider": "gemini", "model": chat_model, "success": True})
            return self.ai_provider_status()
        _ensure_sqlite_roster_schema()
        secret_ref = f"local-vault:{uuid.uuid4()}"
        encrypted = _sqlite_encrypt_secret(key)
        with db.get_conn() as conn:
            existing = conn.execute(
                "SELECT encrypted_key_ref FROM ai_provider_configs WHERE company_id=?",
                (self.tenant_id,),
            ).fetchone()
            old_secret_ref = str(existing["encrypted_key_ref"] or "") if existing else ""
            conn.execute(
                "INSERT OR REPLACE INTO local_vault_secrets (ref, encrypted_secret, created_at) VALUES (?, ?, ?)",
                (secret_ref, encrypted, _now()),
            )
            conn.execute(
                """
                INSERT INTO ai_provider_configs
                (company_id, provider, extraction_model, chat_model, key_last4, encrypted_key_ref,
                 configured, last_tested_at, last_test_status, last_error_code, updated_at)
                VALUES (?, 'gemini', ?, ?, ?, ?, 1, ?, ?, ?, ?)
                ON CONFLICT(company_id) DO UPDATE SET
                    provider='gemini',
                    extraction_model=excluded.extraction_model,
                    chat_model=excluded.chat_model,
                    key_last4=excluded.key_last4,
                    encrypted_key_ref=excluded.encrypted_key_ref,
                    configured=1,
                    last_tested_at=excluded.last_tested_at,
                    last_test_status=excluded.last_test_status,
                    last_error_code=excluded.last_error_code,
                    updated_at=excluded.updated_at
                """,
                (self.tenant_id, extraction_model, chat_model, key[-4:], secret_ref, _now(), last_status, last_error, _now()),
            )
            if old_secret_ref and old_secret_ref != secret_ref:
                conn.execute("DELETE FROM local_vault_secrets WHERE ref=?", (old_secret_ref,))
            conn.commit()
        self.record_usage_event("ai_connection_test", metadata={"provider": "gemini", "model": chat_model, "success": True})
        self._audit("provider_configuration_change", target_type="ai_provider", metadata={"provider": "gemini", "models": [extraction_model, chat_model]})
        return self.ai_provider_status()

    def update_ai_provider_models(
        self,
        *,
        extraction_model: str,
        chat_model: str,
        tester: Any | None = None,
    ) -> ProviderConfig:
        self._assert_manageable("Managing company AI models")
        extraction_model = validate_gemini_model(extraction_model)
        chat_model = validate_gemini_model(chat_model)
        status = self.ai_provider_status()
        if status.provider != ProviderKind.GEMINI or not status.configured:
            raise ValueError("Configure Gemini before saving model choices.")
        key = self._runtime_gemini_key()
        if not key:
            raise ProviderFailure("invalid_credentials")
        tester = tester or GeminiProvider(
            key,
            extraction_model=extraction_model,
            chat_model=chat_model,
            request_guard=lambda action, request_hash: self.consume_request_budget(action, request_hash),
            usage_reporter=lambda metadata: self.record_usage_event("ai_provider_request", metadata=metadata),
        )
        try:
            tester.test_connection()
        except ProviderFailure as exc:
            self.record_usage_event(
                "ai_connection_test",
                metadata={"provider": "gemini", "model": chat_model, "success": False, "failure_category": exc.code},
            )
            raise
        if self.kind == "supabase":
            _data(
                self._sb(admin=False).rpc(
                    "smi_save_company_gemini_provider",
                    {
                        "company_uuid": self.tenant_id,
                        "gemini_api_key": key,
                        "extraction_model": extraction_model,
                        "chat_model": chat_model,
                    },
                )
            )
        else:
            _ensure_sqlite_roster_schema()
            with db.get_conn() as conn:
                conn.execute(
                    """
                    UPDATE ai_provider_configs
                    SET extraction_model=?, chat_model=?, last_tested_at=?, last_test_status='success',
                        last_error_code='', updated_at=?
                    WHERE company_id=? AND configured=1
                    """,
                    (extraction_model, chat_model, _now(), _now(), self.tenant_id),
                )
                conn.commit()
        self.record_usage_event("ai_connection_test", metadata={"provider": "gemini", "model": chat_model, "success": True})
        self._audit("provider_configuration_change", target_type="ai_provider", metadata={"provider": "gemini", "models": [extraction_model, chat_model]})
        return self.ai_provider_status()

    def disconnect_ai_provider(self) -> None:
        self._assert_manageable("Disconnecting the company AI provider")
        if self.kind == "supabase":
            _data(self._sb(admin=False).rpc("smi_disconnect_company_ai_provider", {"company_uuid": self.tenant_id}))
            return
        _ensure_sqlite_roster_schema()
        with db.get_conn() as conn:
            row = conn.execute("SELECT encrypted_key_ref FROM ai_provider_configs WHERE company_id=?", (self.tenant_id,)).fetchone()
            if row and row["encrypted_key_ref"]:
                conn.execute("DELETE FROM local_vault_secrets WHERE ref=?", (row["encrypted_key_ref"],))
            conn.execute(
                """
                INSERT INTO ai_provider_configs
                (company_id, provider, extraction_model, chat_model, configured, key_last4, encrypted_key_ref, updated_at)
                VALUES (?, 'none', 'gemini-2.5-flash', 'gemini-2.5-flash-lite', 0, '', '', ?)
                ON CONFLICT(company_id) DO UPDATE SET
                    provider='none',
                    configured=0,
                    key_last4='',
                    encrypted_key_ref='',
                    updated_at=excluded.updated_at
                """,
                (self.tenant_id, _now()),
            )
            conn.commit()
        self._audit("provider_disconnect", target_type="ai_provider", metadata={"provider": "gemini"})

    def runtime_gemini_provider(self) -> GeminiProvider | None:
        status = self.ai_provider_status()
        if status.provider != ProviderKind.GEMINI or not status.configured:
            return None
        common = {
            "extraction_model": status.extraction_model,
            "chat_model": status.chat_model,
        }
        if self.kind == "supabase":
            # The stored company key is never loaded into this process. Requests
            # execute inside the gemini-proxy boundary, which holds the only
            # service-role credential and returns text plus token counters.
            #
            # No request_guard and no usage_reporter are attached here on
            # purpose. This process is untrusted, so an in-process budget check
            # or usage write is advisory only -- anyone with a member JWT can
            # call the Edge Function directly and skip both. The boundary now
            # consumes the budget before it reads the vault key and records
            # exactly one usage row per accepted request. Attaching them here as
            # well would double-consume `provider_call` and double-count tokens.
            return GeminiProvider(
                "",
                proxy=self._invoke_gemini_proxy,
                timeout_seconds=supabase_client._gemini_proxy_timeout_seconds(),
                **common,
            )
        api_key = self._runtime_gemini_key()
        if not api_key:
            return None
        # Local single-tenant SQLite keeps its in-process guard and reporter:
        # there is no proxy boundary in that deployment to host them.
        return GeminiProvider(
            api_key,
            request_guard=lambda action, request_hash: self.consume_request_budget(action, request_hash),
            usage_reporter=lambda metadata: self.record_usage_event("ai_provider_request", metadata=metadata),
            **common,
        )

    def _invoke_gemini_proxy(
        self,
        *,
        action: str,
        model: str,
        prompt: str,
        schema: dict[str, Any] | None = None,
        max_output_tokens: int | None = None,
        operation: str = "",
    ) -> dict[str, Any]:
        """Submit a tenant-scoped AI request to the trusted execution boundary.

        Sends the caller's own session JWT. The company id comes from the active
        workspace, never from user input, and the boundary re-derives
        authorization from auth.uid() regardless of what is sent. Budget
        consumption, the request hash, and usage metering all happen inside the
        boundary; nothing sent from here can influence them. ``operation`` is a
        reporting label only and is validated against a fixed list there. Only
        the model text and sanitized usage counters come back.
        """
        client = self._sb(admin=False)
        if client is None:
            return {"error": "unavailable"}
        payload: dict[str, Any] = {
            "company_id": self.tenant_id,
            "action": action,
            "model": model,
            "prompt": prompt,
        }
        if operation:
            payload["operation"] = operation
        if schema is not None:
            payload["schema"] = schema
        if max_output_tokens is not None:
            payload["max_output_tokens"] = int(max_output_tokens)
        try:
            response = client.functions.invoke("gemini-proxy", invoke_options={"body": payload})
        except Exception as exc:
            code = _proxy_error_code(exc)
            LOGGER.error(
                "Gemini proxy request failed [company=%s exception_type=%s category=%s]",
                self.tenant_id, type(exc).__name__, code,
            )
            return {"error": code}
        return _gemini_proxy_payload(response)

    def _runtime_gemini_key(self) -> str:
        """Local single-tenant key retrieval only.

        There is deliberately no Supabase branch. In a hosted workspace the
        stored company key is never retrievable by this process: no RPC granted
        to ``authenticated`` returns it, and Gemini runs inside the gemini-proxy
        boundary instead.
        """
        if self.kind == "supabase":
            raise PermissionError(
                "The hosted company AI key is not retrievable by the application; requests run through the provider proxy."
            )
        return self._sqlite_runtime_secret()

    def _sqlite_runtime_secret(self) -> str:
        _ensure_sqlite_roster_schema()
        with db.get_conn() as conn:
            row = conn.execute(
                """
                SELECT s.encrypted_secret
                FROM ai_provider_configs c
                JOIN local_vault_secrets s ON s.ref = c.encrypted_key_ref
                WHERE c.company_id=? AND c.configured=1
                """,
                (self.tenant_id,),
            ).fetchone()
        if not row:
            return ""
        return _sqlite_decrypt_secret(row["encrypted_secret"])

    def record_usage_event(self, event_type: str, *, quantity: float = 1, metadata: dict[str, Any] | None = None) -> None:
        safe_metadata = scrub_metadata(metadata or {})
        if self.kind == "supabase":
            try:
                _write_data(
                    self._sb(admin=False).table("usage_events").insert(
                        {
                            "company_id": self.tenant_id,
                            "user_id": self.actor_user_id or None,
                            "event_type": event_type,
                            "quantity": quantity,
                            "metadata": safe_metadata,
                        },
                        returning=ReturnMethod.minimal,
                    ),
                    operation="usage_event_insert",
                )
            except APIError:
                # _write_data emitted the allow-listed write diagnostic.
                return
            except Exception as exc:
                LOGGER.warning("Usage event write failed [event_type=%s exception_type=%s]", event_type, type(exc).__name__)
            return
        _ensure_sqlite_roster_schema()
        with db.get_conn() as conn:
            conn.execute(
                "INSERT INTO usage_events (company_id, user_id, event_type, quantity, metadata, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (self.tenant_id, self.actor_user_id or "", event_type, quantity, json.dumps(safe_metadata), _now()),
            )
            conn.commit()

    def list_usage_events(self, *, limit: int = 500) -> list[dict[str, Any]]:
        safe_limit = max(1, min(int(limit), 2_000))
        if self.kind == "supabase":
            return _data(
                self._sb(admin=False)
                .table("usage_events")
                .select("id,user_id,event_type,quantity,metadata,created_at")
                .eq("company_id", self.tenant_id)
                .order("created_at", desc=True)
                .limit(safe_limit)
            )
        _ensure_sqlite_roster_schema()
        with db.get_conn() as conn:
            rows = [dict(row) for row in conn.execute(
                "SELECT id, user_id, event_type, quantity, metadata, created_at FROM usage_events WHERE company_id=? ORDER BY created_at DESC LIMIT ?",
                (self.tenant_id, safe_limit),
            ).fetchall()]
        for row in rows:
            try:
                row["metadata"] = json.loads(row.get("metadata") or "{}")
            except (TypeError, json.JSONDecodeError):
                row["metadata"] = {}
        return rows


def _candidate_defaults(row: dict[str, Any]) -> dict[str, Any]:
    result = dict(row)
    if not result.get("normalized_name"):
        result["normalized_name"] = roster_service.normalize_name(result.get("canonical_name", ""))
    for key in CANDIDATE_FIELDS:
        result.setdefault(key, "")
    if not result.get("linkedin_info"):
        result["linkedin_info"] = roster_service.NO_INFO
    if not result.get("resume_info"):
        result["resume_info"] = roster_service.NO_INFO
    for field in JSON_LIST_FIELDS:
        result[field] = json.dumps(_json_load(result.get(field), []), ensure_ascii=False)
    for field in JSON_OBJECT_FIELDS:
        result[field] = json.dumps(_json_load(result.get(field), {}), ensure_ascii=False)
    result["include_status"] = _normalize_include_status(result.get("include_status"))
    result["source_type"] = _normalize_source_type(result.get("source_type"))
    result["fake_parser_name_blocked"] = roster_service.is_blocked_name(result.get("canonical_name", ""))
    return result


def _truthy_hidden_flag(value: Any) -> bool:
    text = roster_service.clean_value(value).lower()
    return text in {"1", "true", "yes", "y"}


def _proxy_error_code(exc: Exception) -> str:
    """Recover the boundary's stable error code from a non-2xx invocation.

    supabase-py raises ``FunctionsHttpError`` whose ``message`` is the JSON
    ``error`` field the proxy returned, so a rate limit or a duplicate would
    otherwise be flattened into a generic failure and shown to the user as
    "temporarily unavailable". Only codes the provider layer already knows how
    to present are passed through; anything else degrades to ``unavailable``,
    so no unexpected transport text can reach the UI.
    """
    current: BaseException | None = exc
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        if isinstance(current, (httpx.TimeoutException, TimeoutError)):
            return "timeout"
        seen.add(id(current))
        current = current.__cause__ or current.__context__

    code = str(getattr(exc, "message", "") or "").strip()
    return code if code in SAFE_FAILURE_MESSAGES else "unavailable"


def _gemini_proxy_payload(response: Any) -> dict[str, Any]:
    """Read the proxy result, keeping only text, usage, and an error code."""
    data = getattr(response, "data", response)
    if isinstance(data, (bytes, bytearray)):
        try:
            data = json.loads(data.decode("utf-8"))
        except Exception:
            return {"error": "malformed_response"}
    elif isinstance(data, str):
        try:
            data = json.loads(data)
        except Exception:
            return {"error": "malformed_response"}
    if not isinstance(data, dict):
        return {"error": "malformed_response"}
    if data.get("error"):
        return {"error": str(data["error"])}
    usage = data.get("usage")
    return {
        "text": str(data.get("text") or ""),
        "usage": usage if isinstance(usage, dict) else {},
    }


def _candidate_is_included(candidate: dict[str, Any]) -> bool:
    if candidate.get("include_status") in HIDDEN_INCLUDE_STATUSES:
        return False
    for flag in ("excluded", "archived", "deleted", "removed"):
        if _truthy_hidden_flag(candidate.get(flag)):
            return False
    status = roster_service.clean_value(candidate.get("status")).lower()
    if status in HIDDEN_INCLUDE_STATUSES:
        return False
    active = roster_service.clean_value(candidate.get("active")).lower()
    if active in {"0", "false", "no"}:
        return False
    return True


def _provider_config_from_row(row: dict[str, Any]) -> ProviderConfig:
    provider_value = row.get("provider") or ProviderKind.NONE
    try:
        provider = ProviderKind(str(provider_value))
    except ValueError:
        provider = ProviderKind.NONE
    return ProviderConfig(
        provider=provider,
        model=str(row.get("model") or row.get("extraction_model") or ""),
        base_url="",
        configured=bool(row.get("configured")) and provider != ProviderKind.NONE,
        extraction_model=str(row.get("extraction_model") or "gemini-2.5-flash"),
        chat_model=str(row.get("chat_model") or "gemini-2.5-flash-lite"),
        key_last4=str(row.get("key_last4") or ""),
        last_tested_at=str(row.get("last_tested_at") or ""),
        last_test_status=str(row.get("last_test_status") or ""),
        last_error_code=str(row.get("last_error_code") or ""),
    )


def _sqlite_encrypt_secret(value: str) -> str:
    import desktop_config
    if desktop_config.is_packaged():
        from security.windows_vault import protect_key
        return protect_key(value)
    return _fernet_from_secret(_LOCAL_VAULT_SECRET).encrypt(value.encode("utf-8")).decode("ascii")


def _sqlite_decrypt_secret(value: str) -> str:
    import desktop_config
    if desktop_config.is_packaged():
        from security.windows_vault import read_key
        return read_key(value)
    return _fernet_from_secret(_LOCAL_VAULT_SECRET).decrypt(value.encode("ascii")).decode("utf-8")


def _supabase_candidate_value(field: str, value: Any) -> Any:
    if field.endswith("_json"):
        return _json_load(value, [] if field not in {"resume_structured_json", "linkedin_structured_json", "confidence_by_section_json"} else {})
    return value


def _searchable_text(cand: dict[str, Any]) -> str:
    parts = []
    for field in ("linkedin_info", "resume_info", "notes"):
        text = roster_service.clean_value(cand.get(field))
        if text and text != roster_service.NO_INFO:
            parts.append(text)
    return "\n".join(parts)


def _ensure_sqlite_roster_schema() -> None:
    db.init_db()
    with db.get_conn() as conn:
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(candidates)").fetchall()}
        migrations = {
            "tenant_id": "TEXT DEFAULT 'demo_organization'",
            "normalized_name": "TEXT DEFAULT ''",
            "include_status": "TEXT DEFAULT 'active'",
            "source_type": "TEXT DEFAULT ''",
            "linkedin_pdf": "TEXT DEFAULT ''",
            "linkedin_info": "TEXT DEFAULT ''",
            "resume_pdf": "TEXT DEFAULT ''",
            "resume_info": "TEXT DEFAULT ''",
            "review_flag": "TEXT DEFAULT ''",
            "review_reason": "TEXT DEFAULT ''",
            "zip_linkedin_source_path": "TEXT DEFAULT ''",
            "zip_resume_source_paths": "TEXT DEFAULT ''",
            "preferred_name": "TEXT DEFAULT ''",
            "email": "TEXT DEFAULT ''",
            "phone": "TEXT DEFAULT ''",
            "linkedin_url": "TEXT DEFAULT ''",
            "location": "TEXT DEFAULT ''",
            "current_title": "TEXT DEFAULT ''",
            "current_company": "TEXT DEFAULT ''",
            "professional_summary": "TEXT DEFAULT ''",
            "personal_biography": "TEXT DEFAULT ''",
            "portfolio_url": "TEXT DEFAULT ''",
            "github_url": "TEXT DEFAULT ''",
            "skills_json": "TEXT DEFAULT '[]'",
            "roles_json": "TEXT DEFAULT '[]'",
            "education_json": "TEXT DEFAULT '[]'",
            "work_experience_json": "TEXT DEFAULT '[]'",
            "certifications_json": "TEXT DEFAULT '[]'",
            "projects_json": "TEXT DEFAULT '[]'",
            "languages_json": "TEXT DEFAULT '[]'",
            "licenses_json": "TEXT DEFAULT '[]'",
            "professional_links_json": "TEXT DEFAULT '[]'",
            "resume_structured_json": "TEXT DEFAULT '{}'",
            "linkedin_structured_json": "TEXT DEFAULT '{}'",
            "source_documents_json": "TEXT DEFAULT '[]'",
            "evidence_records_json": "TEXT DEFAULT '[]'",
            "confidence_by_section_json": "TEXT DEFAULT '{}'",
            "review_state": "TEXT DEFAULT 'pending'",
            "review_reasons_json": "TEXT DEFAULT '[]'",
        }
        for col, ddl in migrations.items():
            if col not in cols:
                conn.execute(f"ALTER TABLE candidates ADD COLUMN {col} {ddl}")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS candidate_evidence (
                id INTEGER PRIMARY KEY,
                tenant_id TEXT,
                candidate_id INTEGER,
                source_type TEXT,
                content TEXT,
                created_at TEXT
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS profile_sources (
                id TEXT PRIMARY KEY,
                tenant_id TEXT NOT NULL,
                candidate_id INTEGER NOT NULL,
                source_type TEXT NOT NULL,
                original_filename TEXT DEFAULT '',
                original_url TEXT DEFAULT '',
                mime_type TEXT DEFAULT '',
                uploaded_at TEXT DEFAULT '',
                extracted_at TEXT DEFAULT '',
                extractor_version TEXT DEFAULT '',
                verification_status TEXT DEFAULT 'pending',
                confidence REAL,
                status TEXT DEFAULT 'active'
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS extracted_facts (
                id TEXT PRIMARY KEY,
                tenant_id TEXT NOT NULL,
                candidate_id INTEGER NOT NULL,
                source_id TEXT NOT NULL,
                field_name TEXT NOT NULL,
                extracted_value TEXT NOT NULL,
                evidence_excerpt TEXT DEFAULT '',
                confidence REAL,
                review_status TEXT DEFAULT 'pending',
                preferred INTEGER DEFAULT 0,
                ai_inferred INTEGER DEFAULT 0,
                reviewed_at TEXT DEFAULT '',
                created_at TEXT DEFAULT ''
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS profile_source_contents (
                source_id TEXT PRIMARY KEY,
                tenant_id TEXT NOT NULL,
                raw_text TEXT DEFAULT '',
                secured_source_ref TEXT DEFAULT '',
                created_at TEXT DEFAULT '',
                updated_at TEXT DEFAULT ''
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS import_batches (
                id TEXT PRIMARY KEY,
                tenant_id TEXT,
                source_name TEXT,
                row_count INTEGER,
                created_at TEXT
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS ai_provider_configs (
                company_id TEXT PRIMARY KEY,
                provider TEXT DEFAULT 'none',
                extraction_model TEXT DEFAULT 'gemini-2.5-flash',
                chat_model TEXT DEFAULT 'gemini-2.5-flash-lite',
                key_last4 TEXT DEFAULT '',
                encrypted_key_ref TEXT DEFAULT '',
                configured INTEGER DEFAULT 0,
                last_tested_at TEXT DEFAULT '',
                last_test_status TEXT DEFAULT '',
                last_error_code TEXT DEFAULT '',
                created_at TEXT DEFAULT '',
                updated_at TEXT DEFAULT ''
            )
            """
        )
        provider_cols = {r["name"] for r in conn.execute("PRAGMA table_info(ai_provider_configs)").fetchall()}
        provider_migrations = {
            "extraction_model": "TEXT DEFAULT 'gemini-2.5-flash'",
            "chat_model": "TEXT DEFAULT 'gemini-2.5-flash-lite'",
            "key_last4": "TEXT DEFAULT ''",
            "last_tested_at": "TEXT DEFAULT ''",
            "last_test_status": "TEXT DEFAULT ''",
            "last_error_code": "TEXT DEFAULT ''",
        }
        for col, ddl in provider_migrations.items():
            if col not in provider_cols:
                conn.execute(f"ALTER TABLE ai_provider_configs ADD COLUMN {col} {ddl}")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS local_vault_secrets (
                ref TEXT PRIMARY KEY,
                encrypted_secret TEXT NOT NULL,
                created_at TEXT DEFAULT ''
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS usage_events (
                id INTEGER PRIMARY KEY,
                company_id TEXT,
                user_id TEXT,
                event_type TEXT,
                quantity REAL DEFAULT 1,
                metadata TEXT DEFAULT '{}',
                created_at TEXT
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS enrichment_jobs (
                id TEXT PRIMARY KEY,
                company_id TEXT NOT NULL,
                requested_by TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                started_at TEXT DEFAULT '',
                completed_at TEXT DEFAULT '',
                candidate_count INTEGER NOT NULL DEFAULT 0,
                processed_count INTEGER NOT NULL DEFAULT 0,
                updated_count INTEGER NOT NULL DEFAULT 0,
                skipped_count INTEGER NOT NULL DEFAULT 0,
                failed_count INTEGER NOT NULL DEFAULT 0,
                needs_attention_count INTEGER NOT NULL DEFAULT 0,
                provider TEXT NOT NULL DEFAULT 'gemini',
                model_identifier TEXT NOT NULL DEFAULT '',
                extraction_schema_version TEXT NOT NULL,
                estimated_provider_calls INTEGER NOT NULL DEFAULT 0,
                estimated_cost_microunits INTEGER NOT NULL DEFAULT 0,
                actual_cost_microunits INTEGER NOT NULL DEFAULT 0,
                redacted_error_summary TEXT NOT NULL DEFAULT '',
                created_at TEXT DEFAULT '',
                updated_at TEXT DEFAULT ''
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS enrichment_job_items (
                id TEXT PRIMARY KEY,
                job_id TEXT NOT NULL,
                company_id TEXT NOT NULL,
                candidate_id INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                fields_filled TEXT NOT NULL DEFAULT '[]',
                fields_skipped TEXT NOT NULL DEFAULT '[]',
                review_required INTEGER NOT NULL DEFAULT 0,
                provider_failure_category TEXT NOT NULL DEFAULT '',
                source_hash TEXT NOT NULL,
                enrichment_version TEXT NOT NULL,
                estimated_cost_microunits INTEGER NOT NULL DEFAULT 0,
                actual_cost_microunits INTEGER NOT NULL DEFAULT 0,
                redacted_error_summary TEXT NOT NULL DEFAULT '',
                enriched_at TEXT DEFAULT '',
                created_at TEXT DEFAULT '',
                updated_at TEXT DEFAULT '',
                UNIQUE(company_id, candidate_id, source_hash, enrichment_version)
            )
            """
        )
        conn.execute(
            "UPDATE candidates SET normalized_name=lower(canonical_name) WHERE COALESCE(normalized_name, '')=''"
        )
        conn.commit()


def _sqlite_upsert_roster(tenant_id: str, rows: list[dict[str, Any]], uploaded_name: str, batch_id: str) -> int:
    with db.get_conn() as conn:
        for row in rows:
            existing = conn.execute(
                "SELECT * FROM candidates WHERE tenant_id=? AND normalized_name=?",
                (tenant_id, row["normalized_name"]),
            ).fetchone()
            values = _prepare_candidate_payload({field: row.get(field, "") for field in CANDIDATE_FIELDS})
            values["tenant_id"] = tenant_id
            values["updated_at"] = _now()
            if existing:
                values = _merge_candidate_values(dict(existing), values)
                assignments = ", ".join(f"{field}=?" for field in values if field != "tenant_id")
                conn.execute(
                    f"UPDATE candidates SET {assignments} WHERE tenant_id=? AND id=?",
                    [values[field] for field in values if field != "tenant_id"] + [tenant_id, existing["id"]],
                )
                candidate_id = existing["id"]
            else:
                values["approved"] = 1
                values["created_at"] = _now()
                fields = list(values)
                placeholders = ", ".join("?" for _ in fields)
                cur = conn.execute(
                    f"INSERT INTO candidates ({', '.join(fields)}) VALUES ({placeholders})",
                    [values[field] for field in fields],
                )
                candidate_id = cur.lastrowid
            conn.execute("DELETE FROM candidate_evidence WHERE tenant_id=? AND candidate_id=?", (tenant_id, candidate_id))
            conn.executemany(
                "INSERT INTO candidate_evidence (tenant_id, candidate_id, source_type, content, created_at) VALUES (?, ?, ?, ?, ?)",
                [
                    (tenant_id, candidate_id, "resume", row.get("resume_info") or roster_service.NO_INFO, _now()),
                    (tenant_id, candidate_id, "linkedin", row.get("linkedin_info") or roster_service.NO_INFO, _now()),
                ],
            )
        conn.execute(
            "INSERT OR REPLACE INTO import_batches (id, tenant_id, source_name, row_count, created_at) VALUES (?, ?, ?, ?, ?)",
            (batch_id, tenant_id, uploaded_name, len(rows), _now()),
        )
        conn.commit()
    return len(rows)


def _merge_candidate_values(existing: dict[str, Any], incoming: dict[str, Any]) -> dict[str, Any]:
    protected_source_parts: list[str] = []
    for payload in (existing, incoming):
        value = roster_service.clean_value(payload.get(PROTECTED_SOURCE_TEXT_FIELD))
        if value and value not in protected_source_parts:
            protected_source_parts.append(value)
    existing = _prepare_candidate_payload(existing)
    incoming = _prepare_candidate_payload(incoming)
    merged = dict(incoming)
    conflict_fields: list[str] = []
    for field in ("linkedin_info", "resume_info", "notes", "review_reason"):
        current = roster_service.clean_value(existing.get(field))
        new = roster_service.clean_value(incoming.get(field))
        if current and current != roster_service.NO_INFO and new and new != roster_service.NO_INFO and new not in current:
            merged[field] = f"{current}\n{new}"
        elif (not new or new == roster_service.NO_INFO) and current:
            merged[field] = current
    for field in (
        "skills_json", "roles_json", "education_json", "work_experience_json", "certifications_json",
        "projects_json", "languages_json", "licenses_json", "professional_links_json",
        "source_documents_json", "evidence_records_json", "review_reasons_json",
    ):
        merged[field] = _merge_json_lists(existing.get(field), incoming.get(field))
    for field in ("resume_structured_json", "linkedin_structured_json", "confidence_by_section_json"):
        merged[field] = _merge_json_objects(existing.get(field), incoming.get(field))
    for field in (
        "canonical_name", "email", "phone", "linkedin_url", "portfolio_url", "github_url", "location", "current_title",
        "current_company", "professional_summary", "personal_biography", "preferred_name",
    ):
        current = roster_service.clean_value(existing.get(field))
        new = roster_service.clean_value(merged.get(field))
        if not new and current:
            merged[field] = existing.get(field)
        elif current and new and roster_service.normalize_name(current) != roster_service.normalize_name(new):
            # Imports add evidence; they do not silently replace a populated,
            # trusted scalar with conflicting directory data.
            merged[field] = existing.get(field)
            if field in roster_service.JOB_FIELDS and field not in roster_service._job_conflict_fields(existing, incoming):
                continue  # The owner already confirmed this other job.
            conflict_fields.append(field)
    if existing.get("review_flag") and not incoming.get("review_flag"):
        merged["review_flag"] = existing.get("review_flag")
    if conflict_fields:
        merged["review_flag"] = "Needs attention"
        reason = "Conflicting import values preserved for review: " + ", ".join(sorted(set(conflict_fields)))
        previous_reason = roster_service.clean_value(existing.get("review_reason"))
        incoming_reason = roster_service.clean_value(incoming.get("review_reason"))
        merged["review_reason"] = "; ".join(
            part for part in (previous_reason, incoming_reason, reason) if part
        )
        merged["review_reasons_json"] = _merge_json_lists(
            merged.get("review_reasons_json"), json.dumps([reason], ensure_ascii=False)
        )
    if _has_info(merged.get("resume_info")) and _has_info(merged.get("linkedin_info")):
        merged["source_type"] = "combined"
    merged["include_status"] = _normalize_include_status(merged.get("include_status"))
    if protected_source_parts:
        merged[PROTECTED_SOURCE_TEXT_FIELD] = "\n\n".join(protected_source_parts)
    return merged


def _name_company_identity(candidate: dict[str, Any]) -> str:
    name = roster_service.normalize_name(candidate.get("canonical_name", ""))
    company = roster_service.normalize_name(candidate.get("current_company", ""))
    return f"{name}|{company}" if name and company else ""


def _candidate_identity_marker(candidate: dict[str, Any]) -> str:
    return roster_service._import_identity_marker(candidate)


def _candidate_identity_conflicts(left: dict[str, Any], right: dict[str, Any]) -> bool:
    return (
        roster_service.normalize_name(left.get("canonical_name", "")) != roster_service.normalize_name(right.get("canonical_name", ""))
        or roster_service._strong_identity_conflicts(left, right)
    )


_IDENTITY_EVIDENCE_FIELDS = (
    "canonical_name", "email", "linkedin_url", "phone", "current_title", "current_company", "portfolio_url", "github_url", "location",
    "skills_json", "education_json", "work_experience_json", "languages_json", "certifications_json",
    "projects_json", "licenses_json", "resume_pdf", "linkedin_pdf", "notes", "professional_summary",
    "source_documents_json", "evidence_records_json", "professional_links_json", "resume_info", "linkedin_info",
)


def _candidate_evidence_marker(candidate: dict[str, Any]) -> str:
    material = {}
    for field in _IDENTITY_EVIDENCE_FIELDS:
        value = candidate.get(field)
        if field in JSON_LIST_FIELDS:
            value = _json_load(value, [])
        elif value == roster_service.NO_INFO:
            continue
        if value:
            material[field] = value
    if not material:
        return ""
    serialized = json.dumps(material, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def _disambiguated_normalized_name(base: str, marker: str) -> str:
    digest = hashlib.sha256(marker.encode("utf-8")).hexdigest()[:12]
    return f"{base} identity {digest}"


def _merge_json_lists(left: Any, right: Any) -> str:
    items: list[Any] = []
    seen: set[str] = set()
    for value in (_json_load(left, []), _json_load(right, [])):
        if not isinstance(value, list):
            continue
        for item in value:
            marker = json.dumps(item, sort_keys=True, ensure_ascii=False)
            if marker not in seen:
                items.append(item)
                seen.add(marker)
    return json.dumps(items, ensure_ascii=False)


def _merge_json_objects(left: Any, right: Any) -> str:
    merged = {}
    for value in (_json_load(left, {}), _json_load(right, {})):
        if isinstance(value, dict):
            merged.update({k: v for k, v in value.items() if v not in ("", [], {}, None)})
    return json.dumps(merged, ensure_ascii=False)


def _json_load(value: Any, default: Any) -> Any:
    if isinstance(value, (dict, list)):
        return value
    try:
        return json.loads(value or "")
    except Exception:
        return default


def _dedupe_json_records(values: list[Any]) -> list[Any]:
    result: list[Any] = []
    seen: set[str] = set()
    for value in values:
        marker = json.dumps(value, sort_keys=True, ensure_ascii=False, default=str)
        if marker in seen:
            continue
        seen.add(marker)
        result.append(value)
    return result


def _sqlite_update_candidate(tenant_id: str, candidate_id: Any, payload: dict[str, Any]) -> bool:
    allowed = _prepare_candidate_payload({k: v for k, v in payload.items() if k in CANDIDATE_FIELDS})
    if not allowed:
        return False
    with db.get_conn() as conn:
        assignments = ", ".join(f"{field}=?" for field in allowed)
        cursor = conn.execute(
            f"UPDATE candidates SET {assignments}, updated_at=? WHERE tenant_id=? AND id=?",
            list(allowed.values()) + [_now(), tenant_id, candidate_id],
        )
        conn.commit()
        return cursor.rowcount == 1


JSON_LIST_FIELDS = {
    "skills_json", "roles_json", "education_json", "work_experience_json", "certifications_json",
    "projects_json", "languages_json", "licenses_json", "professional_links_json",
    "source_documents_json", "evidence_records_json", "review_reasons_json",
}
JSON_OBJECT_FIELDS = {"resume_structured_json", "linkedin_structured_json", "confidence_by_section_json"}


def _prepare_candidate_payload(row: dict[str, Any]) -> dict[str, Any]:
    from imports.processing import clean_name_with_review, clean_user_field, normalize_include_status, normalize_source_type

    payload: dict[str, Any] = {}
    original_name = roster_service.clean_value(row.get("canonical_name"))
    name_review_reason = ""
    for field, value in row.items():
        if field not in CANDIDATE_FIELDS and field not in {"id", "tenant_id", "approved", "created_at", "updated_at"}:
            continue
        if field in JSON_LIST_FIELDS:
            payload[field] = value if isinstance(value, str) else json.dumps(_json_load(value, []), ensure_ascii=False)
        elif field in JSON_OBJECT_FIELDS:
            payload[field] = value if isinstance(value, str) else json.dumps(_json_load(value, {}), ensure_ascii=False)
        elif field == "canonical_name":
            payload[field], name_review_reason = clean_name_with_review(value)
        elif field == "normalized_name":
            payload[field] = roster_service.normalize_name(value)
        elif field == "include_status":
            payload[field] = normalize_include_status(value)
        elif field == "source_type":
            payload[field] = normalize_source_type(value)
        elif field in {"resume_info", "linkedin_info"}:
            payload[field] = clean_user_field(value) or roster_service.NO_INFO
        elif field in {"notes", "review_reason", "professional_summary", "current_title", "current_company", "location", "preferred_name"}:
            payload[field] = clean_user_field(value)
        else:
            payload[field] = roster_service.clean_value(value)
    if original_name and not payload.get("canonical_name"):
        payload["canonical_name"] = original_name
        name_review_reason = "Name cleanup could not parse the accepted value; original name was preserved"
    if name_review_reason:
        payload["review_flag"] = "Needs attention"
        existing_reason = roster_service.clean_value(payload.get("review_reason"))
        if name_review_reason not in existing_reason:
            payload["review_reason"] = "; ".join(
                part for part in (existing_reason, name_review_reason) if part
            )
    if payload.get("canonical_name") and not payload.get("normalized_name"):
        payload["normalized_name"] = roster_service.normalize_name(payload["canonical_name"])
    if "include_status" in payload:
        payload["include_status"] = _normalize_include_status(payload.get("include_status"))
    if "source_type" in payload:
        payload["source_type"] = _normalize_source_type(payload.get("source_type"))
    if _has_info(payload.get("resume_info")) and _has_info(payload.get("linkedin_info")):
        payload["source_type"] = "combined"
    return payload


def _normalize_include_status(value: Any) -> str:
    from imports.processing import normalize_include_status

    return normalize_include_status(value)


def _normalize_source_type(value: Any) -> str:
    from imports.processing import normalize_source_type

    return normalize_source_type(value)


def _has_info(value: Any) -> bool:
    text = roster_service.clean_value(value)
    return bool(text and text != roster_service.NO_INFO)

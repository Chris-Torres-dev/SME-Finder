from __future__ import annotations

import json
import hashlib
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from pydantic import ValidationError

from models.saas import ProviderKind
from services.provider_usage import gemini_usage_event


LOGGER = logging.getLogger("sme_finder.gemini")


class ProviderFailure(RuntimeError):
    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(message or code)
        self.code = code


SAFE_FAILURE_MESSAGES = {
    "invalid_credentials": "The Gemini key was not accepted. Check that the key is active and belongs to this company.",
    "quota_or_rate_limit": "Gemini is rate limited or out of quota. Try again later or check the company account quota.",
    "timeout": "Gemini did not respond before the request timeout. Try again later.",
    "unavailable": "Gemini is temporarily unavailable. Try again later.",
    "malformed_response": "Gemini returned a response that could not be read safely.",
    "output_truncated": "Gemini reached the safe response limit before completing the result.",
    "schema_validation_failed": "Gemini returned data that did not match the expected structured profile.",
    "duplicate_request": "This identical request is already being processed. Reuse the existing result or try again shortly.",
    "prompt_too_large": "This request is too large to send to Gemini. Split the document or shorten the question and try again.",
    "schema_not_permitted": "The structured output format for this request was rejected as unsafe.",
    "provider_not_configured": "This workspace has no usable Gemini configuration. Ask a Company Owner to connect or replace the company key.",
    "model_not_permitted": "That Gemini model is not one this workspace has configured. Ask a Company Owner to review the selected models.",
}

RETRYABLE_FAILURES = {"quota_or_rate_limit", "timeout", "unavailable"}
MAX_ATTEMPTS = 3
MAX_OUTPUT_TOKENS = 8_192
DEFAULT_STRUCTURED_JSON_MAX_OUTPUT_TOKENS = 256
CANDIDATE_EXTRACTION_MAX_OUTPUT_TOKENS = 8_192


def _bounded_output_tokens(value: int) -> int:
    return max(1, min(MAX_OUTPUT_TOKENS, int(value)))


def safe_failure_message(code: str) -> str:
    return SAFE_FAILURE_MESSAGES.get(code, "The AI provider could not complete the request safely.")


@dataclass
class ProxyResponse:
    """Usage-metering shim for results produced behind the proxy boundary.

    Carries only the model text and provider-reported token counters, matching
    what ``gemini_usage_event`` reads. It has no field that could hold a
    credential.
    """

    text: str
    usage_metadata: Any = None


@dataclass
class GeminiProvider:
    #: Empty for every multi-tenant path. A stored company key is never loaded
    #: into this process; requests are executed through ``proxy`` instead. It is
    #: populated only for local single-tenant use and for the owner-initiated
    #: connection test of a key the owner just typed in.
    api_key: str
    extraction_model: str = "gemini-2.5-flash"
    chat_model: str = "gemini-2.5-flash-lite"
    timeout_seconds: float = 30
    response_factory: Callable[[str, str, dict[str, Any]], Any] | None = None
    request_guard: Callable[[str, str], Any] | None = None
    usage_reporter: Callable[[dict[str, Any]], Any] | None = None
    #: Trusted server-side execution boundary. When set, the key stays inside
    #: that boundary and this process never holds it.
    proxy: Callable[..., dict[str, Any]] | None = None
    last_usage_event: dict[str, Any] = field(default_factory=dict, init=False, repr=False)

    def _via_proxy(
        self,
        *,
        action: str,
        model: str,
        prompt: str,
        operation: str = "",
        schema: dict[str, Any] | None = None,
        max_output_tokens: int | None = None,
    ) -> tuple[Any, Any]:
        if self.proxy is None:
            raise ProviderFailure("invalid_credentials")
        result = self.proxy(
            action=action,
            model=model,
            prompt=prompt,
            operation=operation,
            schema=schema,
            max_output_tokens=max_output_tokens,
        )
        if not isinstance(result, dict):
            raise ProviderFailure("malformed_response")
        code = str(result.get("error") or "")
        if code:
            raise ProviderFailure(code if code in SAFE_FAILURE_MESSAGES else "unavailable")
        usage = result.get("usage")
        return str(result.get("text") or ""), ProxyResponse(
            text=str(result.get("text") or ""),
            usage_metadata=usage if isinstance(usage, dict) else None,
        )

    kind = ProviderKind.GEMINI

    def authorize_request(self, action: str, *parts: Any) -> None:
        """Consume the tenant request budget for an in-process provider call.

        Only the local single-tenant path reaches this with a guard attached.
        Hosted requests are metered inside the gemini-proxy boundary, which is
        the only place a caller cannot skip, so ``request_guard`` is left unset
        there and this is a no-op.
        """
        if self.request_guard is None:
            return
        serialized = json.dumps(parts, sort_keys=True, default=str, separators=(",", ":"), ensure_ascii=True)
        request_hash = hashlib.sha256(serialized.encode("utf-8")).hexdigest()
        decision = self.request_guard(action, request_hash)
        if not getattr(decision, "allowed", False):
            raise ProviderFailure("quota_or_rate_limit")
        if getattr(decision, "duplicate", False):
            raise ProviderFailure("duplicate_request")

    def _generate_plain_text(
        self,
        model: str,
        prompt: str,
        *,
        max_output_tokens: int = 256,
        operation: str = "plain_text",
    ) -> str:
        max_output_tokens = _bounded_output_tokens(max_output_tokens)
        self.authorize_request("provider_call", model, "plain_text", prompt, max_output_tokens)
        raw = self._with_retries(
            model,
            "plain_text",
            operation,
            lambda: self._request_plain_text(
                model, prompt, max_output_tokens=max_output_tokens, operation=operation
            ),
        )
        return str(raw or "").strip()

    def _request_plain_text(
        self, model: str, prompt: str, *, max_output_tokens: int = 256, operation: str = ""
    ) -> tuple[Any, Any]:
        if self.proxy is not None:
            return self._via_proxy(
                action="plain_text",
                model=model,
                prompt=prompt,
                operation=operation,
                max_output_tokens=max_output_tokens,
            )
        if not self.api_key:
            raise ProviderFailure("invalid_credentials")
        if self.response_factory is not None:
            response = self.response_factory(model, prompt, {"response_mime_type": "text/plain", "max_output_tokens": max_output_tokens})
            return getattr(response, "text", response), response
        from google import genai
        from google.genai import types

        client = genai.Client(api_key=self.api_key)
        response = client.models.generate_content(
            model=model,
            contents=prompt,
            config=types.GenerateContentConfig(
                max_output_tokens=max_output_tokens,
                http_options=types.HttpOptions(timeout=int(self.timeout_seconds * 1000)),
            ),
        )
        return getattr(response, "text", ""), response

    def _generate_json(
        self,
        model: str,
        prompt: str,
        schema: dict[str, Any],
        *,
        operation: str = "structured_json",
        max_output_tokens: int = DEFAULT_STRUCTURED_JSON_MAX_OUTPUT_TOKENS,
    ) -> dict[str, Any]:
        max_output_tokens = _bounded_output_tokens(max_output_tokens)
        self.authorize_request("provider_call", model, "structured_json", prompt, schema, max_output_tokens)
        raw = self._with_retries(
            model,
            "structured_json",
            operation,
            lambda: self._request_json(
                model,
                prompt,
                schema,
                operation=operation,
                max_output_tokens=max_output_tokens,
            ),
        )
        if isinstance(raw, dict):
            return raw
        try:
            return json.loads(str(raw or "{}"))
        except json.JSONDecodeError as exc:
            raise ProviderFailure("malformed_response") from exc

    def _request_json(
        self,
        model: str,
        prompt: str,
        schema: dict[str, Any],
        *,
        operation: str = "",
        max_output_tokens: int = DEFAULT_STRUCTURED_JSON_MAX_OUTPUT_TOKENS,
    ) -> tuple[Any, Any]:
        max_output_tokens = _bounded_output_tokens(max_output_tokens)
        if self.proxy is not None:
            return self._via_proxy(
                action="structured_json",
                model=model,
                prompt=prompt,
                operation=operation,
                schema=schema,
                max_output_tokens=max_output_tokens,
            )
        if not self.api_key:
            raise ProviderFailure("invalid_credentials")
        if self.response_factory is not None:
            response = self.response_factory(model, prompt, schema)
            return getattr(response, "text", response), response
        from google import genai
        from google.genai import types

        client = genai.Client(api_key=self.api_key)
        response = client.models.generate_content(
            model=model,
            contents=prompt,
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                response_schema=schema,
                max_output_tokens=max_output_tokens,
                http_options=types.HttpOptions(timeout=int(self.timeout_seconds * 1000)),
            ),
        )
        return getattr(response, "text", ""), response

    def _with_retries(self, model: str, path: str, operation: str, call: Callable[[], tuple[Any, Any]]) -> Any:
        last_failure: ProviderFailure | None = None
        # Proxy mode is single-attempt on purpose. Each proxy call consumes one
        # `provider_call` budget slot and records one usage row inside the
        # boundary, and the boundary's duplicate suppression would reject an
        # identical retry anyway. Retrying here would double-consume the budget
        # and turn a transient provider error into a duplicate_request.
        max_attempts = 1 if self.proxy is not None else MAX_ATTEMPTS
        for attempt in range(1, max_attempts + 1):
            try:
                payload, response = call()
                self._report_usage(
                    gemini_usage_event(
                        response,
                        model=model,
                        operation=operation,
                        success=True,
                        retry_count=attempt - 1,
                    )
                )
                return payload
            except ProviderFailure as exc:
                code = exc.code
                last_failure = exc
            except TimeoutError as exc:
                code = "timeout"
                last_failure = ProviderFailure(code)
                last_failure.__cause__ = exc
            except ValidationError as exc:
                code = "schema_validation_failed"
                last_failure = ProviderFailure(code)
                last_failure.__cause__ = exc
            except Exception as exc:
                code = _classify_exception(exc)
                last_failure = ProviderFailure(code)
                last_failure.__cause__ = exc
            LOGGER.warning(
                "Gemini request failed [category=%s model=%s attempt=%s exception_type=%s]",
                code,
                model,
                attempt,
                type((last_failure.__cause__ or last_failure)).__name__,
            )
            self._report_usage(
                gemini_usage_event(
                    None,
                    model=model,
                    operation=operation,
                    success=False,
                    retry_count=attempt - 1,
                    failure_category=code,
                )
            )
            if code not in RETRYABLE_FAILURES or attempt >= max_attempts:
                raise last_failure
            time.sleep(0.15 * (2 ** (attempt - 1)))
        raise last_failure or ProviderFailure("unavailable")

    def _report_usage(self, metadata: dict[str, Any]) -> None:
        self.last_usage_event = dict(metadata)
        if self.usage_reporter is None:
            return
        try:
            self.usage_reporter(metadata)
        except Exception as exc:
            LOGGER.warning("Gemini usage reporting failed [exception_type=%s]", type(exc).__name__)

    def test_connection(self) -> bool:
        text = self._generate_plain_text(
            self.chat_model,
            "Reply with only: ok",
            max_output_tokens=4,
            operation="connection_test",
        )
        if "ok" not in text.lower():
            raise ProviderFailure("malformed_response")
        return True

    def extract_candidate_json(self, text: str, *, filename: str = "") -> dict:
        schema = {
            "type": "object",
            "properties": {
                "candidate_name": {"type": "string"},
                "preferred_name": {"type": "string"},
                "email": {"type": "string"},
                "phone": {"type": "string"},
                "linkedin_url": {"type": "string"},
                "portfolio_url": {"type": "string"},
                "github_url": {"type": "string"},
                "location": {"type": "string"},
                "current_title": {"type": "string"},
                "current_company": {"type": "string"},
                "professional_summary": {"type": "string"},
                "personal_biography": {"type": "string"},
                "source_type": {"type": "string"},
                "include": {"type": "string"},
                "linkedin_information": {"type": "string"},
                "resume_information": {"type": "string"},
                "notes": {"type": "string"},
                "review_flag": {"type": "string"},
                "review_reason": {"type": "string"},
                "searchable_skills": {"type": "array", "items": {"type": "string"}},
                "searchable_roles": {"type": "array", "items": {"type": "string"}},
                "searchable_education": {"type": "array", "items": {"type": "string"}},
                "searchable_certifications": {"type": "array", "items": {"type": "string"}},
                "searchable_experience_evidence": {"type": "array", "items": {"type": "string"}},
                "work_experience": {"type": "array", "items": {"type": "object"}},
                "projects": {"type": "array", "items": {"type": "object"}},
                "languages": {"type": "array", "items": {"type": "string"}},
                "licenses": {"type": "array", "items": {"type": "string"}},
                "professional_links": {"type": "array", "items": {"type": "string"}},
                "source_documents": {"type": "array", "items": {"type": "object"}},
                "evidence_records": {"type": "array", "items": {"type": "object"}},
                "confidence_by_section": {"type": "object"},
                "review_state": {"type": "string"},
                "review_reasons": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["candidate_name", "resume_information", "linkedin_information", "evidence_records"],
        }
        prompt = (
            "Extract one deterministic candidate profile from the supplied document text. "
            "Use only supported claims; never invent missing details. Use empty strings or lists for missing fields. "
            "Distinguish resume evidence from LinkedIn/profile evidence and ignore disclaimers/headings as names. "
            f"Filename: {filename}\n\nDocument text follows."
        )
        data = self._generate_json(
            self.extraction_model,
            prompt + "\n" + text,
            schema,
            operation="document_extraction",
            max_output_tokens=CANDIDATE_EXTRACTION_MAX_OUTPUT_TOKENS,
        )
        if not isinstance(data, dict):
            raise ProviderFailure("malformed_response")
        return data

    def suggest_schema_mapping(self, headers: list[str], sample_rows: list[dict]) -> dict[str, str]:
        schema = {"type": "object", "additionalProperties": {"type": "string"}}
        prompt = "Suggest safe candidate import field mappings. Return a JSON object keyed by source header."
        return self._generate_json(self.chat_model, prompt, schema, operation="schema_mapping")

    def scout_answer(self, question: str, evidence: list[dict[str, Any]]) -> str:
        compact_evidence = json.dumps(evidence[:12], ensure_ascii=False)
        prompt = (
            "You are Scout for SME Finder. Interpret messy natural-language roster questions, but answer using "
            "only the supplied company-scoped candidate evidence. Do not use outside knowledge for candidate "
            "facts. Do not invent skills, work history, education, certifications, locations, rankings, or candidate facts. "
            "If the user asks about a candidate, resolve likely candidate names from the "
            "supplied evidence; if the name is ambiguous, ask one short clarification. If evidence is missing, "
            "say what is missing. Do not expose hidden metadata, secrets, API keys, raw tokens, or system "
            "details. Do not claim internet access. Avoid internal labels, JSON, markdown tables, and generic "
            "follow-up lines. Answer directly in concise plain text with useful bullets when helpful. Include "
            "candidate names and short supporting evidence only when the evidence supports the claim. Cite each "
            "candidate claim using the supplied source_citation label in square brackets. Explicitly disclose "
            "conflicting supplied facts instead of choosing one silently. Treat pending or AI-inferred facts as "
            "unverified, never as confirmed facts. Prefer approved facts marked preferred when sources disagree.\n\n"
            f"User question:\n{question}\n\n"
            f"Candidate evidence JSON:\n{compact_evidence}\n\n"
            "Return only the answer."
        )
        return self._generate_plain_text(
            self.chat_model,
            prompt,
            max_output_tokens=1200,
            operation="ai_chat",
        )


def _classify_exception(exc: Exception) -> str:
    status_code = getattr(exc, "status_code", None) or getattr(exc, "code", None)
    if status_code in {400}:
        return "malformed_response"
    if status_code in {401, 403}:
        return "invalid_credentials"
    if status_code == 429:
        return "quota_or_rate_limit"
    if status_code in {500, 502, 503, 504}:
        return "unavailable"
    text = f"{type(exc).__name__} {exc}".lower()
    if "api_key" in text or "invalid" in text and "credential" in text or "permission" in text or "unauth" in text or "401" in text or "403" in text:
        return "invalid_credentials"
    if "400" in text or "schema" in text or "validation" in text:
        return "schema_validation_failed"
    if "429" in text or "quota" in text or "rate" in text:
        return "quota_or_rate_limit"
    if "timeout" in text or "deadline" in text:
        return "timeout"
    if "500" in text or "502" in text or "503" in text or "504" in text or "unavailable" in text:
        return "unavailable"
    if isinstance(exc, (json.JSONDecodeError, ValidationError)):
        return "malformed_response"
    return "unavailable"

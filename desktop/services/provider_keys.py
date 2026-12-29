from __future__ import annotations

import base64
import hashlib
import re
import secrets
from dataclasses import dataclass, field
from datetime import UTC, datetime

from cryptography.fernet import Fernet

from environment_compat import preferred_environment_value
from models.saas import CompanyRole, ProviderKind, TenantContext, UserIdentity
from providers.base import ProviderConfig


def _fernet_from_secret(secret: str) -> Fernet:
    digest = hashlib.sha256(secret.encode("utf-8")).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def default_key_secret() -> str:
    return preferred_environment_value(
        "SME_PROVIDER_KEY_ENCRYPTION_SECRET",
        "SMI_PROVIDER_KEY_ENCRYPTION_SECRET",
    ) or secrets.token_urlsafe(48)


@dataclass
class ProviderKeyRecord:
    company_id: str
    provider: ProviderKind
    model: str = ""
    base_url: str = ""
    encrypted_key: str = ""
    extraction_model: str = "gemini-2.5-flash"
    chat_model: str = "gemini-2.5-flash-lite"
    key_last4: str = ""
    last_tested_at: str = ""
    last_test_status: str = ""
    last_error_code: str = ""

    @property
    def configured(self) -> bool:
        return self.provider == ProviderKind.NONE or bool(self.encrypted_key)

    def public_config(self) -> ProviderConfig:
        return ProviderConfig(
            provider=self.provider,
            model=self.model,
            base_url=self.base_url,
            configured=self.configured,
            extraction_model=self.extraction_model,
            chat_model=self.chat_model,
            key_last4=self.key_last4,
            last_tested_at=self.last_tested_at,
            last_test_status=self.last_test_status,
            last_error_code=self.last_error_code,
        )


@dataclass
class ProviderKeyStore:
    encryption_secret: str = field(default_factory=default_key_secret)
    records: dict[str, ProviderKeyRecord] = field(default_factory=dict)

    def save(
        self,
        company_id: str,
        provider: ProviderKind,
        *,
        api_key: str = "",
        model: str = "",
        base_url: str = "",
        extraction_model: str = "gemini-2.5-flash",
        chat_model: str = "gemini-2.5-flash-lite",
        last_test_status: str = "untested",
        last_error_code: str = "",
    ) -> ProviderConfig:
        if provider != ProviderKind.NONE and not api_key:
            raise ValueError("A provider API key is required.")
        encrypted = ""
        if api_key:
            encrypted = _fernet_from_secret(self.encryption_secret).encrypt(api_key.encode("utf-8")).decode("ascii")
        record = ProviderKeyRecord(
            company_id=company_id,
            provider=provider,
            model=model,
            base_url=base_url,
            encrypted_key=encrypted,
            extraction_model=extraction_model,
            chat_model=chat_model,
            key_last4=(api_key or "")[-4:],
            last_tested_at=datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z") if last_test_status else "",
            last_test_status=last_test_status,
            last_error_code=last_error_code,
        )
        self.records[company_id] = record
        return record.public_config()

    def remove(self, company_id: str) -> None:
        self.records.pop(company_id, None)

    def public_config(self, company_id: str) -> ProviderConfig:
        record = self.records.get(company_id)
        if record is None:
            return ProviderConfig()
        return record.public_config()

    def has_key(self, company_id: str) -> bool:
        record = self.records.get(company_id)
        return bool(record and record.encrypted_key)

    def decrypt_for_runtime(self, company_id: str) -> str:
        record = self.records.get(company_id)
        if not record or not record.encrypted_key:
            return ""
        return _fernet_from_secret(self.encryption_secret).decrypt(record.encrypted_key.encode("ascii")).decode("utf-8")


ALLOWED_GEMINI_MODELS = ("gemini-2.5-flash", "gemini-2.5-flash-lite", "gemini-2.5-pro")
GEMINI_MODEL_DESCRIPTIONS = {
    "gemini-2.5-flash": "Recommended default: balanced speed, quality, and cost.",
    "gemini-2.5-flash-lite": "Faster/cheaper: best for lightweight Scout chat and quick tests.",
    "gemini-2.5-pro": "Stronger/slower: best for harder reasoning and richer synthesis.",
}
GEMINI_MODEL_LABELS = {
    "gemini-2.5-flash": "Flash",
    "gemini-2.5-flash-lite": "Flash-Lite",
    "gemini-2.5-pro": "Pro",
}
OPENAI_MODEL_LABELS: dict[str, str] = {}
ANTHROPIC_MODEL_LABELS = {
    "claude-sonnet-5": "Sonnet",
    "claude-haiku-4-5": "Haiku",
    "claude-opus-4-8": "Opus",
}
CUSTOM_GEMINI_MODEL_RE = re.compile(r"^gemini-[A-Za-z0-9][A-Za-z0-9.-]{1,62}$")


def can_manage_company_ai(context: TenantContext, user: UserIdentity | None = None) -> bool:
    return context.role == CompanyRole.OWNER and not context.support_access


def validate_gemini_model(value: str) -> str:
    model = (value or "").strip()
    if model in ALLOWED_GEMINI_MODELS:
        return model
    if not CUSTOM_GEMINI_MODEL_RE.fullmatch(model):
        raise ValueError("Use a Gemini model id such as gemini-2.5-flash. URLs, headers, query strings, and shell content are not allowed.")
    if any(marker in model for marker in ("://", "/", "?", "&", "=", "$", "`", ";", "\\", "\n", "\r", "{", "}")):
        raise ValueError("Use only a Gemini model identifier, not a URL or command.")
    return model


def assert_can_manage_company_ai(context: TenantContext, user: UserIdentity | None = None) -> None:
    if not can_manage_company_ai(context, user):
        raise PermissionError("Only a company owner outside support access can manage company AI credentials.")

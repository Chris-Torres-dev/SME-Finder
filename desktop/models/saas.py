from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any


PLATFORM_OWNER_EMAIL = "christopher.torres2132@gmail.com"


class CompanyStatus(StrEnum):
    PENDING = "pending"
    ACTIVE = "active"
    SUSPENDED = "suspended"
    ARCHIVED = "archived"


class CompanyRole(StrEnum):
    PLATFORM_OWNER = "platform_owner"
    COMPANY_OWNER = "company_owner"
    MEMBER = "member"
    OWNER = "company_owner"


LEGACY_COMPANY_ROLE_MAP = {
    "owner": CompanyRole.COMPANY_OWNER,
    "admin": CompanyRole.COMPANY_OWNER,
    "manager": CompanyRole.COMPANY_OWNER,
    "user": CompanyRole.MEMBER,
    "viewer": CompanyRole.MEMBER,
}


def parse_company_role(value: Any) -> CompanyRole:
    normalized = str(value or "").strip().lower()
    legacy_role = LEGACY_COMPANY_ROLE_MAP.get(normalized)
    if legacy_role is not None:
        return legacy_role
    return CompanyRole(normalized)


class ProviderKind(StrEnum):
    NONE = "none"
    GEMINI = "gemini"
    OPENAI = "openai"
    ANTHROPIC = "anthropic"
    CUSTOM_OPENAI = "custom_openai"


class ReviewState(StrEnum):
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"
    NEEDS_ATTENTION = "needs_attention"
    DUPLICATE_REVIEW = "duplicate_review"


@dataclass(frozen=True)
class UserIdentity:
    user_id: str
    email: str
    display_name: str = ""
    actual_role: CompanyRole | None = None
    app_status: str = "active"

    @property
    def normalized_email(self) -> str:
        return normalize_email(self.email)

    @property
    def is_platform_owner(self) -> bool:
        return self.is_active and (
            self.actual_role == CompanyRole.PLATFORM_OWNER or self.normalized_email == PLATFORM_OWNER_EMAIL
        )

    @property
    def is_active(self) -> bool:
        return str(self.app_status or "active").strip().lower() == "active"


@dataclass(frozen=True)
class Company:
    id: str
    name: str
    slug: str
    status: CompanyStatus = CompanyStatus.ACTIVE
    joining_enabled: bool = True
    branding: dict[str, Any] = field(default_factory=dict)
    settings: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class Membership:
    company_id: str
    user_id: str
    role: CompanyRole
    status: str = "active"


@dataclass(frozen=True)
class CompanyMember:
    company_id: str
    user_id: str
    email: str = ""
    role: CompanyRole | None = None
    status: str = ""
    created_at: str = ""
    updated_at: str = ""


@dataclass(frozen=True)
class CompanyInvitation:
    id: str
    company_id: str
    normalized_email: str
    status: str = "pending"
    role: CompanyRole = CompanyRole.MEMBER
    expires_at: str = ""
    created_at: str = ""
    accepted_at: str = ""


@dataclass(frozen=True)
class TenantContext:
    company: Company
    role: CompanyRole | None
    support_access: bool = False

    @property
    def tenant_id(self) -> str:
        return self.company.id

    @property
    def slug(self) -> str:
        return self.company.slug

    @property
    def can_manage_company(self) -> bool:
        return self.role == CompanyRole.COMPANY_OWNER

    @property
    def real_role(self) -> CompanyRole:
        if self.role == CompanyRole.COMPANY_OWNER:
            return CompanyRole.COMPANY_OWNER
        return CompanyRole.MEMBER


def normalize_email(email: str) -> str:
    return " ".join((email or "").strip().lower().split())


def normalize_slug(value: str) -> str:
    text = (value or "").strip().lower()
    cleaned = []
    previous_dash = False
    for char in text:
        if char.isalnum():
            cleaned.append(char)
            previous_dash = False
        elif not previous_dash:
            cleaned.append("-")
            previous_dash = True
    return "".join(cleaned).strip("-")

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import hashlib
import logging
import secrets
import uuid
from typing import Any, Protocol

from models.saas import Company, CompanyInvitation, CompanyMember, CompanyRole, CompanyStatus, Membership, UserIdentity, normalize_email, normalize_slug, parse_company_role
from security.join_codes import JoinAttemptLimiter, hash_join_code, verify_join_code
from security.redaction import scrub_metadata
from services.audit import AuditEvent
from services.audit import AuditLogger
import supabase_client


logger = logging.getLogger(__name__)


# The single authorized target and the single hard-rejected company for the
# atomic candidate-data reset (Part 7 / Part 8). These mirror the literal
# constants hard-coded inside the SECURITY DEFINER SQL function
# (migrations/202607280001_atomic_company_candidate_reset.sql) -- the
# repository-level check here is a UI-facing convenience, not the
# authoritative guard; the database re-derives and enforces the same
# allowlist regardless of what this layer does.
DEMO_RESET_TARGET_COMPANY_ID = "11111111-1111-4111-8111-111111111111"
DEMO_RESET_PROTECTED_COMPANY_ID = "22222222-2222-4222-8222-222222222222"

CANDIDATE_RESET_COUNT_KEYS = (
    "candidates",
    "candidate_evidence",
    "import_batches",
    "enrichment_jobs",
    "enrichment_job_items",
    "duplicate_candidates",
    "profile_sources",
    "profile_source_contents",
    "extracted_facts",
    "import_jobs",
    "import_items",
)


class MembershipRoleReviewRequired(RuntimeError):
    """Raised when a stored company membership role is not safe to use."""


def _parse_membership_role(value: Any) -> CompanyRole:
    try:
        role = parse_company_role(value)
    except (TypeError, ValueError) as exc:
        logger.warning("Workspace membership role requires administrator review.")
        raise MembershipRoleReviewRequired("Your workspace membership needs administrator review.") from exc
    if role == CompanyRole.PLATFORM_OWNER:
        logger.warning("Workspace membership role requires administrator review.")
        raise MembershipRoleReviewRequired("Your workspace membership needs administrator review.")
    return role


def _optional_membership_role(value: Any) -> CompanyRole | None:
    try:
        return _parse_membership_role(value)
    except MembershipRoleReviewRequired:
        return None


@dataclass
class JoinResult:
    ok: bool
    message: str
    company: Company | None = None


class CompanyRepository(Protocol):
    audit: Any

    def list_for_user(self, user: UserIdentity) -> list[Company]: ...
    def memberships_for_user(self, user: UserIdentity) -> list[Membership]: ...
    def members_for_company(self, user: UserIdentity, company_id: str) -> list[CompanyMember]: ...
    def role_for(self, user: UserIdentity, company_id: str) -> CompanyRole | None: ...
    def get(self, company_id: str) -> Company | None: ...
    def find_by_slug_or_name(self, value: str) -> Company | None: ...
    def create_company(self, user: UserIdentity, name: str, slug: str, *, status: CompanyStatus = CompanyStatus.ACTIVE) -> Company: ...
    def set_status(self, user: UserIdentity, company_id: str, status: CompanyStatus) -> None: ...
    def owners_for_company(self, user: UserIdentity, company_id: str) -> list[Membership]: ...
    def identity_labels(self, user: UserIdentity, user_ids: list[str]) -> dict[str, str]: ...
    def set_owner(self, user: UserIdentity, company_id: str, owner: UserIdentity) -> None: ...
    def rotate_join_code(self, user: UserIdentity, company_id: str, plaintext_code: str) -> None: ...
    def disable_join_code(self, user: UserIdentity, company_id: str) -> None: ...
    def join_code_status(self, user: UserIdentity, company_id: str) -> dict[str, str | bool]: ...
    def join_company(self, user: UserIdentity, company_lookup: str, plaintext_code: str) -> JoinResult: ...
    def record_platform_support_access(self, user: UserIdentity, company_id: str, reason: str = "support") -> None: ...
    def list_invitations(self, user: UserIdentity, company_id: str) -> list[CompanyInvitation]: ...
    def create_invitation(self, user: UserIdentity, company_id: str, email: str) -> tuple[CompanyInvitation, str]: ...
    def resend_invitation(self, user: UserIdentity, company_id: str, invitation_id: str) -> tuple[CompanyInvitation, str]: ...
    def revoke_invitation(self, user: UserIdentity, company_id: str, invitation_id: str) -> None: ...
    def accept_invitation(self, user: UserIdentity, plaintext_token: str) -> JoinResult: ...
    def remove_member(self, user: UserIdentity, company_id: str, target_user_id: str) -> None: ...
    def deactivate_membership(self, user: UserIdentity, company_id: str, target_user_id: str, reason: str) -> dict[str, Any]: ...
    def list_user_accounts(self, user: UserIdentity) -> list[dict[str, Any]]: ...
    def account_deletion_preview(self, user: UserIdentity, target_user_id: str) -> dict[str, Any]: ...
    def deactivate_account(self, user: UserIdentity, target_user_id: str, reason: str) -> dict[str, Any]: ...
    def permanently_delete_account(
        self, user: UserIdentity, target_user_id: str, exact_email: str, reason: str, *, second_confirmation: bool,
    ) -> dict[str, Any]: ...
    def company_deletion_preview(self, user: UserIdentity, company_id: str) -> dict[str, Any]: ...
    def archive_company(self, user: UserIdentity, company_id: str, reason: str) -> dict[str, Any]: ...
    def restore_company(self, user: UserIdentity, company_id: str, reason: str) -> dict[str, Any]: ...
    def permanently_delete_company(
        self, user: UserIdentity, company_id: str, exact_slug: str, reason: str, *, second_confirmation: bool,
    ) -> dict[str, Any]: ...
    def company_candidate_reset_preview(self, user: UserIdentity, company_id: str) -> dict[str, Any]: ...
    def reset_company_candidate_data(
        self, user: UserIdentity, company_id: str, exact_slug: str, reason: str, *,
        first_confirmation: bool, second_confirmation: bool, expected_counts: dict[str, Any] | None = None,
    ) -> dict[str, Any]: ...
    def request_usage_summary(self, user: UserIdentity, company_id: str) -> list[dict[str, Any]]: ...
    def set_request_limit(
        self, user: UserIdentity, company_id: str, action: str, *,
        user_window_limit: int, user_window_seconds: int, user_daily_limit: int,
        company_minute_limit: int, company_hour_limit: int, company_daily_limit: int,
        enabled: bool = True,
    ) -> None: ...


@dataclass
class InMemoryCompanyRepository:
    companies: dict[str, Company] = field(default_factory=dict)
    memberships: list[Membership] = field(default_factory=list)
    join_hashes: dict[str, str] = field(default_factory=dict)
    audit: AuditLogger = field(default_factory=AuditLogger)
    limiter: JoinAttemptLimiter = field(default_factory=JoinAttemptLimiter)
    users: dict[str, UserIdentity] = field(default_factory=dict)
    invitations: dict[str, tuple[CompanyInvitation, str]] = field(default_factory=dict)
    request_limits: dict[tuple[str, str], dict[str, Any]] = field(default_factory=dict)
    account_statuses: dict[str, str] = field(default_factory=dict)
    # company_id -> {table_name: row_count}, a simplified in-memory stand-in
    # for the eleven candidate-related tables the real reset RPC touches.
    candidate_data_counts: dict[str, dict[str, int]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.companies:
            demo_organization = Company(id="demo_organization", name="Demo Organization", slug="demo_organization", status=CompanyStatus.ACTIVE)
            self.companies[demo_organization.id] = demo_organization

    def list_for_user(self, user: UserIdentity) -> list[Company]:
        if user.is_platform_owner:
            return sorted(self.companies.values(), key=lambda c: c.name.lower())
        ids = {m.company_id for m in self.memberships if m.user_id == user.user_id and m.status == "active"}
        return sorted(
            [self.companies[cid] for cid in ids if cid in self.companies and self.companies[cid].status != CompanyStatus.ARCHIVED],
            key=lambda c: c.name.lower(),
        )

    def memberships_for_user(self, user: UserIdentity) -> list[Membership]:
        return [m for m in self.memberships if m.user_id == user.user_id and m.status == "active"]

    def members_for_company(self, user: UserIdentity, company_id: str) -> list[CompanyMember]:
        if not (user.is_platform_owner or self.role_for(user, company_id) == CompanyRole.COMPANY_OWNER):
            raise PermissionError("Only company owners can inspect company membership.")
        return [
            CompanyMember(
                company_id=membership.company_id,
                user_id=membership.user_id,
                email=self.users.get(membership.user_id, UserIdentity(membership.user_id, "")).email,
                role=membership.role,
                status=membership.status,
            )
            for membership in self.memberships
            if membership.company_id == company_id
        ]

    def role_for(self, user: UserIdentity, company_id: str) -> CompanyRole | None:
        for membership in self.memberships_for_user(user):
            if membership.company_id == company_id:
                return membership.role
        return None

    def get(self, company_id: str) -> Company | None:
        return self.companies.get(company_id)

    def find_by_slug_or_name(self, value: str) -> Company | None:
        key = normalize_slug(value)
        name = " ".join((value or "").strip().lower().split())
        for company in self.companies.values():
            if company.slug == key or company.name.lower() == name:
                return company
        return None

    def create_company(self, user: UserIdentity, name: str, slug: str, *, status: CompanyStatus = CompanyStatus.ACTIVE) -> Company:
        if not user.is_platform_owner:
            raise PermissionError("Only the platform owner can create companies.")
        clean_name = (name or "").strip()
        normalized_slug = normalize_slug(slug or name)
        if not clean_name or not normalized_slug:
            raise ValueError("Company name and slug are required.")
        if any(c.slug == normalized_slug for c in self.companies.values()):
            raise ValueError("Company slug already exists.")
        company = Company(id=normalized_slug, name=clean_name, slug=normalized_slug, status=status)
        self.companies[company.id] = company
        self.memberships.append(Membership(company.id, user.user_id, CompanyRole.COMPANY_OWNER))
        self.audit.record("create_company", company_id=company.id, actor_user_id=user.user_id, target_type="company", target_id=company.id)
        return company

    def set_status(self, user: UserIdentity, company_id: str, status: CompanyStatus) -> None:
        if not user.is_platform_owner:
            raise PermissionError("Only the platform owner can change company status.")
        company = self.get(company_id)
        if company is None:
            raise ValueError("Company does not exist.")
        self.companies[company_id] = Company(
            id=company.id,
            name=company.name,
            slug=company.slug,
            status=status,
            joining_enabled=company.joining_enabled,
            branding=company.branding,
            settings=company.settings,
        )
        self.audit.record("change_company_status", company_id=company_id, actor_user_id=user.user_id, metadata={"status": status.value})

    def owners_for_company(self, user: UserIdentity, company_id: str) -> list[Membership]:
        if not user.is_platform_owner:
            raise PermissionError("Only the platform owner can inspect company owners.")
        return [
            membership
            for membership in self.memberships
            if membership.company_id == company_id
            and membership.role == CompanyRole.OWNER
            and membership.status == "active"
        ]

    def identity_labels(self, user: UserIdentity, user_ids: list[str]) -> dict[str, str]:
        if not user.is_platform_owner:
            raise PermissionError("Only the platform owner can inspect user identities.")
        return {
            user_id: self.users[user_id].email or self.users[user_id].display_name
            for user_id in user_ids
            if user_id in self.users
        }

    def set_owner(self, user: UserIdentity, company_id: str, owner: UserIdentity) -> None:
        if not user.is_platform_owner:
            raise PermissionError("Only the platform owner can assign company owners.")
        if self.get(company_id) is None:
            raise ValueError("Company does not exist.")
        updated_memberships: list[Membership] = []
        for membership in self.memberships:
            if membership.company_id != company_id:
                updated_memberships.append(membership)
                continue
            if membership.user_id == owner.user_id:
                continue
            if membership.role == CompanyRole.OWNER and membership.status == "active":
                updated_memberships.append(Membership(membership.company_id, membership.user_id, CompanyRole.MEMBER, membership.status))
            else:
                updated_memberships.append(membership)
        self.memberships = updated_memberships
        self.memberships.append(Membership(company_id, owner.user_id, CompanyRole.OWNER))
        self.users[owner.user_id] = owner
        self.audit.record("change_role", company_id=company_id, actor_user_id=user.user_id, target_type="user", target_id=owner.user_id)

    def rotate_join_code(self, user: UserIdentity, company_id: str, plaintext_code: str) -> None:
        if not (user.is_platform_owner or self.role_for(user, company_id) == CompanyRole.OWNER):
            raise PermissionError("Only company owners can rotate join codes.")
        if self.get(company_id) is None:
            raise ValueError("Company does not exist.")
        if not (plaintext_code or "").strip():
            raise ValueError("Join code is required.")
        self.join_hashes[company_id] = hash_join_code(plaintext_code)
        self.audit.record("rotate_join_code", company_id=company_id, actor_user_id=user.user_id, metadata={"join_code": "[provided]"})

    def join_code_status(self, user: UserIdentity, company_id: str) -> dict[str, str | bool]:
        if not (user.is_platform_owner or self.role_for(user, company_id) == CompanyRole.OWNER):
            raise PermissionError("Only company owners can inspect join-code status.")
        return {"configured": bool(self.join_hashes.get(company_id)), "rotated_at": "", "created_at": ""}

    def disable_join_code(self, user: UserIdentity, company_id: str) -> None:
        if not (user.is_platform_owner or self.role_for(user, company_id) == CompanyRole.COMPANY_OWNER):
            raise PermissionError("Only company owners can disable join codes.")
        self.join_hashes.pop(company_id, None)
        self.audit.record("disable_join_code", company_id=company_id, actor_user_id=user.user_id)

    def join_company(self, user: UserIdentity, company_lookup: str, plaintext_code: str) -> JoinResult:
        company = self.find_by_slug_or_name(company_lookup)
        if company is None or company.status != CompanyStatus.ACTIVE or not company.joining_enabled:
            self.audit.record("failed_join_attempt", actor_user_id=user.user_id, metadata={"company": company_lookup, "reason": "unavailable"})
            return JoinResult(False, "Company or code was not accepted.")
        if not self.limiter.allowed(user.user_id, company.id):
            self.audit.record("failed_join_attempt", company_id=company.id, actor_user_id=user.user_id, metadata={"reason": "rate_limited"})
            return JoinResult(False, "Too many attempts. Try again later.", company)
        matching = [
            (index, membership)
            for index, membership in enumerate(self.memberships)
            if membership.company_id == company.id and membership.user_id == user.user_id
        ]
        if any(membership.status == "active" for _, membership in matching):
            return JoinResult(True, "You already belong to this company.", company)
        if not verify_join_code(plaintext_code, self.join_hashes.get(company.id, "")):
            self.limiter.record_failure(user.user_id, company.id)
            self.audit.record("failed_join_attempt", company_id=company.id, actor_user_id=user.user_id, metadata={"reason": "wrong_code"})
            return JoinResult(False, "Company or code was not accepted.", company)
        if matching:
            # A join code only ever grants membership, so a reactivated membership is
            # readmitted as a member rather than keeping its previous role. This mirrors
            # smi_verify_join_code (migration 202607250001); an already-active Company
            # Owner is unaffected because that case returned early above.
            index, _suspended = matching[0]
            self.memberships[index] = Membership(company.id, user.user_id, CompanyRole.MEMBER, "active")
        else:
            self.memberships.append(Membership(company.id, user.user_id, CompanyRole.MEMBER))
        self.audit.record("join_company", company_id=company.id, actor_user_id=user.user_id, target_type="company", target_id=company.id)
        return JoinResult(True, "Joined company.", company)

    def record_platform_support_access(self, user: UserIdentity, company_id: str, reason: str = "support") -> None:
        if not user.is_platform_owner:
            raise PermissionError("Only the platform owner can enter support workspaces.")
        if self.get(company_id) is None:
            raise ValueError("Company does not exist.")
        if not (reason or "").strip():
            raise ValueError("Support reason is required.")
        self.audit.record(
            "enter_support_workspace",
            company_id=company_id,
            actor_user_id=user.user_id,
            target_type="company",
            target_id=company_id,
            metadata={"reason": reason},
        )

    def _require_company_owner(self, user: UserIdentity, company_id: str) -> None:
        if self.role_for(user, company_id) != CompanyRole.COMPANY_OWNER:
            raise PermissionError("Only company owners can manage invitations and members.")

    def list_invitations(self, user: UserIdentity, company_id: str) -> list[CompanyInvitation]:
        self._require_company_owner(user, company_id)
        return sorted(
            [invitation for invitation, _ in self.invitations.values() if invitation.company_id == company_id],
            key=lambda invitation: invitation.created_at,
            reverse=True,
        )

    def create_invitation(self, user: UserIdentity, company_id: str, email: str) -> tuple[CompanyInvitation, str]:
        self._require_company_owner(user, company_id)
        normalized_email = normalize_email(email)
        if not normalized_email or "@" not in normalized_email:
            raise ValueError("Enter a valid email address.")
        token = secrets.token_urlsafe(32)
        invitation = CompanyInvitation(
            id=secrets.token_hex(16),
            company_id=company_id,
            normalized_email=normalized_email,
            status="pending",
            role=CompanyRole.MEMBER,
            expires_at=(datetime.now(timezone.utc) + timedelta(hours=72)).isoformat(),
            created_at=datetime.now(timezone.utc).isoformat(),
        )
        self.invitations[invitation.id] = (invitation, hashlib.sha256(token.encode()).hexdigest())
        self.audit.record(
            "create_company_invitation",
            company_id=company_id,
            actor_user_id=user.user_id,
            target_type="invitation",
            target_id=invitation.id,
            metadata={"role": CompanyRole.MEMBER.value},
        )
        return invitation, token

    def resend_invitation(self, user: UserIdentity, company_id: str, invitation_id: str) -> tuple[CompanyInvitation, str]:
        self._require_company_owner(user, company_id)
        existing = self.invitations.get(invitation_id)
        if existing is None or existing[0].company_id != company_id or existing[0].status == "accepted":
            raise ValueError("Invitation is not available for resend.")
        token = secrets.token_urlsafe(32)
        invitation = CompanyInvitation(
            **{
                **existing[0].__dict__,
                "status": "pending",
                "expires_at": (datetime.now(timezone.utc) + timedelta(hours=72)).isoformat(),
            }
        )
        self.invitations[invitation_id] = (invitation, hashlib.sha256(token.encode()).hexdigest())
        self.audit.record("resend_company_invitation", company_id=company_id, actor_user_id=user.user_id, target_type="invitation", target_id=invitation_id)
        return invitation, token

    def revoke_invitation(self, user: UserIdentity, company_id: str, invitation_id: str) -> None:
        self._require_company_owner(user, company_id)
        existing = self.invitations.get(invitation_id)
        if existing is None or existing[0].company_id != company_id or existing[0].status == "accepted":
            raise ValueError("Invitation cannot be revoked.")
        invitation = CompanyInvitation(**{**existing[0].__dict__, "status": "revoked"})
        self.invitations[invitation_id] = (invitation, existing[1])
        self.audit.record("revoke_company_invitation", company_id=company_id, actor_user_id=user.user_id, target_type="invitation", target_id=invitation_id)

    def accept_invitation(self, user: UserIdentity, plaintext_token: str) -> JoinResult:
        if not self.limiter.allowed(user.user_id, "invitation"):
            return JoinResult(False, "Too many attempts. Try again later.")
        token_hash = hashlib.sha256((plaintext_token or "").encode()).hexdigest()
        now = datetime.now(timezone.utc)
        for invitation_id, (invitation, stored_hash) in list(self.invitations.items()):
            if not secrets.compare_digest(token_hash, stored_hash):
                continue
            if invitation.normalized_email != user.normalized_email or invitation.status != "pending":
                break
            if invitation.expires_at and datetime.fromisoformat(invitation.expires_at) <= now:
                self.invitations[invitation_id] = (CompanyInvitation(**{**invitation.__dict__, "status": "expired"}), stored_hash)
                break
            self.memberships = [m for m in self.memberships if not (m.company_id == invitation.company_id and m.user_id == user.user_id)]
            self.memberships.append(Membership(invitation.company_id, user.user_id, CompanyRole.MEMBER))
            self.invitations[invitation_id] = (
                CompanyInvitation(**{**invitation.__dict__, "status": "accepted", "accepted_at": now.isoformat()}),
                stored_hash,
            )
            company = self.get(invitation.company_id)
            self.audit.record("accept_company_invitation", company_id=invitation.company_id, actor_user_id=user.user_id, target_type="invitation", target_id=invitation_id)
            return JoinResult(bool(company), "Invitation accepted." if company else "Invitation accepted, but the workspace is unavailable.", company)
        self.limiter.record_failure(user.user_id, "invitation")
        return JoinResult(False, "Invitation was not accepted.")

    def remove_member(self, user: UserIdentity, company_id: str, target_user_id: str) -> None:
        if not (user.is_platform_owner or self.role_for(user, company_id) == CompanyRole.COMPANY_OWNER):
            raise PermissionError("Only company owners can remove company memberships.")
        target = next((m for m in self.memberships if m.company_id == company_id and m.user_id == target_user_id and m.status == "active"), None)
        if target is None:
            raise ValueError("Member was not found.")
        if target.role != CompanyRole.MEMBER and not user.is_platform_owner:
            raise PermissionError("Only the platform owner may remove a company owner.")
        if target.role == CompanyRole.COMPANY_OWNER and len(self._active_company_owners(company_id)) <= 1:
            raise ValueError("The final active Company Owner cannot be removed.")
        self.memberships.remove(target)
        self.audit.record("remove_company_member", company_id=company_id, actor_user_id=user.user_id, target_type="user", target_id=target_user_id)

    def _active_company_owners(self, company_id: str) -> list[Membership]:
        return [
            membership for membership in self.memberships
            if membership.company_id == company_id
            and membership.role == CompanyRole.COMPANY_OWNER
            and membership.status == "active"
        ]

    def _assert_platform_account_change(self, user: UserIdentity, target_user_id: str) -> UserIdentity:
        if not user.is_platform_owner:
            raise PermissionError("Only a Platform Owner can manage application accounts.")
        if target_user_id == user.user_id:
            raise PermissionError("The currently signed-in Platform Owner cannot be changed.")
        target = self.users.get(target_user_id)
        if target is None:
            raise ValueError("Account was not found.")
        if target.is_platform_owner:
            active_owners = [
                account for account in self.users.values()
                if account.is_platform_owner and self.account_statuses.get(account.user_id, "active") == "active"
            ]
            if len(active_owners) <= 1:
                raise ValueError("The final active Platform Owner cannot be changed.")
        for membership in self.memberships:
            if membership.user_id != target_user_id or membership.role != CompanyRole.COMPANY_OWNER or membership.status != "active":
                continue
            if len(self._active_company_owners(membership.company_id)) <= 1:
                raise ValueError("An active company cannot be left without an owner.")
        return target

    def deactivate_membership(self, user: UserIdentity, company_id: str, target_user_id: str, reason: str) -> dict[str, Any]:
        if not (reason or "").strip():
            raise ValueError("A reason is required.")
        if not (user.is_platform_owner or self.role_for(user, company_id) == CompanyRole.COMPANY_OWNER):
            raise PermissionError("Only company owners can deactivate company memberships.")
        target = next((m for m in self.memberships if m.company_id == company_id and m.user_id == target_user_id and m.status == "active"), None)
        if target is None:
            raise ValueError("Active membership was not found.")
        if target.role != CompanyRole.MEMBER and not user.is_platform_owner:
            raise PermissionError("Only the Platform Owner may deactivate a Company Owner membership.")
        if target.role == CompanyRole.COMPANY_OWNER and len(self._active_company_owners(company_id)) <= 1:
            raise ValueError("The final active Company Owner cannot be deactivated.")
        self.memberships.remove(target)
        self.memberships.append(Membership(company_id, target_user_id, target.role, "suspended"))
        self.audit.record(
            "deactivate_company_membership", company_id=company_id, actor_user_id=user.user_id,
            target_type="user", target_id=target_user_id, metadata={"reason_present": True},
        )
        return {"ok": True, "affected_memberships": 1}

    def list_user_accounts(self, user: UserIdentity) -> list[dict[str, Any]]:
        if not user.is_platform_owner:
            raise PermissionError("Only a Platform Owner can inspect application accounts.")
        return [
            {
                "user_id": account.user_id,
                "email": account.email,
                "actual_role": (account.actual_role.value if account.actual_role else CompanyRole.MEMBER.value),
                "app_status": self.account_statuses.get(account.user_id, "active"),
                "membership_count": sum(1 for membership in self.memberships if membership.user_id == account.user_id),
            }
            for account in sorted(self.users.values(), key=lambda item: item.normalized_email)
        ]

    def account_deletion_preview(self, user: UserIdentity, target_user_id: str) -> dict[str, Any]:
        if not user.is_platform_owner:
            raise PermissionError("Only a Platform Owner can inspect application accounts.")
        target = self.users.get(target_user_id)
        if target is None:
            raise ValueError("Account was not found.")
        memberships = [
            {"company_id": membership.company_id, "company_name": self.companies.get(membership.company_id, Company("", "Unknown", "")).name,
             "role": membership.role.value, "status": membership.status}
            for membership in self.memberships if membership.user_id == target_user_id
        ]
        return {"user_id": target.user_id, "email": target.email, "app_status": self.account_statuses.get(target.user_id, "active"), "memberships": memberships}

    def deactivate_account(self, user: UserIdentity, target_user_id: str, reason: str) -> dict[str, Any]:
        if not (reason or "").strip():
            raise ValueError("A reason is required.")
        self._assert_platform_account_change(user, target_user_id)
        changed = 0
        updated: list[Membership] = []
        for membership in self.memberships:
            if membership.user_id == target_user_id and membership.status == "active":
                updated.append(Membership(membership.company_id, membership.user_id, membership.role, "suspended"))
                changed += 1
            else:
                updated.append(membership)
        self.memberships = updated
        self.account_statuses[target_user_id] = "deactivated"
        self.audit.record("deactivate_application_account", actor_user_id=user.user_id, target_type="user", target_id=target_user_id, metadata={"reason_present": True, "membership_count": changed})
        return {"ok": True, "affected_memberships": changed, "sessions_revoked": 1}

    def permanently_delete_account(
        self, user: UserIdentity, target_user_id: str, exact_email: str, reason: str, *, second_confirmation: bool,
    ) -> dict[str, Any]:
        target = self._assert_platform_account_change(user, target_user_id)
        if normalize_email(exact_email) != target.normalized_email:
            raise ValueError("Type the exact account email to confirm deletion.")
        if not (reason or "").strip() or not second_confirmation:
            raise ValueError("A reason and second confirmation are required.")
        affected = sum(1 for membership in self.memberships if membership.user_id == target_user_id)
        email_hash = hashlib.sha256(target.normalized_email.encode()).hexdigest()
        self.memberships = [membership for membership in self.memberships if membership.user_id != target_user_id]
        self.users.pop(target_user_id, None)
        self.account_statuses.pop(target_user_id, None)
        self.audit.record("permanently_delete_auth_account", actor_user_id=user.user_id, target_type="deleted_user", target_id=email_hash, metadata={"reason_present": True, "affected_memberships": affected, "email_hash": email_hash})
        return {"ok": True, "affected_memberships": affected, "sessions_revoked": 1, "auth_users_deleted": 1}

    def company_deletion_preview(self, user: UserIdentity, company_id: str) -> dict[str, Any]:
        if not user.is_platform_owner:
            raise PermissionError("Only a Platform Owner can inspect company deletion impact.")
        company = self.get(company_id)
        if company is None:
            raise ValueError("Company does not exist.")
        return {
            "company_id": company.id, "name": company.name, "slug": company.slug, "status": company.status.value,
            "candidates": 0,
            "memberships": sum(1 for membership in self.memberships if membership.company_id == company_id),
            "invitations": sum(1 for invitation, _token_hash in self.invitations.values() if invitation.company_id == company_id),
            "profile_sources": 0, "reviewed_facts": 0, "import_batches": 0, "provider_configurations": 0,
            "request_limits": sum(1 for stored_company, _action in self.request_limits if stored_company == company_id),
            "usage_records": 0,
        }

    def archive_company(self, user: UserIdentity, company_id: str, reason: str) -> dict[str, Any]:
        if not user.is_platform_owner:
            raise PermissionError("Only a Platform Owner can archive companies.")
        if not (reason or "").strip():
            raise ValueError("A reason is required.")
        self.set_status(user, company_id, CompanyStatus.ARCHIVED)
        self.audit.record("archive_company", company_id=company_id, actor_user_id=user.user_id, target_type="company", target_id=company_id, metadata={"reason_present": True})
        return {"ok": True, "status": CompanyStatus.ARCHIVED.value}

    def restore_company(self, user: UserIdentity, company_id: str, reason: str) -> dict[str, Any]:
        if not user.is_platform_owner:
            raise PermissionError("Only a Platform Owner can restore companies.")
        if not (reason or "").strip():
            raise ValueError("A reason is required.")
        self.set_status(user, company_id, CompanyStatus.ACTIVE)
        self.audit.record("restore_company", company_id=company_id, actor_user_id=user.user_id, target_type="company", target_id=company_id, metadata={"reason_present": True})
        return {"ok": True, "status": CompanyStatus.ACTIVE.value}

    def permanently_delete_company(
        self, user: UserIdentity, company_id: str, exact_slug: str, reason: str, *, second_confirmation: bool,
    ) -> dict[str, Any]:
        preview = self.company_deletion_preview(user, company_id)
        company = self.get(company_id)
        if company is None:
            raise ValueError("Company does not exist.")
        if company.status != CompanyStatus.ARCHIVED:
            raise ValueError("Archive the company before permanent deletion.")
        if exact_slug != company.slug or not (reason or "").strip() or not second_confirmation:
            raise ValueError("Exact company slug, deletion reason, and second confirmation are required.")
        self.memberships = [membership for membership in self.memberships if membership.company_id != company_id]
        self.invitations = {key: value for key, value in self.invitations.items() if value[0].company_id != company_id}
        self.request_limits = {key: value for key, value in self.request_limits.items() if key[0] != company_id}
        self.companies.pop(company_id, None)
        self.audit.record(
            "permanently_delete_company",
            actor_user_id=user.user_id,
            target_type="deleted_company",
            target_id=hashlib.sha256(company.slug.encode()).hexdigest(),
            metadata={"reason_present": True, "counts": {key: value for key, value in preview.items() if isinstance(value, int)}},
        )
        return {"ok": True, **{key: value for key, value in preview.items() if isinstance(value, int)}, "manifest_created": True}

    def company_candidate_reset_preview(self, user: UserIdentity, company_id: str) -> dict[str, Any]:
        if not user.is_platform_owner:
            raise PermissionError("Only a Platform Owner can preview a candidate-data reset.")
        company = self.get(company_id)
        if company is None:
            raise ValueError("Company does not exist.")
        counts = self.candidate_data_counts.get(company_id, {})
        return {
            "company_id": company.id, "name": company.name, "slug": company.slug, "status": company.status.value,
            **{key: counts.get(key, 0) for key in CANDIDATE_RESET_COUNT_KEYS},
        }

    def reset_company_candidate_data(
        self, user: UserIdentity, company_id: str, exact_slug: str, reason: str, *,
        first_confirmation: bool, second_confirmation: bool, expected_counts: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        # Target guards checked before the platform-owner check, mirroring the
        # SQL function's order: a non-owner caller targeting the wrong
        # company still gets a target-guard error, never a false sense that
        # only their role was the problem.
        if company_id == DEMO_RESET_PROTECTED_COMPANY_ID:
            raise PermissionError("Test 2 is a protected company and cannot be reset.")
        if company_id != DEMO_RESET_TARGET_COMPANY_ID:
            raise PermissionError("This operation is not permitted for the requested company.")
        if not user.is_platform_owner:
            raise PermissionError("Only a Platform Owner can reset company candidate data.")
        if self.account_statuses.get(user.user_id, "active") != "active":
            raise PermissionError("An active Platform Owner is required.")
        company = self.get(company_id)
        if company is None:
            raise ValueError("Company does not exist.")
        if exact_slug != company.slug:
            raise ValueError("Exact company slug required.")
        if not (reason or "").strip():
            raise ValueError("A reset reason is required.")
        if not (first_confirmation and second_confirmation):
            raise ValueError("Both confirmations are required.")
        if company.status != CompanyStatus.ACTIVE:
            raise ValueError("Company must be active for a candidate reset.")

        before_counts = {key: self.candidate_data_counts.get(company_id, {}).get(key, 0) for key in CANDIDATE_RESET_COUNT_KEYS}
        expected_keys = set(CANDIDATE_RESET_COUNT_KEYS)
        if not isinstance(expected_counts, dict) or set(expected_counts) != expected_keys:
            raise ValueError("Complete expected counts are required for a candidate reset.")
        for key, value in expected_counts.items():
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValueError("Expected counts must be nonnegative integers.")
            if before_counts[key] != value:
                raise ValueError(f"Expected count for {key} does not match the current preview.")

        preserved_before = self._reset_preserved_signature(company_id)
        test2_before = self._reset_preserved_signature(DEMO_RESET_PROTECTED_COMPANY_ID)

        manifest_id = str(uuid.uuid4())
        deleted_counts = dict(before_counts)
        self.candidate_data_counts[company_id] = {key: 0 for key in CANDIDATE_RESET_COUNT_KEYS}

        if self._reset_preserved_signature(company_id) != preserved_before:
            raise RuntimeError("Preserved company configuration changed unexpectedly during reset.")
        if self._reset_preserved_signature(DEMO_RESET_PROTECTED_COMPANY_ID) != test2_before:
            raise RuntimeError("Test 2 was affected during reset.")

        slug_hash = hashlib.sha256(company.slug.encode()).hexdigest()
        self.audit.record(
            "reset_company_candidate_data",
            company_id=company_id,
            actor_user_id=user.user_id,
            target_type="workspace",
            target_id=slug_hash,
            metadata={
                "reason_present": True,
                "manifest_id": manifest_id,
                "company_slug_hash": slug_hash,
                "before_counts": before_counts,
                "deleted_counts": deleted_counts,
            },
        )
        return {
            "ok": True,
            "manifest_id": manifest_id,
            "company_id": company_id,
            "before_counts": before_counts,
            "deleted_counts": deleted_counts,
            "after_counts": {key: 0 for key in CANDIDATE_RESET_COUNT_KEYS},
            "company_preserved": True,
            "test_2_unchanged": True,
        }

    def _reset_preserved_signature(self, company_id: str) -> dict[str, Any]:
        return {
            "memberships": sum(1 for m in self.memberships if m.company_id == company_id),
            "invitations": sum(1 for invitation, _token_hash in self.invitations.values() if invitation.company_id == company_id),
            "request_limits": sum(1 for stored_company, _action in self.request_limits if stored_company == company_id),
            "owner_membership": sum(
                1 for m in self.memberships
                if m.company_id == company_id and m.role == CompanyRole.COMPANY_OWNER and m.status == "active"
            ),
        }

    def request_usage_summary(self, user: UserIdentity, company_id: str) -> list[dict[str, Any]]:
        if not (user.is_platform_owner or self.role_for(user, company_id) == CompanyRole.COMPANY_OWNER):
            raise PermissionError("Only company owners can view company request usage.")
        return [
            {"request_action": action, "requests_last_minute": 0, "requests_last_hour": 0, "requests_today": 0, **limits}
            for (stored_company, action), limits in sorted(self.request_limits.items())
            if stored_company == company_id
        ]

    def set_request_limit(
        self, user: UserIdentity, company_id: str, action: str, *,
        user_window_limit: int, user_window_seconds: int, user_daily_limit: int,
        company_minute_limit: int, company_hour_limit: int, company_daily_limit: int,
        enabled: bool = True,
    ) -> None:
        if not user.is_platform_owner:
            raise PermissionError("Only the platform owner can configure company request limits.")
        values = (
            user_window_limit, user_window_seconds, user_daily_limit,
            company_minute_limit, company_hour_limit, company_daily_limit,
        )
        if any(int(value) <= 0 for value in values) or not 1 <= int(user_window_seconds) <= 86400:
            raise ValueError("Request limits must be positive and the user window must be at most one day.")
        self.request_limits[(company_id, action)] = {
            "user_window_limit": int(user_window_limit),
            "user_window_seconds": int(user_window_seconds),
            "user_daily_limit": int(user_daily_limit),
            "company_minute_limit": int(company_minute_limit),
            "company_hour_limit": int(company_hour_limit),
            "company_daily_limit": int(company_daily_limit),
            "limits_enabled": bool(enabled),
            "configured_at": datetime.now(timezone.utc).isoformat(),
        }
        self.audit.record(
            "update_request_limits",
            company_id=company_id,
            actor_user_id=user.user_id,
            target_type="company",
            target_id=company_id,
            metadata={"request_action": action, "enabled": bool(enabled)},
        )


def _data(request) -> Any:
    response = request.execute()
    return getattr(response, "data", None)


def _rows(request) -> list[dict[str, Any]]:
    data = _data(request)
    if isinstance(data, list):
        return [row for row in data if isinstance(row, dict)]
    return []


def _one(request) -> dict[str, Any] | None:
    rows = _rows(request)
    return rows[0] if rows else None


def _company_from_row(row: dict[str, Any]) -> Company:
    return Company(
        id=str(row["id"]),
        name=str(row.get("name") or ""),
        slug=str(row.get("slug") or ""),
        status=CompanyStatus(str(row.get("status") or CompanyStatus.ACTIVE)),
        joining_enabled=bool(row.get("joining_enabled", True)),
        branding=row.get("branding") if isinstance(row.get("branding"), dict) else {},
        settings=row.get("settings") if isinstance(row.get("settings"), dict) else {},
    )


def _membership_from_row(row: dict[str, Any]) -> Membership:
    return Membership(
        company_id=str(row["company_id"]),
        user_id=str(row["user_id"]),
        role=_parse_membership_role(row.get("role")),
        status=str(row.get("status") or "active"),
    )


def _invitation_from_row(row: dict[str, Any]) -> CompanyInvitation:
    return CompanyInvitation(
        id=str(row["id"]),
        company_id=str(row["company_id"]),
        normalized_email=normalize_email(str(row.get("normalized_email") or "")),
        status=str(row.get("status") or "pending"),
        role=parse_company_role(row.get("role") or CompanyRole.MEMBER.value),
        expires_at=str(row.get("expires_at") or ""),
        created_at=str(row.get("created_at") or ""),
        accepted_at=str(row.get("accepted_at") or ""),
    )


def _parse_created_at(value: Any) -> datetime:
    if isinstance(value, datetime):
        return value
    if isinstance(value, str) and value:
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            pass
    return datetime.now(timezone.utc)


class SupabaseAuditLog:
    def __init__(self, client_factory, limit: int = 200) -> None:
        self._client_factory = client_factory
        self._limit = limit

    @property
    def events(self) -> list[AuditEvent]:
        client = self._client_factory()
        if client is None:
            return []
        rows = _rows(
            client.table("audit_events")
            .select("company_id,actor_user_id,action,target_type,target_id,metadata,created_at")
            .order("created_at", desc=True)
            .limit(self._limit)
        )
        return [
            AuditEvent(
                company_id=str(row["company_id"]) if row.get("company_id") else None,
                actor_user_id=str(row["actor_user_id"]) if row.get("actor_user_id") else None,
                action=str(row.get("action") or ""),
                target_type=str(row.get("target_type") or ""),
                target_id=str(row.get("target_id") or ""),
                metadata=row.get("metadata") if isinstance(row.get("metadata"), dict) else {},
                created_at=_parse_created_at(row.get("created_at")),
            )
            for row in rows
        ]

    def record(
        self,
        action: str,
        *,
        company_id: str | None = None,
        actor_user_id: str | None = None,
        target_type: str = "",
        target_id: str = "",
        metadata: dict[str, Any] | None = None,
    ) -> AuditEvent:
        event = AuditEvent(
            company_id=company_id,
            actor_user_id=actor_user_id,
            action=action,
            target_type=target_type,
            target_id=target_id,
            metadata=scrub_metadata(metadata or {}),
        )
        client = self._client_factory()
        if client is not None:
            _data(
                client.table("audit_events").insert(
                    {
                        "company_id": company_id,
                        "actor_user_id": actor_user_id,
                        "action": action,
                        "target_type": target_type,
                        "target_id": target_id,
                        "metadata": event.metadata,
                    }
                )
            )
        return event


class SupabaseCompanyRepository:
    def __init__(self) -> None:
        self.audit = SupabaseAuditLog(self._client)

    def _client(self):
        client = supabase_client.get_client(admin=False)
        if client is None:
            raise RuntimeError("Supabase is not configured.")
        return client

    def _active_membership_company_ids(self, user: UserIdentity) -> list[str]:
        """Company ids the caller is an active member of, roles left unparsed.

        Role parsing is deliberately skipped here so that a membership needing
        administrator review still reaches the picker, which reports it per
        company instead of silently hiding the workspace.
        """
        rows = _rows(
            self._client()
            .table("company_memberships")
            .select("company_id")
            .eq("user_id", user.user_id)
            .eq("status", "active")
        )
        company_ids: list[str] = []
        seen: set[str] = set()
        for row in rows:
            company_id = str(row.get("company_id") or "")
            if company_id and company_id not in seen:
                seen.add(company_id)
                company_ids.append(company_id)
        return company_ids

    def list_for_user(self, user: UserIdentity) -> list[Company]:
        if user.is_platform_owner:
            rows = _rows(self._client().table("companies").select("*").order("name"))
            return [_company_from_row(row) for row in rows]
        # Workspace discovery is scoped by the caller's own memberships rather
        # than left entirely to RLS, so a broader select policy on companies can
        # never turn the picker into a directory of every tenant.
        member_company_ids = self._active_membership_company_ids(user)
        if not member_company_ids:
            return []
        allowed = set(member_company_ids)
        rows = _rows(
            self._client()
            .table("companies")
            .select("*")
            .in_("id", member_company_ids)
            .order("name")
        )
        companies = [_company_from_row(row) for row in rows]
        return [
            company
            for company in companies
            if company.id in allowed and company.status != CompanyStatus.ARCHIVED
        ]

    def memberships_for_user(self, user: UserIdentity) -> list[Membership]:
        rows = _rows(
            self._client()
            .table("company_memberships")
            .select("company_id,user_id,role,status")
            .eq("user_id", user.user_id)
            .eq("status", "active")
        )
        memberships: list[Membership] = []
        for row in rows:
            try:
                memberships.append(_membership_from_row(row))
            except MembershipRoleReviewRequired:
                continue
        return memberships

    def members_for_company(self, user: UserIdentity, company_id: str) -> list[CompanyMember]:
        if not (user.is_platform_owner or self.role_for(user, company_id) == CompanyRole.COMPANY_OWNER):
            raise PermissionError("Only company owners can inspect company membership.")
        rows = _rows(self._client().rpc("smi_list_company_members", {"company_uuid": company_id}))
        return [
            CompanyMember(
                company_id=company_id,
                user_id=str(row.get("user_id") or ""),
                email=str(row.get("email") or ""),
                role=_optional_membership_role(row.get("role")),
                status=str(row.get("status") or ""),
                created_at=str(row.get("created_at") or ""),
                updated_at=str(row.get("updated_at") or ""),
            )
            for row in rows
        ]

    def role_for(self, user: UserIdentity, company_id: str) -> CompanyRole | None:
        row = _one(
            self._client()
            .table("company_memberships")
            .select("role")
            .eq("company_id", company_id)
            .eq("user_id", user.user_id)
            .eq("status", "active")
            .limit(1)
        )
        if not row:
            return None
        return _parse_membership_role(row.get("role"))

    def get(self, company_id: str) -> Company | None:
        row = _one(self._client().table("companies").select("*").eq("id", company_id).limit(1))
        return _company_from_row(row) if row else None

    def find_by_slug_or_name(self, value: str) -> Company | None:
        slug = normalize_slug(value)
        row = _one(self._client().table("companies").select("*").eq("slug", slug).limit(1))
        if row:
            return _company_from_row(row)
        name = " ".join((value or "").strip().split())
        if not name:
            return None
        row = _one(self._client().table("companies").select("*").eq("name", name).limit(1))
        return _company_from_row(row) if row else None

    def create_company(self, user: UserIdentity, name: str, slug: str, *, status: CompanyStatus = CompanyStatus.ACTIVE) -> Company:
        if not user.is_platform_owner:
            raise PermissionError("Only the platform owner can create companies.")
        clean_name = (name or "").strip()
        normalized_slug = normalize_slug(slug or name)
        if not clean_name or not normalized_slug:
            raise ValueError("Company name and slug are required.")
        row = _one(self._client().rpc("smi_create_company", {
            "company_name": clean_name,
            "company_slug": normalized_slug,
            "company_status": status.value,
        }))
        if not row:
            raise RuntimeError("Company could not be created.")
        return _company_from_row(row)

    def set_status(self, user: UserIdentity, company_id: str, status: CompanyStatus) -> None:
        if not user.is_platform_owner:
            raise PermissionError("Only the platform owner can change company status.")
        if self.get(company_id) is None:
            raise ValueError("Company does not exist.")
        _data(self._client().table("companies").update({"status": status.value}).eq("id", company_id))
        self.audit.record("change_company_status", company_id=company_id, actor_user_id=user.user_id, metadata={"status": status.value})

    def owners_for_company(self, user: UserIdentity, company_id: str) -> list[Membership]:
        if not user.is_platform_owner:
            raise PermissionError("Only the platform owner can inspect company owners.")
        rows = _rows(
            self._client()
            .table("company_memberships")
            .select("company_id,user_id,role,status")
            .eq("company_id", company_id)
            .eq("role", CompanyRole.OWNER.value)
            .eq("status", "active")
        )
        return [_membership_from_row(row) for row in rows]

    def identity_labels(self, user: UserIdentity, user_ids: list[str]) -> dict[str, str]:
        if not user.is_platform_owner:
            raise PermissionError("Only the platform owner can inspect user identities.")
        if not user_ids:
            return {}
        rows = _rows(
            self._client()
            .table("user_profiles")
            .select("user_id,email,display_name")
            .in_("user_id", user_ids)
        )
        return {
            str(row["user_id"]): str(row.get("email") or row.get("display_name") or "")
            for row in rows
            if row.get("user_id") and (row.get("email") or row.get("display_name"))
        }

    def set_owner(self, user: UserIdentity, company_id: str, owner: UserIdentity) -> None:
        if not user.is_platform_owner:
            raise PermissionError("Only the platform owner can assign company owners.")
        company = self.get(company_id)
        if company is None:
            raise ValueError("Company does not exist.")
        if company.status != CompanyStatus.ACTIVE:
            raise ValueError("Company must be active.")
        try:
            _data(
                self._client().rpc(
                    "smi_transfer_company_owner",
                    {"company_uuid": company_id, "new_owner_uuid": owner.user_id},
                )
            )
        except Exception as exc:
            message = str(exc).lower()
            if "target user" in message or "does not exist" in message:
                raise ValueError("Target user does not exist.") from exc
            if "active" in message:
                raise ValueError("Company must be active.") from exc
            if "platform owner" in message or "permission" in message or "unauthorized" in message:
                raise PermissionError("Only the platform owner can assign company owners.") from exc
            raise RuntimeError("Company owner transfer failed.") from exc

    def rotate_join_code(self, user: UserIdentity, company_id: str, plaintext_code: str) -> None:
        if not (user.is_platform_owner or self.role_for(user, company_id) == CompanyRole.OWNER):
            raise PermissionError("Only company owners can rotate join codes.")
        if self.get(company_id) is None:
            raise ValueError("Company does not exist.")
        if not (plaintext_code or "").strip():
            raise ValueError("Join code is required.")
        _data(
            self._client()
            .table("company_join_codes")
            .upsert(
                {
                    "company_id": company_id,
                    "code_hash": hash_join_code(plaintext_code),
                    "created_by": user.user_id,
                    "rotated_at": datetime.now(timezone.utc).isoformat(),
                },
                on_conflict="company_id",
            )
        )
        self.audit.record("rotate_join_code", company_id=company_id, actor_user_id=user.user_id, metadata={"join_code": "[provided]"})

    def disable_join_code(self, user: UserIdentity, company_id: str) -> None:
        if not (user.is_platform_owner or self.role_for(user, company_id) == CompanyRole.COMPANY_OWNER):
            raise PermissionError("Only company owners can disable join codes.")
        rows = _data(self._client().table("company_join_codes").delete().eq("company_id", company_id).select("company_id"))
        if not rows:
            raise ValueError("Join code is not configured.")
        self.audit.record("disable_join_code", company_id=company_id, actor_user_id=user.user_id)

    def join_code_status(self, user: UserIdentity, company_id: str) -> dict[str, str | bool]:
        if not (user.is_platform_owner or self.role_for(user, company_id) == CompanyRole.OWNER):
            raise PermissionError("Only company owners can inspect join-code status.")
        row = _one(
            self._client()
            .table("company_join_codes")
            .select("created_at,rotated_at")
            .eq("company_id", company_id)
            .limit(1)
        )
        return {
            "configured": bool(row),
            "created_at": str((row or {}).get("created_at") or ""),
            "rotated_at": str((row or {}).get("rotated_at") or ""),
        }

    def join_company(self, user: UserIdentity, company_lookup: str, plaintext_code: str) -> JoinResult:
        data = _data(self._client().rpc("smi_verify_join_code", {"company_slug": company_lookup, "plaintext_code": plaintext_code}))
        result = data if isinstance(data, dict) else {}
        if not result.get("ok"):
            if result.get("reason") == "rate_limited":
                return JoinResult(False, "Too many attempts. Try again later.")
            return JoinResult(False, "Company or code was not accepted.")
        company_id = str(result.get("company_id") or "")
        company = self.get(company_id) if company_id else None
        if company is None and all(result.get(field) for field in ("company_name", "company_slug", "membership_id")):
            try:
                status = CompanyStatus(str(result.get("company_status") or CompanyStatus.ACTIVE.value))
                role = _parse_membership_role(result.get("membership_role"))
            except (TypeError, ValueError, MembershipRoleReviewRequired):
                return JoinResult(False, "Company or code was not accepted.")
            if str(result.get("membership_status") or "") == "active" and role in {CompanyRole.MEMBER, CompanyRole.COMPANY_OWNER}:
                company = Company(
                    id=company_id,
                    name=str(result["company_name"]),
                    slug=str(result["company_slug"]),
                    status=status,
                )
        if company is None:
            return JoinResult(False, "Joined company, but the workspace is not visible yet.")
        return JoinResult(True, "Joined company.", company)

    def record_platform_support_access(self, user: UserIdentity, company_id: str, reason: str = "support") -> None:
        if not user.is_platform_owner:
            raise PermissionError("Only the platform owner can enter support workspaces.")
        if self.get(company_id) is None:
            raise ValueError("Company does not exist.")
        if not (reason or "").strip():
            raise ValueError("Support reason is required.")
        _data(
            self._client().rpc(
                "smi_record_platform_support_access",
                {"company_uuid": company_id, "support_reason": reason},
            )
        )

    def _require_company_owner(self, user: UserIdentity, company_id: str) -> None:
        if self.role_for(user, company_id) != CompanyRole.COMPANY_OWNER:
            raise PermissionError("Only company owners can manage invitations and members.")

    def list_invitations(self, user: UserIdentity, company_id: str) -> list[CompanyInvitation]:
        self._require_company_owner(user, company_id)
        rows = _rows(self._client().rpc("smi_list_company_invitations", {"company_uuid": company_id}))
        return [_invitation_from_row(row) for row in rows]

    def create_invitation(self, user: UserIdentity, company_id: str, email: str) -> tuple[CompanyInvitation, str]:
        self._require_company_owner(user, company_id)
        normalized_email = normalize_email(email)
        if not normalized_email or "@" not in normalized_email:
            raise ValueError("Enter a valid email address.")
        token = secrets.token_urlsafe(32)
        row = _one(
            self._client().rpc(
                "smi_create_company_invitation",
                {"company_uuid": company_id, "invitation_email": normalized_email, "invitation_token": token},
            )
        )
        if row is None:
            raise RuntimeError("Invitation could not be created.")
        invitation = _invitation_from_row(row)
        self.audit.record(
            "create_company_invitation",
            company_id=company_id,
            actor_user_id=user.user_id,
            target_type="invitation",
            target_id=invitation.id,
            metadata={"role": CompanyRole.MEMBER.value},
        )
        return invitation, token

    def resend_invitation(self, user: UserIdentity, company_id: str, invitation_id: str) -> tuple[CompanyInvitation, str]:
        self._require_company_owner(user, company_id)
        token = secrets.token_urlsafe(32)
        row = _one(
            self._client().rpc(
                "smi_resend_company_invitation",
                {"invitation_uuid": invitation_id, "invitation_token": token},
            )
        )
        if row is None:
            raise ValueError("Invitation is not available for resend.")
        invitation = _invitation_from_row(row)
        self.audit.record("resend_company_invitation", company_id=company_id, actor_user_id=user.user_id, target_type="invitation", target_id=invitation_id)
        return invitation, token

    def revoke_invitation(self, user: UserIdentity, company_id: str, invitation_id: str) -> None:
        self._require_company_owner(user, company_id)
        data = _data(self._client().rpc("smi_revoke_company_invitation", {"invitation_uuid": invitation_id}))
        if not data:
            raise ValueError("Invitation cannot be revoked.")
        self.audit.record("revoke_company_invitation", company_id=company_id, actor_user_id=user.user_id, target_type="invitation", target_id=invitation_id)

    def accept_invitation(self, user: UserIdentity, plaintext_token: str) -> JoinResult:
        data = _data(self._client().rpc("smi_accept_company_invitation", {"invitation_token": plaintext_token}))
        result = data if isinstance(data, dict) else {}
        if not result.get("ok"):
            if result.get("reason") == "rate_limited":
                return JoinResult(False, "Too many attempts. Try again later.")
            return JoinResult(False, "Invitation was not accepted.")
        company_id = str(result.get("company_id") or "")
        company = self.get(company_id) if company_id else None
        return JoinResult(bool(company), "Invitation accepted." if company else "Invitation accepted, but the workspace is unavailable.", company)

    def remove_member(self, user: UserIdentity, company_id: str, target_user_id: str) -> None:
        if not (user.is_platform_owner or self.role_for(user, company_id) == CompanyRole.COMPANY_OWNER):
            raise PermissionError("Only company owners can remove company memberships.")
        data = _data(
            self._client().rpc(
                "smi_remove_company_member",
                {"company_uuid": company_id, "target_user_uuid": target_user_id},
            )
        )
        result = data if isinstance(data, dict) else {}
        if not result.get("ok"):
            raise ValueError("Member could not be removed.")

    def deactivate_membership(self, user: UserIdentity, company_id: str, target_user_id: str, reason: str) -> dict[str, Any]:
        if not (reason or "").strip():
            raise ValueError("A reason is required.")
        if not (user.is_platform_owner or self.role_for(user, company_id) == CompanyRole.COMPANY_OWNER):
            raise PermissionError("Only company owners can deactivate company memberships.")
        data = _data(self._client().rpc("smi_deactivate_company_membership", {
            "company_uuid": company_id,
            "target_user_uuid": target_user_id,
            "deactivation_reason": reason.strip(),
        }))
        result = data if isinstance(data, dict) else {}
        if not result.get("ok"):
            raise ValueError("Membership could not be deactivated.")
        return result

    def list_user_accounts(self, user: UserIdentity) -> list[dict[str, Any]]:
        if not user.is_platform_owner:
            raise PermissionError("Only a Platform Owner can inspect application accounts.")
        return _rows(self._client().rpc("smi_list_application_accounts"))

    def account_deletion_preview(self, user: UserIdentity, target_user_id: str) -> dict[str, Any]:
        if not user.is_platform_owner:
            raise PermissionError("Only a Platform Owner can inspect application accounts.")
        data = _data(self._client().rpc("smi_account_deletion_preview", {"target_user_uuid": target_user_id}))
        result = data if isinstance(data, dict) else {}
        if not result:
            raise ValueError("Account was not found.")
        return result

    def deactivate_account(self, user: UserIdentity, target_user_id: str, reason: str) -> dict[str, Any]:
        if not user.is_platform_owner:
            raise PermissionError("Only a Platform Owner can deactivate application accounts.")
        if target_user_id == user.user_id:
            raise PermissionError("The currently signed-in Platform Owner cannot be deactivated.")
        if not (reason or "").strip():
            raise ValueError("A reason is required.")
        data = _data(self._client().rpc("smi_deactivate_application_account", {
            "target_user_uuid": target_user_id,
            "deactivation_reason": reason.strip(),
        }))
        result = data if isinstance(data, dict) else {}
        if not result.get("ok"):
            raise ValueError("Application account could not be deactivated.")
        return result

    def permanently_delete_account(
        self, user: UserIdentity, target_user_id: str, exact_email: str, reason: str, *, second_confirmation: bool,
    ) -> dict[str, Any]:
        if not user.is_platform_owner:
            raise PermissionError("Only a Platform Owner can permanently delete authentication accounts.")
        if target_user_id == user.user_id:
            raise PermissionError("The currently signed-in Platform Owner cannot be deleted.")
        if not (reason or "").strip() or not second_confirmation:
            raise ValueError("A reason and second confirmation are required.")
        data = _data(self._client().rpc("smi_permanently_delete_auth_account", {
            "target_user_uuid": target_user_id,
            "typed_email": normalize_email(exact_email),
            "deletion_reason": reason.strip(),
            "second_confirmation": bool(second_confirmation),
        }))
        result = data if isinstance(data, dict) else {}
        if not result.get("ok"):
            raise ValueError("Authentication account could not be deleted.")
        return result

    def company_deletion_preview(self, user: UserIdentity, company_id: str) -> dict[str, Any]:
        if not user.is_platform_owner:
            raise PermissionError("Only a Platform Owner can inspect company deletion impact.")
        data = _data(self._client().rpc("smi_company_deletion_preview", {"company_uuid": company_id}))
        result = data if isinstance(data, dict) else {}
        if not result:
            raise ValueError("Company does not exist.")
        return result

    def archive_company(self, user: UserIdentity, company_id: str, reason: str) -> dict[str, Any]:
        if not user.is_platform_owner:
            raise PermissionError("Only a Platform Owner can archive companies.")
        if not (reason or "").strip():
            raise ValueError("A reason is required.")
        data = _data(self._client().rpc("smi_archive_company", {"company_uuid": company_id, "archive_reason": reason.strip()}))
        result = data if isinstance(data, dict) else {}
        if not result.get("ok"):
            raise ValueError("Company could not be archived.")
        return result

    def restore_company(self, user: UserIdentity, company_id: str, reason: str) -> dict[str, Any]:
        if not user.is_platform_owner:
            raise PermissionError("Only a Platform Owner can restore companies.")
        if not (reason or "").strip():
            raise ValueError("A reason is required.")
        data = _data(self._client().rpc("smi_restore_company", {"company_uuid": company_id, "restore_reason": reason.strip()}))
        result = data if isinstance(data, dict) else {}
        if not result.get("ok"):
            raise ValueError("Company could not be restored.")
        return result

    def permanently_delete_company(
        self, user: UserIdentity, company_id: str, exact_slug: str, reason: str, *, second_confirmation: bool,
    ) -> dict[str, Any]:
        if not user.is_platform_owner:
            raise PermissionError("Only a Platform Owner can permanently delete companies.")
        if not (reason or "").strip() or not second_confirmation:
            raise ValueError("A reason and second confirmation are required.")
        data = _data(self._client().rpc("smi_permanently_delete_company", {
            "company_uuid": company_id,
            "typed_slug": exact_slug,
            "deletion_reason": reason.strip(),
            "second_confirmation": bool(second_confirmation),
        }))
        result = data if isinstance(data, dict) else {}
        if not result.get("ok"):
            raise ValueError("Company could not be permanently deleted.")
        return result

    def company_candidate_reset_preview(self, user: UserIdentity, company_id: str) -> dict[str, Any]:
        if not user.is_platform_owner:
            raise PermissionError("Only a Platform Owner can preview a candidate-data reset.")
        data = _data(self._client().rpc("smi_company_candidate_reset_preview", {"company_uuid": company_id}))
        result = data if isinstance(data, dict) else {}
        if not result:
            raise ValueError("Company does not exist.")
        return result

    def reset_company_candidate_data(
        self, user: UserIdentity, company_id: str, exact_slug: str, reason: str, *,
        first_confirmation: bool, second_confirmation: bool, expected_counts: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if not user.is_platform_owner:
            raise PermissionError("Only a Platform Owner can reset company candidate data.")
        if not (reason or "").strip() or not first_confirmation or not second_confirmation:
            raise ValueError("A reset reason and both confirmations are required.")
        data = _data(self._client().rpc("smi_reset_company_candidate_data", {
            "company_uuid": company_id,
            "typed_slug": exact_slug,
            "reset_reason": reason.strip(),
            "first_confirmation": bool(first_confirmation),
            "second_confirmation": bool(second_confirmation),
            "expected_counts": expected_counts,
        }))
        result = data if isinstance(data, dict) else {}
        if not result.get("ok"):
            raise ValueError("Candidate data could not be reset.")
        return result

    def request_usage_summary(self, user: UserIdentity, company_id: str) -> list[dict[str, Any]]:
        if not (user.is_platform_owner or self.role_for(user, company_id) == CompanyRole.COMPANY_OWNER):
            raise PermissionError("Only company owners can view company request usage.")
        return _rows(self._client().rpc("smi_list_company_request_usage", {"company_uuid": company_id}))

    def set_request_limit(
        self, user: UserIdentity, company_id: str, action: str, *,
        user_window_limit: int, user_window_seconds: int, user_daily_limit: int,
        company_minute_limit: int, company_hour_limit: int, company_daily_limit: int,
        enabled: bool = True,
    ) -> None:
        if not user.is_platform_owner:
            raise PermissionError("Only the platform owner can configure company request limits.")
        data = _data(self._client().rpc("smi_set_company_request_limit", {
            "company_uuid": company_id,
            "request_action": action,
            "new_user_window_limit": int(user_window_limit),
            "new_user_window_seconds": int(user_window_seconds),
            "new_user_daily_limit": int(user_daily_limit),
            "new_company_minute_limit": int(company_minute_limit),
            "new_company_hour_limit": int(company_hour_limit),
            "new_company_daily_limit": int(company_daily_limit),
            "limits_enabled": bool(enabled),
        }))
        if not data:
            raise RuntimeError("Company request limits were not updated.")

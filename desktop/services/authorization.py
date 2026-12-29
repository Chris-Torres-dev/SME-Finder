from __future__ import annotations

from models.saas import CompanyRole, Membership, UserIdentity


def role_for_company(user: UserIdentity, memberships: list[Membership], company_id: str) -> CompanyRole | None:
    if not user.is_active:
        return None
    for membership in memberships:
        if membership.user_id == user.user_id and membership.company_id == company_id and membership.status == "active":
            return membership.role
    return None


def can_access_company(user: UserIdentity, memberships: list[Membership], company_id: str, *, support_access: bool = False) -> bool:
    if user.is_platform_owner and support_access:
        return True
    return role_for_company(user, memberships, company_id) is not None


def can_manage_company(user: UserIdentity, memberships: list[Membership], company_id: str) -> bool:
    return role_for_company(user, memberships, company_id) == CompanyRole.COMPANY_OWNER


def can_manage_provider_keys(user: UserIdentity, memberships: list[Membership], company_id: str) -> bool:
    return can_manage_company(user, memberships, company_id)


def can_access_platform_admin(user: UserIdentity) -> bool:
    return user.is_platform_owner


def assert_company_access(user: UserIdentity, memberships: list[Membership], company_id: str, *, support_access: bool = False) -> None:
    if not can_access_company(user, memberships, company_id, support_access=support_access):
        raise PermissionError("You do not have access to this company.")

from __future__ import annotations

import re
from collections.abc import MutableMapping
from dataclasses import dataclass
from typing import Any

from environment_compat import preferred_environment_value
from models.saas import CompanyRole, UserIdentity, normalize_email, parse_company_role


REAL_ROLE_KEY = "real_role"
PREVIEW_ROLE_KEY = "preview_role"
PREVIEW_COMPANY_KEY = "preview_company_id"
_EMAIL_PATTERN = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
WORKSPACE_ROLES = {CompanyRole.COMPANY_OWNER, CompanyRole.MEMBER}


@dataclass(frozen=True)
class WorkspaceAccess:
    real_role: CompanyRole
    ui_role: CompanyRole
    read_only: bool
    can_manage: bool
    can_contribute: bool


def _enabled() -> bool:
    return preferred_environment_value("SME_ENABLE_DEVELOPER_PREVIEW", "SMI_ENABLE_DEVELOPER_PREVIEW").lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def developer_emails() -> set[str]:
    raw = preferred_environment_value("SME_DEVELOPER_EMAILS", "SMI_DEVELOPER_EMAILS")
    if not raw.strip():
        return set()
    values = raw.replace(";", ",").split(",")
    normalized = [normalize_email(value) for value in values]
    # A partially malformed allowlist must not silently grant preview access to
    # whichever entries happened to parse.  Preview is developer-only and fails
    # closed until configuration is corrected.
    if not normalized or any(not value or not _EMAIL_PATTERN.fullmatch(value) for value in normalized):
        return set()
    return set(normalized)


def can_use_preview(user: UserIdentity) -> bool:
    return _enabled() and user.is_platform_owner and user.normalized_email in developer_emails()


def real_role_for(user: UserIdentity, company_role: CompanyRole | None) -> CompanyRole:
    # Platform ownership is a global capability, not a workspace membership.
    # Preserve the company's real role even when both capabilities are present.
    _ = user
    return CompanyRole.COMPANY_OWNER if company_role == CompanyRole.COMPANY_OWNER else CompanyRole.MEMBER


def preview_roles_for(real_role: CompanyRole) -> tuple[CompanyRole, ...]:
    """Return workspace roles at or below the user's real membership role."""
    if real_role == CompanyRole.COMPANY_OWNER:
        return (CompanyRole.COMPANY_OWNER, CompanyRole.MEMBER)
    return (CompanyRole.MEMBER,)


def workspace_access_for(
    company_role: CompanyRole | None,
    ui_role: CompanyRole | None,
    *,
    support_access: bool = False,
    preview_active: bool = False,
) -> WorkspaceAccess:
    """Resolve workspace capabilities without conflating global ownership."""
    real_role = CompanyRole.COMPANY_OWNER if company_role == CompanyRole.COMPANY_OWNER else CompanyRole.MEMBER
    selected_role = ui_role if ui_role in preview_roles_for(real_role) else real_role
    has_membership = company_role in WORKSPACE_ROLES
    read_only = support_access or preview_active
    return WorkspaceAccess(
        real_role=real_role,
        ui_role=selected_role,
        read_only=read_only,
        can_manage=(
            has_membership
            and real_role == CompanyRole.COMPANY_OWNER
            and selected_role == CompanyRole.COMPANY_OWNER
            and not read_only
        ),
        can_contribute=has_membership and not read_only,
    )


def sync_real_role(state: MutableMapping[str, Any], user: UserIdentity, company_role: CompanyRole | None) -> CompanyRole:
    role = real_role_for(user, company_role)
    state[REAL_ROLE_KEY] = role.value
    if not can_use_preview(user):
        clear_preview(state)
    return role


def selected_preview_role(state: MutableMapping[str, Any], user: UserIdentity, real_role: CompanyRole) -> CompanyRole:
    if not can_use_preview(user):
        return real_role
    try:
        selected_role = parse_company_role(state.get(PREVIEW_ROLE_KEY, real_role.value))
    except ValueError:
        state.pop(PREVIEW_ROLE_KEY, None)
        return real_role
    if selected_role not in preview_roles_for(real_role):
        state.pop(PREVIEW_ROLE_KEY, None)
        state.pop(PREVIEW_COMPANY_KEY, None)
        return real_role
    return selected_role


def preview_active(state: MutableMapping[str, Any], user: UserIdentity, real_role: CompanyRole) -> bool:
    return can_use_preview(user) and selected_preview_role(state, user, real_role) != real_role


def begin_preview(
    state: MutableMapping[str, Any],
    user: UserIdentity,
    role: CompanyRole,
    company_id: str,
    audit: Any,
) -> None:
    if not can_use_preview(user):
        raise PermissionError("Developer preview is not available.")
    if role not in WORKSPACE_ROLES:
        raise ValueError("Unsupported preview role.")
    try:
        real_role = parse_company_role(state.get(REAL_ROLE_KEY))
    except ValueError as exc:
        raise PermissionError("Real workspace role is unavailable.") from exc
    if role not in preview_roles_for(real_role):
        raise PermissionError("Developer preview cannot increase workspace capabilities.")
    state[PREVIEW_ROLE_KEY] = role.value
    state[PREVIEW_COMPANY_KEY] = company_id
    audit.record(
        "developer_preview_start",
        company_id=company_id or None,
        actor_user_id=user.user_id,
        metadata={"preview_role": role.value, "developer_email": user.normalized_email},
    )


def clear_preview(state: MutableMapping[str, Any], *, user: UserIdentity | None = None, audit: Any = None) -> None:
    previous_role = str(state.get(PREVIEW_ROLE_KEY) or "")
    company_id = str(state.get(PREVIEW_COMPANY_KEY) or "")
    state.pop(PREVIEW_ROLE_KEY, None)
    state.pop(PREVIEW_COMPANY_KEY, None)
    if user is not None and audit is not None and previous_role:
        audit.record(
            "developer_preview_exit",
            company_id=company_id or None,
            actor_user_id=user.user_id,
            metadata={"preview_role": previous_role, "developer_email": user.normalized_email},
        )


def destructive_actions_blocked(state: MutableMapping[str, Any], user: UserIdentity, real_role: CompanyRole) -> bool:
    return preview_active(state, user, real_role)

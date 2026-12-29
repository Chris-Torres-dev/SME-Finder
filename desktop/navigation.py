from __future__ import annotations

import streamlit as st

from models.saas import CompanyRole, UserIdentity


# Members contribute to the workspace roster but never see usage, provider
# configuration, review queues, or owner-managed company settings.
MEMBER_PAGES = ["Dashboard", "Scout", "People Database", "Import / Export", "Company Details"]
OWNER_PAGES = ["Dashboard", "Scout", "People Database", "Import / Export", "Review", "Usage", "Company Settings"]
PLATFORM_PAGES = ["Platform Companies", "Platform Administration"]
WORKSPACE_GROUP_LABEL = "Workspace"
PLATFORM_GROUP_LABEL = "Platform"
PLATFORM_MODE_KEY = "platform_admin_mode"


def visible_pages(
    user: UserIdentity,
    role: CompanyRole | None,
    *,
    ui_role: CompanyRole | None = None,
    preview_active: bool = False,
) -> list[str]:
    effective_role = _effective_workspace_role(role, ui_role)
    pages = workspace_pages(effective_role)
    if platform_mode_available(user, preview_active=preview_active):
        pages.extend(PLATFORM_PAGES)
    return pages


def workspace_pages(role: CompanyRole | None) -> list[str]:
    if role == CompanyRole.COMPANY_OWNER:
        return list(OWNER_PAGES)
    return list(MEMBER_PAGES)


def _workspace_role(role: CompanyRole | None) -> CompanyRole:
    return CompanyRole.COMPANY_OWNER if role == CompanyRole.COMPANY_OWNER else CompanyRole.MEMBER


def _effective_workspace_role(
    real_role: CompanyRole | None,
    ui_role: CompanyRole | None,
) -> CompanyRole:
    real_workspace_role = _workspace_role(real_role)
    if real_workspace_role == CompanyRole.MEMBER:
        return CompanyRole.MEMBER
    return _workspace_role(ui_role or real_workspace_role)


def grouped_page_options(
    user: UserIdentity,
    role: CompanyRole | None,
    *,
    ui_role: CompanyRole | None = None,
    preview_active: bool = False,
) -> list[str]:
    effective_role = _effective_workspace_role(role, ui_role)
    options = [*workspace_pages(effective_role)]
    if platform_mode_available(user, preview_active=preview_active):
        options.extend(PLATFORM_PAGES)
    return options


def selectable_pages(
    user: UserIdentity,
    role: CompanyRole | None,
    *,
    ui_role: CompanyRole | None = None,
    preview_active: bool = False,
) -> list[str]:
    return grouped_page_options(user, role, ui_role=ui_role, preview_active=preview_active)


def platform_mode_available(user: UserIdentity, *, preview_active: bool = False) -> bool:
    return user.is_platform_owner and not preview_active


def select_page(
    user: UserIdentity,
    role: CompanyRole | None,
    *,
    ui_role: CompanyRole | None = None,
    preview_active: bool = False,
) -> str:
    effective_role = _effective_workspace_role(role, ui_role)
    workspace_options = workspace_pages(effective_role)
    platform_available = platform_mode_available(user, preview_active=preview_active)
    if not platform_available:
        st.session_state.pop(PLATFORM_MODE_KEY, None)
    platform_mode = platform_available and bool(st.session_state.get(PLATFORM_MODE_KEY))
    pages = PLATFORM_PAGES if platform_mode else workspace_options
    current = st.session_state.get("active_navigation_page", pages[0])
    if current not in pages:
        current = pages[0]
        st.session_state.active_navigation_page = current

    if platform_mode:
        st.sidebar.markdown("**Platform Administration**")
        if st.sidebar.button("Return to workspace", key="return_to_workspace"):
            st.session_state.pop(PLATFORM_MODE_KEY, None)
            st.session_state.active_navigation_page = workspace_options[0]
            st.rerun()
        platform_index = PLATFORM_PAGES.index(current)
        st.sidebar.radio(
            "Platform navigation",
            PLATFORM_PAGES,
            index=platform_index,
            key="platform_nav_choice",
            label_visibility="collapsed",
            on_change=lambda: st.session_state.__setitem__("active_navigation_page", st.session_state.platform_nav_choice),
        )
        selected = st.session_state.get("active_navigation_page", current)
        return selected if selected in PLATFORM_PAGES else current

    st.sidebar.markdown("**Workspace**")
    workspace_index = workspace_options.index(current)
    st.sidebar.radio(
        "Workspace navigation",
        workspace_options,
        index=workspace_index,
        key="workspace_nav_choice",
        label_visibility="collapsed",
        on_change=lambda: st.session_state.__setitem__("active_navigation_page", st.session_state.workspace_nav_choice),
    )

    if platform_available:
        st.sidebar.divider()
        st.sidebar.caption("Global controls are separate from the active workspace.")
        if st.sidebar.button("Open Platform Administration", key="open_platform_administration"):
            st.session_state[PLATFORM_MODE_KEY] = True
            st.session_state.active_navigation_page = "Platform Administration"
            st.rerun()

    selected = st.session_state.get("active_navigation_page", current)
    return selected if selected in workspace_options else current

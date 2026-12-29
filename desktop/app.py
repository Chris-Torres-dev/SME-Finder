from __future__ import annotations

import streamlit as st

import auth
import build_info
import cloud_db
import desktop_config
import desktop_quit
import navigation
import supabase_client
import versioning
from components.branding import apply_brand_styles, mascot_svg
from components.feedback import safe_error
from models.saas import Company, CompanyRole, Membership, TenantContext, UserIdentity
from pages import dashboard, database, import_export, platform, review, scout, settings, usage
from repositories.company_repository import (
    CompanyRepository,
    InMemoryCompanyRepository,
    MembershipRoleReviewRequired,
    SupabaseCompanyRepository,
)
from services import developer_preview


st.set_page_config(page_title="SME Finder", layout="wide")
apply_brand_styles(st)


def _supabase_app_configured() -> bool:
    cfg = supabase_client.get_config()
    return bool(cfg.url and cfg.publishable_key)


def _company_repo() -> CompanyRepository:
    if _supabase_app_configured():
        if not isinstance(st.session_state.get("company_repo"), SupabaseCompanyRepository):
            st.session_state.company_repo = SupabaseCompanyRepository()
        return st.session_state.company_repo
    if not isinstance(st.session_state.get("company_repo"), InMemoryCompanyRepository):
        st.session_state.company_repo = InMemoryCompanyRepository()
    return st.session_state.company_repo


def _backend_for(company: Company, user: UserIdentity, repo: CompanyRepository) -> cloud_db.Backend:
    if _supabase_app_configured():
        return cloud_db.Backend(
            "supabase", cloud_db.TenantContext(id=company.id, slug=company.slug, name=company.name),
            audit_logger=repo.audit, actor_user_id=user.user_id,
        )
    return cloud_db.Backend(
        "sqlite", cloud_db.TenantContext(id=company.id, slug=company.slug, name=company.name),
        audit_logger=repo.audit, actor_user_id=user.user_id,
    )


def _join_result_is_usable(user: UserIdentity, repo: CompanyRepository, result: object) -> bool:
    company = getattr(result, "company", None)
    if not bool(getattr(result, "ok", False)) or company is None:
        return False
    try:
        return repo.role_for(user, company.id) is not None
    except MembershipRoleReviewRequired:
        return False


def _preview_options(real_role: developer_preview.CompanyRole) -> dict[str, developer_preview.CompanyRole]:
    labels = {
        developer_preview.CompanyRole.COMPANY_OWNER: "Company Owner",
        developer_preview.CompanyRole.MEMBER: "Member",
    }
    return {
        labels[role]: role
        for role in developer_preview.preview_roles_for(real_role)
    }


def _render_workspace_picker(user: UserIdentity, repo: CompanyRepository) -> TenantContext | None:
    st.sidebar.markdown(mascot_svg(44), unsafe_allow_html=True)
    st.sidebar.title("SME Finder")
    st.sidebar.caption(user.email)
    if st.sidebar.button("Sign out"):
        auth.sign_out()
        st.rerun()

    active_company_id = st.session_state.get(auth.ACTIVE_COMPANY_KEY)
    if active_company_id:
        company = repo.get(str(active_company_id))
        if company:
            try:
                role = repo.role_for(user, company.id)
            except MembershipRoleReviewRequired:
                auth.leave_workspace()
                st.error("Your workspace membership needs administrator review.")
                return None
            if role is None and not user.is_platform_owner:
                auth.leave_workspace()
                st.error("You no longer have access to that workspace.")
                return None
            if company.status.value != "active" and not user.is_platform_owner:
                auth.leave_workspace()
                st.error("That workspace is not active. Contact your company owner.")
                return None
            support_access = user.is_platform_owner and role is None
            if support_access and not auth.support_access_is_current(user, company.id):
                auth.leave_workspace()
                normal_memberships: list[Company] = []
                for candidate_company in repo.list_for_user(user):
                    try:
                        candidate_role = repo.role_for(user, candidate_company.id)
                    except MembershipRoleReviewRequired:
                        continue
                    if candidate_role is not None and candidate_company.status.value == "active":
                        normal_memberships.append(candidate_company)
                if len(normal_memberships) == 1:
                    auth.activate_workspace(user, normal_memberships[0].id)
                    st.info("Your normal workspace was restored because the previous audited support session expired.")
                    st.rerun()
                st.error("Audited support access must be started from an Enter support action.")
                return None
            if role is not None:
                auth.clear_support_access()
            st.sidebar.success(company.name)
            if st.sidebar.button("Leave workspace"):
                auth.leave_workspace()
                repo.audit.record("leave_workspace", company_id=company.id, actor_user_id=user.user_id)
                st.rerun()
            return TenantContext(company=company, role=role, support_access=support_access)
        auth.leave_workspace()

    st.title("Choose a Workspace")
    memberships = repo.list_for_user(user)
    if memberships:
        for company in memberships:
            cols = st.columns([0.75, 0.25])
            status_label = "" if company.status.value == "active" else f" · {company.status.value.title()}"
            cols[0].write(f"**{company.name}**{status_label}")
            try:
                role = repo.role_for(user, company.id)
            except MembershipRoleReviewRequired:
                cols[0].error("Your workspace membership needs administrator review.")
                continue
            support_entry = user.is_platform_owner and role is None
            support_reason = ""
            if support_entry:
                support_reason = cols[0].text_input(
                    "Support reason", key=f"picker_support_reason_{company.id}",
                    placeholder="Required for audited support access",
                )
            if cols[1].button(
                "Enter support" if support_entry else "Enter",
                key=f"enter_{company.id}",
                disabled=(company.status.value != "active" and not user.is_platform_owner)
                or (support_entry and not support_reason.strip()),
            ):
                if support_entry:
                    repo.record_platform_support_access(user, company.id, support_reason.strip())
                    auth.begin_support_access(user, company.id)
                else:
                    auth.clear_support_access()
                    auth.activate_workspace(user, company.id)
                repo.audit.record("enter_workspace", company_id=company.id, actor_user_id=user.user_id)
                st.rerun()
    else:
        st.info("You do not belong to a company workspace yet.")

    with st.expander("Join another company"):
        with st.form("accept_company_invitation"):
            invitation_token = st.text_input("Invitation token", type="password")
            accept_invitation = st.form_submit_button("Accept invitation")
        if accept_invitation:
            try:
                result = repo.accept_invitation(user, invitation_token)
            except Exception as exc:
                st.error(safe_error(exc, action="Invitation acceptance"))
                return None
            if result.ok and result.company:
                st.success(result.message)
                auth.activate_workspace(user, result.company.id)
                st.rerun()
            st.error(result.message)

        st.caption("Or use the workspace's private join code.")
        with st.form("join_company"):
            company_lookup = st.text_input("Company slug or exact company name")
            join_code = st.text_input("Private join code", type="password")
            submitted = st.form_submit_button("Join company", type="primary")
        if submitted:
            try:
                result = repo.join_company(user, company_lookup, join_code)
            except Exception as exc:
                st.error(safe_error(exc, action="Workspace join"))
                return None
            if result.ok and result.company:
                if _join_result_is_usable(user, repo, result):
                    auth.activate_workspace(user, result.company.id)
                    st.success(result.message)
                    st.rerun()
                st.error("The workspace join could not be confirmed. No workspace was activated.")
            else:
                st.error(result.message)
    return None


def _render_app(user: UserIdentity, context: TenantContext, repo: CompanyRepository) -> None:
    auth.activate_workspace(user, context.company.id)
    backend = _backend_for(context.company, user, repo)
    backend.allow_platform_enrichment = bool(user.is_platform_owner)
    st.session_state.active_tenant_id = backend.tenant_id
    st.session_state.active_tenant_slug = context.company.slug
    real_role = developer_preview.sync_real_role(st.session_state, user, context.role)
    if st.session_state.get(developer_preview.PREVIEW_COMPANY_KEY) not in {None, "", context.company.id}:
        developer_preview.clear_preview(st.session_state, user=user, audit=repo.audit)
    if developer_preview.can_use_preview(user):
        st.sidebar.divider()
        st.sidebar.markdown("**Developer preview**")
        preview_options = _preview_options(real_role)
        current_preview = developer_preview.selected_preview_role(st.session_state, user, real_role)
        labels = list(preview_options)
        selected_label = st.sidebar.selectbox(
            "Preview role",
            labels,
            index=list(preview_options.values()).index(current_preview),
        )
        selected_role = preview_options[selected_label]
        if st.sidebar.button("Start preview", disabled=selected_role == real_role):
            developer_preview.begin_preview(st.session_state, user, selected_role, context.company.id, repo.audit)
            st.rerun()
        if developer_preview.preview_active(st.session_state, user, real_role):
            if st.sidebar.button("Exit preview"):
                developer_preview.clear_preview(st.session_state, user=user, audit=repo.audit)
                st.rerun()
    ui_role = developer_preview.selected_preview_role(st.session_state, user, real_role)
    preview_read_only = developer_preview.destructive_actions_blocked(st.session_state, user, real_role)
    # Three distinct capabilities, never collapsed into one flag:
    #   read_only  - no writes at all (audited support, developer preview)
    #   can_manage - Company Owner surface: review, merge, delete, credentials
    #   contributor - Member surface: create, edit, import, export, enrich
    workspace_access = developer_preview.workspace_access_for(
        context.role,
        ui_role,
        support_access=context.support_access,
        preview_active=preview_read_only,
    )
    read_only = workspace_access.read_only
    can_manage = workspace_access.can_manage
    backend.read_only = read_only
    backend.can_manage = can_manage
    role_label = (
        "Read-Only Support"
        if context.support_access
        else workspace_access.ui_role.value.replace("_", " ").title()
    )
    st.sidebar.caption(f"Workspace: {context.company.name} · {role_label}")
    if user.is_platform_owner:
        st.sidebar.caption("Global role: Platform Owner")
    page = navigation.select_page(
        user,
        context.role,
        ui_role=workspace_access.ui_role,
        preview_active=preview_read_only,
    )
    if preview_read_only:
        st.warning(f"Developer preview: Viewing {context.company.name} as {role_label}")
    if context.support_access:
        st.caption("Audited support mode is read-only.")
    if page == "Dashboard":
        dashboard.render(backend)
    elif page == "Scout":
        # Members use Scout with the company's configured Gemini provider; the
        # reviewer surface stays with the Company Owner.
        scout.render(backend, reviewer=can_manage)
    elif page == "People Database":
        database.render(
            backend,
            read_only=read_only,
            can_manage=can_manage,
            approved_sources_only=not can_manage,
        )
    elif page == "Import / Export":
        import_export.render(
            backend,
            read_only=read_only,
            can_enrich=workspace_access.can_contribute,
            can_manage=can_manage,
        )
    elif page == "Review" and can_manage:
        review.render(backend, read_only=read_only)
    elif page == "Usage" and (can_manage or user.is_platform_owner or context.support_access):
        usage.render(backend, context, user, repo=repo)
    elif page in {"Company Settings", "Company Details"}:
        if desktop_config.is_packaged() and st.session_state.get("sme_local_workspace_active") is True:
            st.title("Local workspace settings")
            st.caption("This workspace is for one Windows account. Team invitations require a hosted workspace.")
            with st.form("local_workspace_settings"):
                name = st.text_input("Workspace name", value=context.company.name, max_chars=80, disabled=not can_manage)
                if st.form_submit_button("Save name", disabled=not can_manage) and can_manage:
                    try:
                        desktop_config.local_workspace_name(name)
                    except desktop_config.DesktopConfigError:
                        st.error("Could not save workspace settings. Check disk access and try again.")
                    except ValueError as exc:
                        st.error(str(exc))
                    else:
                        st.rerun()
            return
        settings.render(user, context, repo, ui_role=workspace_access.ui_role, preview_read_only=preview_read_only)
    elif page == "Platform Companies" and user.is_platform_owner and not preview_read_only:
        platform.render_companies(user, repo)
    elif page == "Platform Administration" and user.is_platform_owner and not preview_read_only:
        platform.render_admin(user, repo)
    else:
        st.error("You do not have access to that page.")


def main() -> None:
    st.sidebar.caption(f"Version {versioning.product_version()}")
    if desktop_quit.quit_confirmed():
        desktop_quit.render_closed_page()
        return
    if desktop_config.is_packaged():
        try:
            client_config = desktop_config.load_client_config()
        except desktop_config.DesktopConfigError:
            st.title("SME Finder setup required")
            st.error("The local customer configuration is invalid. Contact your SME Finder support channel.")
            st.caption("No connection was attempted and no credential value was displayed.")
            desktop_quit.render_quit_control()
            return
        if client_config is None:
            try:
                local_enabled = desktop_config.local_workspace_enabled()
            except desktop_config.DesktopConfigError:
                st.title("Workspace setup needs attention")
                st.error("The local workspace configuration is invalid. No data was changed.")
                desktop_quit.render_quit_control()
                return
            if not local_enabled:
                st.title("Set up your workspace")
                st.info("Create a local workspace on this Windows account. No online account is needed.")
                st.caption("Anyone who can access this computer or the local app may be able to access its records.")
                if st.button("Create local workspace"):
                    try:
                        desktop_config.enable_local_workspace()
                    except (OSError, desktop_config.DesktopConfigError):
                        st.error("The local workspace could not be created. Check your Windows account permissions.")
                    else:
                        st.rerun()
                desktop_quit.render_quit_control()
                return
            st.session_state["sme_local_workspace_active"] = True
            # A separate data directory prevents a fresh local workspace from
            # silently opening an older installation's database.
            user = UserIdentity("local-user", "local-user@example.invalid", "Local user")
            try:
                name = desktop_config.local_workspace_name()
            except desktop_config.DesktopConfigError:
                st.error("Could not read local workspace settings. Check disk access and try again.")
                desktop_quit.render_quit_control()
                return
            company = Company(id="local-workspace", name=name, slug="local-workspace")
            repo = InMemoryCompanyRepository(
                companies={company.id: company},
                memberships=[Membership(company.id, user.user_id, CompanyRole.COMPANY_OWNER)],
            )
            st.session_state[auth.SESSION_USER_KEY] = user
            st.sidebar.caption("Local workspace · records saved on this computer")
            _render_app(user, TenantContext(company=company, role=CompanyRole.COMPANY_OWNER), repo)
            desktop_quit.render_quit_control()
            return
        # A real hosted config always takes precedence over the local marker.
        if st.session_state.get("sme_local_workspace_active", False) is True:
            # Do not let the synthetic identity or cached local data cross the
            # boundary if a hosted configuration is installed mid-session.
            for key in list(st.session_state):
                st.session_state.pop(key, None)
        desktop_config.apply_client_config(client_config)
    diagnostic = build_info.deployment_diagnostic_html()
    if diagnostic:
        st.markdown(diagnostic, unsafe_allow_html=True)
    with st.spinner("Connecting to secure services. Sleeping services may take up to a minute to wake."):
        user = auth.current_user()
    if user is None:
        auth.render_auth_screen()
        desktop_quit.render_quit_control()
        return
    repo = _company_repo()
    context = _render_workspace_picker(user, repo)
    if context is None:
        desktop_quit.render_quit_control()
        return
    _render_app(user, context, repo)
    desktop_quit.render_quit_control()


if __name__ == "__main__":
    main()

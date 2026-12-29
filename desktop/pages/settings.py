from __future__ import annotations

import streamlit as st

from components.feedback import safe_error
from models.saas import CompanyMember, CompanyRole, TenantContext, UserIdentity
from repositories.company_repository import CompanyRepository


def company_details_access(context: TenantContext) -> tuple[bool, str]:
    if context.role == CompanyRole.OWNER:
        return True, ""
    if context.support_access:
        return False, "Audited platform support access is intentionally read-only for company-owned settings."
    return False, "Company members have read-only access to company details. Owner-only controls are hidden."


def _member_rows(members: list[CompanyMember]) -> list[dict[str, str]]:
    rows: list[dict[str, str]] = []
    for member in members:
        rows.append(
            {
                "Email": member.email or f"User ID: {member.user_id}",
                "Workspace role": member.role.value.title() if member.role else "",
                "Status": member.status.title() if member.status else "",
                "Joined/created date": member.created_at,
                "Last updated": member.updated_at,
            }
        )
    return rows


def render(
    user: UserIdentity,
    context: TenantContext,
    repo: CompanyRepository | None = None,
    *,
    ui_role: CompanyRole | None = None,
    preview_read_only: bool = False,
) -> None:
    owner, read_only_message = company_details_access(context)
    if preview_read_only:
        owner = False
        read_only_message = "Developer preview is read-only. Owner controls and secrets are blocked."
    st.title("Company Settings" if owner else "Company Details")
    visible_role = ui_role if preview_read_only and ui_role is not None else context.role
    st.caption(f"Workspace: {context.company.name} · Role: {(visible_role.value if visible_role else 'support').replace('_', ' ').title()}")

    st.subheader("Company identity")
    st.caption(
        f"Signed in as: `{user.email}` · Workspace role: `{context.role.value if context.role else 'support'}` · "
        f"Platform owner: `{'yes' if user.is_platform_owner else 'no'}`"
    )
    st.text_input("Company display name", value=context.company.name, disabled=True)
    st.text_input("Active workspace/company ID", value=context.company.id, disabled=True)
    st.text_input("Owner email", value=user.email if owner else "Available to company owners", disabled=True)
    if context.company.branding.get("accent_color"):
        st.color_picker("Accent color", value=context.company.branding.get("accent_color", "#111111"), disabled=True)
    if context.company.branding.get("welcome_text"):
        st.text_area("Welcome text", value=context.company.branding.get("welcome_text", ""), disabled=True)
    st.subheader("Members")
    members: list[CompanyMember] = []
    if not owner:
        st.caption("Workspace membership details are available to the company owner.")
    elif repo is None:
        st.caption("Member list unavailable in this view.")
    else:
        try:
            members = repo.members_for_company(user, context.company.id)
            rows = _member_rows(members)
        except Exception as exc:
            st.error(safe_error(exc, action="Member list"))
            rows = []
        if rows:
            st.dataframe(rows, width="stretch", hide_index=True)
            st.caption(f"{len(rows)} workspace member(s).")
        else:
            st.caption("No active workspace members were returned by the backend.")

    if not owner:
        st.caption(read_only_message)
        return

    st.subheader("Member actions")
    if repo is None:
        st.caption("Member actions unavailable in this view.")
        return

    shown_token = st.session_state.pop("new_company_invitation_token", "")
    if shown_token:
        st.success("Invitation created. Share this token through a secure channel; it will not be shown again.")
        st.code(shown_token)

    with st.form("company_member_invitation"):
        invite_email = st.text_input("Member email", placeholder="name@example.com")
        st.text_input("Workspace role", value="Member", disabled=True)
        invite_member = st.form_submit_button("Create invitation", type="primary")
    if invite_member:
        try:
            _, token = repo.create_invitation(user, context.company.id, invite_email)
            st.session_state["new_company_invitation_token"] = token
            st.rerun()
        except Exception as exc:
            st.error(safe_error(exc, action="Member invitation"))

    try:
        invitations = repo.list_invitations(user, context.company.id)
    except Exception as exc:
        st.error(safe_error(exc, action="Invitation list"))
        invitations = []
    if invitations:
        st.markdown("**Invitations**")
        for invitation in invitations:
            cols = st.columns([0.44, 0.18, 0.2, 0.09, 0.09])
            cols[0].write(invitation.normalized_email)
            cols[1].write(invitation.status.title())
            cols[2].write(invitation.expires_at)
            if cols[3].button("Resend", key=f"resend_invitation_{invitation.id}", disabled=invitation.status == "accepted"):
                try:
                    _, token = repo.resend_invitation(user, context.company.id, invitation.id)
                    st.session_state["new_company_invitation_token"] = token
                    st.rerun()
                except Exception as exc:
                    st.error(safe_error(exc, action="Invitation resend"))
            if cols[4].button("Revoke", key=f"revoke_invitation_{invitation.id}", disabled=invitation.status != "pending"):
                try:
                    repo.revoke_invitation(user, context.company.id, invitation.id)
                    st.rerun()
                except Exception as exc:
                    st.error(safe_error(exc, action="Invitation revocation"))

    removable_members = [member for member in members if member.role == CompanyRole.MEMBER and member.status == "active"]
    if removable_members:
        st.markdown("**Remove or deactivate one company membership**")
        member_labels = {member.user_id: member.email or member.user_id for member in removable_members}
        selected_member_id = st.selectbox(
            "Member",
            options=list(member_labels),
            format_func=lambda member_id: member_labels[member_id],
        )
        member_action = st.selectbox("Membership action", ["Remove from this company", "Deactivate membership"])
        membership_reason = st.text_input(
            "Deactivation reason",
            disabled=member_action != "Deactivate membership",
        )
        confirm_remove = st.checkbox("Confirm this action affects only the selected workspace membership")
        if st.button(
            "Apply membership action",
            disabled=(
                not confirm_remove
                or (member_action == "Deactivate membership" and not membership_reason.strip())
            ),
        ):
            try:
                if member_action == "Deactivate membership":
                    repo.deactivate_membership(user, context.company.id, selected_member_id, membership_reason.strip())
                    st.success("Membership deactivated.")
                else:
                    repo.remove_member(user, context.company.id, selected_member_id)
                    st.success("Member removed from this company.")
                st.rerun()
            except Exception as exc:
                st.error(safe_error(exc, action="Membership lifecycle action"))

    st.subheader("Join code")
    try:
        status = repo.join_code_status(user, context.company.id)
    except Exception as exc:
        st.error(safe_error(exc, action="Join-code status"))
        return
    configured = bool(status.get("configured"))
    st.write(f"Current join code: **{'Configured' if configured else 'Not configured'}**")
    rotated_at = str(status.get("rotated_at") or status.get("created_at") or "")
    if rotated_at:
        st.caption(f"Last rotated: `{rotated_at}`")
    with st.form("company_join_code_rotation"):
        join_code = st.text_input("New private join code", type="password")
        confirm_rotation = st.checkbox("Confirm the existing join code will stop working")
        rotate_code = st.form_submit_button("Rotate join code", type="primary")
    if rotate_code:
        if not confirm_rotation:
            st.error("Confirm the existing join code will stop working.")
        elif not join_code.strip():
            st.error("Enter a new join code.")
        else:
            try:
                repo.rotate_join_code(user, context.company.id, join_code)
                st.success("Join code rotated for this workspace.")
                st.rerun()
            except Exception as exc:
                st.error(safe_error(exc, action="Join-code rotation"))
    if configured:
        confirm_disable = st.checkbox("Confirm this workspace will stop accepting join codes")
        if st.button("Disable join code", disabled=not confirm_disable):
            try:
                repo.disable_join_code(user, context.company.id)
                st.success("Join code disabled.")
                st.rerun()
            except Exception as exc:
                st.error(safe_error(exc, action="Join-code disable"))

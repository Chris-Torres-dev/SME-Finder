from __future__ import annotations

import json
from datetime import datetime, timezone

import streamlit as st

import auth
from models.saas import Company, CompanyStatus, UserIdentity, normalize_email
from repositories.company_repository import CANDIDATE_RESET_COUNT_KEYS, DEMO_RESET_PROTECTED_COMPANY_ID, DEMO_RESET_TARGET_COMPANY_ID, CompanyRepository
from security.redaction import scrub_metadata
from services.audit import AuditEvent
from components.feedback import safe_error


REQUEST_LIMIT_DEFAULTS = {
    "ai_chat": (10, 60, 100, 50, 500, 2000),
    "ai_match": (10, 60, 100, 50, 500, 2000),
    "web_research": (5, 60, 50, 20, 150, 500),
    "provider_call": (12, 60, 150, 60, 600, 2500),
    "search": (60, 60, 1000, 300, 3000, 20000),
    "import": (5, 600, 50, 10, 60, 200),
    "export": (10, 600, 100, 30, 200, 1000),
}


def _require_platform_owner(user: UserIdentity) -> None:
    if not user.is_platform_owner:
        raise PermissionError("Only the platform owner can access platform administration.")


def readable_action(action: str) -> str:
    return " ".join(part.capitalize() for part in (action or "").split("_") if part) or "Unknown action"


def format_timestamp(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def format_audit_details(metadata: dict) -> str:
    safe = scrub_metadata(metadata if isinstance(metadata, dict) else {})
    return json.dumps(safe, indent=2, sort_keys=True, ensure_ascii=False) if safe else ""


def audit_display_rows(
    events: list[AuditEvent],
    companies: list[Company],
    identities: dict[str, str] | None = None,
) -> list[dict[str, str]]:
    company_names = {company.id: company.name for company in companies}
    identity_labels = identities or {}
    rows = []
    for event in events:
        company = company_names.get(event.company_id or "", "Platform")
        actor = identity_labels.get(event.actor_user_id or "")
        if not actor:
            actor = "Unknown user" if event.actor_user_id else "System"
        target = ""
        if event.target_type == "company":
            target = company_names.get(event.target_id, "Company")
        elif event.target_type == "user":
            target = identity_labels.get(event.target_id, "User")
        elif event.target_type:
            target = readable_action(event.target_type)
        rows.append(
            {
                "Time": format_timestamp(event.created_at),
                "Company": company,
                "User": actor,
                "Action": readable_action(event.action),
                "Target": target,
                "Details": format_audit_details(event.metadata),
            }
        )
    return rows


def _render_request_limits(user: UserIdentity, repo: CompanyRepository, company: Company) -> None:
    st.markdown("**Request usage and limits**")
    try:
        usage_rows = repo.request_usage_summary(user, company.id)
    except Exception as exc:
        st.error(safe_error(exc, action="Request usage loading"))
        usage_rows = []
    if usage_rows:
        st.dataframe(
            [
                {
                    "Action": readable_action(str(row.get("request_action") or "")),
                    "Last minute": int(row.get("requests_last_minute") or 0),
                    "Last hour": int(row.get("requests_last_hour") or 0),
                    "Today": int(row.get("requests_today") or 0),
                    "Daily company limit": int(row.get("company_daily_limit") or 0),
                    "Enabled": bool(row.get("limits_enabled", True)),
                }
                for row in usage_rows
            ],
            width="stretch",
            hide_index=True,
        )
    rows_by_action = {str(row.get("request_action") or ""): row for row in usage_rows}
    action = st.selectbox(
        "Operation",
        list(REQUEST_LIMIT_DEFAULTS),
        format_func=readable_action,
        key=f"request_limit_action_{company.id}",
    )
    defaults = REQUEST_LIMIT_DEFAULTS[action]
    current = rows_by_action.get(action, {})
    user_cols = st.columns(3)
    user_window_limit = user_cols[0].number_input(
        "User requests per window", min_value=1,
        value=int(current.get("user_window_limit") or defaults[0]), key=f"request_user_window_{company.id}_{action}",
    )
    user_window_seconds = user_cols[1].number_input(
        "User window seconds", min_value=1, max_value=86400,
        value=int(current.get("user_window_seconds") or defaults[1]), key=f"request_user_seconds_{company.id}_{action}",
    )
    user_daily_limit = user_cols[2].number_input(
        "User requests per day", min_value=1,
        value=int(current.get("user_daily_limit") or defaults[2]), key=f"request_user_day_{company.id}_{action}",
    )
    company_cols = st.columns(3)
    company_minute_limit = company_cols[0].number_input(
        "Company requests per minute", min_value=1,
        value=int(current.get("company_minute_limit") or defaults[3]), key=f"request_company_minute_{company.id}_{action}",
    )
    company_hour_limit = company_cols[1].number_input(
        "Company requests per hour", min_value=1,
        value=int(current.get("company_hour_limit") or defaults[4]), key=f"request_company_hour_{company.id}_{action}",
    )
    company_daily_limit = company_cols[2].number_input(
        "Company requests per day", min_value=1,
        value=int(current.get("company_daily_limit") or defaults[5]), key=f"request_company_day_{company.id}_{action}",
    )
    enabled = st.checkbox(
        "Enforce limits",
        value=bool(current.get("limits_enabled", True)),
        key=f"request_limits_enabled_{company.id}_{action}",
    )
    if st.button("Save request limits", key=f"request_limits_save_{company.id}_{action}"):
        try:
            repo.set_request_limit(
                user,
                company.id,
                action,
                user_window_limit=int(user_window_limit),
                user_window_seconds=int(user_window_seconds),
                user_daily_limit=int(user_daily_limit),
                company_minute_limit=int(company_minute_limit),
                company_hour_limit=int(company_hour_limit),
                company_daily_limit=int(company_daily_limit),
                enabled=enabled,
            )
            st.success("Company request limits updated.")
            st.rerun()
        except Exception as exc:
            st.error(safe_error(exc, action="Request limit update"))


def render_companies(user: UserIdentity, repo: CompanyRepository) -> None:
    _require_platform_owner(user)
    st.title("Platform Companies")
    st.caption("Platform-wide view. Not limited to your active workspace.")
    rows = []
    companies = repo.list_for_user(user)
    member_cache = {}
    for company in companies:
        owners = repo.owners_for_company(user, company.id)
        labels = repo.identity_labels(user, [owner.user_id for owner in owners])
        owner_labels = ", ".join(labels.get(owner.user_id, "Unknown user") for owner in owners) or "Unassigned"
        try:
            members = repo.members_for_company(user, company.id)
        except Exception:
            members = []
        member_cache[company.id] = members
        rows.append(
            {
                "Company name": company.name,
                "Status": company.status.value.title(),
                "Owner": owner_labels,
                "Member count": len(members),
                "Candidate count": "Not loaded",
                "Last activity/import": "Not loaded",
            }
        )
    if rows:
        st.dataframe(rows, width="stretch", hide_index=True)
    else:
        st.caption("No companies are visible to this platform owner.")
    for company in companies:
        with st.expander(f"{company.name} details"):
            members = member_cache.get(company.id, [])
            st.caption(f"Company ID: {company.id} · Status: {company.status.value}")
            if members:
                st.dataframe(
                    [
                        {
                            "Email": member.email or f"User ID: {member.user_id}",
                            "Role": member.role.value.title() if member.role else "",
                            "Status": member.status.title() if member.status else "",
                            "Joined": member.created_at,
                            "Updated": member.updated_at,
                        }
                        for member in members
                    ],
                    width="stretch",
                    hide_index=True,
                )
            else:
                st.caption("No member rows were returned for this company.")


def _render_company_controls(user: UserIdentity, repo: CompanyRepository, company: Company) -> None:
    owners = repo.owners_for_company(user, company.id)
    labels = repo.identity_labels(user, [owner.user_id for owner in owners])
    owner_labels = ", ".join(labels.get(owner.user_id, "Unknown user") for owner in owners) or "Unassigned"
    with st.expander(f"{company.name} · {company.status.value}"):
        st.caption(f"Slug: {company.slug} · Company Owner: {owner_labels}")
        status_col, support_col = st.columns(2)
        if company.status != CompanyStatus.ARCHIVED:
            target_status = CompanyStatus.SUSPENDED if company.status == CompanyStatus.ACTIVE else CompanyStatus.ACTIVE
            status_label = "Suspend" if target_status == CompanyStatus.SUSPENDED else ("Approve" if company.status == CompanyStatus.PENDING else "Reactivate")
            status_confirmed = status_col.checkbox(
                f"Confirm {status_label.lower()}", key=f"status_confirm_{company.id}"
            )
            if status_col.button(status_label, key=f"status_{company.id}", disabled=not status_confirmed):
                try:
                    repo.set_status(user, company.id, target_status)
                    st.success(f"{company.name} is now {target_status.value}.")
                    st.rerun()
                except Exception as exc:
                    st.error(safe_error(exc, action="Company status change"))
        else:
            status_col.caption("Archived companies are inaccessible until restored.")
        support_reason = support_col.text_input("Support reason", key=f"support_reason_{company.id}")
        if support_col.button("Enter audited support", key=f"support_{company.id}", disabled=not support_reason.strip()):
            try:
                repo.record_platform_support_access(user, company.id, support_reason.strip())
                auth.begin_support_access(user, company.id)
                st.rerun()
            except Exception as exc:
                st.error(safe_error(exc, action="Support workspace entry"))

        owner_id = st.text_input("Owner user ID", key=f"owner_id_{company.id}")
        owner_email = st.text_input("Owner email", key=f"owner_email_{company.id}")
        confirm_owner = st.checkbox(
            "Confirm owner role assignment",
            key=f"owner_confirm_{company.id}",
        )
        assign_owner = st.button(
            "Assign Company Owner",
            key=f"owner_assign_{company.id}",
            type="primary",
        )
        if assign_owner:
            if not confirm_owner:
                st.error("Confirm owner role assignment.")
            elif not owner_id.strip() or not owner_email.strip():
                st.error("Owner user ID and email are required.")
            else:
                matching_profile = repo.identity_labels(user, [owner_id.strip()]).get(owner_id.strip(), "")
                if not matching_profile or normalize_email(matching_profile) != normalize_email(owner_email):
                    st.error("The user ID and email do not match an existing user profile.")
                else:
                    try:
                        repo.set_owner(user, company.id, UserIdentity(owner_id.strip(), owner_email.strip()))
                        st.success("Company Owner assigned.")
                        st.rerun()
                    except Exception as exc:
                        st.error(safe_error(exc, action="Owner assignment"))

        with st.form(f"join_code_{company.id}"):
            join_code = st.text_input("New private join code", type="password", key=f"join_code_value_{company.id}")
            confirm_rotation = st.checkbox("Confirm existing join code will stop working")
            rotate_code = st.form_submit_button("Rotate join code")
        if rotate_code:
            if not confirm_rotation:
                st.error("Confirm the existing join code will stop working.")
            elif not join_code:
                st.error("Enter a new join code.")
            else:
                try:
                    repo.rotate_join_code(user, company.id, join_code)
                    st.success("Join code rotated.")
                except Exception as exc:
                    st.error(safe_error(exc, action="Join-code rotation"))
        try:
            join_code_configured = bool(repo.join_code_status(user, company.id).get("configured"))
        except Exception as exc:
            st.error(safe_error(exc, action="Join-code status"))
            join_code_configured = False
        if join_code_configured:
            confirm_disable = st.checkbox("Confirm join-code disable", key=f"join_code_disable_confirm_{company.id}")
            if st.button("Disable join code", key=f"join_code_disable_{company.id}", disabled=not confirm_disable):
                try:
                    repo.disable_join_code(user, company.id)
                    st.success("Join code disabled.")
                    st.rerun()
                except Exception as exc:
                    st.error(safe_error(exc, action="Join-code disable"))
        st.markdown("**Membership lifecycle**")
        try:
            company_members = repo.members_for_company(user, company.id)
        except Exception as exc:
            st.error(safe_error(exc, action="Company member loading"))
            company_members = []
        active_members = [member for member in company_members if member.status == "active"]
        if active_members:
            member_labels = {
                member.user_id: f"{member.email or member.user_id} ({member.role.value if member.role else 'unknown'})"
                for member in active_members
            }
            target_member_id = st.selectbox(
                "Membership account",
                list(member_labels),
                format_func=lambda member_id: member_labels[member_id],
                key=f"platform_membership_target_{company.id}",
            )
            membership_action = st.selectbox(
                "Membership action",
                ["Remove from this company", "Deactivate membership"],
                key=f"platform_membership_action_{company.id}",
            )
            membership_reason = st.text_input("Membership action reason", key=f"platform_membership_reason_{company.id}")
            confirm_membership = st.checkbox(
                "Confirm this action applies only to the selected company membership",
                key=f"platform_membership_confirm_{company.id}",
            )
            if st.button(
                "Apply membership action",
                key=f"platform_membership_apply_{company.id}",
                disabled=not confirm_membership or (membership_action == "Deactivate membership" and not membership_reason.strip()),
            ):
                try:
                    if membership_action == "Deactivate membership":
                        repo.deactivate_membership(user, company.id, target_member_id, membership_reason.strip())
                    else:
                        repo.remove_member(user, company.id, target_member_id)
                    st.success("Company membership updated.")
                    st.rerun()
                except Exception as exc:
                    st.error(safe_error(exc, action="Company membership lifecycle"))
        _render_candidate_reset(user, repo, company)
        _render_company_lifecycle(user, repo, company)
        _render_request_limits(user, repo, company)


def _render_candidate_reset(user: UserIdentity, repo: CompanyRepository, company: Company) -> None:
    """Platform Owner-only atomic candidate-data reset.

    Deliberately restricted to the exact hard-coded Demo Organization company ID --
    the underlying RPC enforces the same allowlist server-side, but there is
    no reason to even show this control for any other company. Test 2 can
    never appear here: it is a different ID from the one this function
    checks against.
    """
    if not DEMO_RESET_TARGET_COMPANY_ID or company.id != DEMO_RESET_TARGET_COMPANY_ID:
        return
    with st.expander("Atomic candidate-data reset (Demo Organization only)"):
        st.caption(
            "Permanently clears this company's candidate-related data (candidates, evidence, import batches, "
            "enrichment jobs) in one transaction. The company itself, its authentication accounts, memberships, "
            "Company Owner assignment, invitations, join-code configuration, provider/BYOK configuration, request "
            "limits, and platform settings are all preserved unchanged. Test 2 is a separate company and is never "
            "affected by this action."
        )
        st.caption(f"Exact company name: {company.name} | Exact slug: {company.slug} | Exact company ID: {company.id}")
        if company.id == DEMO_RESET_PROTECTED_COMPANY_ID:
            # Unreachable given the allowlist above, but asserted explicitly
            # so this control can never be pointed at Test 2 by a future edit.
            st.error("Test 2 cannot be reset through this control.")
            return
        try:
            preview = repo.company_candidate_reset_preview(user, company.id)
        except Exception as exc:
            st.error(safe_error(exc, action="Candidate-data reset preview"))
            return
        st.dataframe(
            [{"Affected data": key.replace("_", " ").title(), "Rows": int(preview.get(key) or 0)} for key in CANDIDATE_RESET_COUNT_KEYS],
            width="stretch",
            hide_index=True,
        )
        typed_slug = st.text_input(f"Type the exact company slug: {company.slug}", key=f"reset_slug_{company.id}")
        reset_reason = st.text_area("Reset reason", key=f"reset_reason_{company.id}")
        first_confirmation = st.checkbox(
            "I reviewed the affected-row preview above and understand a protected rollback manifest will be created",
            key=f"reset_first_confirm_{company.id}",
        )
        second_confirmation = st.checkbox(
            "Second confirmation: permanently clear this company's candidate data now",
            key=f"reset_second_confirm_{company.id}",
        )
        if st.button(
            "Reset candidate data",
            key=f"reset_apply_{company.id}",
            type="primary",
            disabled=(
                typed_slug != company.slug
                or not reset_reason.strip()
                or not first_confirmation
                or not second_confirmation
            ),
        ):
            try:
                expected_counts = {key: int(preview.get(key) or 0) for key in CANDIDATE_RESET_COUNT_KEYS}
                result = repo.reset_company_candidate_data(
                    user,
                    company.id,
                    typed_slug,
                    reset_reason.strip(),
                    first_confirmation=first_confirmation,
                    second_confirmation=second_confirmation,
                    expected_counts=expected_counts,
                )
                deleted = result.get("deleted_counts") or {}
                total_deleted = sum(int(value or 0) for value in deleted.values() if isinstance(value, (int, float)))
                st.success(
                    f"Candidate data reset. Rows removed: {total_deleted}. Company, memberships, and configuration preserved."
                )
                st.rerun()
            except Exception as exc:
                st.error(safe_error(exc, action="Candidate-data reset"))


def _render_company_lifecycle(user: UserIdentity, repo: CompanyRepository, company: Company) -> None:
    st.markdown("**Company lifecycle and deletion**")
    st.caption("Archive Company is the default safe action. Permanent deletion is available only after archive.")
    try:
        preview = repo.company_deletion_preview(user, company.id)
    except Exception as exc:
        st.error(safe_error(exc, action="Company deletion preview"))
        return
    count_labels = {
        "candidates": "Candidates",
        "memberships": "Memberships",
        "invitations": "Invitations",
        "profile_sources": "Profile sources",
        "reviewed_facts": "Reviewed facts",
        "import_batches": "Import batches",
        "provider_configurations": "Provider configurations",
        "request_limits": "Request limits",
        "usage_records": "Usage records",
    }
    st.dataframe(
        [{"Affected data": label, "Rows": int(preview.get(key) or 0)} for key, label in count_labels.items()],
        width="stretch",
        hide_index=True,
    )
    lifecycle_reason = st.text_input("Archive/restore reason", key=f"company_lifecycle_reason_{company.id}")
    if company.status == CompanyStatus.ARCHIVED:
        if st.button("Restore archived company", key=f"restore_company_{company.id}", disabled=not lifecycle_reason.strip()):
            try:
                repo.restore_company(user, company.id, lifecycle_reason.strip())
                st.success("Company restored.")
                st.rerun()
            except Exception as exc:
                st.error(safe_error(exc, action="Company restore"))
    else:
        archive_confirm = st.checkbox("Confirm normal access will be disabled", key=f"archive_company_confirm_{company.id}")
        if st.button(
            "Archive Company",
            key=f"archive_company_{company.id}",
            type="primary",
            disabled=not archive_confirm or not lifecycle_reason.strip(),
        ):
            try:
                repo.archive_company(user, company.id, lifecycle_reason.strip())
                st.success("Company archived.")
                st.rerun()
            except Exception as exc:
                st.error(safe_error(exc, action="Company archive"))
    if company.status != CompanyStatus.ARCHIVED:
        st.caption("Archive this company before permanent deletion controls become available.")
        return
    with st.expander("Permanently delete company"):
        typed_slug = st.text_input(f"Type the exact company slug: {company.slug}", key=f"delete_company_slug_{company.id}")
        deletion_reason = st.text_area("Permanent deletion reason", key=f"delete_company_reason_{company.id}")
        first_confirmation = st.checkbox(
            "I reviewed every affected-row count and understand a private rollback manifest will be created",
            key=f"delete_company_first_{company.id}",
        )
        second_confirmation = st.checkbox(
            "Second confirmation: permanently delete this archived company",
            key=f"delete_company_second_{company.id}",
        )
        if st.button(
            "Permanently delete company",
            key=f"delete_company_apply_{company.id}",
            disabled=(
                typed_slug != company.slug
                or not deletion_reason.strip()
                or not first_confirmation
                or not second_confirmation
            ),
        ):
            try:
                result = repo.permanently_delete_company(
                    user,
                    company.id,
                    typed_slug,
                    deletion_reason.strip(),
                    second_confirmation=second_confirmation,
                )
                st.success(f"Company permanently deleted. Affected rows: {sum(int(result.get(key) or 0) for key in count_labels)}.")
                st.rerun()
            except Exception as exc:
                st.error(safe_error(exc, action="Permanent company deletion"))


def _render_account_lifecycle(user: UserIdentity, repo: CompanyRepository) -> None:
    st.subheader("Application and authentication accounts")
    st.caption("Application deactivation and permanent authentication deletion are separate Platform Owner actions.")
    try:
        accounts = repo.list_user_accounts(user)
    except Exception as exc:
        st.error(safe_error(exc, action="Application account loading"))
        return
    if not accounts:
        st.caption("No application accounts were returned.")
        return
    labels = {
        str(account.get("user_id")): f"{account.get('email') or account.get('user_id')} ({account.get('actual_role') or 'member'}, {account.get('app_status') or 'active'})"
        for account in accounts
    }
    target_user_id = st.selectbox(
        "Account",
        list(labels),
        format_func=lambda user_id: labels[user_id],
        key="platform_account_lifecycle_target",
    )
    try:
        preview = repo.account_deletion_preview(user, target_user_id)
    except Exception as exc:
        st.error(safe_error(exc, action="Account deletion preview"))
        return
    st.markdown("**Every company membership**")
    memberships = list(preview.get("memberships") or [])
    if memberships:
        st.dataframe(memberships, width="stretch", hide_index=True)
    else:
        st.caption("This account has no company memberships.")
    is_current = target_user_id == user.user_id
    deactivate_reason = st.text_area("Account deactivation reason", key="platform_account_deactivate_reason")
    confirm_deactivate = st.checkbox(
        "Confirm application access and active sessions will be deactivated",
        key="platform_account_deactivate_confirm",
    )
    if st.button(
        "Deactivate application account",
        disabled=is_current or not deactivate_reason.strip() or not confirm_deactivate,
    ):
        try:
            result = repo.deactivate_account(user, target_user_id, deactivate_reason.strip())
            st.success(f"Application account deactivated; {int(result.get('affected_memberships') or 0)} membership(s) changed.")
            st.rerun()
        except Exception as exc:
            st.error(safe_error(exc, action="Application account deactivation"))
    with st.expander("Permanently delete authentication account"):
        typed_email = st.text_input("Type the exact user email", key="platform_account_delete_email")
        deletion_reason = st.text_area("Authentication account deletion reason", key="platform_account_delete_reason")
        first_confirmation = st.checkbox(
            "I reviewed every membership and understand active sessions will be revoked",
            key="platform_account_delete_first",
        )
        second_confirmation = st.checkbox(
            "Second confirmation: permanently delete this authentication account",
            key="platform_account_delete_second",
        )
        exact_email = str(preview.get("email") or "")
        if st.button(
            "Permanently delete authentication account",
            disabled=(
                is_current
                or normalize_email(typed_email) != normalize_email(exact_email)
                or not deletion_reason.strip()
                or not first_confirmation
                or not second_confirmation
            ),
        ):
            try:
                result = repo.permanently_delete_account(
                    user,
                    target_user_id,
                    typed_email,
                    deletion_reason.strip(),
                    second_confirmation=second_confirmation,
                )
                st.success(
                    f"Authentication account deleted; {int(result.get('affected_memberships') or 0)} membership(s) removed "
                    f"and {int(result.get('sessions_revoked') or 0)} session(s) revoked."
                )
                st.rerun()
            except Exception as exc:
                st.error(safe_error(exc, action="Permanent authentication account deletion"))


def render_admin(user: UserIdentity, repo: CompanyRepository) -> None:
    _require_platform_owner(user)
    st.title("Platform Administration")
    st.caption("Platform-wide owner and developer controls. Company owners manage workspace basics from Company Settings.")
    with st.form("create_company"):
        name = st.text_input("Company name")
        slug = st.text_input("Slug")
        submitted = st.form_submit_button("Create company", type="primary")
    if submitted:
        try:
            company = repo.create_company(user, name, slug)
            st.success(f"Created {company.name}.")
            st.rerun()
        except Exception as exc:
            st.error(safe_error(exc, action="Company creation"))

    companies = repo.list_for_user(user)
    st.subheader("Companies")
    for company in companies:
        _render_company_controls(user, repo, company)

    _render_account_lifecycle(user, repo)

    st.subheader("Audit")
    events = repo.audit.events
    identity_ids = [event.actor_user_id for event in events if event.actor_user_id]
    identity_ids.extend(event.target_id for event in events if event.target_type == "user" and event.target_id)
    identities = repo.identity_labels(user, identity_ids)
    identities[user.user_id] = user.email
    rows = audit_display_rows(events, companies, identities)
    if rows:
        st.caption(f"Showing {len(rows)} most recent audit events.")
        st.dataframe(
            [{key: value for key, value in row.items() if key != "Details"} for row in rows],
            width="stretch",
            hide_index=True,
        )
        with st.expander("Audit event details"):
            labels = [f"{row['Time']} · {row['Action']} · {row['Target'] or row['Company']}" for row in rows]
            selected = st.selectbox("Event", range(len(rows)), format_func=lambda index: labels[index])
            st.code(rows[selected]["Details"] or "No additional details", language="json")
    else:
        st.caption("No audit events are available.")

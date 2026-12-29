from __future__ import annotations

import streamlit as st

import auth
import cloud_db
import desktop_config
from components.feedback import safe_error
from models.saas import CompanyRole, TenantContext, UserIdentity
from providers.gemini import ProviderFailure, safe_failure_message
from repositories.company_repository import CompanyRepository
from security.windows_vault import VaultError
from services import company_ai
from services.provider_keys import (
    ALLOWED_GEMINI_MODELS,
    GEMINI_MODEL_DESCRIPTIONS,
    GEMINI_MODEL_LABELS,
    can_manage_company_ai,
    validate_gemini_model,
)
from services.provider_usage import GEMINI_PRICING_SNAPSHOT_DATE, summarize_provider_usage


def usage_metrics(backend: cloud_db.Backend) -> list[tuple[str, int]]:
    """Return only exact metrics represented by current tenant-scoped records."""
    candidates = backend.list_candidates()
    imports = backend.recent_imports(limit=None)
    return [("Candidates", len(candidates)), ("Import runs", len(imports))]


def _render_provider_usage(backend: cloud_db.Backend) -> None:
    list_events = getattr(backend, "list_usage_events", None)
    if not callable(list_events):
        return
    try:
        rows = summarize_provider_usage(list_events(limit=2_000))
    except Exception as exc:
        st.error(safe_error(exc, action="Provider usage loading"))
        return
    if not rows:
        st.caption("No provider-reported Gemini token usage has been recorded for this workspace yet.")
        return
    request_count = sum(int(row["requests"]) for row in rows)
    total_tokens = sum(int(row["total_tokens"]) for row in rows)
    estimated_cost = sum(float(row["estimated_cost_usd"]) for row in rows)
    metric_cols = st.columns(3)
    metric_cols[0].metric("Gemini requests", request_count)
    metric_cols[1].metric("Provider-reported tokens", f"{total_tokens:,}")
    metric_cols[2].metric("Estimated paid-tier cost", f"${estimated_cost:.6f}")
    st.dataframe(
        [
            {
                "Operation": str(row["operation"]).replace("_", " ").title(),
                "Model": row["model"],
                "Requests": row["requests"],
                "Failures": row["failures"],
                "Input tokens": row["input_tokens"],
                "Output tokens": row["output_tokens"],
                "Cached input tokens": row["cached_input_tokens"],
                "Total tokens": row["total_tokens"],
                "Estimated cost (USD)": round(float(row["estimated_cost_usd"]), 8),
            }
            for row in rows
        ],
        width="stretch",
        hide_index=True,
    )
    st.caption(
        "Token counts come from Gemini responses. Dollar amounts are estimates using Google's standard paid-tier "
        f"list prices captured {GEMINI_PRICING_SNAPSHOT_DATE}; free-tier usage and account adjustments may make actual billing lower."
    )


def _masked_suffix(suffix: str) -> str:
    return f"********{suffix}" if suffix else "Key on file"


def _model_selector(label: str, key: str, current: str) -> str:
    options = list(ALLOWED_GEMINI_MODELS)
    saved_custom = bool(current and current not in options)
    default = current if current in options else options[0]
    selected = st.selectbox(
        label,
        options,
        index=options.index(default),
        key=key,
        format_func=lambda model: GEMINI_MODEL_LABELS.get(model, model),
    )
    st.caption(GEMINI_MODEL_DESCRIPTIONS.get(selected, "Company-approved custom model."))
    use_custom = st.checkbox(f"Use custom model ID for {label.lower()}", value=saved_custom, key=f"{key}_use_custom")
    if use_custom:
        custom = st.text_input("Custom Gemini model ID", value=current if saved_custom else "", key=f"{key}_custom", placeholder="gemini-company-approved-model")
        if custom.strip():
            try:
                return validate_gemini_model(custom)
            except ValueError as exc:
                st.error(str(exc))
                return selected
    return selected


def render(
    backend: cloud_db.Backend,
    context: TenantContext | None = None,
    user: UserIdentity | None = None,
    *,
    repo: CompanyRepository | None = None,
) -> None:
    st.title("Usage")
    st.caption("AI usage and provider configuration for the active workspace.")
    metrics = usage_metrics(backend)
    for column, (label, value) in zip(st.columns(len(metrics)), metrics):
        column.metric(label, value)
    st.caption("Candidates: current tenant-scoped candidate records. Import runs: all recorded import batches for this workspace.")
    if repo is not None and context is not None and user is not None and (
        context.role == CompanyRole.COMPANY_OWNER or context.support_access or user.is_platform_owner
    ):
        try:
            request_usage = repo.request_usage_summary(user, context.company.id)
        except Exception as exc:
            st.error(safe_error(exc, action="Request usage loading"))
            request_usage = []
        if request_usage:
            st.subheader("Request usage")
            st.dataframe(
                [
                    {
                        "Operation": str(row.get("request_action") or "").replace("_", " ").title(),
                        "Last minute": int(row.get("requests_last_minute") or 0),
                        "Last hour": int(row.get("requests_last_hour") or 0),
                        "Today": int(row.get("requests_today") or 0),
                        "Daily limit": int(row.get("company_daily_limit") or 0),
                    }
                    for row in request_usage
                ],
                width="stretch",
                hide_index=True,
            )
        st.subheader("Provider usage and estimated cost")
        _render_provider_usage(backend)

    st.subheader("AI Provider")
    status = company_ai.provider_status(backend)
    configured = status.configured
    # Google Gemini is the only supported provider. Other provider adapters
    # remain in the backend registry but are not offered in the UI.
    st.markdown("**Google Gemini**")
    st.caption("The supported AI provider for this workspace.")

    if context is None or user is None:
        st.caption("Open a company workspace to manage company-owned AI credentials.")
        return
    if context.support_access:
        st.caption("Audited support access is read-only. Company credentials cannot be viewed, tested, replaced, or disconnected through support access.")
        return
    if context.role != CompanyRole.OWNER:
        st.caption("Company members can use configured AI features but cannot view or manage company credentials.")
        return
    if not can_manage_company_ai(context, user):
        st.caption("AI credentials are owner-managed.")
        return

    local = desktop_config.is_packaged() and st.session_state.get("sme_local_workspace_active") is True
    if local:
        st.caption(
            "Gemini is optional. Windows protects the saved key for this Windows account. "
            "Anyone using this account can use the connection. Testing sends a request to Google. "
            "AI features can send document text or questions to Google and may incur charges."
        )
    if not configured:
        st.caption("Gemini is not configured. You can import documents using local parsing.")
    elif status.last_test_status and status.last_test_status != "success":
        st.warning(f"Last connection status: {status.last_test_status}")

    st.subheader("Google Gemini configuration")
    extraction_model = _model_selector("Extraction/import model", "ai_extraction_model", status.extraction_model or ALLOWED_GEMINI_MODELS[0])
    chat_model = _model_selector("Scout/chat model", "ai_chat_model", status.chat_model or "gemini-2.5-flash-lite")
    scoped_user = str(user.user_id or "")
    scoped_company = str(context.company.id)
    pending_message = auth.pop_workspace_state(scoped_user, scoped_company, "ai_config_message", None)
    if pending_message:
        level, message = pending_message
        getattr(st, level)(message)
    key_nonce = int(auth.get_workspace_state(scoped_user, scoped_company, "company_gemini_key_nonce", 0))
    key_widget = f"company_gemini_api_key_{key_nonce}"
    entered_key = st.text_input("Gemini API key", type="password", key=key_widget, placeholder="Paste a Gemini API key")
    if configured:
        st.caption("Key on file. Leave blank unless replacing it.")

    col1, col2, col3, col4 = st.columns(4)
    save_label = "Save and test connection" if not configured else "Replace key"
    if col1.button(save_label, type="primary", disabled=not entered_key.strip()):
        try:
            company_ai.save_or_replace_gemini(
                backend,
                context,
                user,
                api_key=entered_key,
                extraction_model=extraction_model,
                chat_model=chat_model,
            )
            auth.set_workspace_state(scoped_user, scoped_company, "company_gemini_key_nonce", key_nonce + 1)
            auth.set_workspace_state(scoped_user, scoped_company, "ai_config_message", ("success", "Gemini connection test succeeded. The configuration was saved for this workspace."))
            st.rerun()
        except VaultError as exc:
            auth.set_workspace_state(scoped_user, scoped_company, "company_gemini_key_nonce", key_nonce + 1)
            auth.set_workspace_state(scoped_user, scoped_company, "ai_config_message", ("error", str(exc)))
            st.rerun()
        except ProviderFailure as exc:
            auth.set_workspace_state(scoped_user, scoped_company, "company_gemini_key_nonce", key_nonce + 1)
            auth.set_workspace_state(scoped_user, scoped_company, "ai_config_message", ("error", safe_failure_message(exc.code)))
            st.rerun()
        except Exception as exc:
            auth.set_workspace_state(scoped_user, scoped_company, "company_gemini_key_nonce", key_nonce + 1)
            auth.set_workspace_state(scoped_user, scoped_company, "ai_config_message", ("error", safe_error(exc, action="AI configuration")))
            st.rerun()

    if col2.button("Save selected models", disabled=not configured):
        try:
            company_ai.update_gemini_models(
                backend,
                context,
                user,
                extraction_model=extraction_model,
                chat_model=chat_model,
            )
            st.success("Selected Gemini models were tested and saved.")
            st.rerun()
        except ProviderFailure as exc:
            st.error(safe_failure_message(exc.code))
        except VaultError as exc:
            st.error(str(exc))
        except Exception as exc:
            st.error(safe_error(exc, action="AI model update"))

    if col3.button("Test saved connection", disabled=not configured):
        try:
            provider = backend.runtime_gemini_provider()
            if provider is None:
                raise ProviderFailure("invalid_credentials")
            provider.test_connection()
            st.success("Saved Gemini connection test succeeded.")
        except ProviderFailure as exc:
            st.error(safe_failure_message(exc.code))
        except VaultError as exc:
            st.error(str(exc))
        except Exception as exc:
            st.error(safe_error(exc, action="AI connection test"))

    confirm = st.checkbox("Disconnect Gemini for this workspace" if local else "Disconnect Gemini for this company")
    if col4.button("Disconnect provider", disabled=not configured or not confirm):
        try:
            company_ai.disconnect_provider(backend, context, user)
            auth.set_workspace_state(scoped_user, scoped_company, "ai_config_message", ("success", "Gemini disconnected from this workspace."))
            st.rerun()
        except Exception as exc:
            st.error(safe_error(exc, action="AI disconnect"))

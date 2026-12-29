from __future__ import annotations

import base64
from dataclasses import dataclass
import hashlib
import hmac
import json
import logging
import os
import secrets
import time
from typing import Any

import streamlit as st

import supabase_client
from components.branding import mascot_svg
from models.saas import CompanyRole, UserIdentity, normalize_email, parse_company_role
from services.request_control import governor, request_fingerprint


SESSION_USER_KEY = "auth_user"
SESSION_TOKEN_KEY = "auth_access_token"
SESSION_REFRESH_TOKEN_KEY = "auth_refresh_token"
ACTIVE_COMPANY_KEY = "active_company_id"
SUPPORT_ACCESS_COMPANY_KEY = "support_access_company_id"
SUPPORT_ACCESS_ISSUED_AT_KEY = "support_access_issued_at"
SUPPORT_ACCESS_GRANT_KEY = "support_access_grant"
SUPPORT_ACCESS_MAX_AGE_SECONDS = 8 * 60 * 60
RECOVERY_SESSION_KEY = "password_recovery_session_active"
PASSWORD_RESET_PUBLIC_MESSAGE = "If an account exists for that email, password-reset instructions will be sent."
logger = logging.getLogger(__name__)
_SUPPORT_ACCESS_SIGNING_KEY = secrets.token_bytes(32)

# These values are presentation/request state, never durable workspace data.
# They must not cross an account or company boundary, even within one
# Streamlit browser session.
WORKSPACE_BOUND_STATE_KEYS = (
    "sme_chat",
    "sme_chat_input_nonce",
    "last_user_query",
    "last_intent",
    "last_role_query",
    "last_results",
    "last_role_criteria",
    "last_recommendation",
    "last_comparison",
    "last_result_ids",
    "last_ranked_candidate_ids",
    "selected_candidate_ids",
    "last_ambiguous_candidate_ids",
    "last_requested_role",
    "last_result_limit",
    "sme_scout_mode",
    "last_completed_import_fingerprint",
    "profile_enrichment_dry_run",
    "profile_enrichment_selected_candidate_ids",
    "profile_enrichment_selected_candidate_ids_widget",
    "profile_enrichment_clear_after_success",
    "profile_enrichment_confirmation",
    "profile_enrichment_second_confirmation",
    "prepared_people_export_hash",
    "prepared_people_export_csv",
    "ai_config_message",
    "company_gemini_key_nonce",
    "new_company_invitation_token",
    "active_navigation_page",
    "workspace_nav_choice",
    "platform_nav_choice",
    "platform_admin_mode",
    "real_role",
    "preview_role",
    "preview_company_id",
)
WORKSPACE_STATE_OWNER_KEY = "workspace_state_owner"


def clear_workspace_bound_state() -> None:
    """Remove all transient company state, including scoped widget values."""
    for key in WORKSPACE_BOUND_STATE_KEYS:
        st.session_state.pop(key, None)
    for key in list(st.session_state):
        if str(key).startswith((
            "company_gemini_api_key_",
            "join_code_value_",
            "prepare_export_",
            "prepared_export_",
            "prepared_people_export_",
            "workspace:",
        )):
            st.session_state.pop(key, None)


def activate_workspace(user: UserIdentity, company_id: str) -> None:
    """Bind this browser session to one user/company and purge prior scope."""
    target = (str(user.user_id), str(company_id))
    previous = st.session_state.get(WORKSPACE_STATE_OWNER_KEY)
    if previous != target:
        clear_workspace_bound_state()
        st.session_state[WORKSPACE_STATE_OWNER_KEY] = target
    st.session_state[ACTIVE_COMPANY_KEY] = str(company_id)


def workspace_state_key(user_id: str, company_id: str, key: str) -> str:
    """Return a stable, collision-free key for transient tenant UI state."""
    return f"workspace:{user_id}:{company_id}:{key}"


def get_workspace_state(user_id: str, company_id: str, key: str, default: Any = None) -> Any:
    scoped = workspace_state_key(user_id, company_id, key)
    return st.session_state.get(scoped, st.session_state.get(key, default))


def set_workspace_state(user_id: str, company_id: str, key: str, value: Any) -> None:
    st.session_state[workspace_state_key(user_id, company_id, key)] = value
    # Compatibility aliases are never used as the authoritative state and are
    # cleared at every workspace/account boundary.
    st.session_state[key] = value


def pop_workspace_state(user_id: str, company_id: str, key: str, default: Any = None) -> Any:
    st.session_state.pop(key, None)
    return st.session_state.pop(workspace_state_key(user_id, company_id, key), default)


def _local_auth_allowed(email: str) -> bool:
    enabled = os.getenv("SME_ENABLE_LOCAL_AUTH", "").strip().lower() == "true"
    allowed_email = normalize_email(os.getenv("SME_LOCAL_AUTH_EMAIL", ""))
    return enabled and bool(allowed_email) and normalize_email(email) == allowed_email


@dataclass(frozen=True)
class AuthResult:
    ok: bool
    message: str = ""
    user: UserIdentity | None = None


def _supabase_auth_configured() -> bool:
    cfg = supabase_client.get_config()
    return bool(cfg.url and cfg.publishable_key)


def _decode_jwt_payload(token: str) -> dict[str, Any]:
    try:
        _header, payload, _signature = token.split(".", 2)
        padded = payload + "=" * (-len(payload) % 4)
        decoded = base64.urlsafe_b64decode(padded.encode("ascii"))
        data = json.loads(decoded.decode("utf-8"))
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _field(obj: Any, name: str, default: Any = "") -> Any:
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _access_token_expired(token: str, *, now: float | None = None) -> bool:
    payload = _decode_jwt_payload(token)
    if not payload:
        return True
    try:
        expires_at = float(payload.get("exp"))
    except (TypeError, ValueError):
        return True
    return expires_at <= (time.time() if now is None else now)


def _clear_local_auth_state() -> None:
    clear_workspace_bound_state()
    for key in (
        SESSION_USER_KEY,
        SESSION_TOKEN_KEY,
        SESSION_REFRESH_TOKEN_KEY,
        RECOVERY_SESSION_KEY,
        ACTIVE_COMPANY_KEY,
        SUPPORT_ACCESS_COMPANY_KEY,
        SUPPORT_ACCESS_ISSUED_AT_KEY,
        SUPPORT_ACCESS_GRANT_KEY,
        "active_tenant_id",
        "active_tenant_slug",
        WORKSPACE_STATE_OWNER_KEY,
    ):
        st.session_state.pop(key, None)


def _stored_user_identity() -> UserIdentity | None:
    data = st.session_state.get(SESSION_USER_KEY)
    if isinstance(data, UserIdentity):
        return data
    if isinstance(data, dict) and data.get("email"):
        try:
            actual_role = parse_company_role(data.get("actual_role")) if data.get("actual_role") else None
        except ValueError:
            actual_role = None
        return UserIdentity(
            str(data.get("user_id") or data.get("id") or data["email"]),
            str(data["email"]),
            str(data.get("display_name") or ""),
            actual_role,
            str(data.get("app_status") or "active"),
        )
    return None


def _identity_from_supabase_user(user: Any, *, display_name: str = "") -> UserIdentity | None:
    email = normalize_email(str(_field(user, "email", "") or ""))
    user_id = str(_field(user, "id", "") or _field(user, "user_id", "") or email)
    if not (email and user_id):
        return None
    return UserIdentity(user_id, email, display_name)


def _hydrate_actual_role(client: Any, user: UserIdentity) -> UserIdentity:
    table = getattr(client, "table", None)
    if not callable(table):
        # Some non-Supabase adapters (including the local/test auth adapter)
        # expose Auth only. Preserve the already-established identity there;
        # production Supabase clients always expose PostgREST via ``table``.
        return user
    try:
        response = (
            table("user_profiles")
            .select("actual_role,app_status")
            .eq("user_id", user.user_id)
            .limit(1)
            .execute()
        )
        rows = getattr(response, "data", None) or []
        role = parse_company_role(rows[0].get("actual_role")) if rows else None
        app_status = str(rows[0].get("app_status") or "active") if rows else "active"
    except Exception:
        role = None
        # Failing open here would let a deactivated account keep an existing
        # session when profile-status lookup is unavailable.
        app_status = "deactivated"
    return UserIdentity(user.user_id, user.email, user.display_name, role, app_status)


def _session_from_response(response: Any) -> Any:
    return _field(response, "session", None) or response


def _user_from_refresh_response(client: Any, response: Any, access_token: str, *, display_name: str = "") -> UserIdentity | None:
    session = _session_from_response(response)
    user = _field(response, "user", None) or _field(session, "user", None)
    identity = _identity_from_supabase_user(user, display_name=display_name) if user is not None else None
    if identity is not None:
        return identity
    get_user = getattr(client.auth, "get_user", None)
    if get_user is None or not access_token:
        return None
    try:
        user_response = get_user(access_token)
    except TypeError:
        user_response = get_user()
    user = _field(user_response, "user", user_response)
    return _identity_from_supabase_user(user, display_name=display_name)


def _same_authenticated_user(expected: UserIdentity, actual: UserIdentity) -> bool:
    if expected.normalized_email and actual.normalized_email and expected.normalized_email != actual.normalized_email:
        return False
    if expected.user_id and expected.user_id != expected.normalized_email:
        return expected.user_id == actual.user_id
    return bool(expected.normalized_email and expected.normalized_email == actual.normalized_email)


def _support_access_signature(user_id: str, company_id: str, issued_at: float) -> str:
    payload = f"{user_id}\0{company_id}\0{issued_at!r}".encode("utf-8")
    return hmac.new(_SUPPORT_ACCESS_SIGNING_KEY, payload, hashlib.sha256).hexdigest()


def clear_support_access() -> None:
    for key in (SUPPORT_ACCESS_COMPANY_KEY, SUPPORT_ACCESS_ISSUED_AT_KEY, SUPPORT_ACCESS_GRANT_KEY):
        st.session_state.pop(key, None)


def begin_support_access(user: UserIdentity, company_id: str, *, now: float | None = None) -> None:
    if not user.is_platform_owner:
        raise PermissionError("Audited support access is available only to Platform Owners.")
    company_id = str(company_id or "").strip()
    if not company_id:
        raise ValueError("A support workspace is required.")
    issued_at = time.time() if now is None else float(now)
    activate_workspace(user, company_id)
    st.session_state[SUPPORT_ACCESS_COMPANY_KEY] = company_id
    st.session_state[SUPPORT_ACCESS_ISSUED_AT_KEY] = issued_at
    st.session_state[SUPPORT_ACCESS_GRANT_KEY] = _support_access_signature(user.user_id, company_id, issued_at)


def support_access_is_current(
    user: UserIdentity,
    company_id: str,
    *,
    now: float | None = None,
    max_age_seconds: int = SUPPORT_ACCESS_MAX_AGE_SECONDS,
) -> bool:
    company_id = str(company_id or "")
    if not user.is_platform_owner or st.session_state.get(SUPPORT_ACCESS_COMPANY_KEY) != company_id:
        return False
    try:
        issued_at = float(st.session_state.get(SUPPORT_ACCESS_ISSUED_AT_KEY))
    except (TypeError, ValueError):
        return False
    age = (time.time() if now is None else float(now)) - issued_at
    if age < 0 or age > max_age_seconds:
        return False
    expected = _support_access_signature(user.user_id, company_id, issued_at)
    supplied = str(st.session_state.get(SUPPORT_ACCESS_GRANT_KEY, "") or "")
    return bool(supplied) and hmac.compare_digest(supplied, expected)


def _preserve_only_authorized_support_state(user: UserIdentity) -> None:
    support_company = str(st.session_state.get(SUPPORT_ACCESS_COMPANY_KEY, "") or "")
    active_company = str(st.session_state.get(ACTIVE_COMPANY_KEY, "") or "")
    if not (support_company and support_company == active_company and support_access_is_current(user, support_company)):
        clear_support_access()


def _refresh_stored_supabase_session(access_token: str, refresh_token: str, expected_user: UserIdentity) -> bool:
    client = supabase_client.get_client(admin=False)
    if client is None:
        return False
    try:
        refresh_session = getattr(client.auth, "refresh_session", None)
        if refresh_session is not None:
            try:
                response = refresh_session(refresh_token)
            except TypeError:
                response = refresh_session()
        elif hasattr(client.auth, "set_session"):
            response = client.auth.set_session(access_token, refresh_token)
        else:
            return False
        session = _session_from_response(response)
        new_access_token = str(_field(session, "access_token", "") or "")
        new_refresh_token = str(_field(session, "refresh_token", "") or "")
        if not new_access_token:
            return False
        refreshed_user = _user_from_refresh_response(client, response, new_access_token, display_name=expected_user.display_name)
        if refreshed_user is None or not _same_authenticated_user(expected_user, refreshed_user):
            return False
        refreshed_user = _hydrate_actual_role(client, refreshed_user)
        if not refreshed_user.is_active:
            return False
        st.session_state[SESSION_USER_KEY] = refreshed_user
        st.session_state[SESSION_TOKEN_KEY] = new_access_token
        if new_refresh_token:
            st.session_state[SESSION_REFRESH_TOKEN_KEY] = new_refresh_token
        _preserve_only_authorized_support_state(refreshed_user)
        return True
    except Exception:
        return False


def _stored_session_is_valid() -> bool:
    if not _supabase_auth_configured():
        return True
    token = str(st.session_state.get(SESSION_TOKEN_KEY, "") or "")
    if token and not _access_token_expired(token):
        return True
    refresh_token = str(st.session_state.get(SESSION_REFRESH_TOKEN_KEY, "") or "")
    expected_user = _stored_user_identity()
    if refresh_token and expected_user is not None and _refresh_stored_supabase_session(token, refresh_token, expected_user):
        return True
    _clear_local_auth_state()
    return False


def current_user() -> UserIdentity | None:
    if not _stored_session_is_valid():
        return None
    user = _stored_user_identity()
    if user is None:
        return None
    if _supabase_auth_configured():
        client = supabase_client.get_client(admin=False)
        if client is not None:
            user = _hydrate_actual_role(client, user)
            if not user.is_active:
                _clear_local_auth_state()
                return None
            st.session_state[SESSION_USER_KEY] = user
    return user


def _store_auth(
    user_id: str,
    email: str,
    display_name: str = "",
    access_token: str = "",
    refresh_token: str = "",
    *,
    client: Any = None,
) -> UserIdentity:
    user = UserIdentity(user_id=user_id, email=normalize_email(email), display_name=display_name)
    previous = _stored_user_identity()
    previous_scope = st.session_state.get(WORKSPACE_STATE_OWNER_KEY)
    if (previous is not None and previous.user_id != user.user_id) or (
        isinstance(previous_scope, tuple) and previous_scope and previous_scope[0] != user.user_id
    ):
        _clear_local_auth_state()
    if client is not None:
        user = _hydrate_actual_role(client, user)
    st.session_state[SESSION_USER_KEY] = user
    if access_token:
        st.session_state[SESSION_TOKEN_KEY] = access_token
    if refresh_token:
        st.session_state[SESSION_REFRESH_TOKEN_KEY] = refresh_token
    return user


def sign_up(email: str, password: str, display_name: str = "") -> AuthResult:
    email = normalize_email(email)
    if not email or not password:
        return AuthResult(False, "Enter an email and password.")
    decision = governor.consume("public-auth", request_fingerprint("signup", email), "signup")
    if not decision.allowed:
        return AuthResult(False, "Too many account creation attempts. Try again later.")
    client = supabase_client.get_client(admin=False)
    if client is None:
        return AuthResult(False, "Authentication is not configured.")
    try:
        response = client.auth.sign_up({"email": email, "password": password})
    except Exception:
        return AuthResult(False, "Unable to create that account.")
    user = getattr(response, "user", None)
    session = getattr(response, "session", None)
    if user is None:
        return AuthResult(True, "Check your email to confirm your account.")
    access_token = str(getattr(session, "access_token", "") or "")
    refresh_token = str(getattr(session, "refresh_token", "") or "")
    identity = _store_auth(str(user.id), email, display_name, access_token, refresh_token, client=client)
    if not identity.is_active:
        _clear_local_auth_state()
        return AuthResult(False, "This application account is deactivated.")
    return AuthResult(True, "Account created.", identity)


def sign_in(email: str, password: str) -> AuthResult:
    email = normalize_email(email)
    if not email or not password:
        return AuthResult(False, "Enter an email and password.")
    identity_hash = request_fingerprint("authentication", email)
    decision = governor.consume("public-auth", identity_hash, "authentication")
    if not decision.allowed:
        return AuthResult(False, "Too many sign-in attempts. Try again later.")
    client = supabase_client.get_client(admin=False)
    if client is None:
        if _local_auth_allowed(email) and password == os.getenv("SME_LOCAL_AUTH_PASSWORD", "") and password:
            return AuthResult(True, "Signed in locally.", _store_auth(email, email))
        return AuthResult(False, "Authentication is not configured.")
    try:
        response = client.auth.sign_in_with_password({"email": email, "password": password})
    except Exception:
        return AuthResult(False, "Email or password was not accepted.")
    user = getattr(response, "user", None)
    session = getattr(response, "session", None)
    if user is None:
        return AuthResult(False, "Email or password was not accepted.")
    token = str(getattr(session, "access_token", "") or "")
    refresh_token = str(getattr(session, "refresh_token", "") or "")
    identity = _store_auth(str(user.id), email, access_token=token, refresh_token=refresh_token, client=client)
    if not identity.is_active:
        _clear_local_auth_state()
        return AuthResult(False, "This application account is deactivated.")
    return AuthResult(True, "Signed in.", identity)


def request_password_reset(email: str) -> AuthResult:
    email = normalize_email(email)
    if not email or "@" not in email:
        return AuthResult(False, "Enter a valid email address.")
    decision = governor.consume("public-auth", request_fingerprint("password_reset", email), "password_reset")
    if not decision.allowed:
        return AuthResult(True, PASSWORD_RESET_PUBLIC_MESSAGE)
    client = supabase_client.get_client(admin=False)
    if client is None:
        logger.warning("Password reset provider is unavailable.")
        return AuthResult(True, PASSWORD_RESET_PUBLIC_MESSAGE)
    try:
        redirect_to = password_reset_redirect_url()
        if redirect_to:
            reset = getattr(client.auth, "reset_password_for_email", None) or getattr(client.auth, "reset_password_email")
            reset(email, options={"redirect_to": redirect_to})
        else:
            reset = getattr(client.auth, "reset_password_for_email", None) or getattr(client.auth, "reset_password_email")
            reset(email)
    except Exception:
        logger.warning("Password reset provider request failed.")
    return AuthResult(True, PASSWORD_RESET_PUBLIC_MESSAGE)


def password_reset_redirect_url() -> str:
    for key in ("SME_PASSWORD_RESET_REDIRECT_URL", "APP_BASE_URL", "STREAMLIT_APP_URL"):
        value = os.getenv(key, "").strip()
        if value:
            return value
    return ""


def _query_value(query_params: Any, key: str) -> str:
    try:
        value = query_params.get(key, "")
    except Exception:
        return ""
    if isinstance(value, list | tuple):
        value = value[0] if value else ""
    return str(value or "").strip()


def recovery_callback_from_query(query_params: Any) -> dict[str, str]:
    params = {
        "code": _query_value(query_params, "code"),
        "token_hash": _query_value(query_params, "token_hash") or _query_value(query_params, "token"),
        "email": normalize_email(_query_value(query_params, "email")),
        "type": _query_value(query_params, "type"),
        "error": _query_value(query_params, "error") or _query_value(query_params, "error_code"),
    }
    has_recovery_marker = params["type"] == "recovery" or bool(params["code"] or params["token_hash"] or params["error"])
    return params if has_recovery_marker else {}


def _session_tokens(response: Any) -> tuple[str, str]:
    session = getattr(response, "session", None)
    return (
        str(getattr(session, "access_token", "") or ""),
        str(getattr(session, "refresh_token", "") or ""),
    )


def _establish_recovery_session(*, code: str = "", token_hash: str = "", email: str = "") -> AuthResult:
    client = supabase_client.get_client(admin=False)
    if client is None:
        return AuthResult(False, "Password reset is not configured.")
    try:
        if code:
            if not hasattr(client.auth, "exchange_code_for_session"):
                return AuthResult(False, "That recovery link is invalid or expired.")
            response = client.auth.exchange_code_for_session({"auth_code": code})
        elif token_hash:
            payload = {"token_hash": token_hash, "type": "recovery"}
            if email:
                payload["email"] = email
            response = client.auth.verify_otp(payload)
        else:
            return AuthResult(False, "That recovery link is invalid or expired.")
    except Exception:
        return AuthResult(False, "That recovery link is invalid or expired.")
    access_token, refresh_token = _session_tokens(response)
    if not (access_token and refresh_token):
        return AuthResult(False, "That recovery link is invalid or expired.")
    st.session_state[SESSION_TOKEN_KEY] = access_token
    st.session_state[SESSION_REFRESH_TOKEN_KEY] = refresh_token
    st.session_state[RECOVERY_SESSION_KEY] = True
    return AuthResult(True, "")


def begin_password_recovery_from_query(query_params: Any) -> AuthResult | None:
    params = recovery_callback_from_query(query_params)
    if not params:
        return None
    if params.get("error"):
        return AuthResult(False, "That recovery link is invalid or expired.")
    return _establish_recovery_session(
        code=params.get("code", ""),
        token_hash=params.get("token_hash", ""),
        email=params.get("email", ""),
    )


def complete_password_reset(new_password: str, *, code: str = "", token_hash: str = "", email: str = "", access_token: str = "", refresh_token: str = "") -> AuthResult:
    if not new_password:
        return AuthResult(False, "Enter a new password.")
    if len(new_password) < 8:
        return AuthResult(False, "Use at least 8 characters.")
    if code or token_hash:
        recovery = _establish_recovery_session(code=code, token_hash=token_hash, email=email)
        if not recovery.ok:
            return recovery
    client = supabase_client.get_client(admin=False)
    if client is None:
        return AuthResult(False, "Password reset is not configured.")
    try:
        session_access_token = access_token or str(st.session_state.get(SESSION_TOKEN_KEY, "") or "")
        session_refresh_token = refresh_token or str(st.session_state.get(SESSION_REFRESH_TOKEN_KEY, "") or "")
        if session_access_token and session_refresh_token and hasattr(client.auth, "set_session"):
            access_token = session_access_token
            refresh_token = session_refresh_token
            client.auth.set_session(access_token, refresh_token)
        response = client.auth.update_user({"password": new_password})
    except Exception:
        return AuthResult(False, "That recovery link is invalid or expired.")
    user = getattr(response, "user", None)
    if user is not None:
        email = str(getattr(user, "email", "") or "")
        user_id = str(getattr(user, "id", "") or email)
        if email and user_id:
            _store_auth(user_id, email, access_token=access_token, refresh_token=refresh_token)
    st.session_state.pop(RECOVERY_SESSION_KEY, None)
    return AuthResult(True, "Password updated. Sign in with the new password.")


def sign_out() -> None:
    client = supabase_client.get_client(admin=False)
    if client is not None:
        try:
            client.auth.sign_out()
        except Exception:
            pass
    _clear_local_auth_state()


def leave_workspace() -> None:
    clear_workspace_bound_state()
    for key in (
        ACTIVE_COMPANY_KEY,
        SUPPORT_ACCESS_COMPANY_KEY,
        SUPPORT_ACCESS_ISSUED_AT_KEY,
        SUPPORT_ACCESS_GRANT_KEY,
        "active_tenant_id",
        "active_tenant_slug",
        WORKSPACE_STATE_OWNER_KEY,
    ):
        st.session_state.pop(key, None)


def render_auth_screen() -> UserIdentity | None:
    st.markdown(mascot_svg(76), unsafe_allow_html=True)
    st.title("SME Finder")
    st.caption("Find trusted expertise across your company. Sign in to choose a workspace.")
    query_params = getattr(st, "query_params", {})
    recovery_result = begin_password_recovery_from_query(query_params)
    if recovery_result is not None:
        try:
            st.query_params.clear()
        except Exception:
            pass
        if not recovery_result.ok:
            st.error(recovery_result.message)
            return current_user()
    if st.session_state.get(RECOVERY_SESSION_KEY):
        with st.form("complete_password_reset"):
            new_password = st.text_input("New password", type="password")
            submitted = st.form_submit_button("Update password", type="primary")
        if submitted:
            result = complete_password_reset(new_password)
            if result.ok:
                st.success(result.message)
            else:
                st.error(result.message)
        return current_user()
    mode = st.radio("Account", ["Sign in", "Sign up", "Forgot password"], horizontal=True, label_visibility="collapsed")
    if mode == "Sign in":
        with st.form("signin"):
            email = st.text_input("Email")
            password = st.text_input("Password", type="password")
            submitted = st.form_submit_button("Sign in", type="primary")
        if submitted:
            result = sign_in(email, password)
            if result.ok:
                st.success(result.message)
                st.rerun()
            st.error(result.message)
    elif mode == "Sign up":
        with st.form("signup"):
            display_name = st.text_input("Name")
            email = st.text_input("Email")
            password = st.text_input("Password", type="password")
            submitted = st.form_submit_button("Create account", type="primary")
        if submitted:
            result = sign_up(email, password, display_name)
            if result.ok:
                st.success(result.message)
                st.rerun()
            st.error(result.message)
    else:
        with st.form("reset"):
            email = st.text_input("Email")
            submitted = st.form_submit_button("Send reset email")
        if submitted:
            result = request_password_reset(email)
            if result.ok:
                st.success(result.message)
            else:
                st.error(result.message)
    return current_user()


def session_snapshot() -> dict[str, Any]:
    user = current_user()
    return {
        "authenticated": user is not None,
        "email": user.email if user else "",
        "active_company_id": st.session_state.get(ACTIVE_COMPANY_KEY, ""),
    }

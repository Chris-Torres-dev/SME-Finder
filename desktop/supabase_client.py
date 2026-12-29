from __future__ import annotations

import os
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

import httpx
import streamlit as st

import desktop_config


DEFAULT_TENANT_SLUG = "workspace" if desktop_config.is_packaged() else "demo_organization"
DEFAULT_TENANT_NAME = "SME Finder Workspace" if desktop_config.is_packaged() else "Demo Organization"


def _secret(name: str, default: str = "") -> str:
    try:
        value = st.secrets.get(name, "")
    except Exception:
        value = ""
    return str(value or os.getenv(name, default) or "").strip()


def _preferred_secret(preferred: str, legacy: str, default: str = "") -> str:
    return _secret(preferred) or _secret(legacy, default)


@dataclass(frozen=True)
class SupabaseConfig:
    url: str
    publishable_key: str
    secret_key: str
    tenant_slug: str
    tenant_name: str

    @property
    def anon_key(self) -> str:
        """Temporary compatibility alias for callers using the legacy name."""
        return self.publishable_key

    @property
    def service_role_key(self) -> str:
        """Temporary compatibility alias for callers using the legacy name."""
        return self.secret_key

    @property
    def configured(self) -> bool:
        return bool(self.url and self.publishable_key)

    @property
    def server_configured(self) -> bool:
        return bool(self.url and self.secret_key)


@dataclass(frozen=True)
class Tenant:
    id: str
    slug: str
    name: str


def get_config() -> SupabaseConfig:
    # Packaged local-only sessions must not inherit a developer's or previous
    # customer's hosted credentials from the environment or Streamlit secrets.
    if desktop_config.is_packaged() and st.session_state.get("sme_local_workspace_active", False) is True:
        return SupabaseConfig("", "", "", "local-workspace", "Local Workspace")
    return SupabaseConfig(
        url=_secret("SUPABASE_URL"),
        publishable_key=_secret("SUPABASE_PUBLISHABLE_KEY") or _secret("SUPABASE_ANON_KEY"),
        secret_key=_secret("SUPABASE_SECRET_KEY") or _secret("SUPABASE_SERVICE_ROLE_KEY"),
        tenant_slug=_secret("DEFAULT_TENANT_SLUG", DEFAULT_TENANT_SLUG) or DEFAULT_TENANT_SLUG,
        tenant_name=_secret("DEFAULT_TENANT_NAME", DEFAULT_TENANT_NAME) or DEFAULT_TENANT_NAME,
    )


def _create_client(url: str, key: str):
    from supabase import ClientOptions, create_client

    query_timeout = _query_timeout_seconds()
    function_timeout = _function_timeout_seconds()
    proxy_timeout = _gemini_proxy_timeout_seconds()
    return create_client(
        url,
        key,
        options=ClientOptions(
            postgrest_client_timeout=query_timeout,
            function_client_timeout=function_timeout,
            httpx_client=httpx.Client(
                http2=False,
                follow_redirects=True,
                event_hooks={
                    "request": [_service_timeout_hook(query_timeout, function_timeout, proxy_timeout)],
                },
            ),
        ),
    )


def _service_timeout_hook(query_timeout: float, function_timeout: float, gemini_proxy_timeout: float | None = None):
    """Apply independent timeouts while retaining the HTTP/2-safe client.

    supabase-py 2.31 ignores its per-service timeout options when a shared
    HTTPX client is supplied. The shared client is intentional because HTTP/2
    caused connection resets in staging, so apply the intended bounds at the
    HTTPX request boundary instead. Other Supabase services retain HTTPX's
    existing default timeout.
    """
    postgrest_timeout = httpx.Timeout(query_timeout).as_dict()
    functions_timeout = httpx.Timeout(function_timeout).as_dict()
    proxy_timeout = httpx.Timeout(
        _gemini_proxy_timeout_seconds() if gemini_proxy_timeout is None else gemini_proxy_timeout
    ).as_dict()

    def apply_timeout(request: httpx.Request) -> None:
        path = f"{request.url.path.rstrip('/')}/"
        if "/functions/v1/gemini-proxy/" in path:
            request.extensions["timeout"] = proxy_timeout.copy()
        elif "/functions/v1/" in path:
            request.extensions["timeout"] = functions_timeout.copy()
        elif "/rest/v1/" in path:
            request.extensions["timeout"] = postgrest_timeout.copy()

    return apply_timeout


def _query_timeout_seconds() -> float:
    raw = _preferred_secret("SME_SUPABASE_QUERY_TIMEOUT_SECONDS", "SMI_SUPABASE_QUERY_TIMEOUT_SECONDS", "20")
    try:
        value = float(raw)
    except (TypeError, ValueError):
        value = 20.0
    return min(60.0, max(5.0, value))


def _function_timeout_seconds() -> float:
    """Keep hosted Edge Function calls beyond the proxy's 55-second deadline."""
    raw = _preferred_secret("SME_SUPABASE_FUNCTION_TIMEOUT_SECONDS", "SMI_SUPABASE_FUNCTION_TIMEOUT_SECONDS", "70")
    try:
        value = float(raw)
    except (TypeError, ValueError):
        value = 70.0
    return min(120.0, max(60.0, value))


def _gemini_proxy_timeout_seconds() -> float:
    """Bound hosted AI transport near the provider's 30-second policy."""
    raw = _preferred_secret("SME_GEMINI_PROXY_TIMEOUT_SECONDS", "SMI_GEMINI_PROXY_TIMEOUT_SECONDS", "35")
    try:
        value = float(raw)
    except (TypeError, ValueError):
        value = 35.0
    return min(55.0, max(5.0, value))


def _session_access_token() -> str:
    try:
        return str(st.session_state.get("auth_access_token") or "")
    except Exception:
        return ""


def get_client(admin: bool = False):
    """Return a publishable-key client bound to the caller's session JWT.

    The application has no service-role client. Every runtime operation,
    including company AI credential retrieval, runs as the signed-in user
    against SECURITY DEFINER RPCs that re-derive authorization from auth.uid().
    """
    if admin:
        raise ValueError("Privileged Supabase access is not available to the application.")
    cfg = get_config()
    if not (cfg.url and cfg.publishable_key):
        return None
    client = _create_client(cfg.url, cfg.publishable_key)
    token = _session_access_token()
    if token:
        try:
            client.postgrest.auth(token)
        except Exception:
            pass
        # PostgREST and Edge Functions maintain separate request clients in
        # supabase-py. Bind the same user JWT to Functions explicitly so the
        # gemini-proxy can authenticate the caller; setting only PostgREST's
        # auth header does not authorize function invocations.
        try:
            set_auth = getattr(getattr(client, "functions", None), "set_auth", None)
            if callable(set_auth):
                set_auth(token)
        except Exception:
            pass
    return client


def _execute(request) -> Any:
    response = request.execute()
    return getattr(response, "data", None)


@lru_cache(maxsize=8)
def get_tenant(slug: str | None = None) -> Tenant | None:
    cfg = get_config()
    if not cfg.configured:
        return None
    tenant_slug = slug or cfg.tenant_slug or DEFAULT_TENANT_SLUG
    client = get_client(admin=False)
    if client is None:
        return None
    data = _execute(client.table("tenants").select("id,slug,name").eq("slug", tenant_slug).limit(1))
    if data:
        row = data[0]
        return Tenant(id=str(row["id"]), slug=str(row.get("slug") or tenant_slug), name=str(row.get("name") or cfg.tenant_name or tenant_slug))
    return None


def get_tenant_id(slug: str | None = None) -> str | None:
    tenant = get_tenant(slug)
    return tenant.id if tenant else None

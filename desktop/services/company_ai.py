from __future__ import annotations

from typing import Any

import cloud_db
from models.saas import TenantContext, UserIdentity
from providers.base import ProviderConfig
from services.provider_keys import assert_can_manage_company_ai


def provider_status(backend: cloud_db.Backend) -> ProviderConfig:
    return backend.ai_provider_status()


def save_or_replace_gemini(
    backend: cloud_db.Backend,
    context: TenantContext,
    user: UserIdentity,
    *,
    api_key: str,
    extraction_model: str,
    chat_model: str,
    tester: Any | None = None,
) -> ProviderConfig:
    assert_can_manage_company_ai(context, user)
    return backend.save_ai_provider_config(
        api_key=api_key,
        extraction_model=extraction_model,
        chat_model=chat_model,
        tester=tester,
    )


def update_gemini_models(
    backend: cloud_db.Backend,
    context: TenantContext,
    user: UserIdentity,
    *,
    extraction_model: str,
    chat_model: str,
    tester: Any | None = None,
) -> ProviderConfig:
    assert_can_manage_company_ai(context, user)
    return backend.update_ai_provider_models(
        extraction_model=extraction_model,
        chat_model=chat_model,
        tester=tester,
    )


def disconnect_provider(backend: cloud_db.Backend, context: TenantContext, user: UserIdentity) -> None:
    assert_can_manage_company_ai(context, user)
    backend.disconnect_ai_provider()

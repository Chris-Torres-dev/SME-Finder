from __future__ import annotations

import socket
from pathlib import Path

import pytest

import cloud_db
import desktop_config
from models.saas import ProviderKind
from pages import scout


def test_fresh_local_workspace_has_no_provider_and_skips_inherited_web(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv(desktop_config.PACKAGED_ENV, "1")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setenv("WEB_SEARCH_ENABLED", "true")
    monkeypatch.setenv("GEMINI_API_KEY", "synthetic-key-not-used")
    monkeypatch.setattr(scout.st, "session_state", {"sme_local_workspace_active": True})

    def deny_network(*args, **kwargs):
        raise AssertionError("Local-only search attempted a network connection")

    monkeypatch.setattr(socket.socket, "connect", deny_network)
    monkeypatch.setattr(socket.socket, "connect_ex", deny_network)
    monkeypatch.setattr(cloud_db, "GeminiProvider", deny_network)
    backend = cloud_db.Backend("sqlite", cloud_db.TenantContext(
        id="local-workspace", slug="local-workspace", name="Local Workspace"
    ))
    status = backend.ai_provider_status()
    assert status.provider == ProviderKind.NONE
    assert status.configured is False
    assert backend.runtime_gemini_provider() is None

    # This prompt normally requests live research, but local mode must not use
    # a deployment-wide key even when one is present in the environment.
    question = "Search the web for current requirements for a Python engineer"
    assert not scout._deployment_role_research_requested(question, ai_mode=True)
    answer, _updates, _matches = scout._deterministic_search(
        question, [{"id": "synthetic-1", "canonical_name": "Alex Example",
                    "resume_info": "Python engineer with data analysis experience"}],
        role_research_provider=None,
        use_web_role_research=scout._deployment_role_research_requested(question, ai_mode=True),
    )
    assert answer


def test_hosted_web_research_opt_in_behavior_is_preserved(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(desktop_config.PACKAGED_ENV, "1")
    monkeypatch.setattr(scout.st, "session_state", {})
    question = "Search the web for current requirements for a Python engineer"
    assert scout._deployment_role_research_requested(question, ai_mode=True)
    assert not scout._deployment_role_research_requested(question, ai_mode=False)

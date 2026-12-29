from __future__ import annotations

import html
import os
import re
import subprocess
from pathlib import Path

from environment_compat import preferred_environment_value


FALLBACK_BUILD_ID = "local-build-20260626-company-ai-byok"
SAFE_SHA = re.compile(r"^[0-9a-fA-F]{7,40}$")
SHA_ENVIRONMENT_KEYS = ("SME_BUILD_SHA", "SMI_BUILD_SHA", "GITHUB_SHA", "STREAMLIT_GIT_COMMIT")


def build_sha(root: str | Path | None = None, *, include_environment: bool = True) -> str:
    """Return the exact checked-out Git SHA, or an empty string outside a Git checkout."""
    if include_environment:
        for key in SHA_ENVIRONMENT_KEYS:
            value = os.getenv(key, "").strip()
            if SAFE_SHA.fullmatch(value):
                return value.lower()
    repo_root = Path(root or __file__).resolve()
    if repo_root.is_file():
        repo_root = repo_root.parent
    try:
        result = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=repo_root,
            text=True,
            capture_output=True,
            timeout=2,
            check=False,
        )
    except Exception:
        return ""
    sha = result.stdout.strip()
    return sha if result.returncode == 0 and SAFE_SHA.fullmatch(sha) else ""


def build_identifier(root: str | Path | None = None) -> str:
    sha = build_sha(root)
    return sha[:8] if sha else FALLBACK_BUILD_ID


def deployment_diagnostic_html(root: str | Path | None = None) -> str | None:
    """Return an invisible staging-only marker for controlled deployment verification."""
    if preferred_environment_value("SME_ENVIRONMENT", "SMI_ENVIRONMENT").lower() != "staging":
        return None
    sha = build_sha(root, include_environment=False) or "unknown"
    return (
        '<span id="sme-deployment-diagnostic" data-environment="staging" '
        f'data-build-sha="{html.escape(sha, quote=True)}" hidden aria-hidden="true"></span>'
    )


def deployment_marker(root: str | Path | None = None) -> str | None:
    if preferred_environment_value("SME_ENVIRONMENT", "SMI_ENVIRONMENT").lower() != "staging":
        return None
    sha = build_sha(root)
    return f"Staging build: `{sha[:12] if sha else 'unknown'}`"

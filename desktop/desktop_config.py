from __future__ import annotations

import base64
import json
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping
from urllib.parse import urlsplit


PACKAGED_ENV = "SME_FINDER_PACKAGED"
CONFIG_FILENAME = "config.json"
LOCAL_MODE_FILENAME = "local-workspace.json"
APP_DIRECTORY_NAME = "SME Finder"

ALLOWED_FIELDS = frozenset(
    {
        "supabase_url",
        "supabase_publishable_key",
        "workspace_slug",
        "workspace_name",
        "app_base_url",
        "password_reset_redirect_url",
        "query_timeout_seconds",
        "function_timeout_seconds",
    }
)
FORBIDDEN_FIELD_MARKERS = (
    "service_role",
    "secret_key",
    "database_password",
    "provider_key",
    "gemini_api_key",
    "google_api_key",
    "openai_api_key",
    "github_token",
    "signing_key",
    "encryption_secret",
)
FORBIDDEN_ENVIRONMENT_KEYS = (
    "SUPABASE_SECRET_KEY",
    "SUPABASE_SERVICE_ROLE_KEY",
    "SME_PROVIDER_KEY_ENCRYPTION_SECRET",
    "SMI_PROVIDER_KEY_ENCRYPTION_SECRET",
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
    "OPENAI_API_KEY",
    "SME_LOCAL_AUTH_PASSWORD",
)
ENVIRONMENT_MAP = {
    "supabase_url": "SUPABASE_URL",
    "supabase_publishable_key": "SUPABASE_PUBLISHABLE_KEY",
    "workspace_slug": "DEFAULT_TENANT_SLUG",
    "workspace_name": "DEFAULT_TENANT_NAME",
    "app_base_url": "APP_BASE_URL",
    "password_reset_redirect_url": "SME_PASSWORD_RESET_REDIRECT_URL",
    "query_timeout_seconds": "SME_SUPABASE_QUERY_TIMEOUT_SECONDS",
    "function_timeout_seconds": "SME_SUPABASE_FUNCTION_TIMEOUT_SECONDS",
}


class DesktopConfigError(RuntimeError):
    pass


@dataclass(frozen=True)
class ClientConfig:
    supabase_url: str
    supabase_publishable_key: str
    workspace_slug: str = ""
    workspace_name: str = ""
    app_base_url: str = ""
    password_reset_redirect_url: str = ""
    query_timeout_seconds: int | None = None
    function_timeout_seconds: int | None = None

    def environment_values(self) -> dict[str, str]:
        values: dict[str, str] = {}
        for field_name, environment_name in ENVIRONMENT_MAP.items():
            value = getattr(self, field_name)
            if value not in (None, ""):
                values[environment_name] = str(value)
        return values


def is_packaged() -> bool:
    return bool(getattr(sys, "frozen", False)) or os.getenv(PACKAGED_ENV, "").strip() == "1"


def appdata_root(environment: Mapping[str, str] | None = None) -> Path:
    source = os.environ if environment is None else environment
    local_appdata = str(source.get("LOCALAPPDATA", "") or "").strip()
    if not local_appdata:
        raise DesktopConfigError("The Windows local application-data directory is unavailable.")
    return Path(local_appdata).expanduser().resolve() / APP_DIRECTORY_NAME


def config_path(environment: Mapping[str, str] | None = None) -> Path:
    return appdata_root(environment) / CONFIG_FILENAME


def local_mode_path(environment: Mapping[str, str] | None = None) -> Path:
    return appdata_root(environment) / LOCAL_MODE_FILENAME


def local_workspace_enabled(environment: Mapping[str, str] | None = None) -> bool:
    """Check explicit local opt-in. Invalid state must not grant local access."""
    path = local_mode_path(environment)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return False
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise DesktopConfigError("Local workspace configuration cannot be read.") from exc
    if payload != {"version": 1, "mode": "local"}:
        raise DesktopConfigError("Local workspace configuration is invalid.")
    return True


def enable_local_workspace(environment: Mapping[str, str] | None = None) -> None:
    """Opt in without overwriting any existing workspace or hosted configuration."""
    if config_path(environment).exists():
        raise DesktopConfigError("Hosted configuration already exists.")
    path = local_mode_path(environment)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with path.open("x", encoding="utf-8") as stream:
            json.dump({"version": 1, "mode": "local"}, stream)
    except FileExistsError:
        if not local_workspace_enabled(environment):
            raise DesktopConfigError("Local workspace configuration already exists.")


def local_database_path(environment: Mapping[str, str] | None = None) -> Path:
    """Keep the new local workspace separate from legacy databases."""
    return appdata_root(environment) / "Data" / "LocalWorkspace" / "sme_finder.sqlite3"


def local_workspace_name(new_name: str | None = None) -> str:
    """Read or atomically update the single local workspace's display name."""
    import sqlite3
    from contextlib import closing

    if not local_workspace_enabled():
        raise DesktopConfigError("Local workspace is disabled.")
    if new_name is not None:
        new_name = new_name.strip()
        if not 1 <= len(new_name) <= 80 or not new_name.isprintable():
            raise ValueError("Enter a workspace name with 1 to 80 printable characters.")
    path = local_database_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(path)) as conn, conn:
            conn.execute("CREATE TABLE IF NOT EXISTS local_workspace_settings "
                         "(id INTEGER PRIMARY KEY CHECK(id = 1), name TEXT NOT NULL)")
            if new_name is not None:
                conn.execute("INSERT INTO local_workspace_settings VALUES (1, ?) "
                             "ON CONFLICT(id) DO UPDATE SET name = excluded.name", (new_name,))
            row = conn.execute("SELECT name FROM local_workspace_settings WHERE id = 1").fetchone()
            return row[0] if row else "Local Workspace"
    except (OSError, sqlite3.Error) as exc:
        raise DesktopConfigError("Local workspace settings are unavailable.") from exc


def _validate_https_url(value: object, field_name: str, *, required: bool) -> str:
    text = str(value or "").strip()
    if not text and not required:
        return ""
    try:
        parsed = urlsplit(text)
    except ValueError as exc:
        raise DesktopConfigError(f"{field_name} must be a valid HTTPS URL.") from exc
    if parsed.scheme.lower() != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise DesktopConfigError(f"{field_name} must be a credential-free HTTPS URL.")
    return text.rstrip("/")


def _jwt_role(value: str) -> str:
    parts = value.split(".")
    if len(parts) != 3:
        return ""
    try:
        padded = parts[1] + "=" * (-len(parts[1]) % 4)
        payload = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
    except Exception:
        return ""
    return str(payload.get("role") or "").strip().lower() if isinstance(payload, dict) else ""


def _validate_publishable_key(value: object) -> str:
    key = str(value or "").strip()
    if not key:
        raise DesktopConfigError("supabase_publishable_key is required.")
    if len(key) > 4096:
        raise DesktopConfigError("supabase_publishable_key is invalid.")
    if key.lower().startswith("sb_secret_") or _jwt_role(key) == "service_role":
        raise DesktopConfigError("A service-role or secret key is not accepted by the desktop client.")
    return key


def _optional_text(value: object, field_name: str, *, max_length: int = 200) -> str:
    text = str(value or "").strip()
    if len(text) > max_length or any(char in text for char in ("\r", "\n", "\x00")):
        raise DesktopConfigError(f"{field_name} is invalid.")
    return text


def _optional_timeout(value: object, field_name: str, minimum: int, maximum: int) -> int | None:
    if value in (None, ""):
        return None
    if isinstance(value, bool):
        raise DesktopConfigError(f"{field_name} must be an integer.")
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise DesktopConfigError(f"{field_name} must be an integer.") from exc
    if not minimum <= parsed <= maximum:
        raise DesktopConfigError(f"{field_name} is outside the permitted range.")
    return parsed


def parse_client_config(payload: object) -> ClientConfig:
    if not isinstance(payload, dict):
        raise DesktopConfigError("Desktop configuration must be a JSON object.")
    values = {str(key).strip().lower(): value for key, value in payload.items()}
    forbidden = [key for key in values if any(marker in key for marker in FORBIDDEN_FIELD_MARKERS)]
    if forbidden:
        raise DesktopConfigError("Desktop configuration contains a server-side-only field.")
    unknown = set(values) - ALLOWED_FIELDS
    if unknown:
        raise DesktopConfigError("Desktop configuration contains an unsupported field.")
    return ClientConfig(
        supabase_url=_validate_https_url(values.get("supabase_url"), "supabase_url", required=True),
        supabase_publishable_key=_validate_publishable_key(values.get("supabase_publishable_key")),
        workspace_slug=_optional_text(values.get("workspace_slug"), "workspace_slug", max_length=100),
        workspace_name=_optional_text(values.get("workspace_name"), "workspace_name"),
        app_base_url=_validate_https_url(values.get("app_base_url"), "app_base_url", required=False),
        password_reset_redirect_url=_validate_https_url(
            values.get("password_reset_redirect_url"), "password_reset_redirect_url", required=False
        ),
        query_timeout_seconds=_optional_timeout(values.get("query_timeout_seconds"), "query_timeout_seconds", 5, 60),
        function_timeout_seconds=_optional_timeout(
            values.get("function_timeout_seconds"), "function_timeout_seconds", 60, 120
        ),
    )


def load_client_config(path: str | Path | None = None) -> ClientConfig | None:
    target = Path(path) if path is not None else config_path()
    if not target.exists():
        return None
    try:
        payload = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise DesktopConfigError("Desktop configuration could not be read as valid JSON.") from exc
    return parse_client_config(payload)


def clear_server_secrets(environment: dict[str, str] | None = None) -> None:
    target = os.environ if environment is None else environment
    for key in FORBIDDEN_ENVIRONMENT_KEYS:
        target.pop(key, None)


def apply_client_config(config: ClientConfig, environment: dict[str, str] | None = None) -> None:
    target = os.environ if environment is None else environment
    clear_server_secrets(target)
    for key, value in config.environment_values().items():
        target[key] = value

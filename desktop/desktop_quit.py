from __future__ import annotations

import hmac
import json
import os
from pathlib import Path
import threading
from typing import Any, Callable, Mapping

import desktop_config


QUIT_LABEL = "Quit SME Finder"
QUIT_PROMPT = "Quit SME Finder?"
QUIT_EXPLANATION = "This will close the SME Finder application on this computer."
QUIT_CONFIRMED_KEY = "desktop_quit_confirmed"
QUIT_CONFIRMATION_KEY = "desktop_quit_confirmation_visible"
QUIT_SCHEDULED_KEY = "desktop_quit_scheduled"
MINIMUM_TOKEN_LENGTH = 32


def shutdown_runtime_paths(environment: Mapping[str, str] | None = None) -> tuple[Path, Path, Path]:
    runtime = desktop_config.appdata_root(environment) / "Runtime"
    return runtime / "instance.json", runtime / "shutdown.request", runtime / "shutdown.token"


def read_instance_payload(path: Path) -> dict[str, int | str] | None:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        state: dict[str, int | str] = {
            "launcher_pid": int(payload["launcher_pid"]),
            "process_root_pid": int(payload["process_root_pid"]),
            "server_pid": int(payload["server_pid"]),
            "port": int(payload["port"]),
            "version": str(payload["version"]),
        }
    except (OSError, KeyError, TypeError, ValueError, json.JSONDecodeError):
        return None
    integers = (state["launcher_pid"], state["process_root_pid"], state["server_pid"], state["port"])
    if not all(isinstance(value, int) and value > 0 for value in integers):
        return None
    if not 1 <= int(state["port"]) <= 65535 or int(state["port"]) == 8501 or not state["version"]:
        return None
    return state


def read_shutdown_token(path: Path) -> str:
    try:
        token = path.read_text(encoding="ascii").strip()
    except (OSError, UnicodeError):
        return ""
    return token if len(token) >= MINIMUM_TOKEN_LENGTH else ""


def request_is_authorized(
    request_path: Path,
    token_path: Path,
    expected_state: Mapping[str, int | str],
) -> bool:
    token = read_shutdown_token(token_path)
    if not token:
        return False
    try:
        request = json.loads(request_path.read_text(encoding="utf-8"))
        supplied_token = str(request.pop("token"))
    except (OSError, KeyError, TypeError, ValueError, json.JSONDecodeError, AttributeError):
        return False
    if not hmac.compare_digest(supplied_token, token):
        return False
    required = ("launcher_pid", "process_root_pid", "server_pid", "port", "version")
    return all(request.get(key) == expected_state.get(key) for key in required)


def write_shutdown_request(
    *,
    environment: Mapping[str, str] | None = None,
    state_path: Path | None = None,
    request_path: Path | None = None,
    token_path: Path | None = None,
) -> bool:
    if not desktop_config.is_packaged():
        return False
    if state_path is None or request_path is None or token_path is None:
        default_state, default_request, default_token = shutdown_runtime_paths(environment)
        state_path = state_path or default_state
        request_path = request_path or default_request
        token_path = token_path or default_token
    state = read_instance_payload(state_path)
    token = read_shutdown_token(token_path)
    if state is None or not token or request_path.parent != state_path.parent or token_path.parent != state_path.parent:
        return False
    payload: dict[str, int | str] = {**state, "token": token}
    temporary = request_path.with_suffix(".tmp")
    try:
        temporary.write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")
        temporary.replace(request_path)
    except OSError:
        temporary.unlink(missing_ok=True)
        return False
    return True


def quit_available(environment: Mapping[str, str] | None = None) -> bool:
    if not desktop_config.is_packaged():
        return False
    state_path, _request_path, token_path = shutdown_runtime_paths(environment)
    return read_instance_payload(state_path) is not None and bool(read_shutdown_token(token_path))


def quit_confirmed() -> bool:
    import streamlit as st

    return quit_available() and bool(st.session_state.get(QUIT_CONFIRMED_KEY))


def _show_confirmation() -> None:
    import streamlit as st

    st.session_state[QUIT_CONFIRMATION_KEY] = True


def _cancel_quit() -> None:
    import streamlit as st

    st.session_state.pop(QUIT_CONFIRMATION_KEY, None)
    st.session_state.pop(QUIT_CONFIRMED_KEY, None)


def _confirm_quit() -> None:
    import streamlit as st

    st.session_state.pop(QUIT_CONFIRMATION_KEY, None)
    st.session_state[QUIT_CONFIRMED_KEY] = True


def render_quit_control() -> None:
    import streamlit as st

    if not quit_available():
        return
    st.sidebar.divider()
    if not st.session_state.get(QUIT_CONFIRMATION_KEY):
        st.sidebar.button(QUIT_LABEL, key="desktop_quit_open", on_click=_show_confirmation)
        return
    st.sidebar.markdown(f"**{QUIT_PROMPT}**")
    st.sidebar.caption(QUIT_EXPLANATION)
    cancel_column, quit_column = st.sidebar.columns(2)
    cancel_column.button("Cancel", key="desktop_quit_cancel", on_click=_cancel_quit)
    quit_column.button(QUIT_LABEL, key="desktop_quit_confirm", type="primary", on_click=_confirm_quit)


def schedule_shutdown_request(
    *,
    delay_seconds: float = 2.0,
    timer_factory: Callable[..., threading.Timer] = threading.Timer,
) -> bool:
    import streamlit as st

    if st.session_state.get(QUIT_SCHEDULED_KEY) or not quit_available():
        return False
    timer = timer_factory(max(0.0, delay_seconds), write_shutdown_request)
    timer.daemon = True
    timer.start()
    st.session_state[QUIT_SCHEDULED_KEY] = True
    return True


def render_closed_page() -> None:
    import streamlit as st

    st.title("SME Finder has closed.")
    st.info("You can close this browser tab.")
    already_scheduled = bool(st.session_state.get(QUIT_SCHEDULED_KEY))
    if not already_scheduled and not schedule_shutdown_request():
        st.error("SME Finder could not complete the close request. Contact your SME Finder support channel.")

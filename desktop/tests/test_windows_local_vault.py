"""Only synthetic values. No credential material or remote calls needed."""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys

import pytest

import desktop_config
from security import windows_vault


@pytest.mark.skipif(sys.platform != "win32", reason="Windows account protection")
def test_packaged_vault_across_processes(tmp_path: Path):
    env = os.environ.copy()
    desktop_config.clear_server_secrets(env)
    env.update({desktop_config.PACKAGED_ENV: "1", "LOCALAPPDATA": str(tmp_path),
                "SME_DB_PATH": str(tmp_path / "unused.sqlite3"), "PYTHONUTF8": "1"})
    script = r"""
import sys, socket
def deny(*args, **kwargs):
    raise AssertionError("Unexpected network call")
socket.socket.connect = deny
socket.create_connection = deny
import streamlit as st
import cloud_db, db, desktop_config
from security.windows_vault import PREFIX
st.session_state = {"sme_local_workspace_active": True}
action = sys.argv[1]
if action == "save":
    desktop_config.enable_local_workspace()
assert desktop_config.local_workspace_enabled()
tenant = cloud_db.TenantContext("local-workspace", "local-workspace", "Local Workspace")
backend = cloud_db.Backend("sqlite", tenant, can_manage=True)
class FakeTester:
    def test_connection(self):
        return True

def save(key):
    backend.save_ai_provider_config(api_key=key, extraction_model="gemini-2.5-flash",
        chat_model="gemini-2.5-flash-lite", tester=FakeTester())
    with db.get_conn() as conn:
        row, = conn.execute("SELECT encrypted_secret FROM local_vault_secrets").fetchall()
        assert row[0].startswith(PREFIX) and key not in row[0]
    assert key.encode() not in desktop_config.local_database_path().read_bytes()

if action == "save":
    save("synthetic-test-key-original")
elif action == "replace":
    assert backend._runtime_gemini_key() == "synthetic-test-key-original"
    assert backend.runtime_gemini_provider() is not None
    save("synthetic-test-key-replacement")
else:
    assert backend._runtime_gemini_key() == "synthetic-test-key-replacement"
    backend.disconnect_ai_provider()
    assert backend.runtime_gemini_provider() is None
    with db.get_conn() as conn:
        assert conn.execute("SELECT COUNT(*) FROM local_vault_secrets").fetchone()[0] == 0
"""
    for action in ("save", "replace", "disconnect"):
        run = subprocess.run([sys.executable, "-c", script, action], env=env,
                             cwd=Path(__file__).resolve().parents[1],
                             capture_output=True, text=True, timeout=45)
        assert run.returncode == 0, run.stderr
    assert not (tmp_path / "unused.sqlite3").exists()


def test_unknown_or_unreadable_vault_needs_reconnection():
    for saved in ("legacy-opaque-value", windows_vault.PREFIX + "invalid!"):
        with pytest.raises(windows_vault.VaultError, match="Reconnect Gemini"):
            windows_vault.read_key(saved)


def test_local_ai_controls_available_to_windows_owner(tmp_path, monkeypatch):
    from streamlit.testing.v1 import AppTest
    monkeypatch.setenv(desktop_config.PACKAGED_ENV, "1")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    desktop_config.enable_local_workspace()
    app = AppTest.from_file(str(Path(__file__).resolve().parents[1] / "app.py"), default_timeout=30).run()
    next(r for r in app.sidebar.radio if "Usage" in r.options).set_value("Usage").run()
    assert not app.exception
    assert not app.error
    assert any("Windows protects the saved key" in c.value for c in app.caption)
    assert any(t.label == "Gemini API key" and not t.value for t in app.text_input)
    assert any(b.label == "Save and test connection" and b.disabled for b in app.button)

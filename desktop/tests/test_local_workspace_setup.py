from __future__ import annotations

import json
from pathlib import Path

import pytest

import desktop_config
import supabase_client


def test_explicit_local_setup_persists_and_uses_isolated_database(tmp_path: Path) -> None:
    environment = {"LOCALAPPDATA": str(tmp_path)}
    assert not desktop_config.local_workspace_enabled(environment)
    desktop_config.enable_local_workspace(environment)
    assert desktop_config.local_workspace_enabled(environment)
    assert desktop_config.local_database_path(environment) == (
        tmp_path / "SME Finder" / "Data" / "LocalWorkspace" / "sme_finder.sqlite3"
    )
    # A subsequent start sees the same marker and a second opt-in is safe.
    desktop_config.enable_local_workspace(environment)
    assert desktop_config.local_workspace_enabled(environment)


@pytest.mark.parametrize("payload", [[], {}, {"mode": "local"}, {"mode": "hosted", "version": 1}])
def test_invalid_local_marker_fails_closed(tmp_path: Path, payload: object) -> None:
    environment = {"LOCALAPPDATA": str(tmp_path)}
    marker = desktop_config.local_mode_path(environment)
    marker.parent.mkdir(parents=True)
    marker.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(desktop_config.DesktopConfigError):
        desktop_config.local_workspace_enabled(environment)


def test_local_setup_never_replaces_hosted_configuration(tmp_path: Path) -> None:
    environment = {"LOCALAPPDATA": str(tmp_path)}
    config = desktop_config.config_path(environment)
    config.parent.mkdir(parents=True)
    config.write_text('{"test": "preserve"}', encoding="utf-8")
    with pytest.raises(desktop_config.DesktopConfigError):
        desktop_config.enable_local_workspace(environment)
    assert config.read_text(encoding="utf-8") == '{"test": "preserve"}'
    assert not desktop_config.local_mode_path(environment).exists()


def test_local_mode_does_not_inherit_supabase_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(desktop_config.PACKAGED_ENV, "1")
    monkeypatch.setenv("SUPABASE_URL", "https://synthetic.example.invalid")
    monkeypatch.setenv("SUPABASE_PUBLISHABLE_KEY", "synthetic")
    monkeypatch.setattr(supabase_client.st, "session_state", {"sme_local_workspace_active": True})
    assert not supabase_client.get_config().configured
    # Clearing the local-mode guard leaves the existing hosted path unchanged.
    monkeypatch.setattr(supabase_client.st, "session_state", {})
    assert supabase_client.get_config().configured


def test_first_run_local_workspace_and_restart(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from streamlit.testing.v1 import AppTest
    import db

    monkeypatch.setenv(desktop_config.PACKAGED_ENV, "1")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "unused.sqlite3"))
    app_path = Path(__file__).resolve().parents[1] / "app.py"
    first = AppTest.from_file(str(app_path), default_timeout=30).run()
    assert not first.exception
    assert any(button.label == "Create local workspace" for button in first.button)
    next(button for button in first.button if button.label == "Create local workspace").click().run()
    assert not first.exception
    assert desktop_config.local_workspace_enabled()
    assert db.DB_PATH == str(tmp_path / "unused.sqlite3")
    assert desktop_config.local_database_path().exists()
    assert any("Local workspace" in caption.value for caption in first.sidebar.caption)
    next(r for r in first.sidebar.radio if "Company Settings" in r.options).set_value("Company Settings").run()
    assert not first.exception
    next(t for t in first.text_input if t.label == "Workspace name").input("  Research Team  ")
    next(b for b in first.button if b.label == "Save name").click().run()
    assert not first.exception
    assert desktop_config.local_workspace_name() == "Research Team"
    for invalid in ("   ", "x" * 81, "bad\nname"):
        with pytest.raises(ValueError):
            desktop_config.local_workspace_name(invalid)
    restarted = AppTest.from_file(str(app_path), default_timeout=30).run()
    assert any("Research Team" in caption.value for caption in restarted.sidebar.caption)
    assert not restarted.exception
    assert not any(button.label == "Create local workspace" for button in restarted.button)

    # A hosted config introduced into the same browser session must not reuse
    # the synthetic local identity or local workspace state.
    desktop_config.config_path().write_text(json.dumps({
        "supabase_url": "https://synthetic.example.invalid",
        "supabase_publishable_key": "synthetic-publishable-key",
    }), encoding="utf-8")
    first.run()
    assert not first.exception
    assert not first.session_state.filtered_state.get("sme_local_workspace_active")
    assert not first.session_state.filtered_state.get("auth_user")
    assert not any("Local workspace" in caption.value for caption in first.sidebar.caption)


def test_local_app_opens_people_database(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from streamlit.testing.v1 import AppTest

    monkeypatch.setenv(desktop_config.PACKAGED_ENV, "1")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    desktop_config.enable_local_workspace()
    app_path = Path(__file__).resolve().parents[1] / "app.py"
    app = AppTest.from_file(str(app_path), default_timeout=30).run()
    assert not app.exception

    navigation = next(radio for radio in app.sidebar.radio if "People Database" in radio.options)
    navigation.set_value("People Database").run()
    assert not app.exception
    assert any(title.value == "People Database" for title in app.title)

    next(field for field in app.text_input if field.label == "Name").input("Synthetic Person")
    next(button for button in app.button if button.label == "Create person").click().run()
    assert not app.exception
    assert not app.error
    table = app.dataframe[0].value
    assert table["Name"].tolist() == ["Synthetic Person"]
    assert table["Review status"].tolist() == ["Cleared"]

    next(radio for radio in app.sidebar.radio if "Dashboard" in radio.options).set_value("Dashboard").run()
    assert not app.exception
    assert app.dataframe[0].value["Name"].tolist() == ["Synthetic Person"]


def test_local_app_document_to_csv_after_restart(tmp_path, monkeypatch):
    from streamlit.testing.v1 import AppTest
    import db
    import socket
    import csv
    import io

    def deny(*args, **kwargs):
        raise AssertionError("Unexpected network access")

    monkeypatch.setattr(socket.socket, "connect", deny)
    monkeypatch.setenv(desktop_config.PACKAGED_ENV, "1")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "unused.sqlite3"))
    desktop_config.enable_local_workspace()

    def open_import():
        app = AppTest.from_file(str(Path(__file__).resolve().parents[1] / "app.py"), default_timeout=30).run()
        next(r for r in app.sidebar.radio if "Import / Export" in r.options).set_value("Import / Export").run()
        assert not app.exception
        return app

    app = open_import()
    app.file_uploader[0].set_value((("casey.txt", b"Casey Sample\nData Analyst\nSkills\nPython, SQL\n", "text/plain"),)).run()
    assert not next(c for c in app.checkbox if "Use Gemini" in c.label).value
    next(c for c in app.checkbox if "Use Gemini" in c.label).check().run()
    next(b for b in app.button if b.label == "Analyze and add candidates").click().run()
    assert not app.exception
    assert any("Connect Gemini" in e.value for e in app.error)
    next(c for c in app.checkbox if "Use Gemini" in c.label).uncheck().run()
    next(b for b in app.button if b.label == "Analyze and add candidates").click().run()
    assert not app.exception
    assert not app.error
    assert next(m.value for m in app.metric if m.label == "Candidates added") == "1"
    app = open_import()
    next(b for b in app.button if b.label == "Prepare Seven-section CSV").click().run()
    assert not app.exception
    assert not app.error
    payload = next(v for k, v in app.session_state.filtered_state.items() if "prepared_export_seven_section_csv_payload" in k)
    row, = csv.DictReader(io.StringIO(payload))
    assert row["Name"] == "Casey Sample"
    assert "Python" in row["Skills"]
    assert not (tmp_path / "unused.sqlite3").exists()

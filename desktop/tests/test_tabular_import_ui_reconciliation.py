"""Rendered tabular-import regression for post-candidate provenance failures."""

from __future__ import annotations

from pathlib import Path

from streamlit.testing.v1 import AppTest


UI_SCRIPT = r'''
from types import SimpleNamespace
import cloud_db
from pages import import_export

class Backend:
    tenant = SimpleNamespace(name="Test Workspace")
    tenant_id = "test-workspace"
    actor_user_id = "test-user"
    candidate_rows_committed = False
    def runtime_gemini_provider(self): return None
    def record_usage_event(self, *args, **kwargs): pass
    def upsert_roster_with_report(self, *args, **kwargs):
        self.candidate_rows_committed = True
        reconciliation = {
            "input_rows": 1, "source_rows": 1, "accepted_rows": 1,
            "imported_rows": 0, "blank_name_rows": 0, "blocked_name_rows": 0,
            "duplicate_collision_rows": 0, "failed_rows": 0, "skipped_rows": 0,
            "attempted_candidate_rows": 1, "candidate_records_confirmed": 1,
            "candidate_records_not_confirmed": 0, "provenance_complete_rows": 0,
            "provenance_incomplete_rows": 1,
            "failed_operation_category": "profile_source_content_insert",
            "diagnostic_id": "a1b2c3d4e5", "partial": True, "reconciled": False,
            "warning": "This batch may be partial. Do not retry blindly; review the existing records before retrying.",
        }
        raise cloud_db.PartialImportError(reconciliation, RuntimeError("private source text"))
    def export_payloads(self): return {"csv": "", "json": "[]", "markdown": "", "excel": b""}
    def compatible_roster_export_frame(self):
        import pandas as pd
        return pd.DataFrame()
    def record_export(self, *args, **kwargs): pass

backend = Backend()
import_export.render(backend, can_manage=True)
'''


def test_tabular_import_ui_displays_sanitized_partial_reconciliation_without_success(monkeypatch):
    from pages import import_export
    from services.request_control import RequestDecision

    monkeypatch.setattr(import_export.auth, "get_workspace_state", lambda *args, **kwargs: None)
    monkeypatch.setattr(import_export.auth, "set_workspace_state", lambda *args, **kwargs: None)
    monkeypatch.setattr(import_export, "_consume_request_budget", lambda *args, **kwargs: RequestDecision(True, 1))
    app = AppTest.from_string(UI_SCRIPT, default_timeout=10).run()
    assert not app.exception

    app.file_uploader[0].set_value((
        "seven-sections.csv",
        b"Name,Skills\nSynthetic Candidate,Python\n",
        "text/csv",
    )).run()
    review_checkbox = next(item for item in app.checkbox if item.label.startswith("I reviewed the selected tabular"))
    review_checkbox.set_value(True).run()
    process = next(item for item in app.button if item.label == "Process tabular imports")
    process.click().run()

    rendered_errors = "\n".join(item.value for item in app.error)
    reconciliation = app.dataframe[-1].value.to_string(index=False)
    assert not app.exception
    assert not app.success
    assert "a1b2c3d4e5" in reconciliation
    assert "Candidate records confirmed present" in reconciliation
    assert "Provenance-incomplete rows" in reconciliation
    assert "This batch may be partial" in rendered_errors
    assert "Do not retry blindly" in rendered_errors
    assert "Synthetic Candidate" not in rendered_errors
    assert "private source text" not in rendered_errors


def test_partial_import_handler_precedes_generic_handler_in_tabular_loop():
    source = Path("pages/import_export.py").read_text(encoding="utf-8")
    loop_start = source.index("for uploaded in table_uploads:")
    partial_handler = source.index("except cloud_db.PartialImportError as exc:", loop_start)
    generic_handler = source.index("except Exception as exc:", partial_handler)
    assert partial_handler < generic_handler

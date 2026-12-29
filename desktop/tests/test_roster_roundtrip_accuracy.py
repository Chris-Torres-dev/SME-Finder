"""Round-trip actual workbook bytes through independent local SQLite databases."""
from __future__ import annotations

import io
import socket

import pandas as pd
import pytest

import cloud_db
import db
from imports.processing import normalize_tabular_import
from imports.schema_mapping import preview_dataframe
from pages.import_export import _frame_to_xlsx_bytes, _read_table_upload


class Upload(io.BytesIO):
    name = "synthetic-roster.xlsx"

    def __init__(self, data):
        super().__init__(data)
        self.size = len(data)


def _import_workbook(backend, data):
    frame = _read_table_upload(Upload(data))
    normalized, report = normalize_tabular_import(
        frame, preview_dataframe(frame).suggested_mapping, source_name=Upload.name
    )
    backend.upsert_roster(normalized.to_dict("records"), Upload.name)
    return report


@pytest.mark.parametrize("extension", ["xlsx", "csv"])
def test_spreadsheet_seven_section_roundtrip_and_duplicate_reimport(tmp_path, monkeypatch, extension):
    monkeypatch.setattr(Upload, "name", f"synthetic-roster.{extension}")
    def encode(frame):
        return _frame_to_xlsx_bytes(frame) if extension == "xlsx" else frame.to_csv(index=False).encode("utf-8")
    def deny_network(*args, **kwargs):
        raise AssertionError("Offline workbook processing attempted network access")

    monkeypatch.setattr(socket.socket, "connect", deny_network)
    monkeypatch.setattr(socket, "create_connection", deny_network)
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "source.sqlite3"))
    cloud_db._ensure_sqlite_roster_schema()
    tenant = cloud_db.TenantContext("local-workspace", "local-workspace", "Local Workspace")
    source = cloud_db.Backend("sqlite", tenant, can_manage=True)
    rows = [
        {"Name": "Morgan Sample", "Source": "morgan-resume.pdf", "Information": "morgan@example.test",
         "Title": "Data Engineer", "Experience": "Built Python data pipelines at Example Co",
         "Education": "BSc Computer Science", "Skills": "Python; SQL"},
        {"Name": "Taylor Example", "Source": "synthetic profile", "Information": "taylor@example.test",
         "Title": "Designer", "Experience": "Created accessible interfaces", "Education": "BA Design", "Skills": "Figma; Research"},
    ]
    original_workbook = encode(pd.DataFrame(rows))
    _import_workbook(source, original_workbook)
    assert len(source.list_candidates()) == 2
    exported = source.seven_section_export_frame()
    assert "morgan-resume.pdf" in exported.set_index("Name").loc["Morgan Sample", "Source"]
    exported_workbook = encode(exported)

    # Re-importing the same file into the same workspace must not add duplicates.
    _import_workbook(source, original_workbook)
    assert len(source.list_candidates()) == 2

    # A separate SQLite file is an independent receiving installation.
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "destination.sqlite3"))
    cloud_db._ensure_sqlite_roster_schema()
    destination = cloud_db.Backend("sqlite", tenant, can_manage=True)
    _import_workbook(destination, exported_workbook)
    assert len(destination.list_candidates()) == 2
    result = destination.seven_section_export_frame().set_index("Name")
    for row in rows:
        for field in ("Source", "Information", "Title", "Experience", "Education"):
            assert row[field] in result.loc[row["Name"], field], (row["Name"], field, result.loc[row["Name"], field])
        for skill in row["Skills"].split("; "):
            assert skill in result.loc[row["Name"], "Skills"], (row["Name"], skill)

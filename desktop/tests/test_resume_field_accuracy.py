"""Synthetic end-to-end field accuracy tests, with no external providers."""

import io
import json

import fitz
import pytest
from docx import Document

import cloud_db
import db
from pages.import_export import process_document_uploads


class Upload(io.BytesIO):
    def __init__(self, name, content):
        super().__init__(content)
        self.name = name
        self.size = len(content)


@pytest.fixture
def backend(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "synthetic.sqlite3"))
    cloud_db._ensure_sqlite_roster_schema()
    result = cloud_db.Backend(
        "sqlite", cloud_db.TenantContext("accuracy", "accuracy", "Synthetic"),
        can_manage=True,
    )
    monkeypatch.setattr(result, "runtime_gemini_provider", lambda: None)
    return result


def make_pdf():
    document = fitz.open()
    page = document.new_page()
    # Deliberately place text in a different insertion order than visual order.
    for y, text in [(180, "Skills"), (200, "Python, SQL"),
                    (80, "avery.vale@example.test | (202) 555-0198"),
                    (50, "Avery Vale"), (120, "Experience"),
                    (140, "Data Analyst at Example Labs")]:
        page.insert_text((72, y), text)
    content = document.tobytes()
    document.close()
    return content


def make_docx():
    document = Document()
    document.add_paragraph("Jordan Vale")
    document.add_paragraph("jordan.vale@example.test | (202) 555-0199")
    document.add_paragraph("Skills")
    table = document.add_table(rows=1, cols=1)
    table.cell(0, 0).text = "Python, SQL"
    document.add_paragraph("Experience")
    document.add_paragraph("Data Analyst at Example Labs")
    output = io.BytesIO()
    document.save(output)
    return output.getvalue()


@pytest.mark.parametrize(
    ("filename", "content_factory", "name", "email", "phone"),
    [("resume.pdf", make_pdf, "Avery Vale", "avery.vale@example.test", "2025550198"),
     ("resume.docx", make_docx, "Jordan Vale", "jordan.vale@example.test", "2025550199")],
)
def test_document_upload_stores_identity_contact_and_skills(
    backend, filename, content_factory, name, email, phone
):
    result = process_document_uploads([Upload(filename, content_factory())], backend)
    assert not result["failures"]
    candidates = backend.list_candidates()
    assert len(candidates) == 1
    candidate = candidates[0]
    assert candidate["canonical_name"] == name
    assert candidate["email"] == email
    assert "".join(c for c in candidate["phone"] if c.isdigit()) == phone
    skills = json.loads(candidate["skills_json"])
    assert {"python", "sql"}.issubset({item.casefold() for item in skills})


def test_two_document_formats_do_not_mix_candidate_contact_fields(backend):
    result = process_document_uploads(
        [Upload("avery.pdf", make_pdf()), Upload("jordan.docx", make_docx())], backend
    )
    assert not result["failures"]
    records = {item["canonical_name"]: item for item in backend.list_candidates()}
    assert set(records) == {"Avery Vale", "Jordan Vale"}
    assert records["Avery Vale"]["email"] == "avery.vale@example.test"
    assert records["Jordan Vale"]["email"] == "jordan.vale@example.test"

@pytest.mark.parametrize("mode", ["local", "ai", "unavailable"])
def test_explicit_parse_mode_and_export(backend, monkeypatch, mode):
    from providers.gemini import ProviderFailure

    calls = []

    class SyntheticGemini:
        extraction_model = "synthetic"
        def extract_candidate_json(self, text, *, filename=""):
            calls.append(filename)
            if mode == "unavailable":
                raise ProviderFailure("unavailable")
            return {
                "candidate_name": "Jordan Vale", "source_type": "resume",
                "resume_information": text, "linkedin_information": "",
                "searchable_skills": ["Python", "SQL"],
                "source_documents": [{"filename": filename}], "evidence_records": [],
            }

    def resolve():
        assert mode != "local", "Local imports must not open an AI connection"
        return SyntheticGemini()

    monkeypatch.setattr(backend, "runtime_gemini_provider", resolve)
    summary = process_document_uploads([Upload("jordan.docx", make_docx())], backend, use_ai=mode != "local")
    assert not summary["failures"], summary
    assert calls == ([] if mode == "local" else ["jordan.docx"])
    assert summary["ai_fallbacks"] == int(mode == "unavailable")
    assert summary["candidates_added"] == 1
    record, = backend.list_candidates()
    assert record["canonical_name"] == "Jordan Vale"
    assert record["email"] == "jordan.vale@example.test"
    assert "".join(c for c in record["phone"] if c.isdigit()) == "2025550199"
    exported = backend.seven_section_export_frame()
    assert exported["Name"].tolist() == ["Jordan Vale"]
    assert "Python" in exported.iloc[0]["Skills"]
    assert "SQL" in exported.iloc[0]["Skills"]


@pytest.mark.parametrize("identity, extra", [
    ("Jordan Vale", "\nReferences\nother@example.test | (202) 555-0111"),
    ("Other Person", ""),
])
def test_ai_contact_recovery_rejects_ambiguous_or_mismatched_identity(identity, extra):
    from imports.processing import row_from_document_text

    class PartialProvider:
        extraction_model = "synthetic"
        def extract_candidate_json(self, text, *, filename=""):
            return {"candidate_name": identity, "source_type": "resume",
                    "resume_information": "Analyst", "linkedin_information": "",
                    "source_documents": [{"filename": filename}], "evidence_records": []}

    text = "Jordan Vale\njordan.vale@example.test | (202) 555-0199\nData Analyst" + extra
    row = row_from_document_text(text, filename="resume.txt", suffix=".txt",
                                 skip_review=False, provider=PartialProvider())
    assert row["canonical_name"] == identity
    assert not row.get("email")
    assert not row.get("phone")

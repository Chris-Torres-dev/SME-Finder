"""Mixed synthetic resume batch: column reading, nested tables and OCR triage."""
import io
import json

import fitz
from docx import Document

import cloud_db
import db
import extractor
from pages.import_export import process_document_uploads


class Upload(io.BytesIO):
    def __init__(self, name, data):
        super().__init__(data)
        self.name = name
        self.size = len(data)


def _columns():
    with fitz.open() as document:
        page = document.new_page(width=600, height=800)
        # Columns written right-first and interleaved at identical baselines.
        for x, y, text in [
            (320, 120, "Skills"), (35, 120, "Experience"),
            (320, 140, "Rust, Docker, Python"), (35, 140, "Developer at Sample Labs"),
            (35, 70, "casey@example.test"), (35, 50, "Casey Harper"),
        ]:
            page.insert_text((x, y), text)
        return document.tobytes()


def _nested_docx():
    doc = Document()
    header = doc.sections[0].header
    header.paragraphs[0].text = "Avery Morgan"
    header.add_paragraph("avery@example.test")
    table = doc.add_table(rows=2, cols=2)
    table.cell(0, 0).merge(table.cell(0, 1)).text = "Technical Skills"
    nested = table.cell(1, 0).add_table(rows=1, cols=1)
    nested.cell(0, 0).text = "PostgreSQL, Tableau"
    doc.add_paragraph("Education")
    doc.add_paragraph("Example College")
    result = io.BytesIO()
    doc.save(result)
    return result.getvalue()


def _scanned():
    with fitz.open() as original, fitz.open() as scan:
        source = original.new_page(width=300, height=400)
        source.insert_text((40, 60), "Scanned Candidate")
        page = scan.new_page(width=300, height=400)
        page.insert_image(page.rect, pixmap=source.get_pixmap())
        return scan.tobytes()


def test_multicolumn_pdf_and_nested_docx_reading_order(tmp_path):
    pdf = tmp_path / "test.pdf"
    pdf.write_bytes(_columns())
    assert extractor.extract_pdf(str(pdf)).splitlines() == [
        "Casey Harper", "casey@example.test", "Experience",
        "Developer at Sample Labs", "Skills", "Rust, Docker, Python",
    ]
    docx = tmp_path / "test.docx"
    docx.write_bytes(_nested_docx())
    assert extractor.extract_docx(str(docx)).splitlines() == [
        "Avery Morgan", "avery@example.test", "Technical Skills",
        "PostgreSQL, Tableau", "Education", "Example College",
    ]


def test_mixed_batch_preserves_records_and_reports_scan(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "people.sqlite3"))
    cloud_db._ensure_sqlite_roster_schema()
    backend = cloud_db.Backend(
        "sqlite", cloud_db.TenantContext("complex", "complex", "Synthetic"),
        can_manage=True,
    )
    summary = process_document_uploads([
        Upload("columns.pdf", _columns()),
        Upload("Casey Harper Resume.pdf", _scanned()),
        Upload("nested.docx", _nested_docx()),
    ], backend, use_ai=False)
    assert summary["documents_analyzed"] == 3
    assert summary["candidates_added"] == 2
    assert len(summary["failures"]) == 1 and "OCR" in summary["failures"][0]
    people = {row["canonical_name"]: row for row in backend.list_candidates()}
    assert set(people) == {"Casey Harper", "Avery Morgan"}
    assert people["Casey Harper"]["email"] == "casey@example.test"
    exported = backend.seven_section_export_frame(candidates=list(people.values()))
    casey = exported.loc[exported["Name"] == "Casey Harper"].iloc[0]
    assert "Developer at Sample Labs" in casey["Experience"]
    assert people["Avery Morgan"]["email"] == "avery@example.test"
    assert set(json.loads(people["Casey Harper"]["skills_json"])) == {"Rust", "Docker", "Python"}
    assert set(json.loads(people["Avery Morgan"]["skills_json"])) == {"PostgreSQL", "Tableau"}

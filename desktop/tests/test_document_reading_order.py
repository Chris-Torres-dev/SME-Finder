"""Regression tests for synthetic document content written out of logical order."""

import fitz
from docx import Document

import extractor


def test_docx_tables_remain_between_neighboring_paragraphs(tmp_path):
    path = tmp_path / "ordered.docx"
    document = Document()
    document.add_paragraph("Avery Vale")
    table = document.add_table(rows=1, cols=2)
    table.cell(0, 0).text = "Skills"
    table.cell(0, 1).text = "Python"
    document.add_paragraph("Education")
    document.add_paragraph("Example University")
    document.save(path)

    text, error = extractor.extract_text(str(path))
    assert not error
    assert text.splitlines() == [
        "Avery Vale", "Skills | Python", "Education", "Example University"
    ]


def test_pdf_position_orders_text_with_reversed_content_stream(tmp_path):
    path = tmp_path / "ordered.pdf"
    document = fitz.open()
    page = document.new_page()
    page.insert_text((72, 200), "Education")
    page.insert_text((72, 50), "Avery Vale")
    page.insert_text((72, 120), "Skills: Python")
    document.save(path)
    document.close()

    text, error = extractor.extract_text(str(path))
    assert not error
    assert [line for line in text.splitlines() if line.strip()] == [
        "Avery Vale", "Skills: Python", "Education"
    ]


def test_pdf_preserves_text_stream_for_side_by_side_columns(tmp_path):
    path = tmp_path / "columns.pdf"
    document = fitz.open()
    page = document.new_page(width=600, height=800)
    for x, y, text in [
        (35, 50, "Avery Vale"), (35, 90, "Experience"),
        (35, 110, "Engineer"), (330, 90, "Skills"), (330, 110, "Python"),
    ]:
        page.insert_text((x, y), text)
    document.save(path)
    document.close()

    text, error = extractor.extract_text(str(path))
    assert not error
    assert text.splitlines() == ["Avery Vale", "Experience", "Engineer", "Skills", "Python"]

def test_centered_header_does_not_merge_resume_columns(tmp_path):
    path = tmp_path / "centered.pdf"
    with fitz.open() as doc:
        page = doc.new_page(width=600, height=800)
        for x, y, text in [
            (260, 45, "Casey Harper"), (246, 65, "casey@example.test"),
            (320, 120, "Skills"), (35, 120, "Experience"),
            (320, 140, "Rust, Docker"), (35, 140, "Developer at Sample Labs"),
        ]:
            page.insert_text((x, y), text)
        doc.save(path)
    assert extractor.extract_pdf(str(path)).splitlines() == [
        "Casey Harper", "casey@example.test", "Experience",
        "Developer at Sample Labs", "Skills", "Rust, Docker",
    ]

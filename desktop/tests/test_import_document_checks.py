"""Names, document types, roles, review routing and counts. All people are made up."""
import io
import unicodedata

import fitz
import pytest

import cloud_db
import db
import roster_service
from imports.processing import deterministic_extract_candidate, row_from_document_text
from pages.import_export import process_document_uploads


class Upload(io.BytesIO):
    def __init__(self, name, content):
        super().__init__(content if isinstance(content, bytes) else content.encode())
        self.name = name
        self.size = len(self.getvalue())


@pytest.fixture
def backend(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "checks.sqlite3"))
    cloud_db._ensure_sqlite_roster_schema()
    return cloud_db.Backend("sqlite", cloud_db.TenantContext("test", "test", "Test"), can_manage=True)


def load(backend, *files):
    return process_document_uploads([Upload(name, text) for name, text in files], backend, use_ai=False)


def extract(text, filename="upload.txt"):
    return deterministic_extract_candidate(text, filename=filename, source_type="TXT")


# --- 1. Headings are never names -------------------------------------------

HEADINGS = [
    "Curriculum Vitae", "CURRICULUM VITAE", "Curriculum Vitæ", "Resume", "Résumé", "R E S U M E",
    "Professional Summary", "Contact", "Contact Information", "Personal Details", "Personal Profile",
    "Career Objective", "Work History", "Core Competencies", "About Me", "Currículum Vítae",
    "Hoja de Vida", "Datos Personales", "Experiencia Laboral", "Expérience Professionnelle",
    "Informations Personnelles", "Persönliche Daten", "Beruflicher Werdegang", "Dados Pessoais",
]


@pytest.mark.parametrize("heading", HEADINGS)
def test_heading_is_skipped_and_the_name_below_it_is_used(heading):
    text = f"{heading}\nMaria Placeholder\nmaria@example.test\nSkills\nSQL\n"
    assert extract(text).candidate_name == "Maria Placeholder"
    assert extract(f"{heading}\nSkills\nSQL\n").candidate_name == ""
    assert roster_service.is_blocked_name(heading)


def test_heading_is_not_saved_by_any_import_route(backend):
    result = load(backend, ("Curriculum Vitae.txt", "Curriculum Vitae\nSkills\nSQL\n"))
    assert result["candidates_added"] == 0
    assert "Curriculum Vitae.txt" in result["failures"][0]
    import pandas as pd
    frame, report = roster_service.normalize_seven_section_frame(
        pd.DataFrame([{"Name": "Curriculum Vitae", "Skills": "SQL"}, {"Name": "Maria Placeholder", "Skills": "SQL"}])
    )
    assert frame["canonical_name"].tolist() == ["Maria Placeholder"]
    assert len(report.blocked_name_rows) == 1
    with pytest.raises(ValueError):
        backend.create_candidate({"canonical_name": "Professional Summary"})


def test_heading_from_ai_or_a_name_section_is_replaced():
    class HeadingProvider:
        extraction_model = "synthetic"

        def extract_candidate_json(self, text, *, filename=""):
            return {"candidate_name": "Curriculum Vitae", "source_type": "resume", "resume_information": text}

    row = row_from_document_text(
        "Curriculum Vitae\nMaria Placeholder\nSkills\nSQL", filename="a.txt", suffix=".txt",
        skip_review=False, provider=HeadingProvider(),
    )
    assert row["canonical_name"] == "Maria Placeholder"
    assert row["review_flag"] == "Needs attention"
    labelled = "Name\nCurriculum Vitae\nMaria Placeholder\nTitle\nAnalyst\nExperience\nX\nSkills\nSQL"
    assert extract(labelled).candidate_name == "Maria Placeholder"


@pytest.mark.parametrize(("line", "expected"), [
    ("José Álvarez", "José Álvarez"),
    (unicodedata.normalize("NFD", "José Álvarez"), "José Álvarez"),
    ("JOSÉ ÁLVAREZ", "José Álvarez"),
    ("MARIA DE LA CRUZ", "Maria De La Cruz"),
    ("Zoë O'Brien-Núñez", "Zoë O'Brien-Núñez"),
    ("Page Turner", "Page Turner"),
    ("Dr. Jane Sample", "Jane Sample"),
    ("Curriculum Vitae - Jane Sample", "Jane Sample"),
    ("CV: Jane Sample", "Jane Sample"),
    ("Resume of Jane Sample", "Jane Sample"),
    ("Jane Sample Résumé", "Jane Sample"),
    ("Jane Sample | jane@example.test", "Jane Sample"),
])
def test_real_names_are_kept(line, expected):
    row = row_from_document_text(
        f"{line}\nSkills\nSQL", filename="upload.txt", suffix=".txt", skip_review=False
    )
    assert row["canonical_name"] == expected
    assert not row["review_flag"]


def test_job_title_above_the_name_is_not_the_name():
    assert extract("Senior Data Analyst\nMaria Placeholder\nSkills\nSQL").candidate_name == "Maria Placeholder"


def _sidebar_pdf(email):
    with fitz.open() as document:
        page = document.new_page(width=600, height=800)
        left = ["Contact", email, "Skills", "Team Building", "Critical Reading", "Python, SQL"]
        right = ["Maria Placeholder", "Experience", "Data Analyst at Example Labs", "2020 - Present"]
        for x, lines in ((35, left), (320, right)):
            for row, text in enumerate(lines):
                page.insert_text((x, 60 + 25 * row), text)
        return document.tobytes()


def test_two_column_sidebar_does_not_supply_the_name(backend):
    result = load(backend, ("upload.pdf", _sidebar_pdf("maria.placeholder@example.test")))
    person, = backend.list_candidates()
    assert person["canonical_name"] == "Maria Placeholder"
    assert (person["current_title"], person["current_company"]) == ("Data Analyst", "Example Labs")
    assert result["items_requiring_review"] == 0


# --- 2. Files that are not résumés ------------------------------------------

NOT_RESUMES = {
    "invoice": "Sample Supplies\nInvoice #1001\nBill To:\nMorgan Sample\nSubtotal $10.00\nTotal Due $10.00",
    "receipt": "Corner Cafe\nReceipt #55\nMorgan Sample\nTotal $4.90\nThank you for your purchase!",
    "report": "Quarterly Sales Report\nPrepared by: Morgan Sample\nTable of Contents\nExecutive Summary\nMethodology\nConclusion",
    "letter": "Dear Hiring Manager,\nI am writing about the analyst role. I have experience.\nSincerely,\nMorgan Sample",
}


@pytest.mark.parametrize("kind", NOT_RESUMES)
def test_other_documents_are_rejected_with_a_clear_message(backend, kind):
    class NeverCalled:
        extraction_model = "synthetic"

        def extract_candidate_json(self, *args, **kwargs):
            raise AssertionError("A rejected file must not be sent to AI")

    result = process_document_uploads([Upload("file.txt", NOT_RESUMES[kind])], backend, provider=NeverCalled())
    assert backend.list_candidates() == []
    assert result["candidates_added"] == 0
    message, = result["failures"]
    assert message.startswith("file.txt: this looks like a") and kind in message and "not a résumé" in message


@pytest.mark.parametrize("text", [
    # Mentions of invoices, reports and letters are ordinary work experience.
    "Riley Sample\nExperience\nStaff Accountant, Example Holdings LLC | 2019 - Present\n"
    "Prepared invoices, receipts and the annual report\nWrote letters to clients\nEducation\nExample College",
    "Riley Sample\nPython developer",
    "RILEY SAMPLE\nExecutive Summary\nLeads teams.\nRecommendations\nReferences available upon request",
    "Ana Ejemplo\nExperiencia Laboral\nCocinera\nEducación\nUniversidad Ejemplo",
    "Robin Sample\nEducation\nPhD, Example University\nResearch Experience\nResearcher, Example University\nPublications\nResults",
])
def test_real_resumes_are_accepted_without_review(backend, text):
    result = load(backend, ("upload.txt", text))
    assert (result["candidates_added"], result["items_requiring_review"], result["failures"]) == (1, 0, [])


# --- 3. Job title and employer ----------------------------------------------

@pytest.mark.parametrize(("entry", "expected"), [
    ("Data Analyst at Example Labs, Jan 2019 - Present", ("Data Analyst", "Example Labs")),
    ("Data Analyst, Example Labs | Jan 2019 – Present", ("Data Analyst", "Example Labs")),
    ("Example Labs — Data Analyst — 2020-Present", ("Data Analyst", "Example Labs")),
    ("Example Labs\nData Analyst\n2020 - Present\nBuilt reports", ("Data Analyst", "Example Labs")),
    ("Data Analyst\nExample Labs, Austin, TX\n2020 - Present", ("Data Analyst", "Example Labs")),
    ("Data Analyst at Acme building tools for banks", ("Data Analyst", "Acme")),
    ("Intern at Old Labs\n2015 - 2016\nManager at New Labs\n2020 - Present", ("Manager", "New Labs")),
    # The employer is unclear here, so it stays blank.
    ("Data Analyst, New York", ("Data Analyst", "")),
    ("Data Analyst | Acme | New York, NY | 2020 - Present", ("Data Analyst", "")),
    # Sentences are not job titles.
    ("Led a team of engineers at Example Labs", ("", "")),
    ("Worked with Data Analyst, Example Labs", ("", "")),
    ("Built dashboards for every manager.", ("", "")),
])
def test_title_and_employer_come_only_from_clear_entries(entry, expected):
    result = extract(f"Casey Sample\ncasey@example.test\nExperience\n{entry}\nEducation\nBachelor of Science at Example College")
    assert (result.current_title, result.current_company) == expected


@pytest.mark.parametrize(("header", "expected"), [
    ("Job Title: Data Analyst\nEmployer: Example Labs", ("Data Analyst", "Example Labs")),
    ("Data Analyst", ("Data Analyst", "")),
    ("Aspiring Data Analyst", ("", "")),
    ("Student at Example College", ("", "")),
    ("Thesis title: A Study at Dawn", ("", "")),
])
def test_title_and_employer_from_the_header(header, expected):
    result = extract(f"Casey Sample\n{header}\nSkills\nSQL")
    assert (result.current_title, result.current_company) == expected


# --- 4. Doubtful records go to Review ---------------------------------------

@pytest.mark.parametrize(("filename", "text", "reason"), [
    ("upload.txt", "Skills\nTeam Building\nMaria Placeholder\nSQL", "below a section heading"),
    ("upload.txt", "Senior Data Analyst\nSkills\nSQL", "may be a job title"),
    ("upload.txt", "Anna Placeholder\nIt was a calm morning.", "usual parts of a résumé"),
    ("Maria Placeholder Resume.txt", "Dear reader,\nI bake.\nSincerely,\nMaria Placeholder", "may be a letter"),
    ("upload.txt", "Dear Hiring Manager,\nHello.\nSincerely,\nMaria Placeholder\nWhere I have worked\n"
     "Example Labs 2015 - 2019\nExample Bank 2019 - 2024", "may be a letter"),
    ("Maria Placeholder CV.txt", "Curriculum Vitae\nSkills\nSQL", "derived from filename"),
])
def test_doubtful_records_are_added_to_review(backend, filename, text, reason):
    result = load(backend, (filename, text))
    assert (result["candidates_added"], result["items_requiring_review"]) == (1, 1)
    flagged, = [row for row in backend.flagged_rows() if row["review_flag"]]
    assert reason in flagged["review_reason"]


# --- 5. Import counts --------------------------------------------------------

def _resume(title, skill, extra=""):
    return f"Casey Sample\n{title}\ncasey@example.test\n{extra}Skills\n{skill}\n"


def test_merge_counts_within_a_batch_and_with_a_saved_person(backend):
    first = load(backend, ("a.txt", _resume("", "SQL")), ("b.txt", _resume("", "Python")))
    assert (first["candidates_added"], first["candidates_merged"]) == (1, 1)
    second = load(backend, ("c.txt", _resume("", "Rust")), ("d.txt", _resume("", "Go")))
    assert (second["candidates_added"], second["candidates_updated"], second["candidates_merged"]) == (0, 1, 2)
    assert len(backend.list_candidates()) == 1


def test_changed_job_with_the_same_email_is_kept_apart_and_asked_about(backend):
    load(backend, ("old.txt", _resume("Data Analyst", "SQL")))
    result = load(backend, ("new.txt", _resume("Senior Data Analyst", "Python")))
    assert (result["candidates_added"], result["candidates_merged"], result["items_requiring_review"]) == (1, 0, 1)
    (row, (other,)), = backend.same_person_questions()
    assert (other["current_title"], row["current_title"]) == ("Data Analyst", "Senior Data Analyst")


def test_import_page_shows_the_merge_count(tmp_path, monkeypatch):
    from streamlit.testing.v1 import AppTest

    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "ui.sqlite3"))
    cloud_db._ensure_sqlite_roster_schema()
    app = AppTest.from_string('''
import cloud_db
from pages import import_export
backend = cloud_db.Backend("sqlite", cloud_db.TenantContext("test", "test", "Test"), can_manage=True)
import_export.render(backend, can_manage=True)
''', default_timeout=30).run()
    app.file_uploader[0].set_value([
        ("a.txt", _resume("", "SQL").encode(), "text/plain"), ("b.txt", _resume("", "Python").encode(), "text/plain"),
    ]).run()
    next(b for b in app.button if b.label == "Analyze and add candidates").click().run()
    assert not app.exception
    metrics = {metric.label: metric.value for metric in app.metric}
    assert metrics["Candidates added"] == "1"
    assert metrics["Documents merged into a candidate"] == "1"

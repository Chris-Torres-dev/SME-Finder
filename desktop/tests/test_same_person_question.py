"""The owner decides whether two records with a different job are one person. All people are made up."""
import json

import pandas as pd
import pytest

import cloud_db
import db
import roster_service
from pages.import_export import process_document_uploads
from tests.test_import_identity_collisions import Upload

OLD, NEW = ("Data Analyst", "SQL"), ("Senior Data Analyst", "Python")


@pytest.fixture
def backend(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "same.sqlite3"))
    cloud_db._ensure_sqlite_roster_schema()
    return cloud_db.Backend("sqlite", cloud_db.TenantContext("test", "test", "Test"), can_manage=True)


def load(backend, *people, email="casey@example.test"):
    docs = [Upload(f"{title}.txt", f"Casey Sample\n{title}\n{email}\nSkills\n{skill}\n") for title, skill in people]
    return process_document_uploads(docs, backend, use_ai=False)


def ask(backend):
    (row, others), = backend.same_person_questions()
    return row, others[0]


@pytest.mark.parametrize("together", [True, False])
def test_documents_ask_and_combining_keeps_everything(backend, together):
    for batch in ([[OLD, NEW]] if together else [[OLD], [NEW]]):
        load(backend, *batch)
    assert len(backend.list_candidates()) == 2
    row, other = ask(backend)
    backend.merge_candidates(row["id"], other["id"])
    person, = backend.list_candidates()
    assert person["current_title"] == "Senior Data Analyst"
    assert "Data Analyst" in person["notes"]
    assert sorted(json.loads(person["skills_json"])) == ["Python", "SQL"]
    assert not person["review_flag"] and not person["review_reason"]
    sources = backend.candidate_source_material_for_candidates([person["id"]])[str(person["id"])]
    assert len(sources) == 2
    # Importing either file again neither splits the person nor asks again.
    for item in (OLD, NEW):
        load(backend, item)
        person, = backend.list_candidates()
        assert person["current_title"] == "Senior Data Analyst" and not person["review_flag"]


@pytest.mark.parametrize("together", [True, False])
def test_keep_separate_is_remembered(backend, together):
    load(backend, OLD)
    load(backend, NEW)
    row, other = ask(backend)
    backend.keep_separate([row["id"], other["id"]])
    assert not any(person["review_flag"] or person["review_reason"] for person in backend.list_candidates())
    for batch in ([[OLD, NEW]] if together else [[OLD], [NEW]]):
        load(backend, *batch)
    assert len(backend.list_candidates()) == 2
    assert backend.same_person_questions() == []


def test_spreadsheet_rows_ask_too(backend):
    frame, _ = roster_service.normalize_seven_section_frame(pd.DataFrame([
        {"Name": "Casey Sample", "Title": title, "Information": "casey@example.test", "Skills": skill}
        for title, skill in (OLD, NEW)
    ]))
    backend.upsert_roster(frame.to_dict("records"), "people.csv")
    assert len(backend.list_candidates()) == 2
    ask(backend)


def test_no_question_for_a_different_contact_or_the_same_job(backend):
    load(backend, OLD)
    load(backend, NEW, email="other@example.test")
    load(backend, ("Data Analyst", "Rust"))
    assert backend.same_person_questions() == []
    assert len(backend.list_candidates()) == 2


def test_a_third_person_with_the_same_name_survives_a_combine(backend):
    load(backend, OLD, email="unrelated@example.test")
    load(backend, OLD)
    load(backend, NEW)
    row, other = ask(backend)
    backend.merge_candidates(row["id"], other["id"])
    assert {p["email"] for p in backend.list_candidates()} == {"casey@example.test", "unrelated@example.test"}


def test_merging_two_people_keeps_skills_phone_and_the_other_email(backend):
    backend.upsert_roster([
        {"canonical_name": "Ann Test", "email": "a@example.test", "skills_json": '["SQL"]'},
        {"canonical_name": "Bea Test", "email": "b@example.test", "skills_json": '["Python"]', "phone": "555-111-2222"},
    ], "x")
    ids = {p["canonical_name"]: p["id"] for p in backend.list_candidates()}
    backend.merge_candidates(ids["Ann Test"], ids["Bea Test"])
    person, = backend.list_candidates()
    assert (person["canonical_name"], person["email"], person["phone"]) == ("Ann Test", "a@example.test", "555-111-2222")
    assert sorted(json.loads(person["skills_json"])) == ["Python", "SQL"]
    assert "b@example.test" in person["review_reason"]


@pytest.mark.parametrize("answer, button, people", [
    ("Yes", "Combine into one", 1), ("Yes", "Keep separate", 2), ("No", "Save as two people", 2),
])
def test_review_page_asks_and_saves_the_answer(backend, answer, button, people):
    from streamlit.testing.v1 import AppTest

    load(backend, OLD)
    load(backend, NEW)
    app = AppTest.from_string('''
import cloud_db
from pages import review
review.render(cloud_db.Backend("sqlite", cloud_db.TenantContext("test", "test", "Test"), can_manage=True))
''', default_timeout=30).run()
    assert any("Are these the same person?" in item.value for item in app.markdown)
    assert not [b for b in app.button if b.label == button]
    app.radio[0].set_value(answer).run()
    next(b for b in app.button if b.label == button).click().run()
    assert not app.exception
    assert len(backend.list_candidates()) == people
    assert backend.same_person_questions() == []

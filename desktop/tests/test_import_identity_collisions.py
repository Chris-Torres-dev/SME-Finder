"""Synthetic collision checks across document and spreadsheet persistence."""
import io
import json

import pandas as pd
import pytest

import cloud_db
import db
import roster_service
from pages.import_export import process_document_uploads


class Upload(io.BytesIO):
    def __init__(self, filename, text):
        super().__init__(text.encode())
        self.name = filename
        self.size = len(self.getvalue())


@pytest.fixture
def backend(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "identity.sqlite3"))
    cloud_db._ensure_sqlite_roster_schema()
    return cloud_db.Backend("sqlite", cloud_db.TenantContext("test", "test", "Test"), can_manage=True)


@pytest.mark.parametrize("separate_batches", [False, True])
@pytest.mark.parametrize("with_email", [False, True])
def test_documents_with_same_name_keep_distinct_facts(backend, separate_batches, with_email):
    def uploads():
        return [Upload(f"{tag}.txt", f"Casey Sample\n{email}\nSkills\n{skill}\n")
                for tag, email, skill in [
                    ("one", "one@example.test" if with_email else "", "Python"),
                    ("two", "two@example.test" if with_email else "", "SQL"),
                ]]

    for attempt in range(2):
        docs = uploads()
        groups = [[doc] for doc in docs] if separate_batches else [docs]
        results = [process_document_uploads(group, backend, use_ai=False) for group in groups]
        assert not any(result["failures"] for result in results)
        assert sum(result["candidates_added"] for result in results) == (2 if attempt == 0 else 0)
        if attempt == 0:
            assert results[-1]["items_requiring_review"] >= 1
        saved = backend.list_candidates()
        assert len(saved) == 2
        assert {row["canonical_name"] for row in saved} == {"Casey Sample"}
        assert len({row["normalized_name"] for row in saved}) == 2
        assert any(row["review_flag"] == "Needs attention" for row in saved)
        assert sorted(json.loads(row["skills_json"]) for row in saved) == [["Python"], ["SQL"]]
        if with_email:
            assert {row["email"]: json.loads(row["skills_json"]) for row in saved} == {
                "one@example.test": ["Python"], "two@example.test": ["SQL"],
            }


@pytest.mark.parametrize("separate_batches", [False, True])
@pytest.mark.parametrize("shared_url", [False, True])
def test_conflicting_contacts_never_merge_even_if_other_fields_match(backend, separate_batches, shared_url):
    profile = " | https://linkedin.com/in/test-profile" if shared_url else ""
    people = [
        {"Name": "Jordan Sample", "Information": f"{tag}@example.test{profile}", "Skills": "Python"}
        for tag in ("first", "second")
    ]
    for batch in ([people[:1], people[1:]] if separate_batches else [people]):
        rows, report = roster_service.normalize_seven_section_frame(pd.DataFrame(batch))
        assert report.accepted_rows == len(batch)
        backend.upsert_roster(rows.to_dict("records"), "people.csv")
        backend.upsert_roster(rows.to_dict("records"), "people.csv")
    saved = backend.list_candidates()
    assert len(saved) == 2
    assert {row["email"] for row in saved} == {"first@example.test", "second@example.test"}
    assert any(row["review_flag"] == "Needs attention" for row in saved)


def test_markerless_spreadsheet_keeps_different_skills_across_batches(backend):
    for skill in ("Python", "SQL", "Python"):
        frame, _ = roster_service.normalize_seven_section_frame(
            pd.DataFrame([{"Name": "Jordan Example", "Skills": skill}])
        )
        backend.upsert_roster(frame.to_dict("records"), "staff.csv")
    assert sorted(json.loads(row["skills_json"]) for row in backend.list_candidates()) == [["Python"], ["SQL"]]


@pytest.mark.parametrize("separate_batches", [False, True])
def test_import_matches_linkedin_variants_and_keeps_distinct_profiles(backend, separate_batches):
    people = [
        {"Name": "Taylor Sample", "Information": f"LinkedIn: {url}"}
        for url in (
            "https://www.linkedin.com/in/synthetic-profile-one/",
            "linkedin.com/in/synthetic-profile-one?trk=import#about",
            "https://linkedin.com/in/synthetic-profile-one-other",
        )
    ]
    for batch in ([[person] for person in people] if separate_batches else [people]):
        rows, _ = roster_service.normalize_seven_section_frame(pd.DataFrame(batch))
        backend.upsert_roster(rows.to_dict("records"), "people.csv")

    assert {roster_service.normalize_linkedin_profile(row["linkedin_url"]) for row in backend.list_candidates()} == {
        "linkedin.com/in/synthetic-profile-one",
        "linkedin.com/in/synthetic-profile-one-other",
    }
    assert len(backend.list_candidates()) == 2


def test_duplicate_check_matches_only_the_same_linkedin_profile():
    from services.duplicates import find_duplicates

    incoming = {"linkedin_url": "https://www.linkedin.com/in/synthetic-profile/"}
    matching = {"notes": "Profile: http://linkedin.com/in/synthetic-profile?trk=import#about"}
    distinct = {"notes": "https://linkedin.com/in/synthetic-profile-other"}
    lookalike = {"notes": "https://not-linkedin.com/in/synthetic-profile"}
    matches = find_duplicates(incoming, [matching, distinct, lookalike])
    assert [match.existing_candidate for match in matches] == [matching]


def test_import_matches_encoded_and_literal_accented_linkedin_profiles(backend):
    for slug in ("synthetic-jos%C3%A9-diaz", "synthetic-josé-diaz", "synthetic-jose-diaz"):
        frame, _ = roster_service.normalize_seven_section_frame(
            pd.DataFrame([{
                "Name": "Example Person",
                "Information": f"LinkedIn: https://www.linkedin.com/in/{slug}",
            }])
        )
        backend.upsert_roster(frame.to_dict("records"), "people.csv")

    saved = backend.list_candidates()
    assert len(saved) == 2
    assert {roster_service.normalize_linkedin_profile(row["linkedin_url"]) for row in saved} == {
        "linkedin.com/in/synthetic-josé-diaz",
        "linkedin.com/in/synthetic-jose-diaz",
    }


@pytest.mark.parametrize("slug", ["synthetic%2Fprofile", "synthetic%FFprofile", "synthetic%252Dprofile"])
def test_linkedin_identity_rejects_invalid_encoded_slugs(slug):
    assert not roster_service.normalize_linkedin_profile(f"https://linkedin.com/in/{slug}")

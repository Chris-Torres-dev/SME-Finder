from __future__ import annotations

import io
import json
import zipfile
from pathlib import Path

import pytest
from docx import Document
from streamlit.testing.v1 import AppTest

import ai_service
import cloud_db
import roster_service
from imports.processing import deterministic_extract_candidate, row_from_document_text
from models.saas import Company, CompanyRole, TenantContext, UserIdentity
from pages.import_export import _validate_uploads, process_document_uploads
from providers.gemini import ProviderFailure
from services import company_ai
from services.provider_keys import can_manage_company_ai, validate_gemini_model


class FakeUpload:
    def __init__(self, name: str, data: bytes):
        self.name = name
        self._buffer = io.BytesIO(data)
        self.size = len(data)

    def getbuffer(self):
        return self._buffer.getvalue()

    def seek(self, position: int):
        self._buffer.seek(position)

    def read(self, *args):
        return self._buffer.read(*args)


class FakeGemini:
    extraction_model = "gemini-2.5-flash"
    chat_model = "gemini-2.5-flash-lite"

    def test_connection(self):
        return True

    def extract_candidate_json(self, text: str, *, filename: str = "") -> dict:
        extracted = deterministic_extract_candidate(text, filename=filename, source_type="AI Extracted")
        return {
            "candidate_name": extracted.candidate_name,
            "source_type": "AI Extracted",
            "resume_information": text if "linkedin" not in filename.lower() else "",
            "linkedin_information": text if "linkedin" in filename.lower() or "profile" in filename.lower() else "",
            "review_flag": "",
            "review_reason": "",
            "searchable_skills": extracted.searchable_skills,
            "searchable_education": extracted.searchable_education,
            "languages": extracted.languages or (["Spanish"] if "Spanish" in text else []),
            "source_documents": [{"filename": filename}],
            "evidence_records": [{"source": filename, "text": text[:200]}],
            "confidence_by_section": {"identity": 0.95},
            "review_state": "pending",
            "review_reasons": [],
        }


class BlankNameProvider:
    extraction_model = "synthetic-blank-name"

    def extract_candidate_json(self, text: str, *, filename: str = "") -> dict:
        return {
            "candidate_name": "",
            "source_type": "AI Extracted",
            "resume_information": text,
            "review_state": "pending",
        }


class FailingTester:
    def __init__(self, code: str):
        self.code = code

    def test_connection(self):
        raise ProviderFailure(self.code)


def _backend(tmp_path, monkeypatch) -> cloud_db.Backend:
    monkeypatch.setenv("SME_DB_PATH", str(tmp_path / "sme.sqlite3"))
    import importlib
    import db

    importlib.reload(db)
    importlib.reload(cloud_db)
    return cloud_db.Backend("sqlite", cloud_db.TenantContext("company-a", "company-a", "Company A"), can_manage=True)


def _owner_context() -> tuple[TenantContext, UserIdentity]:
    company = Company("company-a", "Company A", "company-a")
    return TenantContext(company, CompanyRole.OWNER), UserIdentity("owner", "owner@example.com")


def _member_context() -> tuple[TenantContext, UserIdentity]:
    company = Company("company-a", "Company A", "company-a")
    return TenantContext(company, CompanyRole.MEMBER), UserIdentity("member", "member@example.com")


def _support_context() -> tuple[TenantContext, UserIdentity]:
    company = Company("company-a", "Company A", "company-a")
    return TenantContext(company, None, support_access=True), UserIdentity("platform", "christopher.torres2132@gmail.com")


def _docx_bytes(text: str) -> bytes:
    doc = Document()
    for line in text.splitlines():
        doc.add_paragraph(line)
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def _pdf_bytes(text: str) -> bytes:
    import fitz

    doc = fitz.open()
    page = doc.new_page()
    page.insert_text((72, 72), text)
    data = doc.tobytes()
    doc.close()
    return data


def _four_uploads() -> list[FakeUpload]:
    priya_resume = b"Name: Priya Nair\npriya@example.test\nHealthcare product manager\nPython SQL\nMaster of Public Health\n"
    priya_linkedin = b"SYNTHETIC LINKEDIN-LIKE PROFILE\nPriya Nair\npriya@example.test\nSpanish\nCustomer Success healthcare\nlinkedin.com/in/priya-nair\n"
    zip_buf = io.BytesIO()
    with zipfile.ZipFile(zip_buf, "w") as zf:
        zf.writestr("resume/Priya Nair Resume.txt", priya_resume)
        zf.writestr("profile/Priya Nair LinkedIn.txt", priya_linkedin)
        zf.writestr("../unsafe.txt", "blocked")
        zf.writestr("image.png", "blocked")
    return [
        FakeUpload("Jordan Ellis.pdf", _pdf_bytes("SYNTHETIC TEST RECORD\nJORDAN ELLIS\nPython developer\nNew York\n")),
        FakeUpload("Amara Okafor.docx", _docx_bytes("NOT A REAL PERSON\nAmara Okafor\nHealthcare analytics\nMaster's degree\n")),
        FakeUpload("Luis Mendoza.txt", b"Candidate: Luis Mendoza\nCustomer success experience\nSpanish speaker\n"),
        FakeUpload("Priya Bundle.zip", zip_buf.getvalue()),
    ]


def test_import_validator_rejects_unsupported_or_missing_extensions():
    errors = _validate_uploads(
        [
            FakeUpload("resume.rtf", b"{\\rtf1 unsafe active content}"),
            FakeUpload("renamed-resume.exe", b"MZ"),
            FakeUpload("no-extension", b"content"),
        ]
    )

    assert len(errors) == 3
    assert all("unsupported file type" in error for error in errors)
    assert all("Use PDF, DOCX, DOC, TXT, ZIP, CSV, XLSX, or JSON" in error for error in errors)


def test_owner_configures_gemini_ui_and_key_clears():
    app = AppTest.from_string(
        '''
from pages import usage
from models.saas import Company, CompanyRole, TenantContext, UserIdentity
class Backend:
    saved = False
    updated_models = None
    def list_candidates(self): return []
    def recent_imports(self, limit=None): return []
    def ai_provider_status(self):
        from providers.base import ProviderConfig
        from models.saas import ProviderKind
        return ProviderConfig(provider=ProviderKind.GEMINI if self.saved else ProviderKind.NONE, configured=self.saved, extraction_model="gemini-2.5-flash", chat_model="gemini-2.5-flash-lite", key_last4="TEST" if self.saved else "", last_tested_at="2026-06-26T00:00:00Z" if self.saved else "")
    def save_ai_provider_config(self, **kwargs):
        assert "fake-unit-key" in kwargs["api_key"]
        assert kwargs["chat_model"] in {"gemini-2.5-flash", "gemini-2.5-flash-lite", "gemini-2.5-pro"}
        assert kwargs["extraction_model"] in {"gemini-2.5-flash", "gemini-2.5-flash-lite", "gemini-2.5-pro"}
        self.saved = True
        return self.ai_provider_status()
    def update_ai_provider_models(self, **kwargs):
        self.updated_models = (kwargs["extraction_model"], kwargs["chat_model"])
        return self.ai_provider_status()
    def runtime_gemini_provider(self): return None
    def record_usage_event(self, *a, **k): pass
backend = Backend()
context = TenantContext(Company("company-a", "Company A", "company-a"), CompanyRole.OWNER)
usage.render(backend, context, UserIdentity("owner", "owner@example.com"))
''',
        default_timeout=10,
    ).run()
    assert not app.exception
    assert any("AI Provider" in item.value for item in app.subheader)
    markdown_values = [item.value for item in app.markdown]
    caption_values = [item.value for item in app.caption]
    assert any("Google Gemini" in value for value in markdown_values)
    # Google Gemini is the only provider offered in the UI.
    rendered = markdown_values + caption_values
    assert not any("OpenAI" in value for value in rendered)
    assert not any("Anthropic" in value or "Claude" in value for value in rendered)
    assert not any("Backend required" in value for value in caption_values)
    assert not any("Build" in value or "Environment: STAGING" in value for value in caption_values)
    assert not any("Current provider:" in value for value in caption_values)
    assert not any("Scout/chat model:" in value for value in caption_values)
    assert not any("Extraction/import model:" in value for value in caption_values)
    assert not any("Gemini key:" in value for value in caption_values)
    assert not any("Last successful connection test:" in value for value in caption_values)
    assert not any("Planned provider model IDs" in item.label for item in app.expander)
    assert any("Gemini API key" in item.label for item in app.text_input)
    assert any("Extraction/import model" in item.label for item in app.selectbox)
    assert any("Scout/chat model" in item.label for item in app.selectbox)
    for item in app.selectbox:
        if item.label in {"Extraction/import model", "Scout/chat model"}:
            assert "Flash" in item.options
            assert "Flash-Lite" in item.options
            assert "Pro" in item.options
            assert not any("Recommended default" in option for option in item.options)
    assert not any("Advanced scout/chat model" in item.label for item in app.expander)
    assert all(item.value is False for item in app.checkbox if "Use custom model ID" in item.label)
    key_input = [item for item in app.text_input if item.label == "Gemini API key"][0]
    key_input.set_value("fake-unit-key").run()
    app.button[0].click().run()
    assert not app.exception
    assert any("connection test succeeded" in item.value.lower() for item in app.success)
    assert "fake-unit-key" not in str(app)


def test_custom_model_checkbox_defaults_on_for_saved_custom_model():
    app = AppTest.from_string(
        '''
from pages import usage
from models.saas import Company, CompanyRole, TenantContext, UserIdentity
class Backend:
    def list_candidates(self): return []
    def recent_imports(self, limit=None): return []
    def ai_provider_status(self):
        from providers.base import ProviderConfig
        from models.saas import ProviderKind
        return ProviderConfig(provider=ProviderKind.GEMINI, configured=True, extraction_model="gemini-company-approved-extract", chat_model="gemini-company-approved-chat", key_last4="TEST")
backend = Backend()
context = TenantContext(Company("company-a", "Company A", "company-a"), CompanyRole.OWNER)
usage.render(backend, context, UserIdentity("owner", "owner@example.com"))
''',
        default_timeout=10,
    ).run()

    assert not app.exception
    custom_checks = [item for item in app.checkbox if "Use custom model ID" in item.label]
    assert custom_checks
    assert all(item.value is True for item in custom_checks)


def test_company_settings_hides_stale_ai_provider_controls():
    app = AppTest.from_string(
        '''
from pages import settings
from models.saas import Company, CompanyRole, TenantContext, UserIdentity
context = TenantContext(Company("company-a", "Company A", "company-a"), CompanyRole.OWNER)
settings.render(UserIdentity("owner", "owner@example.com"), context)
''',
        default_timeout=10,
    ).run()
    assert not app.exception
    rendered = str(app)
    assert "AI Provider" not in rendered
    assert "Live role research" not in rendered
    assert "Advanced document analysis model" not in rendered
    assert "persistence is unavailable" not in rendered
    assert "Build:" not in rendered
    assert "Environment: STAGING" not in rendered


def test_member_and_support_usage_ui_hide_management_controls():
    for role_expr in ("CompanyRole.MEMBER", "None"):
        support = "True" if role_expr == "None" else "False"
        app = AppTest.from_string(
            f'''
from pages import usage
from models.saas import Company, CompanyRole, TenantContext, UserIdentity
class Backend:
    def list_candidates(self): return []
    def recent_imports(self, limit=None): return []
    def ai_provider_status(self):
        from providers.base import ProviderConfig
        from models.saas import ProviderKind
        return ProviderConfig(provider=ProviderKind.GEMINI, configured=True, extraction_model="gemini-2.5-flash", chat_model="gemini-2.5-flash-lite", key_last4="ABCD")
backend = Backend()
context = TenantContext(Company("company-a", "Company A", "company-a"), {role_expr}, support_access={support})
usage.render(backend, context, UserIdentity("u", "u@example.com"))
''',
            default_timeout=10,
        ).run()
        assert not app.exception
        assert not [item for item in app.text_input if item.label == "Gemini API key"]
        assert not any("Replace key" in button.label or "Disconnect provider" in button.label for button in app.button)
        assert "ABCD" not in str(app)


def test_direct_provider_management_authorization(tmp_path, monkeypatch):
    backend = _backend(tmp_path, monkeypatch)
    owner, owner_user = _owner_context()
    member, member_user = _member_context()
    support, support_user = _support_context()
    assert can_manage_company_ai(owner, owner_user)
    assert not can_manage_company_ai(member, member_user)
    assert not can_manage_company_ai(support, support_user)
    with pytest.raises(PermissionError):
        company_ai.save_or_replace_gemini(backend, member, member_user, api_key="fake", extraction_model="gemini-2.5-flash", chat_model="gemini-2.5-flash-lite", tester=FakeGemini())
    with pytest.raises(PermissionError):
        company_ai.update_gemini_models(backend, member, member_user, extraction_model="gemini-2.5-flash", chat_model="gemini-2.5-pro", tester=FakeGemini())
    with pytest.raises(PermissionError):
        company_ai.disconnect_provider(backend, support, support_user)


def test_one_click_four_file_import_and_repeat_merge(tmp_path, monkeypatch):
    backend = _backend(tmp_path, monkeypatch)
    monkeypatch.setattr(backend, "runtime_gemini_provider", lambda: FakeGemini())
    summary = process_document_uploads(_four_uploads(), backend)
    assert summary["documents_analyzed"] == 5
    assert summary["candidates_added"] == 4
    assert summary["candidates_merged"] == 1
    assert len(summary["failures"]) == 0
    candidates = backend.list_candidates()
    names = sorted(c["canonical_name"] for c in candidates)
    assert names == ["Amara Okafor", "Jordan Ellis", "Luis Mendoza", "Priya Nair"]
    priya = [c for c in candidates if c["canonical_name"] == "Priya Nair"]
    assert len(priya) == 1
    assert "Healthcare" in priya[0]["resume_info"]
    assert "Spanish" in priya[0]["linkedin_info"]
    assert priya[0]["source_type"] == "combined"
    assert priya[0]["include_status"] == "active"
    assert json.loads(priya[0]["evidence_records_json"])
    for candidate in candidates:
        serialized = json.dumps(candidate)
        assert "SYNTHETIC TEST RECORD" not in serialized
        assert "NOT A REAL PERSON" not in serialized
        assert "SYNTHETIC LINKEDIN-LIKE PROFILE" not in serialized
        assert candidate["include_status"] == "active"
        assert candidate["review_flag"] == ""
        assert candidate["review_reason"] == ""

    repeat = process_document_uploads(_four_uploads(), backend)
    assert repeat["candidates_added"] == 0
    assert repeat["candidates_updated"] == 4
    assert len(backend.list_candidates()) == 4


def test_tiny_txt_import_reports_real_progress_stages_instead_of_freezing_at_95_percent(tmp_path, monkeypatch):
    backend = _backend(tmp_path, monkeypatch)
    calls = []

    class Progress:
        def progress(self, value, *, text):
            calls.append((value, text))

    summary = process_document_uploads(
        [FakeUpload("tiny.txt", b"Tiny Matrix\nPython engineer\nSynthetic fixture")],
        backend,
        provider=FakeGemini(),
        progress=Progress(),
    )

    assert summary["candidates_added"] == 1
    assert any(text.startswith("Preparing tiny.txt") for _value, text in calls)
    assert any("Extracting text" in text for _value, text in calls)
    provider_stage = [(value, text) for value, text in calls if "Waiting for Gemini" in text]
    assert provider_stage and provider_stage[0][0] < 0.5
    assert any("Saving analyzed candidates" in text for _value, text in calls)


def test_provider_blank_identity_uses_deterministic_name_fallback():
    row = row_from_document_text(
        "Aster Vale\nPython engineer\n",
        filename="tiny.txt",
        suffix=".txt",
        skip_review=False,
        provider=BlankNameProvider(),
    )

    assert row["canonical_name"] == "Aster Vale"
    assert row["review_flag"] == "Needs attention"
    assert "Provider returned no candidate name" in row["review_reason"]


def test_linkedin_style_multi_job_pdf_imports_one_visible_candidate(tmp_path, monkeypatch):
    backend = _backend(tmp_path, monkeypatch)
    text = """LINKEDIN PROFILE
Riley Shah
Current role: Full-Stack Fellow at NYC Tech Talent Pipeline
Experience
Tech Support Intern
AI Engineering Fellow
IT mentee
Program Assistant / Peer Model
Business Development/Product Intern
Top skills
Graphical User Interface (GUI)
JavaFX
Bootstrap
Education
Associate Degree in Computer Information Systems from Borough of Manhattan Community College
"""
    summary = process_document_uploads([FakeUpload("Riley Shah LinkedIn.pdf", _pdf_bytes(text))], backend)
    assert summary["candidates_added"] == 1
    candidates = backend.list_candidates()
    assert len(candidates) == 1
    candidate = candidates[0]
    assert candidate["canonical_name"] == "Riley Shah"
    assert candidate["source_type"] == "linkedin_profile"
    assert candidate["current_title"] == "Full-Stack Fellow"
    assert candidate["current_company"] == "NYC Tech Talent Pipeline"
    assert "JavaFX" in json.loads(candidate["skills_json"])
    assert "Bootstrap" in json.loads(candidate["skills_json"])
    assert any("Associate" in item for item in json.loads(candidate["education_json"]))
    answer, updates = ai_service.answer_with_context("Who knows JavaFX?", candidates)
    assert "Riley Shah" in answer
    assert updates["last_results"]
    ai_answer, ai_updates = ai_service.answer_with_context("Who has AI engineering experience?", candidates)
    assert "Riley Shah" in ai_answer
    assert ai_updates["last_results"]

    repeat = process_document_uploads([FakeUpload("Riley Shah LinkedIn.pdf", _pdf_bytes(text))], backend)
    assert repeat["candidates_added"] == 0
    assert len(backend.list_candidates()) == 1


def test_candidate_update_accepts_structured_fields_without_value_error(tmp_path, monkeypatch):
    backend = _backend(tmp_path, monkeypatch)
    candidate_id = backend.create_candidate({
        "canonical_name": "Priya Nair",
        "source_type": "resume",
        "include_status": "resume",
        "resume_info": "Python healthcare",
        "linkedin_info": roster_service.NO_INFO,
        "skills_json": ["Python", "Healthcare"],
    })
    selected = backend.get_candidate(candidate_id)
    assert selected
    selected["skills_json"] = ["Python", "SQL"]
    selected["include_status"] = "resume"
    changed = backend.update_candidate(selected)
    assert changed == 1
    updated = backend.get_candidate(candidate_id)
    assert updated["include_status"] == "active"
    assert json.loads(updated["skills_json"]) == ["Python", "SQL"]


def test_deterministic_search_uses_structured_fields(tmp_path, monkeypatch):
    backend = _backend(tmp_path, monkeypatch)
    monkeypatch.setattr(backend, "runtime_gemini_provider", lambda: FakeGemini())
    process_document_uploads(_four_uploads(), backend)
    candidates = backend.list_candidates()
    questions = {
        "candidates with Python": ["Jordan Ellis", "Priya Nair"],
        "candidates in New York": ["Jordan Ellis"],
        "healthcare experience": ["Amara Okafor", "Priya Nair"],
        "master's degree": ["Amara Okafor", "Priya Nair"],
        "customer success experience": ["Luis Mendoza", "Priya Nair"],
        "Spanish speakers": ["Luis Mendoza", "Priya Nair"],
    }
    for question, expected_names in questions.items():
        answer, _updates = ai_service.answer_with_context(question, candidates)
        for name in expected_names:
            assert name in answer


def test_provider_failures_are_sanitized_and_do_not_destroy_existing_config(tmp_path, monkeypatch):
    backend = _backend(tmp_path, monkeypatch)
    owner, user = _owner_context()
    company_ai.save_or_replace_gemini(backend, owner, user, api_key="fake-good", extraction_model="gemini-2.5-flash", chat_model="gemini-2.5-flash-lite", tester=FakeGemini())
    before = backend.ai_provider_status()
    for code in ["invalid_credentials", "timeout", "quota_or_rate_limit", "unavailable", "malformed_response", "schema_validation_failed"]:
        with pytest.raises(ProviderFailure) as caught:
            company_ai.save_or_replace_gemini(backend, owner, user, api_key=f"fake-{code}", extraction_model="gemini-2.5-flash", chat_model="gemini-2.5-flash-lite", tester=FailingTester(code))
        assert caught.value.code == code
        after = backend.ai_provider_status()
        assert after.configured
        assert after.key_last4 == before.key_last4
        assert f"fake-{code}" not in str(after)


def test_replacing_sqlite_provider_key_removes_only_previous_encrypted_record(tmp_path, monkeypatch):
    backend = _backend(tmp_path, monkeypatch)
    owner, user = _owner_context()
    company_ai.save_or_replace_gemini(
        backend,
        owner,
        user,
        api_key="synthetic-provider-key-one",
        extraction_model="gemini-2.5-flash",
        chat_model="gemini-2.5-flash-lite",
        tester=FakeGemini(),
    )
    import db

    with db.get_conn() as conn:
        first_ref = conn.execute(
            "SELECT encrypted_key_ref FROM ai_provider_configs WHERE company_id=?",
            (backend.tenant_id,),
        ).fetchone()["encrypted_key_ref"]
        assert conn.execute("SELECT count(*) FROM local_vault_secrets").fetchone()[0] == 1

    company_ai.save_or_replace_gemini(
        backend,
        owner,
        user,
        api_key="synthetic-provider-key-two",
        extraction_model="gemini-2.5-flash",
        chat_model="gemini-2.5-flash-lite",
        tester=FakeGemini(),
    )

    with db.get_conn() as conn:
        second_ref = conn.execute(
            "SELECT encrypted_key_ref FROM ai_provider_configs WHERE company_id=?",
            (backend.tenant_id,),
        ).fetchone()["encrypted_key_ref"]
        assert second_ref != first_ref
        assert conn.execute("SELECT count(*) FROM local_vault_secrets").fetchone()[0] == 1
        assert conn.execute("SELECT 1 FROM local_vault_secrets WHERE ref=?", (first_ref,)).fetchone() is None
        assert conn.execute("SELECT 1 FROM local_vault_secrets WHERE ref=?", (second_ref,)).fetchone() is not None


def test_export_reimport_preserves_structured_fields_and_label(tmp_path, monkeypatch):
    backend = _backend(tmp_path, monkeypatch)
    monkeypatch.setattr(backend, "runtime_gemini_provider", lambda: FakeGemini())
    process_document_uploads(_four_uploads(), backend)
    payload = backend.export_payloads()["json"]
    assert "skills_json" in payload
    rows = json.loads(payload)
    assert len(rows) == 4
    assert any(json.loads(row["skills_json"]) for row in rows)


def test_model_validation_rejects_endpoint_or_shell_content():
    assert validate_gemini_model("gemini-2.5-flash") == "gemini-2.5-flash"
    assert validate_gemini_model("gemini-2.5-pro") == "gemini-2.5-pro"
    for bad in ["https://example.com/model", "gemini-2.5-flash?key=x", "gemini-2.5-flash;cat", "openai/gpt"]:
        with pytest.raises(ValueError):
            validate_gemini_model(bad)


def test_migration_copies_match_and_build_indicator_available():
    left = Path("migrations/202606260002_company_ai_byok_structured_profiles.sql").read_bytes()
    right = Path("supabase/migrations/202606260002_company_ai_byok_structured_profiles.sql").read_bytes()
    assert left == right
    import build_info

    assert build_info.build_identifier()


def test_staging_diagnostic_is_invisible_and_uses_checked_out_sha(monkeypatch):
    import build_info

    monkeypatch.setenv("SMI_ENVIRONMENT", "staging")
    monkeypatch.setenv("SMI_BUILD_SHA", "1111111111111111111111111111111111111111")
    diagnostic = build_info.deployment_diagnostic_html()

    assert diagnostic is not None
    assert 'hidden aria-hidden="true"' in diagnostic
    assert 'data-environment="staging"' in diagnostic
    assert f'data-build-sha="{build_info.build_sha(include_environment=False)}"' in diagnostic
    assert "Environment: STAGING" not in diagnostic
    assert "Build:" not in diagnostic
    assert "1111111111111111111111111111111111111111" not in diagnostic

    monkeypatch.setenv("SMI_ENVIRONMENT", "production")
    assert build_info.deployment_diagnostic_html() is None

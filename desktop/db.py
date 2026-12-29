import os
import json
import sqlite3
import re
from pathlib import Path
from datetime import UTC, datetime
from typing import Any, Iterable

from dotenv import load_dotenv

from desktop_config import appdata_root, is_packaged
from environment_compat import preferred_environment_value


if not is_packaged():
    load_dotenv()

DEFAULT_DATABASE_FILENAME = "sme_finder.sqlite3"
LEGACY_DATABASE_FILENAME = "smi_finder.sqlite3"


def compatible_database_path(data_directory: str | Path) -> Path:
    """Prefer the SME-branded database without abandoning an existing legacy database."""
    directory = Path(data_directory)
    current = directory / DEFAULT_DATABASE_FILENAME
    legacy = directory / LEGACY_DATABASE_FILENAME
    if current.exists():
        return current
    if legacy.exists():
        return legacy
    return current


_data_directory = appdata_root() / "Data" if is_packaged() else Path("data")
_default_db_path = str(compatible_database_path(_data_directory))
DB_PATH = preferred_environment_value("SME_DB_PATH", "SMI_DB_PATH", _default_db_path)
FAKE_NAME_TERMS = [
    "Academic Process Mining", "Access For All", "Agile Testing", "GDPR Compliance",
    "Essential Training", "InterGen Innovators", "AWS Academy", "Cloud Foundations",
    "Machine Learning Foundations", "Data Analytics", "Top Skills",
    "Cross-functional Team Leadership", "IT Strategy", "21 CFR Part 11",
    "Incident Response", "Risk Management", "Clinical Research", "Community Management",
    "Cybersecurity Fundamentals", "Project Management", "Data Analysis",
    "Software Engineering", "Product Management", "Certificate", "Certification",
    "Training", "Fundamentals", "Public Speaking", "Systems Thinking",
    "Chrome DevTools", "Custom GPTs", "AWS Certified Cloud Practitioner",
    "Security Policies", "Speaker Azure Community", "Application Programming Interfaces",
    "Cloud Computing", "Cybersecurity", "Certifications", "Top Skills", "Languages",
    "Honors", "Contact", "Experience", "Education", "Skills", "Courses",
    "Volunteer Experience", "Recommendations", "Image Processing", "Strategic Planning",
    "Quality Assurance", "Computer Skills", "Technical Skills", "Professional Skills",
    "Communication Skills", "Leadership", "Research", "Compliance", "Data Science",
    "Machine Learning", "Artificial Intelligence", "Information Technology",
    "Business Analysis", "Process Improvement", "Microsoft Office", "Customer Service",
    "Public Relations", "Social Media", "Digital Marketing", "Content Strategy",
    "Web Development", "Cloud Security", "Network Security",
    "Deep Learning", "Advanced Test Adaptive Shielding", "English Hindi Punjabi",
    "English, Hindi, Punjabi", "Executive Search", "Model Optimization",
    "Columbia University", "Cal State East Bay", "Python Programmer",
    "QuickBooks ProAdvisor", "Biomedical Tools", "HAYWARD, UNITED STATES",
    "Business Sustainability Programme", "Google Workspace",
    "Logistics, Digital Twin", "Waal Malefyt LinkedIn",
    "Advanced Prompt Engineering", "AI Agents", "AI Workflow Automation",
    "Analog Circuit Design", "Aecus European Innovation Awards",
    "Aecus European Innovation", "Build Right Now", "Chief Marketing Officer",
    "Customs Regulations", "Feature Engineering", "Hytale Modding",
    "Identity Governance", "Impact Investing Fellowship",
    "Intel Qualifying Tournament Design", "Intel Qualifying Tournament",
    "IT Services", "Job Simulation", "Life Sciences",
    "Personality Dimensions Trainer", "Power Plant Reliability",
    "Prompt Engineering", "Student Welfare", "Cisco Routers", "Platforce CRM",
    "Managed Servers", "Generative AI", "National Merit Scholar",
    "Dean's Honor List", "Hazardous Substances", "Problem Solving",
    "Interface Club", "MIPS Assembly", "Staff Occupational Therapist",
]


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def blocked_candidate_name(name: str) -> bool:
    clean = " ".join((name or "").split()).lower()
    return not clean or any(term.lower() in clean for term in FAKE_NAME_TERMS)


def infer_source_folder_type(*paths: str) -> str:
    combined = " ".join(p or "" for p in paths).replace("\\", "/").lower()
    if "cohort participants resumes" in combined:
        return "resume_folder"
    if "linkedin_pdfs" in combined or "linkedin pdfs" in combined:
        return "linkedin_folder"
    for path in paths:
        basename = Path(path or "").name.lower()
        if re.match(r"^profile\s*\(\d+\)\.pdf$", basename):
            return "root_profile"
    return "unknown"


def get_conn() -> sqlite3.Connection:
    path = DB_PATH
    if is_packaged():
        # Select the local database per browser session; never mutate DB_PATH,
        # which is shared by every session in the Streamlit server process.
        import streamlit as st
        if st.session_state.get("sme_local_workspace_active", False) is True:
            from desktop_config import local_database_path
            path = str(local_database_path())
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    with get_conn() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS candidates (
                id INTEGER PRIMARY KEY,
                canonical_name TEXT NOT NULL,
                seniority TEXT DEFAULT '',
                target_fit TEXT DEFAULT '',
                tags TEXT DEFAULT '',
                notes TEXT DEFAULT '',
                approved INTEGER DEFAULT 0,
                created_at TEXT,
                updated_at TEXT
            );

            CREATE TABLE IF NOT EXISTS documents (
                id INTEGER PRIMARY KEY,
                candidate_id INTEGER NULL,
                filename TEXT,
                file_path TEXT,
                source_type TEXT,
                detected_name TEXT,
                confidence INTEGER,
                status TEXT,
                raw_text TEXT,
                extraction_error TEXT,
                created_at TEXT,
                updated_at TEXT
            );

            CREATE TABLE IF NOT EXISTS aliases (
                id INTEGER PRIMARY KEY,
                candidate_id INTEGER,
                alias TEXT
            );

            CREATE TABLE IF NOT EXISTS chat_logs (
                id INTEGER PRIMARY KEY,
                question TEXT,
                answer TEXT,
                created_at TEXT
            );

            CREATE TABLE IF NOT EXISTS candidate_name_repair_backup (
                id INTEGER PRIMARY KEY,
                candidate_id INTEGER,
                old_name TEXT,
                proposed_name TEXT,
                evidence_type TEXT,
                evidence_line TEXT,
                batch_id TEXT,
                created_at TEXT
            );

            CREATE TABLE IF NOT EXISTS coverage_action_log (
                id INTEGER PRIMARY KEY,
                action_type TEXT,
                payload TEXT,
                batch_id TEXT,
                created_at TEXT
            );
            """
        )
        existing_cols = {r["name"] for r in conn.execute("PRAGMA table_info(documents)").fetchall()}
        migrations = {
            "original_zip_filename": "TEXT DEFAULT ''",
            "internal_zip_path": "TEXT DEFAULT ''",
            "original_basename": "TEXT DEFAULT ''",
            "warning_flags": "TEXT DEFAULT ''",
            "identity_evidence": "TEXT DEFAULT ''",
            "bulk_safe": "INTEGER DEFAULT 0",
            "bulk_safe_reason": "TEXT DEFAULT ''",
            "import_batch_id": "TEXT DEFAULT ''",
            "file_hash_sha256": "TEXT DEFAULT ''",
            "source_folder_type": "TEXT DEFAULT 'unknown'",
            "extraction_status": "TEXT DEFAULT ''",
            "proposed_canonical_name": "TEXT DEFAULT ''",
            "duplicate_of_document_id": "INTEGER NULL",
            "final_accounting_state": "TEXT DEFAULT 'manual_review_needed'",
            "accounting_reason": "TEXT DEFAULT ''",
        }
        for col, ddl in migrations.items():
            if col not in existing_cols:
                conn.execute(f"ALTER TABLE documents ADD COLUMN {col} {ddl}")
        conn.commit()


def rows(sql: str, params: Iterable[Any] = ()) -> list[sqlite3.Row]:
    with get_conn() as conn:
        return conn.execute(sql, tuple(params)).fetchall()


def row(sql: str, params: Iterable[Any] = ()) -> sqlite3.Row | None:
    with get_conn() as conn:
        return conn.execute(sql, tuple(params)).fetchone()


def execute(sql: str, params: Iterable[Any] = ()) -> int:
    with get_conn() as conn:
        cur = conn.execute(sql, tuple(params))
        conn.commit()
        return int(cur.lastrowid)


def upsert_document(
    filename: str,
    file_path: str,
    source_type: str,
    detected_name: str,
    confidence: int,
    status: str,
    raw_text: str,
    extraction_error: str = "",
    original_zip_filename: str = "",
    internal_zip_path: str = "",
    original_basename: str = "",
    warning_flags: str = "",
    identity_evidence: str = "",
    bulk_safe: int = 0,
    bulk_safe_reason: str = "",
    import_batch_id: str = "",
    file_hash_sha256: str = "",
    source_folder_type: str = "unknown",
    extraction_status: str = "",
    proposed_canonical_name: str = "",
    duplicate_of_document_id: int | None = None,
    final_accounting_state: str = "manual_review_needed",
    accounting_reason: str = "",
) -> int:
    existing = row("SELECT id FROM documents WHERE file_path = ?", (file_path,))
    stamp = now()
    if existing:
        execute(
            """
            UPDATE documents
            SET filename=?, source_type=?, detected_name=?, confidence=?, status=?,
                raw_text=?, extraction_error=?, original_zip_filename=?,
                internal_zip_path=?, original_basename=?, warning_flags=?,
                identity_evidence=?, bulk_safe=?, bulk_safe_reason=?, updated_at=?
                , import_batch_id=?, file_hash_sha256=?, source_folder_type=?,
                extraction_status=?, proposed_canonical_name=?,
                duplicate_of_document_id=?, final_accounting_state=?,
                accounting_reason=?
            WHERE id=?
            """,
            (
                filename, source_type, detected_name, confidence, status, raw_text,
                extraction_error, original_zip_filename, internal_zip_path,
                original_basename or filename, warning_flags, identity_evidence,
                int(bool(bulk_safe)), bulk_safe_reason, stamp, import_batch_id,
                file_hash_sha256, source_folder_type, extraction_status,
                proposed_canonical_name, duplicate_of_document_id,
                final_accounting_state, accounting_reason, existing["id"],
            ),
        )
        return int(existing["id"])
    return execute(
        """
        INSERT INTO documents
        (filename, file_path, source_type, detected_name, confidence, status,
         raw_text, extraction_error, original_zip_filename, internal_zip_path,
         original_basename, warning_flags, identity_evidence, bulk_safe,
         bulk_safe_reason, import_batch_id, file_hash_sha256, source_folder_type,
         extraction_status, proposed_canonical_name, duplicate_of_document_id,
         final_accounting_state, accounting_reason, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            filename, file_path, source_type, detected_name, confidence, status,
            raw_text, extraction_error, original_zip_filename, internal_zip_path,
            original_basename or filename, warning_flags, identity_evidence,
            int(bool(bulk_safe)), bulk_safe_reason, import_batch_id,
            file_hash_sha256, source_folder_type, extraction_status,
            proposed_canonical_name, duplicate_of_document_id,
            final_accounting_state, accounting_reason, stamp, stamp,
        ),
    )


def update_document_detection(
    document_id: int,
    source_type: str,
    detected_name: str,
    confidence: int,
    status: str,
    warning_flags: str = "",
    identity_evidence: str = "",
    bulk_safe: int = 0,
    bulk_safe_reason: str = "",
) -> None:
    execute(
        """
        UPDATE documents
        SET source_type=?, detected_name=?, confidence=?, status=?,
            warning_flags=?, identity_evidence=?, bulk_safe=?,
            bulk_safe_reason=?, updated_at=?
        WHERE id=?
        """,
        (
            source_type, detected_name, confidence, status, warning_flags,
            identity_evidence, int(bool(bulk_safe)), bulk_safe_reason,
            now(), document_id,
        ),
    )


def repair_source_folder_types() -> int:
    changed = 0
    with get_conn() as conn:
        docs = conn.execute(
            """
            SELECT id, filename, file_path, internal_zip_path, original_zip_filename,
                   original_basename, source_folder_type, source_type
            FROM documents
            """
        ).fetchall()
        for doc in docs:
            inferred = infer_source_folder_type(
                doc["file_path"] or "",
                doc["internal_zip_path"] or "",
                doc["filename"] or "",
                doc["original_zip_filename"] or "",
                doc["original_basename"] or "",
            )
            source_type = doc["source_type"] or "unknown"
            repaired_source_type = source_type
            if inferred == "resume_folder":
                repaired_source_type = "resume"
            elif inferred in {"linkedin_folder", "root_profile"} and source_type == "unknown":
                repaired_source_type = "linkedin"
            if (
                inferred == "unknown"
                or (inferred == (doc["source_folder_type"] or "unknown") and repaired_source_type == source_type)
            ):
                continue
            conn.execute(
                "UPDATE documents SET source_folder_type=?, source_type=?, updated_at=? WHERE id=?",
                (inferred, repaired_source_type, now(), doc["id"]),
            )
            changed += 1
        conn.commit()
    return changed


def document_by_hash(file_hash_sha256: str) -> sqlite3.Row | None:
    if not file_hash_sha256:
        return None
    return row(
        "SELECT * FROM documents WHERE file_hash_sha256=? AND COALESCE(final_accounting_state, '')!='duplicate_of_existing_document' LIMIT 1",
        (file_hash_sha256,),
    )


def mark_document_duplicate(document_id: int, duplicate_of_document_id: int | None, reason: str = "same SHA256 file hash") -> None:
    execute(
        """
        UPDATE documents
        SET status='skipped', duplicate_of_document_id=?,
            final_accounting_state='duplicate_of_existing_document',
            accounting_reason=?, updated_at=?
        WHERE id=?
        """,
        (duplicate_of_document_id, reason, now(), document_id),
    )


def update_document_accounting(document_id: int, state: str, reason: str = "") -> None:
    execute(
        "UPDATE documents SET final_accounting_state=?, accounting_reason=?, updated_at=? WHERE id=?",
        (state, reason, now(), document_id),
    )


def link_document_candidate(document_id: int, candidate_id: int) -> None:
    execute(
        "UPDATE documents SET candidate_id=?, final_accounting_state='attached_to_approved_candidate', accounting_reason='linked to candidate', updated_at=? WHERE id=?",
        (candidate_id, now(), document_id),
    )


def create_candidate(name: str, approved: int = 1) -> int:
    if blocked_candidate_name(name):
        raise ValueError(f"Blocked candidate name: {name}")
    stamp = now()
    cid = execute(
        """
        INSERT INTO candidates (canonical_name, approved, created_at, updated_at)
        VALUES (?, ?, ?, ?)
        """,
        (name.strip(), approved, stamp, stamp),
    )
    add_alias(cid, name)
    return cid


def add_alias(candidate_id: int, alias: str) -> None:
    alias = (alias or "").strip()
    if not alias:
        return
    exists = row("SELECT id FROM aliases WHERE candidate_id=? AND lower(alias)=lower(?)", (candidate_id, alias))
    if not exists:
        execute("INSERT INTO aliases (candidate_id, alias) VALUES (?, ?)", (candidate_id, alias))


def find_candidate_by_name(name: str) -> sqlite3.Row | None:
    clean = (name or "").strip()
    if not clean:
        return None
    found = row("SELECT * FROM candidates WHERE lower(canonical_name)=lower(?)", (clean,))
    if found:
        return found
    return row(
        """
        SELECT c.* FROM candidates c
        JOIN aliases a ON a.candidate_id = c.id
        WHERE lower(a.alias)=lower(?)
        LIMIT 1
        """,
        (clean,),
    )


def get_or_create_candidate(name: str, approved: int = 0) -> int:
    existing = find_candidate_by_name(name)
    if existing:
        return int(existing["id"])
    return create_candidate(name, approved=approved)


def approve_document(document_id: int, name: str, candidate_id: int | None = None, create_if_missing: bool = True) -> int:
    clean = (name or "").strip()
    if not clean and candidate_id is None:
        raise ValueError("A candidate name or candidate id is required.")
    if candidate_id is None and blocked_candidate_name(clean):
        raise ValueError(f"Blocked candidate name: {clean}")
    if candidate_id is None:
        existing = find_candidate_by_name(clean)
        candidate_id = int(existing["id"]) if existing else (create_candidate(clean, approved=1) if create_if_missing else None)
    if candidate_id is None:
        raise ValueError("Candidate could not be resolved.")
    if clean:
        add_alias(candidate_id, clean)
    execute(
        """
        UPDATE documents
        SET candidate_id=?, detected_name=COALESCE(NULLIF(?, ''), detected_name),
            status='approved', final_accounting_state='attached_to_approved_candidate',
            accounting_reason='approved and attached', updated_at=?
        WHERE id=?
        """,
        (candidate_id, clean, now(), document_id),
    )
    execute("UPDATE candidates SET approved=1, updated_at=? WHERE id=?", (now(), candidate_id))
    return int(candidate_id)


def skip_document(document_id: int) -> None:
    execute(
        "UPDATE documents SET status='skipped', final_accounting_state='manual_review_needed', accounting_reason='skipped in review', updated_at=? WHERE id=?",
        (now(), document_id),
    )


def candidate_docs(candidate_id: int) -> list[sqlite3.Row]:
    return rows("SELECT * FROM documents WHERE candidate_id=? ORDER BY source_type, filename", (candidate_id,))


def all_candidates(include_unapproved: bool = True) -> list[sqlite3.Row]:
    if include_unapproved:
        return rows("SELECT * FROM candidates ORDER BY canonical_name")
    return rows("SELECT * FROM candidates WHERE approved=1 ORDER BY canonical_name")


def merge_candidates(source_id: int, target_id: int) -> None:
    if source_id == target_id:
        return
    source = row("SELECT * FROM candidates WHERE id=?", (source_id,))
    target = row("SELECT * FROM candidates WHERE id=?", (target_id,))
    if not source or not target:
        return
    add_alias(target_id, source["canonical_name"])
    for a in rows("SELECT alias FROM aliases WHERE candidate_id=?", (source_id,)):
        add_alias(target_id, a["alias"])
    execute("UPDATE documents SET candidate_id=?, updated_at=? WHERE candidate_id=?", (target_id, now(), source_id))
    for field in ("seniority", "target_fit", "tags", "notes"):
        if source[field] and source[field] not in (target[field] or ""):
            sep = "\n" if field == "notes" else ", "
            merged = (target[field] or "") + (sep if target[field] else "") + source[field]
            execute(f"UPDATE candidates SET {field}=?, updated_at=? WHERE id=?", (merged, now(), target_id))
    execute("DELETE FROM aliases WHERE candidate_id=?", (source_id,))
    execute("DELETE FROM candidates WHERE id=?", (source_id,))


def log_coverage_action(action_type: str, payload: dict, batch_id: str | None = None) -> None:
    stamp = now()
    execute(
        "INSERT INTO coverage_action_log (action_type, payload, batch_id, created_at) VALUES (?, ?, ?, ?)",
        (action_type, json.dumps(payload), batch_id or stamp, stamp),
    )


def coverage_summary() -> dict[str, int | str]:
    result: dict[str, int | str] = {}
    scalar_queries = {
        "total imported supported documents": "SELECT COUNT(*) n FROM documents",
        "resume-folder documents": "SELECT COUNT(*) n FROM documents WHERE source_folder_type='resume_folder'",
        "LinkedIn/profile documents": "SELECT COUNT(*) n FROM documents WHERE source_folder_type IN ('linkedin_folder', 'root_profile') OR source_type='linkedin'",
        "approved candidates": "SELECT COUNT(*) n FROM candidates WHERE approved=1",
        "approved attached documents": "SELECT COUNT(*) n FROM documents WHERE final_accounting_state='attached_to_approved_candidate' OR status='approved'",
        "duplicate documents": "SELECT COUNT(*) n FROM documents WHERE final_accounting_state='duplicate_of_existing_document'",
        "rejected non-person documents": "SELECT COUNT(*) n FROM documents WHERE final_accounting_state='rejected_non_person'",
        "extraction failed documents": "SELECT COUNT(*) n FROM documents WHERE final_accounting_state='extraction_failed' OR extraction_status='failed'",
        "manual review documents": "SELECT COUNT(*) n FROM documents WHERE final_accounting_state='manual_review_needed'",
        "unaccounted documents": "SELECT COUNT(*) n FROM documents WHERE COALESCE(final_accounting_state, '')=''",
    }
    for label, sql in scalar_queries.items():
        result[label] = int(row(sql)["n"])
    batch = row("SELECT import_batch_id FROM documents WHERE COALESCE(import_batch_id, '')!='' ORDER BY id DESC LIMIT 1")
    result["current import batch"] = batch["import_batch_id"] if batch else ""
    return result


def coverage_documents(state: str | None = None) -> list[sqlite3.Row]:
    if state:
        return rows("SELECT * FROM documents WHERE final_accounting_state=? ORDER BY source_folder_type, original_basename, id", (state,))
    return rows("SELECT * FROM documents ORDER BY source_folder_type, original_basename, id")


def rollback_last_coverage_action() -> int:
    action = row("SELECT * FROM coverage_action_log ORDER BY id DESC LIMIT 1")
    if not action:
        return 0
    payload = json.loads(action["payload"] or "{}")
    count = 0
    with get_conn() as conn:
        if action["action_type"] == "create_candidates":
            for candidate_id in payload.get("candidate_ids", []):
                conn.execute("UPDATE documents SET candidate_id=NULL, status='needs_review', final_accounting_state='manual_review_needed', accounting_reason='rollback create candidate' WHERE candidate_id=?", (candidate_id,))
                conn.execute("DELETE FROM aliases WHERE candidate_id=?", (candidate_id,))
                conn.execute("DELETE FROM candidates WHERE id=?", (candidate_id,))
                count += 1
        elif action["action_type"] == "attach_documents":
            for item in payload.get("documents", []):
                conn.execute(
                    "UPDATE documents SET candidate_id=?, status=?, final_accounting_state=?, accounting_reason='rollback attach' WHERE id=?",
                    (item.get("old_candidate_id"), item.get("old_status"), item.get("old_state"), item.get("document_id")),
                )
                count += 1
        elif action["action_type"] in {"reject_documents", "mark_duplicates"}:
            for item in payload.get("documents", []):
                conn.execute(
                    "UPDATE documents SET status=?, duplicate_of_document_id=?, final_accounting_state=?, accounting_reason='rollback state' WHERE id=?",
                    (item.get("old_status"), item.get("old_duplicate_of_document_id"), item.get("old_state"), item.get("document_id")),
                )
                count += 1
        elif action["action_type"] == "rename_candidates":
            for item in payload.get("candidates", []):
                conn.execute("UPDATE candidates SET canonical_name=?, updated_at=? WHERE id=?", (item.get("old_name"), now(), item.get("candidate_id")))
                count += 1
        conn.execute("DELETE FROM coverage_action_log WHERE id=?", (action["id"],))
        conn.commit()
    return count


def log_chat(question: str, answer: str) -> None:
    execute("INSERT INTO chat_logs (question, answer, created_at) VALUES (?, ?, ?)", (question, answer, now()))


def apply_name_repairs(repairs: list[dict]) -> int:
    if not repairs:
        return 0
    stamp = now()
    batch_id = stamp
    count = 0
    with get_conn() as conn:
        for repair in repairs:
            candidate_id = int(repair["candidate_id"])
            old_name = repair["old_name"]
            proposed_name = repair["proposed_name"].strip()
            if blocked_candidate_name(proposed_name):
                continue
            conn.execute(
                """
                INSERT INTO candidate_name_repair_backup
                (candidate_id, old_name, proposed_name, evidence_type, evidence_line, batch_id, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    candidate_id,
                    old_name,
                    proposed_name,
                    repair.get("evidence_type", ""),
                    repair.get("evidence_line", ""),
                    batch_id,
                    stamp,
                ),
            )
            conn.execute(
                "UPDATE candidates SET canonical_name=?, updated_at=? WHERE id=?",
                (proposed_name, stamp, candidate_id),
            )
            conn.execute("INSERT INTO aliases (candidate_id, alias) VALUES (?, ?)", (candidate_id, old_name))
            conn.execute("INSERT INTO aliases (candidate_id, alias) VALUES (?, ?)", (candidate_id, proposed_name))
            count += 1
        conn.commit()
    return count


def rollback_last_name_repair() -> int:
    batch = row("SELECT batch_id FROM candidate_name_repair_backup ORDER BY id DESC LIMIT 1")
    if not batch:
        return 0
    batch_id = batch["batch_id"]
    backups = rows(
        """
        SELECT * FROM candidate_name_repair_backup
        WHERE batch_id=?
        ORDER BY id DESC
        """,
        (batch_id,),
    )
    count = 0
    with get_conn() as conn:
        for backup in backups:
            conn.execute(
                "UPDATE candidates SET canonical_name=?, updated_at=? WHERE id=?",
                (backup["old_name"], now(), backup["candidate_id"]),
            )
            count += 1
        conn.execute("DELETE FROM candidate_name_repair_backup WHERE batch_id=?", (batch_id,))
        conn.commit()
    return count

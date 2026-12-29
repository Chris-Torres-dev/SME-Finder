from __future__ import annotations

import io
import hashlib
import json
import os
import shutil
import time
from pathlib import Path

import pandas as pd
import streamlit as st

import auth
import cloud_db
import extractor
import roster_service
from imports.document_type import REJECT, REVIEW, check_document
from imports.processing import has_job_title, mapping_uses_seven_sections, normalize_tabular_candidates, normalize_tabular_import, row_from_document_text
from imports.schema_mapping import IGNORE_FIELD, IGNORE_LABEL, NORMALIZED_FIELDS, populated_ignored_columns, preview_dataframe, validate_mapping
from components.feedback import safe_error
from security.exports import formula_safe_frame
from services.request_control import RequestDecision, request_fingerprint
from services.enrichment_selection import (
    CONFIRMATION_KEY as ENRICHMENT_CONFIRMATION_KEY,
    DRY_RUN_KEY as ENRICHMENT_DRY_RUN_KEY,
    SECOND_CONFIRMATION_KEY as ENRICHMENT_SECOND_CONFIRMATION_KEY,
    clear_enrichment_state,
    consume_clear_after_success,
    dry_run_matches_selection,
    initialize_selection_state,
    persist_widget_selection,
    request_clear_after_success,
    scoped_key as enrichment_scoped_key,
    selected_candidate_ids,
)
from services.profile_enrichment import (
    EnrichmentRunner,
    RAW_SOURCE_FIELDS,
    SUPPORTED_FIELDS,
    audit_candidates,
    estimate_enrichment_cost_microunits,
    has_usable_enrichment_source,
    is_blank,
)


MAX_UPLOAD_BYTES = 25 * 1024 * 1024
MAX_UPLOAD_FILES = 20
MAX_TABULAR_ROWS = 10_000
MAX_DOCUMENT_BATCH_SECONDS = 180
DOCUMENT_SUFFIXES = {".pdf", ".docx", ".doc", ".txt", ".zip"}
TABLE_SUFFIXES = {".csv", ".xlsx", ".json"}
ALLOWED_UPLOAD_SUFFIXES = DOCUMENT_SUFFIXES | TABLE_SUFFIXES


def _enrichment_report_csv(rows: list[dict]) -> str | None:
    if not rows:
        return None
    return formula_safe_frame(pd.DataFrame(rows)).to_csv(index=False)


def _consume_request_budget(backend: cloud_db.Backend, action: str, request_hash: str = "") -> RequestDecision:
    consume = getattr(backend, "consume_request_budget", None)
    if not callable(consume):
        return RequestDecision(True, remaining=1)
    return consume(action, request_hash)


def _validate_uploads(uploads) -> list[str]:
    errors = []
    if len(uploads or []) > MAX_UPLOAD_FILES:
        errors.append(f"Select no more than {MAX_UPLOAD_FILES} files per import.")
    for uploaded in uploads or []:
        suffix = Path(str(getattr(uploaded, "name", ""))).suffix.lower()
        if suffix not in ALLOWED_UPLOAD_SUFFIXES:
            errors.append(
                f"{uploaded.name}: unsupported file type. Use PDF, DOCX, DOC, TXT, ZIP, CSV, XLSX, or JSON."
            )
            continue
        size = int(getattr(uploaded, "size", 0) or len(uploaded.getbuffer()))
        if size > MAX_UPLOAD_BYTES:
            errors.append(f"{uploaded.name}: exceeds the 25 MB file limit.")
    return errors


def _partition_uploads(uploads) -> tuple[list, list]:
    """Route one uploader's files into the existing document and table flows."""
    selected = list(uploads or [])
    document_uploads = [
        item for item in selected if Path(item.name).suffix.lower() in DOCUMENT_SUFFIXES
    ]
    table_uploads = [
        item for item in selected if Path(item.name).suffix.lower() in TABLE_SUFFIXES
    ]
    return document_uploads, table_uploads


def _frame_to_xlsx_bytes(frame: pd.DataFrame, *, sheet_name: str = "Candidates") -> bytes:
    output = io.BytesIO()
    with pd.ExcelWriter(output, engine="openpyxl") as writer:
        frame.to_excel(writer, index=False, sheet_name=sheet_name)
    return output.getvalue()


def _import_fingerprint(uploads, mapping: dict[str, str] | None = None, *, skip_review: bool = False) -> str:
    digest = hashlib.sha256()
    for uploaded in uploads or []:
        digest.update(str(uploaded.name).encode("utf-8", errors="replace"))
        digest.update(bytes(uploaded.getbuffer()))
    digest.update(json.dumps(mapping or {}, sort_keys=True).encode("utf-8"))
    digest.update(str(skip_review).encode("ascii"))
    return digest.hexdigest()


def _read_table_upload(uploaded) -> pd.DataFrame:
    suffix = Path(uploaded.name).suffix.lower()
    if suffix == ".csv":
        frame = pd.read_csv(uploaded)
    elif suffix == ".xlsx":
        frame = pd.read_excel(uploaded)
    elif suffix == ".json":
        data = json.load(uploaded)
        if isinstance(data, dict):
            data = data.get("rows") or data.get("candidates") or [data]
        frame = pd.DataFrame(data)
    else:
        raise ValueError("Unsupported tabular file.")
    if len(frame) > MAX_TABULAR_ROWS:
        raise ValueError(f"The file contains more than {MAX_TABULAR_ROWS:,} rows. Split it into smaller imports.")
    return frame


def process_document_uploads(uploads, backend: cloud_db.Backend, *, provider=None, progress=None, use_ai: bool | None = None) -> dict[str, int | list[str]]:
    rows_by_name: dict[str, list[dict]] = {}
    failures: list[str] = []
    documents = 0
    unsupported_blocked = 0
    identified = 0
    if use_ai is False:
        provider = None
    elif provider is None:
        provider = backend.runtime_gemini_provider()
    fallbacks = 0

    def note_fallback():
        nonlocal fallbacks
        fallbacks += 1
    uploads = list(uploads or [])
    total = max(1, len(uploads))
    temp_paths: list[str] = []
    deadline = time.monotonic() + MAX_DOCUMENT_BATCH_SECONDS
    batch_timed_out = False

    def report(value: float, text: str) -> None:
        if progress:
            progress.progress(max(0.0, min(value, 0.98)), text=text)

    for index, uploaded in enumerate(uploads, start=1):
        if time.monotonic() >= deadline:
            failures.append("Import processing reached the three-minute batch limit. Retry the remaining files in a smaller batch.")
            batch_timed_out = True
            break
        file_start = 0.05 + (0.65 * (index - 1) / total)
        file_width = 0.65 / total
        report(file_start, f"Preparing {uploaded.name}")
        suffix = Path(uploaded.name).suffix.lower()
        temp_path = extractor.save_uploaded_file_to_temp(uploaded)
        temp_paths.append(temp_path)
        extract_root = ""
        try:
            extracted_items = []
            if suffix == ".zip":
                report(file_start + file_width * 0.15, f"Checking archive safety for {uploaded.name}")
                extracted, ignored, errors, extract_root = extractor.extract_zip_safely(temp_path, uploaded.name)
                unsupported_blocked += ignored
                for error in errors:
                    if "unsafe ZIP member" in error or "unsafe" in error.lower():
                        continue
                    failures.append(error)
                extracted_items.extend((item["display_name"], item["path"], Path(item["path"]).suffix.lower()) for item in extracted)
            else:
                extracted_items.append((uploaded.name, temp_path, suffix))
            for display_name, path, item_suffix in extracted_items:
                if time.monotonic() >= deadline:
                    failures.append("Import processing reached the three-minute batch limit. Retry the remaining files in a smaller batch.")
                    batch_timed_out = True
                    break
                report(file_start + file_width * 0.25, f"Extracting text from {display_name}")
                text, error = extractor.extract_text(path)
                structured_text = extractor.extract_pdf_structured(path) if item_suffix == ".pdf" else None
                documents += 1
                if error:
                    failures.append(f"{display_name}: {error}")
                    continue
                check = check_document(text, filename=display_name, has_job_title=has_job_title(text))
                if check.decision == REJECT:
                    # Stop before any AI call: this text is not a candidate's.
                    failures.append(f"{display_name}: {check.reason}. No candidate was created")
                    continue
                if not text.strip():
                    report(file_start + file_width * 0.45, f"Preparing review result for {display_name}")
                    row = row_from_document_text(
                        "",
                        filename=display_name,
                        suffix=item_suffix,
                        skip_review=False,
                        provider=None,
                        structured_text=structured_text,
                    )
                else:
                    provider_label = "Gemini" if provider else "deterministic extraction"
                    report(file_start + file_width * 0.45, f"Waiting for {provider_label} for {display_name}")
                    row = row_from_document_text(
                        text,
                        filename=display_name,
                        suffix=item_suffix,
                        skip_review=False,
                        provider=provider,
                        structured_text=structured_text,
                        on_provider_failure=note_fallback,
                    )
                report(file_start + file_width * 0.85, f"Candidate analysis finished for {display_name}")
                if time.monotonic() >= deadline:
                    failures.append("Import processing reached the three-minute batch limit. Retry the remaining files in a smaller batch.")
                    batch_timed_out = True
                    break
                if not row.get("canonical_name"):
                    failures.append(
                        f"{display_name}: no candidate identity could be determined confidently; "
                        "owner review is required and no candidate was created"
                    )
                    continue
                if check.decision == REVIEW:
                    roster_service._append_import_review(row, check.reason)
                identified += 1
                normalized = row["normalized_name"]
                group = rows_by_name.setdefault(normalized, [])
                # Names are not unique. Match only on shared, non-conflicting
                # contact evidence or a repeated copy of the same source.
                marker = cloud_db._candidate_identity_marker(row)
                source = row.get(cloud_db.PROTECTED_SOURCE_TEXT_FIELD)
                matches = [
                    index for index, existing in enumerate(group)
                    if not cloud_db._candidate_identity_conflicts(existing, row)
                    and (
                        (marker and marker == cloud_db._candidate_identity_marker(existing))
                        or (source and source == existing.get(cloud_db.PROTECTED_SOURCE_TEXT_FIELD))
                    )
                ]
                if len(matches) == 1:
                    group[matches[0]] = cloud_db._merge_candidate_values(group[matches[0]], row)
                else:
                    group.append(row)
        except Exception as exc:
            failures.append(f"{uploaded.name}: {safe_error(exc, action='Document import')}")
        finally:
            if suffix == ".zip":
                shutil.rmtree(extract_root, ignore_errors=True)
        if batch_timed_out:
            break
    for path in temp_paths:
        try:
            os.remove(path)
        except OSError:
            pass
    rows = []
    for group in rows_by_name.values():
        for row in group:
            if len(group) > 1:
                roster_service._append_import_review(
                    row, "Same name with different identity evidence. Kept separate for review."
                )
            rows.append(row)
    report(0.78, "Checking the active workspace for existing candidates")
    before = {
        candidate.get("normalized_name"): (candidate.get("review_flag"), candidate.get("review_reason"))
        for candidate in backend.list_candidates()
    }
    report(0.88, "Saving analyzed candidates to the active workspace")
    saved = backend.upsert_roster(rows, "document_batch") if rows else 0
    report(0.94, "Refreshing import results")
    after_rows = backend.list_candidates()
    after = {candidate.get("normalized_name") for candidate in after_rows}
    added = len(after - before.keys())
    updated_or_merged = max(0, saved - added)
    requiring_review = sum(1 for row in rows if row.get("review_flag") or row.get("review_reason"))
    requiring_review = max(requiring_review, sum(
        1 for row in after_rows if (row.get("review_flag") or row.get("review_reason"))
        and before.get(row.get("normalized_name")) != (row.get("review_flag"), row.get("review_reason"))
    ))
    backend.record_usage_event(
        "ai_document_analysis",
        metadata={
            "provider": "gemini" if provider else "deterministic",
            "model": getattr(provider, "extraction_model", ""),
            "document_count": documents,
            "success": not failures,
        },
    )
    return {
        "documents_analyzed": documents,
        "ai_fallbacks": fallbacks,
        "candidates_added": added,
        "candidates_updated": updated_or_merged,
        # Every document that named a person either added one or joined one.
        "candidates_merged": max(0, identified - added),
        "items_requiring_review": requiring_review,
        "failures": failures,
        "unsafe_members_blocked": unsupported_blocked,
    }


def _render_profile_enrichment(backend: cloud_db.Backend) -> None:
    st.caption(
        "Fill blank profile sections using the candidate's stored source documents. "
        "Existing values are not replaced."
    )
    # Supplemental TXT parsing remains available in services.profile_enrichment
    # for compatibility with stored jobs, but new source material must enter
    # through Import candidates and be persisted before enrichment.
    supplemental_profiles = []
    try:
        candidates = backend.list_candidates()
        load_source_material = getattr(backend, "candidate_source_material_for_candidates", None)
        source_material = (
            load_source_material([candidate.get("id") for candidate in candidates])
            if callable(load_source_material)
            else {}
        )
        audit = audit_candidates(
            candidates,
            supplemental_profiles,
            source_contents_by_candidate=source_material,
        )
    except Exception as exc:
        st.error(safe_error(exc, action="Profile enrichment audit"))
        return

    with st.expander("Enrichment audit"):
        metrics = st.columns(5)
        metrics[0].metric("Candidates", int(audit["total_candidates"]))
        metrics[1].metric("Usable source", int(audit["candidates_with_usable_source"]))
        metrics[2].metric("Already enriched", int(audit["candidates_already_enriched"]))
        metrics[3].metric("Need enrichment", int(audit["candidates_needing_enrichment"]))
        metrics[4].metric("No source", int(audit["candidates_without_source_information"]))
        st.dataframe(
            [
                {"Structured field": field, "Populated candidates": count}
                for field, count in audit["structured_field_population"].items()
            ],
            width="stretch",
            hide_index=True,
        )
        if audit["duplicate_candidate_names"]:
            st.warning("Duplicate canonical names require review before supplemental matching.")
            st.write(audit["duplicate_candidate_names"])

    actor_user_id = str(getattr(backend, "actor_user_id", "") or "")
    company_id = str(backend.tenant_id)
    if consume_clear_after_success(
        st.session_state,
        user_id=actor_user_id,
        company_id=company_id,
    ):
        clear_enrichment_state(
            st.session_state,
            user_id=actor_user_id,
            company_id=company_id,
        )

    supplemental_keys = {" ".join(profile.canonical_name.casefold().split()) for profile in supplemental_profiles}
    eligible = [
        candidate for candidate in candidates
        if has_usable_enrichment_source(
            candidate,
            supplemental_keys=supplemental_keys,
            source_contents=source_material.get(str(candidate.get("id")), []),
        )
    ]
    eligible_by_id = {str(candidate.get("id")): candidate for candidate in eligible}
    eligible_ids = list(eligible_by_id)
    labels_by_id = {
        candidate_id: f"{candidate.get('canonical_name', '')} | {candidate.get('id')}"
        for candidate_id, candidate in eligible_by_id.items()
    }
    selected_widget_key, _persisted_ids = initialize_selection_state(
        st.session_state,
        user_id=actor_user_id,
        company_id=company_id,
        eligible_ids=eligible_ids,
    )
    st.multiselect(
        "Selected candidates",
        eligible_ids,
        key=selected_widget_key,
        format_func=lambda candidate_id: labels_by_id.get(str(candidate_id), str(candidate_id)),
        on_change=persist_widget_selection,
        args=(st.session_state,),
        kwargs={
            "user_id": actor_user_id,
            "company_id": company_id,
            "eligible_ids": eligible_ids,
        },
    )
    selected_id_strings = selected_candidate_ids(
        st.session_state,
        user_id=actor_user_id,
        company_id=company_id,
        eligible_ids=eligible_ids,
    )
    selected_ids = [eligible_by_id[candidate_id].get("id") for candidate_id in selected_id_strings]
    action = st.selectbox(
        "Backfill action",
        ["Enrich selected candidates", "Enrich all eligible candidates", "Retry failed candidates", "Resume interrupted job"],
    )
    jobs = backend.list_enrichment_jobs(limit=50)
    retry_ids: list[object] = []
    if action in {"Retry failed candidates", "Resume interrupted job"}:
        wanted_job_status = {"completed_with_errors"} if action == "Retry failed candidates" else {"running", "interrupted"}
        source_jobs = [job for job in jobs if str(job.get("status")) in wanted_job_status]
        for job in source_jobs:
            for item in backend.list_enrichment_job_items(str(job.get("id"))):
                allowed_statuses = {"provider_failed", "database_failed"} if action == "Retry failed candidates" else {"pending", "running", "provider_failed", "database_failed"}
                if str(item.get("status")) in allowed_statuses:
                    retry_ids.append(item.get("candidate_id"))
        retry_ids = list(dict.fromkeys(retry_ids))
        st.caption(f"{len(retry_ids)} candidate(s) are eligible for this recovery action.")

    if action == "Enrich selected candidates":
        run_ids = selected_ids
    elif action == "Enrich all eligible candidates":
        run_ids = [candidate.get("id") for candidate in eligible]
    else:
        run_ids = retry_ids
    estimated_calls = len(run_ids)
    try:
        extraction_model = str(backend.ai_provider_status().extraction_model or "")
    except Exception:
        extraction_model = ""
    supplemental_text = {
        " ".join(profile.canonical_name.casefold().split()): profile.profile_text
        for profile in supplemental_profiles
    }
    run_id_strings = {str(value) for value in run_ids}
    estimated_cost_microunits = sum(
        estimate_enrichment_cost_microunits(
            "\n".join([
                *(str(candidate.get(field) or "") for field in RAW_SOURCE_FIELDS),
                *(
                    str(item.get("content") or "")
                    for item in candidate.get("candidate_evidence") or []
                    if isinstance(item, dict)
                ),
                supplemental_text.get(" ".join(str(candidate.get("canonical_name") or "").casefold().split()), ""),
            ]),
            extraction_model,
        )
        for candidate in candidates if str(candidate.get("id")) in run_id_strings
    )
    cost_text = (
        f"approximately ${estimated_cost_microunits / 1_000_000:.6f} at the recorded paid-tier list rates"
        if estimated_cost_microunits
        else "cost unavailable for the configured model"
    )
    st.caption(
        f"Dry-run estimate: {estimated_calls} provider call(s), {cost_text}. "
        "The estimate assumes up to 1,500 output tokens per candidate. Only blank supported fields will be filled; existing values remain unchanged."
    )
    run_candidates = [candidate for candidate in candidates if str(candidate.get("id")) in run_id_strings]
    with st.expander("Dry-run blank fields eligible to be filled"):
        st.dataframe(
            [
                {
                    "Field": field,
                    "Selected candidates with blank value": sum(
                        1 for candidate in run_candidates if is_blank(candidate.get(field))
                    ),
                }
                for field in SUPPORTED_FIELDS
            ],
            width="stretch",
            hide_index=True,
        )
    if not run_ids:
        st.info("Select at least one candidate before saving or starting enrichment.")
    if st.button("Save dry-run preview", disabled=not run_ids):
        auth.set_workspace_state(actor_user_id, company_id, ENRICHMENT_DRY_RUN_KEY, {
            "candidate_count": len(run_ids),
            "estimated_provider_calls": estimated_calls,
            "estimated_cost_microunits": estimated_cost_microunits,
            "candidate_ids": [str(value) for value in run_ids],
        })
        st.success("Dry-run preview saved in this session. No provider was called and no candidate was changed.")

    confirmation_key = enrichment_scoped_key(actor_user_id, company_id, ENRICHMENT_CONFIRMATION_KEY)
    second_confirmation_key = enrichment_scoped_key(actor_user_id, company_id, ENRICHMENT_SECOND_CONFIRMATION_KEY)
    confirmation = st.text_input(
        f"Type ENRICH {backend.tenant.slug} to confirm",
        key=confirmation_key,
    )
    second_confirmation = st.checkbox(
        "I confirm that only blank fields will be filled from isolated, source-backed candidate data",
        key=second_confirmation_key,
    )
    saved_dry_run = auth.get_workspace_state(actor_user_id, company_id, ENRICHMENT_DRY_RUN_KEY, {})
    selected_snapshot_matches = (
        action != "Enrich selected candidates"
        or dry_run_matches_selection(saved_dry_run, selected_id_strings)
    )
    if action == "Enrich selected candidates" and run_ids and not selected_snapshot_matches:
        st.caption("Save the current dry-run preview before starting this selection.")
    st.button(
        "Clear selection and confirmations",
        on_click=clear_enrichment_state,
        args=(st.session_state,),
        kwargs={"user_id": actor_user_id, "company_id": company_id},
    )
    start = st.button(
        "Start controlled enrichment",
        type="primary",
        disabled=(
            not run_ids
            or not selected_snapshot_matches
            or confirmation != f"ENRICH {backend.tenant.slug}"
            or not second_confirmation
        ),
    )
    if start:
        if not run_ids:
            st.error("Select at least one candidate before starting enrichment.")
            return
        provider = backend.runtime_gemini_provider()
        if provider is None:
            st.error("Configure and test the active company's Gemini provider before enrichment.")
        else:
            progress_bar = st.progress(0.0, text="Starting controlled enrichment")

            def report(counters: dict) -> None:
                total = max(1, int(counters["processed"]) + int(counters["remaining"]))
                progress_bar.progress(
                    int(counters["processed"]) / total,
                    text=(
                        f"Processed {counters['processed']} | Updated {counters['updated']} | "
                        f"Unchanged {counters['unchanged']} | Skipped {counters['skipped']} | "
                        f"Needs attention {counters['needs_attention']} | Provider failures {counters['provider_failures']} | "
                        f"Remaining {counters['remaining']} | Estimated cost ${counters['estimated_cost_microunits'] / 1_000_000:.6f}"
                    ),
                )

            try:
                result = EnrichmentRunner(backend, provider).run(
                    run_ids,
                    supplemental_profiles=supplemental_profiles,
                    progress=report,
                )
                progress_bar.progress(1.0, text="Profile enrichment complete")
                st.success(
                    f"Processed {result.get('processed', 0)} candidate(s); updated {result.get('updated', 0)}, "
                    f"skipped {result.get('skipped', 0)}, failed {result.get('failed', 0)}."
                )
                request_clear_after_success(
                    st.session_state,
                    user_id=actor_user_id,
                    company_id=company_id,
                )
                st.rerun()
            except Exception as exc:
                st.error(safe_error(exc, action="Profile enrichment"))

    if jobs:
        with st.expander("Enrichment jobs and report export"):
            st.dataframe(jobs, width="stretch", hide_index=True)
            selected_job = st.selectbox(
                "Report job",
                [str(job.get("id")) for job in jobs],
                key="profile_enrichment_report_job",
            )
            try:
                report_rows = backend.list_enrichment_job_items(selected_job)
                safe_rows = [
                    {
                        "candidate_id": row.get("candidate_id"),
                        "status": row.get("status"),
                        "fields_filled": row.get("fields_filled"),
                        "fields_skipped": row.get("fields_skipped"),
                        "review_required": row.get("review_required"),
                        "provider_failure_category": row.get("provider_failure_category"),
                        "enrichment_version": row.get("enrichment_version"),
                        "estimated_cost_microunits": row.get("estimated_cost_microunits"),
                        "actual_cost_microunits": row.get("actual_cost_microunits"),
                        "enriched_at": row.get("enriched_at"),
                    }
                    for row in report_rows
                ]
                report_csv = _enrichment_report_csv(safe_rows)
                if report_csv is not None:
                    st.download_button(
                        "Export enrichment report",
                        report_csv,
                        f"enrichment-{selected_job}.csv",
                        mime="text/csv",
                    )
                else:
                    st.info("This job has no enrichment items, so no report is available.")
            except Exception as exc:
                st.warning(safe_error(exc, action="Enrichment report export"))


def _render_candidate_import(
    backend: cloud_db.Backend,
    *,
    read_only: bool = False,
    can_manage: bool = False,
) -> None:
    if read_only:
        st.warning("Audited support mode is read-only. Imports are disabled.")
    elif not can_manage:
        st.caption("Imported people enter the workspace pending review. Only a Company Owner can clear review flags.")
    uploads = st.file_uploader(
        "Add candidate files",
        type=["pdf", "docx", "doc", "txt", "zip", "csv", "xlsx", "json"],
        accept_multiple_files=True,
        max_upload_size=25,
        disabled=read_only,
    )
    st.caption("Upload resumes, LinkedIn exports, candidate profiles, spreadsheets, or ZIP packages.")
    document_uploads, table_uploads = _partition_uploads(uploads)
    if uploads:
        document_label = "document file" if len(document_uploads) == 1 else "document files"
        table_label = "spreadsheet file" if len(table_uploads) == 1 else "spreadsheet files"
        st.caption(
            f"{len(document_uploads)} {document_label} · "
            f"{len(table_uploads)} {table_label}"
        )
    upload_errors = _validate_uploads(uploads)
    for error in upload_errors:
        st.error(error)
    table_mapping: dict[str, str] | None = None
    mapping_errors: list[str] = []
    schema_errors: list[str] = []
    ignored_columns_confirmed = True
    if table_uploads:
        with st.expander("Review spreadsheet columns", expanded=True):
            st.caption(
                "Seven-section and compatible legacy columns are recognized automatically."
            )
            preview_upload = table_uploads[0]
            try:
                preview_upload.seek(0)
                preview_df = _read_table_upload(preview_upload)
                preview_upload.seek(0)
                preview = preview_dataframe(preview_df)
                st.dataframe(pd.DataFrame(preview.sample_rows), width="stretch", hide_index=True)
                table_mapping = {}
                options = [IGNORE_FIELD] + NORMALIZED_FIELDS
                for header in preview.headers:
                    default = preview.suggested_mapping.get(header, IGNORE_FIELD)
                    index = options.index(default) if default in options else 0
                    selected = st.selectbox(
                        header,
                        options,
                        index=index,
                        key=f"map_{preview_upload.name}_{header}",
                        format_func=lambda value: IGNORE_LABEL if value == IGNORE_FIELD else value,
                    )
                    table_mapping[header] = selected
                mapping_errors = validate_mapping(table_mapping)
                for error in mapping_errors:
                    st.error(error)
                if not mapping_errors and mapping_uses_seven_sections(table_mapping):
                    _preview_frame, preview_report = normalize_tabular_import(
                        preview_df, table_mapping, source_name=preview_upload.name
                    )
                    if preview_report is not None:
                        preview_summary = preview_report.summary()
                        st.caption(
                            "Dry-run preview: "
                            f"{preview_summary['accepted_rows']} accepted · "
                            f"{preview_summary['skipped_rows']} skipped · "
                            f"{preview_summary.get('review_required_rows', 0)} review required · "
                            f"{preview_summary.get('header_footer_rows', 0)} header/footer · "
                            f"{preview_summary.get('malformed_rows', 0)} malformed safe-fail"
                        )
                populated_ignored = populated_ignored_columns(preview_df, table_mapping)
                if populated_ignored:
                    st.warning(
                        "These columns contain data but are mapped to Ignore: "
                        + ", ".join(populated_ignored)
                        + ". Map them to a section or explicitly confirm they should be discarded."
                    )
                    ignored_columns_confirmed = st.checkbox(
                        "I confirm the populated Ignore-mapped columns above should not be imported",
                        value=False,
                        key=f"ignored_confirm_{preview_upload.name}",
                    )
                else:
                    ignored_columns_confirmed = True
            except Exception as exc:
                st.warning(safe_error(exc, action=f"Preview for {preview_upload.name}"))
        if len(table_uploads) > 1 and table_mapping:
            expected_headers = set(table_mapping)
            for other_upload in table_uploads[1:]:
                try:
                    other_upload.seek(0)
                    other_headers = set(_read_table_upload(other_upload).columns.astype(str))
                    other_upload.seek(0)
                    if other_headers != expected_headers:
                        schema_errors.append(
                            f"{other_upload.name}: columns differ from {preview_upload.name}. "
                            "Import files with different schemas separately."
                        )
                except Exception as exc:
                    schema_errors.append(safe_error(exc, action=f"Schema validation for {other_upload.name}"))
            for error in schema_errors:
                st.error(error)
    use_ai = False
    if document_uploads:
        use_ai = st.checkbox(
            "Use Gemini for this document batch", value=False, disabled=read_only,
            key=f"document_ai_{backend.tenant_id}_{_import_fingerprint(document_uploads)}",
            help="Off uses local parsing. On sends extracted document text to the configured Gemini provider. Only enable this for documents you have permission to share.",
        )
        if use_ai:
            st.warning("Gemini will receive document text. If extraction fails, local parsing will be used.")
        else:
            st.caption("Local parsing selected. Documents will be parsed without AI.")
    if document_uploads and st.button(
        "Analyze and add candidates", type="primary",
        disabled=read_only or bool(upload_errors),
    ):
        provider = None
        if use_ai:
            try:
                provider = backend.runtime_gemini_provider()
            except Exception:
                st.error("Could not open the Gemini connection. Reconnect in Usage or choose local parsing.")
                return
            if provider is None:
                st.error("Connect Gemini in Usage or turn off Gemini to parse locally.")
                return
        fingerprint = _import_fingerprint(document_uploads, {"mode": "gemini" if use_ai else "local"}, skip_review=False)
        if auth.get_workspace_state(str(getattr(backend, "actor_user_id", "") or ""), backend.tenant_id, "last_completed_import_fingerprint") == fingerprint:
            st.warning("These exact files were already processed in this session. Change the selection before retrying.")
            return
        decision = _consume_request_budget(backend, "import", fingerprint)
        if not decision.allowed:
            st.warning(f"Import limit reached. Try again in about {decision.retry_after_seconds} seconds.")
            return
        if decision.duplicate:
            st.warning("These exact files were already accepted for processing. Wait for the existing result or change the selection.")
            return
        progress = st.progress(0, text="Starting document analysis")
        summary = process_document_uploads(document_uploads, backend, progress=progress, provider=provider, use_ai=use_ai)
        progress.progress(1.0, text="Import complete")
        if summary["failures"]:
            st.warning("Document analysis finished with errors. Check the failed files below.")
        else:
            st.success("Document analysis complete.")
        if summary["ai_fallbacks"]:
            st.warning(f"Gemini failed on {summary['ai_fallbacks']} document(s). Local parsing was used instead. Check the results.")
        col_a, col_b, col_c = st.columns(3)
        col_a.metric("Documents analyzed", int(summary["documents_analyzed"]))
        col_b.metric("Candidates added", int(summary["candidates_added"]))
        col_c.metric("Documents merged into a candidate", int(summary["candidates_merged"]))
        col_d, col_e, col_f = st.columns(3)
        col_d.metric("Items requiring review", int(summary["items_requiring_review"]))
        col_e.metric("Failures", len(summary["failures"]))
        col_f.metric("Unsafe ZIP members blocked", int(summary["unsafe_members_blocked"]))
        for failure in summary["failures"][:10]:
            st.error(failure)
        if int(summary["items_requiring_review"]):
            st.caption("Open Review to resolve records that need attention.")
        if not summary["failures"]:
            auth.set_workspace_state(str(getattr(backend, "actor_user_id", "") or ""), backend.tenant_id, "last_completed_import_fingerprint", fingerprint)

    process_tabular = False
    skip_review = False
    if table_uploads:
        confirmed = st.checkbox("I reviewed the selected tabular files and import settings", value=False, disabled=read_only or not table_uploads)
        # Clearing review flags at import time is a Company Owner action.
        skip_review = can_manage and st.checkbox(
            "Skip review for tabular rows", value=False, disabled=read_only or not can_manage
        )
        process_tabular = st.button(
            "Process tabular imports",
            disabled=read_only or bool(upload_errors or schema_errors) or not confirmed or not ignored_columns_confirmed,
        )
    if process_tabular:
        if mapping_errors:
            st.error("Fix duplicate field mappings before importing.")
            return
        fingerprint = _import_fingerprint(table_uploads, table_mapping, skip_review=skip_review)
        if auth.get_workspace_state(str(getattr(backend, "actor_user_id", "") or ""), backend.tenant_id, "last_completed_import_fingerprint") == fingerprint:
            st.warning("These exact files were already processed in this session. Change the selection before retrying.")
            return
        decision = _consume_request_budget(backend, "import", fingerprint)
        if not decision.allowed:
            st.warning(f"Import limit reached. Try again in about {decision.retry_after_seconds} seconds.")
            return
        if decision.duplicate:
            st.warning("These exact files were already accepted for processing. Wait for the existing result or change the selection.")
            return
        successes = 0
        failures = []
        reconciliations: list[dict] = []
        for uploaded in table_uploads:
            suffix = Path(uploaded.name).suffix.lower()
            temp_path = extractor.save_uploaded_file_to_temp(uploaded)
            try:
                if suffix in {".csv", ".xlsx", ".json"}:
                    uploaded.seek(0)
                    df = _read_table_upload(uploaded)
                    if table_mapping and mapping_uses_seven_sections(table_mapping):
                        frame, report = normalize_tabular_import(
                            df, table_mapping, source_name=uploaded.name
                        )
                        summary = backend.upsert_roster_with_report(frame, report, uploaded.name)
                        summary["file"] = uploaded.name
                        reconciliations.append(summary)
                        successes += summary["imported_rows"]
                    else:
                        normalized = normalize_tabular_candidates(df, table_mapping)
                        successes += backend.upsert_roster(normalized.to_dict("records"), uploaded.name)
            except cloud_db.PartialImportError as exc:
                # Candidate rows may have committed before a provenance write
                # failed. Preserve only the already-sanitized aggregate report.
                summary = dict(exc.reconciliation)
                summary["file"] = str(uploaded.name)
                reconciliations.append(summary)
                failures.append(f"{uploaded.name}: {safe_error(exc, action='Import')}")
            except Exception as exc:
                # One failed file must not remove already-processed files from this batch.
                failures.append(f"{uploaded.name}: {safe_error(exc, action='Import')}")
            finally:
                try:
                    os.remove(temp_path)
                except OSError:
                    pass
        if successes:
            st.success(f"Imported {successes} candidate row(s).")
            if not failures:
                auth.set_workspace_state(str(getattr(backend, "actor_user_id", "") or ""), backend.tenant_id, "last_completed_import_fingerprint", fingerprint)
        for summary in reconciliations:
            st.markdown(f"**Import reconciliation - {summary['file']}**")
            st.dataframe(
                [
                    {"Metric": "Input rows", "Count": summary["input_rows"]},
                    {"Metric": "Source rows", "Count": summary.get("source_rows", summary["input_rows"])},
                    {"Metric": "Accepted rows", "Count": summary["accepted_rows"]},
                    {"Metric": "Imported rows", "Count": summary["imported_rows"]},
                    {"Metric": "Blank-name rows", "Count": summary["blank_name_rows"]},
                    {"Metric": "Blocked-name rows", "Count": summary["blocked_name_rows"]},
                    {"Metric": "Duplicate-collision rows", "Count": summary["duplicate_collision_rows"]},
                    {"Metric": "Failed rows", "Count": summary["failed_rows"]},
                    {"Metric": "Header/footer rows", "Count": summary.get("header_footer_rows", 0)},
                    {"Metric": "Malformed safe-fails", "Count": summary.get("malformed_rows", 0)},
                    {"Metric": "Review-required rows", "Count": summary.get("review_required_rows", 0)},
                    {"Metric": "Skipped rows (total)", "Count": summary["skipped_rows"]},
                ],
                width="stretch",
                hide_index=True,
            )
            if summary.get("partial"):
                st.error("This batch may be partial. Do not retry blindly; review the existing records before retrying.")
                st.dataframe([
                    {"Metric": "Attempted candidate rows", "Count": str(summary["attempted_candidate_rows"])},
                    {"Metric": "Candidate records confirmed present", "Count": str(summary["candidate_records_confirmed"])},
                    {"Metric": "Candidate records not confirmed", "Count": str(summary["candidate_records_not_confirmed"])},
                    {"Metric": "Provenance-complete rows", "Count": str(summary["provenance_complete_rows"])},
                    {"Metric": "Provenance-incomplete rows", "Count": str(summary["provenance_incomplete_rows"])},
                    {"Metric": "Failed operation", "Count": str(summary["failed_operation_category"])},
                    {"Metric": "Diagnostic ID", "Count": str(summary["diagnostic_id"])},
                ], width="stretch", hide_index=True)
            if not summary["reconciled"]:
                st.error(
                    "Imported row count does not match the accepted row count for this file. "
                    "Do not treat this import as complete until the discrepancy is understood."
                )
            if summary["duplicate_collision_rows"]:
                st.warning(
                    f"{summary['duplicate_collision_rows']} repeated row(s) were merged by strong identity "
                    "or withheld because the identity evidence was ambiguous. Review the reconciliation before retrying."
                )
        for failure in failures[:10]:
            st.error(failure)
        if len(failures) > 10:
            st.warning(f"{len(failures) - 10} additional failures were omitted from this view. Split the import into smaller batches before retrying.")
        if successes and failures:
            st.warning("Partial import: remove successful files from the selection, correct the failed files, then retry only those failures to avoid duplicate import history.")
        if not failures:
            st.rerun()


def _export_state_keys(key: str) -> tuple[str, str, str, str]:
    """Return the workspace-scoped state keys for one prepared export.

    A Streamlit button is true for only the rerun that received the browser
    event.  Preparation therefore has a durable request marker separate from
    the generated payload, so the download control can be rendered on later
    ordinary reruns as well.
    """
    return (
        f"prepare_export_{key}_requested",
        f"prepared_export_{key}_hash",
        f"prepared_export_{key}_payload",
        f"prepared_export_{key}_error",
    )


def _queue_export_request(backend: cloud_db.Backend, key: str) -> None:
    """Persist a request before the preparation rerun begins."""
    actor = str(getattr(backend, "actor_user_id", "") or "")
    requested_key, hash_key, payload_key, error_key = _export_state_keys(key)
    auth.set_workspace_state(actor, backend.tenant_id, requested_key, True)
    # A new request must not expose an older payload as if it were freshly
    # prepared, and a previous transient error must not shadow this retry.
    auth.pop_workspace_state(actor, backend.tenant_id, hash_key)
    auth.pop_workspace_state(actor, backend.tenant_id, payload_key)
    auth.pop_workspace_state(actor, backend.tenant_id, error_key)


def _prepare_requested_export(backend: cloud_db.Backend, key: str, build) -> str:
    """Prepare a queued export once and return a safe renderable error string."""
    actor = str(getattr(backend, "actor_user_id", "") or "")
    requested_key, hash_key, payload_key, error_key = _export_state_keys(key)
    if not auth.get_workspace_state(actor, backend.tenant_id, requested_key, False):
        return str(auth.get_workspace_state(actor, backend.tenant_id, error_key, "") or "")

    try:
        candidates = backend.list_candidates()
        export_hash = request_fingerprint(
            backend.tenant_id,
            f"workspace_export_{key}",
            [(candidate.get("id"), candidate.get("updated_at")) for candidate in candidates],
        )
        decision = _consume_request_budget(backend, "export", export_hash)
        if not decision.allowed:
            raise RuntimeError(f"Export limit reached. Try again in about {decision.retry_after_seconds} seconds.")
        payload = build(candidates)
    except Exception as exc:
        message = safe_error(exc, action="Export preparation")
        auth.set_workspace_state(actor, backend.tenant_id, error_key, message)
        auth.set_workspace_state(actor, backend.tenant_id, requested_key, False)
        return message

    auth.set_workspace_state(actor, backend.tenant_id, hash_key, export_hash)
    auth.set_workspace_state(actor, backend.tenant_id, payload_key, payload)
    auth.pop_workspace_state(actor, backend.tenant_id, error_key)
    auth.set_workspace_state(actor, backend.tenant_id, requested_key, False)
    return ""


def _render_export(backend: cloud_db.Backend) -> None:
    st.caption("Export the active workspace. Spreadsheet cells are protected against formula execution.")
    st.caption("Choose a format to generate only that format. Full-workspace data is never limited to the visible People Database page.")

    def export_action(*, key: str, prepare_label: str, download_label: str, filename: str, mime: str, build) -> None:
        actor = str(getattr(backend, "actor_user_id", "") or "")
        _requested_key, state_hash, state_payload, _error_key = _export_state_keys(key)
        if st.button(prepare_label, key=f"prepare_{key}"):
            _queue_export_request(backend, key)
            # The next ordinary render owns preparation.  It does not depend
            # on the one-time st.button value still being true.
            st.rerun()
        error = _prepare_requested_export(backend, key, build)
        if error:
            st.error(error)
        payload = auth.get_workspace_state(actor, backend.tenant_id, state_payload, None)
        if payload is not None:
            st.download_button(download_label, payload, filename, mime=mime, on_click=backend.record_export, args=(key,))

    st.caption("Primary export: Name, Source, Information, Title, Experience, Education, and Skills.")
    primary_csv, primary_xlsx = st.columns(2)
    with primary_csv:
        export_action(key="seven_section_csv", prepare_label="Prepare Seven-section CSV", download_label="Download Seven-section CSV", filename="sme_seven_section_export.csv", mime="text/csv", build=lambda candidates: backend.seven_section_export_frame(candidates=candidates).to_csv(index=False))
    with primary_xlsx:
        export_action(key="seven_section_xlsx", prepare_label="Generate Seven-section XLSX", download_label="Download Seven-section XLSX", filename="sme_seven_section_export.xlsx", mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", build=lambda candidates: _frame_to_xlsx_bytes(backend.seven_section_export_frame(candidates=candidates), sheet_name="Candidates"))
    with st.expander("Advanced export formats"):
        export_action(key="compatible_roster_csv", prepare_label="Prepare compatible roster CSV", download_label="Download compatible roster CSV", filename="sme_compatible_roster.csv", mime="text/csv", build=lambda candidates: backend.compatible_roster_export_frame(candidates=candidates).to_csv(index=False))
        export_action(key="csv", prepare_label="Prepare Full-schema candidate CSV", download_label="Download Full-schema candidate CSV", filename="sme_candidates.csv", mime="text/csv", build=lambda candidates: backend.export_full_schema_csv(candidates=candidates))
        export_action(key="excel", prepare_label="Generate Full-schema candidate XLSX", download_label="Download Full-schema candidate XLSX", filename="sme_candidates.xlsx", mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", build=lambda candidates: backend.export_full_schema_xlsx(candidates=candidates))
        export_action(key="json", prepare_label="Prepare Full-schema candidate JSON", download_label="Download Full-schema candidate JSON", filename="sme_candidates.json", mime="application/json", build=lambda candidates: backend.export_full_schema_json(candidates=candidates))
        export_action(key="markdown", prepare_label="Prepare Evidence markdown", download_label="Download Evidence markdown", filename="sme_knowledge_base.md", mime="text/markdown", build=lambda candidates: backend.export_evidence_markdown(candidates=candidates))


def render(
    backend: cloud_db.Backend,
    *,
    read_only: bool = False,
    can_enrich: bool = False,
    can_manage: bool = False,
) -> None:
    st.title("Import / Export")
    st.caption(f"Active workspace: {backend.tenant.name}. Imports and exports apply only here.")
    import_tab, enrich_tab, export_tab = st.tabs(
        ["Import candidates", "Enrich existing profiles", "Export"]
    )
    with import_tab:
        _render_candidate_import(backend, read_only=read_only, can_manage=can_manage)
    with enrich_tab:
        if can_enrich:
            _render_profile_enrichment(backend)
        else:
            st.info("Profile enrichment is available to authorized workspace roles.")
    with export_tab:
        _render_export(backend)

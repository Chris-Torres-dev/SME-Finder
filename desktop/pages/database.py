from __future__ import annotations

import json

import pandas as pd
import streamlit as st

import auth
import cloud_db
import roster_service
from components import candidate_sections
from components.feedback import safe_error
from security.exports import formula_safe_frame
from services.duplicates import find_duplicates
from services.request_control import request_fingerprint


def _editable_section_text(candidate: dict, section: str) -> str:
    """Same content as ``candidate_sections.section_text`` but blank (not
    ``"Not provided"``) when empty, so it round-trips cleanly through a form."""
    return "\n".join(candidate_sections.section_lines(candidate, section))


def _seven_section_payload_from_text(
    *, source_text: str, information_text: str, location: str, title_text: str, experience_text: str,
    education_text: str, skills_text: str,
) -> dict:
    """Parse the seven free-text section inputs into the structured candidate
    payload fields, using the exact same conservative deterministic parsers
    the tabular importer uses -- one shared contract for both import and
    manual entry/editing."""
    source_documents, evidence_records = roster_service.parse_source_cell(source_text)
    info = roster_service.parse_information_cell(information_text)
    current_title, current_company = roster_service.parse_title_cell(title_text)
    work_experience = roster_service.parse_experience_cell(experience_text)
    education, certifications, licenses = roster_service.parse_education_cell(education_text)
    skills, languages = roster_service.parse_skills_cell(skills_text)
    return {
        "source_documents_json": json.dumps(source_documents, ensure_ascii=False),
        "evidence_records_json": json.dumps(evidence_records, ensure_ascii=False),
        "email": info.email,
        "phone": info.phone,
        "linkedin_url": info.linkedin_url,
        "github_url": info.github_url,
        "portfolio_url": info.portfolio_url,
        "location": roster_service.clean_value(location),
        "professional_links_json": json.dumps(info.professional_links, ensure_ascii=False),
        "current_title": current_title,
        "current_company": current_company,
        "work_experience_json": json.dumps(work_experience, ensure_ascii=False),
        "education_json": json.dumps(education, ensure_ascii=False),
        "certifications_json": json.dumps(certifications, ensure_ascii=False),
        "licenses_json": json.dumps(licenses, ensure_ascii=False),
        "skills_json": json.dumps(skills, ensure_ascii=False),
        "languages_json": json.dumps(languages, ensure_ascii=False),
    }


SORTS = {
    "Name A-Z": ("canonical_name", True),
    "Name Z-A": ("canonical_name", False),
    "Newest": ("created_at", False),
    "Oldest": ("created_at", True),
    "Longest information": ("info_length", False),
    "Shortest information": ("info_length", True),
}


# Keep browse controls explicit and stable across Streamlit reruns.  In
# particular, a new search must not inherit an offset from the previous,
# much-larger result set: that produces an apparent empty result page even
# when the filtered query has matches.
_PEOPLE_DATABASE_QUERY_KEY = "people_database_query"
_PEOPLE_DATABASE_QUERY_DRAFT_KEY = "people_database_query_draft"
_PEOPLE_DATABASE_PAGE_KEY = "people_database_page"
_PEOPLE_DATABASE_CANDIDATE_KEY = "people_database_candidate_detail"
_PEOPLE_DATABASE_SELECTED_CANDIDATE_ID_KEY = "people_database_selected_candidate_id"
_PEOPLE_DATABASE_SELECTED_CANDIDATE_TENANT_KEY = "people_database_selected_candidate_tenant"

# Candidate Details may edit only these explicitly rendered fields.  Keeping
# this list beside the form prevents a hydrated complete candidate object from
# ever becoming an implicit persistence payload again.
_CANDIDATE_DETAIL_EDITABLE_FIELDS = frozenset({
    "canonical_name", "preferred_name", "professional_summary",
    "personal_biography", "resume_info", "linkedin_info", "notes",
    "source_documents_json", "evidence_records_json", "email", "phone",
    "linkedin_url", "github_url", "portfolio_url", "location",
    "professional_links_json", "current_title", "current_company",
    "work_experience_json", "education_json", "certifications_json",
    "licenses_json", "skills_json", "languages_json",
})


def _candidate_detail_changed_patch(before: dict, submitted: dict) -> dict:
    """Return only explicitly edited Candidate Details fields.

    ``before`` must be the fresh persisted, non-hydrated record.  This guards
    against profile-fact hydration or another presentation-time transform
    being written merely because the user saved a different field.
    """
    if set(submitted) - _CANDIDATE_DETAIL_EDITABLE_FIELDS:
        raise ValueError("Candidate Details submitted a field outside its edit allowlist.")
    return {
        field: value for field, value in submitted.items()
        if before.get(field) != value
    }


def _clear_people_database_candidate_selection(*, clear_widget: bool = True) -> None:
    """Clear the widget label and its authoritative stable-ID selection."""
    # Streamlit forbids mutating a widget key after its widget is rendered in
    # the same run.  Callers below the selectbox therefore clear only the
    # stable selection; the empty widget value is already authoritative.
    if clear_widget:
        st.session_state[_PEOPLE_DATABASE_CANDIDATE_KEY] = ""
    st.session_state[_PEOPLE_DATABASE_SELECTED_CANDIDATE_ID_KEY] = ""
    st.session_state[_PEOPLE_DATABASE_SELECTED_CANDIDATE_TENANT_KEY] = ""


def _reset_people_database_search_state() -> None:
    """Start a changed search at its first result.

    Candidate Details is deliberately not cleared here.  A selected candidate
    is authoritative by stable ID and is cleared only after the new committed
    context proves that it is no longer valid.
    """
    st.session_state[_PEOPLE_DATABASE_PAGE_KEY] = 1


def _candidate_matches_people_database_context(
    backend,
    candidate: dict,
    *,
    query: str,
    selected_sources: set[str],
    expected_review: str | None,
) -> bool:
    """Return whether a fresh candidate still belongs to the committed view.

    The selection must survive ordinary reruns and pagination changes, but it
    must not survive a real query/filter/workspace invalidation.  Reuse the
    backend's established search semantics against this one fresh record so a
    table row index or a page-local display label is never authoritative.
    """
    if query:
        try:
            matches = backend.search_candidates(query, candidates=[candidate])
        except TypeError:
            matches = backend.search_candidates(query)
        if not any(str(row.get("id")) == str(candidate.get("id")) for row in matches):
            return False
    if selected_sources and str(candidate.get("source_type", "")) not in selected_sources:
        return False
    if expected_review is not None and str(candidate.get("review_state") or "pending").lower() != expected_review:
        return False
    return True


def _fresh_selected_candidate_for_people_database_context(
    backend,
    *,
    query: str,
    selected_sources: set[str],
    expected_review: str | None,
) -> dict | None:
    """Fresh-reread the selected stable ID, clearing only genuine stale state."""
    tenant_id = str(getattr(backend, "tenant_id", ""))
    selected_tenant = str(st.session_state.get(_PEOPLE_DATABASE_SELECTED_CANDIDATE_TENANT_KEY, ""))
    selected_id = str(st.session_state.get(_PEOPLE_DATABASE_SELECTED_CANDIDATE_ID_KEY, ""))
    if not selected_id:
        return None
    if selected_tenant != tenant_id:
        _clear_people_database_candidate_selection()
        return None
    candidate = backend.get_candidate(selected_id)
    if not candidate or not _candidate_matches_people_database_context(
        backend,
        candidate,
        query=query,
        selected_sources=selected_sources,
        expected_review=expected_review,
    ):
        _clear_people_database_candidate_selection()
        return None
    return candidate


def _commit_people_database_search() -> None:
    """Apply the draft query without relying on an implicit blur or Enter event."""
    draft_query = str(st.session_state.get(_PEOPLE_DATABASE_QUERY_DRAFT_KEY, ""))
    if st.session_state.get(_PEOPLE_DATABASE_QUERY_KEY, "") == draft_query:
        return
    # A narrowed committed query creates a new candidate context.  Retaining
    # an already-open detail here can render an unrelated stable ID while the
    # table shows the new single-result search.  Clear the stable selection
    # before the next render; clearing a query itself remains non-destructive
    # and may retain a valid selection in the broadened context.
    if draft_query:
        _clear_people_database_candidate_selection()
    st.session_state[_PEOPLE_DATABASE_QUERY_KEY] = draft_query
    _reset_people_database_search_state()


def _clear_people_database_search() -> None:
    """Clear both query states and return to the first unfiltered page."""
    if not (
        st.session_state.get(_PEOPLE_DATABASE_QUERY_KEY, "")
        or st.session_state.get(_PEOPLE_DATABASE_QUERY_DRAFT_KEY, "")
    ):
        return
    st.session_state[_PEOPLE_DATABASE_QUERY_KEY] = ""
    st.session_state[_PEOPLE_DATABASE_QUERY_DRAFT_KEY] = ""
    _reset_people_database_search_state()


def _committed_people_database_matches(backend, query: str, candidates: list[dict]) -> list[dict]:
    """Return only rows that satisfy the committed Standard Search query.

    ``Backend.search_candidates`` remains the source of the product search
    semantics.  This final verification pass is deliberately local and uses
    the same searchable-field contract.  It prevents a stale or hydrated
    backend response from rendering an unfiltered table after the UI has
    already committed a new query.
    """
    try:
        backend_matches = backend.search_candidates(query, candidates=candidates)
    except TypeError:
        backend_matches = backend.search_candidates(query)

    if not (query or "").strip():
        return list(backend_matches)

    matched_ids = {str(row.get("id")) for row in backend_matches}
    matched_candidates = [candidate for candidate in candidates if str(candidate.get("id")) in matched_ids]
    return candidate_sections.filter_candidate_search(query, matched_candidates)


def humanize_source_type(value: str) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    known = {
        "linkedin": "LinkedIn Profile",
        "linkedin_profile": "LinkedIn Profile",
        "narrative_profile": "Narrative Profile",
        "resume": "Resume",
        "combined": "Combined",
        "manual": "Manual",
    }
    normalized = text.lower().replace("-", "_").replace(" ", "_")
    return known.get(normalized, " ".join(part.capitalize() for part in normalized.split("_") if part))


def _frame(candidates: list[dict]) -> pd.DataFrame:
    return compact_candidate_frame(candidates, include_id=True)


def compact_candidate_frame(candidates: list[dict], flagged: list[dict] | None = None, *, include_id: bool = False) -> pd.DataFrame:
    flags_by_id = {str(row.get("id")): str(row.get("flags") or "") for row in flagged or [] if row.get("id") is not None}
    rows = []
    for candidate in candidates:
        flags = flags_by_id.get(str(candidate.get("id")), "")
        review_state = str(candidate.get("review_state") or "").strip().lower()
        review_status = review_state.replace("_", " ").title() if review_state else (
            "Review pending" if flags or candidate.get("review_flag") or candidate.get("review_reason") else "Cleared"
        )
        row = {
            "Name": candidate.get("canonical_name", ""),
            "Preferred name": candidate.get("preferred_name", ""),
            "Email": candidate.get("email", ""),
            "Phone": candidate.get("phone", ""),
            "Current title": candidate.get("current_title", ""),
            "Current employer": candidate.get("current_company", ""),
            "Location": candidate.get("location", ""),
            "Top skills": ", ".join(_json_list(candidate.get("skills_json"))[:5]),
            "Education": "; ".join(_json_list(candidate.get("education_json"))[:3]),
            "Certifications": "; ".join(_json_list(candidate.get("certifications_json"))[:3]),
            "Languages": ", ".join(_json_list(candidate.get("languages_json"))[:5]),
            "Source": humanize_source_type(candidate.get("source_type", "")),
            "Review status": review_status,
            "Last updated": candidate.get("updated_at", ""),
        }
        if include_id:
            row = {"id": candidate.get("id"), **row}
        rows.append(row)
    return pd.DataFrame(
        rows,
        columns=(["id"] if include_id else [])
        + [
            "Name",
            "Preferred name",
            "Email",
            "Phone",
            "Current title",
            "Current employer",
            "Location",
            "Top skills",
            "Education",
            "Certifications",
            "Languages",
            "Source",
            "Review status",
            "Last updated",
        ],
    )


def render(
    backend: cloud_db.Backend,
    *,
    read_only: bool = False,
    can_manage: bool = False,
    approved_sources_only: bool = False,
) -> None:
    """Render the People Database.

    Three capabilities, deliberately kept separate:

    ``read_only``
        No writes at all (audited support, developer preview).
    ``can_manage``
        Company Owner surface: approve/reject facts, merge, and delete.
    ``approved_sources_only``
        Narrow source-backed provenance facts to the reviewed ones.

    A Company Member is neither read-only nor manageable: they see every
    included person in the workspace and may create and edit them, but the
    review, merge, and delete controls are not rendered.
    """
    can_contribute = not read_only
    st.title("People Database")
    st.caption("Search company people, profile information, and source-backed evidence.")
    if read_only:
        st.caption("This workspace view is read-only. Management controls are hidden.")
    elif not can_manage:
        st.caption("You can add and edit people in this workspace. Review, merge, and delete are owner-only.")
    if can_contribute:
        with st.expander("Create person"):
            st.caption("Name is required. Every other section is optional -- nothing is inferred or invented for a blank section.")
            with st.form("manual_candidate"):
                name = st.text_input("Name")
                source_type = st.selectbox("Source type", ["Manual", "PDF", "DOCX", "LinkedIn PDF", "CSV", "XLSX", "JSON", "External Database", "Legacy/Master Roster"])
                source_text = st.text_area("Source", placeholder="One file, link, or reference per line")
                information_text = st.text_area("Information", placeholder="Email, phone, LinkedIn/portfolio/GitHub URL -- one per line")
                location = st.text_input("Location")
                title_text = st.text_input("Title", placeholder="Current title, optionally \"Title at Company\"")
                experience_text = st.text_area("Experience", placeholder="One entry per line: jobs, internships, projects, hackathons...")
                education_text = st.text_area("Education", placeholder="One entry per line. Prefix with Certification: or License: to separate those out.")
                skills_text = st.text_area("Skills", placeholder="Comma- or line-separated")
                submitted = st.form_submit_button("Create person", type="primary")
            if submitted:
                try:
                    payload = {
                        "canonical_name": name,
                        "normalized_name": roster_service.normalize_name(name),
                        "source_type": source_type,
                        "include_status": "active",
                        "resume_info": roster_service.NO_INFO,
                        "linkedin_info": roster_service.NO_INFO,
                        "notes": "",
                        **_seven_section_payload_from_text(
                            source_text=source_text,
                            information_text=information_text,
                            location=location,
                            title_text=title_text,
                            experience_text=experience_text,
                            education_text=education_text,
                            skills_text=skills_text,
                        ),
                    }
                    backend.create_candidate(payload)
                    st.success("Person created.")
                    st.rerun()
                except Exception as exc:
                    st.error(safe_error(exc, action="Person creation"))


    # Keep typed text separate from the committed query.  The explicit form is
    # intentional: it makes Streamlit submit the current browser-side input
    # value and the Apply action as one event.  In contrast, a standalone
    # button can observe the prior server-side draft when a browser fills the
    # field and clicks immediately, leaving the table unfiltered even though
    # the visible input appears updated.
    if _PEOPLE_DATABASE_QUERY_DRAFT_KEY not in st.session_state:
        st.session_state[_PEOPLE_DATABASE_QUERY_DRAFT_KEY] = st.session_state.get(
            _PEOPLE_DATABASE_QUERY_KEY, ""
        )
    with st.form("people_database_search_form", border=False):
        search_col, apply_search_col = st.columns([4, 3])
        search_col.text_input(
            "Search",
            placeholder="Name, skill, source, note",
            key=_PEOPLE_DATABASE_QUERY_DRAFT_KEY,
        )
        # ``form_submit_button`` is owned by the form rather than its column;
        # keeping it there also preserves compatibility with Streamlit's
        # lightweight test doubles.
        # A submit callback runs before the page body is evaluated on the
        # submit rerun.  That ordering makes ``people_database_query`` the
        # authoritative query for the *same* backend fetch below.  Handling
        # ``submitted_search`` after the form can race with stale widget
        # state in browser-driven Streamlit sessions: the draft looks updated
        # while the prior committed query is still used for the table.
        st.form_submit_button("Apply search", on_click=_commit_people_database_search)
    st.button(
        "Clear search",
        on_click=_clear_people_database_search,
        disabled=not (
            st.session_state.get(_PEOPLE_DATABASE_QUERY_KEY, "")
            or st.session_state.get(_PEOPLE_DATABASE_QUERY_DRAFT_KEY, "")
        ),
    )
    query = str(st.session_state.get(_PEOPLE_DATABASE_QUERY_KEY, ""))
    if query:
        st.caption(f"Committed search: {query}")
    source_values = sorted(
        set(cloud_db.PROFILE_SOURCE_TYPES)
        | {"combined", "manual", "narrative_profile", "resume", "linkedin", "spreadsheet", "csv", "xlsx", "json", "pdf", "docx", "external_database", "legacy_master_roster"}
    )
    source_options = {humanize_source_type(value): value for value in source_values}
    col1, col2, col3 = st.columns(3)
    source_filter = col1.multiselect("Source type", sorted(source_options))
    review_filter = col2.selectbox("Verification", ["All", "Approved", "Pending", "Needs attention", "Rejected"])
    sort_label = col3.selectbox("Sort", list(SORTS))
    page_size = st.selectbox("Rows per page", [10, 25, 50, 100], index=1)

    # Standard Search retains its existing complete-record matching semantics
    # for now. Ordinary browsing never needs to load that full dataset.
    if query or SORTS[sort_label][0] == "info_length" or not hasattr(backend, "list_candidate_page"):
        candidates = backend.list_candidates()
        total_candidates = len(candidates)
        candidates = _committed_people_database_matches(backend, query, candidates)
        if source_filter:
            selected_sources = {source_options[label] for label in source_filter}
            candidates = [c for c in candidates if c.get("source_type", "") in selected_sources]
        if review_filter != "All":
            expected_review = review_filter.lower().replace(" ", "_")
            candidates = [c for c in candidates if str(c.get("review_state") or "pending").lower() == expected_review]
        for candidate in candidates:
            candidate["info_length"] = len(str(candidate.get("resume_info", ""))) + len(str(candidate.get("linkedin_info", "")))
        sort_key, ascending = SORTS[sort_label]
        candidates = sorted(candidates, key=lambda c: str(c.get(sort_key, "")).lower() if sort_key != "info_length" else c.get("info_length", 0), reverse=not ascending)
        total_pages = max(1, (len(candidates) + page_size - 1) // page_size)
        page = st.number_input(
            "Page", min_value=1, max_value=total_pages, value=1, step=1,
            key=_PEOPLE_DATABASE_PAGE_KEY,
        )
        page_start = (int(page) - 1) * page_size
        visible_candidates = candidates[page_start : page_start + page_size]
        filtered_count = len(candidates)
    else:
        sort_key, ascending = SORTS[sort_label]
        expected_review = review_filter.lower().replace(" ", "_") if review_filter != "All" else None
        selected_sources = [source_options[label] for label in source_filter]
        # Get the filtered count first so the page widget always has an exact,
        # bounded range; this returns only one lightweight page of candidates.
        visible_candidates, filtered_count = backend.list_candidate_page(
            page=1,
            page_size=page_size,
            sort_key=sort_key,
            ascending=ascending,
            source_types=selected_sources,
            review_state=expected_review,
        )
        total_pages = max(1, (filtered_count + page_size - 1) // page_size)
        page = st.number_input(
            "Page", min_value=1, max_value=total_pages, value=1, step=1,
            key=_PEOPLE_DATABASE_PAGE_KEY,
        )
        if int(page) != 1:
            visible_candidates, filtered_count = backend.list_candidate_page(
                page=int(page), page_size=page_size, sort_key=sort_key, ascending=ascending,
                source_types=selected_sources, review_state=expected_review,
            )
        page_start = (int(page) - 1) * page_size
        total_candidates = filtered_count
    frame = _frame(visible_candidates)
    selected_sources = {source_options[label] for label in source_filter}
    expected_review = review_filter.lower().replace(" ", "_") if review_filter != "All" else None
    # A candidate selection is a stable tenant-scoped ID, never a dataframe
    # row or a page-local label.  This fresh reread keeps Candidate Details
    # attached through normal Streamlit reruns and pagination while clearing
    # the selection when its committed context genuinely invalidates it.
    persisted_selected = _fresh_selected_candidate_for_people_database_context(
        backend,
        query=query,
        selected_sources=selected_sources,
        expected_review=expected_review,
    )
    if frame.empty:
        if total_candidates:
            st.caption("No candidates match these filters. Clear search and filters to see all records.")
        else:
            st.caption("No people are in this workspace yet. Create one above or use Import / Export.")
        return
    st.caption(f"Showing {page_start + 1}-{page_start + len(visible_candidates)} of {filtered_count} filtered candidates | {total_candidates} total.")
    st.dataframe(frame.drop(columns=["id"]), width="stretch", hide_index=True, selection_mode="multi-row", on_select="rerun")
    visible_export_hash = request_fingerprint(
        backend.tenant_id,
        "visible_people_export",
        [(candidate.get("id"), candidate.get("updated_at")) for candidate in visible_candidates],
    )
    if st.button("Prepare visible CSV"):
        decision = backend.consume_request_budget("export", visible_export_hash)
        if not decision.allowed:
            st.warning(f"Export limit reached. Try again in about {decision.retry_after_seconds} seconds.")
        else:
            auth.set_workspace_state(str(getattr(backend, "actor_user_id", "") or ""), backend.tenant_id, "prepared_people_export_hash", visible_export_hash)
            auth.set_workspace_state(str(getattr(backend, "actor_user_id", "") or ""), backend.tenant_id, "prepared_people_export_csv", formula_safe_frame(frame.drop(columns=["id"])).to_csv(index=False))
    if auth.get_workspace_state(str(getattr(backend, "actor_user_id", "") or ""), backend.tenant_id, "prepared_people_export_hash") == visible_export_hash:
        st.download_button(
            "Download visible CSV",
            auth.get_workspace_state(str(getattr(backend, "actor_user_id", "") or ""), backend.tenant_id, "prepared_people_export_csv", ""),
            "sme_visible_candidates.csv",
            mime="text/csv",
            on_click=backend.record_export,
            args=("visible_csv",),
        )

    labels = {f"{row['Name']} | {row['id']}": row["id"] for row in frame.to_dict("records")}
    if persisted_selected:
        persisted_label = f"{persisted_selected.get('canonical_name', '')} | {persisted_selected['id']}"
        # Preserve a valid selection even when its table page is no longer
        # visible.  This avoids Streamlit clearing the widget because a
        # rerun rebuilt only the current page's options.
        labels.setdefault(persisted_label, persisted_selected["id"])
        if st.session_state.get(_PEOPLE_DATABASE_CANDIDATE_KEY) != persisted_label:
            st.session_state[_PEOPLE_DATABASE_CANDIDATE_KEY] = persisted_label
    selected_label = st.selectbox(
        "Candidate detail",
        [""] + list(labels),
        key=_PEOPLE_DATABASE_CANDIDATE_KEY,
    )
    if not selected_label:
        _clear_people_database_candidate_selection(clear_widget=False)
        return
    selected_id = labels.get(selected_label)
    if not selected_id:
        _clear_people_database_candidate_selection(clear_widget=False)
        return
    # This is the one authoritative selection write: a stable ID paired with
    # its active tenant.  Rerenders always load the candidate from this ID.
    st.session_state[_PEOPLE_DATABASE_SELECTED_CANDIDATE_ID_KEY] = str(selected_id)
    st.session_state[_PEOPLE_DATABASE_SELECTED_CANDIDATE_TENANT_KEY] = str(getattr(backend, "tenant_id", ""))
    selected = persisted_selected if persisted_selected and str(persisted_selected.get("id")) == str(selected_id) else backend.get_candidate(selected_id)
    if not selected:
        _clear_people_database_candidate_selection(clear_widget=False)
        st.warning("Candidate was not found in this workspace.")
        return
    st.caption(
        f"Verification: {str(selected.get('review_state') or 'pending').replace('_', ' ').title()} | "
        f"Imported: {selected.get('created_at') or 'Unknown'} | Last updated: {selected.get('updated_at') or 'Unknown'}"
    )
    try:
        enrichment_status = backend.latest_candidate_enrichment(selected["id"])
    except Exception:
        enrichment_status = None
    if enrichment_status:
        st.caption(
            f"Enrichment: {str(enrichment_status.get('status') or 'unknown').replace('_', ' ').title()} | "
            f"Last enriched: {enrichment_status.get('enriched_at') or 'Unknown'} | "
            f"Version: {enrichment_status.get('enrichment_version') or 'Unknown'}"
        )
    saved = False
    if read_only:
        for section in candidate_sections.SECTION_ORDER:
            st.markdown(f"**{section}**")
            st.write(candidate_sections.section_text(selected, section))
        with st.expander("Additional information"):
            additional = {
                "Professional summary": selected.get("professional_summary", ""),
                "Personal biography": selected.get("personal_biography", ""),
                "Resume information": selected.get("resume_info", ""),
                "LinkedIn information": selected.get("linkedin_info", ""),
                "Notes": selected.get("notes", ""),
            }
            for label, value in additional.items():
                clean = value if value and value != roster_service.NO_INFO else ""
                st.markdown(f"**{label}**")
                st.write(clean or "Not provided")
    else:
        # Forms must use the raw persisted candidate as their edit baseline.
        # The normal detail view can be hydrated for display, but using that
        # object as a save baseline would turn derived profile facts into
        # unintended candidate-field writes.
        try:
            editable_candidate = backend.get_candidate(selected["id"], hydrate=False)
        except TypeError:
            # Lightweight local test doubles from earlier releases do not
            # expose the optional hydration flag; they still provide a raw
            # record and retain the same allowlisted patch behavior below.
            editable_candidate = backend.get_candidate(selected["id"])
        if not editable_candidate or str(editable_candidate.get("id")) != str(selected.get("id")):
            st.error("Candidate edit baseline could not be read. No changes were saved.")
            return
        with st.form("candidate_detail"):
            name = st.text_input("Name", value=editable_candidate.get("canonical_name", ""))
            preferred_name = st.text_input("Preferred name", value=editable_candidate.get("preferred_name", ""))
            source_text = st.text_area("Source", value=_editable_section_text(editable_candidate, "Source"))
            information_text = st.text_area("Information", value=_editable_section_text(editable_candidate, "Information"))
            location = st.text_input("Location", value=editable_candidate.get("location", ""))
            title_text = st.text_area("Title", value=_editable_section_text(editable_candidate, "Title"))
            experience_text = st.text_area("Experience", value=_editable_section_text(editable_candidate, "Experience"))
            education_text = st.text_area("Education", value=_editable_section_text(editable_candidate, "Education"))
            skills_text = st.text_area("Skills", value=_editable_section_text(editable_candidate, "Skills"))
            with st.expander("Additional information"):
                professional_summary = st.text_area("Professional summary", value=editable_candidate.get("professional_summary", ""))
                personal_biography = st.text_area("Personal biography", value=editable_candidate.get("personal_biography", ""))
                resume_info = st.text_area("Resume information", value=editable_candidate.get("resume_info", ""))
                linkedin_info = st.text_area("LinkedIn information", value=editable_candidate.get("linkedin_info", ""))
                notes = st.text_area("Notes", value=editable_candidate.get("notes", ""))
            saved = st.form_submit_button("Save changes")
    if saved:
        submitted = {
            "canonical_name": name,
            "preferred_name": preferred_name,
            "professional_summary": professional_summary,
            "personal_biography": personal_biography,
            "resume_info": resume_info,
            "linkedin_info": linkedin_info,
            "notes": notes,
            **_seven_section_payload_from_text(
                source_text=source_text,
                information_text=information_text,
                location=location,
                title_text=title_text,
                experience_text=experience_text,
                education_text=education_text,
                skills_text=skills_text,
            ),
        }
        try:
            patch = _candidate_detail_changed_patch(editable_candidate, submitted)
            if not patch:
                st.info("No Candidate Details changes to save.")
            elif backend.patch_candidate_fields(
                selected["id"],
                patch,
                allowed_fields=set(patch),
                record_manual_provenance=True,
            ) != 1:
                raise RuntimeError("Candidate update did not affect the selected record.")
            else:
                st.success("Candidate updated.")
                st.rerun()
        except Exception as exc:
            st.error(safe_error(exc, action="Candidate update"))

    st.subheader("Sources and provenance")
    try:
        sources = backend.list_profile_sources(selected["id"], approved_only=approved_sources_only)
    except Exception as exc:
        st.error(safe_error(exc, action="Profile sources"))
        sources = []
    if not sources:
        st.caption("No approved source-backed facts are available." if approved_sources_only else "No provenance sources have been added.")
    for source in sources:
        source_label = humanize_source_type(source.get("source_type", "")) or "Other source"
        filename = str(source.get("original_filename") or "")
        with st.expander(f"{source_label}{f' | {filename}' if filename else ''}"):
            verification = str(source.get("verification_status") or "pending").replace("_", " ").title()
            confidence = source.get("confidence")
            source_status = str(source.get("status") or "active").replace("_", " ").title()
            source_date = str(source.get("extracted_at") or source.get("uploaded_at") or "Unknown")
            st.caption(
                f"Verification: {verification} | Status: {source_status} | Extracted: {source_date}"
                + (f" | Confidence: {float(confidence):.0%}" if confidence is not None else "")
            )
            source_url = str(source.get("original_url") or "")
            if source_url.startswith(("https://", "http://")):
                st.link_button("Open source", source_url)
            facts = list(source.get("facts") or [])
            for fact in facts:
                labels = []
                if fact.get("preferred"):
                    labels.append("Preferred")
                if fact.get("ai_inferred"):
                    labels.append("AI inferred")
                fact_confidence = fact.get("confidence")
                if fact_confidence is not None:
                    labels.append(f"{float(fact_confidence):.0%} confidence")
                labels.append(str(fact.get("review_status") or "pending").replace("_", " ").title())
                field_name = str(fact.get("field_name") or "")
                db_field = cloud_db.APPROVED_SCALAR_FACT_FIELDS.get(field_name) or cloud_db.APPROVED_LIST_FACT_FIELDS.get(field_name, "")
                section = candidate_sections.section_for_field(db_field)
                if section:
                    labels.insert(0, section)
                st.markdown(f"**{field_name}:** {fact.get('extracted_value', '')}")
                st.caption(" | ".join(labels))
                if fact.get("evidence_excerpt"):
                    st.write(str(fact.get("evidence_excerpt")))
                if can_manage:
                    fact_cols = st.columns(3)
                    if fact_cols[0].button("Approve", key=f"approve_fact_{fact['id']}"):
                        backend.review_profile_fact(fact["id"], "approved")
                        st.rerun()
                    if fact_cols[1].button("Prefer", key=f"prefer_fact_{fact['id']}"):
                        backend.review_profile_fact(fact["id"], "approved", preferred=True)
                        st.rerun()
                    if fact_cols[2].button("Reject", key=f"reject_fact_{fact['id']}"):
                        backend.review_profile_fact(fact["id"], "rejected")
                        st.rerun()
            if can_manage:
                confirm_source_delete = st.checkbox("Confirm source deletion", key=f"confirm_source_delete_{source['id']}")
                if st.button("Delete source", key=f"delete_source_{source['id']}", disabled=not confirm_source_delete):
                    backend.delete_profile_source(source["id"])
                    st.rerun()

    source_documents = _json_records(selected.get("source_documents_json"))
    evidence_records = _json_records(selected.get("evidence_records_json"))
    confidence = _json_object(selected.get("confidence_by_section_json"))
    if source_documents or evidence_records or confidence:
        with st.expander("Stored enrichment provenance"):
            if source_documents:
                st.markdown("**Source documents**")
                for index, document in enumerate(source_documents, start=1):
                    source_url = str(document.get("url") or document.get("source_url") or "")
                    source_label = str(document.get("filename") or document.get("source_type") or f"Source {index}")
                    st.write(source_label)
                    if source_url.startswith(("https://", "http://")):
                        st.link_button(f"Open {source_label}", source_url, key=f"candidate_source_document_{selected['id']}_{index}")
            if evidence_records:
                st.markdown("**Evidence / provenance**")
                st.dataframe(evidence_records, width="stretch", hide_index=True)
            if confidence:
                st.markdown("**Confidence by section**")
                st.json(confidence)
    has_raw_source = any(
        roster_service.clean_value(selected.get(field)) not in {"", roster_service.NO_INFO}
        for field in ("resume_info", "linkedin_info", "notes")
    )
    if not sources and not source_documents and not has_raw_source:
        st.info("No source information is available for structured enrichment.")

    if can_contribute:
        with st.expander("Add source-backed fact"):
            with st.form("add_profile_fact"):
                source_type = st.selectbox("Source type", sorted(cloud_db.PROFILE_SOURCE_TYPES))
                source_filename = st.text_input("Source filename")
                fact_field = st.text_input("Profile field", placeholder="certification")
                fact_value = st.text_input("Observed value")
                fact_evidence = st.text_area("Evidence excerpt")
                confidence = st.slider("Confidence", min_value=0.0, max_value=1.0, value=1.0, step=0.05)
                add_fact = st.form_submit_button("Add for review", type="primary")
            if add_fact:
                try:
                    backend.add_profile_fact(
                        selected["id"],
                        source_type=source_type,
                        field_name=fact_field,
                        value=fact_value,
                        evidence_excerpt=fact_evidence,
                        confidence=confidence,
                        original_filename=source_filename,
                    )
                    st.success("Source-backed fact added for review.")
                    st.rerun()
                except Exception as exc:
                    st.error(safe_error(exc, action="Profile fact creation"))

    if not can_manage:
        return

    st.subheader("Merge")
    # Ordinary browsing intentionally loads only one page.  The owner-only
    # merge controls still need the complete tenant-scoped comparison set.
    # Load it lazily here instead of referencing the full-search-only local.
    merge_candidates = backend.list_candidates()
    duplicate_matches = find_duplicates(selected, [candidate for candidate in merge_candidates if candidate.get("id") != selected.get("id")])
    suggested = [f"{match.existing_candidate.get('canonical_name', '')} | {match.existing_candidate.get('id')}" for match in duplicate_matches]
    all_merge_labels = [
        f"{candidate.get('canonical_name', '')} | {candidate.get('id')}"
        for candidate in merge_candidates
        if candidate.get("id") != selected.get("id")
    ]
    merge_options = [""] + suggested + [label for label in all_merge_labels if label not in suggested]
    merge_label = st.selectbox("Merge another candidate into this one", merge_options)
    if merge_label:
        merge_id = merge_label.rsplit("|", 1)[-1].strip()
        merge_confirmed = st.checkbox("I understand the other record will be deleted after its evidence is merged")
        if st.button("Merge into selected candidate", type="primary", disabled=not can_manage or not merge_confirmed):
            try:
                backend.merge_candidates(selected["id"], merge_id)
                st.success("Candidates merged.")
                st.rerun()
            except Exception as exc:
                st.error(safe_error(exc, action="Candidate merge"))

    st.subheader("Delete")
    st.caption("Deleting a candidate also deletes its tenant-scoped evidence.")
    confirmation = st.text_input(f"Type DELETE {selected.get('canonical_name', '')} to confirm")
    if st.button("Delete candidate", disabled=not can_manage or confirmation != f"DELETE {selected.get('canonical_name', '')}"):
        try:
            backend.delete_candidate(selected["id"])
            st.success("Candidate deleted.")
            st.rerun()
        except Exception as exc:
            st.error(safe_error(exc, action="Candidate deletion"))


def _json_list(value) -> list[str]:
    import json

    if isinstance(value, list):
        return [str(item) for item in value]
    try:
        data = json.loads(value or "[]")
    except Exception:
        return []
    if isinstance(data, list):
        return [str(item) for item in data if str(item)]
    return []


def _json_records(value) -> list[dict]:
    import json

    if isinstance(value, list):
        return [item for item in value if isinstance(item, dict)]
    try:
        data = json.loads(value or "[]")
    except Exception:
        return []
    return [item for item in data if isinstance(item, dict)] if isinstance(data, list) else []


def _json_object(value) -> dict:
    import json

    if isinstance(value, dict):
        return value
    try:
        data = json.loads(value or "{}")
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}

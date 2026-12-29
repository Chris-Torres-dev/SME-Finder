from __future__ import annotations

import pandas as pd
import streamlit as st

import cloud_db
from pages.database import compact_candidate_frame


def data_quality_frame(candidates: list[dict], flagged: list[dict] | None = None) -> pd.DataFrame:
    """Return exactly one readable quality status for each candidate."""
    if flagged is None:
        flagged = candidates
        candidates = flagged
    flags_by_id = {
        str(row.get("id")): str(row.get("flags") or "")
        for row in flagged
        if row.get("id") is not None
    }
    flags_by_name = {str(row.get("canonical_name") or ""): str(row.get("flags") or "") for row in flagged}
    rows = []
    for index, candidate in enumerate(candidates):
        candidate_id = candidate.get("id")
        flags = (
            flags_by_id.get(str(candidate_id), "") if candidate_id is not None else ""
        ) or flags_by_name.get(str(candidate.get("canonical_name") or ""), "")
        categories = [item.strip() for item in flags.split(";") if item.strip()]
        rows.append(
            {
                "canonical_name": candidate.get("canonical_name") or "Unnamed candidate",
                "flags": flags,
                "Candidate": candidate.get("canonical_name") or "Unnamed candidate",
                "Status": "Needs attention" if categories else "No issues detected",
                "Issue categories": ", ".join(categories) if categories else "—",
                "Raw flags": flags,
            }
        )
    return pd.DataFrame(rows, columns=["canonical_name", "flags", "Candidate", "Status", "Issue categories", "Raw flags"])


def filter_data_quality(frame: pd.DataFrame, status: str = "All", query: str = "") -> pd.DataFrame:
    result = frame
    if status != "All":
        result = result[result["Status"] == status]
    needle = query.strip().lower()
    if needle:
        result = result[
            result[["Candidate", "Issue categories"]]
            .fillna("")
            .apply(lambda column: column.str.lower().str.contains(needle, regex=False))
            .any(axis=1)
        ]
    return result.reset_index(drop=True)


def render(backend: cloud_db.Backend) -> None:
    st.title("Dashboard")
    st.caption("Workspace activity and data quality for this company.")
    candidates = backend.list_candidates()
    flagged = backend.flagged_rows()
    quality = data_quality_frame(candidates, flagged)
    attention_count = int((quality["Status"] == "Needs attention").sum())
    clean_count = int((quality["Status"] == "No issues detected").sum())
    col1, col2, col3 = st.columns(3)
    col1.metric("Candidates", len(candidates))
    col2.metric("Needs attention", attention_count)
    col3.metric("No detected issues", clean_count)

    st.subheader("Candidates")
    if not candidates:
        st.caption("No candidates are available yet. Import or create a candidate to begin.")
        return
    search = st.text_input("Search candidates", placeholder="Name, title, location, skill, source, review status")
    table = compact_candidate_frame(candidates, flagged)
    if search:
        needle = search.lower()
        table = table[table.astype(str).apply(lambda col: col.str.lower().str.contains(needle, regex=False)).any(axis=1)]
    st.caption(f"Showing {len(table):,} of {len(candidates):,} candidates.")
    st.dataframe(table, width="stretch", hide_index=True)

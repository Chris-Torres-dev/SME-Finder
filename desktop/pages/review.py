from __future__ import annotations

import pandas as pd
import streamlit as st

import cloud_db
from security.exports import formula_safe_frame


def _job(row: dict) -> str:
    return " at ".join(part for part in (row.get("current_title"), row.get("current_company")) if part) or "No job listed"


def _render_same_person_questions(backend: cloud_db.Backend, *, read_only: bool) -> None:
    questions = backend.same_person_questions()
    if not questions:
        return
    st.subheader(f"Same person? ({len(questions)})")
    for row, others in questions:
        key = row["id"]
        with st.container(border=True):
            other = others[0]
            if len(others) > 1:
                other = st.selectbox("Compare with", others, format_func=_job, key=f"same_other_{key}", disabled=read_only)
            st.markdown("**Are these the same person?**")
            for column, record, label in zip(st.columns(2), (other, row), ("Already saved", "Just imported")):
                column.caption(label)
                column.text("\n".join(filter(None, (
                    record.get("canonical_name"), _job(record), record.get("email"), record.get("linkedin_url"),
                ))))
            answer = st.radio(
                "Same person?", ["Yes", "No"], index=None, horizontal=True,
                key=f"same_answer_{key}", label_visibility="collapsed", disabled=read_only,
            )
            if answer == "No":
                if st.button("Save as two people", key=f"same_no_{key}", type="primary", disabled=read_only):
                    backend.keep_separate([row["id"], other["id"]])
                    st.rerun()
            elif answer == "Yes":
                current = st.radio(
                    "Which job is current?", [row, other], format_func=_job, key=f"same_job_{key}_{other['id']}",
                    help="The other job is kept in Notes.", disabled=read_only,
                )
                left, right = st.columns(2)
                if left.button("Combine into one", key=f"same_combine_{key}", type="primary", disabled=read_only):
                    old = other if current["id"] == row["id"] else row
                    backend.merge_candidates(current["id"], old["id"])
                    st.rerun()
                if right.button("Keep separate", key=f"same_separate_{key}", disabled=read_only):
                    backend.keep_separate([row["id"], other["id"]])
                    st.rerun()


def render(backend: cloud_db.Backend, *, read_only: bool = False) -> None:
    st.title("Review")
    st.caption("Resolve candidate records with explicit review flags or review reasons.")
    if read_only:
        st.caption("Audited support mode is read-only. Review-flag changes are disabled.")
    _render_same_person_questions(backend, read_only=read_only)
    rows = [
        row for row in backend.flagged_rows()
        if row.get("review_flag") or row.get("review_reason")
    ]
    if not rows:
        st.caption("No explicit review flags are open. Other evidence gaps remain visible in Data Quality.")
        return
    frame = pd.DataFrame(rows)
    cols = [col for col in ["select", "id", "canonical_name", "flags", "review_flag", "review_reason"] if col in frame.columns]
    st.caption("Clear a flag only after its stated reason is resolved; missing evidence remains visible in Data Quality.")
    locked_columns = [column for column in cols if column != "select"]
    edited = st.data_editor(
        frame[cols], width="stretch", hide_index=True, key="review_editor",
        disabled=True if read_only else locked_columns,
    )
    selected_ids = []
    if "select" in edited:
        selected = edited.loc[edited["select"] == True]
        selected = selected[(selected.get("review_flag", "") != "") | (selected.get("review_reason", "") != "")]
        selected_ids = selected["id"].tolist()
    col1, col2, col3 = st.columns(3)
    if col1.button("Clear selected review flags", disabled=read_only or not selected_ids, type="primary"):
        count = backend.mark_reviewed(selected_ids)
        st.success(f"Cleared explicit review flags for {count} candidate(s).")
        st.rerun()
    col2.download_button("Download review queue", formula_safe_frame(frame).to_csv(index=False), "sme_review_queue.csv", mime="text/csv")
    st.subheader("Reject / delete")
    st.caption("Rejecting selected candidates deletes only records in the active workspace. This does not touch data outside the active workspace.")
    delete_ack = st.checkbox("I understand selected candidate records and their tenant-scoped evidence will be deleted.", disabled=read_only or not selected_ids)
    delete_confirm = st.text_input("Type DELETE REVIEW to confirm rejection", disabled=read_only or not selected_ids)
    if col3.button(
        "Delete / reject selected candidates",
        disabled=read_only or not selected_ids or not delete_ack or delete_confirm != "DELETE REVIEW",
    ):
        for candidate_id in selected_ids:
            backend.delete_candidate(candidate_id)
        st.success(f"Deleted/rejected {len(selected_ids)} selected candidate(s).")
        st.rerun()

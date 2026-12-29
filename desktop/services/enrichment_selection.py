from __future__ import annotations

from collections.abc import Iterable, MutableMapping
from typing import Any


SELECTED_IDS_KEY = "profile_enrichment_selected_candidate_ids"
SELECTED_IDS_WIDGET_KEY = "profile_enrichment_selected_candidate_ids_widget"
CONFIRMATION_KEY = "profile_enrichment_confirmation"
SECOND_CONFIRMATION_KEY = "profile_enrichment_second_confirmation"
DRY_RUN_KEY = "profile_enrichment_dry_run"
CLEAR_AFTER_SUCCESS_KEY = "profile_enrichment_clear_after_success"


def scoped_key(user_id: str, company_id: str, key: str) -> str:
    return f"workspace:{user_id}:{company_id}:{key}"


def normalize_candidate_ids(values: Iterable[Any] | None) -> list[str]:
    """Return unique, non-empty candidate IDs while preserving selection order."""
    normalized: list[str] = []
    seen: set[str] = set()
    for value in values or ():
        candidate_id = str(value or "").strip()
        if candidate_id and candidate_id not in seen:
            seen.add(candidate_id)
            normalized.append(candidate_id)
    return normalized


def valid_candidate_ids(
    values: Iterable[Any] | None,
    eligible_ids: Iterable[Any],
) -> list[str]:
    allowed = set(normalize_candidate_ids(eligible_ids))
    return [candidate_id for candidate_id in normalize_candidate_ids(values) if candidate_id in allowed]


def initialize_selection_state(
    state: MutableMapping[str, Any],
    *,
    user_id: str,
    company_id: str,
    eligible_ids: Iterable[Any],
) -> tuple[str, list[str]]:
    """Seed the ID-backed widget from tenant-scoped persisted state before rendering."""
    storage_key = scoped_key(user_id, company_id, SELECTED_IDS_KEY)
    widget_key = scoped_key(user_id, company_id, SELECTED_IDS_WIDGET_KEY)
    selected_ids = valid_candidate_ids(state.get(storage_key, ()), eligible_ids)
    state[storage_key] = selected_ids
    # The persisted ID list is authoritative. If Streamlit discarded widget
    # state while rebuilding options, restore it before the widget is created.
    state[widget_key] = list(selected_ids)
    return widget_key, selected_ids


def persist_widget_selection(
    state: MutableMapping[str, Any],
    *,
    user_id: str,
    company_id: str,
    eligible_ids: Iterable[Any],
) -> list[str]:
    storage_key = scoped_key(user_id, company_id, SELECTED_IDS_KEY)
    widget_key = scoped_key(user_id, company_id, SELECTED_IDS_WIDGET_KEY)
    selected_ids = valid_candidate_ids(state.get(widget_key, ()), eligible_ids)
    state[storage_key] = selected_ids
    return selected_ids


def selected_candidate_ids(
    state: MutableMapping[str, Any],
    *,
    user_id: str,
    company_id: str,
    eligible_ids: Iterable[Any],
) -> list[str]:
    storage_key = scoped_key(user_id, company_id, SELECTED_IDS_KEY)
    return valid_candidate_ids(state.get(storage_key, ()), eligible_ids)


def dry_run_matches_selection(dry_run: Any, selected_ids: Iterable[Any]) -> bool:
    if not isinstance(dry_run, dict):
        return False
    return normalize_candidate_ids(dry_run.get("candidate_ids")) == normalize_candidate_ids(selected_ids)


def request_clear_after_success(
    state: MutableMapping[str, Any],
    *,
    user_id: str,
    company_id: str,
) -> None:
    state[scoped_key(user_id, company_id, CLEAR_AFTER_SUCCESS_KEY)] = True


def consume_clear_after_success(
    state: MutableMapping[str, Any],
    *,
    user_id: str,
    company_id: str,
) -> bool:
    return bool(state.pop(scoped_key(user_id, company_id, CLEAR_AFTER_SUCCESS_KEY), False))


def clear_enrichment_state(
    state: MutableMapping[str, Any],
    *,
    user_id: str,
    company_id: str,
) -> None:
    for key in (
        SELECTED_IDS_KEY,
        SELECTED_IDS_WIDGET_KEY,
        CONFIRMATION_KEY,
        SECOND_CONFIRMATION_KEY,
        DRY_RUN_KEY,
        CLEAR_AFTER_SUCCESS_KEY,
    ):
        state.pop(scoped_key(user_id, company_id, key), None)
        state.pop(key, None)

import pytest

from cloud_db import Backend, TenantContext
from pages.database import _committed_people_database_matches


@pytest.mark.parametrize(
    ("query", "expected_ids"),
    [
        (" docker, PYTHON ", [1, 2]),
        ("Python, , Docker,", [1, 2]),
        ("  python  ", [1, 2, 3]),
        ("python docker", [2]),
        ("", [1, 2, 3, 4]),
    ],
)
def test_people_database_search(query, expected_ids):
    backend = Backend("sqlite", TenantContext("test", "test", "Test"), can_manage=True)
    candidates = [
        {"id": 1, "skills_json": '["Python"]', "review_reason": "Docker"},
        {"id": 2, "current_title": "Python Docker Engineer"},
        {"id": 3, "current_title": "Python Engineer"},
        {"id": 4, "current_title": "Docker Engineer"},
    ]

    assert [row["id"] for row in backend.search_candidates(query, candidates=candidates)] == expected_ids
    assert [
        row["id"] for row in _committed_people_database_matches(backend, query, candidates)
    ] == expected_ids

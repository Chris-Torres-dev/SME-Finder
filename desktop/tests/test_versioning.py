from __future__ import annotations

from pathlib import Path

import pytest

import versioning


def test_root_version_is_expected_release_candidate() -> None:
    assert versioning.product_version() == "0.1.0-rc6"
    assert versioning.parse_version(versioning.product_version()) == versioning.product_version()


@pytest.mark.parametrize("value", ["", " ", "v0.1.0", "0.1", "01.2.3", "0.1.0-"])
def test_invalid_or_blank_version_fails_clearly(tmp_path: Path, value: str) -> None:
    candidate = tmp_path / "VERSION"
    candidate.write_text(value, encoding="utf-8")
    with pytest.raises(versioning.VersionError):
        versioning.read_version(candidate)


def test_semantic_release_formats_are_recognized() -> None:
    assert versioning.parse_version("0.1.0-rc2") == "0.1.0-rc2"
    assert versioning.parse_version("0.1.0") == "0.1.0"
    assert versioning.parse_version("0.1.1") == "0.1.1"
    assert versioning.parse_version("0.2.0") == "0.2.0"


def test_windows_numeric_version_mapping_is_deterministic() -> None:
    assert versioning.windows_numeric_version("0.1.0-rc1") == (0, 1, 0, 1)
    assert versioning.windows_numeric_version("0.1.0-rc2") == (0, 1, 0, 2)
    assert versioning.windows_numeric_version("0.1.0") == (0, 1, 0, 0)


@pytest.mark.parametrize("value", ["0.1.0-beta1", "0.1.0-rc0", "65536.0.0"])
def test_unsupported_windows_version_metadata_fails(value: str) -> None:
    with pytest.raises(versioning.VersionError):
        versioning.windows_numeric_version(value)

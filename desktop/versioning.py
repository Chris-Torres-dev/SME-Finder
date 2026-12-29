from __future__ import annotations

import re
from pathlib import Path


VERSION_PATTERN = re.compile(
    r"^(?P<major>0|[1-9]\d*)\.(?P<minor>0|[1-9]\d*)\.(?P<patch>0|[1-9]\d*)"
    r"(?:-(?P<prerelease>(?:0|[1-9]\d*|[A-Za-z-][0-9A-Za-z-]*)(?:\.(?:0|[1-9]\d*|[A-Za-z-][0-9A-Za-z-]*))*))?"
    r"(?:\+(?P<build>[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?$"
)


class VersionError(RuntimeError):
    pass


def version_file() -> Path:
    return Path(__file__).resolve().with_name("VERSION")


def parse_version(value: str) -> str:
    normalized = str(value or "").strip()
    if not normalized:
        raise VersionError("VERSION is blank.")
    if not VERSION_PATTERN.fullmatch(normalized):
        raise VersionError("VERSION must use semantic version format without a leading v.")
    return normalized


def read_version(path: str | Path | None = None) -> str:
    target = Path(path) if path is not None else version_file()
    try:
        value = target.read_text(encoding="utf-8")
    except OSError as exc:
        raise VersionError("VERSION could not be read.") from exc
    return parse_version(value)


def product_version() -> str:
    return read_version()


def windows_numeric_version(value: str | None = None) -> tuple[int, int, int, int]:
    """Map stable and rc semantic versions to deterministic Windows version fields.

    Stable releases use a zero revision. Release candidates use their positive
    RC number as the revision, so 0.1.0-rc2 maps to 0.1.0.2.
    """
    semantic = parse_version(value) if value is not None else product_version()
    match = VERSION_PATTERN.fullmatch(semantic)
    assert match is not None
    numeric = tuple(int(match.group(name)) for name in ("major", "minor", "patch"))
    prerelease = match.group("prerelease")
    if prerelease is None:
        revision = 0
    else:
        rc_match = re.fullmatch(r"rc(?P<number>[1-9]\d*)", prerelease, flags=re.IGNORECASE)
        if rc_match is None:
            raise VersionError("Windows release metadata supports stable versions and rcN prereleases.")
        revision = int(rc_match.group("number"))
    values = (*numeric, revision)
    if any(part > 65535 for part in values):
        raise VersionError("Windows version components must be between 0 and 65535.")
    return values

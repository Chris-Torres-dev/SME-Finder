from __future__ import annotations

import argparse
import getpass
import json
import re
from dataclasses import asdict, dataclass
from pathlib import Path


RAW_SOURCE_SUFFIXES = {".py", ".pyw", ".sql", ".map"}
PRIVATE_DATA_SUFFIXES = {
    ".csv", ".xls", ".xlsx", ".sqlite", ".sqlite3", ".db", ".parquet", ".log",
    ".sqlite-wal", ".sqlite-shm", ".sqlite3-wal", ".sqlite3-shm",
}
FORBIDDEN_NAMES = {".env", "secrets.toml", ".git", "credentials.json"}
SECRET_PATTERNS = {
    "private_key": re.compile(
        rb"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----\s+[A-Za-z0-9+/=\r\n]{100,}"
        rb"-----END (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"
    ),
    "jwt": re.compile(rb"\beyJ[A-Za-z0-9_-]{20,}\.eyJ[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{20,}\b"),
    "provider_key": re.compile(
        rb"(?:\bsk-[A-Za-z0-9_-]{24,}\b|\bAIza[A-Za-z0-9_-]{30,}\b|\bgh[pousr]_[A-Za-z0-9]{20,}\b|\bxox[baprs]-[A-Za-z0-9-]{20,}\b|\bAKIA[A-Z0-9]{16}\b|\bsb_secret_[A-Za-z0-9_-]{16,}\b)"
    ),
    "credential_url": re.compile(rb"https?://[^\s/:<>\"']{2,}:[^\s/@<>\"']{4,}@[^\s<>\"']+"),
}


def _local_build_user_path() -> re.Pattern[bytes]:
    username = re.escape(getpass.getuser().encode("utf-8"))
    return re.compile(rb"(?i)[A-Z]:\\Users\\" + username + rb"(?:\\|\x00|\s)")


def _audited_dependency_match(relative_path: str, category: str) -> bool:
    normalized = relative_path.replace("\\", "/")
    if category != "credential_url":
        return False
    return normalized.endswith("google_genai-2.9.0.dist-info/METADATA") or bool(
        re.search(r"/pyarrow/_s3fs\.[^/]*\.pyd$", "/" + normalized)
    )


@dataclass
class ScanResult:
    file_count: int = 0
    raw_source_files: int = 0
    private_data_files: int = 0
    forbidden_names: int = 0
    physical_pyc_files: int = 0
    private_denylist_findings: int = 0
    secret_findings: int = 0
    local_user_path_files: int = 0

    @property
    def passed(self) -> bool:
        return self.file_count > 0 and not any(
            (
                self.raw_source_files,
                self.private_data_files,
                self.forbidden_names,
                self.private_denylist_findings,
                self.secret_findings,
            )
        )


def _files(target: Path) -> list[Path]:
    if target.is_file():
        return [target]
    if not target.is_dir():
        raise FileNotFoundError("Scan target is unavailable.")
    return [path for path in target.rglob("*") if path.is_file()]


def _read_denylist(path: Path | None) -> list[bytes]:
    if path is None:
        return []
    return [line.strip().casefold().encode("utf-8") for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def scan(target: Path, denylist_path: Path | None = None) -> ScanResult:
    result = ScanResult()
    denylist = _read_denylist(denylist_path)
    for path in _files(target):
        relative_path = path.name if target.is_file() else path.relative_to(target).as_posix()
        result.file_count += 1
        lowered_name = path.name.casefold()
        lowered_parts = {part.casefold() for part in path.parts}
        if path.suffix.casefold() in RAW_SOURCE_SUFFIXES:
            result.raw_source_files += 1
        if path.suffix.casefold() in PRIVATE_DATA_SUFFIXES:
            result.private_data_files += 1
        if lowered_name in FORBIDDEN_NAMES or lowered_parts.intersection(FORBIDDEN_NAMES):
            result.forbidden_names += 1
        if path.suffix.casefold() == ".pyc":
            result.physical_pyc_files += 1

        data = path.read_bytes()
        lowered = data.lower()
        if denylist and any(term in lowered for term in denylist):
            result.private_denylist_findings += 1
        result.secret_findings += sum(
            1
            for category, pattern in SECRET_PATTERNS.items()
            if pattern.search(data) and not _audited_dependency_match(relative_path, category)
        )
        if _local_build_user_path().search(data):
            result.local_user_path_files += 1
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description="Scan a frozen application or installer without printing matched values.")
    parser.add_argument("target", type=Path)
    parser.add_argument("--denylist", type=Path)
    parser.add_argument("--json-output", type=Path)
    args = parser.parse_args()
    result = scan(args.target.resolve(), args.denylist.resolve() if args.denylist else None)
    payload = {**asdict(result), "passed": result.passed}
    if args.json_output:
        args.json_output.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(json.dumps(payload, sort_keys=True))
    return 0 if result.passed else 1


if __name__ == "__main__":
    raise SystemExit(main())

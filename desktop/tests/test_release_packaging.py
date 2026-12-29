from __future__ import annotations

import hashlib
import importlib.util
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys

import pytest


ROOT = Path(__file__).resolve().parents[1]
METADATA_SCRIPT = ROOT / "packaging" / "windows" / "release_metadata.py"
SPEC = importlib.util.spec_from_file_location("sme_finder_release_metadata", METADATA_SCRIPT)
assert SPEC and SPEC.loader
release_metadata = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(release_metadata)


def _git(repository: Path, *arguments: str) -> str:
    result = subprocess.run(
        ["git", *arguments], cwd=repository, text=True, capture_output=True, check=True
    )
    return result.stdout.strip()


def _committed_release_repository(tmp_path: Path) -> Path:
    repository = tmp_path / "repository"
    (repository / "packaging" / "windows").mkdir(parents=True)
    shutil.copyfile(ROOT / "versioning.py", repository / "versioning.py")
    (repository / "VERSION").write_text("0.1.0-rc2\n", encoding="utf-8")
    (repository / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    (repository / "packaging" / "windows" / "runtime-manifest.json").write_text(
        json.dumps({"runtime_required": {"entry_modules": ["app", "versioning"], "module_trees": []}}),
        encoding="utf-8",
    )
    _git(repository, "init")
    _git(repository, "config", "user.email", "release-test@example.invalid")
    _git(repository, "config", "user.name", "Release Test")
    _git(repository, "add", ".")
    _git(repository, "commit", "-m", "release fixture")
    return repository


def test_first_unstaged_path_keeps_its_first_character(tmp_path: Path) -> None:
    repository = _committed_release_repository(tmp_path)
    (repository / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
    assert release_metadata.dirty_release_paths(repository) == ["app.py"]


def test_clean_committed_source_records_machine_git_sha(tmp_path: Path) -> None:
    repository = _committed_release_repository(tmp_path)
    provenance = release_metadata.source_provenance(repository)
    assert provenance == {
        "version": "0.1.0-rc2",
        "build_sha": _git(repository, "rev-parse", "HEAD"),
        "source_clean": True,
    }


def test_dirty_tracked_release_source_fails_safely(tmp_path: Path) -> None:
    repository = _committed_release_repository(tmp_path)
    (repository / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
    with pytest.raises(release_metadata.ReleaseMetadataError, match="dirty"):
        release_metadata.source_provenance(repository)


def test_release_scan_blocks_empty_outputs_and_private_runtime_files(tmp_path: Path) -> None:
    scanner = ROOT / "packaging" / "windows" / "artifact_scan.py"

    def run_scan() -> tuple[int, dict]:
        result = subprocess.run(
            [sys.executable, str(scanner), str(tmp_path)], capture_output=True, text=True,
        )
        return result.returncode, json.loads(result.stdout)

    assert run_scan()[0] == 1
    (tmp_path / "app.exe").write_bytes(b"synthetic executable")
    assert run_scan()[0] == 0
    for filename in ("data.sqlite3", "data.sqlite3-wal", "data.sqlite3-shm", "server.log"):
        (tmp_path / filename).write_bytes(b"synthetic")
    code, report = run_scan()
    assert code == 1
    assert report["private_data_files"] == 4


def test_untracked_runtime_source_fails_but_unrelated_output_is_allowed(tmp_path: Path) -> None:
    repository = _committed_release_repository(tmp_path)
    (repository / "local-report.txt").write_text("not a release input", encoding="utf-8")
    assert release_metadata.source_provenance(repository)["source_clean"] is True
    (repository / "packaging" / "windows" / "uncommitted.py").write_text("VALUE = 1\n", encoding="utf-8")
    with pytest.raises(release_metadata.ReleaseMetadataError, match="dirty"):
        release_metadata.source_provenance(repository)


def test_release_manifest_derives_installer_hash_size_and_build_sha(tmp_path: Path) -> None:
    build_sha = "a" * 40
    metadata = tmp_path / "PRIVATE-BUILD-METADATA.json"
    metadata.write_text(
        json.dumps(
            {
                "version": "0.1.0-rc2",
                "build_sha": build_sha,
                "source_clean": True,
                "architecture": "x64",
                "python": "Python 3.13.14",
                "pyinstaller": "6.22.0",
                "inno_setup": "6.7.3",
            }
        ),
        encoding="utf-8",
    )
    installer = tmp_path / "SME-Finder-Setup-0.1.0-rc2.exe"
    installer.write_bytes(b"synthetic installer bytes")
    output = tmp_path / "RELEASE-MANIFEST.txt"

    payload = release_metadata.generate_release_manifest(
        metadata, installer, output, "All required synthetic checks passed."
    )

    assert payload["build_commit"] == build_sha
    assert payload["size_bytes"] == installer.stat().st_size
    assert payload["sha256"] == hashlib.sha256(installer.read_bytes()).hexdigest()
    text = output.read_text(encoding="utf-8")
    assert f"Build commit: {build_sha}" in text
    assert f"SHA-256: {payload['sha256']}" in text


def test_build_scripts_use_version_and_machine_provenance_without_rc1_guard() -> None:
    build = (ROOT / "packaging" / "windows" / "build.ps1").read_text(encoding="utf-8")
    installer = (ROOT / "packaging" / "windows" / "build-installer.ps1").read_text(encoding="utf-8")
    combined = build + installer
    assert "0.1.0-rc1" not in combined
    assert "release_metadata.py') provenance" in build
    assert build.count("release_metadata.py') provenance") == 2
    assert "release_metadata.py') provenance" in installer
    assert "release_metadata.py') manifest" in installer
    assert "Compiler engine version: Inno Setup" in installer
    assert "Tee-Object -Variable compilerOutput" in installer
    assert ".VersionInfo" not in installer
    assert "$version = $provenance.version" in build
    assert "$version = $provenance.version" in installer


def test_pyinstaller_metadata_uses_numeric_file_and_semantic_product_versions() -> None:
    spec = (ROOT / "packaging" / "windows" / "SME-Finder.spec").read_text(encoding="utf-8")
    assert "numeric_version = windows_numeric_version(VERSION)" in spec
    assert re.search(r'StringTable\(\s*"040904B0"', spec)
    assert 'StringStruct("FileVersion", numeric_version_text)' in spec
    assert 'StringStruct("ProductVersion", VERSION)' in spec


def test_runtime_branding_has_only_documented_internal_legacy_identifiers() -> None:
    manifest = json.loads(
        (ROOT / "packaging" / "windows" / "runtime-manifest.json").read_text(encoding="utf-8")
    )["runtime_required"]
    paths = [ROOT / f"{name}.py" for name in manifest["entry_modules"]]
    for tree_name in manifest["module_trees"]:
        paths.extend((ROOT / tree_name).rglob("*.py"))
    paths.append(ROOT / "packaging" / "windows" / "launcher.py")
    pattern = re.compile(r"(?i)(SMI Finder|SMI-Finder|smi finder|smi_finder|Smi Finder)")
    allowed = {
        "cloud_db.py": {'"extractor_version": "smi-finder-phase3-v1",'},
        "db.py": {'LEGACY_DATABASE_FILENAME = "smi_finder.sqlite3"'},
    }
    unexpected: list[str] = []
    for path in paths:
        for line in path.read_text(encoding="utf-8").splitlines():
            if pattern.search(line) and line.strip() not in allowed.get(path.name, set()):
                unexpected.append(f"{path.relative_to(ROOT)}:{line.strip()}")
    assert unexpected == []

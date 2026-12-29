from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess

import pytest


ROOT = Path(__file__).resolve().parents[1]
HELPER = ROOT / "packaging" / "windows" / "release-output.ps1"
POWERSHELL = shutil.which("pwsh") or shutil.which("powershell.exe")
pytestmark = pytest.mark.skipif(POWERSHELL is None, reason="PowerShell is not installed")


def run_guard(path: str, guard: str) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["SME_TEST_OUTPUT_HELPER"] = str(HELPER)
    env["SME_TEST_OUTPUT_PATH"] = path
    script = (
        "$ErrorActionPreference = 'Stop'; "
        ". $env:SME_TEST_OUTPUT_HELPER; "
        "$out = Resolve-SmeReleaseOutput -Path $env:SME_TEST_OUTPUT_PATH; "
        + guard
    )
    return subprocess.run(
        [str(POWERSHELL), "-NoProfile", "-NonInteractive", "-Command", script],
        env=env, capture_output=True, text=True, timeout=20, check=False,
    )


def test_fresh_build_path_is_allowed_without_creating_it(tmp_path: Path) -> None:
    output = tmp_path / "sme-finder-release-output"
    result = run_guard(str(output), "Assert-SmeFreshBuildOutput -Path $out")
    assert result.returncode == 0, result.stderr
    assert not output.exists()


def test_existing_release_directory_is_refused_and_preserved(tmp_path: Path) -> None:
    output = tmp_path / "sme-finder-release-output"
    output.mkdir()
    existing = output / "old-installer.exe"
    existing.write_bytes(b"old release")
    result = run_guard(str(output), "Assert-SmeFreshBuildOutput -Path $out")
    assert result.returncode != 0
    assert "already exists" in result.stderr
    assert existing.read_bytes() == b"old release"


@pytest.mark.parametrize("path", ["relative\\sme-finder-release-output", r"C:\temp\other-name"])
def test_release_path_requires_absolute_path_and_expected_directory_name(path: str) -> None:
    result = run_guard(path, "Assert-SmeFreshBuildOutput -Path $out")
    assert result.returncode != 0


@pytest.mark.parametrize("artifact", ["installer/SME-Finder-Setup-0.1.0-rc5.exe", "SHA256SUMS.txt", "RELEASE-MANIFEST.txt"])
def test_installer_guard_rejects_existing_release_artifacts(tmp_path: Path, artifact: str) -> None:
    output = tmp_path / "sme-finder-release-output"
    output.mkdir()
    target = output / artifact
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"preserve me")
    result = run_guard(str(output), "Assert-SmeFreshInstallerOutput -Path $out -Version '0.1.0-rc5'")
    assert result.returncode != 0
    assert "already exists" in result.stderr
    assert target.read_bytes() == b"preserve me"


def test_installer_guard_allows_fresh_output_with_build_metadata(tmp_path: Path) -> None:
    output = tmp_path / "sme-finder-release-output"
    output.mkdir()
    (output / "PRIVATE-BUILD-METADATA.json").write_text("{}", encoding="utf-8")
    result = run_guard(str(output), "Assert-SmeFreshInstallerOutput -Path $out -Version '0.1.0-rc5'")
    assert result.returncode == 0, result.stderr


def test_build_script_refuses_existing_output_before_starting_build(tmp_path: Path) -> None:
    output = tmp_path / "sme-finder-release-output"
    output.mkdir()
    marker = output / "existing-release.txt"
    marker.write_text("unchanged", encoding="utf-8")
    script = ROOT / "packaging" / "windows" / "build.ps1"
    result = subprocess.run(
        [str(POWERSHELL), "-NoProfile", "-NonInteractive", "-File", str(script),
         "-ReleaseOutput", str(output), "-BuildPython", str(tmp_path / "missing-python.exe")],
        capture_output=True, text=True, timeout=20, check=False,
    )
    assert result.returncode != 0
    assert "already exists" in result.stderr
    assert marker.read_text(encoding="utf-8") == "unchanged"

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import re
import subprocess
from pathlib import Path
from typing import Any


FULL_SHA = re.compile(r"^[0-9a-f]{40}$")


class ReleaseMetadataError(RuntimeError):
    pass


def _git(repository: Path, *arguments: str) -> str:
    result = subprocess.run(
        ["git", *arguments],
        cwd=repository,
        text=True,
        capture_output=True,
        check=False,
    )
    if result.returncode != 0:
        raise ReleaseMetadataError("Git release provenance could not be determined.")
    # Porcelain status uses a leading space for unstaged modifications.
    return result.stdout.rstrip("\r\n")


def git_head(repository: str | Path) -> str:
    sha = _git(Path(repository).resolve(), "rev-parse", "HEAD").lower()
    if not FULL_SHA.fullmatch(sha):
        raise ReleaseMetadataError("Git returned an invalid release commit SHA.")
    return sha


def _runtime_inputs(repository: Path) -> tuple[set[str], tuple[str, ...]]:
    manifest = json.loads(
        (repository / "packaging" / "windows" / "runtime-manifest.json").read_text(encoding="utf-8")
    )["runtime_required"]
    exact = {f"{name}.py" for name in manifest["entry_modules"]}
    exact.update({"VERSION", "packaging/windows/launcher.py"})
    prefixes = tuple(f"{name.strip('/')}/" for name in manifest["module_trees"])
    return exact, prefixes


def _release_relevant_untracked(repository: Path, path: str) -> bool:
    normalized = path.replace("\\", "/")
    exact, prefixes = _runtime_inputs(repository)
    if normalized in exact or normalized.startswith("packaging/windows/"):
        return True
    return normalized.endswith(".py") and normalized.startswith(prefixes)


def dirty_release_paths(repository: str | Path) -> list[str]:
    root = Path(repository).resolve()
    status = _git(root, "status", "--porcelain=v1", "--untracked-files=all")
    dirty: list[str] = []
    for line in status.splitlines():
        if len(line) < 4:
            continue
        state = line[:2]
        path = line[3:].split(" -> ", 1)[-1].strip('"')
        if state != "??" or _release_relevant_untracked(root, path):
            dirty.append(path)
    return dirty


def _read_version(repository: Path) -> str:
    module_path = repository / "versioning.py"
    spec = importlib.util.spec_from_file_location("release_source_versioning", module_path)
    if spec is None or spec.loader is None:
        raise ReleaseMetadataError("Release versioning support is unavailable.")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return str(module.read_version(repository / "VERSION"))


def source_provenance(repository: str | Path) -> dict[str, Any]:
    root = Path(repository).resolve()
    dirty = dirty_release_paths(root)
    if dirty:
        raise ReleaseMetadataError(
            f"Release source is dirty in {len(dirty)} release-relevant path(s); commit or remove those changes."
        )
    return {
        "version": _read_version(root),
        "build_sha": git_head(root),
        "source_clean": True,
    }


def file_sha256(path: str | Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def generate_release_manifest(
    metadata_path: str | Path,
    installer_path: str | Path,
    output_path: str | Path,
    qa_summary: str,
) -> dict[str, Any]:
    metadata = json.loads(Path(metadata_path).read_text(encoding="utf-8-sig"))
    installer = Path(installer_path)
    version = str(metadata.get("version") or "").strip()
    build_sha = str(metadata.get("build_sha") or "").strip().lower()
    if not FULL_SHA.fullmatch(build_sha) or not metadata.get("source_clean"):
        raise ReleaseMetadataError("Private build metadata lacks clean machine-derived provenance.")
    expected_name = f"SME-Finder-Setup-{version}.exe"
    if installer.name != expected_name or not installer.is_file():
        raise ReleaseMetadataError("Installer filename does not match private build metadata.")
    summary = " ".join(str(qa_summary or "").split())
    if not summary:
        raise ReleaseMetadataError("A public-safe QA summary is required.")
    payload = {
        "product": "Subject Matter Expert",
        "version": version,
        "release_channel": "Release candidate",
        "architecture": str(metadata.get("architecture") or "").strip(),
        "build_commit": build_sha,
        "python": str(metadata.get("python") or "").strip(),
        "pyinstaller": str(metadata.get("pyinstaller") or "").strip(),
        "inno_setup": str(metadata.get("inno_setup") or "").strip(),
        "artifact": installer.name,
        "size_bytes": installer.stat().st_size,
        "sha256": file_sha256(installer),
        "qa_summary": summary,
    }
    labels = (
        ("Product", "product"),
        ("Version", "version"),
        ("Release channel", "release_channel"),
        ("Architecture", "architecture"),
        ("Build commit", "build_commit"),
        ("Python", "python"),
        ("PyInstaller", "pyinstaller"),
        ("Inno Setup", "inno_setup"),
        ("Artifact", "artifact"),
        ("Size (bytes)", "size_bytes"),
        ("SHA-256", "sha256"),
        ("QA summary", "qa_summary"),
    )
    text = "\n".join(f"{label}: {payload[key]}" for label, key in labels) + "\n"
    Path(output_path).write_text(text, encoding="utf-8", newline="\n")
    return payload


def main() -> int:
    parser = argparse.ArgumentParser(description="Derive and render SME Finder release provenance.")
    subparsers = parser.add_subparsers(dest="command", required=True)
    provenance = subparsers.add_parser("provenance")
    provenance.add_argument("--repository", type=Path, required=True)
    manifest = subparsers.add_parser("manifest")
    manifest.add_argument("--metadata", type=Path, required=True)
    manifest.add_argument("--installer", type=Path, required=True)
    manifest.add_argument("--output", type=Path, required=True)
    manifest.add_argument("--qa-summary", required=True)
    args = parser.parse_args()
    if args.command == "provenance":
        print(json.dumps(source_provenance(args.repository), sort_keys=True))
    else:
        print(
            json.dumps(
                generate_release_manifest(args.metadata, args.installer, args.output, args.qa_summary),
                sort_keys=True,
            )
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

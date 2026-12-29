from __future__ import annotations

import argparse
import json
import re
import shutil
from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))


UUID_LITERAL = re.compile(r"(?i)\b[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}\b")
# Digests identify forbidden legacy markers without embedding customer labels.
FORBIDDEN_MARKER_DIGESTS = frozenset(['06ba8019f0dbc8bcf560b9d597f0c309d44d183fc0cc85e6266f26fc0fbbdec6', '1fbd55c563caa38438ce91c5bf68f472d85d1dc65f5c118791d102a3b6d1543b', '36060a4066386e5c346187a5e69ad6634ae8769439027304cb94be48352f8bb8', '3eb3485e05d785b745453995c5ece0aac9511c5a6ad9a7b83e2f1451f7db6dd6', '5f1614b3c92bea2f1f7a000e354f991cbb85151f98dbbdb55b120269b4b192e0', '7a97e80f0fa79f2d3015958eaf03b9d46334f1179215e6fe1fc865b85814903a', '7c3f5f2da65ab0b17ff78be6947a9ec6c4902768ec8b86a22a5c8c374703095c', '8fbc4e398b33bb7c98758f990c93dce3ce0395a6310c307a4b08f271a555bfb1', 'b7dcaafa6e9650575f01cabddd79ec796817bc58d3304bb4bd0824efaed3927a', 'e6f5aa38b583f28215af242d47af890409a14a7fa451f374a39224f4edb76e64'])
TOKEN_REPLACEMENTS = {
    "DEMO_RESET_TARGET_COMPANY_ID": "DESKTOP_RESET_TARGET_COMPANY_ID",
    "DEMO_RESET_PROTECTED_COMPANY_ID": "DESKTOP_RESET_PROTECTED_COMPANY_ID",
}

def _validate_approved_text(text):
    import hashlib
    from scripts.secret_scan import _scan_text
    tokens = re.findall(r"[A-Za-z0-9_.-]+", text.casefold())
    if any(hashlib.sha256(token.encode()).hexdigest() in FORBIDDEN_MARKER_DIGESTS for token in tokens):
        raise BuildSourceError("Forbidden customer marker in build input")
    findings = []
    _scan_text("runtime-input", text, findings)
    if findings:
        raise BuildSourceError("Credential material in build input")
    if re.search(r"(?:sb_secret_|ghp_|github_pat_)[A-Za-z0-9_-]{16,}", text):
        raise BuildSourceError("Credential material in build input")



class BuildSourceError(RuntimeError):
    pass


def _safe_output_path(repository: Path, output: Path) -> Path:
    resolved_repository = repository.resolve()
    resolved_output = output.resolve()
    expected_parent = (resolved_repository / ".packaging-work").resolve()
    if resolved_output == expected_parent or expected_parent not in resolved_output.parents:
        raise BuildSourceError("Build source output must be a child of .packaging-work.")
    if resolved_output.exists():
        raise BuildSourceError("Build source output already exists.")
    return resolved_output


def _copy_python_file(source: Path, destination: Path) -> None:
    if source.is_symlink() or not source.is_file():
        raise BuildSourceError(f"Runtime source is not a regular file: {source.name}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, destination)


def _sanitize_private_build_literals(source_root: Path, denylist_path: Path) -> None:
    private_values: list[str] = []
    repository_file = source_root / "repositories" / "company_repository.py"
    original = repository_file.read_text(encoding="utf-8")
    private_values.extend(UUID_LITERAL.findall(original))
    if len(set(UUID_LITERAL.findall(original))) < 2:
        raise BuildSourceError("Expected administrative identifiers were not found for build sanitization.")

    for path in source_root.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        _validate_approved_text(text)
        for old, new in TOKEN_REPLACEMENTS.items():
            text = text.replace(old, new)
        text = UUID_LITERAL.sub("desktop-id-not-distributed", text)
        path.write_text(text, encoding="utf-8", newline="\n")

    staged_text = "\n".join(path.read_text(encoding="utf-8") for path in source_root.rglob("*.py"))
    if UUID_LITERAL.search(staged_text):
        raise BuildSourceError("A UUID literal remains in the staged desktop source.")


    for path in source_root.rglob("*.py"):
        try:
            compile(path.read_text(encoding="utf-8"), path.name, "exec")
        except SyntaxError as exc:
            raise BuildSourceError(f"Sanitized runtime module is invalid: {path.name}") from exc

    denylist_path.parent.mkdir(parents=True, exist_ok=True)
    denylist_path.write_text("\n".join(dict.fromkeys(private_values)) + "\n", encoding="utf-8")


def prepare(repository: Path, output: Path, denylist_path: Path) -> None:
    repository = repository.resolve()
    output = _safe_output_path(repository, output)
    manifest_path = repository / "packaging" / "windows" / "runtime-manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    runtime = manifest["runtime_required"]
    entries = runtime["entry_modules"] + runtime["module_trees"]
    if any(not re.fullmatch(r"[a-z][a-z0-9_]*", item) for item in entries):
        raise BuildSourceError("Unsafe runtime allowlist entry")
    output.mkdir(parents=True)

    for module_name in runtime["entry_modules"]:
        source = repository / f"{module_name}.py"
        _copy_python_file(source, output / source.name)
    for tree_name in runtime["module_trees"]:
        tree = repository / tree_name
        if tree.is_symlink() or not tree.is_dir():
            raise BuildSourceError(f"Runtime module tree is unavailable: {tree_name}")
        for source in tree.rglob("*.py"):
            _copy_python_file(source, output / source.relative_to(repository))

    _copy_python_file(repository / "packaging" / "windows" / "launcher.py", output / "launcher.py")
    shutil.copyfile(repository / "VERSION", output / "VERSION")
    _sanitize_private_build_literals(output, denylist_path)


def main() -> int:
    parser = argparse.ArgumentParser(description="Prepare an allowlisted, sanitized private source tree for freezing.")
    parser.add_argument("--repository", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--denylist", type=Path, required=True)
    args = parser.parse_args()
    prepare(args.repository, args.output, args.denylist)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

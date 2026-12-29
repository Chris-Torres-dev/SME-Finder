from __future__ import annotations

import json
import os
from pathlib import Path
import sys

from PyInstaller.utils.hooks import collect_data_files, collect_submodules, copy_metadata
from PyInstaller.utils.win32.versioninfo import (
    FixedFileInfo,
    StringFileInfo,
    StringStruct,
    StringTable,
    VarFileInfo,
    VarStruct,
    VSVersionInfo,
)


SOURCE = Path(os.environ["SME_FINDER_BUILD_SOURCE"]).resolve()
REPOSITORY = Path(os.environ["SME_FINDER_REPOSITORY"]).resolve()
MANIFEST = json.loads((REPOSITORY / "packaging" / "windows" / "runtime-manifest.json").read_text(encoding="utf-8"))
VERSION = (SOURCE / "VERSION").read_text(encoding="utf-8").strip()
sys.path.insert(0, str(SOURCE))
from versioning import windows_numeric_version

numeric_version = windows_numeric_version(VERSION)
numeric_version_text = ".".join(str(part) for part in numeric_version)

version_info = VSVersionInfo(
    ffi=FixedFileInfo(filevers=numeric_version, prodvers=numeric_version, mask=0x3F, flags=0x0, OS=0x40004, fileType=0x1),
    kids=[
        StringFileInfo(
            [
                StringTable(
                    "040904B0",
                    [
                        StringStruct("CompanyName", "Subject Matter Expert"),
                        StringStruct("FileDescription", "Subject Matter Expert desktop launcher"),
                        StringStruct("FileVersion", numeric_version_text),
                        StringStruct("InternalName", "SME Finder"),
                        StringStruct("OriginalFilename", "SME Finder.exe"),
                        StringStruct("ProductName", "Subject Matter Expert"),
                        StringStruct("ProductVersion", VERSION),
                    ],
                )
            ]
        ),
        VarFileInfo([VarStruct("Translation", [1033, 1200])]),
    ],
)

hiddenimports = list(MANIFEST["runtime_required"]["entry_modules"])
for tree_name in MANIFEST["runtime_required"]["module_trees"]:
    hiddenimports += collect_submodules(tree_name)
hiddenimports += [
    name
    for name in collect_submodules("streamlit")
    if not name.startswith(("streamlit.hello", "streamlit.testing"))
]

datas = [(str(SOURCE / "VERSION"), ".")]
datas += collect_data_files("streamlit", include_py_files=False)
for distribution in (
    "streamlit",
    "altair",
    "pandas",
    "pyarrow",
    "supabase",
    "postgrest",
    "pydantic",
    "google-generativeai",
    "google-genai",
):
    try:
        datas += copy_metadata(distribution)
    except Exception:
        pass

a = Analysis(
    [str(SOURCE / "launcher.py")],
    pathex=[str(SOURCE)],
    binaries=[],
    datas=datas,
    hiddenimports=sorted(set(hiddenimports)),
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["pytest", "tests", "tkinter", "matplotlib", "IPython", "notebook"],
    noarchive=False,
    optimize=1,
)
# Remove build/test/development resources collected by third-party hooks. These
# are not needed by SME Finder at runtime and must not enter a customer build.
excluded_data_prefixes = (
    "altair/datasets/",
    "pyarrow/tests/",
    "pyarrow/include/",
)
a.datas = [
    entry
    for entry in a.datas
    if not entry[0].replace("\\", "/").startswith(excluded_data_prefixes)
    and not entry[0].replace("\\", "/").endswith((".pyx", ".pxd", ".pxi"))
]
pyz = PYZ(a.pure)
exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="SME Finder",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=True,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    version=version_info,
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="SME Finder",
)

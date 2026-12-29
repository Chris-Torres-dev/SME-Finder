"""Process-level offline smoke test using only synthetic candidate data."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]

WORKER = r'''
import io
import socket
import sys

def deny_network(*args, **kwargs):
    raise AssertionError("Offline workflow attempted a network connection")

socket.socket.connect = deny_network
socket.create_connection = deny_network
import cloud_db
from pages.import_export import process_document_uploads

cloud_db._ensure_sqlite_roster_schema()
tenant = cloud_db.TenantContext("local-workspace", "local-workspace", "Local Workspace")
backend = cloud_db.Backend("sqlite", tenant, can_manage=True)

if sys.argv[1] == "import":
    class Upload(io.BytesIO):
        def __init__(self, name, content):
            super().__init__(content)
            self.name = name
            self.size = len(self.getvalue())

    backend.runtime_gemini_provider = lambda: None
    result = process_document_uploads([
        Upload("jordan-sample.txt", b"Jordan Sample\nSoftware Engineer\nPython and Kubernetes systems.\n"),
        Upload("invalid.pdf", b"not a pdf"),
    ], backend)
    assert result["documents_analyzed"] == 2, result
    assert result["candidates_added"] == 1, result
    assert len(result["failures"]) == 1, result
    assert "invalid.pdf" in result["failures"][0], result
    assert "Traceback" not in result["failures"][0], result
else:
    candidates = backend.search_candidates("Kubernetes")
    assert len(candidates) == 1, candidates
    assert candidates[0]["canonical_name"] == "Jordan Sample", candidates
    export = backend.compatible_roster_export_frame()
    assert "Jordan Sample" in export["Name"].tolist()
'''


def test_document_import_search_and_export_survive_restart_without_network(tmp_path):
    env = os.environ.copy()
    for key in list(env):
        if key.startswith(("SUPABASE_", "GEMINI_", "GOOGLE_", "OPENAI_")):
            env.pop(key, None)
    env["SME_DB_PATH"] = str(tmp_path / "local.sqlite3")
    env["PYTHONUTF8"] = "1"
    for operation in ("import", "verify"):
        result = subprocess.run(
            [sys.executable, "-c", WORKER, operation],
            cwd=ROOT,
            env=env,
            check=False,
            capture_output=True,
            text=True,
            timeout=45,
        )
        assert result.returncode == 0, result.stderr

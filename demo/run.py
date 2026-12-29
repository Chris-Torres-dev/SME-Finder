"""Launch the RC6 app in a separate, disposable local workspace."""
from pathlib import Path
import os
import subprocess
import sys
import tempfile


def main():
    app_dir = Path(__file__).resolve().parents[1] / "desktop"
    with tempfile.TemporaryDirectory(prefix="sme-demo-") as profile:
        env = dict(os.environ, LOCALAPPDATA=profile, SME_FINDER_PACKAGED="1")
        args = [
            sys.executable, "-m", "streamlit", "run", "app.py",
            "--server.address=127.0.0.1", "--server.port=8516",
            "--browser.gatherUsageStats=false", "--server.headless=true",
        ]
        print("Open http://127.0.0.1:8516 in your browser. Press Ctrl+C to stop.", flush=True)
        try:
            return subprocess.call(args, cwd=app_dir, env=env)
        except KeyboardInterrupt:
            return 0


if __name__ == "__main__":
    raise SystemExit(main())

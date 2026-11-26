"""Local review app (Streamlit). ``anon review`` starts it bound to 127.0.0.1 only."""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import webbrowser
from pathlib import Path

APP = Path(__file__).with_name("app.py")
CLIENT_ENV = "ANON_REVIEW_CLIENT"


def command(port: int) -> list[str]:
    return [
        sys.executable, "-m", "streamlit", "run", str(APP),
        "--server.address", "127.0.0.1",          # never reachable from the network
        "--server.port", str(port),
        "--server.headless", "true",              # no first-run prompts; we open the browser ourselves
        "--server.fileWatcherType", "none",
        "--server.enableCORS", "true",
        "--server.enableXsrfProtection", "true",
        "--browser.gatherUsageStats", "false",    # no telemetry
        "--global.showWarningOnDirectExecution", "false",
    ]


def launch(client: str, port: int = 8501) -> int:
    url = f"http://127.0.0.1:{port}"
    print(f"Review app for {client}: {url}  (Ctrl+C to stop)", file=sys.stderr)
    threading.Timer(1.5, webbrowser.open, args=(url,)).start()
    env = {**os.environ, CLIENT_ENV: client}
    try:
        return subprocess.call(command(port), env=env)
    except KeyboardInterrupt:
        return 0

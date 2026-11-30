"""Start the worker and the API together: ``python -m backend.app.run_all``.

Prints the dashboard URL including the one-time token fragment
(``#token=...``); the frontend stores it locally and strips it from the URL.
Stopping this process stops both children. Positions are never assumed
closed: on restart the worker reconciles every unfinished session first.
"""

from __future__ import annotations

import subprocess
import sys
import time

from backend.app.composition import load_api_token


def main() -> None:
    token = load_api_token()
    py = sys.executable
    worker = subprocess.Popen([py, "-m", "backend.app.worker_main"])
    api = subprocess.Popen([py, "-m", "backend.app.api_main"])
    print("\nUltronV2 is starting (paper / demo only; live trading is disabled in this build).")
    print(f"Dashboard (after `npm run dev` in frontend/): http://127.0.0.1:5173/#token={token}")
    print("API docs: http://127.0.0.1:8000/api/docs\n")
    try:
        while worker.poll() is None and api.poll() is None:
            time.sleep(1)
    except KeyboardInterrupt:
        pass
    finally:
        for p in (api, worker):
            if p.poll() is None:
                p.terminate()
        for p in (api, worker):
            try:
                p.wait(timeout=10)
            except subprocess.TimeoutExpired:
                p.kill()


if __name__ == "__main__":
    main()

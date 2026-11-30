"""Entry point of the API process: ``python -m backend.app.api_main``.

Binds to 127.0.0.1 only. The browser authenticates with the local bearer
token printed by ``run_all`` (stored in ``data/api_token``).
"""

from __future__ import annotations

import os

import uvicorn

from backend.app.api import create_app
from backend.app.composition import build_components, load_api_token


def build():
    comps = build_components()
    return create_app(stores=comps.stores, vault=comps.vault, registry=comps.registry, api_token=load_api_token(),
                      oauth=comps.oauth)


def main() -> None:
    host = os.environ.get("ULTRON_API_HOST", "127.0.0.1")
    if host not in ("127.0.0.1", "localhost", "::1"):
        raise SystemExit("UltronV2 binds to loopback only in this build")
    uvicorn.run(build(), host=host, port=int(os.environ.get("ULTRON_API_PORT", "8000")), log_level="info")


if __name__ == "__main__":
    main()

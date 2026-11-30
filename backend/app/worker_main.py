"""Entry point of the supervised trading worker: ``python -m backend.app.worker_main``."""

from __future__ import annotations

import asyncio
import logging

from backend.app.composition import build_components, utc_now
from backend.app.worker import Worker


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    comps = build_components()
    worker = Worker(stores=comps.stores, registry=comps.registry, clock=utc_now)
    logging.getLogger("ultronv2.worker").info("worker %s started (live trading disabled in this build)", worker.worker_id)
    try:
        asyncio.run(worker.run_forever(interval=1.0))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()

"""Background worker: `python -m app.worker`. Runs queued jobs (lead discovery,
enrichment, AI auto-replies...) by priority. Run one or more replicas; jobs are
claimed with SKIP LOCKED so replicas never run the same job twice."""
from __future__ import annotations

import asyncio
import logging
import signal

from app import modules
from app.core import db, jobs
from app.core.config import get_settings
from app.llm.gateway import LLMGateway

log = logging.getLogger("growbiz.worker")


async def main(poll_seconds: float = 2.0) -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    s = get_settings()
    modules.import_all()  # registers every module's job handlers
    await db.connect(s.database_url)
    llm = LLMGateway.from_yaml(s.llm_providers_file)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    log.info("worker started")
    try:
        while not stop.is_set():
            try:
                ran = await jobs.run_due(llm, limit=5)
            except Exception:
                log.exception("worker loop error")
                ran = 0
            if not ran:
                try:
                    await asyncio.wait_for(stop.wait(), timeout=poll_seconds)
                except asyncio.TimeoutError:
                    pass
    finally:
        await db.close()
        log.info("worker stopped")


if __name__ == "__main__":
    asyncio.run(main())

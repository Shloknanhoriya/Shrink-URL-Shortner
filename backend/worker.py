"""Analytics worker - runs as separate process to flush clicks to PostgreSQL.

The flush loop itself (including orphaned-batch recovery at startup and a
final flush at shutdown) lives in app.analytics so the API process can run
the identical logic in-process when there is no dedicated worker container.
"""

import asyncio
import logging
import signal

from app.db import init_pool, close_pool
from app.cache import init_redis, close_redis
from app.analytics import start_analytics_worker, stop_analytics_worker, _shutdown

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)


async def run_worker() -> None:
    """Main worker: init connections, run flush loop until signalled."""
    await init_pool()
    await init_redis()
    logger.info("Analytics worker started")

    try:
        await start_analytics_worker()  # includes orphaned-batch recovery
        await _shutdown.wait()
        await stop_analytics_worker()  # performs a final flush
    finally:
        await close_redis()
        await close_pool()
        logger.info("Analytics worker stopped")


def main() -> None:
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)

    def signal_handler(sig, frame):
        logger.info(f"Received signal {sig}, shutting down...")
        _shutdown.set()

    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, signal_handler, sig, None)

    try:
        loop.run_until_complete(run_worker())
    except KeyboardInterrupt:
        pass
    finally:
        loop.close()


if __name__ == "__main__":
    main()

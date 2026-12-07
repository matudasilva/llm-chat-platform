import asyncio
import logging

from app.core.settings import settings
from app.infra.redis_resolution import create_redis_client

logger = logging.getLogger("app")

TLS_PING_TIMEOUT_S = 5.0

redis_client = create_redis_client(settings.redis_url, decode_responses=True)

async def test_redis_connection() -> None:
    pong = await redis_client.ping()
    if pong is not True:
        raise RuntimeError("Redis PING failed")


async def log_tls_readiness() -> None:
    """Best-effort startup check of the TLS connection; never raises.

    Only the event name is logged: no host, credential or exception text.
    """
    try:
        await asyncio.wait_for(test_redis_connection(), TLS_PING_TIMEOUT_S)
    except Exception:
        logger.warning("redis.tls.unavailable", extra={"event": "redis.tls.unavailable"})
    else:
        logger.info("redis.tls.ready", extra={"event": "redis.tls.ready"})

"""Shared async Redis client (OTP storage + rate limiting)."""
import os
import logging
from typing import Optional

import redis.asyncio as aioredis

logger = logging.getLogger(__name__)

REDIS_URL = os.getenv("REDIS_URL", "redis://localhost:6379/0")

_client: Optional["aioredis.Redis"] = None


def get_redis() -> "aioredis.Redis":
    """Lazily create the shared client (connections are opened on first command)."""
    global _client
    if _client is None:
        _client = aioredis.from_url(
            REDIS_URL,
            decode_responses=True,
            socket_connect_timeout=2,
            socket_timeout=2,
            health_check_interval=30,
        )
    return _client


def set_redis(client) -> None:
    """Swap the client (used by tests to inject fakeredis)."""
    global _client
    _client = client


async def init_redis() -> bool:
    """Ping at startup so a misconfigured REDIS_URL is visible immediately."""
    try:
        await get_redis().ping()
        return True
    except Exception as e:
        logger.error("Redis connection failed during startup: %s", e)
        return False


async def close_redis() -> None:
    global _client
    if _client is not None:
        try:
            await _client.aclose()
        except Exception:
            pass
        _client = None

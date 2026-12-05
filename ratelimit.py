"""Redis-backed sliding-window rate limiter (shared across workers, survives restarts).

Per-IP, as a route dependency:
    @router.post("/login", dependencies=[Depends(rate_limit("login", 10, 60))])
Per-key (e.g. per email) inside an endpoint:
    await check_rate("forgot-email", email_key(payload.email), 3, 600, fail_closed=True)

If Redis is down, rate_limit() fails open (logged) and check_rate(fail_closed=True) returns 503.
"""
import os
import time
import uuid
import hashlib
import logging

from fastapi import HTTPException, Request
from redis.exceptions import RedisError

from redis_client import get_redis

logger = logging.getLogger(__name__)

_TRUST_PROXY = os.getenv("TRUST_PROXY", "false").lower() == "true"

# KEYS[1]=zset; ARGV: now_ms, window_ms, limit, unique member
# Returns {allowed(1/0), retry_after_ms}
_LUA = """
redis.call('ZREMRANGEBYSCORE', KEYS[1], 0, tonumber(ARGV[1]) - tonumber(ARGV[2]))
local count = redis.call('ZCARD', KEYS[1])
if count >= tonumber(ARGV[3]) then
  local oldest = redis.call('ZRANGE', KEYS[1], 0, 0, 'WITHSCORES')
  local retry = tonumber(ARGV[2]) - (tonumber(ARGV[1]) - tonumber(oldest[2]))
  return {0, retry}
end
redis.call('ZADD', KEYS[1], ARGV[1], ARGV[4])
redis.call('PEXPIRE', KEYS[1], tonumber(ARGV[2]))
return {1, 0}
"""


def _client_ip(request: Request) -> str:
    if _TRUST_PROXY:
        fwd = request.headers.get("x-forwarded-for")
        if fwd:
            return fwd.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def email_key(email: str) -> str:
    """Stable, non-reversible key part for an email address."""
    return hashlib.sha256(email.strip().lower().encode()).hexdigest()[:32]


async def check_rate(name: str, key: str, limit: int, window_seconds: int, fail_closed: bool = False) -> None:
    """Record a hit for (name, key); raise 429 when over the limit."""
    now_ms = int(time.time() * 1000)
    try:
        allowed, retry_ms = await get_redis().eval(
            _LUA, 1, "rl:%s:%s" % (name, key), now_ms, window_seconds * 1000, limit, uuid.uuid4().hex
        )
    except RedisError as e:
        logger.warning("Rate limiter Redis error (%s): %s", name, e)
        if fail_closed:
            raise HTTPException(status_code=503, detail="Service temporarily unavailable. Please try again shortly.")
        return
    if int(allowed) != 1:
        retry = max(1, int(int(retry_ms) / 1000) + 1)
        raise HTTPException(
            status_code=429,
            detail="Too many requests. Please try again later.",
            headers={"Retry-After": str(retry)},
        )


def rate_limit(name: str, limit: int, window_seconds: int, fail_closed: bool = False):
    async def _dep(request: Request):
        await check_rate(name, _client_ip(request), limit, window_seconds, fail_closed)
    return _dep

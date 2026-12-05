"""Redis-backed OTP storage.

Keys (purpose is "verify" or "reset"):
  otp:{purpose}:{user_id}       hash {h: code_hash, a: failed_attempts}, TTL = OTP_TTL_SECONDS
  otp:cd:{purpose}:{user_id}    resend cooldown marker
  otp:lock:{purpose}:{user_id}  set after too many wrong guesses; blocks issuing new codes

Only the HMAC of the code is stored, never the code itself.
"""
import os
import logging
from typing import Optional

from fastapi import HTTPException
from redis.exceptions import RedisError

from deps import generate_otp, hash_otp, OTP_MAX_ATTEMPTS
from redis_client import get_redis

logger = logging.getLogger(__name__)

OTP_TTL_SECONDS = int(os.getenv("OTP_TTL_SECONDS", "300"))  # 5 minutes
OTP_RESEND_COOLDOWN_SECONDS = int(os.getenv("OTP_RESEND_COOLDOWN_SECONDS", "60"))
OTP_LOCKOUT_SECONDS = int(os.getenv("OTP_LOCKOUT_SECONDS", "900"))  # 15 minutes

# Atomic verify: single use, counts failures, locks out after the limit.
# Returns: 1 ok | 0 wrong or missing/expired | -1 too many attempts (code destroyed, lock set)
_VERIFY_LUA = """
local h = redis.call('HGET', KEYS[1], 'h')
if not h then return 0 end
if h == ARGV[1] then
  redis.call('DEL', KEYS[1])
  return 1
end
local a = redis.call('HINCRBY', KEYS[1], 'a', 1)
if a >= tonumber(ARGV[2]) then
  redis.call('DEL', KEYS[1])
  redis.call('SET', KEYS[2], '1', 'EX', tonumber(ARGV[3]))
  return -1
end
return 0
"""


def _key(purpose: str, user_id: str) -> str:
    return "otp:%s:%s" % (purpose, user_id)


def _unavailable() -> HTTPException:
    return HTTPException(status_code=503, detail="Service temporarily unavailable. Please try again shortly.")


async def issue_otp(purpose: str, user_id: str) -> Optional[str]:
    """Create a new code for the user and return it (plaintext, to be emailed).

    Returns None when throttled (resend cooldown active or user locked out) so callers on
    enumeration-safe endpoints can stay silent. Raises 503 if Redis is unavailable.
    """
    r = get_redis()
    try:
        if await r.exists("otp:lock:%s:%s" % (purpose, user_id)):
            return None
        if not await r.set("otp:cd:%s:%s" % (purpose, user_id), "1", nx=True, ex=OTP_RESEND_COOLDOWN_SECONDS):
            return None
        code = generate_otp()
        key = _key(purpose, user_id)
        pipe = r.pipeline(transaction=True)
        pipe.delete(key)  # a new code replaces the old one and resets attempts
        pipe.hset(key, mapping={"h": hash_otp(code), "a": 0})
        pipe.expire(key, OTP_TTL_SECONDS)
        await pipe.execute()
        return code
    except RedisError as e:
        logger.error("Redis error issuing OTP: %s", e)
        raise _unavailable()


async def verify_otp(purpose: str, user_id: str, code: str) -> bool:
    """True if the code is right (and consumes it), False if wrong/expired.

    Raises 429 once the attempt limit is hit, 503 if Redis is unavailable.
    """
    r = get_redis()
    try:
        res = await r.eval(
            _VERIFY_LUA, 2, _key(purpose, user_id), "otp:lock:%s:%s" % (purpose, user_id),
            hash_otp(code), OTP_MAX_ATTEMPTS, OTP_LOCKOUT_SECONDS,
        )
    except RedisError as e:
        logger.error("Redis error verifying OTP: %s", e)
        raise _unavailable()
    res = int(res)
    if res == -1:
        raise HTTPException(status_code=429, detail="Too many incorrect attempts. Please request a new code later.")
    return res == 1


async def clear_otp(purpose: str, user_id: str) -> None:
    try:
        await get_redis().delete(_key(purpose, user_id))
    except RedisError as e:
        logger.warning("Redis error clearing OTP: %s", e)

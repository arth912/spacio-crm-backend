import pytest
from fastapi import HTTPException

import otp_store
from otp_store import issue_otp, verify_otp
from ratelimit import check_rate

pytestmark = pytest.mark.asyncio


async def test_otp_has_5_minute_ttl_and_hashed(fake_redis):
    code = await issue_otp("verify", "u1")
    assert len(code) == 6
    ttl = await fake_redis.ttl("otp:verify:u1")
    assert 295 <= ttl <= 300
    assert code not in str(await fake_redis.hgetall("otp:verify:u1"))


async def test_otp_single_use(fake_redis):
    code = await issue_otp("verify", "u1")
    assert await verify_otp("verify", "u1", code) is True
    assert await verify_otp("verify", "u1", code) is False


async def test_otp_expired(fake_redis):
    code = await issue_otp("reset", "u1")
    await fake_redis.delete("otp:reset:u1")  # simulates TTL expiry
    assert await verify_otp("reset", "u1", code) is False


async def test_purposes_are_isolated():
    code = await issue_otp("verify", "u1")
    assert await verify_otp("reset", "u1", code) is False


async def test_resend_cooldown(fake_redis):
    assert await issue_otp("verify", "u1") is not None
    assert await issue_otp("verify", "u1") is None


async def test_lockout_after_max_attempts(fake_redis):
    code = await issue_otp("verify", "u1")
    wrong = "000000" if code != "000000" else "111111"
    for _ in range(otp_store.OTP_MAX_ATTEMPTS - 1):
        assert await verify_otp("verify", "u1", wrong) is False
    with pytest.raises(HTTPException) as e:
        await verify_otp("verify", "u1", wrong)
    assert e.value.status_code == 429
    # correct code no longer works, and no new code can be issued while locked
    assert await verify_otp("verify", "u1", code) is False
    await fake_redis.delete("otp:cd:verify:u1")
    assert await issue_otp("verify", "u1") is None


async def test_rate_limit_blocks_with_retry_after():
    for _ in range(3):
        await check_rate("t", "k", 3, 60)
    with pytest.raises(HTTPException) as e:
        await check_rate("t", "k", 3, 60)
    assert e.value.status_code == 429
    assert int(e.value.headers["Retry-After"]) >= 1
    await check_rate("t", "other-key", 3, 60)  # separate key unaffected


async def test_redis_down_behaviour(fake_redis, monkeypatch):
    from redis.exceptions import ConnectionError as RedisConnErr

    async def boom(*a, **k):
        raise RedisConnErr("down")
    monkeypatch.setattr(fake_redis, "eval", boom)
    await check_rate("t", "k", 1, 60)  # fail open
    with pytest.raises(HTTPException) as e:
        await check_rate("t", "k", 1, 60, fail_closed=True)
    assert e.value.status_code == 503

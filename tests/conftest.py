import os, sys
os.environ.setdefault("JWT_SECRET_KEY", "x" * 40)
os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite://")
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

import pytest
import fakeredis
import redis_client


@pytest.fixture(autouse=True)
def fake_redis():
    r = fakeredis.FakeAsyncRedis(decode_responses=True)
    redis_client.set_redis(r)
    yield r
    redis_client.set_redis(None)

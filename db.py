import os
import ssl
import logging
from urllib.parse import urlsplit
from fastapi import Request
from dotenv import load_dotenv
from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession, async_sessionmaker
from sqlalchemy.orm import declarative_base

# Load environment variables from .env file
load_dotenv()

# APP_ENV picks which database this process talks to (both are PostgreSQL):
#   APP_ENV=local        -> LOCAL_DATABASE_URL, a Postgres on this machine (refuses any non-local host)
#   APP_ENV=production   -> DATABASE_URL, the Supabase connection-pooler URL (default when APP_ENV is unset)
# Production also accepts the older supabase_pooler_url / supabase_url names as fallbacks.
# (Use the Supabase pooler URL: the direct URL can use IPv6, which fails on some networks.)
APP_ENV = (os.getenv("APP_ENV") or "production").strip().lower()
IS_LOCAL = APP_ENV in ("local", "development", "dev")
if APP_ENV not in ("local", "development", "dev", "production", "prod"):
    raise ValueError(f"APP_ENV must be 'local' or 'production' (got '{APP_ENV}').")

if IS_LOCAL:
    DATABASE_URL = os.getenv("LOCAL_DATABASE_URL")
    if not DATABASE_URL:
        raise ValueError(
            "APP_ENV=local needs LOCAL_DATABASE_URL, e.g. postgresql://youruser@localhost:5432/spacio"
        )
else:
    DATABASE_URL = (
        os.getenv("DATABASE_URL")
        or os.getenv("supabase_pooler_url")
        or os.getenv("supabase_url")
    )
    if not DATABASE_URL:
        raise ValueError("DATABASE_URL (the Supabase connection URL) is not set. Please check your .env file.")

if not DATABASE_URL.startswith(("postgresql://", "postgres://", "postgresql+asyncpg://")):
    raise ValueError(
        f"The database URL must be a PostgreSQL URL (postgresql://...); got '{DATABASE_URL.split('://')[0]}://'."
    )

_db_host = urlsplit(DATABASE_URL).hostname or ""
if IS_LOCAL and _db_host not in ("localhost", "127.0.0.1", "::1"):
    # Guard against pointing a development machine at the production database by mistake.
    raise ValueError(f"APP_ENV=local only connects to a database on this machine, not '{_db_host}'.")

# Translate protocol prefix for asyncpg driver compatibility
if DATABASE_URL.startswith("postgresql://"):
    DATABASE_URL = DATABASE_URL.replace("postgresql://", "postgresql+asyncpg://", 1)
elif DATABASE_URL.startswith("postgres://"):
    DATABASE_URL = DATABASE_URL.replace("postgres://", "postgresql+asyncpg://", 1)

if IS_LOCAL:
    # Local Postgres: no TLS, no pooler quirks.
    _connect_args = {"timeout": 10, "command_timeout": 30, "server_settings": {"application_name": "spacio-crm-local"}}
else:
    # TLS to the database. Set DB_SSL_CA to the path of Supabase's CA certificate (downloadable from
    # the Supabase dashboard -> Database -> SSL) to enable full certificate verification.
    # Without it we still encrypt but cannot verify the server (legacy behaviour, logged below).
    _ca_file = os.getenv("DB_SSL_CA")
    if _ca_file:
        ssl_ctx = ssl.create_default_context(cafile=_ca_file)
    else:
        logging.getLogger(__name__).warning(
            "DB_SSL_CA not set: database TLS certificate is NOT verified. Set DB_SSL_CA in production."
        )
        ssl_ctx = ssl.create_default_context()
        ssl_ctx.check_hostname = False
        ssl_ctx.verify_mode = ssl.CERT_NONE
    _connect_args = {
        "ssl": ssl_ctx,
        "statement_cache_size": 0,
        "timeout": 10,
        "command_timeout": 30,
        "server_settings": {"application_name": "spacio-crm"},
    }

# Create async engine
# A NEW connection to the Supabase pooler costs ~1.4s (TCP + TLS + auth) vs ~40ms for a query on a
# warm one, so the goal is to never open connections on the request path:
#  - keep them alive with a background ping (see keepalive_loop) so the pooler never drops them
#  - recycle before the pooler's idle timeout
#  - pre_ping is a cheap (~40ms) safety net so a dead connection is replaced instead of 500ing
engine = create_async_engine(
    DATABASE_URL,
    echo=os.getenv("SQL_ECHO", "false").lower() == "true",
    pool_size=int(os.getenv("DB_POOL_SIZE", "10")),
    max_overflow=int(os.getenv("DB_MAX_OVERFLOW", "10")),
    pool_pre_ping=True,
    pool_recycle=240,
    pool_timeout=15,
    pool_use_lifo=True,  # reuse the hottest connections; spare ones idle out instead of all staying half-stale
    connect_args=_connect_args,
)

# Async session factory
AsyncSessionLocal = async_sessionmaker(
    bind=engine,
    class_=AsyncSession,
    expire_on_commit=False
)

Base = declarative_base()

async def get_db(request: Request):
    """
    Dependency generator for FastAPI route endpoints to yield an active database session.
    Read-only verbs skip the commit round-trip.
    """
    read_only = request.method in ("GET", "HEAD", "OPTIONS")
    async with AsyncSessionLocal() as session:
        try:
            if read_only:
                # AUTOCOMMIT skips the BEGIN and ROLLBACK round trips (2 x network latency per request).
                await session.connection(execution_options={"isolation_level": "AUTOCOMMIT"})
            yield session
            if not read_only:
                await session.commit()
        except Exception:
            await session.rollback()
            raise
        finally:
            await session.close()

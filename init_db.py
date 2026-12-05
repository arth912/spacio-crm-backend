"""Local development only: create the local Postgres database (if missing) and all tables.

    python init_db.py

Needs APP_ENV=local and LOCAL_DATABASE_URL=postgresql://<user>@localhost:5432/<name> in .env.
Production (Supabase) is managed with migrate.py instead; this script refuses to run against it.
"""
import asyncio
import re

import asyncpg
from sqlalchemy.engine import make_url

import db
import models  # noqa: F401  (registers every table on Base.metadata)


async def main() -> None:
    if not db.IS_LOCAL:
        raise SystemExit("init_db.py only runs with APP_ENV=local (it must never touch the production database).")
    url = make_url(db.DATABASE_URL)
    name = url.database
    if not name or not re.fullmatch(r"[A-Za-z0-9_]+", name):
        raise SystemExit("LOCAL_DATABASE_URL must end with a database name made of letters, digits or underscores.")
    admin = await asyncpg.connect(
        host=url.host, port=url.port or 5432, user=url.username, password=url.password, database="postgres"
    )
    try:
        exists = await admin.fetchval("SELECT 1 FROM pg_database WHERE datname = $1", name)
        if not exists:
            await admin.execute(f'CREATE DATABASE "{name}"')
            print(f"Created database '{name}'.")
    finally:
        await admin.close()
    async with db.engine.begin() as conn:
        await conn.run_sync(db.Base.metadata.create_all)
    await db.engine.dispose()
    print(f"Database '{name}' is ready with all tables.")


if __name__ == "__main__":
    asyncio.run(main())

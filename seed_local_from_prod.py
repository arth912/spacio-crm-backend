"""Local development only: copy the live (Supabase) data into the local Postgres database.

    python seed_local_from_prod.py --dry-run     # show what would be copied (row counts only)
    python seed_local_from_prod.py               # copy into an EMPTY local database
    python seed_local_from_prod.py --replace     # wipe the local tables first, then copy

Safety:
  * Runs only with APP_ENV=local, and writes only to LOCAL_DATABASE_URL (db.py refuses non-local hosts).
  * The production connection is READ ONLY (every query runs in a read-only transaction).
  * Nothing is written to disk; rows go straight from one database to the other.
  * Only columns that exist on both sides are copied, so it works before and after migrate.py has run in production.

The copy contains real customer data (emails, password hashes, payment history). Do not share the local database.
"""
import asyncio
import os
import ssl
import sys

from dotenv import load_dotenv
from sqlalchemy import text, select, func
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine

load_dotenv()
import db  # noqa: E402
import models  # noqa: E402,F401  (registers every table on Base.metadata)

BATCH = 500


def production_url() -> str:
    raw = (
        os.getenv("PROD_DATABASE_URL")
        or os.getenv("supabase_pooler_url")
        or os.getenv("supabase_url")
        or os.getenv("DATABASE_URL")
    )
    if not raw or not raw.startswith(("postgresql://", "postgres://", "postgresql+asyncpg://")):
        raise SystemExit("No production PostgreSQL URL found (set supabase_pooler_url or PROD_DATABASE_URL in .env).")
    url = make_url(raw).set(drivername="postgresql+asyncpg")
    if url.host in ("localhost", "127.0.0.1", "::1"):
        raise SystemExit("The 'production' URL points at this machine; refusing to copy a database onto itself.")
    return url.render_as_string(hide_password=False)


def source_engine():
    ca = os.getenv("DB_SSL_CA")
    if ca:
        ctx = ssl.create_default_context(cafile=ca)
    else:
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    return create_async_engine(
        production_url(),
        pool_size=1,
        max_overflow=0,
        connect_args={"ssl": ctx, "statement_cache_size": 0, "timeout": 15, "command_timeout": 120,
                      "server_settings": {"application_name": "spacio-local-seed", "default_transaction_read_only": "on"}},
    )


async def prod_columns(conn, table: str) -> set:
    rows = await conn.execute(
        text("SELECT column_name FROM information_schema.columns WHERE table_schema = 'public' AND table_name = :t"),
        {"t": table},
    )
    return {r[0] for r in rows}


async def main() -> None:
    dry = "--dry-run" in sys.argv
    replace = "--replace" in sys.argv
    if not db.IS_LOCAL:
        raise SystemExit("Refusing to run: set APP_ENV=local (this script must never write to production).")

    src = source_engine()
    tables = list(db.Base.metadata.sorted_tables)  # parents before children
    plan = []
    async with src.connect() as sc:
        await sc.execute(text("SET TRANSACTION READ ONLY"))
        for t in tables:
            cols = await prod_columns(sc, t.name)
            if not cols:
                plan.append((t, None, 0, []))
                continue
            common = [c.name for c in t.columns if c.name in cols]
            n = (await sc.execute(text(f'SELECT count(*) FROM public."{t.name}"'))).scalar_one()
            plan.append((t, common, n, [c.name for c in t.columns if c.name not in cols]))

    print(f"{'table':<24}{'prod rows':>10}   note")
    for t, common, n, missing in plan:
        note = "not in production yet (left empty)" if common is None else (f"new local-only columns use defaults: {', '.join(missing)}" if missing else "")
        print(f"{t.name:<24}{n:>10}   {note}")
    if dry:
        await src.dispose()
        print("\nDry run only: nothing was copied.")
        return

    async with db.engine.begin() as lc:
        if replace:
            names = ", ".join(f'"{t.name}"' for t, *_ in plan)
            await lc.execute(text(f"TRUNCATE {names} RESTART IDENTITY CASCADE"))
        else:
            for t, *_ in plan:
                if (await lc.execute(select(func.count()).select_from(t))).scalar_one():
                    raise SystemExit(f"Local table '{t.name}' is not empty. Use --replace to wipe the local data first.")

        async with src.connect() as sc:
            await sc.execute(text("SET TRANSACTION READ ONLY"))
            for t, common, n, _ in plan:
                if not common or n == 0:
                    continue
                pk = [c.name for c in t.primary_key.columns]
                order = ", ".join(f'"{c}"' for c in pk) if pk else "1"
                collist = ", ".join(f'"{c}"' for c in common)
                copied = 0
                while copied < n:
                    rows = (await sc.execute(
                        text(f'SELECT {collist} FROM public."{t.name}" ORDER BY {order} LIMIT :l OFFSET :o'),
                        {"l": BATCH, "o": copied},
                    )).mappings().all()
                    if not rows:
                        break
                    await lc.execute(t.insert(), [dict(r) for r in rows])
                    copied += len(rows)

        # Accounts that already exist in production must behave like production after its migration:
        # no onboarding popup and no welcome mail for them.
        await lc.execute(text("UPDATE user_profiles SET onboarding_done = TRUE, welcome_sent = TRUE"))

    # Verify
    ok = True
    async with db.engine.connect() as lc:
        print(f"\n{'table':<24}{'prod':>8}{'local':>8}")
        for t, common, n, _ in plan:
            local_n = (await lc.execute(select(func.count()).select_from(t))).scalar_one()
            flag = "" if (common is None or local_n == n) else "   <-- MISMATCH"
            ok = ok and (common is None or local_n == n)
            print(f"{t.name:<24}{n:>8}{local_n:>8}{flag}")
    await src.dispose()
    await db.engine.dispose()
    print("\nAll row counts match." if ok else "\nCounts differ: check the table(s) marked above.")
    if not ok:
        sys.exit(1)


if __name__ == "__main__":
    asyncio.run(main())

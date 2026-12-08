"""Minimal, transparent migration runner: applies migrations/NNNN_*.sql in order.

Run as the database OWNER (MIGRATION_DATABASE_URL). Ensures the non-owner
application role exists so row-level security always applies to the API.

    python -m app.core.migrate
"""
from __future__ import annotations

import asyncio
import os
from pathlib import Path

import asyncpg

MIGRATIONS = Path(__file__).resolve().parents[2] / "migrations"


async def migrate(owner_url: str, app_password: str) -> list[str]:
    conn = await asyncpg.connect(owner_url)
    applied_now: list[str] = []
    try:
        exists = await conn.fetchval("SELECT 1 FROM pg_roles WHERE rolname = 'growbiz_app'")
        if not exists:
            await conn.execute(f"CREATE ROLE growbiz_app LOGIN PASSWORD '{app_password.replace(chr(39), '')}'")
        await conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations (name text PRIMARY KEY, applied_at timestamptz DEFAULT now())"
        )
        done = {r["name"] for r in await conn.fetch("SELECT name FROM schema_migrations")}
        for f in sorted(MIGRATIONS.glob("*.sql")):
            if f.name in done:
                continue
            async with conn.transaction():
                await conn.execute(f.read_text())
                await conn.execute("INSERT INTO schema_migrations(name) VALUES ($1)", f.name)
            applied_now.append(f.name)
    finally:
        await conn.close()
    return applied_now


if __name__ == "__main__":
    applied = asyncio.run(
        migrate(os.environ["MIGRATION_DATABASE_URL"], os.environ.get("APP_DB_PASSWORD", "change-me"))
    )
    print("applied:", applied or "nothing new")

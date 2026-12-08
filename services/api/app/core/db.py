"""Database access. All workspace data goes through `tenant_tx`, which scopes the
transaction to one workspace so Postgres row-level security filters every query."""
from __future__ import annotations

import json
from contextlib import asynccontextmanager
from typing import AsyncIterator
from uuid import UUID

import asyncpg

_pool: asyncpg.Pool | None = None


async def _init_conn(conn: asyncpg.Connection) -> None:
    await conn.set_type_codec("jsonb", encoder=json.dumps, decoder=json.loads, schema="pg_catalog")


async def connect(dsn: str) -> asyncpg.Pool:
    global _pool
    _pool = await asyncpg.create_pool(dsn, min_size=1, max_size=20, init=_init_conn)
    return _pool


async def close() -> None:
    global _pool
    if _pool:
        await _pool.close()
        _pool = None


def pool() -> asyncpg.Pool:
    if _pool is None:
        raise RuntimeError("Database pool not initialised")
    return _pool


@asynccontextmanager
async def tx() -> AsyncIterator[asyncpg.Connection]:
    """Unscoped transaction: identity-layer tables only."""
    async with pool().acquire() as conn:
        async with conn.transaction():
            yield conn


@asynccontextmanager
async def tenant_tx(workspace_id: UUID | str) -> AsyncIterator[asyncpg.Connection]:
    """Transaction scoped to one workspace; RLS hides every other workspace's rows."""
    async with pool().acquire() as conn:
        async with conn.transaction():
            await conn.execute("SELECT set_config('app.workspace_id', $1, true)", str(workspace_id))
            yield conn

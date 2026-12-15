"""Database connection pool (asyncpg). Plain SQL, no ORM, to keep it simple."""
from __future__ import annotations

from collections.abc import AsyncIterator

import asyncpg
from pgvector.asyncpg import register_vector

from app.config import get_settings

_pool: asyncpg.Pool | None = None


async def _init(conn: asyncpg.Connection) -> None:
    await register_vector(conn)  # lets us pass numpy arrays / lists as vector(512)


async def open_pool() -> None:
    global _pool
    _pool = await asyncpg.create_pool(get_settings().database_url, min_size=1, max_size=10, init=_init)


async def close_pool() -> None:
    if _pool:
        await _pool.close()


async def get_db() -> AsyncIterator[asyncpg.Connection]:
    assert _pool is not None, "database pool not opened"
    async with _pool.acquire() as conn:
        yield conn

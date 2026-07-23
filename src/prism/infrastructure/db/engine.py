"""Async SQLAlchemy engine + session factory, built once at startup from
`settings.database_url` and stored on `app.state` — the same
one-time-construction pattern already used for `httpx.AsyncClient` in
`prism.api.app`.
"""

from __future__ import annotations

from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)


def create_engine(database_url: str) -> AsyncEngine:
    return create_async_engine(database_url, pool_pre_ping=True)


def create_session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(engine, expire_on_commit=False)

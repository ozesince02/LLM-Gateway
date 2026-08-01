"""Constructs the shared `redis.asyncio.Redis` client from `settings.redis_url`,
built once at startup and stored on `app.state` — same one-time-construction
pattern as the httpx client and the SQLAlchemy engine."""

from __future__ import annotations

import redis.asyncio as redis


def create_redis_client(redis_url: str) -> redis.Redis:
    return redis.from_url(redis_url, decode_responses=True)

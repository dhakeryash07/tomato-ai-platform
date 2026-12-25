"""Shared config, connections, keys and schema."""
import asyncio
import hashlib
import json
import os
import pathlib
import secrets

import asyncpg
import redis.asyncio as aioredis

ROOT = pathlib.Path(__file__).resolve().parent.parent
REDIS_URL = os.getenv("REDIS_URL", "redis://localhost:6379/0")
DATABASE_URL = os.getenv("DATABASE_URL", "postgresql://tomato:tomato@localhost:5432/tomato")
ADMIN_TOKEN = os.getenv("ADMIN_TOKEN", "")
EVAL_HOOKS = os.getenv("EVAL_HOOKS", "0") == "1"


class State:
    db: asyncpg.Pool = None
    redis: aioredis.Redis = None


state = State()


def hash_key(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


async def connect():
    state.redis = aioredis.from_url(REDIS_URL, decode_responses=True, max_connections=500)
    for attempt in range(30):
        try:
            state.db = await asyncpg.create_pool(DATABASE_URL, min_size=1, max_size=20)
            break
        except (OSError, asyncpg.PostgresError):
            if attempt == 29:
                raise
            await asyncio.sleep(1)
    async with state.db.acquire() as con, con.transaction():
        # Several services start together, so serialise schema creation.
        await con.execute("SELECT pg_advisory_xact_lock(4242)")
        await con.execute((ROOT / "db" / "schema.sql").read_text())


async def close():
    await state.db.close()
    await state.redis.aclose()


async def create_team(name, rpm=60, budget_inr=1000.0, budget_tokens=5_000_000,
                      blocked_topics=None, key=None):
    """Create (or reuse) a team and add a key. Returns (team_id, plaintext key)."""
    key = key or "tk-" + secrets.token_urlsafe(24)
    async with state.db.acquire() as con, con.transaction():
        team_id = await con.fetchval(
            """INSERT INTO teams(name, budget_inr, budget_tokens, blocked_topics)
               VALUES($1,$2,$3,$4) ON CONFLICT(name) DO UPDATE SET name=EXCLUDED.name
               RETURNING id""",
            name, float(budget_inr), int(budget_tokens), json.dumps(blocked_topics or []))
        await con.execute(
            "INSERT INTO api_keys(key_hash, team_id, rpm) VALUES($1,$2,$3) ON CONFLICT DO NOTHING",
            hash_key(key), team_id, int(rpm))
    return team_id, key


async def bootstrap_service_teams():
    for env, name in (("PLATFORM_KEY", "platform"), ("AGENT_KEY", "refund-agent")):
        if os.getenv(env):
            await create_team(name, rpm=600, budget_inr=5000, key=os.environ[env])

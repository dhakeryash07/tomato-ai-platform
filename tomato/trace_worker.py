"""Consumes the trace stream into Postgres (at-least-once, idempotent by trace id)."""
import asyncio
import json
import socket

import redis.exceptions

from . import common
from .common import state

FIELDS = ("id", "team_id", "route", "provider", "model", "status", "prompt_tokens", "completion_tokens",
          "cost_inr", "latency_ms", "overhead_ms", "cache_hit", "fallback", "estimated", "variant", "detail")
SQL = (f"INSERT INTO traces({','.join(FIELDS)}) VALUES({','.join(f'${i + 1}' for i in range(len(FIELDS)))}) "
       "ON CONFLICT DO NOTHING")


async def save(entries):
    rows, ids = [], []
    for entry_id, fields in entries:
        ids.append(entry_id)
        t = json.loads(fields["data"])
        t["detail"] = json.dumps(t["detail"])
        rows.append([t[f] for f in FIELDS])
    if rows:
        await state.db.executemany(SQL, rows)
        await state.redis.xack("traces", "writers", *ids)


async def ensure_group():
    """Recreate the consumer group if the free Redis instance restarts."""
    try:
        await state.redis.xgroup_create("traces", "writers", id="0", mkstream=True)
    except redis.exceptions.ResponseError as exc:
        if "BUSYGROUP" not in str(exc):
            raise


async def run_loop():
    """Run the trace consumer using the shared application connections."""
    me = socket.gethostname()
    while True:
        try:
            await ensure_group()
            stale = await state.redis.xautoclaim("traces", "writers", me, 30_000, count=100)
            await save([e for e in stale[1] if e[1]])
            batch = await state.redis.xreadgroup("writers", me, {"traces": ">"}, count=200, block=1000)
            for _, entries in batch or []:
                await save(entries)
        except Exception as exc:
            print("trace worker error:", exc)
            await asyncio.sleep(2)


async def main():
    await common.connect()
    try:
        await run_loop()
    finally:
        await common.close()


if __name__ == "__main__":
    asyncio.run(main())

"""Policy ranking and a Redis-backed circuit breaker shared by all gateway replicas.

closed    -> counts consecutive failures; FAIL_THRESHOLD opens it
open      -> provider skipped for OPEN_SECONDS
half-open -> exactly one probe request; success closes, failure re-opens
"""
import time

from .common import state

FAIL_THRESHOLD = 3
OPEN_SECONDS = 30


async def allow(scope: str) -> bool:
    r = state.redis
    open_until = await r.hget(f"cb:{scope}", "open_until")
    if not open_until:
        return True
    if time.time() < float(open_until):
        return False
    return bool(await r.set(f"cbprobe:{scope}", 1, nx=True, ex=OPEN_SECONDS))


async def success(scope: str):
    await state.redis.delete(f"cb:{scope}", f"cbprobe:{scope}")


async def failure(scope: str):
    r = state.redis
    key = f"cb:{scope}"
    fails = await r.hincrby(key, "fails", 1)
    if fails >= FAIL_THRESHOLD:  # a failed half-open probe lands here too
        await r.hset(key, "open_until", time.time() + OPEN_SECONDS)
        await r.delete(f"cbprobe:{scope}")
    await r.expire(key, 600)


async def record_latency(model_id: str, ms: float):
    old = await state.redis.hget("latency", model_id)
    await state.redis.hset("latency", model_id, ms if old is None else 0.8 * float(old) + 0.2 * ms)


async def rank(models, policy: str, requested: str):
    """Order candidates. A known model name goes first; unknown names follow the policy."""
    if policy == "fastest":
        seen = await state.redis.hgetall("latency")
        ordered = sorted(models, key=lambda m: float(seen.get(m["id"], m["latency_ms"])))
    elif policy in ("quality", "best_quality"):
        ordered = sorted(models, key=lambda m: -m["quality"])
    else:
        ordered = sorted(models, key=lambda m: m["usd_in"] + m["usd_out"])
    pinned = [m for m in ordered if requested in (m["id"], f"{m['provider']}/{m['id']}")]
    ordered = pinned + [m for m in ordered if m not in pinned]
    # Fail over across providers before trying a second model of the same one.
    first, rest, used = [], [], set()
    for m in ordered:
        (rest if m["provider"] in used else first).append(m)
        used.add(m["provider"])
    return first + rest

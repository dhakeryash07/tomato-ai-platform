"""Atomic per-key RPM (sliding window) and per-team monthly budgets."""
import time
import uuid

from .common import state

RPM_LUA = """
local now = tonumber(ARGV[1])
redis.call('ZREMRANGEBYSCORE', KEYS[1], 0, now - 60)
if redis.call('ZCARD', KEYS[1]) >= tonumber(ARGV[2]) then
  local first = redis.call('ZRANGE', KEYS[1], 0, 0, 'WITHSCORES')
  if first[2] then return math.ceil(tonumber(first[2]) + 60 - now) end
  return 60
end
redis.call('ZADD', KEYS[1], now, ARGV[3])
redis.call('EXPIRE', KEYS[1], 61)
return 0
"""

# In-flight requests hold a reservation so concurrency cannot blow through a budget.
RESERVE_LUA = """
local inr = tonumber(redis.call('HGET', KEYS[1], 'inr') or '0')
local tok = tonumber(redis.call('HGET', KEYS[1], 'tok') or '0')
local now = tonumber(ARGV[1])
local all = redis.call('HGETALL', KEYS[2])
for i = 1, #all, 2 do
  local exp, c, t = string.match(all[i+1], '([^|]+)|([^|]+)|([^|]+)')
  if tonumber(exp) < now then redis.call('HDEL', KEYS[2], all[i])
  else inr = inr + tonumber(c); tok = tok + tonumber(t) end
end
if inr >= tonumber(ARGV[2]) then return 'inr' end
if tok >= tonumber(ARGV[3]) then return 'tokens' end
redis.call('HSET', KEYS[2], ARGV[4], (now + 300) .. '|' .. ARGV[5] .. '|' .. ARGV[6])
redis.call('EXPIRE', KEYS[2], 600)
return 'ok'
"""


async def check_rpm(key_hash: str, rpm: int) -> int:
    """0 if allowed, else seconds to wait."""
    return int(await state.redis.eval(RPM_LUA, 1, f"rpm:{key_hash}", time.time(), rpm, str(uuid.uuid4())))


def _month():
    return time.strftime("%Y%m", time.gmtime())


async def _seed(team_id):
    """Rebuild counters from traces if Redis lost them."""
    key = f"spend:{team_id}:{_month()}"
    if await state.redis.hexists(key, "seeded"):
        return key
    row = await state.db.fetchrow(
        """SELECT COALESCE(SUM(cost_inr),0) c, COALESCE(SUM(prompt_tokens+completion_tokens),0) t
           FROM traces WHERE team_id=$1 AND ts >= date_trunc('month', now() AT TIME ZONE 'utc') AT TIME ZONE 'utc'""",
        team_id)
    if await state.redis.hsetnx(key, "seeded", 1):
        await state.redis.hincrbyfloat(key, "inr", float(row["c"]))
        await state.redis.hincrby(key, "tok", int(row["t"]))
        await state.redis.expire(key, 40 * 86400)
    return key


async def reserve(team, request_id, est_inr, est_tokens) -> str:
    key = await _seed(team["team_id"])
    return await state.redis.eval(
        RESERVE_LUA, 2, key, f"resv:{team['team_id']}", time.time(),
        team["budget_inr"], team["budget_tokens"], request_id, est_inr, est_tokens)


async def settle(team_id, request_id, inr, tokens):
    key = f"spend:{team_id}:{_month()}"
    pipe = state.redis.pipeline(transaction=True)
    pipe.hincrbyfloat(key, "inr", inr)
    pipe.hincrby(key, "tok", tokens)
    pipe.hdel(f"resv:{team_id}", request_id)
    await pipe.execute()

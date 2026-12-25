"""Per-team semantic cache with guards against serving a wrong answer.

1. Bucket = team + everything except the last user message (system prompt, history,
   model, sampling params). Only the final question is compared semantically.
2. Numbers, ids and negations in the two questions must match exactly.
3. Never used for tools, tool results, images, PII, high temperature or multiple choices.
"""
import hashlib
import json
import math
import re
import time

from . import providers
from .common import state

MAX_PER_BUCKET = 200
_NEGATIONS = {"not", "no", "never", "without", "cannot", "can't", "don't", "isn't", "won't", "nahi"}


def cacheable(body, had_pii):
    msgs = body["messages"]
    return not (had_pii or body.get("tools") or body.get("functions")
                or (body.get("n") or 1) > 1 or (body.get("temperature") or 0) > 0.5
                or msgs[-1].get("role") != "user" or not isinstance(msgs[-1].get("content"), str)
                or any(m.get("role") == "tool" or m.get("tool_calls") for m in msgs))


def fingerprint(text):
    words = re.findall(r"[\w'-]+", text.lower().replace("’", "'"))
    return sorted(w for w in words if any(c.isdigit() for c in w) or w in _NEGATIONS)


def _bucket(team_id, body, route):
    context = {k: body.get(k) for k in
               ("model", "temperature", "top_p", "max_tokens", "max_completion_tokens",
                "stop", "response_format", "seed")}
    context["history"] = body["messages"][:-1]
    context["route"] = route
    digest = hashlib.sha256(json.dumps(context, sort_keys=True).encode()).hexdigest()
    return f"cache:{team_id}:{digest}"


def cosine(a, b):
    norm = math.sqrt(sum(x * x for x in a)) * math.sqrt(sum(y * y for y in b))
    return sum(x * y for x, y in zip(a, b)) / norm if norm else 0.0


async def lookup(team, body, route):
    """Returns (hit or None, context for store())."""
    key = _bucket(team["team_id"], body, route)
    question = body["messages"][-1]["content"]
    normal = " ".join(question.lower().split())
    entries = [json.loads(x) for x in await state.redis.lrange(key, 0, -1)]
    entries = [e for e in entries if e["exp"] > time.time()]
    for e in entries:
        if e["q"] == normal:
            return e["response"], (key, normal, None, question)
    vec = await providers.embed(question)
    ctx = (key, normal, vec, question)
    if vec is None:
        return None, ctx
    wanted = fingerprint(question)
    best, score = None, team["cache_threshold"]
    for e in entries:
        if e["vec"] and e["fp"] == wanted:
            s = cosine(vec, e["vec"])
            if s >= score:
                best, score = e["response"], s
    return best, ctx


async def store(team, ctx, response):
    key, normal, vec, question = ctx
    entry = {"q": normal, "vec": vec, "fp": fingerprint(question), "response": response,
             "exp": time.time() + team["cache_ttl"]}
    pipe = state.redis.pipeline()
    pipe.lpush(key, json.dumps(entry))
    pipe.ltrim(key, 0, MAX_PER_BUCKET - 1)
    pipe.expire(key, team["cache_ttl"])
    await pipe.execute()

"""Data plane: OpenAI-compatible gateway (the hot path)."""
import asyncio
import json
import random
import re
import time
import uuid
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

from . import cache, common, guardrails, limits, providers, routing
from .common import state

ATTEMPTS_PER_PROVIDER = 2
TRACE_STREAM_MAXLEN = int(__import__("os").getenv("TRACE_STREAM_MAXLEN", "200000"))
_tasks: set = set()
_prompt_cache: dict = {}
_team_cache: dict = {}  # 2 s: revocations and budget edits apply almost at once


@asynccontextmanager
async def lifespan(_):
    await common.connect()
    await common.bootstrap_service_teams()
    yield
    if _tasks:
        await asyncio.wait(_tasks, timeout=5)
    await common.close()


app = FastAPI(title="Tomato AI Gateway", lifespan=lifespan)


def background(coro):
    task = asyncio.create_task(coro)
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


def error(status, message, code, headers=None):
    return JSONResponse({"error": {"message": message, "type": code, "code": code}},
                        status_code=status, headers=headers)


async def authenticate(request):
    auth = request.headers.get("authorization", "")
    if not auth.lower().startswith("bearer "):
        return None
    key_hash = common.hash_key(auth[7:].strip())
    cached = _team_cache.get(key_hash)
    if cached and cached[0] > time.time():
        return cached[1]
    row = await state.db.fetchrow(
        """SELECT k.key_hash, k.rpm, t.id team_id, t.name, t.budget_inr, t.budget_tokens,
                  t.blocked_topics, t.policies, t.cache_threshold, t.cache_ttl, t.experiments
           FROM api_keys k JOIN teams t ON t.id=k.team_id
           WHERE k.key_hash=$1 AND NOT k.revoked""",
        key_hash)
    if not row:
        return None
    team = dict(row)
    for field in ("blocked_topics", "policies", "experiments"):
        team[field] = json.loads(team[field])
    if len(_team_cache) > 10_000:
        _team_cache.clear()
    _team_cache[key_hash] = (time.time() + 2, team)
    return team


async def render_prompt(ref):
    """Registry lookup with a 2 s cache, so promotion applies without a deploy."""
    name, version = ref.get("name"), ref.get("version")
    cached = _prompt_cache.get((name, version))
    if not cached or cached[0] < time.time():
        if version is None:
            row = await state.db.fetchrow("SELECT version, template FROM prompts WHERE name=$1 AND active", name)
        else:
            row = await state.db.fetchrow(
                "SELECT version, template FROM prompts WHERE name=$1 AND version=$2", name, int(version))
        if not row:
            raise ValueError(f"prompt '{name}' not found or has no promoted version")
        cached = (time.time() + 2, row["version"], row["template"])
        _prompt_cache[(name, version)] = cached
    variables = ref.get("variables") or {}

    def fill(match):
        if match.group(1) not in variables:
            raise ValueError(f"missing prompt variable '{match.group(1)}'")
        return str(variables[match.group(1)])

    return re.sub(r"\{\{\s*(\w+)\s*\}\}", fill, cached[2]), cached[1]


async def emit(trace):
    try:
        await state.redis.xadd("traces", {"data": json.dumps(trace)},
                              maxlen=TRACE_STREAM_MAXLEN, approximate=True)
    except Exception as exc:  # tracing must never fail a request
        print("trace dropped:", type(exc).__name__)


class Ctx:
    """Everything about one request that ends up in its trace."""

    def __init__(self, team, route):
        self.started = time.perf_counter()
        self.team = team
        self.id = uuid.uuid4().hex
        self.route = route
        self.provider = self.model = self.variant = None
        self.fallback = self.cache_hit = self.estimated = False
        self.pt = self.ct = 0
        self.cost = 0.0
        self.provider_ms = 0.0
        self.attempts = []
        self.preview = ""
        self.done = False

    def add_usage(self, model, usage, messages, text):
        if usage and usage.get("prompt_tokens") is not None:
            pt = usage["prompt_tokens"]
            # total - prompt also covers reasoning tokens that some providers report separately
            ct = max(usage.get("completion_tokens") or 0, (usage.get("total_tokens") or 0) - pt)
        else:
            pt, ct = len(json.dumps(messages)) // 4, len(text) // 4
            self.estimated = True
        self.pt += pt
        self.ct += ct
        self.cost += providers.cost_inr(model, pt, ct)

    def headers(self):
        h = {"x-tomato-trace-id": self.id, "x-tomato-cache": "hit" if self.cache_hit else "miss",
             "x-tomato-fallback": str(self.fallback).lower()}
        if self.provider:
            h["x-tomato-provider"] = self.provider
            h["x-tomato-model"] = self.model
        return h

    async def finish(self, status, message=""):
        if self.done:
            return
        self.done = True
        total = (time.perf_counter() - self.started) * 1000
        await limits.settle(self.team["team_id"], self.id, self.cost, self.pt + self.ct)
        background(emit({
            "id": self.id, "team_id": self.team["team_id"], "route": self.route,
            "provider": self.provider, "model": self.model, "status": status,
            "prompt_tokens": self.pt, "completion_tokens": self.ct, "cost_inr": self.cost,
            "latency_ms": total, "overhead_ms": max(0.0, total - self.provider_ms),
            "cache_hit": self.cache_hit, "fallback": self.fallback, "estimated": self.estimated,
            "variant": self.variant,
            "detail": {"attempts": self.attempts, "preview": self.preview,
                       "error": guardrails.redact(message)[:300]}}))


async def execute(ctx, ranked, payload, chaos, streaming):
    """Try candidates in order. Returns (model, response) or (model, (first_chunk, iterator))."""
    last = providers.ProviderError(503, "no provider available")
    for index, model in enumerate(ranked):
        name = model["provider"]
        forced = name in chaos
        # Chaos failures trip a team-scoped breaker so test traffic cannot take a provider from others.
        scope = f"chaos:{ctx.team['team_id']}:{name}" if forced else name
        if not await routing.allow(scope):
            ctx.attempts.append({"provider": name, "skipped": "circuit_open"})
            ctx.fallback = True
            continue
        for attempt in range(ATTEMPTS_PER_PROVIDER):
            began = time.perf_counter()
            try:
                if forced:
                    raise providers.ProviderError(503, "chaos: provider forced to fail")
                body = {**payload, "model": model["id"]}
                if streaming:
                    chunks = providers.stream(name, body)
                    try:
                        first = await anext(chunks)
                    except StopAsyncIteration:
                        raise providers.ProviderError(502, "empty stream")
                    result = (first, chunks)
                else:
                    result = await providers.complete(name, body)
                elapsed = (time.perf_counter() - began) * 1000
                ctx.provider_ms += elapsed
                await routing.success(scope)
                await routing.record_latency(model["id"], elapsed)
                ctx.fallback |= index > 0
                ctx.provider, ctx.model = name, model["id"]
                return model, result
            except providers.ProviderError as exc:
                ctx.provider_ms += (time.perf_counter() - began) * 1000
                last = exc
                ctx.attempts.append({"provider": name, "status": exc.status})
                if exc.status not in (400, 404, 422):
                    await routing.failure(scope)
                if not exc.retryable or forced or not await routing.allow(scope):
                    break
                if attempt + 1 < ATTEMPTS_PER_PROVIDER:
                    await asyncio.sleep(0.2 * 2 ** attempt + random.random() * 0.1)
        ctx.fallback = True
    raise last


def sse(obj):
    return f"data: {json.dumps(obj)}\n\n"


def as_stream(response, include_usage):
    """Replay a complete response (cache hit or validated JSON) as SSE."""
    base = {k: response.get(k) for k in ("id", "created", "model")}
    base["object"] = "chat.completion.chunk"
    message = response["choices"][0]["message"]

    async def gen():
        delta = {"role": "assistant", "content": message.get("content")}
        if message.get("tool_calls"):
            delta["tool_calls"] = [{"index": i, **c} for i, c in enumerate(message["tool_calls"])]
        yield sse({**base, "choices": [{"index": 0, "delta": delta, "finish_reason": None}]})
        yield sse({**base, "choices": [{"index": 0, "delta": {},
                                        "finish_reason": response["choices"][0].get("finish_reason", "stop")}]})
        if include_usage:
            yield sse({**base, "choices": [], "usage": response.get("usage")})
        yield "data: [DONE]\n\n"

    return gen()


async def relay(ctx, model, payload, first, chunks, include_usage, cache_ctx):
    usage, text, finish, status, message = None, [], None, 200, ""
    tools = False
    try:
        chunk = first
        while chunk is not None:
            usage = chunk.get("usage") or usage
            for choice in chunk.get("choices") or []:
                delta = choice.get("delta") or {}
                text.append(delta.get("content") or "")
                if delta.get("tool_calls"):
                    tools = True
                    text.append(json.dumps(delta["tool_calls"]))
                finish = choice.get("finish_reason") or finish
            if chunk.get("choices") or include_usage:
                out = chunk if include_usage else {k: v for k, v in chunk.items() if k != "usage"}
                yield sse(out)
            began = time.perf_counter()
            chunk = await anext(chunks, None)
            ctx.provider_ms += (time.perf_counter() - began) * 1000  # not gateway overhead
        yield "data: [DONE]\n\n"
    except providers.ProviderError as exc:
        status, message = 502, str(exc)
        await routing.failure(ctx.provider)
        yield sse({"error": {"message": "upstream stream failed", "type": "upstream_error"}})
    except (asyncio.CancelledError, GeneratorExit):
        status, message = 499, "client disconnected"
        raise
    finally:
        async def wrap_up():
            await chunks.aclose()
            ctx.add_usage(model, usage, payload["messages"], "".join(text))
            if status == 200 and cache_ctx and finish == "stop" and not tools:
                await cache.store(ctx.team, cache_ctx, {
                    "id": "chatcmpl-" + ctx.id, "object": "chat.completion",
                    "created": int(time.time()), "model": model["id"], "usage": usage,
                    "choices": [{"index": 0, "finish_reason": "stop",
                                 "message": {"role": "assistant", "content": "".join(text)}}]})
            await ctx.finish(status, message)
        # Runs as its own task so a client disconnect cannot cancel the accounting.
        background(wrap_up())


@app.post("/v1/chat/completions")
async def chat(request: Request):
    team = await authenticate(request)
    if not team:
        return error(401, "invalid API key", "invalid_api_key")
    try:
        body = await request.json()
        messages = body["messages"]
        assert messages and all(isinstance(m, dict) and m.get("role") for m in messages)
    except Exception:
        return error(400, "body must be JSON with a non-empty 'messages' array", "invalid_request")

    ctx = Ctx(team, request.headers.get("x-tomato-route", "default"))

    wait = await limits.check_rpm(team["key_hash"], team["rpm"])
    if wait:
        await ctx.finish(429, "rate limit")
        return error(429, f"rate limit of {team['rpm']} requests/min exceeded",
                     "rate_limit_exceeded", {"retry-after": str(wait)})

    body = dict(body)
    try:
        if body.get("prompt"):
            template, version = await render_prompt(body.pop("prompt"))
            messages = [{"role": "system", "content": template}] + messages
            ctx.attempts.append({"prompt_version": version})
    except (ValueError, TypeError, AttributeError) as exc:
        await ctx.finish(400, str(exc))
        return error(400, str(exc), "invalid_prompt")

    topic = guardrails.blocked_topic(messages, team["blocked_topics"])
    messages, had_pii = guardrails.redact_messages(messages)
    body["messages"] = messages
    ctx.preview = guardrails.text_of(messages[-1])[:200]
    if topic:
        await ctx.finish(400, "blocked topic")
        return error(400, "this request touches a topic blocked for your team", "blocked_topic")

    requested = str(body.get("model") or "auto")
    exact = request.headers.get("x-tomato-no-fallback") == "1"
    ab = (team["experiments"].get("ab") or {}).get(ctx.route)
    if ab and requested == "auto":
        ctx.variant = "b" if random.random() * 100 < ab.get("split", 50) else "a"
        requested = ab[ctx.variant]
    ranked = await routing.rank(providers.candidates(),
                                team["policies"].get(ctx.route, team["policies"].get("default", "cheapest")),
                                requested)
    if exact:
        ranked = [m for m in ranked if requested in (m["id"], f"{m['provider']}/{m['id']}")]
    if not ranked:
        await ctx.finish(503, "no provider configured")
        return error(503, "no provider configured for this request", "no_provider")

    chaos = set()
    if common.EVAL_HOOKS:
        for item in request.headers.get("x-tomato-chaos", "").split(","):
            if item.strip().startswith("fail-provider="):
                chaos.add(item.strip().split("=", 1)[1])

    streaming = bool(body.get("stream"))
    include_usage = bool((body.get("stream_options") or {}).get("include_usage"))
    fmt = body.get("response_format") or {}
    schema = (fmt.get("json_schema") or {}).get("schema") if fmt.get("type") == "json_schema" else None

    cache_ctx = None
    use_cache = not chaos and request.headers.get("x-tomato-no-cache") != "1"
    if use_cache and cache.cacheable(body, had_pii):
        hit, cache_ctx = await cache.lookup(team, body, ctx.route)
        if hit:
            ctx.cache_hit, ctx.model, ctx.provider = True, hit.get("model"), "cache"
            await ctx.finish(200)
            if streaming:
                return StreamingResponse(as_stream(hit, include_usage), media_type="text/event-stream",
                                         headers=ctx.headers())
            usage = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
            return JSONResponse({**hit, "usage": usage}, headers=ctx.headers())

    est_tokens = len(json.dumps(messages)) // 4 + int(
        body.get("max_completion_tokens") or body.get("max_tokens") or 1024)
    verdict = await limits.reserve(team, ctx.id, providers.cost_inr(ranked[0], 0, est_tokens), est_tokens)
    if verdict != "ok":
        await ctx.finish(429, f"{verdict} budget")
        return error(429, f"monthly {verdict} budget exhausted for team '{team['name']}'", "budget_exceeded")

    payload = {k: v for k, v in body.items() if k not in ("stream", "stream_options", "model")}
    if schema:
        payload.pop("response_format")
        payload["messages"] = [{"role": "system", "content":
                                "Reply with only JSON matching this JSON Schema: " + json.dumps(schema)}] + messages
    try:
        model, result = await execute(ctx, ranked, payload, chaos, streaming and not schema)

        if streaming and not schema:
            first, chunks = result
            return StreamingResponse(
                relay(ctx, model, payload, first, chunks, include_usage, cache_ctx),
                media_type="text/event-stream",
                headers={**ctx.headers(), "cache-control": "no-cache", "x-accel-buffering": "no"})

        message = result["choices"][0]["message"]
        ctx.add_usage(model, result.get("usage"), payload["messages"], message.get("content") or "")

        if schema and not message.get("tool_calls"):
            clean, problem = guardrails.check_json(message.get("content"), schema)
            if problem:  # exactly one repair retry
                ctx.attempts.append({"repair": guardrails.redact(problem)[:200]})
                repair = {**payload, "messages": payload["messages"] + [
                    {"role": "assistant", "content": message.get("content") or ""},
                    {"role": "user", "content": f"That was invalid ({problem}). Return only corrected JSON."}]}
                model, result = await execute(ctx, ranked, repair, chaos, False)
                message = result["choices"][0]["message"]
                ctx.add_usage(model, result.get("usage"), repair["messages"], message.get("content") or "")
                clean, problem = guardrails.check_json(message.get("content"), schema)
            if problem:
                await ctx.finish(422, problem)
                return error(422, f"model output failed schema validation: {problem}",
                             "schema_validation_failed", ctx.headers())
            message["content"] = clean
    except providers.ProviderError as exc:
        status = exc.status if exc.status in (400, 404, 422, 429) else 502
        await ctx.finish(status, str(exc))
        return error(status, "all providers failed", "upstream_error", ctx.headers())
    except BaseException:
        await ctx.finish(500, "internal error")
        raise

    result["usage"] = {"prompt_tokens": ctx.pt, "completion_tokens": ctx.ct, "total_tokens": ctx.pt + ctx.ct}
    if cache_ctx and result["choices"][0].get("finish_reason") == "stop" and not message.get("tool_calls"):
        await cache.store(team, cache_ctx, result)

    shadow = team["experiments"].get("shadow")
    if shadow and random.random() * 100 < shadow.get("percent", 10):
        background(state.redis.xadd("shadow", {"data": json.dumps({
            "team_id": team["team_id"], "model": shadow["model"], "primary_model": ctx.model,
            "payload": payload, "primary_text": message.get("content") or "",
            "primary_cost": ctx.cost, "primary_latency": ctx.provider_ms})}, maxlen=1000))

    headers = {**ctx.headers(), "x-tomato-cost-inr": f"{ctx.cost:.6f}"}
    await ctx.finish(200)
    if streaming:
        return StreamingResponse(as_stream(result, include_usage), media_type="text/event-stream", headers=headers)
    return JSONResponse(result, headers=headers)


@app.get("/v1/models")
async def models():
    return {"object": "list", "data": [{"id": m["id"], "object": "model", "owned_by": m["provider"]}
                                       for m in providers.candidates()]}


@app.get("/healthz")
async def healthz():
    await state.redis.ping()
    await state.db.fetchval("SELECT 1")
    return {"ok": True}


if common.EVAL_HOOKS:
    @app.post("/api/eval/team")
    async def eval_team(request: Request):
        try:
            body = json.loads(await request.body() or b"{}")
            rpm = int(body["rpm"]) if body.get("rpm") is not None else 60
            budget = float(body["budget_inr"]) if body.get("budget_inr") is not None else 100.0
            topics = list(body.get("blocked_topics") or [])
        except (ValueError, TypeError, AttributeError):
            return error(400, "invalid body", "invalid_request")
        _, key = await common.create_team(f"eval-{uuid.uuid4().hex[:8]}", rpm=rpm,
                                          budget_inr=budget, blocked_topics=topics)
        return {"api_key": key}

    @app.get("/api/eval/providers")
    async def eval_providers():
        return {"providers": providers.enabled_providers()}

# Tomato AI Platform

An OpenAI-compatible LLM gateway with routing, fallbacks, semantic cache, guardrails, budgets, prompt registry, evals, tracing, and a refund agent that runs on it.

## Run

```bash
cp .env.example .env      # add GROQ_API_KEY, GEMINI_API_KEY and long random tokens
docker compose up --build -d
```

No API keys? Set `MOCK_PROVIDERS=1`.

| Service | URL |
|---|---|
| Gateway | http://localhost:8000 |
| Admin UI and dashboard | http://localhost:8001 (paste `ADMIN_TOKEN`) |
| Refund agent | http://localhost:8002 (paste `ADMIN_TOKEN`) |

```bash
KEY=$(curl -s -X POST localhost:8000/api/eval/team -d '{}' | python3 -c 'import sys,json;print(json.load(sys.stdin)["api_key"])')
curl localhost:8000/v1/chat/completions -H "Authorization: Bearer $KEY" \
  -H "Content-Type: application/json" -H "X-Tomato-Chaos: fail-provider=groq" \
  -d '{"model":"auto","stream":true,"messages":[{"role":"user","content":"hello"}]}'
```

### Deploy
On any Linux VM with Docker: clone, fill `.env`, run compose, and put HTTPS (for example Caddy) in front of ports 8000, 8001 and 8002. Postgres and Redis are not published. `EVAL_HOOKS=1` exposes unauthenticated team creation and chaos, so set it to `0` after grading.

Models and prices live in `config/providers.json`. Check prices against each provider's price page before relying on ₹ figures.

## Architecture

```
client / agent ──► gateway ──► Groq | Gemini
                    │  │
          Redis ◄───┘  └─XADD─► Redis Streams ─► trace-worker ─► Postgres
 (limits, budgets, cache, breaker)        └────► eval-runner (shadow, evals) ─► gateway
 control plane (admin API + UI) ─► Postgres
```

**Where the hot path ends:** auth (2 s cache) → rate limit → prompt render → topic check → PII redaction → cache → budget reservation → provider → settle. Trace and shadow writes are fire-and-forget to Redis; Postgres inserts happen in `trace-worker`.

## Behaviour

**Routing.** `model` can be a known id (tried first) or anything else (team policy). Policies are `cheapest`, `fastest` (moving average of observed latency) and `quality`, set per route; pick the route with the `X-Tomato-Route` header. Other providers are tried before a second model of the same provider.

**Fallback and circuit breaker.** 429, 408 and 5xx are retried twice with jittered backoff, then the next candidate is used. Three consecutive failures open a provider's breaker for 30 s. It then lets one probe through: success closes it, failure re-opens it. State is in Redis, shared by all replicas. Chaos failures use a per-team breaker so tests cannot affect other teams. Streams fail over only before the first chunk.

**Budgets.** Monthly (UTC), per team. In-flight requests hold an atomic reservation. A request is admitted while spend plus reservations is below the limit, so one request can overshoot it. Usage comes from provider token counts; if a stream is cut before usage arrives it is estimated and the trace is marked `estimated`.

**Cache safety.** Buckets are per team and per exact context (system prompt, history, model, parameters); only the last question is compared. Similarity must pass the team threshold (default 0.95), and numbers, ids and negation words must match exactly. Requests with tools, tool results, PII, temperature above 0.5 or a chaos header are never served from cache. Without embeddings, only exact matches hit. Semantic matching can still be wrong: raise the threshold to 1 to make it effectively exact.

**Guardrails.** Email, phone, Aadhaar and PAN (including Devanagari digits) are replaced before the provider, cache and traces. Blocked topics are whole-word keyword matches. `json_schema` output is validated with one repair attempt, then returns 422; such responses are buffered before streaming.

**Prompts.** Send `"prompt": {"name": "support", "variables": {...}}` in a chat request. The promoted version applies within 2 s.

**Evals.** Accuracy means the expected string appears in the output. Latency and cost are reported per version and model.

**Shadow and A/B.** Set a team's `experiments`, e.g. `{"shadow":{"model":"gemini-3.8-flash","percent":10},"ab":{"default":{"a":"openai/gpt-oss-20b","b":"openai/gpt-oss-120b","split":50}}}`. Shadow applies to non-streaming (and schema-validated) requests, and its cost is billed to the platform team.

**MCP.** `ADMIN_TOKEN=... CONTROL_URL=http://localhost:8001 python -m tomato.mcp_server` (stdio). Tools: `spend_by_team`, `platform_health`, both over the last N hours.

## Tests

```bash
pytest                                           # unit and adapter tests
MOCK_PROVIDERS=1 docker compose up -d --build    # also set MOCK_PROVIDERS=1 in .env
python tests/e2e.py
```

## Load test

`MOCK_PROVIDERS=1 MOCK_LATENCY_MS=500 python loadtest.py` with the stack started using the same values: 50 concurrent streams, 500 requests, 0 errors. Measured on a 2-core sandbox with the load generator on the same machine, without Docker:

| Measurement | p50 | p95 |
|---|---|---|
| Client-side overhead, 4 gateway workers, 500 ms mock | 18.5 ms | 81 ms |
| Client-side overhead, 2 workers, 2000 ms mock | 20.8 ms | 65 ms |
| Gateway-recorded overhead (provider wait excluded) | 11 ms | 27 ms |

The gateway's own measurement meets the 50 ms target; the client-side one does not on this hardware. Re-run on the deployment VM and update this table.

## What breaks first at 10x

1. Gateway CPU: add workers and replicas (state is in Redis and Postgres).
2. The single Redis: split limits, cache and streams. The trace stream is capped, so a long worker outage drops the oldest traces.
3. Semantic cache scan (up to 200 entries per bucket, in Python): move to a vector index.
4. Postgres trace inserts and percentile queries: partition by day or move to ClickHouse.
5. Provider rate limits: add keys and providers.

## Known limits

Eval and shadow runners are single-consumer. A shadow job in progress is lost on restart, as is an eval left in `running`. Admin auth is a single shared token.

# Architecture

## Diagram

```mermaid
flowchart LR
  C[Clients / refund agent] --> G[Gateway]
  G --> P[OpenRouter free router / Gemini]
  G <--> R[(Redis: limits, budgets, cache, breaker, streams)]
  G --> DB[(Postgres)]
  A[Control plane + UI] --> DB
  A --> R
  R --> W[Trace worker] --> DB
  R --> E[Eval runner] --> DB
  E --> G
```

With Docker Compose each service runs in its own container. For a small Render hobby deployment, `tomato/allinone.py` mounts the gateway, control API/UI, and refund agent into one ASGI process and runs the trace, evaluation, and shadow loops as supervised background tasks. The MCP component remains a stdio client/server command (`python -m tomato.mcp_server`) and is not exposed as an HTTP service.

## Hot path
auth (2 s cache) → rate limit → prompt render → topic check → PII redaction → cache → budget reservation → provider → settle.

The hot path ends at settle. The trace is pushed to a Redis stream without waiting, and the trace worker writes it to Postgres later.

## Data model

| Table | Key fields |
|---|---|
| `teams` | name, monthly ₹ and token budgets, blocked topics, policies, cache threshold and TTL, experiments |
| `api_keys` | SHA-256 hash of the key, team, requests per minute, revoked |
| `prompts` | name, version, template, active |
| `traces` | team, route, provider, model, status, tokens, ₹, latency, overhead, cache hit, fallback |
| `eval_runs` | status, spec (prompt, versions, models, cases), results |
| `shadow_results` | primary and candidate model, latency, cost, similarity |

## Circuit breaker
- **Closed:** consecutive failures are counted.
- **Open:** after 3, the provider is skipped for 30 s.
- **Half-open:** one probe is allowed. Success closes it, failure re-opens it.

429, 408 and 5xx get one retry with jittered backoff before moving to the next candidate. Streams fail over only before the first chunk. Chaos failures use a per-team breaker so tests do not affect other teams.

## Not serving a wrong cached answer
- Separate per team, system prompt, history, model and parameters.
- Only the last question is compared, with a default threshold of 0.95.
- Numbers, ids and negation words must match exactly.
- Skipped for tools, PII, temperature above 0.5 and chaos requests.

It can still be wrong for questions that differ in one meaningful word. A threshold of 1 makes it effectively exact.

## Trade-offs

| Choice | Gain | Cost |
|---|---|---|
| Cache scan in Redis instead of a vector database | One less service, strict buckets | Linear scan, 200 entries per bucket |
| Postgres for traces | Simple | Slower analytics at high volume |
| Redis streams as the queue | Already present | Traces lost if Redis is lost before the write |
| Budget admits while spend is below the limit | Small budgets still work | One request can overshoot |
| Keyword topic filter | Fast, predictable | Misses paraphrases |
| One admin token | Simple | No roles or audit log |

## What breaks first at 10x
1. Gateway CPU: add workers and replicas.
2. The single Redis: split cache, limits and streams.
3. The cache scan: move to a vector index.
4. Trace inserts and percentile queries: partition or use ClickHouse.
5. Provider rate limits: more keys and providers.

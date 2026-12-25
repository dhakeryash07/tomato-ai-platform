# Tomato AI Platform

An OpenAI-compatible LLM gateway with routing, fallbacks, semantic cache, guardrails, budgets, prompt registry, evals, tracing and a refund agent that runs on it.

Design details: [ARCHITECTURE.md](ARCHITECTURE.md)

## Run on localhost

### 1. Install
- [Docker Desktop](https://www.docker.com/products/docker-desktop/) (open it and wait until the engine is running)
- [Git](https://git-scm.com/downloads)

### 2. Get the code
```bash
git clone https://github.com/dhakeryash07/tomato-ai-platform.git
cd tomato-ai-platform
```

### 3. Create `.env`
Windows CMD:
```
copy .env.example .env
notepad .env
```
Mac or Linux:
```bash
cp .env.example .env
nano .env
```

| Variable | What to put |
|---|---|
| `OPENROUTER_API_KEY` | from https://openrouter.ai/keys (use `openrouter/free`) |
| `GEMINI_API_KEY` | from https://aistudio.google.com/apikey |
| `ADMIN_TOKEN` | your own password for the dashboard and agent |
| `PLATFORM_KEY`, `AGENT_KEY` | any long random strings |
| `EVAL_HOOKS` | `1` enables local test endpoints and chaos testing; keep `0` on public deployments |
| `MOCK_PROVIDERS` | `0` for real models, `1` to run without API keys |

### 4. Start
```bash
docker compose up --build -d
docker compose ps
```
The first build takes a few minutes. All seven containers should be running.

### 5. Open

| What | URL | Login |
|---|---|---|
| Health check | http://localhost:8000/healthz | none |
| Admin UI and dashboard | http://localhost:8001 | `ADMIN_TOKEN` |
| Refund agent | http://localhost:8002 | `ADMIN_TOKEN` |

`http://localhost:8000/` shows "Not Found". It is an API.

### 6. Send a request
Create a test key:
```bash
curl -X POST http://localhost:8000/api/eval/team
```
Use the returned `api_key` in place of `YOUR_KEY`.

Windows CMD:
```
curl http://localhost:8000/v1/chat/completions -H "Authorization: Bearer YOUR_KEY" -H "Content-Type: application/json" -d "{\"model\":\"auto\",\"messages\":[{\"role\":\"user\",\"content\":\"hello\"}]}"
```
Mac or Linux:
```bash
curl http://localhost:8000/v1/chat/completions -H "Authorization: Bearer YOUR_KEY" \
  -H "Content-Type: application/json" \
  -d '{"model":"auto","messages":[{"role":"user","content":"hello"}]}'
```
Add `"stream": true` to stream. Add the header `X-Tomato-Chaos: fail-provider=openrouter` to force a fallback.

### 7. Stop
```bash
docker compose down        # keeps data
docker compose down -v     # deletes data
```

### Problems

| Problem | Fix |
|---|---|
| `docker` is not recognised | Install Docker Desktop and open a new terminal |
| Cannot connect to the Docker daemon | Start Docker Desktop |
| Port already in use | Stop the other program using 8000, 8001 or 8002 |
| `all providers failed` | Check the API keys and the model names in `config/providers.json` |
| A service keeps restarting | `docker compose logs gateway` (or the service name) |
| Changed `.env` | `docker compose up -d` again |

## Tests
For the local end-to-end test only, set `MOCK_PROVIDERS=1` and `EVAL_HOOKS=1` in `.env`, run `docker compose up -d`, then:
```bash
docker compose exec gateway python -m pytest -q -p no:cacheprovider
docker compose exec -e CONTROL_URL=http://control:8001 -e AGENT_URL=http://agent:8002 gateway python tests/e2e.py
```

## Deploy on Render + Neon (hobby setup)

The Render Blueprint in `render.yaml` creates one free web service and one free Redis-compatible Key Value instance (25 MB, in-memory). `tomato/allinone.py` serves the Gateway (`/v1`), admin UI/control API (`/` and `/api`), and refund agent (`/agent`) in one ASGI process. It also supervises the trace, evaluation, and shadow worker loops in that process. The MCP tool remains a stdio process and can be launched by an MCP host with `ADMIN_TOKEN` and `CONTROL_URL` set.

1. Create a Neon PostgreSQL project in Singapore and copy its direct (non-pooled) connection string into Render as `DATABASE_URL`. The app creates/updates its tables from `db/schema.sql` during startup.
2. Create an OpenRouter key and use the `openrouter/free` model router. This router only selects free variants; its free tier is rate-limited and model availability can vary.
3. Create a Gemini API key. Gemini is also used for embeddings and is a fallback chat provider. Keep the Google project on the Free Tier and do not attach billing if you require a hard no-charge boundary; otherwise Gemini fallback calls may be billable.
4. In Render choose **New → Blueprint**, select this repository, and provide `DATABASE_URL`, `OPENROUTER_API_KEY`, and `GEMINI_API_KEY` when prompted. Render generates `ADMIN_TOKEN`, `PLATFORM_KEY`, and `AGENT_KEY`.
5. After deployment, copy `ADMIN_TOKEN` from the service's Environment page. Open `/` for the admin dashboard and `/agent/` for the refund demo. The public API health endpoint is `/healthz`; `/livez` is a liveness-only endpoint.

This is a free-tier hobby/demo topology, not production-grade hosting. Render free web services sleep after 15 minutes without inbound traffic; free Key Value is in-memory and loses all Redis data on restart. Background loops therefore pause when the web service sleeps, and queued traces/shadow jobs can be lost if Redis restarts. Render free web services also have a monthly 750 instance-hour allowance. For reliable always-on operation, use paid compute and persistent Redis. See [Render free-instance limitations](https://render.com/docs/free).

The OpenRouter free model router may return different free models over time. The Gemini provider is a fallback and may incur charges if the Google project has billing enabled or is not restricted to free-tier usage.

## Using the platform

- **Routing:** `"model":"auto"` follows the team policy (`cheapest`, `fastest`, `quality`). `X-Tomato-Route` selects a per-route policy.
- **Teams, keys, budgets, policies, prompts, evals:** use **Admin action** in the dashboard.
- **Prompts:** send `"prompt":{"name":"support","variables":{...}}` in a chat request.
- **Shadow and A/B:** set a team's `experiments`, e.g. `{"shadow":{"model":"gemini-3.5-flash-lite","percent":10},"ab":{"default":{"a":"openrouter/free","b":"gemini-3.5-flash-lite","split":50}}}`.
- **MCP:** `python -m tomato.mcp_server` with `ADMIN_TOKEN` and `CONTROL_URL` set.

## Feature status

| Item | Status |
|---|---|
| M1 Gateway, streaming, tool calls | Done |
| M2 Routing, fallback, circuit breaker | Done |
| M3 Budgets and rate limits | Done |
| M4 Semantic cache | Done; threshold not tuned on real embeddings |
| M5 Guardrails | Done; blocked topics are keyword based |
| M6 Prompt registry and evals | Done; accuracy is substring match |
| M7 Traces and dashboard | Done |
| M8 Refund agent | Done, mock orders database |
| G1 Admin UI | Done (basic, form as JSON) |
| G2 Load test | Partial, see below |
| G3 Shadow traffic | Done for non-streaming requests |
| Bonus: MCP, A/B | Done |
| Bonus: Hindi PII | Partial: numbers in Devanagari digits only |

Automated tests use mock providers.

## Load test
`python loadtest.py` against a stack started with `MOCK_PROVIDERS=1` and the same `MOCK_LATENCY_MS`. 50 concurrent streams, 500 requests, 0 errors, on a 2-core sandbox without Docker, load generator on the same machine:

| Overhead (provider time excluded) | p50 | p95 |
|---|---|---|
| Gateway-recorded | 11 ms | 27 ms |
| Client-side, 4 workers, 500 ms mock | 18.5 ms | 81 ms |
| Client-side, 2 workers, 2000 ms mock | 20.8 ms | 65 ms |

The 50 ms target is met by the gateway's own measurement, not the client-side one. These runs do not represent free hosting.

## AI usage log

| Tool | Used for |
|---|---|
| Claude (Anthropic) | Generated the architecture, code, tests, deployment files and documentation |

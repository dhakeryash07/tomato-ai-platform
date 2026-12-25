# Tomato AI Platform — Render deployment

This repository includes a Render Blueprint for a low-cost hobby/demo deployment.

## What the Blueprint creates

- `tomato-ai-platform`: one Python web service that serves the Gateway, admin UI/control API, and refund agent, and runs the trace/evaluation/shadow loops in the same process.
- `tomato-redis`: a free Render Key Value instance.
- Neon remains the PostgreSQL provider; the Blueprint asks for its connection string.

The stdio MCP tool (`python -m tomato.mcp_server`) remains a separate command for an MCP host; it is not a public HTTP endpoint.

## Before pushing

1. Extract the updated project files over your existing local repository.
2. Delete the tracked local Redis snapshot `dump.rdb`. It is runtime data, not source code.
3. From the repository root, run:

```cmd
git add -A
git commit -m "Prepare Render deployment with OpenRouter"
git push origin main
```

## Render Blueprint setup

1. In Render, choose **New → Blueprint** and select this GitHub repository and the `main` branch.
2. The Blueprint creates the web service and Redis Key Value service in Singapore.
3. When prompted, provide these three secret values:
   - `DATABASE_URL`: the direct Neon PostgreSQL connection string (the app removes Neon’s `channel_binding` URL option for asyncpg compatibility).
   - `OPENROUTER_API_KEY`: the OpenRouter key. The app requests `openrouter/free`, which routes only to free model variants.
   - `GEMINI_API_KEY`: the Google AI Studio key. Gemini is configured as a fallback chat provider and for embeddings.
4. Render generates `ADMIN_TOKEN`, `PLATFORM_KEY`, and `AGENT_KEY` automatically. Redis URL is linked automatically from `tomato-redis`.
5. Deploy. The app runs `db/schema.sql` at startup; do not manually run it in Neon SQL Editor unless you prefer to initialize the schema yourself.

## After deployment

- Admin dashboard: `https://YOUR-SERVICE.onrender.com/`
- Refund agent: `https://YOUR-SERVICE.onrender.com/agent/`
- API health: `https://YOUR-SERVICE.onrender.com/healthz`
- Liveness: `https://YOUR-SERVICE.onrender.com/livez`

Copy `ADMIN_TOKEN` from the Render service's Environment page and use it to sign in to the dashboard and refund agent.

## Cost and reliability notes

- OpenRouter `openrouter/free` uses free model variants and is subject to free-tier rate limits and model availability.
- Gemini is a fallback provider and may be billable if Google Cloud billing is enabled. Keep the Google project on an eligible Free Tier and do not attach billing if you require a no-charge boundary. Free-tier eligibility and quotas are controlled by Google.
- Render Free web services sleep after 15 minutes without inbound traffic. Free Key Value is 25 MB and in-memory only; Redis data can disappear on restart. The trace/evaluation/shadow loops run only while the web service is active. This is suitable for a demo, not production reliability.
- For a demo that should stay awake, an uptime monitor can request `/livez` every five minutes. One continuously running free web service uses almost all of Render's 750 monthly free instance hours.
- For production, use paid always-on compute and persistent Redis, with backups and monitoring.

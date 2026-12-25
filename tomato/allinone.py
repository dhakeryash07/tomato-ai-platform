"""Single-process ASGI deployment for hobby hosting.

The Docker Compose setup remains the preferred local/multi-container topology.
This module shares one DB/Redis pool between the gateway, control plane, refund
agent, trace consumer, and evaluation/shadow workers.
"""
import asyncio
import logging
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI
from fastapi.responses import JSONResponse, RedirectResponse

from . import agent, control, eval_runner, gateway, trace_worker
from . import common

log = logging.getLogger("tomato.allinone")


async def _supervise(name, factory):
    """Restart a background loop after transient failures, but honor shutdown."""
    while True:
        try:
            await factory()
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("%s worker stopped; retrying in 3 seconds", name)
            await asyncio.sleep(3)


@asynccontextmanager
async def lifespan(app):
    await common.connect()
    await common.bootstrap_service_teams()
    app.state.worker_client = httpx.AsyncClient(timeout=90)
    tasks = [
        asyncio.create_task(_supervise("trace", trace_worker.run_loop), name="tomato-trace-worker"),
        asyncio.create_task(_supervise(
            "eval", lambda: eval_runner.run_eval_loop(app.state.worker_client)),
            name="tomato-eval-worker"),
        asyncio.create_task(_supervise(
            "shadow", lambda: eval_runner.run_shadow_loop(app.state.worker_client)),
            name="tomato-shadow-worker"),
    ]
    app.state.worker_tasks = tasks
    try:
        yield
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await app.state.worker_client.aclose()
        if gateway._tasks:
            _, pending = await asyncio.wait(gateway._tasks, timeout=5)
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
        await common.close()


app = FastAPI(
    title="Tomato AI Platform",
    lifespan=lifespan,
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)

# Gateway routes remain at /v1, /healthz and /api/eval/*.
app.include_router(gateway.app.router)

# The control-plane API is merged at /api/*; its admin UI is the platform root.
app.include_router(control.api)
app.add_api_route("/", control.ui, methods=["GET"], name="admin_ui")

# Keep the refund agent together with the platform at /agent and /agent/refund.
app.include_router(agent.app.router, prefix="/agent")


@app.get("/agent", include_in_schema=False)
async def agent_redirect():
    return RedirectResponse(url="/agent/")


@app.get("/livez", include_in_schema=False)
async def livez():
    """Liveness only; does not depend on DB/Redis availability."""
    return JSONResponse({"ok": True})

"""Background jobs: eval runs (prompt versions x models) and shadow traffic. All calls go via the gateway."""
import asyncio
import json
import os
import time
from difflib import SequenceMatcher

import httpx

from . import common
from .common import state

GATEWAY = os.getenv("GATEWAY_URL", "http://localhost:8000")


async def call(client, body):
    """Returns (ok, text, latency_ms, cost_inr)."""
    began = time.perf_counter()
    try:
        r = await client.post(f"{GATEWAY}/v1/chat/completions", json=body, headers={
            "Authorization": f"Bearer {os.environ['PLATFORM_KEY']}",
            "x-tomato-no-cache": "1", "x-tomato-no-fallback": "1"})
        ms = (time.perf_counter() - began) * 1000
        if r.status_code != 200:
            return False, r.text[:200], ms, 0.0
        return True, r.json()["choices"][0]["message"].get("content") or "", ms, float(
            r.headers.get("x-tomato-cost-inr", 0))
    except (httpx.HTTPError, KeyError, ValueError) as exc:
        return False, type(exc).__name__, (time.perf_counter() - began) * 1000, 0.0


async def run_eval(client, spec):
    """spec: {prompt, versions[], models[], cases[{variables, input, expected}]}"""
    results = []
    for version in spec["versions"]:
        for model in spec["models"]:
            cases = []
            for case in spec["cases"]:
                ok, text, ms, cost = await call(client, {
                    "model": model, "temperature": 0,
                    "prompt": {"name": spec["prompt"], "version": version,
                               "variables": case.get("variables", {})},
                    "messages": [{"role": "user", "content": case["input"]}]})
                cases.append({"ok": ok, "output": text[:300], "latency_ms": ms, "cost_inr": cost,
                              "passed": ok and case["expected"].lower() in text.lower()})
            n = len(cases) or 1
            results.append({"version": version, "model": model,
                            "accuracy": sum(c["passed"] for c in cases) / n,
                            "errors": sum(not c["ok"] for c in cases),
                            "avg_latency_ms": sum(c["latency_ms"] for c in cases) / n,
                            "cost_inr": sum(c["cost_inr"] for c in cases), "cases": cases})
    return results


async def eval_loop(client):
    while True:
        row = await state.db.fetchrow(
            """UPDATE eval_runs SET status='running' WHERE id=(SELECT id FROM eval_runs WHERE status='queued'
               ORDER BY id FOR UPDATE SKIP LOCKED LIMIT 1) RETURNING id, spec""")
        if not row:
            await asyncio.sleep(2)
            continue
        try:
            results = await run_eval(client, json.loads(row["spec"]))
            await state.db.execute("UPDATE eval_runs SET status='done', results=$2 WHERE id=$1",
                                   row["id"], json.dumps(results))
        except Exception as exc:
            await state.db.execute("UPDATE eval_runs SET status='failed', error=$2 WHERE id=$1",
                                   row["id"], str(exc)[:500])


async def shadow_loop(client):
    last = "$"
    while True:
        batch = await state.redis.xread({"shadow": last}, count=1, block=2000)
        for _, entries in batch or []:
            for last, fields in entries:
                job = json.loads(fields["data"])
                ok, text, ms, cost = await call(client, {**job["payload"], "model": job["model"]})
                await state.db.execute(
                    """INSERT INTO shadow_results(team_id, primary_model, shadow_model, primary_latency_ms,
                       shadow_latency_ms, primary_cost_inr, shadow_cost_inr, similarity, shadow_ok)
                       VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9)""",
                    job["team_id"], job["primary_model"], job["model"], job["primary_latency"], ms,
                    job["primary_cost"], cost,
                    SequenceMatcher(None, job["primary_text"], text).ratio() if ok else 0.0, ok)


async def run_eval_loop(client):
    """Run evaluation jobs using the shared application connections."""
    await eval_loop(client)


async def run_shadow_loop(client):
    """Run shadow jobs using the shared application connections."""
    await shadow_loop(client)


async def main():
    await common.connect()
    try:
        await common.bootstrap_service_teams()
        async with httpx.AsyncClient(timeout=90) as client:
            await asyncio.gather(eval_loop(client), shadow_loop(client))
    finally:
        await common.close()


if __name__ == "__main__":
    asyncio.run(main())

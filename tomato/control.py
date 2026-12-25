"""Control plane: admin API + UI, prompt registry, eval runs, dashboard."""
import hmac
import json
from contextlib import asynccontextmanager
from typing import Literal

from fastapi import APIRouter, Depends, FastAPI, Header, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from . import common
from .common import state


@asynccontextmanager
async def lifespan(_):
    await common.connect()
    await common.bootstrap_service_teams()
    yield
    await common.close()


def admin(authorization: str = Header("")):
    if not common.ADMIN_TOKEN or not hmac.compare_digest(authorization, f"Bearer {common.ADMIN_TOKEN}"):
        raise HTTPException(401, "admin token required")


app = FastAPI(title="Tomato AI Control Plane", lifespan=lifespan)
api = APIRouter(prefix="/api", dependencies=[Depends(admin)])

Policy = Literal["cheapest", "fastest", "quality"]


class Team(BaseModel):
    name: str = Field(min_length=1)
    rpm: int = Field(60, ge=0)
    budget_inr: float = Field(1000, ge=0)
    budget_tokens: int = Field(5_000_000, ge=0)
    blocked_topics: list[str] = []


class TeamUpdate(BaseModel):
    budget_inr: float | None = Field(None, ge=0)
    budget_tokens: int | None = Field(None, ge=0)
    blocked_topics: list[str] | None = None
    policies: dict[str, Policy] | None = None
    cache_threshold: float | None = Field(None, ge=0.8, le=1)
    cache_ttl: int | None = Field(None, ge=1)
    experiments: dict | None = None


class Prompt(BaseModel):
    name: str = Field(min_length=1)
    template: str = Field(min_length=1)


class Case(BaseModel):
    input: str
    expected: str
    variables: dict = {}


class Eval(BaseModel):
    prompt: str
    versions: list[int] = Field(min_length=1)
    models: list[str] = Field(min_length=1)
    cases: list[Case] = Field(min_length=1, max_length=200)


def rows(records):
    out = []
    for r in records:
        d = dict(r)
        for k in ("blocked_topics", "policies", "experiments", "spec", "results", "detail"):
            if isinstance(d.get(k), str):
                d[k] = json.loads(d[k])
        out.append(d)
    return out


@api.get("/teams")
async def teams():
    return rows(await state.db.fetch("SELECT * FROM teams ORDER BY id DESC LIMIT 200"))


@api.post("/teams")
async def new_team(t: Team):
    if await state.db.fetchval("SELECT 1 FROM teams WHERE name=$1", t.name):
        raise HTTPException(409, "team exists")
    team_id, key = await common.create_team(t.name, t.rpm, t.budget_inr, t.budget_tokens, t.blocked_topics)
    return {"id": team_id, "api_key": key}


@api.patch("/teams/{team_id}")
async def update_team(team_id: int, u: TeamUpdate):
    changes = u.model_dump(exclude_none=True)
    if not changes:
        raise HTTPException(400, "nothing to update")
    columns = ", ".join(f"{k}=${i + 2}" for i, k in enumerate(changes))  # names come from the model
    values = [json.dumps(v) if isinstance(v, (dict, list)) else v for v in changes.values()]
    if not await state.db.fetchval(f"UPDATE teams SET {columns} WHERE id=$1 RETURNING id", team_id, *values):
        raise HTTPException(404, "no such team")
    return {"ok": True}


@api.post("/teams/{team_id}/keys")
async def new_key(team_id: int, rpm: int = 60):
    name = await state.db.fetchval("SELECT name FROM teams WHERE id=$1", team_id)
    if not name:
        raise HTTPException(404, "no such team")
    return {"api_key": (await common.create_team(name, rpm=rpm, budget_inr=0))[1]}


@api.delete("/teams/{team_id}/keys")
async def revoke_keys(team_id: int):
    await state.db.execute("UPDATE api_keys SET revoked=TRUE WHERE team_id=$1", team_id)
    return {"ok": True}


@api.get("/prompts")
async def prompts():
    return rows(await state.db.fetch("SELECT * FROM prompts ORDER BY name, version"))


@api.post("/prompts")
async def new_prompt(p: Prompt):
    async with state.db.acquire() as con, con.transaction():
        await con.execute("SELECT pg_advisory_xact_lock(hashtext($1))", p.name)
        version = await con.fetchval("SELECT COALESCE(MAX(version),0)+1 FROM prompts WHERE name=$1", p.name)
        await con.execute("INSERT INTO prompts(name, version, template) VALUES($1,$2,$3)",
                          p.name, version, p.template)
    return {"name": p.name, "version": version}


@api.post("/prompts/{name}/promote/{version}")
async def promote(name: str, version: int):
    async with state.db.acquire() as con, con.transaction():
        if not await con.fetchval("SELECT 1 FROM prompts WHERE name=$1 AND version=$2", name, version):
            raise HTTPException(404, "no such prompt version")
        await con.execute("UPDATE prompts SET active=(version=$2) WHERE name=$1", name, version)
    return {"ok": True}


@api.post("/evals")
async def new_eval(e: Eval):
    run_id = await state.db.fetchval("INSERT INTO eval_runs(spec) VALUES($1) RETURNING id", e.model_dump_json())
    return {"id": run_id}


@api.get("/evals")
async def evals():
    return rows(await state.db.fetch("SELECT * FROM eval_runs ORDER BY id DESC LIMIT 20"))


@api.get("/dashboard")
async def dashboard(hours: int = 24):
    since = "ts > now() - make_interval(hours => $1)"
    summary = await state.db.fetchrow(f"""
        SELECT COUNT(*) requests,
          percentile_cont(0.5) WITHIN GROUP (ORDER BY latency_ms) p50_ms,
          percentile_cont(0.95) WITHIN GROUP (ORDER BY latency_ms) p95_ms,
          percentile_cont(0.95) WITHIN GROUP (ORDER BY overhead_ms) overhead_p95_ms,
          AVG((status >= 500)::int) error_rate,
          AVG((status >= 400)::int) rejected_or_failed_rate,
          AVG(cache_hit::int) FILTER (WHERE status = 200) cache_hit_rate,
          AVG(fallback::int) fallback_rate
        FROM traces WHERE {since}""", hours)
    spend = await state.db.fetch(f"""
        SELECT t.name team, COUNT(*) requests, SUM(cost_inr) cost_inr,
               SUM(prompt_tokens+completion_tokens) tokens
        FROM traces r JOIN teams t ON t.id=r.team_id WHERE {since}
        GROUP BY t.name ORDER BY cost_inr DESC""", hours)
    ab = await state.db.fetch(f"""
        SELECT route, variant, COUNT(*) requests, AVG(latency_ms) latency_ms, AVG(cost_inr) cost_inr,
               AVG((status >= 500)::int) error_rate
        FROM traces WHERE variant IS NOT NULL AND {since} GROUP BY route, variant ORDER BY 1,2""", hours)
    return {"summary": dict(summary), "spend_by_team": rows(spend), "ab": rows(ab)}


@api.get("/traces")
async def traces(limit: int = 50, team_id: int | None = None):
    return rows(await state.db.fetch(
        "SELECT * FROM traces WHERE $2::int IS NULL OR team_id=$2 ORDER BY ts DESC LIMIT $1",
        max(1, min(limit, 500)), team_id))


@api.get("/shadow")
async def shadow():
    return rows(await state.db.fetch("""
        SELECT team_id, primary_model, shadow_model, COUNT(*) samples, AVG(similarity) similarity,
          AVG(primary_latency_ms) primary_latency_ms, AVG(shadow_latency_ms) shadow_latency_ms,
          SUM(primary_cost_inr) primary_cost_inr, SUM(shadow_cost_inr) shadow_cost_inr,
          AVG(shadow_ok::int) shadow_success FROM shadow_results GROUP BY 1,2,3"""))


app.include_router(api)


@app.get("/")
async def ui():
    return FileResponse(common.ROOT / "tomato" / "static" / "admin.html")

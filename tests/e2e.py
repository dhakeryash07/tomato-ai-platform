"""End-to-end checks against a running stack with MOCK_PROVIDERS=1 and EVAL_HOOKS=1."""
import json
import os
import time

import httpx

GW = os.getenv("GATEWAY_URL", "http://localhost:8000")
CP = os.getenv("CONTROL_URL", "http://localhost:8001")
AG = os.getenv("AGENT_URL", "http://localhost:8002")
ADMIN = {"Authorization": f"Bearer {os.getenv('ADMIN_TOKEN', 'admin-dev')}"}
c = httpx.Client(timeout=60)


def team(**kw):
    return {"Authorization": "Bearer " + c.post(f"{GW}/api/eval/team", json=kw).json()["api_key"]}


def ask(h, text, extra=None, **body):
    return c.post(f"{GW}/v1/chat/completions", headers={**h, **(extra or {})},
                  json={"model": "auto", "messages": [{"role": "user", "content": text}], **body})


def check(name, cond, info=""):
    print("PASS" if cond else "FAIL", name, "" if cond else info)
    assert cond, name


h = team(rpm=100)
r = ask(h, "hello there")
check("basic", r.status_code == 200 and r.json()["usage"]["total_tokens"] > 0, r.text)
check("cache hit", ask(h, "hello there").headers["x-tomato-cache"] == "hit")
check("cache isolated", ask(team(), "hello there").headers["x-tomato-cache"] == "miss")

r = ask(h, "stream me", stream=True, stream_options={"include_usage": True})
check("stream", r.text.rstrip().endswith("data: [DONE]") and '"usage"' in r.text, r.text)

tools = [{"type": "function", "function": {"name": "get_order", "parameters": {"type": "object"}}}]
r = ask(h, "find it", tools=tools)
check("tool calls", r.json()["choices"][0]["finish_reason"] == "tool_calls", r.text)
r = ask(h, "find it", tools=tools, stream=True)
check("streamed tool calls", "tool_calls" in r.text, r.text)

names = c.get(f"{GW}/api/eval/providers").json()["providers"]
for name in names:
    for i in range(5):
        r = ask(h, f"chaos {name} {i}", {"x-tomato-chaos": f"fail-provider={name}"})
        check(f"chaos {name} #{i}", r.status_code == 200 and r.headers["x-tomato-provider"] != name, r.text)
r = ask(h, "chaos stream", {"x-tomato-chaos": f"fail-provider={names[0]}"}, stream=True)
check("chaos stream", "[DONE]" in r.text, r.text)

r = ask(h, "my phone is 9876543210")
check("redaction", "[PHONE]" in r.text and "9876543210" not in r.text, r.text)
check("blocked topic", ask(team(blocked_topics=["politics"]), "discuss politics").status_code == 400)

r = ask(h, "give json", response_format={"type": "json_schema", "json_schema": {
    "name": "x", "schema": {"type": "object", "required": ["a"]}}})
check("schema failure after one repair", r.status_code == 422, r.text)

limited = team(rpm=2)
codes = [ask(limited, f"q{i}").status_code for i in range(4)]
check("rpm", codes == [200, 200, 429, 429], codes)
broke = team(budget_inr=0)
check("zero budget", ask(broke, "hi").status_code == 429)
tiny = team(budget_inr=0.0001)
codes = [ask(tiny, f"spend {i}").status_code for i in range(3)]
check("budget exhausts", codes[0] == 200 and codes[-1] == 429, codes)
check("bad key", ask({"Authorization": "Bearer nope"}, "x").status_code == 401)

name = f"p{int(time.time())}"
for template in ("You are {{brand}}.", "You are {{brand}}. Be brief."):
    c.post(f"{CP}/api/prompts", headers=ADMIN, json={"name": name, "template": template})
c.post(f"{CP}/api/prompts/{name}/promote/2", headers=ADMIN)
r = ask(h, "prompted", prompt={"name": name, "variables": {"brand": "Tomato"}})
check("prompt registry", r.status_code == 200, r.text)
run = c.post(f"{CP}/api/evals", headers=ADMIN, json={
    "prompt": name, "versions": [1, 2], "models": ["mocka-small", "mockb-large"],
    "cases": [{"input": "say banana", "expected": "banana", "variables": {"brand": "T"}}]}).json()["id"]
for _ in range(30):
    done = next(e for e in c.get(f"{CP}/api/evals", headers=ADMIN).json() if e["id"] == run)
    if done["status"] != "queued" and done["status"] != "running":
        break
    time.sleep(1)
check("eval run", done["status"] == "done" and len(done["results"]) == 4
      and all(x["accuracy"] == 1 for x in done["results"]), json.dumps(done)[:500])

r = c.post(f"{AG}/refund", headers={"x-demo-token": ADMIN["Authorization"][7:]},
           json={"message": "refund ORD-1001"})
check("agent", r.status_code == 200 and r.json()["steps"], r.text)

time.sleep(3)
d = c.get(f"{CP}/api/dashboard", headers=ADMIN).json()
check("dashboard", d["summary"]["requests"] > 10 and d["spend_by_team"], d)
logs = json.dumps(c.get(f"{CP}/api/traces?limit=500", headers=ADMIN).json())
check("no PII in traces", "9876543210" not in logs)

# shadow traffic, A/B routing and MCP
tid = c.post(f"{CP}/api/teams", headers=ADMIN, json={"name": name + "-s"}).json()
c.patch(f"{CP}/api/teams/{tid['id']}", headers=ADMIN, json={"experiments": {
    "shadow": {"model": "mockb-large", "percent": 100},
    "ab": {"default": {"a": "mocka-small", "b": "mockb-large", "split": 50}}}})
sh = {"Authorization": "Bearer " + tid["api_key"]}
for i in range(8):
    ask(sh, f"shadow {i}")
time.sleep(5)
check("shadow report", c.get(f"{CP}/api/shadow", headers=ADMIN).json())
check("ab report", c.get(f"{CP}/api/dashboard", headers=ADMIN).json()["ab"])

import subprocess, sys
out = subprocess.run([sys.executable, "-m", "tomato.mcp_server"], capture_output=True, text=True,
                     env={**os.environ, "ADMIN_TOKEN": ADMIN["Authorization"][7:], "CONTROL_URL": CP},
                     input=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                       "params": {"name": "spend_by_team", "arguments": {}}}) + "\n").stdout
check("mcp", '"result"' in out, out)

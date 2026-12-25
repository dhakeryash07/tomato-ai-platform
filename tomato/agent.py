"""Reference app: refund-resolution agent. Talks to LLMs only through the gateway."""
import datetime as dt
import hmac
import json
import os

import httpx
from fastapi import FastAPI, Header, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

GATEWAY = os.getenv("GATEWAY_URL", "http://localhost:8000")
app = FastAPI(title="Tomato Refund Agent")

# Mock orders database
_days_ago = lambda n: (dt.date.today() - dt.timedelta(days=n)).isoformat()
ORDERS = {
    "ORD-1001": {"item": "Paneer Tikka", "amount_inr": 320, "status": "delivered", "date": _days_ago(1), "issue_window_days": 7},
    "ORD-1002": {"item": "Veg Biryani", "amount_inr": 250, "status": "cancelled", "date": _days_ago(2), "issue_window_days": 7},
    "ORD-1003": {"item": "Family Feast", "amount_inr": 2400, "status": "delivered", "date": _days_ago(1), "issue_window_days": 7},
    "ORD-1004": {"item": "Masala Dosa", "amount_inr": 120, "status": "delivered", "date": _days_ago(30), "issue_window_days": 7},
}
REFUNDS: dict = {}
AUTO_LIMIT = 500


def eligibility(order_id):
    """Policy lives in code, so a persuasive customer (or a confused model) cannot bypass it."""
    order = ORDERS.get(order_id)
    if not order:
        return {"eligible": False, "reason": "order not found"}
    if order_id in REFUNDS:
        return {"eligible": False, "reason": "already refunded"}
    age = (dt.date.today() - dt.date.fromisoformat(order["date"])).days
    if age > order["issue_window_days"]:
        return {"eligible": False, "reason": "outside the 7 day window"}
    if order["amount_inr"] > AUTO_LIMIT:
        return {"eligible": False, "reason": "above auto-approval limit, escalate to a human"}
    return {"eligible": True, "amount_inr": order["amount_inr"]}


def run_tool(name, args):
    order_id = str(args.get("order_id", ""))
    if name == "get_order":
        return ORDERS.get(order_id) or {"error": "order not found"}
    if name == "check_refund_policy":
        return eligibility(order_id)
    if name == "issue_refund":
        check = eligibility(order_id)
        if check["eligible"]:
            REFUNDS[order_id] = check["amount_inr"]
            return {"refunded_inr": check["amount_inr"]}
        return {"refused": check["reason"]}
    return {"error": "unknown tool"}


_PARAMS = {"type": "object", "properties": {"order_id": {"type": "string"}}, "required": ["order_id"]}
TOOLS = [{"type": "function", "function": {"name": n, "description": d, "parameters": _PARAMS}} for n, d in (
    ("get_order", "Look up an order"),
    ("check_refund_policy", "Check whether an order can be auto-refunded"),
    ("issue_refund", "Refund an eligible order"))]
SYSTEM = ("You resolve Tomato refund requests. Look up the order, check policy, and refund only if eligible. "
          "If there is no order id, ask for it. Never claim a refund unless issue_refund confirmed it.")


class Ticket(BaseModel):
    message: str = Field(min_length=1, max_length=2000)


@app.post("/refund")
async def refund(ticket: Ticket, x_demo_token: str = Header("")):
    token = os.getenv("ADMIN_TOKEN", "")
    if not token or not hmac.compare_digest(x_demo_token, token):
        raise HTTPException(401, "demo token required")
    messages = [{"role": "system", "content": SYSTEM}, {"role": "user", "content": ticket.message}]
    steps, traces = [], []
    async with httpx.AsyncClient(timeout=90) as client:
        for _ in range(6):
            r = await client.post(f"{GATEWAY}/v1/chat/completions",
                                  headers={"Authorization": f"Bearer {os.environ['AGENT_KEY']}",
                                           "x-tomato-route": "support"},
                                  json={"model": "auto", "messages": messages, "tools": TOOLS, "temperature": 0})
            if r.status_code != 200:
                raise HTTPException(502, r.text[:300])
            traces.append(r.headers.get("x-tomato-trace-id"))
            message = r.json()["choices"][0]["message"]
            messages.append(message)
            if not message.get("tool_calls"):
                return {"reply": message.get("content"), "steps": steps, "trace_ids": traces}
            for call in message["tool_calls"]:
                try:
                    args = json.loads(call["function"]["arguments"] or "{}")
                    result = run_tool(call["function"]["name"], args)
                except (json.JSONDecodeError, AttributeError):
                    args, result = {}, {"error": "bad arguments"}
                steps.append({"tool": call["function"]["name"], "args": args, "result": result})
                messages.append({"role": "tool", "tool_call_id": call["id"], "content": json.dumps(result)})
    return {"reply": "I am escalating this to a human agent.", "steps": steps, "trace_ids": traces}


@app.get("/", response_class=HTMLResponse)
async def page():
    return """<!doctype html><meta charset=utf-8><title>Refund agent</title><h2>Tomato refund agent</h2>
<input id=t type=password placeholder="Demo (admin) token"><br><textarea id=m rows=4 cols=60>Order ORD-1001 arrived cold, please refund.</textarea><br>
<button onclick="go()">Send</button><pre id=o style="white-space:pre-wrap"></pre><script>
async function go(){o.textContent='...';const prefix=location.pathname.startsWith('/agent')?'/agent':'';const r=await fetch(prefix+'/refund',{method:'POST',headers:{'Content-Type':'application/json','x-demo-token':t.value},body:JSON.stringify({message:m.value})});o.textContent=JSON.stringify(await r.json(),null,2)}
</script>"""

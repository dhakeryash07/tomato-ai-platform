"""Minimal MCP server (stdio, JSON-RPC) over the control plane API."""
import json
import os
import sys

import httpx

URL = os.getenv("CONTROL_URL", "http://localhost:8001")


def get(path):
    r = httpx.get(URL + path, headers={"Authorization": f"Bearer {os.environ['ADMIN_TOKEN']}"}, timeout=30)
    r.raise_for_status()
    return r.json()


HOURS = {"type": "object", "properties": {"hours": {"type": "integer", "description": "look-back window"}}}
TOOLS = {
    "spend_by_team": "Spend, tokens and requests per team, highest spender first. Use hours=24 for the last day.",
    "platform_health": "p50/p95 latency, error rate, cache hit rate and fallback rate.",
}


def handle(method, params):
    if method == "initialize":
        return {"protocolVersion": params.get("protocolVersion", "2024-11-05"),
                "capabilities": {"tools": {}}, "serverInfo": {"name": "tomato-platform", "version": "1.0"}}
    if method == "tools/list":
        return {"tools": [{"name": n, "description": d, "inputSchema": HOURS} for n, d in TOOLS.items()]}
    if method == "tools/call":
        data = get(f"/api/dashboard?hours={int((params.get('arguments') or {}).get('hours', 24))}")
        out = data["spend_by_team"] if params["name"] == "spend_by_team" else data["summary"]
        return {"content": [{"type": "text", "text": json.dumps(out)}]}
    if method == "ping":
        return {}
    raise ValueError(f"unknown method {method}")


def main():
    for line in sys.stdin:
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            continue
        if "id" not in msg:  # notification
            continue
        reply = {"jsonrpc": "2.0", "id": msg["id"]}
        try:
            reply["result"] = handle(msg.get("method"), msg.get("params") or {})
        except Exception as exc:
            reply["error"] = {"code": -32000, "message": str(exc)}
        print(json.dumps(reply), flush=True)


if __name__ == "__main__":
    main()

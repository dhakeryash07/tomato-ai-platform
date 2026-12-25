"""Every real provider speaks the OpenAI wire format, so one adapter covers them all."""
import asyncio
import json
import os
import time
import zlib

import httpx

from .common import ROOT

CONFIG = json.loads((ROOT / "config" / "providers.json").read_text())
MOCK = os.getenv("MOCK_PROVIDERS", "0") == "1"
MOCK_LATENCY = float(os.getenv("MOCK_LATENCY_MS", "20")) / 1000

if MOCK:
    CONFIG["providers"] = {
        "mocka": {"models": [{"id": "mocka-small", "usd_in": 0.1, "usd_out": 0.4, "quality": 5, "latency_ms": 100}]},
        "mockb": {"models": [{"id": "mockb-large", "usd_in": 1.0, "usd_out": 4.0, "quality": 9, "latency_ms": 50}]},
    }

client = httpx.AsyncClient(
    timeout=httpx.Timeout(30.0, connect=5.0),
    limits=httpx.Limits(max_connections=500, max_keepalive_connections=100))


class ProviderError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status

    @property
    def retryable(self):
        return self.status in (408, 429) or self.status >= 500


def enabled_providers():
    return [n for n, p in CONFIG["providers"].items() if MOCK or os.getenv(p["key_env"])]


def candidates():
    return [{**m, "provider": name} for name in enabled_providers()
            for m in CONFIG["providers"][name]["models"]]


def cost_inr(model, prompt_tokens, completion_tokens):
    usd = (prompt_tokens * model["usd_in"] + completion_tokens * model["usd_out"]) / 1e6
    return usd * CONFIG["usd_to_inr"]


def _request(provider, payload):
    cfg = CONFIG["providers"][provider]
    return client.build_request(
        "POST", cfg["base_url"] + "/chat/completions", json=payload,
        headers={"Authorization": f"Bearer {os.environ[cfg['key_env']]}"})


async def complete(provider, payload):
    if MOCK:
        return await _mock(provider, payload)
    try:
        resp = await client.send(_request(provider, payload))
        if resp.status_code >= 400:
            raise ProviderError(resp.status_code, resp.text[:300])
        data = resp.json()
        if not data.get("choices"):
            raise ProviderError(502, "provider returned no choices")
        return data
    except httpx.TimeoutException:
        raise ProviderError(408, "provider timeout")
    except (httpx.HTTPError, ValueError) as exc:
        raise ProviderError(502, f"provider connection error: {type(exc).__name__}")


async def stream(provider, payload):
    """Yields parsed chunk dicts. Raises ProviderError on any upstream failure."""
    payload = {**payload, "stream": True, "stream_options": {"include_usage": True}}
    if MOCK:
        async for chunk in _mock_stream(provider, payload):
            yield chunk
        return
    resp = None
    try:
        resp = await client.send(_request(provider, payload), stream=True)
        if resp.status_code >= 400:
            body = (await resp.aread()).decode(errors="replace")
            raise ProviderError(resp.status_code, body[:300])
        done = False
        async for line in resp.aiter_lines():
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if data == "[DONE]":
                done = True
                break
            chunk = json.loads(data)
            if "error" in chunk:
                raise ProviderError(502, str(chunk["error"])[:300])
            yield chunk
        if not done:
            raise ProviderError(502, "stream ended early")
    except httpx.TimeoutException:
        raise ProviderError(408, "provider timeout")
    except (httpx.HTTPError, ValueError) as exc:
        raise ProviderError(502, f"provider connection error: {type(exc).__name__}")
    finally:
        if resp is not None:
            await resp.aclose()


async def embed(text):
    """Returns a vector, or None when embeddings are unavailable."""
    if MOCK:
        vec = [0.0] * 128
        for word in text.lower().split():
            vec[zlib.crc32(word.encode()) % 128] += 1.0
        return vec
    cfg = CONFIG["providers"].get(CONFIG["embedding"]["provider"])
    if not cfg or not os.getenv(cfg["key_env"]):
        return None
    try:
        resp = await client.post(
            cfg["base_url"] + "/embeddings",
            json={"model": CONFIG["embedding"]["model"], "input": text},
            headers={"Authorization": f"Bearer {os.environ[cfg['key_env']]}"}, timeout=3.0)
        resp.raise_for_status()
        return resp.json()["data"][0]["embedding"]
    except (httpx.HTTPError, KeyError, IndexError, ValueError):
        return None


# ---- Mock providers (MOCK_PROVIDERS=1): tests and load tests without API keys ----

def _tokens(obj):
    return max(1, len(json.dumps(obj)) // 4)


def _mock_reply(provider, payload):
    last = payload["messages"][-1]
    if payload.get("tools") and last.get("role") != "tool":
        name = payload["tools"][0]["function"]["name"]
        msg = {"role": "assistant", "content": None, "tool_calls": [
            {"id": "call_1", "type": "function",
             "function": {"name": name, "arguments": '{"order_id":"ORD-1001"}'}}]}
        finish = "tool_calls"
    else:
        msg = {"role": "assistant", "content": f"[{provider}] {last.get('content')}"}
        finish = "stop"
    usage = {"prompt_tokens": _tokens(payload["messages"]), "completion_tokens": _tokens(msg)}
    usage["total_tokens"] = usage["prompt_tokens"] + usage["completion_tokens"]
    base = {"id": f"mock-{time.time_ns()}", "created": int(time.time()), "model": payload["model"]}
    return base, msg, finish, usage


async def _mock(provider, payload):
    await asyncio.sleep(MOCK_LATENCY)
    base, msg, finish, usage = _mock_reply(provider, payload)
    return {**base, "object": "chat.completion", "usage": usage,
            "choices": [{"index": 0, "message": msg, "finish_reason": finish}]}


async def _mock_stream(provider, payload):
    base, msg, finish, usage = _mock_reply(provider, payload)
    base["object"] = "chat.completion.chunk"
    if msg.get("tool_calls"):
        deltas = [{"role": "assistant", "tool_calls": [{"index": 0, **msg["tool_calls"][0]}]}]
    else:
        deltas = [{"content": word + " "} for word in msg["content"].split()[:50]]
    for delta in deltas:
        await asyncio.sleep(MOCK_LATENCY / len(deltas))
        yield {**base, "choices": [{"index": 0, "delta": delta, "finish_reason": None}]}
    yield {**base, "choices": [{"index": 0, "delta": {}, "finish_reason": finish}]}
    yield {**base, "choices": [], "usage": usage}

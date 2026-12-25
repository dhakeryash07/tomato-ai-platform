"""50 concurrent streams. Run the stack with MOCK_PROVIDERS=1, MOCK_LATENCY_MS=500, EVAL_HOOKS=1.

Overhead = client time to first token minus the mock's first-token delay (provider time excluded).
The mock splits its latency across its chunks, so total time minus MOCK_LATENCY_MS is measured too.
"""
import asyncio
import os
import time
import uuid

import httpx

GW = os.getenv("GATEWAY_URL", "http://localhost:8000")
MOCK_MS = float(os.getenv("MOCK_LATENCY_MS", "500"))


async def one(client, key, out):
    body = {"model": "auto", "stream": True,
            "messages": [{"role": "user", "content": f"load {uuid.uuid4().hex}"}]}
    began = time.perf_counter()
    try:
        async with client.stream("POST", f"{GW}/v1/chat/completions", json=body,
                                 headers={"Authorization": f"Bearer {key}"}) as r:
            r.raise_for_status()
            text = "".join([chunk async for chunk in r.aiter_text()])
        assert "[DONE]" in text
        out.append((time.perf_counter() - began) * 1000 - MOCK_MS)
    except Exception as exc:
        out.append(exc)


async def main():
    async with httpx.AsyncClient(timeout=60, limits=httpx.Limits(max_connections=100)) as client:
        r = await client.post(f"{GW}/api/eval/team", json={"rpm": 100000, "budget_inr": 100000})
        key, out = r.json()["api_key"], []

        async def worker():
            for _ in range(10):
                await one(client, key, out)

        await asyncio.gather(*(worker() for _ in range(50)))
    ok = sorted(x for x in out if isinstance(x, float))
    print(f"requests={len(out)} errors={len(out) - len(ok)}")
    if ok:
        for p in (50, 95, 99):
            print(f"overhead p{p} = {ok[min(len(ok) - 1, len(ok) * p // 100)]:.1f} ms")


asyncio.run(main())

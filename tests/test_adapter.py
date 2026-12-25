"""The real-provider adapter against a fake upstream (no keys needed)."""
import asyncio

import httpx

from tomato import providers


def run(handler, streaming, monkeypatch):
    monkeypatch.setenv("TEST_PROVIDER_KEY", "x")
    monkeypatch.setattr(providers, "MOCK", False)
    monkeypatch.setitem(providers.CONFIG["providers"], "fake-provider",
                        {"base_url": "http://fake/v1", "key_env": "TEST_PROVIDER_KEY", "models": []})
    monkeypatch.setattr(providers, "client", httpx.AsyncClient(transport=httpx.MockTransport(handler)))

    async def go():
        payload = {"model": "m", "messages": []}
        if streaming:
            return [c async for c in providers.stream("fake-provider", payload)]
        return await providers.complete("fake-provider", payload)

    try:
        return asyncio.run(go())
    except providers.ProviderError as exc:
        return exc.status


def test_adapter(monkeypatch):
    ok = 'data: {"choices":[]}\n\ndata: [DONE]\n\n'
    cut = 'data: {"choices":[]}\n\n'
    assert run(lambda r: httpx.Response(200, text=ok), True, monkeypatch) == [{"choices": []}]
    assert run(lambda r: httpx.Response(200, text=cut), True, monkeypatch) == 502
    assert run(lambda r: httpx.Response(429, text="slow down"), True, monkeypatch) == 429
    assert run(lambda r: httpx.Response(500, text="boom"), False, monkeypatch) == 500
    assert run(lambda r: httpx.Response(200, json={"choices": [1]}), False, monkeypatch) == {"choices": [1]}

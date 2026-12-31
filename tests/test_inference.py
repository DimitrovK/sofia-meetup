import asyncio
import json

import httpx
import pytest

from meetup.assistant import RESPONSE_SCHEMA
from meetup.inference import InferenceClient, ModelUnavailable, RateLimit

KEY = "sk-secret-123"
def run(coro):
    return asyncio.run(coro)


MSGS = [{"role": "user", "content": "hi"}]
OK = {"choices": [{"message": {"content": '{"intent":"unknown"}'}}],
      "usage": {"prompt_tokens": 5, "completion_tokens": 2, "extra": 1}}


def client(handler, **kw):
    return InferenceClient(KEY, "m1", transport=httpx.MockTransport(handler), **kw)


def test_request_shape_and_result():
    seen = []

    def h(req):
        seen.append(req)
        return httpx.Response(200, json=OK)

    c = client(h)
    raw, model, usage = run(c.complete(MSGS, RESPONSE_SCHEMA))
    assert (raw, model) == ('{"intent":"unknown"}', "m1")
    assert usage == OK["usage"]
    req = seen[0]
    assert req.url.path.endswith("/chat/completions")
    assert req.headers["authorization"] == f"Bearer {KEY}"
    body = json.loads(req.content)
    assert body["response_format"] == RESPONSE_SCHEMA and body["temperature"] == 0
    assert body["max_tokens"] == 600
    assert body["model"] == "m1" and body["messages"] == MSGS
    asyncio.run(c.aclose())


def test_5xx_falls_back():
    models = []

    def h(req):
        m = json.loads(req.content)["model"]
        models.append(m)
        return httpx.Response(500) if m == "m1" else httpx.Response(200, json=OK)

    c = client(h, fallback="m2")
    _, used, _ = run(c.complete(MSGS, RESPONSE_SCHEMA))
    assert used == "m2" and models == ["m1", "m2"]


def test_529_falls_back():
    c = client(lambda r: httpx.Response(529) if json.loads(r.content)["model"] == "m1"
               else httpx.Response(200, json=OK), fallback="m2")
    assert (run(c.complete(MSGS, RESPONSE_SCHEMA)))[1] == "m2"


def test_timeout_on_both_raises_without_key():
    def h(req):
        raise httpx.ReadTimeout(f"timeout talking with {KEY}", request=req)

    c = client(h, fallback="m2")
    with pytest.raises(ModelUnavailable) as ei:
        run(c.complete(MSGS, RESPONSE_SCHEMA))
    assert KEY not in str(ei.value) and KEY not in repr(c)


def test_4xx_does_not_fall_back():
    calls = []

    def h(req):
        calls.append(1)
        return httpx.Response(402, text="account blocked")

    c = client(h, fallback="m2")
    with pytest.raises(ModelUnavailable) as ei:
        run(c.complete(MSGS, RESPONSE_SCHEMA))
    assert len(calls) == 1 and "402" in str(ei.value) and "blocked" not in str(ei.value)


def test_no_fallback_5xx_raises():
    with pytest.raises(ModelUnavailable):
        run(client(lambda r: httpx.Response(503)).complete(MSGS, RESPONSE_SCHEMA))


def test_malformed_body_is_unavailable():
    with pytest.raises(ModelUnavailable):
        run(client(lambda r: httpx.Response(200, json={"choices": []})).complete(MSGS, RESPONSE_SCHEMA))


def test_from_env(monkeypatch):
    monkeypatch.delenv("DO_INFERENCE_KEY", raising=False)
    assert InferenceClient.from_env() is None
    monkeypatch.setenv("DO_INFERENCE_KEY", KEY)
    monkeypatch.setenv("DO_INFERENCE_FALLBACK", "fb")
    c = InferenceClient.from_env()
    assert c.model == "deepseek-v4.1-flash" and c.fallback == "fb" and KEY not in repr(c)


def test_rate_limit():
    t = [1000.0]
    rl = RateLimit(per_min=2, per_day=3, clock=lambda: t[0])
    assert rl.allow("a") and rl.allow("a") and not rl.allow("a")
    assert rl.allow("b")  # day total now 3
    assert not rl.allow("c")  # day cap
    t[0] += 61
    assert not rl.allow("a")  # still day cap
    t[0] += 86400
    assert rl.allow("a")


def test_429_falls_back_but_other_4xx_does_not():
    def h(req):
        if json.loads(req.content)["model"] == "m1":
            return httpx.Response(429)
        return httpx.Response(200, json=OK)

    assert run(client(h, fallback="m2").complete(MSGS, RESPONSE_SCHEMA))[1] == "m2"
    calls = []

    def h402(req):
        calls.append(1)
        return httpx.Response(402)

    with pytest.raises(ModelUnavailable):
        run(client(h402, fallback="m2").complete(MSGS, RESPONSE_SCHEMA))
    assert len(calls) == 1


def test_wall_clock_timeout_falls_back():
    async def h(req):
        if json.loads(req.content)["model"] == "m1":
            await asyncio.sleep(1)
        return httpx.Response(200, json=OK)

    c = client(h, fallback="m2", timeout_s=0.05)
    assert run(c.complete(MSGS, RESPONSE_SCHEMA))[1] == "m2"
    with pytest.raises(ModelUnavailable):
        run(client(h, timeout_s=0.05).complete(MSGS, RESPONSE_SCHEMA))

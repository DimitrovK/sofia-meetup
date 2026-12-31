"""DigitalOcean Serverless Inference client for the "Ask" box, plus the per-IP / per-day rate limit.

Nothing here logs or repr()s the key, the prompt or the reply.
"""
from __future__ import annotations

import asyncio
import os
import time
from collections import deque
from typing import Protocol

import httpx

BASE_URL = "https://inference.do-ai.run/v1"
DEFAULT_MODEL = "deepseek-v4.1-flash"
MAX_TOKENS = 600  # per call: the reply is a short JSON object, this bounds the spend


class ModelUnavailable(Exception):
    """The model could not answer (primary and fallback failed, or a non-retryable 4xx)."""


class AskModel(Protocol):
    async def complete(self, messages: list[dict], schema: dict) -> tuple[str, str, dict]:
        """-> (raw_content, model_used, usage)"""
        ...


class _Retryable(Exception):
    pass


class InferenceClient:
    def __init__(self, key: str, model: str, fallback: str | None = None, timeout_s: float = 8.0,
                 base_url: str = BASE_URL, transport: httpx.AsyncBaseTransport | None = None):
        self._key = key
        self.timeout_s = timeout_s
        self.model = model
        self.fallback = fallback
        self._url = base_url.rstrip("/") + "/chat/completions"
        self._http = httpx.AsyncClient(timeout=timeout_s, transport=transport)

    def __repr__(self) -> str:
        return f"InferenceClient(model={self.model!r}, fallback={self.fallback!r})"

    @classmethod
    def from_env(cls) -> "InferenceClient | None":
        key = os.environ.get("DO_INFERENCE_KEY", "").strip()
        if not key:
            return None
        model = os.environ.get("DO_INFERENCE_MODEL", "").strip() or DEFAULT_MODEL
        fallback = os.environ.get("DO_INFERENCE_FALLBACK", "").strip() or None
        return cls(key, model, fallback)

    async def aclose(self) -> None:
        await self._http.aclose()

    async def _call(self, model: str, messages: list[dict], schema: dict) -> tuple[str, dict]:
        try:
            async with asyncio.timeout(self.timeout_s):  # wall clock for the whole call
                r = await self._http.post(
                    self._url,
                    headers={"Authorization": f"Bearer {self._key}"},
                    json={"model": model, "messages": messages, "response_format": schema, "temperature": 0,
                          "max_tokens": MAX_TOKENS},
                )
        except (httpx.HTTPError, TimeoutError) as exc:  # timeouts and transport errors: retry on the fallback
            raise _Retryable(type(exc).__name__) from None
        if r.status_code >= 500 or r.status_code == 429:  # 529 "Platform overloaded" and a provider rate limit
            raise _Retryable(f"status {r.status_code}")
        if r.status_code != 200:  # other 4xx (402 = prepaid balance used up): the fallback would fail alike
            raise ModelUnavailable(f"inference status {r.status_code}")
        try:
            body = r.json()
            content = body["choices"][0]["message"]["content"]
            usage = body.get("usage")
        except (ValueError, KeyError, IndexError, TypeError):
            raise _Retryable("bad body") from None
        if not isinstance(content, str):
            raise _Retryable("bad body")
        return content, usage if isinstance(usage, dict) else {}

    async def complete(self, messages: list[dict], schema: dict) -> tuple[str, str, dict]:
        models = [self.model] + ([self.fallback] if self.fallback and self.fallback != self.model else [])
        why = "none"
        for m in models:
            try:
                content, usage = await self._call(m, messages, schema)
                return content, m, usage
            except _Retryable as exc:
                why = str(exc)
        raise ModelUnavailable(f"inference unavailable ({why})")


class RateLimit:
    """Sliding windows: ``per_min`` per client IP and ``per_day`` per instance. Only allowed calls count."""

    def __init__(self, per_min: int = 10, per_day: int = 500, clock=time.time):
        self.per_min = per_min
        self.per_day = per_day
        self.clock = clock
        self._ips: dict[str, deque[float]] = {}
        self._day: deque[float] = deque()

    def allow(self, ip: str) -> bool:
        now = self.clock()
        while self._day and self._day[0] <= now - 86400:
            self._day.popleft()
        if len(self._day) >= self.per_day:
            return False
        if len(self._ips) > 1024:  # drop idle clients
            for k in [k for k, q in self._ips.items() if not q or q[-1] <= now - 60]:
                del self._ips[k]
        q = self._ips.setdefault(ip, deque())
        while q and q[0] <= now - 60:
            q.popleft()
        if len(q) >= self.per_min:
            return False
        q.append(now)
        self._day.append(now)
        return True

"""GrowBiz LLM Gateway: one call, many free LLMs, automatic switching.

Usage:
    gw = LLMGateway.from_yaml("providers.yaml")
    result = await gw.chat([{"role": "user", "content": "Hi"}], tier="fast")
    print(result.text, result.provider)

When a provider fails (429 rate limit, quota exhausted, 5xx, timeout, bad key),
the gateway parks it on a cooldown and retries the same request on the next
provider in the chain. Providers without an API key set are skipped.
"""
from __future__ import annotations

import logging
import os
import time
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Callable

import httpx
import yaml

log = logging.getLogger("growbiz.llm")

QUOTA_HINTS = ("quota", "exhausted", "insufficient", "billing", "credits", "limit reached", "daily")


class FailureKind(str, Enum):
    RATE_LIMITED = "rate_limited"
    QUOTA_EXHAUSTED = "quota_exhausted"
    SERVER_ERROR = "server_error"
    AUTH_ERROR = "auth_error"


PRIORITY_RANK = {"background": 0, "normal": 1, "critical": 2}


class DeferToQueue(RuntimeError):
    """Capacity is low: only providers reserved for higher-priority work remain.
    The caller should re-queue this job (e.g. enrichment, research) for later."""


class AllProvidersFailed(RuntimeError):
    def __init__(self, attempts: list[dict[str, Any]]):
        self.attempts = attempts
        super().__init__("All LLM providers failed: " + "; ".join(f"{a['provider']}={a['error']}" for a in attempts))


@dataclass
class Provider:
    name: str
    base_url: str
    api_key_env: str
    models: dict[str, str]
    # Lowest request priority allowed to use this provider. Set "critical" on
    # scarce providers so customer-facing replies always have capacity left.
    min_priority: str = "background"
    cooldown_until: float = 0.0
    last_failure: str | None = None

    @property
    def api_key(self) -> str | None:
        return os.environ.get(self.api_key_env) if self.api_key_env else None

    @property
    def configured(self) -> bool:
        # Providers with no key env (local Ollama) are always configured.
        return not self.api_key_env or bool(self.api_key)

    def available(self, now: float) -> bool:
        return self.configured and now >= self.cooldown_until


@dataclass
class ChatResult:
    text: str
    provider: str
    model: str
    usage: dict[str, Any] = field(default_factory=dict)
    latency_ms: int = 0
    attempts: list[dict[str, Any]] = field(default_factory=list)


def classify(status: int | None, body: str) -> FailureKind:
    b = body.lower()
    if status in (401, 403):
        return FailureKind.AUTH_ERROR
    if status == 402 or (status == 429 and any(h in b for h in QUOTA_HINTS)):
        return FailureKind.QUOTA_EXHAUSTED
    if status == 429:
        return FailureKind.RATE_LIMITED
    return FailureKind.SERVER_ERROR


class LLMGateway:
    def __init__(
        self,
        providers: list[Provider],
        cooldowns: dict[str, int],
        timeout: float = 60,
        clock: Callable[[], float] = time.monotonic,
        on_usage: Callable[[ChatResult], None] | None = None,
    ):
        self.providers = providers
        self.cooldowns = cooldowns
        self.timeout = timeout
        self.clock = clock
        self.on_usage = on_usage  # hook for per-tenant usage metering / billing

    @classmethod
    def from_yaml(cls, path: str | Path, **kw: Any) -> "LLMGateway":
        cfg = yaml.safe_load(Path(path).read_text())
        providers = [Provider(**p) for p in cfg["providers"]]
        return cls(providers, cfg["cooldown_seconds"], cfg.get("request_timeout_seconds", 60), **kw)

    def status(self) -> list[dict[str, Any]]:
        now = self.clock()
        return [
            {
                "provider": p.name,
                "configured": p.configured,
                "available": p.available(now),
                "cooldown_remaining_s": max(0, int(p.cooldown_until - now)),
                "last_failure": p.last_failure,
            }
            for p in self.providers
        ]

    def _park(self, p: Provider, kind: FailureKind, detail: str) -> None:
        p.cooldown_until = self.clock() + self.cooldowns.get(kind.value, 60)
        p.last_failure = f"{kind.value}: {detail[:200]}"
        log.warning("LLM provider %s parked (%s). Switching to next.", p.name, kind.value)

    async def chat(
        self,
        messages: list[dict[str, str]],
        tier: str = "fast",
        prefer: str | None = None,
        priority: str = "normal",
        **params: Any,
    ) -> ChatResult:
        """Send a chat request, auto-switching providers on failure.

        tier: which model class to use ("fast" or "smart").
        prefer: optional provider name to try first.
        priority: "critical" (customer replies), "normal", or "background"
            (enrichment, research). When providers run out, background work is
            deferred so critical work keeps the remaining capacity.
        params: extra OpenAI params (temperature, max_tokens, response_format...).
        """
        order = sorted(self.providers, key=lambda p: 0 if p.name == prefer else 1)
        attempts: list[dict[str, Any]] = []
        rank = PRIORITY_RANK[priority]
        reserved_skipped = False

        async with httpx.AsyncClient(timeout=self.timeout) as client:
            for p in order:
                if not p.available(self.clock()):
                    continue
                if PRIORITY_RANK[p.min_priority] > rank:
                    reserved_skipped = True
                    continue
                model = p.models.get(tier) or next(iter(p.models.values()))
                headers = {"Content-Type": "application/json"}
                if p.api_key:
                    headers["Authorization"] = f"Bearer {p.api_key}"
                start = time.perf_counter()
                try:
                    r = await client.post(
                        f"{p.base_url.rstrip('/')}/chat/completions",
                        headers=headers,
                        json={"model": model, "messages": messages, **params},
                    )
                except (httpx.TimeoutException, httpx.TransportError) as e:
                    self._park(p, FailureKind.SERVER_ERROR, repr(e))
                    attempts.append({"provider": p.name, "error": "network"})
                    continue

                if r.status_code >= 400:
                    kind = classify(r.status_code, r.text)
                    self._park(p, kind, r.text)
                    attempts.append({"provider": p.name, "error": kind.value})
                    continue

                try:
                    data = r.json()
                    text = data["choices"][0]["message"]["content"] or ""
                except (ValueError, KeyError, IndexError) as e:
                    self._park(p, FailureKind.SERVER_ERROR, f"bad response {e!r}")
                    attempts.append({"provider": p.name, "error": "bad_response"})
                    continue

                result = ChatResult(
                    text=text,
                    provider=p.name,
                    model=model,
                    usage=data.get("usage", {}),
                    latency_ms=int((time.perf_counter() - start) * 1000),
                    attempts=attempts,
                )
                if self.on_usage:
                    self.on_usage(result)
                return result

        if reserved_skipped:
            raise DeferToQueue(f"Only reserved providers left; deferring {priority} request")
        raise AllProvidersFailed(attempts)

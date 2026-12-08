"""Search sources for lead discovery, chained with automatic fallback.

Same rule as the LLM gateway: use several free tools, switch to the next one when a
source is rate-limited, out of quota, down or misconfigured, and park the failed one
on a cooldown. Configure with env vars (keys stay in env/vault, never in code):

  SEARXNG_URL      self-hosted SearXNG (free, unlimited)  e.g. http://searxng:8080
  BRAVE_API_KEY    Brave Search API (free tier)
  SERPER_API_KEY   Serper.dev Google results (free credits)
  TAVILY_API_KEY   Tavily search (free tier)
"""
from __future__ import annotations

import logging
import os
import time
from dataclasses import dataclass, field
from typing import Any

import httpx

log = logging.getLogger("growbiz.leads.sources")
COOLDOWN = {"rate_limited": 60, "quota": 3600, "server": 120, "auth": 86400}


@dataclass
class Hit:
    title: str
    url: str
    snippet: str = ""
    source: str = ""


class SourceError(Exception):
    def __init__(self, kind: str, detail: str = ""):
        self.kind = kind
        super().__init__(f"{kind}: {detail[:200]}")


def _classify(r: httpx.Response) -> SourceError:
    if r.status_code in (401, 403):
        return SourceError("auth", r.text)
    if r.status_code == 402:
        return SourceError("quota", r.text)
    if r.status_code == 429:
        return SourceError("quota" if "quota" in r.text.lower() or "limit" in r.text.lower() else "rate_limited", r.text)
    return SourceError("server", f"HTTP {r.status_code}")


@dataclass
class Source:
    name: str
    cooldown_until: float = 0.0
    last_error: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def configured(self) -> bool:
        return True

    async def search(self, client: httpx.AsyncClient, query: str, country: str | None, limit: int) -> list[Hit]:
        raise NotImplementedError


class SearxngSource(Source):
    @property
    def configured(self) -> bool:
        return bool(os.environ.get("SEARXNG_URL"))

    async def search(self, client, query, country, limit):
        r = await client.get(os.environ["SEARXNG_URL"].rstrip("/") + "/search",
                             params={"q": query, "format": "json", "language": "en"})
        if r.status_code >= 400:
            raise _classify(r)
        return [Hit(x.get("title", ""), x.get("url", ""), x.get("content", ""), self.name) for x in r.json().get("results", [])[:limit]]


class BraveSource(Source):
    @property
    def configured(self) -> bool:
        return bool(os.environ.get("BRAVE_API_KEY"))

    async def search(self, client, query, country, limit):
        params = {"q": query, "count": min(limit, 20)}
        if country:
            params["country"] = country.lower()
        r = await client.get("https://api.search.brave.com/res/v1/web/search", params=params,
                             headers={"X-Subscription-Token": os.environ["BRAVE_API_KEY"], "Accept": "application/json"})
        if r.status_code >= 400:
            raise _classify(r)
        res = (r.json().get("web") or {}).get("results", [])
        return [Hit(x.get("title", ""), x.get("url", ""), x.get("description", ""), self.name) for x in res[:limit]]


class SerperSource(Source):
    @property
    def configured(self) -> bool:
        return bool(os.environ.get("SERPER_API_KEY"))

    async def search(self, client, query, country, limit):
        body: dict[str, Any] = {"q": query, "num": min(limit, 20)}
        if country:
            body["gl"] = country.lower()
        r = await client.post("https://google.serper.dev/search", json=body, headers={"X-API-KEY": os.environ["SERPER_API_KEY"]})
        if r.status_code >= 400:
            raise _classify(r)
        return [Hit(x.get("title", ""), x.get("link", ""), x.get("snippet", ""), self.name) for x in r.json().get("organic", [])[:limit]]


class TavilySource(Source):
    @property
    def configured(self) -> bool:
        return bool(os.environ.get("TAVILY_API_KEY"))

    async def search(self, client, query, country, limit):
        r = await client.post("https://api.tavily.com/search", json={"query": query, "max_results": min(limit, 20)},
                              headers={"Authorization": f"Bearer {os.environ['TAVILY_API_KEY']}"})
        if r.status_code >= 400:
            raise _classify(r)
        return [Hit(x.get("title", ""), x.get("url", ""), x.get("content", ""), self.name) for x in r.json().get("results", [])[:limit]]


class NoSourceAvailable(Exception):
    pass


class SourceChain:
    def __init__(self, sources: list[Source], clock=time.monotonic):
        self.sources = sources
        self.clock = clock

    def status(self) -> list[dict[str, Any]]:
        now = self.clock()
        return [{"source": s.name, "configured": s.configured, "available": s.configured and s.cooldown_until <= now,
                 "last_error": s.last_error} for s in self.sources]

    async def search(self, query: str, country: str | None = None, limit: int = 10) -> list[Hit]:
        errors = []
        async with httpx.AsyncClient(timeout=20) as client:
            for s in self.sources:
                if not s.configured or s.cooldown_until > self.clock():
                    continue
                try:
                    hits = await s.search(client, query, country, limit)
                    return [h for h in hits if h.url.startswith(("http://", "https://"))]
                except SourceError as e:
                    err = e
                except (httpx.HTTPError, ValueError) as e:
                    err = SourceError("server", repr(e))
                kind = err.kind
                s.cooldown_until = self.clock() + COOLDOWN[kind]
                s.last_error = str(err)
                errors.append(f"{s.name}={kind}")
                log.warning("lead source %s parked (%s); switching to next", s.name, kind)
        raise NoSourceAvailable("No search source available" + (f" ({', '.join(errors)})" if errors else
                                ": configure SEARXNG_URL, BRAVE_API_KEY, SERPER_API_KEY or TAVILY_API_KEY"))


CHAIN = SourceChain([SearxngSource("searxng"), BraveSource("brave"), SerperSource("serper"), TavilySource("tavily")])

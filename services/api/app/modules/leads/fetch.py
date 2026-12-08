"""Polite, SSRF-safe web fetcher for public company websites.

- http/https only, standard ports; every hop's host must resolve to public IPs only
  (blocks localhost, private ranges, link-local/cloud metadata, reserved).
- Redirects followed manually (max 3) so each hop is re-checked.
- Response size capped, short timeouts, honest User-Agent, robots.txt respected.
"""
from __future__ import annotations

import asyncio
import ipaddress
import socket
from dataclasses import dataclass
from urllib.parse import urljoin, urlsplit
from urllib.robotparser import RobotFileParser

import httpx

USER_AGENT = "GrowBizBot/1.0 (+https://growbiz.app/bot; business contact discovery)"
MAX_BYTES = 1_500_000
TIMEOUT = httpx.Timeout(10.0, connect=5.0)
MAX_REDIRECTS = 3


class FetchBlocked(Exception):
    """The URL is not allowed (unsafe address, robots.txt, bad scheme)."""


@dataclass
class Page:
    url: str
    status: int
    content_type: str
    text: str


def _resolve(host: str) -> list[str]:
    return list({ai[4][0] for ai in socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)})


RESOLVER = _resolve  # tests replace this


async def check_url(url: str) -> str:
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise FetchBlocked("Only http(s) URLs are allowed")
    if parts.port not in (None, 80, 443):
        raise FetchBlocked("Non-standard port")
    if parts.username or parts.password:
        raise FetchBlocked("Credentials in URL")
    host = parts.hostname
    try:
        ipaddress.ip_address(host)
        raise FetchBlocked("Raw IP addresses are not allowed")
    except ValueError:
        pass
    try:
        addrs = await asyncio.to_thread(RESOLVER, host)
    except OSError as e:
        raise FetchBlocked(f"DNS lookup failed for {host}") from e
    if not addrs:
        raise FetchBlocked(f"No address for {host}")
    for a in addrs:
        ip = ipaddress.ip_address(a)
        if not ip.is_global or ip.is_multicast:
            raise FetchBlocked(f"{host} resolves to a non-public address")
    return host


async def _get(client: httpx.AsyncClient, url: str) -> Page:
    for _ in range(MAX_REDIRECTS + 1):
        await check_url(url)
        async with client.stream("GET", url, headers={"User-Agent": USER_AGENT, "Accept": "text/html,text/plain;q=0.8,*/*;q=0.1",
                                                    "Accept-Language": "en;q=1.0, *;q=0.5"}) as r:
            if r.is_redirect and r.headers.get("location"):
                url = urljoin(url, r.headers["location"])
                continue
            buf = bytearray()
            async for chunk in r.aiter_bytes():
                buf += chunk
                if len(buf) > MAX_BYTES:
                    break
            enc = r.charset_encoding or "utf-8"
            return Page(url=str(r.url), status=r.status_code, content_type=r.headers.get("content-type", ""),
                        text=bytes(buf[:MAX_BYTES]).decode(enc, errors="replace"))
    raise FetchBlocked("Too many redirects")


class Fetcher:
    """One per enrichment run: caches robots.txt per host and reuses connections."""

    def __init__(self, transport: httpx.AsyncBaseTransport | None = None):
        self.client = httpx.AsyncClient(timeout=TIMEOUT, follow_redirects=False, transport=transport)
        self._robots: dict[str, RobotFileParser | None] = {}

    async def __aenter__(self) -> "Fetcher":
        return self

    async def __aexit__(self, *exc) -> None:
        await self.client.aclose()

    async def allowed(self, url: str) -> bool:
        p = urlsplit(url)
        origin = f"{p.scheme}://{p.netloc}"
        if origin not in self._robots:
            rp: RobotFileParser | None = None
            try:
                page = await _get(self.client, origin + "/robots.txt")
                if page.status == 200:
                    rp = RobotFileParser()
                    rp.parse(page.text.splitlines())
                elif page.status in (401, 403):
                    rp = RobotFileParser()
                    rp.disallow_all = True
            except (httpx.HTTPError, FetchBlocked):
                rp = None  # no robots.txt reachable: allowed by convention
            self._robots[origin] = rp
        rp = self._robots[origin]
        return rp is None or rp.can_fetch(USER_AGENT, url)

    async def get(self, url: str) -> Page:
        if not await self.allowed(url):
            raise FetchBlocked("robots.txt disallows this page")
        return await _get(self.client, url)

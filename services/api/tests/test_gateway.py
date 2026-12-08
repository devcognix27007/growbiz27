import httpx
import pytest
import respx

from app.llm.gateway import AllProvidersFailed, LLMGateway, Provider


def ok(text):
    return httpx.Response(200, json={"choices": [{"message": {"content": text}}], "usage": {"total_tokens": 5}})


class Clock:
    t = 1000.0

    def __call__(self):
        return self.t


def make(monkeypatch, clock=None):
    for k in ("A_KEY", "B_KEY", "C_KEY"):
        monkeypatch.setenv(k, "x")
    providers = [
        Provider("a", "https://a.test/v1", "A_KEY", {"fast": "a-fast"}),
        Provider("b", "https://b.test/v1", "B_KEY", {"fast": "b-fast"}),
        Provider("c", "https://c.test/v1", "C_KEY", {"fast": "c-fast"}),
    ]
    cd = {"rate_limited": 60, "quota_exhausted": 3600, "server_error": 120, "auth_error": 86400}
    return LLMGateway(providers, cd, clock=clock or Clock())


MSG = [{"role": "user", "content": "hi"}]


@pytest.mark.asyncio
@respx.mock
async def test_switches_on_quota_exhausted(monkeypatch):
    gw = make(monkeypatch)
    respx.post("https://a.test/v1/chat/completions").mock(return_value=httpx.Response(429, text="Daily quota exhausted"))
    respx.post("https://b.test/v1/chat/completions").mock(return_value=ok("from b"))
    r = await gw.chat(MSG)
    assert r.provider == "b" and r.text == "from b"
    assert r.attempts == [{"provider": "a", "error": "quota_exhausted"}]
    assert gw.status()[0]["cooldown_remaining_s"] == 3600


@pytest.mark.asyncio
@respx.mock
async def test_skips_parked_provider_then_recovers(monkeypatch):
    clock = Clock()
    gw = make(monkeypatch, clock)
    a = respx.post("https://a.test/v1/chat/completions")
    a.side_effect = [httpx.Response(429, text="slow down"), ok("a back")]
    respx.post("https://b.test/v1/chat/completions").mock(return_value=ok("from b"))
    assert (await gw.chat(MSG)).provider == "b"
    assert (await gw.chat(MSG)).provider == "b"  # a still cooling down, not called
    assert a.call_count == 1
    clock.t += 61
    assert (await gw.chat(MSG)).provider == "a"  # a recovered


@pytest.mark.asyncio
@respx.mock
async def test_network_error_and_5xx_switch(monkeypatch):
    gw = make(monkeypatch)
    respx.post("https://a.test/v1/chat/completions").mock(side_effect=httpx.ConnectTimeout("t"))
    respx.post("https://b.test/v1/chat/completions").mock(return_value=httpx.Response(503))
    respx.post("https://c.test/v1/chat/completions").mock(return_value=ok("from c"))
    r = await gw.chat(MSG)
    assert r.provider == "c" and len(r.attempts) == 2


@pytest.mark.asyncio
@respx.mock
async def test_unconfigured_provider_skipped(monkeypatch):
    gw = make(monkeypatch)
    monkeypatch.delenv("A_KEY")
    respx.post("https://b.test/v1/chat/completions").mock(return_value=ok("b"))
    assert (await gw.chat(MSG)).provider == "b"


@pytest.mark.asyncio
@respx.mock
async def test_all_fail(monkeypatch):
    gw = make(monkeypatch)
    for h in "abc":
        respx.post(f"https://{h}.test/v1/chat/completions").mock(return_value=httpx.Response(401))
    with pytest.raises(AllProvidersFailed):
        await gw.chat(MSG)


@pytest.mark.asyncio
@respx.mock
async def test_prefer_and_usage_hook(monkeypatch):
    seen = []
    gw = make(monkeypatch)
    gw.on_usage = seen.append
    respx.post("https://c.test/v1/chat/completions").mock(return_value=ok("c"))
    r = await gw.chat(MSG, prefer="c")
    assert r.provider == "c" and seen[0].usage["total_tokens"] == 5


def test_real_config_loads():
    gw = LLMGateway.from_yaml("app/llm/providers.yaml")
    assert len(gw.providers) >= 6 and gw.providers[-1].name == "ollama-local"


@pytest.mark.asyncio
@respx.mock
async def test_priority_reserve_when_exhausted(monkeypatch):
    from app.llm.gateway import DeferToQueue
    gw = make(monkeypatch)
    gw.providers[2].min_priority = "critical"  # c is reserved
    for h in "ab":
        respx.post(f"https://{h}.test/v1/chat/completions").mock(return_value=httpx.Response(429, text="quota exhausted"))
    c = respx.post("https://c.test/v1/chat/completions").mock(return_value=ok("c"))
    with pytest.raises(DeferToQueue):
        await gw.chat(MSG, priority="background")  # bulk job waits
    assert c.call_count == 0
    r = await gw.chat(MSG, priority="critical")  # customer reply still served
    assert r.provider == "c"

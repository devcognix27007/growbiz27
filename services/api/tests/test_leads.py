import json
import os
import uuid

import httpx
import pytest

from app.core import db, jobs
from app.llm.gateway import ChatResult, DeferToQueue
from app.modules.leads import fetch, service, sources
from app.modules.leads.extract import parse
from tests.conftest import signup

pytestmark = pytest.mark.asyncio
os.environ["GROWBIZ_SYNC_EVENTS"] = "1"

SITES = {
    "https://hamburg-yarn.de/robots.txt": (200, "User-agent: *\nAllow: /\n"),
    "https://hamburg-yarn.de": (200, """<html><head><title>Hamburg Yarn Import GmbH | Cotton yarn importer</title>
        <meta name="description" content="Importer and distributor of cotton yarn for European weavers."></head>
        <body><a href="/kontakt">Contact us</a><a href="https://www.linkedin.com/company/hamburg-yarn">LinkedIn</a>
        <p>We import combed cotton yarn from India.</p><script>var x="spam@tracker.io"</script></body></html>"""),
    "https://hamburg-yarn.de/kontakt": (200, """<html><body><p>Einkauf: <a href="mailto:einkauf@hamburg-yarn.de">einkauf</a>,
        sales@hamburg-yarn.de, j.mueller@hamburg-yarn.de, other@unrelated.com</p><p>Tel +49 40 30392820</p>
        <a href="https://wa.me/4915112345678">WhatsApp</a></body></html>"""),
    "https://dubai-textiles.ae/robots.txt": (200, "User-agent: *\nDisallow: /\n"),
    "https://dubai-textiles.ae": (200, "<html><body>info@dubai-textiles.ae</body></html>"),
}


def handler(request: httpx.Request) -> httpx.Response:
    url = str(request.url).rstrip("/")
    if url not in SITES:
        return httpx.Response(404, text="not found")
    st, body = SITES[url]
    return httpx.Response(st, text=body, headers={"content-type": "text/html; charset=utf-8"})


class FakeSource(sources.Source):
    def __init__(self, name, hits=None, error=None):
        super().__init__(name)
        self.hits, self.error, self.calls = hits or [], error, 0

    async def search(self, client, query, country, limit):
        self.calls += 1
        if self.error:
            raise sources.SourceError(self.error)
        return list(self.hits)


class FakeLLM:
    def __init__(self, defer=False):
        self.calls, self.defer = [], defer

    async def chat(self, messages, **kw):
        self.calls.append(kw)
        if self.defer:
            raise DeferToQueue("low capacity")
        return ChatResult(text=json.dumps({"summary": "Hamburg importer of Indian cotton yarn.", "industry": "Textiles",
                                           "products": ["cotton yarn"], "business_type": "importer", "country": "DE"}),
                          provider="fake", model="f", usage={"total_tokens": 30})


@pytest.fixture
def web(monkeypatch):
    monkeypatch.setattr(fetch, "RESOLVER", lambda host: ["93.184.216.34"])
    monkeypatch.setattr(service, "TRANSPORT", httpx.MockTransport(handler))
    hits = [sources.Hit("Hamburg Yarn Import GmbH | Home", "https://hamburg-yarn.de/", "cotton yarn importer Germany", "fake"),
            sources.Hit("Cotton yarn suppliers - IndiaMART", "https://www.indiamart.com/x", "", "fake"),
            sources.Hit("Hamburg Yarn - about", "https://www.hamburg-yarn.de/about", "", "fake"),
            sources.Hit("Dubai Textiles", "https://dubai-textiles.ae", "textile trader", "fake")]
    broken = FakeSource("broken", error="quota")
    good = FakeSource("good", hits)
    monkeypatch.setattr(sources, "CHAIN", sources.SourceChain([broken, good]))
    return broken, good


@pytest.fixture
def llm(client):
    from app.main import app
    old = app.state.llm
    app.state.llm = FakeLLM()
    yield app.state.llm
    app.state.llm = old


async def _setup(client, user):
    h, ws = user["headers"], user["ws"]
    r = await client.put(f"/workspaces/{ws}/leads/icp", headers=h, json={
        "keywords": ["cotton yarn"], "countries": ["de", "AE"], "buyer_types": ["importer"], "exclude_keywords": ["recycled"]})
    assert r.status_code == 200, r.text
    assert r.json()["countries"] == ["DE", "AE"]


async def test_search_enrich_score_and_accept(client, web, llm):
    broken, good = web
    u = await signup(client)
    h, ws = u["headers"], u["ws"]
    await _setup(client, u)
    r = await client.post(f"/workspaces/{ws}/leads/searches", headers=h,
                          json={"keywords": ["cotton yarn"], "countries": ["DE"], "buyer_types": ["importer"], "limit": 10})
    assert r.status_code == 201, r.text
    s = (await client.get(f"/workspaces/{ws}/leads/searches/{r.json()['id']}", headers=h)).json()
    assert s["status"] == "done" and s["result_count"] == 2  # directory skipped, duplicate domain merged
    assert broken.calls == 1 and good.calls >= 1  # quota-exhausted source parked, next one used

    cands = (await client.get(f"/workspaces/{ws}/leads/candidates", headers=h)).json()["items"]
    by = {c["domain"]: c for c in cands}
    hy = by["hamburg-yarn.de"]
    assert hy["enrich_status"] == "done" and hy["name"] == "Hamburg Yarn Import GmbH"
    emails = {e["value"]: e for e in hy["enrichment"]["emails"]}
    assert set(emails) == {"einkauf@hamburg-yarn.de", "sales@hamburg-yarn.de", "j.mueller@hamburg-yarn.de"}
    assert emails["sales@hamburg-yarn.de"]["type"] == "role" and emails["sales@hamburg-yarn.de"]["source_url"].endswith("/kontakt")
    assert hy["enrichment"]["phones"][0]["value"] == "+494030392820"
    assert hy["enrichment"]["whatsapp"][0]["value"] == "+4915112345678"
    assert hy["enrichment"]["social"]["linkedin"].endswith("/company/hamburg-yarn")
    assert hy["enrichment"]["summary"].startswith("Hamburg importer")
    assert hy["score"] >= 80 and any("target country" in x["reason"] for x in hy["score_reasons"])
    assert "_text" not in hy["enrichment"]
    assert llm.calls and llm.calls[0]["priority"] == "background"
    assert by["dubai-textiles.ae"]["enrich_status"] == "blocked"  # robots.txt respected
    assert cands[0]["domain"] == "hamburg-yarn.de"  # sorted by score

    r = await client.post(f"/workspaces/{ws}/leads/candidates/{hy['id']}/accept", headers=h)
    assert r.status_code == 200, r.text
    assert r.json()["contacts_created"] == 3
    contacts = (await client.get(f"/workspaces/{ws}/crm/contacts?q=hamburg", headers=h)).json()["items"]
    assert len(contacts) == 3 and all(c["whatsapp_opt_in"] is False and c["source"] == "lead_discovery" for c in contacts)
    jm = next(c for c in contacts if c["email"] == "j.mueller@hamburg-yarn.de")
    assert (jm["first_name"], jm["last_name"]) == ("J", "Mueller")
    again = await client.post(f"/workspaces/{ws}/leads/candidates/{hy['id']}/accept", headers=h)
    assert again.json()["contacts_created"] == 0 and again.json()["company_id"] == r.json()["company_id"]

    # Same company is not rediscovered by a later search
    r2 = await client.post(f"/workspaces/{ws}/leads/searches", headers=h, json={"keywords": ["cotton yarn"], "limit": 10})
    assert (await client.get(f"/workspaces/{ws}/leads/searches/{r2.json()['id']}", headers=h)).json()["result_count"] == 0

    usage = (await client.get(f"/workspaces/{ws}/usage", headers=h)).json()
    assert usage["enrichments"] >= 1 and usage["lead_searches"] >= 1 and usage["llm_tokens"] >= 30


async def test_permissions_and_tenant_isolation(client, web, llm):
    a = await signup(client)
    b = await signup(client)
    r = await client.post(f"/workspaces/{a['ws']}/leads/candidates", headers=a["headers"], json={"website": "hamburg-yarn.de"})
    assert r.status_code == 201, r.text
    cid = r.json()["id"]
    assert (await client.post(f"/workspaces/{a['ws']}/leads/candidates", headers=a["headers"],
                              json={"website": "https://www.hamburg-yarn.de/"})).status_code == 409
    # B cannot see or act on A's lead, even through its own workspace URL
    assert (await client.get(f"/workspaces/{b['ws']}/leads/candidates/{cid}", headers=b["headers"])).status_code == 404
    assert (await client.post(f"/workspaces/{b['ws']}/leads/candidates/{cid}/accept", headers=b["headers"])).status_code == 404
    assert (await client.get(f"/workspaces/{a['ws']}/leads/candidates/{cid}", headers=b["headers"])).status_code in (403, 404)
    jobs_b = (await client.get(f"/workspaces/{b['ws']}/leads/jobs", headers=b["headers"])).json()
    assert jobs_b == []
    # Agents can review but not configure the ICP or start paid searches
    inv = await client.post(f"/workspaces/{a['ws']}/invitations", headers=a["headers"], json={"email": "agent@example.com", "role": "agent"})
    assert inv.status_code == 201, inv.text
    ag = await signup(client, email="agent@example.com")
    acc = await client.post("/invitations/accept", headers=ag["headers"], json={"token": inv.json()["token"]})
    assert acc.status_code == 200, acc.text
    assert (await client.put(f"/workspaces/{a['ws']}/leads/icp", headers=ag["headers"], json={})).status_code == 403
    assert (await client.post(f"/workspaces/{a['ws']}/leads/searches", headers=ag["headers"], json={"keywords": ["x"]})).status_code == 403
    assert (await client.post(f"/workspaces/{a['ws']}/leads/candidates/{cid}/reject", headers=ag["headers"])).status_code == 200


async def test_ai_deferral_keeps_contact_data_and_requeues(client, web):
    from app.main import app
    old = app.state.llm
    app.state.llm = FakeLLM(defer=True)
    try:
        u = await signup(client)
        r = await client.post(f"/workspaces/{u['ws']}/leads/candidates", headers=u["headers"], json={"website": "hamburg-yarn.de"})
        c = (await client.get(f"/workspaces/{u['ws']}/leads/candidates/{r.json()['id']}", headers=u["headers"])).json()
        assert c["enrichment"]["ai_pending"] is True and c["enrichment"]["emails"]
        js = (await client.get(f"/workspaces/{u['ws']}/leads/jobs", headers=u["headers"])).json()
        assert js[0]["status"] == "queued" and js[0]["defers"] == 1 and js[0]["attempts"] == 0
        # Capacity returns: the worker finishes only the AI step (no re-fetch needed)
        app.state.llm = FakeLLM()
        async with db.tx() as conn:
            await conn.execute("UPDATE job_queue SET run_after=now() WHERE id=$1", js[0]["id"])
        assert await jobs.run_due(app.state.llm) >= 1
        c = (await client.get(f"/workspaces/{u['ws']}/leads/candidates/{r.json()['id']}", headers=u["headers"])).json()
        assert "ai_pending" not in c["enrichment"] and c["enrichment"]["industry"] == "Textiles"
    finally:
        app.state.llm = old


async def test_no_sources_configured_fails_search_cleanly(client, monkeypatch, llm):
    monkeypatch.setattr(sources, "CHAIN", sources.SourceChain([sources.BraveSource("brave")]))
    monkeypatch.delenv("BRAVE_API_KEY", raising=False)
    u = await signup(client)
    r = await client.post(f"/workspaces/{u['ws']}/leads/searches", headers=u["headers"], json={"keywords": ["yarn"]})
    sid = r.json()["id"]
    for _ in range(4):  # exhaust retries
        async with db.tx() as conn:
            await conn.execute("UPDATE job_queue SET run_after=now() WHERE workspace_id=$1 AND status='queued'", uuid.UUID(u["ws"]))
        await jobs.run_due(None)
    s = (await client.get(f"/workspaces/{u['ws']}/leads/searches/{sid}", headers=u["headers"])).json()
    assert s["status"] == "failed" and "SEARXNG_URL" in s["error"]


async def test_ssrf_protection(monkeypatch):
    for url in ["http://127.0.0.1/", "http://localhost:8080/", "file:///etc/passwd", "http://user:pw@example.com/", "ftp://x.com"]:
        if url.startswith("http://localhost"):
            monkeypatch.setattr(fetch, "RESOLVER", lambda host: ["127.0.0.1"])
        with pytest.raises(fetch.FetchBlocked):
            await fetch.check_url(url)
    for ip in ["10.0.0.5", "169.254.169.254", "192.168.1.1", "::1"]:
        monkeypatch.setattr(fetch, "RESOLVER", lambda host, ip=ip: [ip])
        with pytest.raises(fetch.FetchBlocked):
            await fetch.check_url("https://evil.example/")
    # A redirect to an internal host is blocked at the hop
    monkeypatch.setattr(fetch, "RESOLVER", lambda host: ["127.0.0.1"] if host == "internal.test" else ["93.184.216.34"])
    t = httpx.MockTransport(lambda r: httpx.Response(302, headers={"location": "http://internal.test/admin"}))
    async with fetch.Fetcher(t) as f:
        with pytest.raises(fetch.FetchBlocked):
            await f.get("https://public.example/")


async def test_extract_filters_foreign_and_junk_emails():
    p = parse('<p>a@site.in b@gmail.com c@other.com logo@2x.png</p><a href="tel:+91 98450 12345">x</a>'
              '<a href="https://linkedin.com/in/person">me</a>', "https://www.site.in/", "IN")
    assert set(p["emails"]) == {"a@site.in", "b@gmail.com"}
    assert p["phones"] == ["+919845012345"] and "linkedin" not in p["social"]


async def test_country_guess_and_english_alternate():
    from app.modules.leads.extract import guess_country
    assert guess_country("firma.de", []) == "DE"
    assert guess_country("shop.co.uk", []) == "GB"
    assert guess_country("trade.com", ["+971501234567", "+971 4 123 4567"]) == "AE"
    assert guess_country("trade.com", []) is None
    p = parse('<html lang="de"><head><link rel="alternate" hreflang="en" href="/en/"></head><body>Garn</body></html>',
              "https://garn.de/", "DE")
    assert p["en_url"] == "https://garn.de/en/" and p["lang"] == "de"


async def test_obfuscated_emails_are_found():
    p = parse("<p>Mail: info (at) garn-handel.de, vertrieb[at]garn-handel[dot]de</p>", "https://garn-handel.de/", "DE")
    assert set(p["emails"]) == {"info@garn-handel.de", "vertrieb@garn-handel.de"}

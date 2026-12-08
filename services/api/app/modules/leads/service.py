"""Lead discovery + enrichment jobs (run by the worker)."""
from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import UUID

from app.core import db, jobs
from app.llm.gateway import AllProvidersFailed, DeferToQueue
from app.modules.leads import extract, fetch, scoring, sources

log = logging.getLogger("growbiz.leads")

COUNTRY_NAMES = {
    "IN": "India", "US": "USA", "GB": "UK", "DE": "Germany", "FR": "France", "IT": "Italy", "ES": "Spain", "NL": "Netherlands",
    "BE": "Belgium", "AE": "UAE", "SA": "Saudi Arabia", "QA": "Qatar", "OM": "Oman", "KW": "Kuwait", "BD": "Bangladesh",
    "LK": "Sri Lanka", "NP": "Nepal", "VN": "Vietnam", "ID": "Indonesia", "MY": "Malaysia", "SG": "Singapore", "TH": "Thailand",
    "JP": "Japan", "KR": "South Korea", "CN": "China", "AU": "Australia", "NZ": "New Zealand", "CA": "Canada", "MX": "Mexico",
    "BR": "Brazil", "ZA": "South Africa", "NG": "Nigeria", "KE": "Kenya", "EG": "Egypt", "TR": "Turkey", "PL": "Poland",
    "SE": "Sweden", "DK": "Denmark", "PT": "Portugal", "IE": "Ireland", "CH": "Switzerland", "AT": "Austria", "RU": "Russia",
}
# Marketplaces, directories and social sites: not companies themselves.
SKIP_DOMAINS = (
    "indiamart.com", "tradeindia.com", "exportersindia.com", "alibaba.com", "aliexpress.com", "made-in-china.com",
    "globalsources.com", "ec21.com", "tradekey.com", "go4worldbusiness.com", "kompass.com", "europages.com",
    "volza.com", "zaubacorp.com", "justdial.com", "sulekha.com", "yellowpages.com", "yelp.com", "dnb.com",
    "crunchbase.com", "bloomberg.com", "linkedin.com", "facebook.com", "instagram.com", "twitter.com", "x.com",
    "youtube.com", "wikipedia.org", "amazon.com", "amazon.in", "flipkart.com", "ebay.com", "etsy.com", "pinterest.com",
    "reddit.com", "quora.com", "medium.com", "google.com", "naukri.com", "glassdoor.com", "indeed.com", "gov.in",
    "thomasnet.com", "panjiva.com", "importgenius.com", "tradesparq.com", "exportgenius.in", "seair.co.in",
)
BUSINESS_TYPES = list(scoring.BUYER_WORDS)


def is_directory(domain: str) -> bool:
    return any(domain == d or domain.endswith("." + d) for d in SKIP_DOMAINS)


def build_queries(criteria: dict[str, Any]) -> list[tuple[str, str | None]]:
    kws = [k.strip() for k in criteria.get("keywords") or [] if k.strip()][:4]
    types = (criteria.get("buyer_types") or ["importer"])[:3]
    countries = (criteria.get("countries") or [None])[:4]
    out: list[tuple[str, str | None]] = []
    for c in countries:
        place = COUNTRY_NAMES.get(c, c) if c else ""
        for k in kws:
            for t in types:
                q = f"{k} {t} {place}".strip()
                out.append((q + " -site:indiamart.com -site:alibaba.com", c))
    return out[:12]


def clean_name(title: str, domain: str) -> str:
    name = re.split(r"\s[|\-–:·]\s|\s[|–·]\s?", title.strip())[0].strip()
    if not name or len(name) > 80 or name.lower().startswith(("home", "welcome")):
        name = domain.split(".")[0].replace("-", " ").title()
    return name[:160]


async def _icp(conn, workspace_id: UUID) -> dict[str, Any]:
    s = await conn.fetchval("SELECT settings FROM workspace_settings WHERE workspace_id=$1", workspace_id) or {}
    return s.get("icp") or {}


async def _meter(conn, workspace_id: UUID, meter: str, qty: float, detail: dict[str, Any]) -> None:
    await conn.execute("INSERT INTO usage_records(workspace_id, meter, quantity, detail) VALUES ($1,$2,$3,$4)",
                       workspace_id, meter, qty, detail)


# ------------------------------------------------------------------------ discovery
async def run_search(workspace_id: UUID, payload: dict[str, Any], ctx: jobs.JobContext) -> None:
    search_id = UUID(payload["search_id"])
    async with db.tenant_tx(workspace_id) as conn:
        s = await conn.fetchrow("UPDATE lead_searches SET status='running' WHERE id=$1 RETURNING *", search_id)
        if not s:
            return
        icp = await _icp(conn, workspace_id)
    criteria = s["criteria"]
    limit = int(criteria.get("limit") or 30)
    queries = build_queries(criteria)
    per_query = max(5, min(20, limit // max(1, len(queries)) + 5))
    found: dict[str, tuple[sources.Hit, str | None]] = {}
    calls = 0
    for q, country in queries:
        if len(found) >= limit:
            break
        try:
            hits = await sources.CHAIN.search(q, country, per_query)
        except sources.NoSourceAvailable:
            if found:
                break  # keep what we have; quota ran out part-way
            raise  # nothing found yet: the job retries later
        calls += 1
        for h in hits:
            dom = extract.registered_domain(h.url)
            if not dom or is_directory(dom) or dom in found:
                continue
            found[dom] = (h, country)
            if len(found) >= limit:
                break

    created: list[UUID] = []
    async with db.tenant_tx(workspace_id) as conn:
        known = {r["domain"] for r in await conn.fetch(
            "SELECT domain::text FROM lead_candidates WHERE domain = ANY($1::citext[]) "
            "UNION SELECT domain::text FROM crm_companies WHERE domain = ANY($1::citext[])", list(found))}
        for dom, (h, country) in found.items():
            if dom in known:
                continue
            cand = {"name": clean_name(h.title, dom), "description": h.snippet[:600], "country": country, "enrichment": {}}
            sc, reasons = scoring.score(cand, icp)
            cid = await conn.fetchval(
                "INSERT INTO lead_candidates(workspace_id, search_id, name, domain, website, country, description, source, source_url, "
                "score, score_reasons, enrich_status) VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,'queued') "
                "ON CONFLICT (workspace_id, domain) WHERE domain IS NOT NULL DO NOTHING RETURNING id",
                workspace_id, search_id, cand["name"], dom, f"https://{dom}", country, cand["description"],
                f"search:{h.source}", h.url, sc, reasons)
            if cid:
                created.append(cid)
        await conn.execute("UPDATE lead_searches SET status='done', result_count=$2, finished_at=now(), error=NULL WHERE id=$1",
                           search_id, len(created))
        await _meter(conn, workspace_id, "lead_searches", calls, {"search_id": str(search_id), "found": len(created)})
    for cid in created:
        await jobs.enqueue(workspace_id, "leads.enrich_candidate", {"candidate_id": str(cid)}, priority="background")


async def search_failed(workspace_id: UUID, payload: dict[str, Any], error: BaseException) -> None:
    async with db.tenant_tx(workspace_id) as conn:
        await conn.execute("UPDATE lead_searches SET status='failed', error=$2, finished_at=now() WHERE id=$1",
                           UUID(payload["search_id"]), str(error)[:300])


# ----------------------------------------------------------------------- enrichment
AI_PROMPT = """You classify a company from its own website text for a B2B sales team.
Return ONLY JSON: {"summary": "<= 40 words, what they do", "industry": "...", "products": ["up to 6"],
"business_type": one of %s, "country": "ISO 3166 alpha-2 code or null"}.
Use only the text given. If unsure, use null."""


async def enrich_site(website: str, country: str | None, transport=None) -> dict[str, Any]:
    """Fetch homepage + up to two contact/about pages. Raises fetch.FetchBlocked."""
    out: dict[str, Any] = {"emails": [], "phones": [], "whatsapp": [], "social": {}, "pages": [], "reachable": False}
    seen_email: set[str] = set()
    async with fetch.Fetcher(transport) as f:
        home = await f.get(website)
        if home.status >= 400:
            out["http_status"] = home.status
            return out
        out["reachable"] = True
        parsed = extract.parse(home.text, home.url, country)
        out.update(name=parsed["name"], description=parsed["description"], text_sample=parsed["text"][:1500])
        texts = [parsed["text"]]
        pages = [(home.url, parsed)]
        out["language"] = parsed["lang"] or None
        extra = parsed["contact_pages"][:2]
        if parsed["en_url"]:  # multilingual sites: read the English version too
            try:
                en = await f.get(parsed["en_url"])
                if en.status < 400 and "html" in en.content_type.lower():
                    pe = extract.parse(en.text, en.url, country)
                    pages.append((en.url, pe))
                    texts.insert(0, pe["text"])
                    out["description"] = pe["description"] or out["description"]
                    extra = pe["contact_pages"][:2] or extra
            except Exception:  # noqa: BLE001
                pass
        done = {p["page_key"] for _, p in pages}
        for u in extra:
            if extract.page_key(u) in done:
                continue
            try:
                pg = await f.get(u)
            except (fetch.FetchBlocked, Exception):  # noqa: BLE001 - one bad page never stops enrichment
                continue
            if pg.status < 400 and "html" in pg.content_type.lower():
                p2 = extract.parse(pg.text, pg.url, country)
                pages.append((pg.url, p2))
                texts.append(p2["text"])
    for url, p in pages:
        out["pages"].append(url)
        for e, kind in p["emails"].items():
            if e not in seen_email:
                seen_email.add(e)
                out["emails"].append({"value": e, "type": kind, "source_url": url})
        for ph in p["phones"]:
            if ph not in {x["value"] for x in out["phones"]}:
                out["phones"].append({"value": ph, "source_url": url})
        for w in p["whatsapp"]:
            if w not in {x["value"] for x in out["whatsapp"]}:
                out["whatsapp"].append({"value": w, "source_url": url})
        for k, v in p["social"].items():
            out["social"].setdefault(k, v)
    out["emails"] = out["emails"][:8]
    out["text_sample"] = " ".join(texts)[:3000]
    if not country:
        out["country"] = extract.guess_country(extract.registered_domain(website), [x["value"] for x in out["phones"]])
    out["phones"] = out["phones"][:6]
    out["_text"] = "\n".join(texts)[:5000]
    return out


async def classify(llm, workspace_id: UUID, name: str, text: str) -> dict[str, Any]:
    """AI summary at background priority. Raises DeferToQueue when capacity is low."""
    try:
        res = await llm.chat(
            [{"role": "system", "content": AI_PROMPT % json.dumps(BUSINESS_TYPES)},
             {"role": "user", "content": f"Company: {name}\n\nWebsite text:\n{text[:5000]}"}],
            tier="fast", priority="background", temperature=0, max_tokens=300, response_format={"type": "json_object"})
    except AllProvidersFailed as e:
        return {"ai_error": str(e)[:200]}
    m = re.search(r"\{.*\}", res.text, re.S)
    try:
        data = json.loads(m.group(0)) if m else {}
    except ValueError:
        data = {}
    out: dict[str, Any] = {"ai": {"provider": res.provider, "model": res.model}}
    if isinstance(data.get("summary"), str):
        out["summary"] = data["summary"][:400]
    if isinstance(data.get("industry"), str):
        out["industry"] = data["industry"][:80]
    if isinstance(data.get("products"), list):
        out["products"] = [str(p)[:60] for p in data["products"][:6]]
    if data.get("business_type") in BUSINESS_TYPES:
        out["business_type"] = data["business_type"]
    if isinstance(data.get("country"), str) and re.fullmatch(r"[A-Za-z]{2}", data["country"]):
        out["country"] = data["country"].upper()
    tokens = (res.usage or {}).get("total_tokens")
    if tokens:
        async with db.tenant_tx(workspace_id) as conn:
            await _meter(conn, workspace_id, "llm_tokens", tokens, {"provider": res.provider, "purpose": "lead_enrichment"})
    return out


async def _enrich_and_classify(workspace_id: UUID, website: str, country: str | None, existing: dict[str, Any],
                               enriched_at: datetime | None, llm) -> tuple[dict[str, Any], str]:
    """Returns (enrichment, status). Reuses a fresh fetch when only the AI step is pending."""
    fresh = enriched_at and datetime.now(timezone.utc) - enriched_at < timedelta(days=1)
    if existing.get("ai_pending") and fresh:
        enr = dict(existing)
    else:
        try:
            enr = await enrich_site(website, country, TRANSPORT)
        except fetch.FetchBlocked as e:
            return {"blocked_reason": str(e)}, "blocked"
    text = enr.pop("_text", "") or existing.get("_text", "")
    if enr.get("reachable") and text:
        try:
            enr.update(await classify(llm, workspace_id, enr.get("name") or website, text))
            enr.pop("ai_pending", None)
        except DeferToQueue:
            enr["ai_pending"] = True
            enr["_text"] = text[:5000]
            raise _Deferred(enr) from None
    return enr, "done" if enr.get("reachable") else "failed"


class _Deferred(DeferToQueue):
    def __init__(self, enrichment: dict[str, Any]):
        super().__init__("AI capacity low; contact data saved, summary deferred")
        self.enrichment = enrichment


TRANSPORT = None  # tests inject an httpx mock transport


async def enrich_candidate(workspace_id: UUID, payload: dict[str, Any], ctx: jobs.JobContext) -> None:
    cid = UUID(payload["candidate_id"])
    async with db.tenant_tx(workspace_id) as conn:
        c = await conn.fetchrow("SELECT * FROM lead_candidates WHERE id=$1", cid)
        if not c or not c["website"]:
            return
    deferred: _Deferred | None = None
    try:
        enr, status = await _enrich_and_classify(workspace_id, c["website"], c["country"], dict(c["enrichment"] or {}),
                                                 c["enriched_at"], ctx.llm)
    except _Deferred as d:
        deferred, enr, status = d, d.enrichment, "done"
    async with db.tenant_tx(workspace_id) as conn:
        icp = await _icp(conn, workspace_id)
        cand = {**dict(c), "enrichment": enr}
        sc, reasons = scoring.score(cand, icp)
        name = c["name"]
        auto = (c["domain"] or "").split(".")[0].replace("-", " ")
        if enr.get("name") and (name.lower() == auto or len(name) < 3):
            name = enr["name"]
        await conn.execute(
            "UPDATE lead_candidates SET enrichment=$2, enrich_status=$3, enriched_at=now(), score=$4, score_reasons=$5, "
            "name=$6, description=COALESCE(NULLIF($7,''), description), country=COALESCE(country, $8), updated_at=now() WHERE id=$1",
            cid, enr, status, sc, reasons, name, enr.get("summary") or enr.get("description") or "", enr.get("country"))
        if status == "done" and not deferred:
            await _meter(conn, workspace_id, "enrichments", 1, {"candidate_id": str(cid)})
    if deferred:
        raise deferred


async def enrich_failed(workspace_id: UUID, payload: dict[str, Any], error: BaseException) -> None:
    async with db.tenant_tx(workspace_id) as conn:
        if "candidate_id" in payload:
            await conn.execute("UPDATE lead_candidates SET enrich_status='failed', updated_at=now() WHERE id=$1",
                               UUID(payload["candidate_id"]))


async def enrich_company(workspace_id: UUID, payload: dict[str, Any], ctx: jobs.JobContext) -> None:
    """Enrich a CRM company. Fills only blank fields; never overwrites what users typed."""
    co_id = UUID(payload["company_id"])
    async with db.tenant_tx(workspace_id) as conn:
        co = await conn.fetchrow("SELECT * FROM crm_companies WHERE id=$1", co_id)
    if not co:
        return
    website = co["website"] or (f"https://{co['domain']}" if co["domain"] else None)
    if not website:
        return
    deferred = None
    try:
        enr, _status = await _enrich_and_classify(workspace_id, website, co["country"], dict(co["enrichment"] or {}),
                                                  co["enriched_at"], ctx.llm)
    except _Deferred as d:
        deferred, enr = d, d.enrichment
    phone = (enr.get("phones") or [{}])[0].get("value")
    async with db.tenant_tx(workspace_id) as conn:
        await conn.execute(
            "UPDATE crm_companies SET enrichment=$2, enriched_at=now(), website=COALESCE(website,$3), "
            "domain=COALESCE(domain,$4), industry=COALESCE(industry,$5), country=COALESCE(country,$6), phone=COALESCE(phone,$7), "
            "updated_at=now() WHERE id=$1",
            co_id, enr, website, extract.registered_domain(website), enr.get("industry"), enr.get("country"), phone)
        if enr.get("reachable") and not deferred:
            await _meter(conn, workspace_id, "enrichments", 1, {"company_id": str(co_id)})
    if deferred:
        raise deferred


jobs.register("leads.search", run_search)
jobs.on_failure("leads.search", search_failed)
jobs.register("leads.enrich_candidate", enrich_candidate)
jobs.on_failure("leads.enrich_candidate", enrich_failed)
jobs.register("leads.enrich_company", enrich_company)

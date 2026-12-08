"""Lead discovery and enrichment: describe your ideal customer, run searches across
free search sources, enrich each company from its own public website, score the fit
with reasons, and accept good leads into the CRM in one click.

Compliance: only public business pages are read, robots.txt is respected, marketplaces
and social networks are not scraped, every contact detail keeps its source URL, and
discovered contacts get whatsapp_opt_in=false (outreach policy then requires consent)."""
from __future__ import annotations

from typing import Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field, field_validator

from app.core import audit, db, jobs, permissions
from app.core.deps import WorkspaceAccess, client_ip, workspace_access
from app.modules.crm.common import row_out
from app.modules.leads import service, sources
from app.modules.leads.extract import registered_domain

permissions.register("leads.read", "agent")
permissions.register("leads.review", "agent")
permissions.register("leads.discover", "manager")
permissions.register("leads.configure", "admin")

router = APIRouter(prefix="/workspaces/{workspace_id}/leads", tags=["leads"])
BuyerType = Literal["importer", "distributor", "wholesaler", "retailer", "manufacturer", "brand"]


def _codes(v: list[str]) -> list[str]:
    out = []
    for c in v:
        c = c.strip().upper()
        if len(c) != 2 or not c.isalpha():
            raise ValueError(f"Use 2-letter country codes (IN, DE, AE...): {c!r}")
        out.append(c)
    return out


def _words(v: list[str]) -> list[str]:
    return [w.strip()[:60] for w in v if w.strip()][:20]


# ---------------------------------------------------------------------------- ICP
class IcpIn(BaseModel):
    description: str = Field(default="", max_length=2000)
    keywords: list[str] = Field(default=[], max_length=20)
    countries: list[str] = Field(default=[], max_length=30)
    buyer_types: list[BuyerType] = []
    exclude_keywords: list[str] = Field(default=[], max_length=20)

    @field_validator("countries")
    @classmethod
    def _c(cls, v):
        return _codes(v)

    @field_validator("keywords", "exclude_keywords")
    @classmethod
    def _k(cls, v):
        return _words(v)


@router.get("/icp")
async def get_icp(acc: WorkspaceAccess = Depends(workspace_access)):
    acc.require("leads.read")
    async with db.tenant_tx(acc.workspace_id) as conn:
        s = await conn.fetchval("SELECT settings FROM workspace_settings WHERE workspace_id=$1", acc.workspace_id) or {}
    return s.get("icp") or IcpIn().model_dump()


@router.put("/icp")
async def put_icp(body: IcpIn, request: Request, acc: WorkspaceAccess = Depends(workspace_access)):
    acc.require("leads.configure")
    async with db.tenant_tx(acc.workspace_id) as conn:
        await conn.execute(
            "INSERT INTO workspace_settings(workspace_id, settings) VALUES ($1, jsonb_build_object('icp', $2::jsonb)) "
            "ON CONFLICT (workspace_id) DO UPDATE SET settings = workspace_settings.settings || jsonb_build_object('icp', $2::jsonb), "
            "updated_at=now()", acc.workspace_id, body.model_dump())
        await audit.record(conn, acc.workspace_id, "leads.icp.updated", actor_id=str(acc.user.id), ip=client_ip(request))
    return body.model_dump()


@router.get("/sources")
async def source_status(acc: WorkspaceAccess = Depends(workspace_access)):
    acc.require("leads.configure")
    return sources.CHAIN.status()


# ------------------------------------------------------------------------ searches
class SearchIn(BaseModel):
    name: str | None = Field(default=None, max_length=120)
    keywords: list[str] = Field(min_length=1, max_length=4)
    countries: list[str] = Field(default=[], max_length=4)
    buyer_types: list[BuyerType] = Field(default=["importer"], max_length=3)
    limit: int = Field(default=30, ge=5, le=100)

    @field_validator("countries")
    @classmethod
    def _c(cls, v):
        return _codes(v)

    @field_validator("keywords")
    @classmethod
    def _k(cls, v):
        words = _words(v)
        if not words:
            raise ValueError("Add at least one keyword")
        return words


@router.post("/searches", status_code=201)
async def create_search(body: SearchIn, request: Request, acc: WorkspaceAccess = Depends(workspace_access)):
    acc.require("leads.discover")
    criteria = body.model_dump(exclude={"name"})
    name = body.name or f"{', '.join(body.keywords)} {'/'.join(body.buyer_types)}" + (f" in {', '.join(body.countries)}" if body.countries else "")
    async with db.tenant_tx(acc.workspace_id) as conn:
        running = await conn.fetchval("SELECT count(*) FROM lead_searches WHERE status IN ('queued','running')")
        if running >= 3:
            raise HTTPException(429, "Three searches are already running. Try again when one finishes.")
        s = await conn.fetchrow("INSERT INTO lead_searches(workspace_id, name, criteria, created_by) VALUES ($1,$2,$3,$4) RETURNING *",
                                acc.workspace_id, name[:120], criteria, acc.user.id)
        await audit.record(conn, acc.workspace_id, "leads.search.created", actor_id=str(acc.user.id), target=str(s["id"]),
                           detail=criteria, ip=client_ip(request))
    await jobs.enqueue(acc.workspace_id, "leads.search", {"search_id": str(s["id"])}, priority="normal", max_attempts=4)
    async with db.tenant_tx(acc.workspace_id) as conn:
        return row_out(await conn.fetchrow("SELECT * FROM lead_searches WHERE id=$1", s["id"]))


@router.get("/searches")
async def list_searches(acc: WorkspaceAccess = Depends(workspace_access)):
    acc.require("leads.read")
    async with db.tenant_tx(acc.workspace_id) as conn:
        return [row_out(r) for r in await conn.fetch("SELECT * FROM lead_searches ORDER BY created_at DESC LIMIT 50")]


@router.get("/searches/{search_id}")
async def get_search(search_id: UUID, acc: WorkspaceAccess = Depends(workspace_access)):
    acc.require("leads.read")
    async with db.tenant_tx(acc.workspace_id) as conn:
        r = await conn.fetchrow("SELECT * FROM lead_searches WHERE id=$1", search_id)
    if not r:
        raise HTTPException(404, "Not found")
    return row_out(r)


# ---------------------------------------------------------------------- candidates
def _cand_out(r) -> dict[str, Any]:
    d = row_out(r)
    enr = dict(d.get("enrichment") or {})
    for k in ("_text", "text_sample"):
        enr.pop(k, None)
    d["enrichment"] = enr
    return d


@router.get("/candidates")
async def list_candidates(search_id: UUID | None = None, status: Literal["new", "accepted", "rejected"] | None = "new",
                          min_score: int = 0, limit: int = 50, offset: int = 0, acc: WorkspaceAccess = Depends(workspace_access)):
    acc.require("leads.read")
    limit, offset = max(1, min(limit, 200)), max(0, offset)
    async with db.tenant_tx(acc.workspace_id) as conn:
        rows = await conn.fetch(
            "SELECT *, count(*) OVER() AS total FROM lead_candidates WHERE ($1::uuid IS NULL OR search_id=$1) "
            "AND ($2::text IS NULL OR status=$2) AND score >= $3 ORDER BY score DESC, created_at DESC LIMIT $4 OFFSET $5",
            search_id, status, min_score, limit, offset)
    return {"total": rows[0]["total"] if rows else 0, "items": [{k: v for k, v in _cand_out(r).items() if k != "total"} for r in rows]}


class ManualIn(BaseModel):
    website: str = Field(min_length=4, max_length=300)
    name: str | None = Field(default=None, max_length=160)
    country: str | None = None

    @field_validator("country")
    @classmethod
    def cc(cls, v):
        return _codes([v])[0] if v else None


@router.post("/candidates", status_code=201)
async def add_candidate(body: ManualIn, acc: WorkspaceAccess = Depends(workspace_access)):
    """Add one company by website (e.g. from a trade fair list) and enrich it."""
    acc.require("leads.review")
    url = body.website if "//" in body.website else f"https://{body.website}"
    dom = registered_domain(url)
    if not dom or "." not in dom:
        raise HTTPException(422, "Enter a valid website")
    async with db.tenant_tx(acc.workspace_id) as conn:
        r = await conn.fetchrow(
            "INSERT INTO lead_candidates(workspace_id, name, domain, website, country, source, enrich_status) "
            "VALUES ($1,$2,$3,$4,$5,'manual','queued') ON CONFLICT (workspace_id, domain) WHERE domain IS NOT NULL DO NOTHING RETURNING *",
            acc.workspace_id, body.name or service.clean_name("", dom), dom, f"https://{dom}", body.country)
    if not r:
        raise HTTPException(409, "This company is already in your leads")
    await jobs.enqueue(acc.workspace_id, "leads.enrich_candidate", {"candidate_id": str(r["id"])}, priority="normal")
    async with db.tenant_tx(acc.workspace_id) as conn:
        return _cand_out(await conn.fetchrow("SELECT * FROM lead_candidates WHERE id=$1", r["id"]))


@router.get("/candidates/{candidate_id}")
async def get_candidate(candidate_id: UUID, acc: WorkspaceAccess = Depends(workspace_access)):
    acc.require("leads.read")
    async with db.tenant_tx(acc.workspace_id) as conn:
        r = await conn.fetchrow("SELECT * FROM lead_candidates WHERE id=$1", candidate_id)
    if not r:
        raise HTTPException(404, "Not found")
    return _cand_out(r)


@router.post("/candidates/{candidate_id}/enrich", status_code=202)
async def enrich_candidate(candidate_id: UUID, acc: WorkspaceAccess = Depends(workspace_access)):
    acc.require("leads.review")
    async with db.tenant_tx(acc.workspace_id) as conn:
        if not await conn.fetchval("UPDATE lead_candidates SET enrich_status='queued', enriched_at=NULL WHERE id=$1 RETURNING id", candidate_id):
            raise HTTPException(404, "Not found")
    job_id = await jobs.enqueue(acc.workspace_id, "leads.enrich_candidate", {"candidate_id": str(candidate_id)}, priority="normal")
    return {"job_id": job_id}


@router.post("/candidates/{candidate_id}/reject")
async def reject_candidate(candidate_id: UUID, acc: WorkspaceAccess = Depends(workspace_access)):
    acc.require("leads.review")
    async with db.tenant_tx(acc.workspace_id) as conn:
        r = await conn.fetchrow("UPDATE lead_candidates SET status='rejected', updated_at=now() WHERE id=$1 AND status='new' RETURNING *",
                                candidate_id)
    if not r:
        raise HTTPException(404, "Not found or already reviewed")
    return _cand_out(r)


def _contact_name(email: str, kind: str) -> tuple[str, str | None]:
    local = email.split("@")[0].split("+")[0]
    if kind == "role":
        return local.replace(".", " ").replace("_", " ").title()[:100], "team"
    parts = [p for p in local.replace("_", ".").replace("-", ".").split(".") if p.isalpha()]
    if not parts:
        return local[:100], None
    return parts[0].title()[:100], " ".join(p.title() for p in parts[1:])[:100] or None


@router.post("/candidates/{candidate_id}/accept")
async def accept_candidate(candidate_id: UUID, request: Request, acc: WorkspaceAccess = Depends(workspace_access)):
    """Create (or link) the CRM company and its public contacts. WhatsApp opt-in stays
    false: the outreach policy requires the contact's consent before templates."""
    acc.require("leads.review")
    acc.require("crm.write")
    async with db.tenant_tx(acc.workspace_id) as conn:
        c = await conn.fetchrow("SELECT * FROM lead_candidates WHERE id=$1 FOR UPDATE", candidate_id)
        if not c:
            raise HTTPException(404, "Not found")
        if c["status"] == "accepted" and c["crm_company_id"]:
            return {"candidate": _cand_out(c), "company_id": str(c["crm_company_id"]), "contacts_created": 0}
        enr = c["enrichment"] or {}
        phone = (enr.get("phones") or [{}])[0].get("value")
        co_id = await conn.fetchval("SELECT id FROM crm_companies WHERE domain=$1", c["domain"]) if c["domain"] else None
        if not co_id:
            co_id = await conn.fetchval(
                "INSERT INTO crm_companies(workspace_id, name, domain, website, country, industry, phone, tags, enrichment, enriched_at) "
                "VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10) RETURNING id",
                acc.workspace_id, c["name"], c["domain"], c["website"], enr.get("country") or c["country"], enr.get("industry"),
                phone, ["discovered"], {k: v for k, v in enr.items() if k != "_text"}, c["enriched_at"])
        created = 0
        wa = [w["value"] for w in enr.get("whatsapp") or []]
        phones = wa + [p["value"] for p in enr.get("phones") or [] if p["value"] not in wa]
        emails = sorted(enr.get("emails") or [], key=lambda e: 0 if e.get("type") == "role" else 1)[:3]
        rows: list[tuple[str, str | None, str | None, str | None]] = []
        for i, e in enumerate(emails):
            fn, ln = _contact_name(e["value"], e.get("type", "role"))
            rows.append((fn, ln, e["value"], phones[0] if i == 0 and phones else None))
        if not rows and phones:
            rows.append(("Contact", f"at {c['name']}"[:100], None, phones[0]))
        for fn, ln, email, ph in rows:
            ok = await conn.fetchval(
                "INSERT INTO crm_contacts(workspace_id, company_id, first_name, last_name, email, phone, whatsapp_opt_in, lifecycle, "
                "source, tags) VALUES ($1,$2,$3,$4,$5,$6,false,'lead','lead_discovery',$7) ON CONFLICT DO NOTHING RETURNING id",
                acc.workspace_id, co_id, fn, ln, email, ph, ["discovered"])
            created += 1 if ok else 0
        r = await conn.fetchrow("UPDATE lead_candidates SET status='accepted', crm_company_id=$2, updated_at=now() WHERE id=$1 RETURNING *",
                                candidate_id, co_id)
        await audit.record(conn, acc.workspace_id, "leads.candidate.accepted", actor_id=str(acc.user.id), target=str(candidate_id),
                           detail={"company_id": str(co_id), "contacts": created}, ip=client_ip(request))
    return {"candidate": _cand_out(r), "company_id": str(co_id), "contacts_created": created}


# ------------------------------------------------------------------ CRM enrichment
@router.post("/enrich-company/{company_id}", status_code=202)
async def enrich_crm_company(company_id: UUID, acc: WorkspaceAccess = Depends(workspace_access)):
    acc.require("leads.review")
    async with db.tenant_tx(acc.workspace_id) as conn:
        co = await conn.fetchrow("SELECT website, domain FROM crm_companies WHERE id=$1", company_id)
    if not co:
        raise HTTPException(404, "Not found")
    if not (co["website"] or co["domain"]):
        raise HTTPException(422, "Add the company's website first")
    job_id = await jobs.enqueue(acc.workspace_id, "leads.enrich_company", {"company_id": str(company_id)}, priority="normal")
    return {"job_id": job_id}


@router.get("/jobs")
async def list_jobs(acc: WorkspaceAccess = Depends(workspace_access)):
    acc.require("leads.read")
    async with db.tx() as conn:  # job_queue has no RLS: always filter by workspace
        rows = await conn.fetch(
            "SELECT id, kind, status, priority, attempts, defers, run_after, last_error, created_at, finished_at FROM job_queue "
            "WHERE workspace_id=$1 AND kind LIKE 'leads.%' ORDER BY id DESC LIMIT 30", acc.workspace_id)
    return [row_out(r) for r in rows]

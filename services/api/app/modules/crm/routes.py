"""CRM: companies, contacts (lead -> customer lifecycle), pipelines + stages, deals and
board, activities/tasks, custom fields, CSV import. All queries run inside tenant_tx,
so Postgres row-level security scopes every row to the caller's workspace."""
from __future__ import annotations

import csv
import io
from datetime import date, datetime
from typing import Any, Literal
from uuid import UUID

import asyncpg
from fastapi import APIRouter, Depends, File, HTTPException, Query, Request, UploadFile, status
from pydantic import BaseModel, EmailStr, Field

from app.core import audit, db, events, permissions
from app.core.deps import WorkspaceAccess, client_ip, resolve_role, workspace_access
from app.modules.crm.common import build_update, fk_error, normalize_phone, row_out, validate_custom

permissions.register("crm.read", "viewer")
permissions.register("crm.write", "agent")
permissions.register("crm.delete", "manager")
permissions.register("crm.import", "manager")
permissions.register("crm.configure", "admin")

router = APIRouter(prefix="/workspaces/{workspace_id}/crm", tags=["crm"])

Lifecycle = Literal["lead", "prospect", "customer", "partner", "lost"]

# ---------------------------------------------------------------------------- pipelines
EXPORT_STAGES = [("Inquiry", "open", 10), ("Qualified", "open", 20), ("Quotation sent", "open", 40),
                 ("Sample / negotiation", "open", 60), ("PO received", "open", 85),
                 ("Order confirmed", "won", 100), ("Lost", "lost", 0)]
GENERAL_STAGES = [("New", "open", 10), ("Qualified", "open", 25), ("Proposal", "open", 50),
                  ("Negotiation", "open", 75), ("Won", "won", 100), ("Lost", "lost", 0)]


async def ensure_default_pipeline(conn: asyncpg.Connection, workspace_id: UUID) -> UUID:
    pid = await conn.fetchval("SELECT id FROM crm_pipelines WHERE is_default")
    if pid:
        return pid
    pack = await conn.fetchval("SELECT industry_pack FROM workspaces WHERE id=$1", workspace_id)
    stages = EXPORT_STAGES if pack in ("manufacturer", "exporter", "distributor") else GENERAL_STAGES
    pid = await conn.fetchval(
        "INSERT INTO crm_pipelines(workspace_id, name, is_default) VALUES ($1,$2,true) RETURNING id",
        workspace_id, "Export sales" if stages is EXPORT_STAGES else "Sales",
    )
    for pos, (name, kind, prob) in enumerate(stages):
        await conn.execute(
            "INSERT INTO crm_stages(workspace_id, pipeline_id, name, position, kind, probability) VALUES ($1,$2,$3,$4,$5,$6)",
            workspace_id, pid, name, pos, kind, prob,
        )
    return pid


async def _on_workspace_created(_event: str, payload: dict[str, Any]) -> None:
    wid = UUID(payload["workspace_id"])
    async with db.tenant_tx(wid) as conn:
        await ensure_default_pipeline(conn, wid)


def setup_module(_app) -> None:
    events.subscribe("org.created", _on_workspace_created)
    events.subscribe("workspace.client_created", _on_workspace_created)


class StageIn(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    kind: Literal["open", "won", "lost"] = "open"
    probability: int = Field(default=0, ge=0, le=100)


class PipelineIn(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    stages: list[StageIn] = Field(min_length=2, max_length=20)


async def _pipelines(conn) -> list[dict]:
    ps = await conn.fetch("SELECT * FROM crm_pipelines ORDER BY is_default DESC, created_at")
    st = await conn.fetch("SELECT * FROM crm_stages ORDER BY position")
    return [{**row_out(p), "stages": [row_out(s) for s in st if s["pipeline_id"] == p["id"]]} for p in ps]


@router.get("/pipelines")
async def list_pipelines(acc: WorkspaceAccess = Depends(workspace_access)):
    acc.require("crm.read")
    async with db.tenant_tx(acc.workspace_id) as conn:
        await ensure_default_pipeline(conn, acc.workspace_id)
        return await _pipelines(conn)


@router.post("/pipelines", status_code=201)
async def create_pipeline(body: PipelineIn, acc: WorkspaceAccess = Depends(workspace_access)):
    acc.require("crm.configure")
    if not any(s.kind == "won" for s in body.stages) or not any(s.kind == "lost" for s in body.stages):
        raise HTTPException(422, "A pipeline needs one 'won' and one 'lost' stage")
    async with db.tenant_tx(acc.workspace_id) as conn:
        pid = await conn.fetchval("INSERT INTO crm_pipelines(workspace_id, name) VALUES ($1,$2) RETURNING id", acc.workspace_id, body.name)
        for pos, s in enumerate(body.stages):
            await conn.execute(
                "INSERT INTO crm_stages(workspace_id, pipeline_id, name, position, kind, probability) VALUES ($1,$2,$3,$4,$5,$6)",
                acc.workspace_id, pid, s.name, pos, s.kind, s.probability,
            )
        return next(p for p in await _pipelines(conn) if p["id"] == str(pid))


# ---------------------------------------------------------------------------- custom fields
class FieldDefIn(BaseModel):
    entity: Literal["company", "contact", "deal"]
    key: str = Field(pattern=r"^[a-z][a-z0-9_]{0,39}$")
    label: str = Field(min_length=1, max_length=80)
    type: Literal["text", "number", "date", "boolean", "select"]
    options: list[str] = []
    required: bool = False


@router.get("/fields")
async def list_fields(acc: WorkspaceAccess = Depends(workspace_access)):
    acc.require("crm.read")
    async with db.tenant_tx(acc.workspace_id) as conn:
        return [row_out(r) for r in await conn.fetch("SELECT * FROM crm_field_defs ORDER BY entity, key")]


@router.post("/fields", status_code=201)
async def create_field(body: FieldDefIn, acc: WorkspaceAccess = Depends(workspace_access)):
    acc.require("crm.configure")
    if body.type == "select" and not body.options:
        raise HTTPException(422, "A select field needs options")
    async with db.tenant_tx(acc.workspace_id) as conn:
        try:
            r = await conn.fetchrow(
                "INSERT INTO crm_field_defs(workspace_id, entity, key, label, type, options, required) VALUES ($1,$2,$3,$4,$5,$6,$7) RETURNING *",
                acc.workspace_id, body.entity, body.key, body.label, body.type, body.options, body.required,
            )
        except asyncpg.UniqueViolationError:
            raise HTTPException(status.HTTP_409_CONFLICT, "That field already exists") from None
    return row_out(r)


# ---------------------------------------------------------------------------- shared
async def _check_owner(acc: WorkspaceAccess, owner_id: UUID | None) -> None:
    if owner_id and not await resolve_role(owner_id, acc.workspace_id):
        raise HTTPException(422, "Owner must be a member of this workspace")


def _page(limit: int, offset: int) -> tuple[int, int]:
    return min(max(limit, 1), 200), max(offset, 0)


async def _write(conn, sql: str, *args):
    try:
        return await conn.fetchrow(sql, *args)
    except (asyncpg.UniqueViolationError, asyncpg.ForeignKeyViolationError) as e:
        raise fk_error(e) from None


# ---------------------------------------------------------------------------- companies
class CompanyIn(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    domain: str | None = Field(default=None, max_length=253)
    industry: str | None = None
    country: str | None = Field(default=None, max_length=2)
    city: str | None = None
    gstin: str | None = Field(default=None, pattern=r"^[0-9]{2}[A-Z0-9]{13}$")
    phone: str | None = None
    website: str | None = None
    size_band: str | None = None
    owner_user_id: UUID | None = None
    tags: list[str] = []
    custom: dict[str, Any] = {}


class CompanyPatch(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=200)
    domain: str | None = None
    industry: str | None = None
    country: str | None = Field(default=None, max_length=2)
    city: str | None = None
    gstin: str | None = Field(default=None, pattern=r"^[0-9]{2}[A-Z0-9]{13}$")
    phone: str | None = None
    website: str | None = None
    size_band: str | None = None
    owner_user_id: UUID | None = None
    tags: list[str] | None = None
    custom: dict[str, Any] | None = None


COMPANY_COLS = set(CompanyPatch.model_fields)


def _clean_domain(d: str | None) -> str | None:
    if not d:
        return None
    d = d.strip().lower().removeprefix("https://").removeprefix("http://").removeprefix("www.").split("/")[0]
    return d or None


@router.post("/companies", status_code=201)
async def create_company(body: CompanyIn, request: Request, acc: WorkspaceAccess = Depends(workspace_access)):
    acc.require("crm.write")
    await _check_owner(acc, body.owner_user_id)
    async with db.tenant_tx(acc.workspace_id) as conn:
        custom = await validate_custom(conn, "company", body.custom, partial=False)
        r = await _write(
            conn,
            "INSERT INTO crm_companies(workspace_id, name, domain, industry, country, city, gstin, phone, website, size_band, "
            "owner_user_id, tags, custom) VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13) RETURNING *",
            acc.workspace_id, body.name.strip(), _clean_domain(body.domain), body.industry,
            body.country.upper() if body.country else None, body.city, body.gstin, normalize_phone(body.phone),
            body.website, body.size_band, body.owner_user_id, body.tags, custom,
        )
        await audit.record(conn, acc.workspace_id, "crm.company.created", actor_id=str(acc.user.id), target=str(r["id"]), ip=client_ip(request))
    await events.publish("crm.company.created", {"workspace_id": str(acc.workspace_id), "company_id": str(r["id"])})
    return row_out(r)


@router.get("/companies")
async def list_companies(q: str | None = None, limit: int = 50, offset: int = 0, acc: WorkspaceAccess = Depends(workspace_access)):
    acc.require("crm.read")
    limit, offset = _page(limit, offset)
    async with db.tenant_tx(acc.workspace_id) as conn:
        rows = await conn.fetch(
            "SELECT *, count(*) OVER() AS total FROM crm_companies "
            "WHERE ($1::text IS NULL OR name ILIKE '%'||$1||'%' OR domain::text ILIKE '%'||$1||'%') "
            "ORDER BY created_at DESC LIMIT $2 OFFSET $3",
            q, limit, offset,
        )
    return {"total": rows[0]["total"] if rows else 0, "items": [{k: v for k, v in row_out(r).items() if k != "total"} for r in rows]}


@router.get("/companies/{company_id}")
async def get_company(company_id: UUID, acc: WorkspaceAccess = Depends(workspace_access)):
    acc.require("crm.read")
    async with db.tenant_tx(acc.workspace_id) as conn:
        c = row_out(await conn.fetchrow("SELECT * FROM crm_companies WHERE id=$1", company_id))
        c["contacts"] = [row_out(r) for r in await conn.fetch("SELECT * FROM crm_contacts WHERE company_id=$1 ORDER BY first_name", company_id)]
        c["deals"] = [row_out(r) for r in await conn.fetch("SELECT * FROM crm_deals WHERE company_id=$1 ORDER BY created_at DESC", company_id)]
    return c


@router.patch("/companies/{company_id}")
async def update_company(company_id: UUID, body: CompanyPatch, acc: WorkspaceAccess = Depends(workspace_access)):
    acc.require("crm.write")
    ch = body.model_dump(exclude_unset=True)
    await _check_owner(acc, ch.get("owner_user_id"))
    async with db.tenant_tx(acc.workspace_id) as conn:
        if "custom" in ch:
            cur = await conn.fetchval("SELECT custom FROM crm_companies WHERE id=$1", company_id) or {}
            ch["custom"] = await validate_custom(conn, "company", {**cur, **(ch["custom"] or {})}, partial=True)
        if "phone" in ch:
            ch["phone"] = normalize_phone(ch["phone"])
        if "domain" in ch:
            ch["domain"] = _clean_domain(ch["domain"])
        sql, args = build_update("crm_companies", COMPANY_COLS, ch, company_id)
        return row_out(await _write(conn, sql, *args))


@router.delete("/companies/{company_id}", status_code=204)
async def delete_company(company_id: UUID, request: Request, acc: WorkspaceAccess = Depends(workspace_access)):
    acc.require("crm.delete")
    async with db.tenant_tx(acc.workspace_id) as conn:
        if not await conn.fetchval("DELETE FROM crm_companies WHERE id=$1 RETURNING id", company_id):
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Not found")
        await audit.record(conn, acc.workspace_id, "crm.company.deleted", actor_id=str(acc.user.id), target=str(company_id), ip=client_ip(request))


# ---------------------------------------------------------------------------- contacts
class ContactIn(BaseModel):
    first_name: str = Field(min_length=1, max_length=100)
    last_name: str | None = Field(default=None, max_length=100)
    email: EmailStr | None = None
    phone: str | None = None
    whatsapp_opt_in: bool = False
    title: str | None = None
    language: str = "en"
    lifecycle: Lifecycle = "lead"
    source: str | None = None
    company_id: UUID | None = None
    owner_user_id: UUID | None = None
    tags: list[str] = []
    custom: dict[str, Any] = {}


class ContactPatch(BaseModel):
    first_name: str | None = Field(default=None, min_length=1, max_length=100)
    last_name: str | None = None
    email: EmailStr | None = None
    phone: str | None = None
    whatsapp_opt_in: bool | None = None
    email_opt_out: bool | None = None
    title: str | None = None
    language: str | None = None
    lifecycle: Lifecycle | None = None
    source: str | None = None
    company_id: UUID | None = None
    owner_user_id: UUID | None = None
    tags: list[str] | None = None
    custom: dict[str, Any] | None = None


CONTACT_COLS = set(ContactPatch.model_fields)


@router.post("/contacts", status_code=201)
async def create_contact(body: ContactIn, request: Request, acc: WorkspaceAccess = Depends(workspace_access)):
    acc.require("crm.write")
    await _check_owner(acc, body.owner_user_id)
    phone = normalize_phone(body.phone)
    async with db.tenant_tx(acc.workspace_id) as conn:
        custom = await validate_custom(conn, "contact", body.custom, partial=False)
        r = await _write(
            conn,
            "INSERT INTO crm_contacts(workspace_id, company_id, first_name, last_name, email, phone, whatsapp_opt_in, title, "
            "language, lifecycle, source, owner_user_id, tags, custom) VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14) RETURNING *",
            acc.workspace_id, body.company_id, body.first_name.strip(), body.last_name, body.email, phone, body.whatsapp_opt_in,
            body.title, body.language, body.lifecycle, body.source, body.owner_user_id or acc.user.id, body.tags, custom,
        )
        await audit.record(conn, acc.workspace_id, "crm.contact.created", actor_id=str(acc.user.id), target=str(r["id"]), ip=client_ip(request))
    await events.publish("crm.contact.created", {"workspace_id": str(acc.workspace_id), "contact_id": str(r["id"]), "lifecycle": body.lifecycle})
    return row_out(r)


@router.get("/contacts")
async def list_contacts(
    q: str | None = None,
    lifecycle: Lifecycle | None = None,
    company_id: UUID | None = None,
    tag: str | None = None,
    limit: int = 50,
    offset: int = 0,
    acc: WorkspaceAccess = Depends(workspace_access),
):
    acc.require("crm.read")
    limit, offset = _page(limit, offset)
    async with db.tenant_tx(acc.workspace_id) as conn:
        rows = await conn.fetch(
            "SELECT *, count(*) OVER() AS total FROM crm_contacts WHERE "
            "($1::text IS NULL OR (first_name || ' ' || coalesce(last_name,'')) ILIKE '%'||$1||'%' "
            "  OR email::text ILIKE '%'||$1||'%' OR phone LIKE '%'||$1||'%') "
            "AND ($2::text IS NULL OR lifecycle=$2) AND ($3::uuid IS NULL OR company_id=$3) AND ($4::text IS NULL OR $4 = ANY(tags)) "
            "ORDER BY created_at DESC LIMIT $5 OFFSET $6",
            q, lifecycle, company_id, tag, limit, offset,
        )
    return {"total": rows[0]["total"] if rows else 0, "items": [{k: v for k, v in row_out(r).items() if k != "total"} for r in rows]}


@router.get("/contacts/{contact_id}")
async def get_contact(contact_id: UUID, acc: WorkspaceAccess = Depends(workspace_access)):
    acc.require("crm.read")
    async with db.tenant_tx(acc.workspace_id) as conn:
        c = row_out(await conn.fetchrow("SELECT * FROM crm_contacts WHERE id=$1", contact_id))
        c["deals"] = [row_out(r) for r in await conn.fetch("SELECT * FROM crm_deals WHERE contact_id=$1 ORDER BY created_at DESC", contact_id)]
        c["activities"] = [row_out(r) for r in await conn.fetch(
            "SELECT * FROM crm_activities WHERE contact_id=$1 ORDER BY created_at DESC LIMIT 50", contact_id)]
    return c


@router.patch("/contacts/{contact_id}")
async def update_contact(contact_id: UUID, body: ContactPatch, acc: WorkspaceAccess = Depends(workspace_access)):
    acc.require("crm.write")
    ch = body.model_dump(exclude_unset=True)
    await _check_owner(acc, ch.get("owner_user_id"))
    if "phone" in ch:
        ch["phone"] = normalize_phone(ch["phone"])
    async with db.tenant_tx(acc.workspace_id) as conn:
        before = await conn.fetchrow("SELECT lifecycle, custom FROM crm_contacts WHERE id=$1", contact_id)
        if not before:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Not found")
        if "custom" in ch:
            ch["custom"] = await validate_custom(conn, "contact", {**(before["custom"] or {}), **(ch["custom"] or {})}, partial=True)
        sql, args = build_update("crm_contacts", CONTACT_COLS, ch, contact_id)
        r = await _write(conn, sql, *args)
    if "lifecycle" in ch and ch["lifecycle"] != before["lifecycle"]:
        await events.publish("crm.contact.lifecycle_changed", {"workspace_id": str(acc.workspace_id), "contact_id": str(contact_id),
                                                               "from": before["lifecycle"], "to": ch["lifecycle"]})
    return row_out(r)


@router.delete("/contacts/{contact_id}", status_code=204)
async def delete_contact(contact_id: UUID, request: Request, acc: WorkspaceAccess = Depends(workspace_access)):
    acc.require("crm.delete")
    async with db.tenant_tx(acc.workspace_id) as conn:
        if not await conn.fetchval("DELETE FROM crm_contacts WHERE id=$1 RETURNING id", contact_id):
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Not found")
        await audit.record(conn, acc.workspace_id, "crm.contact.deleted", actor_id=str(acc.user.id), target=str(contact_id), ip=client_ip(request))


# ---------------------------------------------------------------------------- deals
class DealIn(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    pipeline_id: UUID | None = None
    stage_id: UUID | None = None
    company_id: UUID | None = None
    contact_id: UUID | None = None
    value: float = Field(default=0, ge=0)
    currency: str = Field(default="INR", pattern=r"^[A-Z]{3}$")
    expected_close: date | None = None
    owner_user_id: UUID | None = None
    custom: dict[str, Any] = {}


class DealPatch(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=200)
    stage_id: UUID | None = None
    company_id: UUID | None = None
    contact_id: UUID | None = None
    value: float | None = Field(default=None, ge=0)
    currency: str | None = Field(default=None, pattern=r"^[A-Z]{3}$")
    expected_close: date | None = None
    owner_user_id: UUID | None = None
    lost_reason: str | None = Field(default=None, max_length=500)
    custom: dict[str, Any] | None = None


DEAL_COLS = set(DealPatch.model_fields) | {"status", "closed_at"}


@router.post("/deals", status_code=201)
async def create_deal(body: DealIn, request: Request, acc: WorkspaceAccess = Depends(workspace_access)):
    acc.require("crm.write")
    await _check_owner(acc, body.owner_user_id)
    async with db.tenant_tx(acc.workspace_id) as conn:
        pid = body.pipeline_id or await ensure_default_pipeline(conn, acc.workspace_id)
        if body.stage_id:
            stage = await conn.fetchrow("SELECT id, kind FROM crm_stages WHERE id=$1 AND pipeline_id=$2", body.stage_id, pid)
        else:
            stage = await conn.fetchrow("SELECT id, kind FROM crm_stages WHERE pipeline_id=$1 ORDER BY position LIMIT 1", pid)
        if not stage:
            raise HTTPException(422, "Stage not found in this pipeline")
        custom = await validate_custom(conn, "deal", body.custom, partial=False)
        r = await _write(
            conn,
            "INSERT INTO crm_deals(workspace_id, title, pipeline_id, stage_id, company_id, contact_id, value, currency, status, "
            "expected_close, owner_user_id, custom, closed_at) VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12, "
            "CASE WHEN $9='open' THEN NULL ELSE now() END) RETURNING *",
            acc.workspace_id, body.title.strip(), pid, stage["id"], body.company_id, body.contact_id, body.value, body.currency,
            stage["kind"], body.expected_close, body.owner_user_id or acc.user.id, custom,
        )
        await audit.record(conn, acc.workspace_id, "crm.deal.created", actor_id=str(acc.user.id), target=str(r["id"]), ip=client_ip(request))
    await events.publish("crm.deal.created", {"workspace_id": str(acc.workspace_id), "deal_id": str(r["id"])})
    return row_out(r)


@router.get("/deals")
async def list_deals(
    pipeline_id: UUID | None = None,
    stage_id: UUID | None = None,
    status_: Literal["open", "won", "lost"] | None = Query(default=None, alias="status"),
    q: str | None = None,
    limit: int = 50,
    offset: int = 0,
    acc: WorkspaceAccess = Depends(workspace_access),
):
    acc.require("crm.read")
    limit, offset = _page(limit, offset)
    async with db.tenant_tx(acc.workspace_id) as conn:
        rows = await conn.fetch(
            "SELECT *, count(*) OVER() AS total FROM crm_deals WHERE ($1::uuid IS NULL OR pipeline_id=$1) "
            "AND ($2::uuid IS NULL OR stage_id=$2) AND ($3::text IS NULL OR status=$3) "
            "AND ($4::text IS NULL OR title ILIKE '%'||$4||'%') ORDER BY created_at DESC LIMIT $5 OFFSET $6",
            pipeline_id, stage_id, status_, q, limit, offset,
        )
    return {"total": rows[0]["total"] if rows else 0, "items": [{k: v for k, v in row_out(r).items() if k != "total"} for r in rows]}


@router.get("/deals/board")
async def deals_board(pipeline_id: UUID | None = None, acc: WorkspaceAccess = Depends(workspace_access)):
    """Kanban view: each stage with its deals, count, total value and weighted forecast."""
    acc.require("crm.read")
    async with db.tenant_tx(acc.workspace_id) as conn:
        pid = pipeline_id or await ensure_default_pipeline(conn, acc.workspace_id)
        stages = await conn.fetch("SELECT * FROM crm_stages WHERE pipeline_id=$1 ORDER BY position", pid)
        if not stages:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Pipeline not found")
        deals = await conn.fetch(
            "SELECT d.*, c.name AS company_name, (ct.first_name || ' ' || coalesce(ct.last_name,'')) AS contact_name "
            "FROM crm_deals d LEFT JOIN crm_companies c ON c.id=d.company_id LEFT JOIN crm_contacts ct ON ct.id=d.contact_id "
            "WHERE d.pipeline_id=$1 ORDER BY d.updated_at DESC",
            pid,
        )
    cols = []
    for s in stages:
        ds = [row_out(d) for d in deals if d["stage_id"] == s["id"]]
        total = sum(d["value"] for d in ds)
        cols.append({**row_out(s), "count": len(ds), "total_value": total,
                     "weighted_value": round(total * s["probability"] / 100, 2), "deals": ds[:100]})
    return {"pipeline_id": str(pid), "stages": cols,
            "open_pipeline_value": sum(c["total_value"] for c in cols if c["kind"] == "open"),
            "forecast": round(sum(c["weighted_value"] for c in cols if c["kind"] == "open"), 2)}


@router.get("/deals/{deal_id}")
async def get_deal(deal_id: UUID, acc: WorkspaceAccess = Depends(workspace_access)):
    acc.require("crm.read")
    async with db.tenant_tx(acc.workspace_id) as conn:
        d = row_out(await conn.fetchrow("SELECT * FROM crm_deals WHERE id=$1", deal_id))
        d["activities"] = [row_out(r) for r in await conn.fetch("SELECT * FROM crm_activities WHERE deal_id=$1 ORDER BY created_at DESC LIMIT 50", deal_id)]
    return d


@router.patch("/deals/{deal_id}")
async def update_deal(deal_id: UUID, body: DealPatch, request: Request, acc: WorkspaceAccess = Depends(workspace_access)):
    acc.require("crm.write")
    ch = body.model_dump(exclude_unset=True)
    await _check_owner(acc, ch.get("owner_user_id"))
    moved = None
    async with db.tenant_tx(acc.workspace_id) as conn:
        cur = await conn.fetchrow("SELECT * FROM crm_deals WHERE id=$1 FOR UPDATE", deal_id)
        if not cur:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Not found")
        if "custom" in ch:
            ch["custom"] = await validate_custom(conn, "deal", {**(cur["custom"] or {}), **(ch["custom"] or {})}, partial=True)
        if ch.get("stage_id") and ch["stage_id"] != cur["stage_id"]:
            st = await conn.fetchrow("SELECT id, name, kind FROM crm_stages WHERE id=$1 AND pipeline_id=$2", ch["stage_id"], cur["pipeline_id"])
            if not st:
                raise HTTPException(422, "Stage not found in this deal's pipeline")
            if st["kind"] == "lost" and not (ch.get("lost_reason") or cur["lost_reason"]):
                raise HTTPException(422, "Give a lost_reason when marking a deal lost")
            ch["status"] = st["kind"]
            ch["closed_at"] = None if st["kind"] == "open" else datetime.now().astimezone()
            old = await conn.fetchval("SELECT name FROM crm_stages WHERE id=$1", cur["stage_id"])
            moved = (old, st["name"], st["kind"])
            await conn.execute(
                "INSERT INTO crm_activities(workspace_id, type, subject, deal_id, contact_id, company_id, actor_type, actor_id) "
                "VALUES ($1,'system',$2,$3,$4,$5,'user',$6)",
                acc.workspace_id, f"Stage: {old} -> {st['name']}", deal_id, cur["contact_id"], cur["company_id"], str(acc.user.id),
            )
            await audit.record(conn, acc.workspace_id, "crm.deal.stage_changed", actor_id=str(acc.user.id), target=str(deal_id),
                               detail={"from": old, "to": st["name"]}, ip=client_ip(request))
        sql, args = build_update("crm_deals", DEAL_COLS, ch, deal_id)
        r = await _write(conn, sql, *args)
    if moved:
        await events.publish("crm.deal.stage_changed", {"workspace_id": str(acc.workspace_id), "deal_id": str(deal_id),
                                                        "from": moved[0], "to": moved[1], "status": moved[2]})
    return row_out(r)


@router.delete("/deals/{deal_id}", status_code=204)
async def delete_deal(deal_id: UUID, request: Request, acc: WorkspaceAccess = Depends(workspace_access)):
    acc.require("crm.delete")
    async with db.tenant_tx(acc.workspace_id) as conn:
        if not await conn.fetchval("DELETE FROM crm_deals WHERE id=$1 RETURNING id", deal_id):
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Not found")
        await audit.record(conn, acc.workspace_id, "crm.deal.deleted", actor_id=str(acc.user.id), target=str(deal_id), ip=client_ip(request))


# ---------------------------------------------------------------------------- activities & tasks
class ActivityIn(BaseModel):
    type: Literal["note", "call", "email", "whatsapp", "meeting", "task"]
    subject: str | None = Field(default=None, max_length=300)
    body: str | None = Field(default=None, max_length=20000)
    contact_id: UUID | None = None
    company_id: UUID | None = None
    deal_id: UUID | None = None
    due_at: datetime | None = None
    assignee_id: UUID | None = None


@router.post("/activities", status_code=201)
async def create_activity(body: ActivityIn, acc: WorkspaceAccess = Depends(workspace_access)):
    acc.require("crm.write")
    if not (body.contact_id or body.company_id or body.deal_id):
        raise HTTPException(422, "Link the activity to a contact, company or deal")
    await _check_owner(acc, body.assignee_id)
    async with db.tenant_tx(acc.workspace_id) as conn:
        r = await _write(
            conn,
            "INSERT INTO crm_activities(workspace_id, type, subject, body, contact_id, company_id, deal_id, due_at, assignee_id, actor_id) "
            "VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10) RETURNING *",
            acc.workspace_id, body.type, body.subject, body.body, body.contact_id, body.company_id, body.deal_id, body.due_at,
            body.assignee_id or (acc.user.id if body.type == "task" else None), str(acc.user.id),
        )
    return row_out(r)


@router.get("/tasks")
async def my_tasks(include_done: bool = False, mine: bool = True, acc: WorkspaceAccess = Depends(workspace_access)):
    acc.require("crm.read")
    async with db.tenant_tx(acc.workspace_id) as conn:
        rows = await conn.fetch(
            "SELECT * FROM crm_activities WHERE type='task' AND ($1 OR done_at IS NULL) AND (NOT $2 OR assignee_id=$3) "
            "ORDER BY due_at NULLS LAST, created_at LIMIT 200",
            include_done, mine, acc.user.id,
        )
    return [row_out(r) for r in rows]


@router.post("/tasks/{task_id}/done")
async def complete_task(task_id: UUID, acc: WorkspaceAccess = Depends(workspace_access)):
    acc.require("crm.write")
    async with db.tenant_tx(acc.workspace_id) as conn:
        r = await conn.fetchrow("UPDATE crm_activities SET done_at=now() WHERE id=$1 AND type='task' RETURNING *", task_id)
    return row_out(r)


# ---------------------------------------------------------------------------- CSV import
ALIASES = {
    "first_name": ("first_name", "first name", "firstname", "name", "contact", "contact name", "full name"),
    "last_name": ("last_name", "last name", "lastname", "surname"),
    "email": ("email", "e-mail", "email address", "mail"),
    "phone": ("phone", "mobile", "whatsapp", "phone number", "mobile number", "contact number"),
    "company": ("company", "company name", "organisation", "organization", "firm", "business"),
    "title": ("title", "designation", "job title", "role"),
    "city": ("city", "town"),
    "country": ("country", "country code"),
    "source": ("source", "lead source"),
    "tags": ("tags", "tag", "labels"),
}
MAX_IMPORT_BYTES = 5 * 1024 * 1024
MAX_IMPORT_ROWS = 10000


def _map_headers(headers: list[str]) -> dict[str, str]:
    norm = {h: h.strip().lower().replace("_", " ") for h in headers}
    out = {}
    for field, names in ALIASES.items():
        wanted = {n.replace("_", " ") for n in names}
        for h, n in norm.items():
            if n in wanted and field not in out.values():
                out[h] = field
                break
    return out


@router.post("/import/contacts")
async def import_contacts(
    request: Request,
    file: UploadFile = File(...),
    on_duplicate: Literal["skip", "update"] = "skip",
    lifecycle: Lifecycle = "lead",
    acc: WorkspaceAccess = Depends(workspace_access),
):
    """Import contacts (and their companies) from CSV. Matches columns by common names
    (Name, Mobile, WhatsApp, Company, Designation...). Duplicates by email or phone are
    skipped or updated. Each row is isolated: a bad row never aborts the rest."""
    acc.require("crm.import")
    raw = await file.read(MAX_IMPORT_BYTES + 1)
    if len(raw) > MAX_IMPORT_BYTES:
        raise HTTPException(status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, "File is larger than 5 MB")
    text = raw.decode("utf-8-sig", errors="replace")
    reader = csv.DictReader(io.StringIO(text))
    if not reader.fieldnames:
        raise HTTPException(422, "The file has no header row")
    mapping = _map_headers(reader.fieldnames)
    if "first_name" not in mapping.values() or not ({"email", "phone"} & set(mapping.values())):
        raise HTTPException(422, "Need a name column and an email or phone column")

    created = updated = skipped = 0
    errors: list[dict[str, Any]] = []
    company_cache: dict[str, UUID] = {}
    async with db.tenant_tx(acc.workspace_id) as conn:
        for i, raw_row in enumerate(reader, start=2):
            if i - 1 > MAX_IMPORT_ROWS:
                errors.append({"row": i, "error": f"Stopped after {MAX_IMPORT_ROWS} rows"})
                break
            row = {mapping[k]: (v or "").strip() for k, v in raw_row.items() if k in mapping}
            try:
                async with conn.transaction():  # savepoint per row
                    country = (row.get("country") or "IN")[:2].upper()
                    phone = normalize_phone(row.get("phone"), country if len(country) == 2 else "IN")
                    email = row.get("email") or None
                    if email and ("@" not in email or " " in email):
                        raise ValueError(f"Invalid email: {email}")
                    first, _, rest = (row.get("first_name") or "").partition(" ")
                    last = row.get("last_name") or rest or None
                    if not first:
                        raise ValueError("Missing name")
                    if not (email or phone):
                        raise ValueError("Missing email and phone")
                    company_id = None
                    cname = row.get("company")
                    if cname:
                        key = cname.lower()
                        company_id = company_cache.get(key)
                        if not company_id:
                            company_id = await conn.fetchval("SELECT id FROM crm_companies WHERE lower(name)=$1 LIMIT 1", key)
                            if not company_id:
                                company_id = await conn.fetchval(
                                    "INSERT INTO crm_companies(workspace_id, name, city, country) VALUES ($1,$2,$3,$4) RETURNING id",
                                    acc.workspace_id, cname, row.get("city"), country,
                                )
                            company_cache[key] = company_id
                    tags = [t.strip() for t in (row.get("tags") or "").replace(";", ",").split(",") if t.strip()]
                    existing = await conn.fetchval(
                        "SELECT id FROM crm_contacts WHERE ($1::citext IS NOT NULL AND email=$1) OR ($2::text IS NOT NULL AND phone=$2) LIMIT 1",
                        email, phone,
                    )
                    if existing:
                        if on_duplicate == "skip":
                            skipped += 1
                            continue
                        await conn.execute(
                            "UPDATE crm_contacts SET first_name=$2, last_name=coalesce($3,last_name), email=coalesce($4,email), "
                            "phone=coalesce($5,phone), title=coalesce($6,title), company_id=coalesce($7,company_id), "
                            "tags=(SELECT array_agg(DISTINCT t) FROM unnest(tags || $8::text[]) t), updated_at=now() WHERE id=$1",
                            existing, first, last, email, phone, row.get("title") or None, company_id, tags,
                        )
                        updated += 1
                    else:
                        await conn.execute(
                            "INSERT INTO crm_contacts(workspace_id, company_id, first_name, last_name, email, phone, title, lifecycle, "
                            "source, owner_user_id, tags) VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11)",
                            acc.workspace_id, company_id, first, last, email, phone, row.get("title") or None, lifecycle,
                            row.get("source") or "import", acc.user.id, tags,
                        )
                        created += 1
            except HTTPException as e:
                errors.append({"row": i, "error": e.detail})
            except (ValueError, asyncpg.PostgresError) as e:
                errors.append({"row": i, "error": str(e)[:200]})
        await audit.record(conn, acc.workspace_id, "crm.import.contacts", actor_id=str(acc.user.id),
                           detail={"created": created, "updated": updated, "skipped": skipped, "errors": len(errors),
                                   "file": (file.filename or "")[:200]}, ip=client_ip(request))
    await events.publish("crm.import.completed", {"workspace_id": str(acc.workspace_id), "created": created, "updated": updated})
    return {"created": created, "updated": updated, "skipped": skipped, "errors": errors[:100], "error_count": len(errors),
            "columns": mapping}

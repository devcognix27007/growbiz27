"""Workspaces: settings, agency client workspaces, members, invitations, audit, usage."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, EmailStr, Field

from app.core import audit, db, events
from app.core.config import get_settings
from app.core.deps import CurrentUser, WorkspaceAccess, client_ip, current_user, workspace_access
from app.core.permissions import can_assign
from app.core.security import new_opaque_token, sha256

router = APIRouter(tags=["workspaces"])

Role = Literal["admin", "manager", "agent", "viewer"]


class ClientIn(BaseModel):
    name: str = Field(min_length=1, max_length=160)
    industry_pack: str = "general"


class InviteIn(BaseModel):
    email: EmailStr
    role: Role


class AcceptIn(BaseModel):
    token: str


class RoleIn(BaseModel):
    role: Role


class SettingsIn(BaseModel):
    settings: dict[str, Any]


@router.get("/workspaces/{workspace_id}")
async def get_workspace(acc: WorkspaceAccess = Depends(workspace_access)):
    acc.require("workspace.read")
    async with db.tx() as conn:
        w = await conn.fetchrow(
            "SELECT w.*, o.type AS org_type, o.plan_id FROM workspaces w JOIN organizations o ON o.id=w.org_id WHERE w.id=$1",
            acc.workspace_id,
        )
    async with db.tenant_tx(acc.workspace_id) as conn:
        s = await conn.fetchval("SELECT settings FROM workspace_settings WHERE workspace_id=$1", acc.workspace_id)
    return {"id": str(w["id"]), "name": w["name"], "kind": w["kind"], "org_type": w["org_type"], "plan": w["plan_id"],
            "industry_pack": w["industry_pack"], "locale": w["locale"], "timezone": w["timezone"],
            "your_role": acc.role, "settings": s or {}}


@router.put("/workspaces/{workspace_id}/settings")
async def put_settings(body: SettingsIn, request: Request, acc: WorkspaceAccess = Depends(workspace_access)):
    acc.require("workspace.update")
    async with db.tenant_tx(acc.workspace_id) as conn:
        await conn.execute(
            "INSERT INTO workspace_settings(workspace_id, settings) VALUES ($1,$2) "
            "ON CONFLICT (workspace_id) DO UPDATE SET settings=EXCLUDED.settings, updated_at=now()",
            acc.workspace_id,
            body.settings,
        )
        await audit.record(conn, acc.workspace_id, "settings.updated", actor_id=str(acc.user.id), ip=client_ip(request))
    return {"ok": True}


@router.post("/workspaces/{workspace_id}/clients", status_code=201)
async def create_client(body: ClientIn, request: Request, acc: WorkspaceAccess = Depends(workspace_access)):
    acc.require("workspace.create_client")
    async with db.tx() as conn:
        parent = await conn.fetchrow(
            "SELECT w.org_id, w.kind, o.type FROM workspaces w JOIN organizations o ON o.id=w.org_id WHERE w.id=$1",
            acc.workspace_id,
        )
        if parent["type"] != "agency" or parent["kind"] != "primary":
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Only an agency's main workspace can add client workspaces")
        cid = await conn.fetchval(
            "INSERT INTO workspaces(org_id, parent_workspace_id, name, kind, industry_pack) VALUES ($1,$2,$3,'client',$4) RETURNING id",
            parent["org_id"],
            acc.workspace_id,
            body.name,
            body.industry_pack,
        )
    async with db.tenant_tx(cid) as conn:
        await conn.execute("INSERT INTO workspace_settings(workspace_id) VALUES ($1)", cid)
        await audit.record(conn, cid, "client.created", actor_id=str(acc.user.id), ip=client_ip(request))
    async with db.tenant_tx(acc.workspace_id) as conn:
        await audit.record(conn, acc.workspace_id, "client.created", actor_id=str(acc.user.id), target=str(cid), ip=client_ip(request))
    await events.publish("workspace.client_created", {"workspace_id": str(cid), "agency_workspace_id": str(acc.workspace_id)})
    return {"id": str(cid), "name": body.name}


@router.get("/workspaces/{workspace_id}/members")
async def members(acc: WorkspaceAccess = Depends(workspace_access)):
    acc.require("workspace.read")
    async with db.tx() as conn:
        rows = await conn.fetch(
            "SELECT u.id, u.email, u.name, m.role FROM memberships m JOIN users u ON u.id=m.user_id WHERE m.workspace_id=$1 ORDER BY u.name",
            acc.workspace_id,
        )
    return [{"id": str(r["id"]), "email": r["email"], "name": r["name"], "role": r["role"]} for r in rows]


@router.patch("/workspaces/{workspace_id}/members/{user_id}")
async def change_role(user_id: UUID, body: RoleIn, request: Request, acc: WorkspaceAccess = Depends(workspace_access)):
    acc.require("workspace.manage_members")
    if user_id == acc.user.id:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "You can't change your own role")
    async with db.tx() as conn:
        cur = await conn.fetchval("SELECT role FROM memberships WHERE user_id=$1 AND workspace_id=$2", user_id, acc.workspace_id)
        if not cur:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Member not found")
        if not (can_assign(acc.role, cur) and can_assign(acc.role, body.role)):
            raise HTTPException(status.HTTP_403_FORBIDDEN, "You can't assign that role")
        await conn.execute("UPDATE memberships SET role=$3 WHERE user_id=$1 AND workspace_id=$2", user_id, acc.workspace_id, body.role)
    async with db.tenant_tx(acc.workspace_id) as conn:
        await audit.record(conn, acc.workspace_id, "member.role_changed", actor_id=str(acc.user.id), target=str(user_id),
                           detail={"from": cur, "to": body.role}, ip=client_ip(request))
    return {"ok": True}


@router.delete("/workspaces/{workspace_id}/members/{user_id}", status_code=204)
async def remove_member(user_id: UUID, request: Request, acc: WorkspaceAccess = Depends(workspace_access)):
    acc.require("workspace.manage_members")
    async with db.tx() as conn:
        cur = await conn.fetchval("SELECT role FROM memberships WHERE user_id=$1 AND workspace_id=$2", user_id, acc.workspace_id)
        if not cur:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Member not found")
        if cur == "owner" or not can_assign(acc.role, cur):
            raise HTTPException(status.HTTP_403_FORBIDDEN, "You can't remove that member")
        await conn.execute("DELETE FROM memberships WHERE user_id=$1 AND workspace_id=$2", user_id, acc.workspace_id)
    async with db.tenant_tx(acc.workspace_id) as conn:
        await audit.record(conn, acc.workspace_id, "member.removed", actor_id=str(acc.user.id), target=str(user_id), ip=client_ip(request))


@router.post("/workspaces/{workspace_id}/invitations", status_code=201)
async def invite(body: InviteIn, request: Request, acc: WorkspaceAccess = Depends(workspace_access)):
    acc.require("workspace.manage_members")
    if not can_assign(acc.role, body.role):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "You can't invite someone with that role")
    token, token_hash = new_opaque_token()
    async with db.tx() as conn:
        await conn.execute(
            "INSERT INTO invitations(workspace_id, email, role, token_hash, invited_by, expires_at) VALUES ($1,$2,$3,$4,$5,$6)",
            acc.workspace_id, body.email, body.role, token_hash, acc.user.id,
            datetime.now(timezone.utc) + timedelta(days=get_settings().invitation_days),
        )
    async with db.tenant_tx(acc.workspace_id) as conn:
        await audit.record(conn, acc.workspace_id, "member.invited", actor_id=str(acc.user.id), target=body.email,
                           detail={"role": body.role}, ip=client_ip(request))
    # The notifications module (email/WhatsApp) subscribes to this and delivers the link.
    await events.publish("member.invited", {"workspace_id": str(acc.workspace_id), "email": body.email, "token": token})
    return {"email": body.email, "role": body.role, "token": token}


@router.post("/invitations/accept")
async def accept(body: AcceptIn, request: Request, user: CurrentUser = Depends(current_user)):
    async with db.tx() as conn:
        inv = await conn.fetchrow("SELECT * FROM invitations WHERE token_hash=$1 FOR UPDATE", sha256(body.token))
        if not inv or inv["accepted_at"] or inv["expires_at"] < datetime.now(timezone.utc):
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "This invitation is invalid or has expired")
        if inv["email"].lower() != user.email.lower():
            raise HTTPException(status.HTTP_403_FORBIDDEN, "This invitation was sent to a different email")
        await conn.execute(
            "INSERT INTO memberships(user_id, workspace_id, role) VALUES ($1,$2,$3) ON CONFLICT (user_id, workspace_id) DO NOTHING",
            user.id, inv["workspace_id"], inv["role"],
        )
        await conn.execute("UPDATE invitations SET accepted_at=now() WHERE id=$1", inv["id"])
    async with db.tenant_tx(inv["workspace_id"]) as conn:
        await audit.record(conn, inv["workspace_id"], "member.joined", actor_id=str(user.id), detail={"role": inv["role"]}, ip=client_ip(request))
    return {"workspace_id": str(inv["workspace_id"]), "role": inv["role"]}


@router.get("/workspaces/{workspace_id}/audit")
async def audit_log(limit: int = 50, acc: WorkspaceAccess = Depends(workspace_access)):
    acc.require("workspace.view_audit")
    async with db.tenant_tx(acc.workspace_id) as conn:
        # No WHERE on workspace_id needed: row-level security already scopes it.
        rows = await conn.fetch(
            "SELECT actor_type, actor_id, action, target, detail, created_at FROM audit_log ORDER BY id DESC LIMIT $1",
            min(max(limit, 1), 500),
        )
    return [{**dict(r), "created_at": r["created_at"].isoformat()} for r in rows]


@router.get("/workspaces/{workspace_id}/usage")
async def usage(acc: WorkspaceAccess = Depends(workspace_access)):
    acc.require("workspace.view_usage")
    async with db.tenant_tx(acc.workspace_id) as conn:
        rows = await conn.fetch(
            "SELECT meter, sum(quantity) AS total FROM usage_records "
            "WHERE created_at >= date_trunc('month', now()) GROUP BY meter ORDER BY meter"
        )
    return {r["meter"]: float(r["total"]) for r in rows}

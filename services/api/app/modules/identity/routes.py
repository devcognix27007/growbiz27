"""Identity: sign-up (creates company or agency + its first workspace), login with
lockout, rotating refresh tokens, logout, current user."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, EmailStr, Field, field_validator

from app.core import audit, db, events
from app.core.config import get_settings
from app.core.deps import CurrentUser, client_ip, current_user
from app.core.security import create_access_token, hash_password, new_opaque_token, sha256, verify_password

router = APIRouter(prefix="/auth", tags=["identity"])
_DUMMY_HASH = hash_password("timing-equaliser-0")


class RegisterIn(BaseModel):
    email: EmailStr
    password: str = Field(min_length=10, max_length=128)
    name: str = Field(min_length=1, max_length=120)
    org_name: str = Field(min_length=1, max_length=160)
    org_type: Literal["business", "agency"] = "business"
    country: str = Field(default="IN", min_length=2, max_length=2)
    industry_pack: str = "general"

    @field_validator("password")
    @classmethod
    def strong(cls, v: str) -> str:
        if not (any(c.isalpha() for c in v) and any(c.isdigit() for c in v)):
            raise ValueError("Use letters and numbers, at least 10 characters")
        return v


class LoginIn(BaseModel):
    email: EmailStr
    password: str


class RefreshIn(BaseModel):
    refresh_token: str


class TokensOut(BaseModel):
    access_token: str
    refresh_token: str
    token_type: str = "bearer"


async def _issue(conn, user_id) -> TokensOut:
    s = get_settings()
    rt, rt_hash = new_opaque_token()
    await conn.execute(
        "INSERT INTO refresh_tokens(user_id, token_hash, expires_at) VALUES ($1,$2,$3)",
        user_id,
        rt_hash,
        datetime.now(timezone.utc) + timedelta(days=s.refresh_token_days),
    )
    return TokensOut(access_token=create_access_token(str(user_id)), refresh_token=rt)


@router.post("/register", response_model=TokensOut, status_code=201)
async def register(body: RegisterIn, request: Request):
    async with db.tx() as conn:
        if await conn.fetchval("SELECT 1 FROM users WHERE email=$1", body.email):
            raise HTTPException(status.HTTP_409_CONFLICT, "An account with this email already exists")
        user_id = await conn.fetchval(
            "INSERT INTO users(email, name, password_hash) VALUES ($1,$2,$3) RETURNING id",
            body.email,
            body.name,
            hash_password(body.password),
        )
        org_id = await conn.fetchval(
            "INSERT INTO organizations(name, type, country) VALUES ($1,$2,$3) RETURNING id",
            body.org_name,
            body.org_type,
            body.country.upper(),
        )
        ws_id = await conn.fetchval(
            "INSERT INTO workspaces(org_id, name, kind, industry_pack) VALUES ($1,$2,'primary',$3) RETURNING id",
            org_id,
            body.org_name,
            body.industry_pack,
        )
        await conn.execute("INSERT INTO memberships(user_id, workspace_id, role) VALUES ($1,$2,'owner')", user_id, ws_id)
        tokens = await _issue(conn, user_id)
    async with db.tenant_tx(ws_id) as tconn:
        await tconn.execute("INSERT INTO workspace_settings(workspace_id) VALUES ($1)", ws_id)
        await audit.record(tconn, ws_id, "org.created", actor_id=str(user_id), detail={"type": body.org_type}, ip=client_ip(request))
    await events.publish("org.created", {"org_id": str(org_id), "workspace_id": str(ws_id), "user_id": str(user_id)})
    return tokens


@router.post("/login", response_model=TokensOut)
async def login(body: LoginIn):
    s = get_settings()
    bad = HTTPException(status.HTTP_401_UNAUTHORIZED, "Email or password is incorrect")
    async with db.tx() as conn:
        u = await conn.fetchrow(
            "SELECT id, password_hash, is_active, failed_logins, locked_until FROM users WHERE email=$1 FOR UPDATE",
            body.email,
        )
        if not u or not u["is_active"]:
            verify_password(body.password, _DUMMY_HASH)  # equalise timing
            raise bad
        now = datetime.now(timezone.utc)
        if u["locked_until"] and u["locked_until"] > now:
            raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "Too many attempts. Try again later.")
        if not verify_password(body.password, u["password_hash"]):
            fails = u["failed_logins"] + 1
            lock = now + timedelta(minutes=s.lockout_minutes) if fails >= s.max_failed_logins else None
            await conn.execute(
                "UPDATE users SET failed_logins=$2, locked_until=$3 WHERE id=$1", u["id"], 0 if lock else fails, lock
            )
            # commit the counter even though we reject
        else:
            await conn.execute("UPDATE users SET failed_logins=0, locked_until=NULL, last_login_at=now() WHERE id=$1", u["id"])
            return await _issue(conn, u["id"])
    raise bad


@router.post("/refresh", response_model=TokensOut)
async def refresh(body: RefreshIn):
    """Rotating refresh: each token works once. Reuse of a spent token revokes all."""
    async with db.tx() as conn:
        row = await conn.fetchrow(
            "SELECT id, user_id, expires_at, revoked_at FROM refresh_tokens WHERE token_hash=$1 FOR UPDATE",
            sha256(body.refresh_token),
        )
        if not row:
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid session")
        if row["revoked_at"] is not None:
            await conn.execute("UPDATE refresh_tokens SET revoked_at=now() WHERE user_id=$1 AND revoked_at IS NULL", row["user_id"])
            reuse = True
        else:
            reuse = False
            if row["expires_at"] < datetime.now(timezone.utc):
                raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Session expired")
            await conn.execute("UPDATE refresh_tokens SET revoked_at=now() WHERE id=$1", row["id"])
            return await _issue(conn, row["user_id"])
    if reuse:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Session reuse detected; signed out everywhere")


@router.post("/logout", status_code=204)
async def logout(body: RefreshIn):
    async with db.tx() as conn:
        await conn.execute("UPDATE refresh_tokens SET revoked_at=now() WHERE token_hash=$1 AND revoked_at IS NULL", sha256(body.refresh_token))


@router.get("/me")
async def me(user: CurrentUser = Depends(current_user)):
    async with db.tx() as conn:
        rows = await conn.fetch(
            """
            SELECT w.id, w.name, w.kind, w.parent_workspace_id, o.type AS org_type, m.role, false AS via_agency
              FROM memberships m JOIN workspaces w ON w.id=m.workspace_id JOIN organizations o ON o.id=w.org_id
             WHERE m.user_id=$1
            UNION ALL
            SELECT c.id, c.name, c.kind, c.parent_workspace_id, o.type,
                   CASE WHEN m.role='owner' THEN 'admin' ELSE m.role END, true
              FROM memberships m JOIN workspaces c ON c.parent_workspace_id=m.workspace_id
              JOIN organizations o ON o.id=c.org_id
             WHERE m.user_id=$1
               AND NOT EXISTS (SELECT 1 FROM memberships d WHERE d.user_id=$1 AND d.workspace_id=c.id)
             ORDER BY 3, 2
            """,
            user.id,
        )
    return {"id": str(user.id), "email": user.email, "name": user.name, "workspaces": [
        {**dict(r), "id": str(r["id"]), "parent_workspace_id": str(r["parent_workspace_id"]) if r["parent_workspace_id"] else None}
        for r in rows
    ]}

"""Request dependencies: current user, and workspace access with RLS scoping."""
from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID

import jwt
from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app.core import db
from app.core.permissions import allowed

_bearer = HTTPBearer(auto_error=False)


@dataclass
class CurrentUser:
    id: UUID
    email: str
    name: str


@dataclass
class WorkspaceAccess:
    user: CurrentUser
    workspace_id: UUID
    role: str
    via_agency: bool

    def require(self, permission: str) -> None:
        if not allowed(self.role, permission):
            raise HTTPException(status.HTTP_403_FORBIDDEN, f"Your role ({self.role}) cannot {permission}")


async def current_user(creds: HTTPAuthorizationCredentials | None = Depends(_bearer)) -> CurrentUser:
    if not creds:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Not signed in")
    try:
        user_id = db_uuid(_decode(creds.credentials))
    except (jwt.PyJWTError, ValueError):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid or expired token") from None
    async with db.tx() as conn:
        row = await conn.fetchrow("SELECT id, email, name, is_active FROM users WHERE id=$1", user_id)
    if not row or not row["is_active"]:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Account not active")
    return CurrentUser(row["id"], row["email"], row["name"])


def _decode(token: str) -> str:
    from app.core.security import decode_access_token

    return decode_access_token(token)


def db_uuid(v: str) -> UUID:
    return UUID(str(v))


async def resolve_role(user_id: UUID, workspace_id: UUID) -> tuple[str, bool] | None:
    """Direct membership wins; otherwise an agency member's role on the parent
    workspace carries down to client workspaces (owner is capped at admin)."""
    async with db.tx() as conn:
        row = await conn.fetchrow(
            """
            SELECT m.role, false AS via_agency FROM memberships m
             WHERE m.user_id=$1 AND m.workspace_id=$2
            UNION ALL
            SELECT CASE WHEN pm.role='owner' THEN 'admin' ELSE pm.role END, true
              FROM workspaces w JOIN memberships pm ON pm.workspace_id = w.parent_workspace_id
             WHERE w.id=$2 AND pm.user_id=$1
            LIMIT 1
            """,
            user_id,
            workspace_id,
        )
    return (row["role"], row["via_agency"]) if row else None


async def workspace_access(workspace_id: UUID, user: CurrentUser = Depends(current_user)) -> WorkspaceAccess:
    found = await resolve_role(user.id, workspace_id)
    if not found:
        # 404, not 403: never confirm another tenant's workspace exists
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Workspace not found")
    return WorkspaceAccess(user, workspace_id, found[0], found[1])


def client_ip(request: Request) -> str | None:
    return request.client.host if request.client else None

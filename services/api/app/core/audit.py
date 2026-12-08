from __future__ import annotations

from typing import Any
from uuid import UUID

import asyncpg


async def record(
    conn: asyncpg.Connection,
    workspace_id: UUID,
    action: str,
    *,
    actor_type: str = "user",
    actor_id: str | None = None,
    target: str | None = None,
    detail: dict[str, Any] | None = None,
    ip: str | None = None,
) -> None:
    """Write an audit entry. `conn` must be a tenant_tx scoped to workspace_id."""
    await conn.execute(
        "INSERT INTO audit_log(workspace_id, actor_type, actor_id, action, target, detail, ip) VALUES ($1,$2,$3,$4,$5,$6,$7)",
        workspace_id,
        actor_type,
        actor_id,
        action,
        target,
        detail or {},
        ip,
    )

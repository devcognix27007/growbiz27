"""CRM helpers: phone normalisation, custom-field validation, safe dynamic SQL."""
from __future__ import annotations

from datetime import date
from typing import Any
from uuid import UUID

import asyncpg
import phonenumbers
from fastapi import HTTPException, status


def normalize_phone(raw: str | None, default_region: str = "IN") -> str | None:
    """Return E.164 (+919876543210) or raise 422. Blank -> None."""
    if raw is None or not str(raw).strip():
        return None
    try:
        n = phonenumbers.parse(str(raw), default_region)
    except phonenumbers.NumberParseException:
        n = None
    if not n or not phonenumbers.is_valid_number(n):
        raise HTTPException(422, f"Invalid phone number: {raw}")
    return phonenumbers.format_number(n, phonenumbers.PhoneNumberFormat.E164)


async def validate_custom(conn: asyncpg.Connection, entity: str, custom: dict[str, Any] | None, *, partial: bool) -> dict[str, Any]:
    custom = custom or {}
    defs = {r["key"]: r for r in await conn.fetch("SELECT key, type, options, required FROM crm_field_defs WHERE entity=$1", entity)}
    unknown = set(custom) - set(defs)
    if unknown:
        raise HTTPException(422, f"Unknown custom fields: {', '.join(sorted(unknown))}")
    out: dict[str, Any] = {}
    for key, d in defs.items():
        if key not in custom or custom[key] in (None, ""):
            if d["required"] and not partial:
                raise HTTPException(422, f"Custom field '{key}' is required")
            continue
        v = custom[key]
        t = d["type"]
        try:
            if t == "number":
                v = float(v)
            elif t == "boolean":
                v = v if isinstance(v, bool) else str(v).strip().lower() in ("1", "true", "yes", "y")
            elif t == "date":
                v = date.fromisoformat(str(v)).isoformat()
            elif t == "select":
                v = str(v)
                if v not in d["options"]:
                    raise ValueError
            else:
                v = str(v)[:2000]
        except ValueError:
            raise HTTPException(422, f"Invalid value for custom field '{key}'") from None
        out[key] = v
    return out


def build_update(table: str, allowed: set[str], changes: dict[str, Any], row_id: UUID) -> tuple[str, list[Any]]:
    """UPDATE with whitelisted column names only (values are always bound)."""
    cols = [c for c in changes if c in allowed]
    if not cols:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Nothing to update")
    sets = ", ".join(f"{c}=${i + 2}" for i, c in enumerate(cols))
    return f"UPDATE {table} SET {sets}, updated_at=now() WHERE id=$1 RETURNING *", [row_id, *[changes[c] for c in cols]]  # nosec B608


def row_out(r: asyncpg.Record | None) -> dict[str, Any]:
    if r is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Not found")
    out = {}
    for k, v in dict(r).items():
        if isinstance(v, UUID):
            v = str(v)
        elif hasattr(v, "isoformat"):
            v = v.isoformat()
        elif k == "value" and v is not None:
            v = float(v)
        out[k] = v
    out.pop("workspace_id", None)
    return out


def fk_error(e: asyncpg.PostgresError) -> HTTPException:
    if isinstance(e, asyncpg.UniqueViolationError):
        what = "email" if "email" in (e.constraint_name or "") else "phone" if "phone" in (e.constraint_name or "") else "domain"
        return HTTPException(status.HTTP_409_CONFLICT, f"A record with this {what} already exists")
    return HTTPException(422, "Linked record not found in this workspace")

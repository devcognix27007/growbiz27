from fastapi import APIRouter, Depends, Request

from app.core import db
from app.core.deps import CurrentUser, current_user

router = APIRouter(tags=["system"])


@router.get("/health")
async def health():
    async with db.pool().acquire() as conn:
        await conn.fetchval("SELECT 1")
    return {"status": "ok"}


@router.get("/llm/status")
async def llm_status(request: Request, user: CurrentUser = Depends(current_user)):
    """Which LLM providers are configured, available, or cooling down."""
    return request.app.state.llm.status()

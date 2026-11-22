"""Memory tool routes (recall, retain, reflect). The bank-list endpoint
(``GET /api/memory/banks``) lives in ``routers/projects.py`` for historical
reasons; functionally it belongs with memory.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field

from sweave.web.deps import get_state
from sweave.web.state import AppState

router = APIRouter()

# Request bodies, not query parameters: the UI client
# (sweave-web/src/api/client.ts) posts JSON. Scalar parameters made every
# Memory-page call a 422 (2026-09-10 .. 2026-11-22).


class RecallRequest(BaseModel):
    query: str
    bank_id: str | None = None
    limit: int = Field(default=10, ge=1, le=200)


class RetainRequest(BaseModel):
    content: str
    bank_id: str | None = None
    tags: list[str] | None = None


class ReflectRequest(BaseModel):
    query: str
    bank_id: str | None = None


@router.post("/api/memory/recall")
async def memory_recall(req: RecallRequest, state: AppState = Depends(get_state)):
    return await state.memory_tool.execute(
        "recall", query=req.query, bank_id=req.bank_id, limit=req.limit
    )


@router.post("/api/memory/retain")
async def memory_retain(req: RetainRequest, state: AppState = Depends(get_state)):
    return await state.memory_tool.execute(
        "retain", content=req.content, bank_id=req.bank_id, tags=req.tags
    )


@router.post("/api/memory/reflect")
async def memory_reflect(req: ReflectRequest, state: AppState = Depends(get_state)):
    return await state.memory_tool.execute("reflect", query=req.query, bank_id=req.bank_id)

"""Version-matrix endpoint (versioning ruling 2026-09-20).

``GET /api/version`` renders ``sweave/version.py``: part versions
(backend/engine/web) plus the contract versions that gate
compatibility (engine protocol, Delegation schema) and the build
stamp (backend version + short commit + dirty flag) — one reader,
every surface. Pure read — no state, no auth, safe as a smoke probe
(``run.py --check``).
"""

from __future__ import annotations

from fastapi import APIRouter

from sweave.version import get_version_matrix, process_build_stamp

router = APIRouter()


@router.get("/api/version")
async def version_matrix() -> dict:
    """Part + contract versions + build stamp (never raises on
    unreadable files)."""
    return {**get_version_matrix(), "build": process_build_stamp()}

"""The rig checks, for the Settings page.

    GET  /api/rig-checks                        every feature, each check's state
    POST /api/rig-checks/results   {check, outcome, note}: one result

Both read and write through ``gently/harness/rig_checks.py``, the door the
agent's tools and ``just rig-checks`` use. Recording appends one line to
``<storage>/config/rig_checks.jsonl`` and does nothing else.
"""

from __future__ import annotations

import asyncio

from fastapi import APIRouter, Body, Depends, HTTPException, Request

from gently.harness import rig_checks
from gently.ui.web.auth import current_username, require_control, unnamed


def create_router(server) -> APIRouter:
    router = APIRouter()

    def _state() -> dict:
        from gently._version import build_commit, build_id

        features = rig_checks.status()
        return {
            "build": build_id(),
            "commit": build_commit(),
            "file": str(rig_checks.path()),
            "open": sum(f["open"] for f in features),
            "features": features,
        }

    @router.get("/api/rig-checks")
    async def get_rig_checks():
        return await asyncio.to_thread(_state)

    @router.post("/api/rig-checks/results", dependencies=[Depends(require_control)])
    async def post_rig_check_result(request: Request, body: dict = Body(default={})):  # noqa: B008
        who = current_username(request) or unnamed(request.client.host if request.client else None)
        try:
            row = await asyncio.to_thread(
                rig_checks.record,
                str(body.get("check") or ""),
                str(body.get("outcome") or ""),
                str(body.get("note") or ""),
                by=who,
            )
        except rig_checks.RigCheckRefused as e:
            raise HTTPException(status_code=400, detail=str(e)) from e
        return {"result": row, **await asyncio.to_thread(_state)}

    return router

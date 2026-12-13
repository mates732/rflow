"""FastAPI router for outreach dashboard API."""

from __future__ import annotations

import logging
from fastapi import APIRouter, Query, HTTPException, Request
from rflow.outreach_dashboard_api import OutreachDashboardAPI

logger = logging.getLogger("rflow.outreach_dashboard_routes")

router = APIRouter(prefix="/api/outreach", tags=["outreach"])


def _api(request: Request, *, need_ledger: bool = False) -> OutreachDashboardAPI:
    api = getattr(request.app.state, "outreach_api", None)
    if api is not None:
        return api
    from rflow.dashboard import _database_locator
    from rflow.database_config import ledger_path
    from rflow.outreach_ledger import OutreachLedger

    locator = _database_locator()
    ledger = OutreachLedger(ledger_path(locator)) if need_ledger else None
    return OutreachDashboardAPI(ledger=ledger, db_path=locator)


@router.get("/overview")
async def outreach_overview(request: Request):
    return _api(request, need_ledger=True).overview()


@router.get("/contacts")
async def outreach_contacts(
    request: Request,
    page: int = Query(1, ge=1),
    per_page: int = Query(20, ge=1, le=100),
    status: str = Query(None),
):
    return _api(request).contacts(page=page, per_page=per_page, status=status)


@router.get("/contacts/{contact_id}")
async def outreach_contact_detail(contact_id: str, request: Request):
    return _api(request, need_ledger=True).contact_detail(contact_id)


@router.get("/contacts/{contact_id}/timeline")
async def outreach_timeline(contact_id: str, request: Request):
    return _api(request, need_ledger=True).timeline(contact_id)


@router.get("/followups")
async def outreach_followups(request: Request, status: str = Query(None)):
    try:
        return _api(request, need_ledger=True).followups(status=status)
    except RuntimeError as e:
        raise HTTPException(status_code=503, detail=str(e))


@router.get("/suppressions")
async def outreach_suppressions(request: Request):
    return _api(request).suppressions()


@router.get("/duplicates")
async def outreach_duplicates(request: Request):
    return _api(request).duplicate_blocks()


@router.get("/sync/health")
async def outreach_sync_health(request: Request):
    return _api(request).sync_health()


@router.get("/sync/errors")
async def outreach_sync_errors(request: Request):
    return _api(request).sync_errors()

"""Human approvals for risky recovery actions.

Reading is open (like the rest of the dashboard API). Approving or rejecting is a decision with consequences, so it
needs either a request from the local machine or, when ``FAULTPROOF_APPROVER_TOKEN`` is set, that token in
``X-Approver-Token`` (then it is always required).
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from app.api.access import check_token_or_local
from app.database.approvals import Approval, ApprovalStore

router = APIRouter(prefix="/approvals")


def _store(request: Request) -> ApprovalStore:
    return request.app.state.approvals


def require_approver(request: Request) -> None:
    check_token_or_local(request, getattr(request.app.state, "approver_token", None), "x-approver-token", "approving a recovery")


class Decision(BaseModel):
    decided_by: str = Field("operator", min_length=1, max_length=64, pattern=r"^[A-Za-z0-9 _.@-]+$")
    note: str | None = Field(None, max_length=500)


@router.get("")
async def list_approvals(request: Request, status: str | None = None, limit: int = 100) -> list[Approval]:
    if status not in (None, "pending", "approved", "rejected", "expired", "cancelled"):
        raise HTTPException(status_code=422, detail="unknown status")
    store = _store(request)
    store.expire_due()  # what the dashboard shows as pending is always still decidable
    return store.list(status, max(1, min(limit, 500)))


@router.get("/{approval_id}")
async def get_approval(approval_id: str, request: Request) -> Approval:
    store = _store(request)
    store.expire_due()
    approval = store.get(approval_id)
    if approval is None:
        raise HTTPException(status_code=404, detail=f"unknown approval '{approval_id}'")
    return approval


def _decide(request: Request, approval_id: str, body: Decision, approve: bool) -> Approval:
    store = _store(request)
    store.expire_due()
    if store.get(approval_id) is None:
        raise HTTPException(status_code=404, detail=f"unknown approval '{approval_id}'")
    if not store.decide(approval_id, approve, body.decided_by, body.note):
        current = store.get(approval_id)
        raise HTTPException(status_code=409, detail=f"this request is already {current.status if current else 'closed'}; it can no longer be decided")
    return store.get(approval_id)  # type: ignore[return-value]


@router.post("/{approval_id}/approve", dependencies=[Depends(require_approver)])
async def approve(approval_id: str, request: Request, body: Decision | None = None) -> Approval:
    return _decide(request, approval_id, body or Decision(), True)


@router.post("/{approval_id}/reject", dependencies=[Depends(require_approver)])
async def reject(approval_id: str, request: Request, body: Decision | None = None) -> Approval:
    return _decide(request, approval_id, body or Decision(), False)

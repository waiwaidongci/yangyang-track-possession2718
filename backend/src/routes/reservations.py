from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query

from src.cache import write_allowed
from src.domain.contract import RESOURCE
from src.enums import Role
from src.errors import Problem
from src.principal import current_user, require
from src.schemas.reservations import AcceptInput, LedgerDetail, LedgerInput, LedgerItem, StoppageInput
from src.services import reservations


router = APIRouter(prefix=f"/{RESOURCE}/reservations", tags=["Reservation ledgers"])


@router.get("", response_model=list[LedgerItem])
def list_ledgers(
    limit: Annotated[int, Query(ge=1, le=100)] = 30,
    offset: Annotated[int, Query(ge=0)] = 0,
    _user=Depends(current_user),
):
    return reservations.list_ledgers(limit, offset)


@router.post("", response_model=LedgerDetail, status_code=201)
def open_ledger(
    data: LedgerInput,
    key: Annotated[str | None, Header(alias="Idempotency-Key", min_length=1, max_length=96)] = None,
    user=Depends(require(Role.ANALYST)),
):
    if not write_allowed(f"reserve:{user['id']}", 20):
        raise Problem(429, "reserve_limited", "Reservation quota reached.")
    return reservations.open_ledger(data, user["id"], key)


@router.get("/{ledger_id}", response_model=LedgerDetail)
def detail(ledger_id: UUID, _user=Depends(current_user)):
    return reservations.detail(ledger_id)


@router.post("/{ledger_id}/stoppages/{ref}", response_model=LedgerDetail)
def record_stoppage(
    ledger_id: UUID,
    ref: str,
    data: StoppageInput,
    key: Annotated[str | None, Header(alias="Idempotency-Key", min_length=1, max_length=96)] = None,
    user=Depends(require(Role.ANALYST)),
):
    return reservations.record_stoppage(ledger_id, ref, data, user["id"], key)


@router.post("/{ledger_id}/orders/{ref}/accept", response_model=LedgerDetail)
def accept(
    ledger_id: UUID,
    ref: str,
    data: AcceptInput,
    key: Annotated[str | None, Header(alias="Idempotency-Key", min_length=1, max_length=96)] = None,
    user=Depends(require(Role.ANALYST)),
):
    return reservations.accept(ledger_id, ref, data, user["id"], key)


@router.get("/{ledger_id}/events")
def events(
    ledger_id: UUID,
    limit: Annotated[int, Query(ge=1, le=100)] = 30,
    offset: Annotated[int, Query(ge=0)] = 0,
    _user=Depends(current_user),
):
    return reservations.events(ledger_id, limit, offset)

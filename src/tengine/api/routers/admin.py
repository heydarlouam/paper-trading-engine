"""Privileged financial operations submitted through the durable engine boundary."""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, Header, HTTPException, Query, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tengine.api.deps import get_books, get_current_user, get_runner, get_session
from tengine.api.schemas import (
    AdminAdjustmentIn,
    AdminAdjustmentOut,
    AdminAdjustmentRecordOut,
)
from tengine.core.clock import LiveClock
from tengine.core.events import AccountId, AdminBalanceAdjusted, FinancialDirection
from tengine.ledger.bookkeeper import Bookkeeper
from tengine.persistence import models
from tengine.runtime.runner import EngineRunner
from tengine.tenancy.scoping import mark_unscoped

router = APIRouter(prefix="/admin", tags=["admin"])


@router.post(
    "/accounts/{account_id}/adjustments",
    response_model=AdminAdjustmentOut,
    status_code=status.HTTP_201_CREATED,
)
async def adjust_account_balance(
    account_id: str,
    body: AdminAdjustmentIn,
    idempotency_key: str = Header(alias="Idempotency-Key", min_length=8, max_length=96),
    user: models.User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
    runner: EngineRunner = Depends(get_runner),
    books: Bookkeeper = Depends(get_books),
) -> AdminAdjustmentOut:
    if not user.is_admin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="administrator access required",
        )

    mark_unscoped(session)
    account = await session.get(models.Account, account_id)
    if account is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="unknown account")

    adjustment_id = str(
        uuid.uuid5(uuid.NAMESPACE_URL, f"tengine:admin-adjustment:{idempotency_key}")
    )
    existing = await session.get(models.AdminAdjustment, adjustment_id)
    if existing is not None:
        if (
            existing.account_id != account_id
            or existing.actor_user_id != user.id
            or existing.direction != body.direction.value
            or existing.amount != body.parsed_amount()
            or existing.reason != body.reason
        ):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Idempotency-Key was already used for a different adjustment",
            )
        return AdminAdjustmentOut(
            adjustment_id=existing.id,
            account_id=existing.account_id,
            direction=body.direction,
            amount=str(existing.amount),
            reason=existing.reason,
            idempotency_key=existing.idempotency_key,
            created_at_ns=existing.created_at_ns,
            cash_balance=str(books.cash(AccountId(account_id))),
            replayed=True,
        )

    event = AdminBalanceAdjusted(
        ts_ns=LiveClock().now_ns(),
        adjustment_id=adjustment_id,
        idempotency_key=idempotency_key,
        account_id=AccountId(account_id),
        actor_user_id=user.id,
        direction=body.direction,
        amount=body.parsed_amount(),
        reason=body.reason,
    )
    try:
        await runner.submit(event)
    except ValueError as error:
        if "idempotency key reused" in str(error):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Idempotency-Key was already used for a different adjustment",
            ) from error
        raise

    return AdminAdjustmentOut(
        adjustment_id=adjustment_id,
        account_id=account_id,
        direction=body.direction,
        amount=body.amount,
        reason=body.reason,
        idempotency_key=idempotency_key,
        created_at_ns=event.ts_ns,
        cash_balance=str(books.cash(AccountId(account_id))),
    )


@router.get(
    "/accounts/{account_id}/adjustments",
    response_model=list[AdminAdjustmentRecordOut],
)
async def list_account_adjustments(
    account_id: str,
    limit: int = Query(default=100, ge=1, le=500),
    user: models.User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> list[AdminAdjustmentRecordOut]:
    if not user.is_admin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="administrator access required",
        )
    mark_unscoped(session)
    account = await session.get(models.Account, account_id)
    if account is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="unknown account")
    statement = (
        select(models.AdminAdjustment)
        .where(models.AdminAdjustment.account_id == account_id)
        .order_by(models.AdminAdjustment.created_at_ns.desc(), models.AdminAdjustment.id)
        .limit(limit)
    )
    rows = (await session.execute(statement)).scalars().all()
    return [
        AdminAdjustmentRecordOut(
            adjustment_id=row.id,
            account_id=row.account_id,
            actor_user_id=row.actor_user_id,
            direction=FinancialDirection(row.direction),
            amount=str(row.amount),
            reason=row.reason,
            idempotency_key=row.idempotency_key,
            created_at_ns=row.created_at_ns,
        )
        for row in rows
    ]

"""Privileged financial operations submitted through the durable engine boundary."""

from __future__ import annotations

import asyncio
import hashlib
import uuid

from fastapi import APIRouter, Depends, Header, HTTPException, Query, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from tengine.api.deps import get_books, get_current_user, get_runner, get_session, get_tenant
from tengine.api.schemas import (
    AdminAdjustmentIn,
    AdminAdjustmentOut,
    AdminAdjustmentRecordOut,
    DepositRequestIn,
    DepositRequestOut,
    UserStatusChangeIn,
    UserStatusEventOut,
    WithdrawalDecisionIn,
    WithdrawalRequestIn,
    WithdrawalRequestOut,
)
from tengine.core.clock import LiveClock
from tengine.core.events import (
    AccountId,
    AdminBalanceAdjusted,
    FinancialDirection,
    FundsDeposited,
    FundsWithdrawn,
)
from tengine.ledger.bookkeeper import Bookkeeper
from tengine.persistence import models
from tengine.persistence.repositories import AdminRepository, RequestRepository
from tengine.runtime.runner import EngineRunner
from tengine.tenancy.context import TenantContext
from tengine.tenancy.scoping import mark_unscoped

router = APIRouter(prefix="/admin", tags=["admin"])

_REPLAY_ATTEMPTS = 6
_REPLAY_DELAY_SECONDS = 0.02

user_router = APIRouter(tags=["financial-requests"])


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


@router.get("/users")
async def list_users_for_admin(
    user: models.User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> list[dict[str, object]]:
    """List users and their paper accounts for the administrator console."""
    if not user.is_admin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="administrator access required",
        )
    mark_unscoped(session)
    rows = (
        await session.execute(
            select(models.User, models.Account)
            .outerjoin(models.Account, models.Account.user_id == models.User.id)
            .order_by(models.User.created_at_ns.desc(), models.Account.created_at_ns.asc())
        )
    ).all()
    grouped: dict[str, dict[str, object]] = {}
    for member, account in rows:
        item = grouped.setdefault(
            member.id,
            {
                "id": member.id,
                "email": member.email,
                "is_admin": member.is_admin,
                "is_active": member.is_active,
                "created_at_ns": member.created_at_ns,
                "accounts": [],
            },
        )
        if account is not None:
            accounts = item["accounts"]
            assert isinstance(accounts, list)
            accounts.append(
                {
                    "id": account.id,
                    "name": account.name,
                    "base_currency": account.base_currency,
                    "mode": account.mode,
                }
            )
    return list(grouped.values())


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
    rows = await AdminRepository(session).adjustments(account_id, limit=limit)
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


def _withdrawal_out(row: models.WithdrawalRequest) -> WithdrawalRequestOut:
    return WithdrawalRequestOut(
        request_id=row.id,
        account_id=row.account_id,
        requester_user_id=row.requester_user_id,
        amount=str(row.amount),
        reason=row.reason,
        status=row.status,
        decision_reason=row.decision_reason,
        decision_by=row.decision_by,
        idempotency_key=row.idempotency_key,
        created_at_ns=row.created_at_ns,
        updated_at_ns=row.updated_at_ns,
    )


@user_router.post(
    "/accounts/{account_id}/withdrawals",
    response_model=WithdrawalRequestOut,
    status_code=status.HTTP_201_CREATED,
)
async def request_withdrawal(
    account_id: str,
    body: WithdrawalRequestIn,
    idempotency_key: str = Header(alias="Idempotency-Key", min_length=8, max_length=96),
    user: models.User = Depends(get_current_user),
    tenant: TenantContext = Depends(get_tenant),
    session: AsyncSession = Depends(get_session),
) -> WithdrawalRequestOut:
    account = AccountId(account_id)
    if not tenant.owns(account):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="unknown account")
    key = hashlib.sha256(f"{user.id}:{idempotency_key}".encode()).hexdigest()
    request_id = str(
        uuid.uuid5(uuid.NAMESPACE_URL, f"tengine:withdrawal:{user.id}:{idempotency_key}")
    )
    existing = await session.get(models.WithdrawalRequest, request_id)
    if existing is not None:
        if (
            existing.account_id != account_id
            or existing.amount != body.parsed_amount()
            or existing.reason != body.reason
            or existing.idempotency_key != key
        ):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Idempotency-Key was already used for a different request",
            )
        return _withdrawal_out(existing)
    now = LiveClock().now_ns()
    row = models.WithdrawalRequest(
        id=request_id,
        account_id=account_id,
        requester_user_id=user.id,
        amount=body.parsed_amount(),
        reason=body.reason,
        status="PENDING",
        idempotency_key=key,
        created_at_ns=now,
        updated_at_ns=now,
    )
    session.add(row)
    try:
        await session.flush()
    except IntegrityError as error:
        await session.rollback()
        existing = await session.get(models.WithdrawalRequest, request_id)
        if (
            existing is not None
            and existing.account_id == account_id
            and existing.amount == body.parsed_amount()
            and existing.reason == body.reason
            and existing.idempotency_key == key
        ):
            return _withdrawal_out(existing)
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Idempotency-Key conflicts with an existing withdrawal request",
        ) from error
    return _withdrawal_out(row)


@user_router.get("/accounts/{account_id}/withdrawals", response_model=list[WithdrawalRequestOut])
async def list_my_withdrawals(
    account_id: str,
    limit: int = Query(default=100, ge=1, le=500),
    tenant: TenantContext = Depends(get_tenant),
    session: AsyncSession = Depends(get_session),
) -> list[WithdrawalRequestOut]:
    if not tenant.owns(AccountId(account_id)):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="unknown account")
    rows = await RequestRepository(session, tenant).withdrawals(AccountId(account_id), limit=limit)
    return [_withdrawal_out(row) for row in rows]


@router.get("/withdrawals", response_model=list[WithdrawalRequestOut])
async def list_withdrawals_for_admin(
    request_status: str | None = Query(
        default=None, alias="status", pattern="^(PENDING|PROCESSING|APPROVED|REJECTED)$"
    ),
    limit: int = Query(default=100, ge=1, le=500),
    user: models.User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> list[WithdrawalRequestOut]:
    if not user.is_admin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="administrator access required"
        )
    rows = await AdminRepository(session).withdrawals(status=request_status, limit=limit)
    return [_withdrawal_out(row) for row in rows]


@router.post("/withdrawals/{request_id}/approve", response_model=WithdrawalRequestOut)
async def approve_withdrawal(
    request_id: str,
    body: WithdrawalDecisionIn,
    user: models.User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
    runner: EngineRunner = Depends(get_runner),
) -> WithdrawalRequestOut:
    if not user.is_admin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="administrator access required"
        )
    row = await AdminRepository(session).withdrawal(request_id, for_update=True)
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="unknown withdrawal request"
        )
    if row.status == "APPROVED":
        return _withdrawal_out(row)
    if row.status == "REJECTED":
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="withdrawal was rejected")
    if row.status == "PENDING":
        row.status = "PROCESSING"
        row.decision_by = user.id
        row.decision_reason = body.reason
        row.updated_at_ns = LiveClock().now_ns()
        await session.commit()
    # A prior administrator may have stopped after committing PROCESSING but
    # before the journal projection completed. The stable request key makes retry
    # safe; retain the original decision actor and reason.
    elif row.status == "PROCESSING" and (row.decision_by is None or row.decision_reason is None):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="processing withdrawal is missing its original decision",
        )
    event = FundsWithdrawn(
        ts_ns=LiveClock().now_ns(),
        withdrawal_id=row.id,
        idempotency_key=row.idempotency_key,
        account_id=AccountId(row.account_id),
        actor_user_id=row.decision_by or user.id,
        amount=row.amount,
        reason=row.decision_reason or body.reason,
    )
    try:
        await runner.submit(event)
    except ValueError as error:
        if (
            "insufficient available cash" in str(error)
            or "would breach maintenance" in str(error)
            or "consume cash reserved" in str(error)
        ):
            row.status = "REJECTED"
            row.decision_reason = f"Rejected: {error}"
            row.updated_at_ns = LiveClock().now_ns()
            await session.commit()
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(error)) from error
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(error)) from error
    await session.refresh(row)
    return _withdrawal_out(row)


@router.post("/withdrawals/{request_id}/reject", response_model=WithdrawalRequestOut)
async def reject_withdrawal(
    request_id: str,
    body: WithdrawalDecisionIn,
    user: models.User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> WithdrawalRequestOut:
    if not user.is_admin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="administrator access required"
        )
    row = await AdminRepository(session).withdrawal(request_id, for_update=True)
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="unknown withdrawal request"
        )
    if row.status == "REJECTED":
        return _withdrawal_out(row)
    if row.status != "PENDING":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"cannot reject a {row.status.lower()} withdrawal",
        )
    row.status = "REJECTED"
    row.decision_by = user.id
    row.decision_reason = body.reason
    row.updated_at_ns = LiveClock().now_ns()
    await session.flush()
    return _withdrawal_out(row)


@router.patch("/users/{user_id}/status", response_model=UserStatusEventOut)
async def change_user_status(
    user_id: str,
    body: UserStatusChangeIn,
    idempotency_key: str = Header(alias="Idempotency-Key", min_length=8, max_length=96),
    user: models.User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> UserStatusEventOut:
    if not user.is_admin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="administrator access required"
        )
    if user_id == user.id:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="administrators cannot change their own access",
        )
    mark_unscoped(session)
    target = await session.get(models.User, user_id)
    if target is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="unknown user")
    if target.is_admin:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="administrator accounts cannot be suspended through this endpoint",
        )
    key = hashlib.sha256(f"{user_id}:{idempotency_key}".encode()).hexdigest()
    event_id = str(
        uuid.uuid5(uuid.NAMESPACE_URL, f"tengine:user-status:{user_id}:{idempotency_key}")
    )
    existing = await session.get(models.UserStatusEvent, event_id)
    if existing is not None:
        if (
            existing.is_active != body.is_active
            or existing.reason != body.reason
            or existing.actor_user_id != user.id
        ):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Idempotency-Key was already used for a different status change",
            )
        return UserStatusEventOut(
            event_id=existing.id,
            user_id=existing.target_user_id,
            is_active=existing.is_active,
            actor_user_id=existing.actor_user_id,
            reason=existing.reason,
            idempotency_key=idempotency_key,
            created_at_ns=existing.created_at_ns,
        )
    now = LiveClock().now_ns()
    target.is_active = body.is_active
    event = models.UserStatusEvent(
        id=event_id,
        target_user_id=user_id,
        actor_user_id=user.id,
        is_active=body.is_active,
        reason=body.reason,
        idempotency_key=key,
        created_at_ns=now,
    )
    session.add(event)
    try:
        await session.flush()
    except IntegrityError as error:
        # Concurrent retries can race between the initial lookup and the INSERT, and
        # the losing transaction may reach this point before the winner has committed.
        # The unique key is what decides who won, so wait briefly for that row to
        # become visible and replay it, rather than answering 409 to a request that is
        # byte-for-byte the one that succeeded.
        await session.rollback()
        for attempt in range(_REPLAY_ATTEMPTS):
            mark_unscoped(session)
            existing = await session.get(models.UserStatusEvent, event_id)
            if existing is not None:
                if (
                    existing.is_active != body.is_active
                    or existing.reason != body.reason
                    or existing.actor_user_id != user.id
                ):
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail="Idempotency-Key was already used for a different status change",
                    ) from error
                return UserStatusEventOut(
                    event_id=existing.id,
                    user_id=existing.target_user_id,
                    is_active=existing.is_active,
                    actor_user_id=existing.actor_user_id,
                    reason=existing.reason,
                    idempotency_key=idempotency_key,
                    created_at_ns=existing.created_at_ns,
                )
            await asyncio.sleep(_REPLAY_DELAY_SECONDS * (attempt + 1))
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Idempotency-Key conflicts with an existing user status change",
        ) from error
    return UserStatusEventOut(
        event_id=event_id,
        user_id=user_id,
        is_active=body.is_active,
        actor_user_id=user.id,
        reason=body.reason,
        idempotency_key=idempotency_key,
        created_at_ns=now,
    )


def _deposit_out(row: models.DepositRequest) -> DepositRequestOut:
    return DepositRequestOut(
        request_id=row.id,
        account_id=row.account_id,
        requester_user_id=row.requester_user_id,
        amount=str(row.amount),
        reason=row.reason,
        status=row.status,
        decision_reason=row.decision_reason,
        decision_by=row.decision_by,
        idempotency_key=row.idempotency_key,
        created_at_ns=row.created_at_ns,
        updated_at_ns=row.updated_at_ns,
    )


@user_router.post(
    "/accounts/{account_id}/deposits",
    response_model=DepositRequestOut,
    status_code=status.HTTP_201_CREATED,
)
async def request_deposit(
    account_id: str,
    body: DepositRequestIn,
    idempotency_key: str = Header(alias="Idempotency-Key", min_length=8, max_length=96),
    user: models.User = Depends(get_current_user),
    tenant: TenantContext = Depends(get_tenant),
    session: AsyncSession = Depends(get_session),
) -> DepositRequestOut:
    if not tenant.owns(AccountId(account_id)):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="unknown account")
    key = hashlib.sha256(f"{user.id}:{idempotency_key}".encode()).hexdigest()
    request_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"tengine:deposit:{user.id}:{idempotency_key}"))
    existing = await session.get(models.DepositRequest, request_id)
    if existing is not None:
        if (
            existing.account_id != account_id
            or existing.amount != body.parsed_amount()
            or existing.reason != body.reason
            or existing.idempotency_key != key
        ):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Idempotency-Key was already used for a different request",
            )
        return _deposit_out(existing)
    now = LiveClock().now_ns()
    row = models.DepositRequest(
        id=request_id,
        account_id=account_id,
        requester_user_id=user.id,
        amount=body.parsed_amount(),
        reason=body.reason,
        status="PENDING",
        idempotency_key=key,
        created_at_ns=now,
        updated_at_ns=now,
    )
    session.add(row)
    try:
        await session.flush()
    except IntegrityError as error:
        await session.rollback()
        existing = await session.get(models.DepositRequest, request_id)
        if (
            existing is not None
            and existing.account_id == account_id
            and existing.amount == body.parsed_amount()
            and existing.reason == body.reason
            and existing.idempotency_key == key
        ):
            return _deposit_out(existing)
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Idempotency-Key conflicts with an existing deposit request",
        ) from error
    return _deposit_out(row)


@user_router.get("/accounts/{account_id}/deposits", response_model=list[DepositRequestOut])
async def list_my_deposits(
    account_id: str,
    limit: int = Query(default=100, ge=1, le=500),
    tenant: TenantContext = Depends(get_tenant),
    session: AsyncSession = Depends(get_session),
) -> list[DepositRequestOut]:
    if not tenant.owns(AccountId(account_id)):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="unknown account")
    rows = await RequestRepository(session, tenant).deposits(AccountId(account_id), limit=limit)
    return [_deposit_out(row) for row in rows]


@router.get("/deposits", response_model=list[DepositRequestOut])
async def list_deposits_for_admin(
    request_status: str | None = Query(
        default=None, alias="status", pattern="^(PENDING|PROCESSING|APPROVED|REJECTED)$"
    ),
    limit: int = Query(default=100, ge=1, le=500),
    user: models.User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> list[DepositRequestOut]:
    if not user.is_admin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="administrator access required"
        )
    rows = await AdminRepository(session).deposits(status=request_status, limit=limit)
    return [_deposit_out(row) for row in rows]


@router.post("/deposits/{request_id}/approve", response_model=DepositRequestOut)
async def approve_deposit(
    request_id: str,
    body: WithdrawalDecisionIn,
    user: models.User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
    runner: EngineRunner = Depends(get_runner),
) -> DepositRequestOut:
    if not user.is_admin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="administrator access required"
        )
    row = await AdminRepository(session).deposit(request_id, for_update=True)
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="unknown deposit request")
    if row.status == "APPROVED":
        return _deposit_out(row)
    if row.status == "REJECTED":
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="deposit was rejected")
    if row.status == "PENDING":
        row.status = "PROCESSING"
        row.decision_by = user.id
        row.decision_reason = body.reason
        row.updated_at_ns = LiveClock().now_ns()
        await session.commit()
    # Resume the durable approval using its original actor/reason. Projection and
    # ledger idempotency make replay safe after a process interruption.
    elif row.status == "PROCESSING" and (row.decision_by is None or row.decision_reason is None):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="processing deposit is missing its original decision",
        )
    event = FundsDeposited(
        ts_ns=LiveClock().now_ns(),
        account_id=AccountId(row.account_id),
        amount=row.amount,
        reference=f"approved deposit request {row.id}",
        request_id=row.id,
        actor_user_id=row.decision_by or user.id,
        approval_reason=row.decision_reason or body.reason,
    )
    await runner.submit(event)
    await session.refresh(row)
    return _deposit_out(row)


@router.post("/deposits/{request_id}/reject", response_model=DepositRequestOut)
async def reject_deposit(
    request_id: str,
    body: WithdrawalDecisionIn,
    user: models.User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> DepositRequestOut:
    if not user.is_admin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="administrator access required"
        )
    row = await AdminRepository(session).deposit(request_id, for_update=True)
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="unknown deposit request")
    if row.status == "REJECTED":
        return _deposit_out(row)
    if row.status != "PENDING":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"cannot reject a {row.status.lower()} deposit",
        )
    row.status = "REJECTED"
    row.decision_by = user.id
    row.decision_reason = body.reason
    row.updated_at_ns = LiveClock().now_ns()
    await session.flush()
    return _deposit_out(row)

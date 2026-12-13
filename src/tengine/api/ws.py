"""WebSocket event stream.

Subscribers receive the engine's output as it happens: acceptances, fills, triggers,
cancellations, and market quotes. This is the "→ WS push" at the end of the Phase 3
chain, and it is what makes the demo feel like a trading system rather than a database
with a REST facade.

Filtering
---------
Every outgoing event is checked against the socket's tenant before it is sent. The
engine's bus is global -- it carries every account's fills -- so this is the one place
where forgetting the check leaks another user's trading activity in real time. Market
data carries no ``account_id`` and is broadcast to everyone, which is correct: a quote
is public.

Authentication
--------------
Browsers cannot set headers on a WebSocket handshake, so the token comes as a query
parameter. That is the standard workaround and it has a real cost -- query strings end
up in server logs and browser history in a way that an ``Authorization`` header does
not. It is acceptable here because these are short-lived access tokens, and the
alternative (a first-message auth handshake) adds a stateful protocol step for a demo
surface. Worth revisiting before this is anything but a portfolio project.

Backpressure
------------
A slow client must not stall the engine. Each socket owns a bounded queue and the bus
subscriber drops the *oldest* event when it overflows, so a stalled browser tab
degrades its own stream instead of blocking the single writer that everyone shares.
"""

from __future__ import annotations

import asyncio
import contextlib
from typing import Final

from fastapi import APIRouter, Query, WebSocket, WebSocketDisconnect, status

from tengine.api.config import Settings
from tengine.api.security import ACCESS, TokenError, decode_token
from tengine.core.events import (
    Event,
    IndexPriceUpdated,
    MarketQuote,
    MarketTrade,
    MarkPriceUpdated,
    TradeExecuted,
    dumps_canonical,
    encode_event,
)
from tengine.persistence.repositories import AuthRepository
from tengine.tenancy.context import TenantContext

__all__ = ["router"]

router = APIRouter(tags=["stream"])

_QUEUE_SIZE: Final = 256
_AUTH_RECHECK_INTERVAL_SECONDS: Final = 10.0


def _is_public(event: Event) -> bool:
    """Market data belongs to everyone; order events belong to one account.

    ``TradeExecuted`` is here because it is a *tape*: a print between two users of this
    system is public in exactly the way a print from the outside market is. It carries
    no account id and no order ids by construction (see ``core.events``), which is what
    makes broadcasting it safe -- the two ``OrderFilled`` events that accompany it stay
    private to their owners and are filtered by the branch below.
    """
    return isinstance(
        event,
        MarketQuote | MarketTrade | IndexPriceUpdated | MarkPriceUpdated | TradeExecuted,
    )


def _visible_to(event: Event, tenant: TenantContext) -> bool:
    if _is_public(event):
        return True
    account = getattr(event, "account_id", None)
    if account is None:  # pragma: no cover - every private event carries one
        return False
    return tenant.owns(account)


async def _authenticate(websocket: WebSocket, token: str) -> TenantContext | None:
    """Resolve the socket's tenant, or None if the token is no good."""
    settings: Settings = websocket.app.state.settings
    try:
        claims = decode_token(settings, token, expected=ACCESS)
    except TokenError:
        return None

    factory = websocket.app.state.session_factory
    async with factory() as session:
        auth = AuthRepository(session)
        user = await auth.user_by_id(claims.user_id)
        if user is None or not user.is_active:
            return None
        return await auth.tenant_for(user)


@router.websocket("/ws")
async def stream(websocket: WebSocket, token: str = Query(...)) -> None:
    tenant = await _authenticate(websocket, token)
    if tenant is None:
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION, reason="invalid token")
        return

    await websocket.accept()
    queue: asyncio.Queue[Event] = asyncio.Queue(maxsize=_QUEUE_SIZE)

    async def _receive(event: Event) -> None:
        if not _visible_to(event, tenant):
            return
        try:
            queue.put_nowait(event)
        except asyncio.QueueFull:
            # Drop the oldest rather than awaiting: this callback runs inside the
            # engine's single writer task, so blocking here would stall every account's
            # trading on one slow socket.
            with contextlib.suppress(asyncio.QueueEmpty):
                queue.get_nowait()
            with contextlib.suppress(asyncio.QueueFull):
                queue.put_nowait(event)

    subscription = websocket.app.state.bus.subscribe(_receive)

    try:
        await websocket.send_json({"type": "ready", "accounts": sorted(tenant.account_ids)})
        loop = asyncio.get_running_loop()
        last_auth_check = loop.time()
        while True:
            if loop.time() - last_auth_check >= _AUTH_RECHECK_INTERVAL_SECONDS:
                async with websocket.app.state.session_factory() as session:
                    user = await AuthRepository(session).user_by_id(tenant.user_id)
                if user is None or not user.is_active:
                    await websocket.close(
                        code=status.WS_1008_POLICY_VIOLATION, reason="account suspended"
                    )
                    return
                last_auth_check = loop.time()
            try:
                event = await asyncio.wait_for(queue.get(), timeout=_AUTH_RECHECK_INTERVAL_SECONDS)
            except TimeoutError:
                continue
            await websocket.send_text(dumps_canonical(encode_event(event)))
    except WebSocketDisconnect:
        pass
    except (RuntimeError, ConnectionError):
        # The socket went away between the queue read and the send. Nothing to do but
        # unsubscribe, which the finally block handles.
        pass
    finally:
        subscription.cancel()

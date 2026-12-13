"""Domain events and their deterministic codec.

Events are frozen, slotted dataclasses carrying **event time** (``ts_ns``, from a
``Clock``) but *not* a sequence number. Ordering is assigned by the journal when the
event is appended, which keeps events pure values that can be constructed and compared
freely in tests without inventing sequence numbers.

Every event class declares ``EVENT_TYPE`` and ``VERSION``. The type string is what
lands in the journal, so renaming a Python class never breaks replay of an old journal;
the version is bumped whenever a field's meaning changes, so a future reader can
migrate old records instead of misreading them. This matters because the journal is
the audit trail and is meant to be replayable for the life of the project.

The codec is deliberately hand-written rather than pydantic/attrs-based for one reason:
it must be **exactly** deterministic and must never emit a float. Money is written as
a canonical decimal string, keys are sorted, and separators are fixed, so the same
event sequence always produces byte-identical journal output. The replay determinism
test depends on that.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, fields, is_dataclass
from enum import Enum
from types import UnionType
from typing import (
    ClassVar,
    Final,
    NewType,
    Union,
    get_args,
    get_origin,
    get_type_hints,
)

from tengine.core.fixed import Fixed, Money, Price, Quantity

__all__ = [
    "AccountId",
    "AccountValuationUpdated",
    "AdminBalanceAdjusted",
    "Event",
    "FillId",
    "FinancialDirection",
    "FundsDeposited",
    "FundsWithdrawn",
    "HedgeModeActivated",
    "IndexPriceUpdated",
    "InstrumentId",
    "JsonValue",
    "MarginStatusChanged",
    "MarkPriceUpdated",
    "MarketQuote",
    "MarketTrade",
    "OptionSettled",
    "OrderAccepted",
    "OrderAmendRejected",
    "OrderAmendRequested",
    "OrderAmended",
    "OrderCancelRejected",
    "OrderCancelRequested",
    "OrderCanceled",
    "OrderExpired",
    "OrderExpirySweep",
    "OrderFilled",
    "OrderId",
    "OrderRejected",
    "OrderRiskRejected",
    "OrderStatus",
    "OrderSubmitted",
    "OrderTriggerRejectRequested",
    "OrderTriggered",
    "OrderType",
    "PositionId",
    "SettlementAction",
    "Side",
    "TimeInForce",
    "TradeExecuted",
    "TradeId",
    "decode_event",
    "encode_event",
    "event_class_for",
    "register_event",
]

type JsonScalar = str | int | bool | None
"""What a single encoded field may be. Deliberately excludes float."""

type JsonValue = JsonScalar | list[JsonValue] | dict[str, JsonValue]
"""Any JSON-representable value. Floats are excluded system-wide, on purpose."""


AccountId = NewType("AccountId", str)
OrderId = NewType("OrderId", str)
PositionId = NewType("PositionId", str)
FillId = NewType("FillId", str)
TradeId = NewType("TradeId", str)
InstrumentId = NewType("InstrumentId", str)


class Side(Enum):
    BUY = "BUY"
    SELL = "SELL"

    @property
    def is_buy(self) -> bool:
        return self is Side.BUY

    def opposite(self) -> Side:
        return Side.SELL if self is Side.BUY else Side.BUY


class OrderType(Enum):
    MARKET = "MARKET"
    LIMIT = "LIMIT"
    STOP = "STOP"
    STOP_LIMIT = "STOP_LIMIT"


class TimeInForce(Enum):
    DAY = "DAY"
    GTC = "GTC"
    IOC = "IOC"
    FOK = "FOK"


class OrderStatus(Enum):
    """The OMS lifecycle. Transitions are enforced in ``tengine.oms.state_machine``."""

    NEW = "NEW"
    PENDING = "PENDING"
    PARTIALLY_FILLED = "PARTIALLY_FILLED"
    FILLED = "FILLED"
    CANCELED = "CANCELED"
    REJECTED = "REJECTED"
    EXPIRED = "EXPIRED"

    @property
    def is_terminal(self) -> bool:
        return self in _TERMINAL_STATUSES


_TERMINAL_STATUSES: Final = frozenset(
    {OrderStatus.FILLED, OrderStatus.CANCELED, OrderStatus.REJECTED, OrderStatus.EXPIRED}
)


# --------------------------------------------------------------------------------------
# Base
# --------------------------------------------------------------------------------------

_REGISTRY: Final[dict[str, type[Event]]] = {}


@dataclass(frozen=True, slots=True, kw_only=True)
class Event:
    """Base for all domain events.

    ``ts_ns`` is event time from a ``Clock``, never a wall-clock read at construction.
    """

    EVENT_TYPE: ClassVar[str] = ""
    VERSION: ClassVar[int] = 1

    ts_ns: int


def register_event[E: Event](cls: type[E]) -> type[E]:
    """Register an event class for decoding. Apply *above* ``@dataclass``.

    Registration is an explicit decorator rather than ``__init_subclass__`` because
    ``@dataclass(slots=True)`` does not mutate a class -- it builds a replacement one.
    A subclass hook therefore fires twice and captures the pre-slots class, so the
    registry would hand back a type whose instances the codec never actually produces.
    Decorators apply bottom-up, so this always sees the final class.
    """
    event_type = cls.__dict__.get("EVENT_TYPE")
    if not event_type:
        raise TypeError(f"{cls.__name__} must declare a non-empty EVENT_TYPE")
    existing = _REGISTRY.get(event_type)
    if existing is not None:
        raise RuntimeError(
            f"duplicate EVENT_TYPE {event_type!r}: {existing.__name__} and {cls.__name__}"
        )
    _REGISTRY[event_type] = cls
    return cls


def event_class_for(event_type: str) -> type[Event]:
    try:
        return _REGISTRY[event_type]
    except KeyError:
        raise LookupError(
            f"unknown event type {event_type!r}; a journal written by a newer build "
            "cannot be replayed by this one"
        ) from None


# --------------------------------------------------------------------------------------
# Market data events
# --------------------------------------------------------------------------------------


@register_event
@dataclass(frozen=True, slots=True, kw_only=True)
class IndexPriceUpdated(Event):
    """Durable, independently sourced Index Price snapshot for one instrument."""

    EVENT_TYPE: ClassVar[str] = "market.index_price_updated"

    instrument_id: InstrumentId
    price: Price
    source_count: int

    def __post_init__(self) -> None:
        if not self.price.is_positive:
            raise ValueError("index price must be positive")
        if self.source_count < 1:
            raise ValueError("index price source_count must be positive")


@register_event
@dataclass(frozen=True, slots=True, kw_only=True)
class MarkPriceUpdated(Event):
    """Durable Mark Price derived from an Index Price and configured premium."""

    EVENT_TYPE: ClassVar[str] = "market.mark_price_updated"

    instrument_id: InstrumentId
    price: Price
    index_price: Price
    premium_bps: int

    def __post_init__(self) -> None:
        if not self.price.is_positive or not self.index_price.is_positive:
            raise ValueError("mark and index prices must be positive")
        if self.premium_bps <= -10_000:
            raise ValueError("mark premium must keep the resulting price positive")


@register_event
@dataclass(frozen=True, slots=True, kw_only=True)
class MarketQuote(Event):
    """Top-of-book bid/ask with displayed sizes in standard lots.

    Provider sizes in underlying units are normalized before this event reaches the
    engine. Market orders fill against these quotes, never against the last price.
    """

    EVENT_TYPE: ClassVar[str] = "market.quote"

    instrument_id: InstrumentId
    bid: Price
    ask: Price
    bid_size: Quantity
    ask_size: Quantity

    def __post_init__(self) -> None:
        if not self.bid.is_positive or not self.ask.is_positive:
            raise ValueError("market quote prices must be positive")
        if self.ask < self.bid:
            raise ValueError("market quote ask cannot be below bid")
        if self.bid_size.is_negative or self.ask_size.is_negative:
            raise ValueError("market quote sizes cannot be negative")


@register_event
@dataclass(frozen=True, slots=True, kw_only=True)
class MarketTrade(Event):
    """A trade print whose size is expressed in standard lots.

    Provider underlying-unit quantities are normalized before this event reaches the
    engine. Limit fills require the market to trade through the print price.
    """

    EVENT_TYPE: ClassVar[str] = "market.trade"

    instrument_id: InstrumentId
    price: Price
    size: Quantity

    def __post_init__(self) -> None:
        if not self.price.is_positive:
            raise ValueError("market trade price must be positive")
        if self.size.is_negative:
            raise ValueError("market trade size cannot be negative")


# --------------------------------------------------------------------------------------
# Order lifecycle events
# --------------------------------------------------------------------------------------


@register_event
@dataclass(frozen=True, slots=True, kw_only=True)
class HedgeModeActivated(Event):
    """Durable cutover from legacy netted positions to independent hedge legs."""

    EVENT_TYPE: ClassVar[str] = "portfolio.hedge_mode_activated"

    mode_version: int = 1


@register_event
@dataclass(frozen=True, slots=True, kw_only=True)
class OrderSubmitted(Event):
    """An order command; quantity is always expressed in standard lots."""

    EVENT_TYPE: ClassVar[str] = "order.submitted"

    account_id: AccountId
    order_id: OrderId
    instrument_id: InstrumentId
    side: Side
    order_type: OrderType
    quantity: Quantity
    time_in_force: TimeInForce
    limit_price: Price | None = None
    stop_price: Price | None = None
    position_id: PositionId | None = None
    """Target position for an explicit reduce-only order; absent for a new hedge leg."""

    protection_group_id: str | None = None
    """Shared identity for the SL/TP pair protecting one position."""


@register_event
@dataclass(frozen=True, slots=True, kw_only=True)
class OrderAccepted(Event):
    EVENT_TYPE: ClassVar[str] = "order.accepted"

    account_id: AccountId
    order_id: OrderId


@register_event
@dataclass(frozen=True, slots=True, kw_only=True)
class OrderRejected(Event):
    EVENT_TYPE: ClassVar[str] = "order.rejected"

    account_id: AccountId
    order_id: OrderId
    reason: str


@register_event
@dataclass(frozen=True, slots=True, kw_only=True)
class OrderAmendRequested(Event):
    """Atomic amendment command for a still-working order."""

    EVENT_TYPE: ClassVar[str] = "order.amend_requested"

    account_id: AccountId
    order_id: OrderId
    expected_quantity: Quantity
    expected_filled_quantity: Quantity
    expected_limit_price: Price | None
    expected_stop_price: Price | None
    expected_time_in_force: TimeInForce
    quantity: Quantity
    limit_price: Price | None
    stop_price: Price | None
    time_in_force: TimeInForce


@register_event
@dataclass(frozen=True, slots=True, kw_only=True)
class OrderAmended(Event):
    EVENT_TYPE: ClassVar[str] = "order.amended"

    account_id: AccountId
    order_id: OrderId
    quantity: Quantity
    limit_price: Price | None
    stop_price: Price | None
    time_in_force: TimeInForce


@register_event
@dataclass(frozen=True, slots=True, kw_only=True)
class OrderAmendRejected(Event):
    EVENT_TYPE: ClassVar[str] = "order.amend_rejected"

    account_id: AccountId
    order_id: OrderId
    reason: str


@register_event
@dataclass(frozen=True, slots=True, kw_only=True)
class ForcedPositionCloseRequested(Event):
    """Close one position immediately at the last known executable quote.

    This command is reserved for the negative-equity stop-out path. Unlike an ordinary
    market order it carries the last known close-side price, so a closed market does not
    leave the account exposed while waiting for another quote.
    """

    EVENT_TYPE: ClassVar[str] = "position.forced_close_requested"

    account_id: AccountId
    order_id: OrderId
    instrument_id: InstrumentId
    position_id: PositionId
    side: Side
    quantity: Quantity
    price: Price


@register_event
@dataclass(frozen=True, slots=True, kw_only=True)
class OrderFilled(Event):
    """An execution; quantity and leaves_quantity are standard lots."""

    EVENT_TYPE: ClassVar[str] = "order.filled"

    account_id: AccountId
    order_id: OrderId
    fill_id: FillId
    instrument_id: InstrumentId
    side: Side
    price: Price
    quantity: Quantity
    fees: Money
    leaves_quantity: Quantity
    """Unfilled remainder after this fill. Zero means the order is now FILLED."""
    position_id: PositionId | None = None
    """Position affected by this fill. Opening fills use their order ID as position ID."""


@register_event
@dataclass(frozen=True, slots=True, kw_only=True)
class OrderCanceled(Event):
    EVENT_TYPE: ClassVar[str] = "order.canceled"

    account_id: AccountId
    order_id: OrderId
    reason: str


@register_event
@dataclass(frozen=True, slots=True, kw_only=True)
class OrderCancelRequested(Event):
    """A *command*: someone asked to cancel. The engine answers with ``OrderCanceled``
    or ``OrderCancelRejected`` -- the request and its outcome are separate records so
    the journal shows attempts that failed, not just the ones that worked."""

    EVENT_TYPE: ClassVar[str] = "order.cancel_requested"

    account_id: AccountId
    order_id: OrderId


@register_event
@dataclass(frozen=True, slots=True, kw_only=True)
class OrderCancelRejected(Event):
    EVENT_TYPE: ClassVar[str] = "order.cancel_rejected"

    account_id: AccountId
    order_id: OrderId
    reason: str


@register_event
@dataclass(frozen=True, slots=True, kw_only=True)
class OrderExpirySweep(Event):
    """Journalled timer command to expire DAY orders at UTC midnight."""

    EVENT_TYPE: ClassVar[str] = "order.expiry_sweep"


@register_event
@dataclass(frozen=True, slots=True, kw_only=True)
class OrderTriggerRejectRequested(Event):
    """Reject a working pending order that fails risk revalidation at its trigger."""

    EVENT_TYPE: ClassVar[str] = "order.trigger_reject_requested"

    account_id: AccountId
    order_id: OrderId
    reason: str


@register_event
@dataclass(frozen=True, slots=True, kw_only=True)
class OrderExpired(Event):
    """A working DAY order reached its first UTC midnight boundary."""

    EVENT_TYPE: ClassVar[str] = "order.expired"

    account_id: AccountId
    order_id: OrderId
    reason: str


@register_event
@dataclass(frozen=True, slots=True, kw_only=True)
class OrderTriggered(Event):
    """A stop or stop-limit order's trigger price was touched.

    Emitted separately from the fill it usually causes, because the trigger and the
    execution are genuinely different moments: a stop-limit triggers into a resting
    limit order that may not fill for a long time, or ever.
    """

    EVENT_TYPE: ClassVar[str] = "order.triggered"

    account_id: AccountId
    order_id: OrderId
    trigger_price: Price
    """The market price that crossed the stop, not the stop price itself."""


# --------------------------------------------------------------------------------------
# The tape
# --------------------------------------------------------------------------------------


@register_event
@dataclass(frozen=True, slots=True, kw_only=True)
class TradeExecuted(Event):
    """Two users' orders crossed inside the book. This is the public print.

    It carries no ``account_id`` and no order ids, because a tape does not have them:
    at a real venue the print is public and says what traded, while who traded is
    private to the two parties. That split is load-bearing here rather than cosmetic --
    ``api/ws.py`` decides what to broadcast by exactly this rule, so a trade record
    holding either party's identity would leak one account's activity to every
    listening socket the moment it was published.

    The money moves through the two ``OrderFilled`` events emitted immediately after
    this one, one per side, which is what the books consume. Nothing accounting-related
    reads this event; it exists for the chart, the tape, and the audit trail.
    """

    EVENT_TYPE: ClassVar[str] = "market.trade_executed"

    trade_id: TradeId
    instrument_id: InstrumentId
    price: Price
    """The resting order's price. The maker sets the price, as at any real venue."""

    quantity: Quantity
    aggressor: Side
    """Which side took liquidity. The direction a tape reader infers pressure from."""


# --------------------------------------------------------------------------------------
# Risk
# --------------------------------------------------------------------------------------


@register_event
@dataclass(frozen=True, slots=True, kw_only=True)
class OrderRiskRejected(Event):
    """An order refused by pre-trade risk, before the engine ever saw it.

    Deliberately self-contained: it carries the order's terms rather than referring to
    an ``OrderSubmitted`` that was never journalled. That is what keeps replay honest --
    the engine cannot accept an order it was never given, so a replayed journal
    reproduces the refusal by simply not containing the submission, with no risk state
    to reconstruct and no chance of the two diverging.
    """

    EVENT_TYPE: ClassVar[str] = "order.risk_rejected"

    account_id: AccountId
    order_id: OrderId
    instrument_id: InstrumentId
    side: Side
    order_type: OrderType
    quantity: Quantity
    reason: str
    required: Money
    """What the order would have cost. Zero when the refusal was not about affordability."""

    available: Money
    """Buying power at the moment of refusal."""


@register_event
@dataclass(frozen=True, slots=True, kw_only=True)
class MarginStatusChanged(Event):
    """An account moved between margin states.

    Emitted only on a *transition*, not on every heartbeat: a status that has not
    changed is not news, and publishing it twice a second would drown the event stream
    it shares with fills.
    """

    EVENT_TYPE: ClassVar[str] = "margin.status_changed"

    account_id: AccountId
    previous: str
    current: str
    equity: Money
    requirement: Money
    ratio_bps: int | None


@register_event
@dataclass(frozen=True, slots=True, kw_only=True)
class AccountValuationUpdated(Event):
    """Ephemeral, account-private mark-to-market update.

    This event is published to the WebSocket bus after a quote has been applied. It is
    deliberately not appended to the journal: the journal records business facts,
    while this is a derived view that can always be rebuilt from the ledger and marks.
    """

    EVENT_TYPE: ClassVar[str] = "account.valuation_updated"

    account_id: AccountId
    balance: Money
    cash: Money
    equity: Money
    used_margin: Money
    free_margin: Money
    margin_level_bps: int | None
    unrealized_pnl: Money
    realized_pnl: Money
    fees: Money
    maintenance_requirement: Money
    excess: Money
    deficiency: Money
    margin_ratio_bps: int | None
    stale_marks: bool
    pending_margin: Money
    pending_cash: Money


# --------------------------------------------------------------------------------------
# Funding
# --------------------------------------------------------------------------------------


class FinancialDirection(Enum):
    CREDIT = "CREDIT"
    DEBIT = "DEBIT"


@register_event
@dataclass(frozen=True, slots=True, kw_only=True)
class AdminBalanceAdjusted(Event):
    """Auditable administrator credit/debit command."""

    EVENT_TYPE: ClassVar[str] = "funds.admin_adjusted"
    adjustment_id: str
    idempotency_key: str
    account_id: AccountId
    actor_user_id: str
    direction: FinancialDirection
    amount: Money
    reason: str

    def __post_init__(self) -> None:
        if not self.amount.is_positive:
            raise ValueError("admin adjustment amount must be positive")
        if not self.idempotency_key or len(self.idempotency_key) > 96:
            raise ValueError("idempotency_key must contain 1 to 96 characters")
        if not self.reason.strip() or len(self.reason) > 500:
            raise ValueError("reason must contain 1 to 500 characters")


@register_event
@dataclass(frozen=True, slots=True, kw_only=True)
class FundsWithdrawn(Event):
    """Approved cash withdrawal, posted exactly once through the ledger."""

    EVENT_TYPE: ClassVar[str] = "funds.withdrawn"

    withdrawal_id: str
    idempotency_key: str
    account_id: AccountId
    actor_user_id: str
    amount: Money
    reason: str

    def __post_init__(self) -> None:
        if not self.amount.is_positive:
            raise ValueError("withdrawal amount must be positive")
        if not self.idempotency_key or len(self.idempotency_key) > 96:
            raise ValueError("idempotency_key must contain 1 to 96 characters")
        if not self.reason.strip() or len(self.reason) > 500:
            raise ValueError("reason must contain 1 to 500 characters")


@register_event
@dataclass(frozen=True, slots=True, kw_only=True)
class FundsDeposited(Event):
    """Cash paid into an account.

    Every account needs an opening balance before it can trade, and money must enter
    the books through an event like every other value: a balance that appeared without
    a posting behind it would break the audit trail on its very first row.
    """

    EVENT_TYPE: ClassVar[str] = "funds.deposited"

    account_id: AccountId
    amount: Money
    reference: str
    """Why the money arrived -- an opening grant, a top-up. Carried into the posting memo."""

    request_id: str | None = None
    """Stable request identity for idempotent administrator-approved deposits."""

    actor_user_id: str | None = None
    """Administrator who approved a requested deposit, if applicable."""

    approval_reason: str | None = None
    """Administrator decision reason for a requested deposit, if applicable."""


# --------------------------------------------------------------------------------------
# Option settlement
# --------------------------------------------------------------------------------------


class SettlementAction(Enum):
    """What became of an option at expiry, or on early exercise."""

    EXPIRED_WORTHLESS = "EXPIRED_WORTHLESS"
    """Out of the money, or too little in the money to be worth the exercise cost."""

    EXERCISED = "EXERCISED"
    """The holder exercised. Our position was long."""

    ASSIGNED = "ASSIGNED"
    """A holder somewhere exercised and we were selected. Our position was short.

    Distinct from ``EXERCISED`` because it is not our decision -- which is the whole
    character of being short an option.
    """


@register_event
@dataclass(frozen=True, slots=True, kw_only=True)
class OptionSettled(Event):
    """An option position was settled.

    This is the *narrative* record: what happened, to which contract, and why. The
    money moves through the ``OrderFilled`` events emitted alongside it, whose ids are
    carried here so the two are linked in the journal.

    Keeping the two separate mirrors a real broker statement, which shows an assignment
    line *and* the resulting stock trade. It also keeps the accounting honest: an
    exercise genuinely moves stock and cash exactly as a trade does, so it is posted by
    the same code that posts trades rather than by a parallel path that could drift
    from it.
    """

    EVENT_TYPE: ClassVar[str] = "option.settled"

    account_id: AccountId
    instrument_id: InstrumentId
    """The option's OCC symbol."""

    underlying_id: InstrumentId
    action: SettlementAction
    contracts: Quantity
    """How many contracts settled. Unsigned; ``was_short`` carries the direction."""

    was_short: bool
    strike: Price
    spot: Price
    """The reference price the decision was made against."""

    intrinsic: Money
    """Total intrinsic value settled, including the multiplier."""

    option_fill_id: FillId
    """The fill that removed the option position."""

    underlying_fill_id: FillId | None = None
    """The fill that delivered or received stock. ``None`` for cash settlement and for
    an option that expired worthless -- in both cases nothing changes hands but cash."""


# --------------------------------------------------------------------------------------
# Codec
# --------------------------------------------------------------------------------------

# A field's declared type comes back from ``get_type_hints`` as an arbitrary typing
# object, so these helpers take ``object`` and narrow at runtime. That keeps the
# module free of explicit ``Any``, which the strict mypy profile forbids in
# ``tengine.core`` -- the codec is the one place tempted to reach for it.

_HINT_CACHE: Final[dict[type[Event], dict[str, object]]] = {}


def _hints_for(cls: type[Event]) -> dict[str, object]:
    cached = _HINT_CACHE.get(cls)
    if cached is None:
        cached = dict(get_type_hints(cls))
        _HINT_CACHE[cls] = cached
    return cached


def _unwrap_optional(hint: object) -> tuple[object, bool]:
    """Reduce ``X | None`` to ``(X, True)``; anything else to ``(hint, False)``."""
    origin = get_origin(hint)
    if origin is Union or origin is UnionType:
        args = [arg for arg in get_args(hint) if arg is not type(None)]
        if len(args) == 1:
            return args[0], True
    return hint, False


def _resolve(hint: object) -> object:
    """Strip NewType wrappers down to their runtime supertype."""
    while hasattr(hint, "__supertype__"):
        hint = hint.__supertype__
    return hint


def _encode_value(value: object) -> JsonScalar:
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, Fixed):
        # Canonical decimal text. Never a float -- JSON floats would reintroduce
        # exactly the precision loss this system is built to avoid.
        return str(value)
    if isinstance(value, Enum):
        encoded = value.value
        if not isinstance(encoded, str | int):
            raise TypeError(f"enum {value!r} has a non-serializable value")
        return encoded
    if isinstance(value, int | str):
        return value
    raise TypeError(f"no encoding defined for {type(value).__name__}")


def _decode_value(hint: object, raw: JsonValue) -> object:
    inner, optional = _unwrap_optional(hint)
    if raw is None:
        if not optional:
            raise ValueError(f"got null for non-optional field of type {hint}")
        return None

    target = _resolve(inner)

    if isinstance(target, type):
        if issubclass(target, Fixed):
            if not isinstance(raw, str):
                raise TypeError(f"expected a decimal string for {target.__name__}, got {raw!r}")
            return target.parse(raw)
        if issubclass(target, Enum):
            return target(raw)
        if target is bool:
            if not isinstance(raw, bool):
                raise TypeError(f"expected bool, got {raw!r}")
            return raw
        if target is int:
            if isinstance(raw, bool) or not isinstance(raw, int):
                raise TypeError(f"expected int, got {raw!r}")
            return raw
        if target is str:
            if not isinstance(raw, str):
                raise TypeError(f"expected str, got {raw!r}")
            return raw

    raise TypeError(f"no decoder defined for {hint}")


def encode_event(event: Event) -> dict[str, JsonValue]:
    """Encode to a JSON-safe dict. Money becomes a string; no floats are ever emitted."""
    if not is_dataclass(event):
        raise TypeError(f"{type(event).__name__} is not a dataclass event")
    if not type(event).EVENT_TYPE:
        raise TypeError(f"{type(event).__name__} does not declare an EVENT_TYPE")

    payload: dict[str, JsonValue] = {
        field.name: _encode_value(getattr(event, field.name)) for field in fields(event)
    }

    return {
        "event_type": type(event).EVENT_TYPE,
        "version": type(event).VERSION,
        "payload": payload,
    }


def decode_event(record: Mapping[str, JsonValue]) -> Event:
    """Rebuild an event from its encoded form, validating the version."""
    try:
        event_type = record["event_type"]
        version = record["version"]
        payload = record["payload"]
    except KeyError as exc:
        raise ValueError(f"malformed event record, missing {exc}") from None

    if not isinstance(event_type, str):
        raise ValueError(f"event_type must be a string, got {event_type!r}")
    if not isinstance(payload, dict):
        raise ValueError(f"payload must be an object, got {type(payload).__name__}")

    cls = event_class_for(event_type)
    if version != cls.VERSION:
        raise ValueError(
            f"{event_type} record is version {version} but this build reads version "
            f"{cls.VERSION}; a migration is needed before this journal can be replayed"
        )

    hints = _hints_for(cls)
    kwargs = {
        field.name: _decode_value(hints[field.name], payload.get(field.name))
        for field in fields(cls)
    }
    # Field names and types are validated above; mypy cannot follow the reflection.
    return cls(**kwargs)  # type: ignore[arg-type]


def dumps_canonical(obj: Mapping[str, JsonValue]) -> str:
    """Deterministic JSON: sorted keys, fixed separators, no NaN, no stray whitespace."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), allow_nan=False)

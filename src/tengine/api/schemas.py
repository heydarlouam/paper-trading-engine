"""Request and response models.

Money crosses this boundary as a **decimal string**, never a JSON number. A JSON number
is a float in most parsers, including every browser, so ``187.55`` would arrive as
187.55000000000001 and the fixed-point discipline maintained everywhere else in the
system would be undone at the last step. Strings round-trip exactly and are what the
event codec already writes into the journal.

Requests therefore take strings and parse them with ``Price.parse``/``Quantity.parse``,
which reject anything with more precision than scale 9 rather than truncating silently.
"""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator

from tengine.core.events import FinancialDirection, OrderType, Side, TimeInForce
from tengine.core.fixed import Money, Price, Quantity

__all__ = [
    "AccountOut",
    "AccountRiskOut",
    "AdminAdjustmentIn",
    "AdminAdjustmentOut",
    "AdminAdjustmentRecordOut",
    "AdminRegistration",
    "AmendOrder",
    "BalancesOut",
    "BookOut",
    "ClosePositionIn",
    "Credentials",
    "DepositRequestIn",
    "DepositRequestOut",
    "DepthLevelOut",
    "FillOut",
    "ImpliedVolatilityIn",
    "ImpliedVolatilityOut",
    "InstrumentOut",
    "LeaderboardEntryOut",
    "LedgerEntryOut",
    "MetricsOut",
    "OptionChainOut",
    "OptionQuoteOut",
    "OrderOut",
    "PlaceOrder",
    "PositionOut",
    "PositionProtectionIn",
    "PositionProtectionOut",
    "QuoteIn",
    "RefreshRequest",
    "Registration",
    "TokenOut",
    "UserOut",
    "UserStatusChangeIn",
    "UserStatusEventOut",
    "WithdrawalDecisionIn",
    "WithdrawalRequestIn",
    "WithdrawalRequestOut",
]

_DECIMAL = Field(pattern=r"^-?\d+(\.\d+)?$", description="Exact decimal string, never a float")


class Base(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class AdminAdjustmentIn(Base):
    amount: Annotated[str, Field(pattern=r"^\d+(\.\d+)?$")]
    direction: FinancialDirection
    reason: Annotated[str, Field(min_length=3, max_length=500)]

    @field_validator("reason")
    @classmethod
    def _non_blank_reason(cls, value: str) -> str:
        normalized = value.strip()
        if len(normalized) < 3:
            raise ValueError("reason must contain at least three non-whitespace characters")
        return normalized

    @field_validator("amount")
    @classmethod
    def _positive_amount(cls, value: str) -> str:
        if not Money.parse(value).is_positive:
            raise ValueError("amount must be positive")
        return value

    def parsed_amount(self) -> Money:
        return Money.parse(self.amount)


class DepositRequestIn(Base):
    amount: Annotated[str, Field(pattern=r"^\d+(\.\d+)?$")]
    reason: Annotated[str, Field(min_length=3, max_length=500)]

    @field_validator("amount")
    @classmethod
    def _positive_amount(cls, value: str) -> str:
        if not Money.parse(value).is_positive:
            raise ValueError("amount must be positive")
        return value

    @field_validator("reason")
    @classmethod
    def _non_blank_reason(cls, value: str) -> str:
        normalized = value.strip()
        if len(normalized) < 3:
            raise ValueError("reason must contain at least three non-whitespace characters")
        return normalized

    def parsed_amount(self) -> Money:
        return Money.parse(self.amount)


class DepositRequestOut(Base):
    request_id: str
    account_id: str
    requester_user_id: str
    amount: str
    reason: str
    status: str
    decision_reason: str | None
    decision_by: str | None
    idempotency_key: str
    created_at_ns: int
    updated_at_ns: int


class WithdrawalRequestIn(Base):
    amount: Annotated[str, Field(pattern=r"^\d+(\.\d+)?$")]
    reason: Annotated[str, Field(min_length=3, max_length=500)]

    @field_validator("amount")
    @classmethod
    def _positive_amount(cls, value: str) -> str:
        if not Money.parse(value).is_positive:
            raise ValueError("amount must be positive")
        return value

    @field_validator("reason")
    @classmethod
    def _non_blank_reason(cls, value: str) -> str:
        normalized = value.strip()
        if len(normalized) < 3:
            raise ValueError("reason must contain at least three non-whitespace characters")
        return normalized

    def parsed_amount(self) -> Money:
        return Money.parse(self.amount)


class WithdrawalDecisionIn(Base):
    reason: Annotated[str, Field(min_length=3, max_length=500)]

    @field_validator("reason")
    @classmethod
    def _non_blank_reason(cls, value: str) -> str:
        normalized = value.strip()
        if len(normalized) < 3:
            raise ValueError("reason must contain at least three non-whitespace characters")
        return normalized


class UserStatusChangeIn(Base):
    is_active: bool
    reason: Annotated[str, Field(min_length=3, max_length=500)]

    @field_validator("reason")
    @classmethod
    def _non_blank_reason(cls, value: str) -> str:
        normalized = value.strip()
        if len(normalized) < 3:
            raise ValueError("reason must contain at least three non-whitespace characters")
        return normalized


class UserStatusEventOut(Base):
    event_id: str
    user_id: str
    is_active: bool
    actor_user_id: str
    reason: str
    idempotency_key: str
    created_at_ns: int


class WithdrawalRequestOut(Base):
    request_id: str
    account_id: str
    requester_user_id: str
    amount: str
    reason: str
    status: str
    decision_reason: str | None
    decision_by: str | None
    idempotency_key: str
    created_at_ns: int
    updated_at_ns: int


class AdminAdjustmentRecordOut(Base):
    adjustment_id: str
    account_id: str
    actor_user_id: str
    direction: FinancialDirection
    amount: str
    reason: str
    idempotency_key: str
    created_at_ns: int


class AdminAdjustmentOut(Base):
    adjustment_id: str
    account_id: str
    direction: FinancialDirection
    amount: str
    reason: str
    idempotency_key: str
    created_at_ns: int
    cash_balance: str
    replayed: bool = False


# ---- auth ------------------------------------------------------------------


class Registration(Base):
    email: EmailStr
    password: Annotated[str, Field(min_length=8, max_length=128)]
    account_name: Annotated[str, Field(min_length=1, max_length=64)] = "main"
    mode: Literal["CASH", "MARGIN"] | None = None
    """Cash cannot borrow, so it cannot be margin-called. None takes the deployment default."""


class AdminRegistration(Registration):
    registration_key: Annotated[str, Field(min_length=1, max_length=256)]


class Credentials(Base):
    email: EmailStr
    password: str


class RefreshRequest(Base):
    refresh_token: str


class TokenOut(Base):
    access_token: str
    refresh_token: str
    token_type: Literal["bearer"] = "bearer"
    expires_in: int


class UserOut(Base):
    id: str
    email: str
    is_admin: bool
    is_active: bool
    created_at_ns: int


# ---- accounts and instruments ----------------------------------------------


class AccountOut(Base):
    id: str
    name: str
    base_currency: str
    mode: str


class InstrumentOut(Base):
    id: str
    symbol: str
    asset_class: str
    multiplier: int
    min_size: str
    max_size: str
    step_size: str
    price_precision: int
    contract_size: str


class BalancesOut(Base):
    account_id: str
    cash: str
    securities: str
    securities_sold_short: str
    realized_pnl: str
    fees: str
    opening_balance: str
    admin_adjustments: str
    withdrawals: str
    equity: str
    unrealized_pnl: str

    @classmethod
    def build(
        cls,
        account_id: str,
        balances: dict[str, Money],
        *,
        equity: Money,
        unrealized: Money,
    ) -> BalancesOut:
        return cls(
            account_id=account_id,
            cash=str(balances["CASH"]),
            securities=str(balances["SECURITIES"]),
            securities_sold_short=str(balances["SECURITIES_SOLD_SHORT"]),
            realized_pnl=str(balances["REALIZED_PNL"]),
            fees=str(balances["FEES"]),
            opening_balance=str(balances["OPENING_BALANCE"]),
            admin_adjustments=str(balances["ADMIN_ADJUSTMENTS"]),
            withdrawals=str(balances["WITHDRAWALS"]),
            equity=str(equity),
            unrealized_pnl=str(unrealized),
        )


# ---- orders ----------------------------------------------------------------


class PlaceOrder(Base):
    account_id: str
    symbol: Annotated[str, Field(min_length=1, max_length=64)]
    side: Side
    order_type: OrderType
    quantity: Annotated[
        str,
        Field(
            pattern=r"^-?\d+(\.\d+)?$",
            description="Order quantity in standard lots, not underlying asset units.",
        ),
    ]
    time_in_force: TimeInForce = TimeInForce.DAY
    limit_price: Annotated[str, _DECIMAL] | None = None
    stop_price: Annotated[str, _DECIMAL] | None = None
    position_id: Annotated[str, Field(min_length=1, max_length=160)] | None = None

    @field_validator("quantity")
    @classmethod
    def _positive_quantity(cls, value: str) -> str:
        if not Quantity.parse(value).is_positive:
            raise ValueError("quantity must be positive")
        return value

    @field_validator("limit_price", "stop_price")
    @classmethod
    def _positive_price(cls, value: str | None) -> str | None:
        if value is not None and not Price.parse(value).is_positive:
            raise ValueError("price must be positive")
        return value

    def parsed_quantity(self) -> Quantity:
        return Quantity.parse(self.quantity)

    def parsed_limit(self) -> Price | None:
        return None if self.limit_price is None else Price.parse(self.limit_price)

    def parsed_stop(self) -> Price | None:
        return None if self.stop_price is None else Price.parse(self.stop_price)


class AmendOrder(Base):
    """Complete replacement terms for an existing working order."""

    quantity: Annotated[str, Field(pattern=r"^\d+(\.\d+)?$")]
    time_in_force: TimeInForce
    limit_price: Annotated[str, _DECIMAL] | None
    stop_price: Annotated[str, _DECIMAL] | None

    @field_validator("quantity")
    @classmethod
    def _positive_quantity(cls, value: str) -> str:
        if not Quantity.parse(value).is_positive:
            raise ValueError("quantity must be positive")
        return value

    @field_validator("limit_price", "stop_price")
    @classmethod
    def _positive_price(cls, value: str | None) -> str | None:
        if value is not None and not Price.parse(value).is_positive:
            raise ValueError("price must be positive")
        return value

    def parsed_quantity(self) -> Quantity:
        return Quantity.parse(self.quantity)

    def parsed_limit(self) -> Price | None:
        return None if self.limit_price is None else Price.parse(self.limit_price)

    def parsed_stop(self) -> Price | None:
        return None if self.stop_price is None else Price.parse(self.stop_price)


class ClosePositionIn(Base):
    """A request to close all or part of one open position.

    ``quantity`` is in standard lots like every other volume in this API, and omitting
    it means "close what is open". The side is never a field: a close has one correct
    side, and letting a caller choose it would let them open a new position through
    the close endpoint.
    """

    account_id: str
    quantity: (
        Annotated[
            str,
            Field(
                pattern=r"^-?\d+(\.\d+)?$",
                description="Lots to close. Omit to close the whole position.",
            ),
        ]
        | None
    ) = None

    @field_validator("quantity")
    @classmethod
    def _positive_quantity(cls, value: str | None) -> str | None:
        if value is not None and not Quantity.parse(value).is_positive:
            raise ValueError("quantity must be positive")
        return value

    def parsed_quantity(self) -> Quantity | None:
        return None if self.quantity is None else Quantity.parse(self.quantity)


class PositionProtectionIn(Base):
    """Position-bound automatic SL/TP levels; either leg may be omitted to clear it."""

    stop_loss: Annotated[str, _DECIMAL] | None = None
    take_profit: Annotated[str, _DECIMAL] | None = None

    @field_validator("stop_loss", "take_profit")
    @classmethod
    def _positive_level(cls, value: str | None) -> str | None:
        if value is not None and not Price.parse(value).is_positive:
            raise ValueError("protection levels must be positive")
        return value

    def parsed_stop_loss(self) -> Price | None:
        return None if self.stop_loss is None else Price.parse(self.stop_loss)

    def parsed_take_profit(self) -> Price | None:
        return None if self.take_profit is None else Price.parse(self.take_profit)


class PositionProtectionOut(Base):
    position_id: str
    quantity: str
    stop_loss_order_id: str | None
    take_profit_order_id: str | None


class OrderOut(Base):
    id: str
    account_id: str
    symbol: str
    side: Side
    order_type: OrderType
    time_in_force: TimeInForce
    status: str
    quantity: str
    filled_quantity: str
    leaves_quantity: str
    limit_price: str | None
    stop_price: str | None
    created_at_ns: int
    updated_at_ns: int
    position_id: str | None = None


class FillOut(Base):
    id: str
    order_id: str
    symbol: str
    side: Side
    price: str
    quantity: str
    fees: str
    executed_at_ns: int
    position_id: str | None = None


class PositionOut(Base):
    position_id: str
    account_id: str
    symbol: str
    quantity: str
    cost_basis: str
    average_cost: str
    realized_pnl: str
    unrealized_pnl: str | None = None
    mark: str | None = None


class LedgerEntryOut(Base):
    id: str
    txn_id: str
    account_type: str
    debit: str
    credit: str
    created_at_ns: int


# ---- market data -----------------------------------------------------------


class QuoteIn(Base):
    """A quote injected by hand, for demos and tests.

    bid_size and ask_size are expressed in standard lots, matching the engine event
    contract. Live provider sizes are converted from underlying units at the feed
    boundary before entering the engine.
    """

    symbol: str
    bid: Annotated[str, _DECIMAL]
    ask: Annotated[str, _DECIMAL]
    bid_size: Annotated[str, _DECIMAL] = "100"
    ask_size: Annotated[str, _DECIMAL] = "100"

    @field_validator("ask")
    @classmethod
    def _ordered(cls, value: str) -> str:
        if not Price.parse(value).is_positive:
            raise ValueError("ask must be positive")
        return value


class DepthLevelOut(Base):
    """One aggregated price level of the internal book."""

    price: Annotated[str, _DECIMAL]
    quantity: Annotated[str, _DECIMAL]
    orders: int
    """How many orders rest here. A count, never the identities -- depth is public at
    every venue, but whose order is at a price is not."""


class BookOut(Base):
    """What the market for one instrument looks like from inside the engine.

    Both liquidity sources in one response, deliberately kept apart rather than merged
    into one ladder. ``bids``/``asks`` are *other users' resting orders*, which can be
    traded with immediately and at their price. ``quote`` is the outside market, which
    fills working orders on its own schedule and charges slippage. Merging them would
    hide which of the two a fill came from, and that is the distinction the whole of
    Phase 7 is about.
    """

    symbol: str
    bids: list[DepthLevelOut]
    asks: list[DepthLevelOut]

    quote_bid: Annotated[str, _DECIMAL] | None = None
    quote_ask: Annotated[str, _DECIMAL] | None = None
    quote_bid_size: Annotated[str, _DECIMAL] | None = None
    quote_ask_size: Annotated[str, _DECIMAL] | None = None
    quote_ts_ns: int | None = None

    last_trade: Annotated[str, _DECIMAL] | None = None
    """The most recent print, including crosses between this system's own users."""

    reference: Annotated[str, _DECIMAL] | None = None
    """Execution reference: quote mid, else last print. Used for order collars."""

    index_price: Annotated[str, _DECIMAL] | None = None
    index_ts_ns: int | None = None
    mark_price: Annotated[str, _DECIMAL] | None = None
    mark_ts_ns: int | None = None
    mark_index_price: Annotated[str, _DECIMAL] | None = None
    mark_premium_bps: int | None = None


# ---- options ---------------------------------------------------------------


class OptionQuoteOut(Base):
    """One contract, priced.

    Note which fields are strings and which are numbers, because the split is not
    cosmetic. ``theoretical_price``, ``strike`` and ``intrinsic`` are **money** and cross
    as exact decimal strings like every other cash figure in this API. The Greeks are
    **not** money -- they are dimensionless sensitivities derived from a volatility that
    is itself an estimate -- so sending them as JSON numbers loses nothing and pretending
    they were exact decimals would be a lie about their precision.
    """

    symbol: str
    underlying: str
    expiry: str
    strike: Annotated[str, _DECIMAL]
    right: Literal["CALL", "PUT"]
    style: Literal["AMERICAN", "EUROPEAN"]
    multiplier: int

    theoretical_price: Annotated[str, _DECIMAL]
    intrinsic: Annotated[str, _DECIMAL]

    delta: float
    gamma: float
    vega: float
    """Per one percentage point of volatility, as quoted."""

    theta: float
    """Per calendar day, as quoted."""

    rho: float
    early_exercise_premium: float
    """How much the American right is worth. Zero under Black-Scholes, and zero for a
    call on non-dividend-paying stock even on the lattice."""

    days_to_expiry: int


class OptionChainOut(Base):
    underlying: str
    spot: Annotated[str, _DECIMAL]
    volatility: float
    rate: float
    model: Literal["black-scholes", "binomial"]
    caveat: str
    """Carried in-band so a value cannot be lifted out of this API without it."""

    contracts: list[OptionQuoteOut]


class ImpliedVolatilityIn(Base):
    symbol: str
    """OCC option symbol, e.g. ``AAPL231215C00150000``."""

    market_price: Annotated[str, _DECIMAL]
    spot: Annotated[str, _DECIMAL] | None = None
    """Defaults to the last quote the engine saw."""

    rate: float = 0.0


class ImpliedVolatilityOut(Base):
    symbol: str
    spot: Annotated[str, _DECIMAL]
    market_price: Annotated[str, _DECIMAL]
    implied_volatility: float
    iterations: int
    used_bisection: bool
    """True when Newton was abandoned mid-solve. Not an error -- a diagnostic that the
    answer came from a region where vega is too small for Newton to be trusted."""

    converged: bool


# ---- risk and performance --------------------------------------------------


class AccountRiskOut(Base):
    """Margin health and the three flavours of buying power."""

    account_id: str
    mode: str
    state: str
    equity: str
    maintenance_requirement: str
    excess: str
    deficiency: str
    margin_ratio_bps: int | None
    cash_buying_power: str
    pending_margin: str
    pending_cash: str
    overnight_buying_power: str
    day_trade_buying_power: str
    day_trades_used: int
    regime: str
    stale_marks: bool
    """True when a position was valued at cost because no quote was available."""


class MetricsOut(Base):
    """Performance statistics. Ratios are numbers; money stays a string.

    ``periods`` and ``is_significant`` are returned so a caller can refuse to display a
    Sharpe computed from five observations, which would look authoritative and mean
    nothing.
    """

    account_id: str
    periods: int
    is_significant: bool
    total_return: float
    annualized_return: float
    volatility: float
    sharpe: float
    sortino: float
    calmar: float
    max_drawdown: float
    max_drawdown_amount: str
    win_rate: float
    best_period: float
    worst_period: float
    starting_equity: str
    ending_equity: str


class LeaderboardEntryOut(Base):
    """One row of the ranking.

    Other accounts appear under a stable pseudonym rather than an id. A leaderboard is
    inherently cross-tenant -- that is what it is for -- but there is no reason it should
    also be an account enumerator.
    """

    rank: int
    display_name: str
    is_you: bool
    equity: str
    total_return: float
    sharpe: float
    max_drawdown: float
    periods: int

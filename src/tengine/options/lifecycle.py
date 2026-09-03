"""Expiry, exercise, and assignment.

The insight this module is built on: **a settlement is a fill.** Exercising a call
genuinely buys 100 shares at the strike and genuinely destroys the option, and those are
two ordinary position changes. So settlement emits ``OrderFilled`` events and the Phase 2
bookkeeper posts them with no idea they came from an expiry rather than a trade.

That is not a shortcut, it is the test of whether the earlier design was right. Nothing
in ``ledger/``, ``portfolio/`` or ``risk/`` changes for options. If settlement had needed
its own posting rules, it would have meant the fill path was modelling *orders* when it
should have been modelling *value moving*.

The four shapes
---------------
Writing a position of ``N`` contracts, ``M`` the multiplier, ``K`` the strike:

============================  ======================  ===========================
Case                          Option leg              Underlying leg
============================  ======================  ===========================
Expires worthless             close at **0**          --
Cash settled, in the money    close at **intrinsic**  --
Physical **call** exercised   close at **0**          buy ``N*M`` shares at ``K``
Physical **put** exercised    close at **0**          sell ``N*M`` shares at ``K``
============================  ======================  ===========================

A short is the mirror of each: the option leg closes in the opposite direction, and a
short call *delivers* stock where a long call receives it.

Closing at zero is what makes this work. A long releases its whole basis against no
proceeds and realises the premium as a loss; a short releases its liability and keeps
the premium as a gain. Cash settlement needs no special path at all -- closing the
position at intrinsic value *is* paying out the intrinsic value.

Why assignment is the interesting half
---------------------------------------
Short a 120 call with the stock at 170, the option leg books a small gain (the premium
is kept) and the stock leg sells 100 shares at 120. If the calls were covered, that
closes the stock at 120 and the trade is over. If they were **naked**, the account is
now short 100 shares struck at 120 against a market at 170 -- an immediate \\$5,000 hole
that only becomes *realised* when the shares are bought back at 170, at \\$50 a share.

Both outcomes fall straight out of ``apply_fill`` from the same leg, because whether a
sale closes a long or opens a short is exactly the question that function already
answers. That is the deliberate edge case from the spec, and the reason it exercises the
ledger, positions, and risk at once.

Determinism
-----------
Assignment is random in reality: the OCC allocates to clearing members by lot. Random
here would break replay, so the selection is seeded **from the event stream** -- the
expiry timestamp and the contract symbol -- which is arbitrary with respect to the
accounts but identical on every replay of the same journal.

Every identifier is likewise derived, never generated. Re-running a settlement produces
byte-identical fill ids, so the bookkeeper's idempotency check absorbs it and no
position can be closed twice.
"""

from __future__ import annotations

import random
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from enum import Enum
from typing import Final

from tengine.core.events import (
    AccountId,
    Event,
    FillId,
    OptionSettled,
    OrderFilled,
    OrderId,
    SettlementAction,
    Side,
)
from tengine.core.fixed import Money, Price, Quantity, Rounding
from tengine.options.contracts import OptionContract, OptionRight, SettlementStyle
from tengine.portfolio.positions import Position

__all__ = [
    "AUTO_EXERCISE_THRESHOLD",
    "AssignmentMethod",
    "ExpirationExposure",
    "Settlement",
    "assess_expiration_risk",
    "select_for_assignment",
    "settle_all",
    "settle_position",
    "settlement_action",
]

_ESTIMATE: Final = Rounding.HALF_EVEN
"""Projections round to nearest. Only fills round against the trader."""

AUTO_EXERCISE_THRESHOLD: Final[Price] = Price.parse("0.01")
"""Exercise by exception: the OCC auto-exercises anything a cent or more in the money.

A real threshold rather than "any intrinsic value at all", because an option one
nanodollar in the money is not worth the paperwork -- and because a system that
exercises on a rounding artefact will do so on a stale quote too.
"""

_NO_MONEY: Final = Money(0)
_NO_QUANTITY: Final = Quantity(0)


class AssignmentMethod(Enum):
    """How a clearing member allocates the assignments it receives."""

    RANDOM = "RANDOM"
    """What the OCC does, and what most brokers do downstream. Seeded, so replayable."""

    FIFO = "FIFO"
    """Oldest short position first. Some brokers use this; it is also easier to explain
    to a customer who asks why they were picked."""


@dataclass(frozen=True, slots=True)
class Settlement:
    """One account's settlement of one contract, as events ready to journal."""

    contract: OptionContract
    account_id: AccountId
    action: SettlementAction
    contracts: Quantity
    """Unsigned count settled."""

    was_short: bool
    spot: Price
    events: tuple[Event, ...]
    """The ``OptionSettled`` record followed by the fills that carry the money.

    In this order deliberately: a reader of the journal meets the explanation before the
    consequences.
    """

    @property
    def fills(self) -> tuple[OrderFilled, ...]:
        return tuple(event for event in self.events if isinstance(event, OrderFilled))


def settlement_action(
    contract: OptionContract,
    *,
    spot: Price,
    contracts: Quantity,
    is_short: bool,
    exercise_fee: Money = _NO_MONEY,
    threshold: Price = AUTO_EXERCISE_THRESHOLD,
) -> SettlementAction:
    """Decide what happens to a position at expiry.

    The economics are the *holder's*, even when we are short. A short position is
    assigned precisely when some holder finds exercise worthwhile, so the same test
    decides both -- and it is deliberately not the short's own fee that enters it,
    because being assigned is not a choice and no fee of ours would prevent it.
    """
    intrinsic_per_share = contract.intrinsic_price(spot)
    if intrinsic_per_share < threshold:
        return SettlementAction.EXPIRED_WORTHLESS

    # In the money, but perhaps not by enough to pay for exercising.
    if contract.intrinsic_value(spot, contracts) <= exercise_fee:
        return SettlementAction.EXPIRED_WORTHLESS

    return SettlementAction.ASSIGNED if is_short else SettlementAction.EXERCISED


def settle_position(
    contract: OptionContract,
    position: Position,
    *,
    spot: Price,
    ts_ns: int,
    contracts: Quantity | None = None,
    action: SettlementAction | None = None,
    fee: Money = _NO_MONEY,
) -> Settlement | None:
    """Settle a position, returning the events that do it.

    ``None`` when there is nothing to settle -- a flat position. ``contracts`` settles a
    partial amount, which is what early assignment does when a clearing member is
    allocated fewer contracts than an account is short. ``action`` overrides the
    decision, which is how early exercise is expressed: it is a choice, not a
    consequence of the expiry test.
    """
    if position.is_flat:
        return None

    held = abs(position.quantity)
    settling = held if contracts is None else contracts
    if not settling.is_positive:
        return None
    if settling > held:
        raise ValueError(
            f"cannot settle {settling} contracts of {contract.occ_symbol}: "
            f"{position.account_id} holds {held}"
        )

    is_short = position.is_short
    decided = action or settlement_action(
        contract, spot=spot, contracts=settling, is_short=is_short, exercise_fee=fee
    )

    order_id = OrderId(
        f"settle-{decided.value.lower()}-{contract.occ_symbol}-{position.account_id}-{ts_ns}"
    )
    option_fill_id = FillId(f"{order_id}-opt")

    # Closing the option: sell what we are long, buy back what we are short.
    closing_side = Side.SELL if not is_short else Side.BUY

    cash_settled = contract.settlement is SettlementStyle.CASH
    exercising = decided is not SettlementAction.EXPIRED_WORTHLESS

    # The one line that makes cash settlement free: paying out intrinsic value *is*
    # closing the position at intrinsic value.
    option_price = contract.intrinsic_price(spot) if (exercising and cash_settled) else Price.zero()

    events: list[Event] = []
    fills: list[OrderFilled] = [
        OrderFilled(
            ts_ns=ts_ns,
            account_id=position.account_id,
            order_id=order_id,
            fill_id=option_fill_id,
            instrument_id=contract.instrument_id,
            side=closing_side,
            price=option_price,
            quantity=settling,
            fees=fee,
            leaves_quantity=_NO_QUANTITY,
        )
    ]

    underlying_fill_id: FillId | None = None
    if exercising and not cash_settled:
        underlying_fill_id = FillId(f"{order_id}-und")
        fills.append(
            _underlying_leg(
                contract,
                position.account_id,
                order_id,
                underlying_fill_id,
                settling,
                is_short=is_short,
                ts_ns=ts_ns,
            )
        )

    events.append(
        OptionSettled(
            ts_ns=ts_ns,
            account_id=position.account_id,
            instrument_id=contract.instrument_id,
            underlying_id=contract.underlying,
            action=decided,
            contracts=settling,
            was_short=is_short,
            strike=contract.strike,
            spot=spot,
            intrinsic=contract.intrinsic_value(spot, settling),
            option_fill_id=option_fill_id,
            underlying_fill_id=underlying_fill_id,
        )
    )
    events.extend(fills)

    return Settlement(
        contract=contract,
        account_id=position.account_id,
        action=decided,
        contracts=settling,
        was_short=is_short,
        spot=spot,
        events=tuple(events),
    )


def _underlying_leg(
    contract: OptionContract,
    account_id: AccountId,
    order_id: OrderId,
    fill_id: FillId,
    contracts: Quantity,
    *,
    is_short: bool,
    ts_ns: int,
) -> OrderFilled:
    """The stock that changes hands, always struck at the strike.

    A long call buys and a long put sells; being short reverses both, because the short
    side of a contract is obliged to take whichever end the holder does not.

    The price is the **strike**, never the market -- that is the entire point of an
    option, and it is where the loss on an assigned short call comes from. The market
    price never appears in this fill; it shows up later as the mark that makes the
    resulting stock position obviously underwater.
    """
    long_side = Side.BUY if contract.right is OptionRight.CALL else Side.SELL
    side = long_side if not is_short else (Side.SELL if long_side is Side.BUY else Side.BUY)

    return OrderFilled(
        ts_ns=ts_ns,
        account_id=account_id,
        order_id=order_id,
        fill_id=fill_id,
        instrument_id=contract.underlying,
        side=side,
        price=contract.strike,
        quantity=contracts.times_int(contract.multiplier),
        fees=_NO_MONEY,
        leaves_quantity=_NO_QUANTITY,
    )


# --------------------------------------------------------------------------------------
# Assignment selection
# --------------------------------------------------------------------------------------


def select_for_assignment(
    shorts: Sequence[tuple[AccountId, Quantity]],
    contracts: Quantity,
    *,
    method: AssignmentMethod = AssignmentMethod.RANDOM,
    seed: str = "",
) -> dict[AccountId, Quantity]:
    """Allocate ``contracts`` of assignment across the accounts that are short.

    ``shorts`` is ``(account, contracts short)`` in the order they opened, which is what
    FIFO consumes. Random selection is by *contract*, not by account -- an account short
    fifty is fifty times likelier to be picked than one short a single contract, which
    is the property that makes the allocation fair and that picking an account uniformly
    would get wrong.

    The seed must come from the event stream. Seeding from system entropy would make a
    journal replay diverge from the run that produced it, which is a far worse bug than
    an unrealistically predictable assignment.
    """
    demand = contracts
    if not demand.is_positive:
        return {}

    available = sum((short for _, short in shorts), _NO_QUANTITY)
    if demand > available:
        raise ValueError(
            f"cannot assign {demand} contracts: only {available} are short across "
            f"{len(shorts)} account(s)"
        )

    if method is AssignmentMethod.FIFO:
        return _allocate_in_order(shorts, demand)

    # One entry per contract, so the draw is uniform over contracts rather than accounts.
    lots: list[AccountId] = []
    for account_id, short in shorts:
        lots.extend([account_id] * _whole_contracts(short))

    rng = random.Random(seed)
    rng.shuffle(lots)

    allocated: dict[AccountId, Quantity] = {}
    for account_id in lots[: _whole_contracts(demand)]:
        allocated[account_id] = allocated.get(account_id, _NO_QUANTITY) + Quantity.from_int(1)
    return allocated


def _allocate_in_order(
    shorts: Sequence[tuple[AccountId, Quantity]], demand: Quantity
) -> dict[AccountId, Quantity]:
    allocated: dict[AccountId, Quantity] = {}
    remaining = demand
    for account_id, short in shorts:
        if not remaining.is_positive:
            break
        taken = min(short, remaining)
        if taken.is_positive:
            allocated[account_id] = allocated.get(account_id, _NO_QUANTITY) + taken
            remaining = remaining - taken
    return allocated


def _whole_contracts(quantity: Quantity) -> int:
    """Contracts are integral: half an option does not exist."""
    return int(quantity.to_decimal())


# --------------------------------------------------------------------------------------
# The pre-expiration risk check
# --------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ExpirationExposure:
    """What an account will owe when a contract settles, and whether it can pay.

    Brokers run this on expiration day -- around 1:00 PM ET, before the close -- because
    an account that cannot fund an exercise is a problem the broker inherits at 4:00 PM
    unless it acts first. Producing the number *before* settlement is the whole value:
    afterwards it is a margin call rather than a warning.
    """

    account_id: AccountId
    contract: OptionContract
    contracts: Quantity
    was_short: bool
    projected: SettlementAction
    cash_required: Money
    """Cash needed to settle. Negative when settlement *pays* the account."""

    cash_available: Money

    @property
    def is_covered(self) -> bool:
        return self.cash_required <= self.cash_available

    @property
    def shortfall(self) -> Money:
        gap = self.cash_required - self.cash_available
        return gap if gap.is_positive else _NO_MONEY


def assess_expiration_risk(
    contract: OptionContract,
    positions: Mapping[AccountId, Position],
    *,
    spot: Price,
    cash: Mapping[AccountId, Money],
    stock: Mapping[AccountId, Quantity] | None = None,
) -> tuple[ExpirationExposure, ...]:
    """Project every account's settlement obligation for one contract.

    Only the *cash* leg is assessed. Shares already held offset a short call's delivery,
    which is why ``stock`` is consulted: a covered call owes nothing, while the same
    position naked turns into a short stock position and a margin problem. Ordered by
    account so the result is stable to compare and to render.
    """
    held_stock = stock or {}
    exposures: list[ExpirationExposure] = []

    for account_id in sorted(positions):
        position = positions[account_id]
        if position.is_flat:
            continue

        contracts = abs(position.quantity)
        is_short = position.is_short
        projected = settlement_action(contract, spot=spot, contracts=contracts, is_short=is_short)

        exposures.append(
            ExpirationExposure(
                account_id=account_id,
                contract=contract,
                contracts=contracts,
                was_short=is_short,
                projected=projected,
                cash_required=_cash_required(
                    contract,
                    contracts,
                    spot=spot,
                    is_short=is_short,
                    projected=projected,
                    stock_held=held_stock.get(account_id, _NO_QUANTITY),
                ),
                cash_available=cash.get(account_id, _NO_MONEY),
            )
        )

    return tuple(exposures)


def _cash_required(
    contract: OptionContract,
    contracts: Quantity,
    *,
    spot: Price,
    is_short: bool,
    projected: SettlementAction,
    stock_held: Quantity,
) -> Money:
    """Cash the account must find to settle. Negative means it receives cash."""
    if projected is SettlementAction.EXPIRED_WORTHLESS:
        return _NO_MONEY

    intrinsic = contract.intrinsic_value(spot, contracts)
    if contract.settlement is SettlementStyle.CASH:
        # Cash settlement pays the holder and charges the writer, and nothing else moves.
        return intrinsic if is_short else -intrinsic

    # An estimate feeding a warning, not a posting, so it rounds to nearest rather than
    # against the trader -- biasing a projection would cry wolf.
    strike_notional = contract.strike.notional(contracts, _ESTIMATE, contract.multiplier)
    shares = contracts.times_int(contract.multiplier)

    if contract.right is OptionRight.CALL:
        if not is_short:
            return strike_notional  # exercising: pay the strike, receive the shares
        # Assigned on a call: deliver shares and receive the strike. Covered, that is
        # pure income. Naked, the shares must be bought at the market first -- and the
        # difference between that and the strike is the loss the spec asks for.
        if stock_held >= shares:
            return -strike_notional
        naked = shares - stock_held
        return spot.notional(naked, _ESTIMATE) - strike_notional

    if not is_short:
        # Exercising a put: deliver shares, receive the strike. Short stock if we hold
        # none, which costs the market price to acquire.
        if stock_held >= shares:
            return -strike_notional
        naked = shares - stock_held
        return spot.notional(naked, _ESTIMATE) - strike_notional

    # Assigned on a put: the shares arrive and the strike must be paid, in full.
    return strike_notional


def settle_all(
    contract: OptionContract,
    positions: Iterable[Position],
    *,
    spot: Price,
    ts_ns: int,
    fee: Money = _NO_MONEY,
) -> tuple[Settlement, ...]:
    """Settle every account holding one contract, in account order for determinism."""
    settlements = [
        settled
        for position in sorted(positions, key=lambda p: p.account_id)
        if (settled := settle_position(contract, position, spot=spot, ts_ns=ts_ns, fee=fee))
    ]
    return tuple(settlements)

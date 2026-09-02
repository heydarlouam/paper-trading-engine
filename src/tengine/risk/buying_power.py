"""How much an account can actually buy.

Three answers to what sounds like one question, because brokers really do compute three
different numbers and quote whichever the situation calls for:

* **Cash** -- settled cash, no leverage. What a cash account has.
* **Overnight (Reg-T)** -- twice the equity not already committed to margin on existing
  positions. The 2x falls out of the 50% initial requirement: put up half, borrow half.
* **Day trade** -- four times the maintenance excess, available only intraday and only
  to a margin account that qualifies. The 4x exists because a position closed the same
  day never has to be financed overnight.

Each is a pure function of a snapshot and a policy. That is worth insisting on: buying
power is the single most consequential number in a trading account, it has to be right
in a dozen edge cases nobody hits in normal use, and a pure function is the only kind
that can be exhaustively tested without constructing an account first.

Every result is floored at zero. A negative buying power is not a number anyone can use,
and reporting one would make the comparison at every call site subtly wrong.
"""

from __future__ import annotations

from enum import Enum

from tengine.core.fixed import Money, Rounding, div_round
from tengine.risk.margin import maintenance_excess
from tengine.risk.policy import DayTradingRegime, RiskPolicy
from tengine.risk.snapshot import AccountSnapshot

__all__ = ["BuyingPowerKind", "buying_power", "day_trade_buying_power", "overnight_buying_power"]

_BPS = 10_000


class BuyingPowerKind(Enum):
    CASH = "CASH"
    OVERNIGHT = "OVERNIGHT"
    DAY_TRADE = "DAY_TRADE"


def _floor_at_zero(amount: Money) -> Money:
    return amount if amount.is_positive else Money.zero()


def cash_buying_power(snapshot: AccountSnapshot) -> Money:
    """Settled cash. A cash account cannot spend what it has not got.

    Settlement timing (T+1) is deliberately not modelled: it would mean tracking the
    age of every credit, and the effect on a paper account is a delay rather than a
    different answer. Noted rather than silently omitted.
    """
    return _floor_at_zero(snapshot.cash)


def overnight_buying_power(snapshot: AccountSnapshot, policy: RiskPolicy) -> Money:
    """Reg-T buying power: equity beyond what current positions already require.

    Worked through: $10,000 cash and no positions gives $20,000 of buying power -- put
    up half, borrow half. Spend it all on stock and equity is still $10,000, but the
    $20,000 position now requires $10,000 of initial margin, so the excess is zero and
    there is nothing left to buy with. That is the correct and slightly surprising
    result: leverage is consumed by holding, not by spending.
    """
    if not snapshot.is_margin_account:
        return cash_buying_power(snapshot)

    committed = snapshot.gross_exposure.scale_bps(policy.initial_margin_bps, Rounding.UP)
    excess = snapshot.equity - committed
    if not excess.is_positive:
        return Money.zero()

    # excess / initial_margin_rate. At 50% that is 2x, but writing the division out
    # keeps the relationship visible if the rate ever changes.
    return Money(div_round(excess.raw * _BPS, policy.initial_margin_bps, Rounding.DOWN))


def day_trade_buying_power(snapshot: AccountSnapshot, policy: RiskPolicy) -> Money:
    """Intraday leverage, available only to an account that qualifies for it.

    Under ``LEGACY_PDT`` an account flagged as a pattern day trader needs $25,000 of
    equity; below that it gets no day-trade leverage at all, which is the restriction
    the rule exists to impose. Under ``INTRADAY_MARGIN`` there is no flat minimum and
    the multiple applies to any margin account.
    """
    if not snapshot.is_margin_account:
        return cash_buying_power(snapshot)

    if not _qualifies_for_day_trading(snapshot, policy):
        return overnight_buying_power(snapshot, policy)

    excess = maintenance_excess(snapshot, policy)
    if not excess.is_positive:
        return Money.zero()
    return excess.times_int(policy.day_trade_multiplier)


def _qualifies_for_day_trading(snapshot: AccountSnapshot, policy: RiskPolicy) -> bool:
    if policy.regime is DayTradingRegime.UNRESTRICTED:
        return True
    if policy.regime is DayTradingRegime.INTRADAY_MARGIN:
        return True
    # LEGACY_PDT: the flat minimum applies once the account is a pattern day trader.
    if snapshot.day_trades_used <= policy.pdt_day_trade_limit:
        return True
    return snapshot.equity >= policy.pdt_minimum_equity


def buying_power(
    snapshot: AccountSnapshot,
    policy: RiskPolicy,
    kind: BuyingPowerKind = BuyingPowerKind.OVERNIGHT,
) -> Money:
    """Dispatch to the requested flavour."""
    if kind is BuyingPowerKind.CASH:
        return cash_buying_power(snapshot)
    if kind is BuyingPowerKind.DAY_TRADE:
        return day_trade_buying_power(snapshot, policy)
    return overnight_buying_power(snapshot, policy)

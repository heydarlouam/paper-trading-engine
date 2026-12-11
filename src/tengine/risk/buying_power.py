"""How much an account can actually buy.

The engine exposes three distinct buying-power figures:

* **Cash** -- settled cash less the full notional reserved by working orders.
* **Overnight** -- remaining equity after reserving initial margin for current gross
  exposure and all working orders, multiplied by the account's configured leverage.
  At the default 1:300 policy, each dollar of uncommitted equity supports up to 300
  dollars of additional notional exposure. Existing exposure and pending orders consume
  margin at exact notional / leverage.
* **Day trade** -- a configurable multiple of maintenance excess for an account that
  qualifies under the selected day-trading regime. The default multiplier is 4x;
  accounts that do not qualify fall back to overnight buying power.

These are pure functions of an account snapshot and a risk policy. Keeping the
calculations pure makes edge cases deterministic and testable without constructing
an account or invoking the runtime.

Every result is floored at zero. Negative buying power cannot be used to open a
position and would make comparisons at call sites ambiguous.
"""

from __future__ import annotations

from enum import Enum

from tengine.core.fixed import Money
from tengine.risk.margin import initial_requirement, maintenance_excess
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
    """Settled cash less notional already committed to working orders.

    A cash account cannot spend what it has not got. Settlement timing (T+1) is deliberately not modelled: it would mean tracking the
    age of every credit, and the effect on a paper account is a delay rather than a
    different answer. Noted rather than silently omitted.
    """
    return _floor_at_zero(snapshot.cash - snapshot.pending_cash)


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

    committed = initial_requirement(snapshot.gross_exposure, policy) + snapshot.pending_margin
    excess = snapshot.equity - committed
    if not excess.is_positive:
        return Money.zero()

    # Exact inverse of the initial-margin divisor: each USD of uncommitted
    # equity supports USD 300 of additional notional at 1:300 leverage.
    return excess.times_int(policy.leverage)


def day_trade_buying_power(snapshot: AccountSnapshot, policy: RiskPolicy) -> Money:
    """Intraday leverage, available only to an account that qualifies for it.

    Under ``LEGACY_PDT`` an account flagged as a pattern day trader needs $25,000 of
    equity; below that it gets no day-trade leverage at all, which is the restriction
    the rule exists to impose. Under ``INTRADAY_MARGIN`` there is no flat minimum and
    the multiple applies to any margin account.

    This figure is **display only**. Order acceptance uses ``OVERNIGHT`` buying power
    (see ``risk.pretrade``), so the regime never changes whether an order is accepted.
    The 4x multiple is a simulator approximation: FINRA's intraday-margin test (an
    intraday deficit after an IML-reducing transaction) is not modelled.
    """
    if not snapshot.is_margin_account:
        return cash_buying_power(snapshot)

    if not _qualifies_for_day_trading(snapshot, policy):
        return overnight_buying_power(snapshot, policy)

    excess = maintenance_excess(snapshot, policy) - snapshot.pending_margin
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

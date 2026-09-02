"""Counting day trades, for the pattern-day-trader rule.

A day trade is opening and closing the same position within one session. The count that
matters is the rolling five-business-day total, because that is the window FINRA 4210
uses to decide whether an account is a *pattern* day trader.

What this counts, and what it does not
--------------------------------------
A day trade is recorded when an instrument is both bought and sold on the same UTC day;
the count for that instrument-day is the smaller of the two sides. That approximates the
real rule closely enough to demonstrate it, and it is deliberately not exact:

* **UTC days, not exchange sessions.** A real session runs 09:30--16:00 New York, so a
  trade at 21:00 UTC on Monday and one at 02:00 UTC on Tuesday are the same session but
  different UTC days here. Session calendars arrive with the market-data work in Phase 5.
* **Business days are not modelled**, so the window is five calendar days.

Both are stated rather than hidden because the whole feature is a demonstration of how
the rule works, and a demonstration that quietly gets the window wrong teaches the wrong
thing. See ``docs/data-caveats.md``.
"""

from __future__ import annotations

from collections import defaultdict
from typing import Final

from tengine.core.events import AccountId, InstrumentId, OrderFilled, Side

__all__ = ["DayTradeCounter"]

_NANOS_PER_DAY: Final = 86_400 * 1_000_000_000
_WINDOW_DAYS: Final = 5

type _Key = tuple[AccountId, int, InstrumentId]


class DayTradeCounter:
    """Rolling count of same-day round trips, per account.

    A projection over fills like everything else here, so it rebuilds by replay and
    needs no storage of its own.
    """

    __slots__ = ("_buys", "_sells")

    def __init__(self) -> None:
        self._buys: dict[_Key, int] = defaultdict(int)
        self._sells: dict[_Key, int] = defaultdict(int)

    def apply(self, fill: OrderFilled) -> None:
        key = (fill.account_id, fill.ts_ns // _NANOS_PER_DAY, fill.instrument_id)
        if fill.side is Side.BUY:
            self._buys[key] += 1
        else:
            self._sells[key] += 1

    def count(self, account_id: AccountId, now_ns: int) -> int:
        """Day trades in the five days ending now.

        Counting ``min(buys, sells)`` per instrument-day is the standard approximation:
        three buys and one sell is one round trip, not three.
        """
        today = now_ns // _NANOS_PER_DAY
        earliest = today - (_WINDOW_DAYS - 1)

        total = 0
        for key, buys in self._buys.items():
            owner, day, _ = key
            if owner != account_id or not earliest <= day <= today:
                continue
            total += min(buys, self._sells.get(key, 0))
        return total

    def is_pattern_day_trader(self, account_id: AccountId, now_ns: int, limit: int) -> bool:
        return self.count(account_id, now_ns) > limit

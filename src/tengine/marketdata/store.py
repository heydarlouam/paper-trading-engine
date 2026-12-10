"""Columnar storage for market data.

Two stores, doing genuinely different jobs, which is the whole reason there are two:

* **SQLite** (``persistence/``) holds transactional state -- orders, fills, the ledger.
  Row-oriented, ACID, one row at a time.
* **DuckDB** (here) holds market history. Scanning six months of minute bars to draw a
  chart or warm up a backtest is a columnar workload, and doing it row by row in SQLite
  is the kind of thing that works fine in development and falls over on real data.

Neither is a server. Both are a file, which is what makes the whole deployment two files
on a volume (ADR-0001).

Volume units
------------
Quote bid/ask sizes and trade sizes are stored in standard lots. The runtime feed
normalizes provider underlying-unit sizes before the pump records them, so a market
history read is already in the same unit as orders, fills, and replay.

Money stays exact here too
--------------------------
Prices are stored as ``BIGINT`` -- the scale-9 raw integer -- not as ``DOUBLE``. DuckDB
has a perfectly good ``DECIMAL``, but using the same representation as everywhere else
means the value that comes back is bit-identical to the one that went in, with no
conversion to get subtly wrong. A ``DOUBLE`` column would be the single easiest place to
undo the entire fixed-point design, because charting code would never notice.

Deduplication
-------------
Backfill is the scarce resource on every free tier: rate limits apply to REST, not
WebSockets, so re-fetching history is what actually costs. Writes are therefore
idempotent on ``(instrument_id, ts_ns)`` -- fetching the same window twice is free and
harmless, which means a caller never has to track what it already has.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from pathlib import Path
from types import TracebackType
from typing import TYPE_CHECKING, Final, Self

from tengine.core.events import InstrumentId, MarketQuote, MarketTrade
from tengine.core.fixed import Price, Quantity
from tengine.marketdata.canonical import Bar, MarketEvent

if TYPE_CHECKING:
    import duckdb

__all__ = ["MarketDataStore"]

_SCHEMA: Final = """
CREATE TABLE IF NOT EXISTS quotes (
    instrument_id VARCHAR NOT NULL,
    ts_ns         BIGINT  NOT NULL,
    bid           BIGINT  NOT NULL,
    ask           BIGINT  NOT NULL,
    bid_size      BIGINT  NOT NULL,
    ask_size      BIGINT  NOT NULL,
    PRIMARY KEY (instrument_id, ts_ns)
);

CREATE TABLE IF NOT EXISTS trades (
    instrument_id VARCHAR NOT NULL,
    ts_ns         BIGINT  NOT NULL,
    price         BIGINT  NOT NULL,
    size          BIGINT  NOT NULL,
    PRIMARY KEY (instrument_id, ts_ns)
);

CREATE TABLE IF NOT EXISTS bars (
    instrument_id VARCHAR NOT NULL,
    start_ns      BIGINT  NOT NULL,
    end_ns        BIGINT  NOT NULL,
    open          BIGINT  NOT NULL,
    high          BIGINT  NOT NULL,
    low           BIGINT  NOT NULL,
    close         BIGINT  NOT NULL,
    volume        BIGINT  NOT NULL,
    PRIMARY KEY (instrument_id, start_ns)
);
"""


class MarketDataStore:
    """A DuckDB file holding quotes, trades, and bars."""

    __slots__ = ("_connection", "path")

    def __init__(self, path: Path | str = ":memory:") -> None:
        import duckdb

        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._connection: duckdb.DuckDBPyConnection = duckdb.connect(self.path)
        self._connection.execute(_SCHEMA)

    # ---- lifecycle ----------------------------------------------------------

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    def close(self) -> None:
        self._connection.close()

    # ---- writing ------------------------------------------------------------

    def record(self, events: Iterable[MarketEvent]) -> int:
        """Store market events. Returns how many rows were written.

        ``INSERT OR IGNORE`` on the primary key: re-recording a window already stored is
        a no-op rather than an error, so a caller never has to know what it already has.
        """
        quotes: list[tuple[str, int, int, int, int, int]] = []
        trades: list[tuple[str, int, int, int]] = []

        for event in events:
            if isinstance(event, MarketQuote):
                quotes.append(
                    (
                        str(event.instrument_id),
                        event.ts_ns,
                        event.bid.raw,
                        event.ask.raw,
                        event.bid_size.raw,
                        event.ask_size.raw,
                    )
                )
            else:
                trades.append(
                    (
                        str(event.instrument_id),
                        event.ts_ns,
                        event.price.raw,
                        event.size.raw,
                    )
                )

        if quotes:
            self._connection.executemany(
                "INSERT OR IGNORE INTO quotes VALUES (?, ?, ?, ?, ?, ?)", quotes
            )
        if trades:
            self._connection.executemany("INSERT OR IGNORE INTO trades VALUES (?, ?, ?, ?)", trades)
        return len(quotes) + len(trades)

    def record_bars(self, bars: Iterable[Bar]) -> int:
        rows = [
            (
                str(bar.instrument_id),
                bar.start_ns,
                bar.end_ns,
                bar.open.raw,
                bar.high.raw,
                bar.low.raw,
                bar.close.raw,
                bar.volume.raw,
            )
            for bar in bars
        ]
        if rows:
            self._connection.executemany(
                "INSERT OR IGNORE INTO bars VALUES (?, ?, ?, ?, ?, ?, ?, ?)", rows
            )
        return len(rows)

    # ---- reading ------------------------------------------------------------

    def quotes(
        self,
        instrument_id: InstrumentId,
        *,
        start_ns: int = 0,
        end_ns: int | None = None,
        limit: int | None = None,
    ) -> list[MarketQuote]:
        """Quotes in ``[start_ns, end_ns)``, oldest first."""
        sql = (
            "SELECT ts_ns, bid, ask, bid_size, ask_size FROM quotes "
            "WHERE instrument_id = ? AND ts_ns >= ?"
        )
        params: list[object] = [str(instrument_id), start_ns]
        if end_ns is not None:
            sql += " AND ts_ns < ?"
            params.append(end_ns)
        sql += " ORDER BY ts_ns"
        if limit is not None:
            sql += f" LIMIT {int(limit)}"

        return [
            MarketQuote(
                ts_ns=row[0],
                instrument_id=instrument_id,
                bid=Price(row[1]),
                ask=Price(row[2]),
                bid_size=Quantity(row[3]),
                ask_size=Quantity(row[4]),
            )
            for row in self._connection.execute(sql, params).fetchall()
        ]

    def trades(
        self,
        instrument_id: InstrumentId,
        *,
        start_ns: int = 0,
        end_ns: int | None = None,
        limit: int | None = None,
    ) -> list[MarketTrade]:
        sql = "SELECT ts_ns, price, size FROM trades WHERE instrument_id = ? AND ts_ns >= ?"
        params: list[object] = [str(instrument_id), start_ns]
        if end_ns is not None:
            sql += " AND ts_ns < ?"
            params.append(end_ns)
        sql += " ORDER BY ts_ns"
        if limit is not None:
            sql += f" LIMIT {int(limit)}"

        return [
            MarketTrade(
                ts_ns=row[0],
                instrument_id=instrument_id,
                price=Price(row[1]),
                size=Quantity(row[2]),
            )
            for row in self._connection.execute(sql, params).fetchall()
        ]

    def bars(self, instrument_id: InstrumentId, *, start_ns: int = 0) -> list[Bar]:
        rows = self._connection.execute(
            "SELECT start_ns, end_ns, open, high, low, close, volume FROM bars "
            "WHERE instrument_id = ? AND start_ns >= ? ORDER BY start_ns",
            [str(instrument_id), start_ns],
        ).fetchall()
        return [
            Bar(
                instrument_id=instrument_id,
                start_ns=row[0],
                end_ns=row[1],
                open=Price(row[2]),
                high=Price(row[3]),
                low=Price(row[4]),
                close=Price(row[5]),
                volume=Quantity(row[6]),
            )
            for row in rows
        ]

    def symbols(self) -> Sequence[InstrumentId]:
        """Every instrument with stored data, from either table."""
        rows = self._connection.execute(
            "SELECT DISTINCT instrument_id FROM ("
            "  SELECT instrument_id FROM quotes"
            "  UNION SELECT instrument_id FROM trades"
            ") ORDER BY instrument_id"
        ).fetchall()
        return [InstrumentId(row[0]) for row in rows]

    def coverage(self, instrument_id: InstrumentId) -> tuple[int, int, int]:
        """``(rows, earliest_ns, latest_ns)`` for quotes. Zeroes when nothing is stored.

        What a caller needs to decide whether a backfill is required, which is the whole
        point of caching history: never fetch a window twice.
        """
        row = self._connection.execute(
            "SELECT COUNT(*), MIN(ts_ns), MAX(ts_ns) FROM quotes WHERE instrument_id = ?",
            [str(instrument_id)],
        ).fetchone()
        if row is None or not row[0]:
            return (0, 0, 0)
        return (int(row[0]), int(row[1]), int(row[2]))

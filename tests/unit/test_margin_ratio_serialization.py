"""``margin_level_bps = null`` survives every serialisation the engine performs.

The WebSocket sends ``encode_event`` output through ``dumps_canonical``, and the journal
uses the same codec. A null that turned into a zero, or was dropped, would be a silent
change of meaning, so both directions are checked.
"""

from __future__ import annotations

import json

from tengine.core.events import (
    AccountId,
    AccountValuationUpdated,
    MarginStatusChanged,
    decode_event,
    dumps_canonical,
    encode_event,
)
from tengine.core.fixed import Money


def valuation(level: int | None, *, stale_marks: bool = False) -> AccountValuationUpdated:
    return AccountValuationUpdated(
        ts_ns=1,
        account_id=AccountId("acct-1"),
        balance=Money.parse("100"),
        equity=Money.parse("100"),
        used_margin=Money.zero() if level is None else Money.parse("1"),
        free_margin=Money.parse("100") if level is None else Money.parse("99"),
        margin_level_bps=level,
        stale_marks=stale_marks,
        unrealized_pnl=Money.zero(),
        realized_pnl=Money.zero(),
        fees=Money.zero(),
    )


def status(ratio: int | None) -> MarginStatusChanged:
    return MarginStatusChanged(
        ts_ns=1,
        account_id=AccountId("acct-1"),
        previous="HEALTHY",
        current="AT_RISK",
        equity=Money.parse("100"),
        requirement=Money.parse("90"),
        ratio_bps=ratio,
    )


class TestNullSurvivesTheWire:
    def test_the_valuation_frame_carries_an_explicit_null(self) -> None:
        frame = json.loads(dumps_canonical(encode_event(valuation(None))))
        assert "margin_level_bps" in frame["payload"]
        assert frame["payload"]["margin_level_bps"] is None

    def test_the_status_frame_carries_an_explicit_null(self) -> None:
        frame = json.loads(dumps_canonical(encode_event(status(None))))
        assert "ratio_bps" in frame["payload"]
        assert frame["payload"]["ratio_bps"] is None

    def test_the_valuation_frame_carries_explicit_stale_mark_status(self) -> None:
        frame = json.loads(dumps_canonical(encode_event(valuation(None, stale_marks=True))))
        assert frame["payload"]["stale_marks"] is True

    def test_a_defined_zero_is_still_a_zero(self) -> None:
        frame = json.loads(dumps_canonical(encode_event(valuation(0))))
        assert frame["payload"]["margin_level_bps"] == 0


class TestNullSurvivesTheJournal:
    def test_a_null_ratio_decodes_back_to_null(self) -> None:
        decoded = decode_event(encode_event(valuation(None)))
        assert isinstance(decoded, AccountValuationUpdated)
        assert decoded.margin_level_bps is None

    def test_a_null_status_ratio_decodes_back_to_null(self) -> None:
        decoded = decode_event(encode_event(status(None)))
        assert isinstance(decoded, MarginStatusChanged)
        assert decoded.ratio_bps is None

    def test_zero_does_not_decode_as_null(self) -> None:
        decoded = decode_event(encode_event(valuation(0)))
        assert isinstance(decoded, AccountValuationUpdated)
        assert decoded.margin_level_bps == 0

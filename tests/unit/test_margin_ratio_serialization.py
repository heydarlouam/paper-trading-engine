"""``margin_ratio_bps = null`` survives every serialisation the engine performs.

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


def valuation(ratio: int | None) -> AccountValuationUpdated:
    return AccountValuationUpdated(
        ts_ns=1,
        account_id=AccountId("acct-1"),
        cash=Money.parse("100"),
        equity=Money.parse("100"),
        unrealized_pnl=Money.zero(),
        realized_pnl=Money.zero(),
        fees=Money.zero(),
        maintenance_requirement=Money.zero(),
        excess=Money.parse("100"),
        deficiency=Money.zero(),
        margin_ratio_bps=ratio,
        stale_marks=False,
        pending_margin=Money.zero(),
        pending_cash=Money.zero(),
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
        assert "margin_ratio_bps" in frame["payload"]
        assert frame["payload"]["margin_ratio_bps"] is None

    def test_the_status_frame_carries_an_explicit_null(self) -> None:
        frame = json.loads(dumps_canonical(encode_event(status(None))))
        assert "ratio_bps" in frame["payload"]
        assert frame["payload"]["ratio_bps"] is None

    def test_a_defined_zero_is_still_a_zero(self) -> None:
        frame = json.loads(dumps_canonical(encode_event(valuation(0))))
        assert frame["payload"]["margin_ratio_bps"] == 0


class TestNullSurvivesTheJournal:
    def test_a_null_ratio_decodes_back_to_null(self) -> None:
        decoded = decode_event(encode_event(valuation(None)))
        assert isinstance(decoded, AccountValuationUpdated)
        assert decoded.margin_ratio_bps is None

    def test_a_null_status_ratio_decodes_back_to_null(self) -> None:
        decoded = decode_event(encode_event(status(None)))
        assert isinstance(decoded, MarginStatusChanged)
        assert decoded.ratio_bps is None

    def test_zero_does_not_decode_as_null(self) -> None:
        decoded = decode_event(encode_event(valuation(0)))
        assert isinstance(decoded, AccountValuationUpdated)
        assert decoded.margin_ratio_bps == 0

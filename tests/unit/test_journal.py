"""Journal durability, replay, and crash recovery.

The Phase 0 acceptance criterion lives here: replay must reproduce state exactly.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tengine.core.events import (
    AccountId,
    Event,
    FillId,
    InstrumentId,
    MarketQuote,
    OrderFilled,
    OrderId,
    OrderSubmitted,
    Side,
    TimeInForce,
    decode_event,
    encode_event,
)
from tengine.core.events import OrderType as OT
from tengine.core.fixed import Money, Price, Quantity
from tengine.core.journal import EventJournal, SnapshotStore


def make_quote(ts_ns: int, bid: str, ask: str) -> MarketQuote:
    return MarketQuote(
        ts_ns=ts_ns,
        instrument_id=InstrumentId("AAPL"),
        bid=Price.parse(bid),
        ask=Price.parse(ask),
        bid_size=Quantity.from_int(100),
        ask_size=Quantity.from_int(200),
    )


def make_submit(ts_ns: int, order_id: str) -> OrderSubmitted:
    return OrderSubmitted(
        ts_ns=ts_ns,
        account_id=AccountId("acct-1"),
        order_id=OrderId(order_id),
        instrument_id=InstrumentId("AAPL"),
        side=Side.BUY,
        order_type=OT.LIMIT,
        quantity=Quantity.from_int(10),
        time_in_force=TimeInForce.DAY,
        limit_price=Price.parse("187.55"),
    )


def make_fill(ts_ns: int, order_id: str) -> OrderFilled:
    return OrderFilled(
        ts_ns=ts_ns,
        account_id=AccountId("acct-1"),
        order_id=OrderId(order_id),
        fill_id=FillId(f"fill-{order_id}"),
        instrument_id=InstrumentId("AAPL"),
        side=Side.BUY,
        price=Price.parse("187.55"),
        quantity=Quantity.from_int(10),
        fees=Money.parse("0.01"),
        leaves_quantity=Quantity.zero(),
    )


class TestCodec:
    def test_roundtrip_preserves_every_field(self) -> None:
        for event in (make_quote(1, "1.5", "1.6"), make_submit(2, "o1"), make_fill(3, "o1")):
            assert decode_event(encode_event(event)) == event

    def test_optional_fields_survive_as_none(self) -> None:
        market = OrderSubmitted(
            ts_ns=1,
            account_id=AccountId("a"),
            order_id=OrderId("o"),
            instrument_id=InstrumentId("AAPL"),
            side=Side.SELL,
            order_type=OT.MARKET,
            quantity=Quantity.from_int(1),
            time_in_force=TimeInForce.IOC,
        )
        restored = decode_event(encode_event(market))
        assert restored == market
        assert isinstance(restored, OrderSubmitted)
        assert restored.limit_price is None

    def test_money_is_encoded_as_string_never_a_float(self) -> None:
        payload = encode_event(make_fill(1, "o1"))["payload"]
        assert payload["price"] == "187.55"
        assert isinstance(payload["price"], str)
        # A float would silently reintroduce the precision loss the whole design avoids.
        assert not any(isinstance(v, float) for v in payload.values())

    def test_version_mismatch_refuses_to_guess(self) -> None:
        record = encode_event(make_quote(1, "1", "2"))
        record["version"] = 99
        with pytest.raises(ValueError, match="migration is needed"):
            decode_event(record)

    def test_unknown_event_type_is_reported_clearly(self) -> None:
        with pytest.raises(LookupError, match="unknown event type"):
            decode_event({"event_type": "nope.nope", "version": 1, "payload": {}})


class TestAppendAndReplay:
    def test_sequence_numbers_start_at_one_and_increment(self, tmp_path: Path) -> None:
        with EventJournal(tmp_path / "j.jsonl") as journal:
            assert journal.last_seq == 0
            records = [journal.append(make_quote(i, "1", "2")) for i in range(1, 4)]
        assert [r.seq for r in records] == [1, 2, 3]

    def test_replay_returns_events_in_order(self, tmp_path: Path) -> None:
        path = tmp_path / "j.jsonl"
        written = [make_quote(i, f"{i}", f"{i + 1}") for i in range(1, 6)]
        with EventJournal(path) as journal:
            journal.append_all(list(written))

        with EventJournal(path) as journal:
            replayed = list(journal.replay())

        assert [r.seq for r in replayed] == [1, 2, 3, 4, 5]
        assert [r.event for r in replayed] == written

    def test_replay_from_offset(self, tmp_path: Path) -> None:
        path = tmp_path / "j.jsonl"
        with EventJournal(path) as journal:
            journal.append_all([make_quote(i, "1", "2") for i in range(1, 6)])
            assert [r.seq for r in journal.replay(from_seq=3)] == [3, 4, 5]

    def test_reopening_continues_the_sequence(self, tmp_path: Path) -> None:
        path = tmp_path / "j.jsonl"
        with EventJournal(path) as journal:
            journal.append(make_quote(1, "1", "2"))
        with EventJournal(path) as journal:
            assert journal.last_seq == 1
            assert journal.append(make_quote(2, "1", "2")).seq == 2

    def test_output_is_byte_identical_across_runs(self, tmp_path: Path) -> None:
        """Determinism: the same events must always produce the same bytes."""
        events = [make_quote(1, "1.5", "1.6"), make_submit(2, "o1"), make_fill(3, "o1")]

        outputs = []
        for name in ("a.jsonl", "b.jsonl"):
            with EventJournal(tmp_path / name) as journal:
                journal.append_all(list(events))
            outputs.append((tmp_path / name).read_bytes())

        assert outputs[0] == outputs[1]


class TestCrashRecovery:
    def test_torn_final_line_is_truncated(self, tmp_path: Path) -> None:
        path = tmp_path / "j.jsonl"
        with EventJournal(path) as journal:
            journal.append_all([make_quote(i, "1", "2") for i in range(1, 4)])

        # Simulate a process killed mid-write: append a line with no terminating newline.
        with path.open("a", encoding="utf-8") as handle:
            handle.write('{"seq":4,"event_type":"market.quo')

        with EventJournal(path) as journal:
            assert journal.last_seq == 3
            assert len(list(journal.replay())) == 3
            # The journal is usable again, and seq 4 is reissued to a real event.
            assert journal.append(make_quote(4, "1", "2")).seq == 4

        with EventJournal(path) as journal:
            assert len(list(journal.replay())) == 4

    def test_complete_lines_are_never_discarded(self, tmp_path: Path) -> None:
        path = tmp_path / "j.jsonl"
        with EventJournal(path) as journal:
            journal.append_all([make_quote(i, "1", "2") for i in range(1, 4)])
        before = path.read_bytes()

        with EventJournal(path) as journal:
            pass

        assert path.read_bytes() == before

    def test_corrupt_complete_record_refuses_to_open(self, tmp_path: Path) -> None:
        """Genuine corruption must not be "repaired" by deleting good records after it."""
        path = tmp_path / "j.jsonl"
        with EventJournal(path) as journal:
            journal.append_all([make_quote(i, "1", "2") for i in range(1, 4)])

        lines = path.read_text(encoding="utf-8").splitlines()
        lines[1] = "{ this is not json }"
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        size_before = path.stat().st_size

        with pytest.raises(ValueError, match="refusing to truncate"):
            EventJournal(path)

        assert path.stat().st_size == size_before, "must not modify a corrupt journal"

    def test_out_of_order_sequence_is_rejected(self, tmp_path: Path) -> None:
        path = tmp_path / "j.jsonl"
        with EventJournal(path) as journal:
            journal.append_all([make_quote(i, "1", "2") for i in range(1, 4)])

        lines = path.read_text(encoding="utf-8").splitlines()
        lines[2] = lines[2].replace('"seq":3', '"seq":2')
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")

        with pytest.raises(ValueError, match="monotonically increasing"):
            EventJournal(path)


class TestSnapshots:
    def test_save_and_load_latest(self, tmp_path: Path) -> None:
        store = SnapshotStore(tmp_path)
        assert store.load_latest() is None

        store.save(5, {"cash": "1000"})
        store.save(12, {"cash": "2000"})

        loaded = store.load_latest()
        assert loaded == (12, {"cash": "2000"})

    def test_ordering_is_numeric_not_lexical(self, tmp_path: Path) -> None:
        store = SnapshotStore(tmp_path)
        store.save(9, {"n": "nine"})
        store.save(100, {"n": "hundred"})
        assert store.load_latest() == (100, {"n": "hundred"})

    def test_corrupt_newest_falls_back(self, tmp_path: Path) -> None:
        store = SnapshotStore(tmp_path)
        store.save(1, {"n": "one"})
        newest = store.save(2, {"n": "two"})
        newest.write_text("garbage", encoding="utf-8")
        assert store.load_latest() == (1, {"n": "one"})

    def test_prune_keeps_newest(self, tmp_path: Path) -> None:
        store = SnapshotStore(tmp_path)
        for seq in range(1, 6):
            store.save(seq, {"seq": str(seq)})
        assert store.prune(keep=2) == 3
        assert store.load_latest() == (5, {"seq": "5"})

    def test_snapshot_contains_no_floats(self, tmp_path: Path) -> None:
        store = SnapshotStore(tmp_path)
        path = store.save(1, {"cash": "1000.5"})
        assert "1000.5" in path.read_text(encoding="utf-8")
        assert json.loads(path.read_text(encoding="utf-8"))["state"]["cash"] == "1000.5"


class TestReplayDeterminism:
    """Phase 0 acceptance: state rebuilt from the journal equals state built live."""

    @staticmethod
    def fold(events: list[Event]) -> dict[str, str]:
        """A stand-in reducer. Phase 1 replaces it with the real EngineState.apply."""
        state: dict[str, str] = {"filled_qty": "0", "last_price": "0"}
        for event in events:
            if isinstance(event, OrderFilled):
                total = Quantity.parse(state["filled_qty"]) + event.quantity
                state["filled_qty"] = str(total)
                state["last_price"] = str(event.price)
            elif isinstance(event, MarketQuote):
                state["last_price"] = str(event.ask)
        return state

    def test_replayed_state_matches_live_state(self, tmp_path: Path) -> None:
        path = tmp_path / "j.jsonl"
        events: list[Event] = []
        for i in range(1, 21):
            events.append(make_quote(i, f"{i}.01", f"{i}.02"))
            if i % 3 == 0:
                events.append(make_fill(i, f"o{i}"))

        live_state = self.fold(events)
        with EventJournal(path) as journal:
            journal.append_all(events)

        with EventJournal(path) as journal:
            replayed_state = self.fold([r.event for r in journal.replay()])

        assert replayed_state == live_state

    def test_snapshot_plus_tail_equals_full_replay(self, tmp_path: Path) -> None:
        """Snapshots must be a pure optimisation: deleting them changes nothing."""
        path = tmp_path / "j.jsonl"
        store = SnapshotStore(tmp_path / "snapshots")

        events: list[Event] = [make_fill(i, f"o{i}") for i in range(1, 11)]
        with EventJournal(path) as journal:
            journal.append_all(events)

            # Snapshot as of seq 6, then recover from snapshot + tail.
            snapshot_state = self.fold(events[:6])
            store.save(6, snapshot_state)

        with EventJournal(path) as journal:
            full = self.fold([r.event for r in journal.replay()])

            loaded = store.load_latest()
            assert loaded is not None
            seq, state = loaded
            tail = [r.event for r in journal.replay(from_seq=seq + 1)]

            recovered = dict(state)
            for event in tail:
                assert isinstance(event, OrderFilled)
                recovered["filled_qty"] = str(
                    Quantity.parse(recovered["filled_qty"]) + event.quantity
                )
                recovered["last_price"] = str(event.price)

        assert recovered == full

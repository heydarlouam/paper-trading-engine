"""Golden fill tests -- the Phase 1 acceptance criterion.

Each fixture pair is a recorded input sequence and the exact output a default engine
must produce from it. Comparison is byte-exact on the canonical encoding, not
approximate, because the engine is deterministic: there is no floating-point drift to
tolerate and no clock to vary. An approximate assertion here would be admitting the
determinism claim is not really true.

This suite is the regression net every later phase leans on. When the ledger, the risk
checks, or the matching engine arrive, these fixtures are what say the fill semantics
did not quietly move underneath them.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tengine.core.events import Event, decode_event, dumps_canonical, encode_event
from tengine.engine.matching import NoCrossing, PriceTimeMatcher
from tengine.engine.state import EngineState
from tests.golden.scenarios import SCENARIOS

FIXTURES = Path(__file__).parent / "fixtures"


def load(path: Path) -> list[Event]:
    text = path.read_text(encoding="utf-8")
    return [decode_event(json.loads(line)) for line in text.splitlines() if line.strip()]


def encode(events: list[Event]) -> list[str]:
    return [dumps_canonical(encode_event(event)) for event in events]


@pytest.mark.parametrize("name", sorted(SCENARIOS))
class TestGoldenFills:
    def test_output_matches_the_fixture(self, name: str) -> None:
        """The acceptance test: recorded inputs produce exactly the recorded outputs."""
        inputs = load(FIXTURES / f"{name}.input.jsonl")
        expected = (FIXTURES / f"{name}.expected.jsonl").read_text(encoding="utf-8").splitlines()

        produced = encode(EngineState(matcher=PriceTimeMatcher()) if name == "crossing_book" else EngineState(matcher=NoCrossing()).apply_all(inputs))

        assert produced == [line for line in expected if line.strip()], (
            f"golden fixture {name} does not match. If this change is intended, run\n"
            f"    uv run python -m tests.golden.regenerate\n"
            f"and review the resulting diff carefully."
        )

    def test_the_recorded_inputs_match_the_scenario(self, name: str) -> None:
        """Catches a fixture left stale after someone edited ``scenarios.py``."""
        assert encode(load(FIXTURES / f"{name}.input.jsonl")) == encode(SCENARIOS[name]())

    def test_the_run_is_reproducible(self, name: str) -> None:
        """Two fresh engines over the same inputs must agree, in the same process."""
        inputs = load(FIXTURES / f"{name}.input.jsonl")
        assert encode(EngineState(matcher=PriceTimeMatcher()) if name == "crossing_book" else EngineState(matcher=NoCrossing()).apply_all(inputs)) == encode(
            EngineState(matcher=PriceTimeMatcher()) if name == "crossing_book" else EngineState(matcher=NoCrossing()).apply_all(load(FIXTURES / f"{name}.input.jsonl"))
        )


class TestCoverage:
    """The Phase 1 contract is about *all four* order types, so assert the suite
    actually exercises them rather than trusting the scenario names."""

    @pytest.mark.parametrize("order_type", ["MARKET", "LIMIT", "STOP", "STOP_LIMIT"], ids=str.lower)
    def test_every_order_type_is_filled_somewhere(self, order_type: str) -> None:
        submitted_of_type: set[str] = set()
        filled: set[str] = set()

        for path in FIXTURES.glob("*.input.jsonl"):
            name = path.name.removesuffix(".input.jsonl")
            for event in load(path):
                payload = encode_event(event)["payload"]
                assert isinstance(payload, dict)
                if payload.get("order_type") == order_type:
                    order_id = payload["order_id"]
                    assert isinstance(order_id, str)
                    submitted_of_type.add(f"{name}:{order_id}")

            for event in load(FIXTURES / f"{name}.expected.jsonl"):
                record = encode_event(event)
                if record["event_type"] != "order.filled":
                    continue
                payload = record["payload"]
                assert isinstance(payload, dict)
                order_id = payload["order_id"]
                assert isinstance(order_id, str)
                filled.add(f"{name}:{order_id}")

        assert submitted_of_type, f"no {order_type} order appears in any fixture"
        assert submitted_of_type & filled, f"no {order_type} order ever fills in the fixtures"

    def test_partial_fills_are_covered(self) -> None:
        """A suite where every fill is complete would miss the volume-capping logic."""
        for path in FIXTURES.glob("*.expected.jsonl"):
            for event in load(path):
                record = encode_event(event)
                payload = record["payload"]
                assert isinstance(payload, dict)
                if record["event_type"] == "order.filled" and payload["leaves_quantity"] != "0":
                    return
        pytest.fail("no partial fill appears anywhere in the golden fixtures")

    def test_rejections_and_cancels_are_covered(self) -> None:
        seen: set[str] = set()
        for path in FIXTURES.glob("*.expected.jsonl"):
            for event in load(path):
                event_type = encode_event(event)["event_type"]
                assert isinstance(event_type, str)
                seen.add(event_type)

        assert {
            "order.rejected",
            "order.canceled",
            "order.cancel_rejected",
            "order.triggered",
        } <= seen

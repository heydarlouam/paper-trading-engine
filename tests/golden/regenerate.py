"""Write the golden fixtures from the scenarios.

Run after a deliberate behaviour change, then **read the diff**:

    uv run python -m tests.golden.regenerate

That review is the entire value of a golden suite. Regenerating without reading the
diff turns the suite from a regression net into a rubber stamp -- it will happily
record a bug as the new expected behaviour.
"""

from __future__ import annotations

from pathlib import Path

from tengine.core.events import Event, dumps_canonical, encode_event
from tengine.engine.state import EngineState
from tests.golden.scenarios import SCENARIOS

FIXTURES = Path(__file__).parent / "fixtures"


def run(events: list[Event]) -> list[Event]:
    """Feed a scenario through a default engine and collect everything it emits."""
    return EngineState().apply_all(events)


def write(path: Path, events: list[Event]) -> None:
    lines = [dumps_canonical(encode_event(event)) for event in events]
    path.write_text("".join(line + "\n" for line in lines), encoding="utf-8", newline="\n")


def main() -> None:
    FIXTURES.mkdir(parents=True, exist_ok=True)
    for name, build in sorted(SCENARIOS.items()):
        inputs = build()
        outputs = run(inputs)
        write(FIXTURES / f"{name}.input.jsonl", inputs)
        write(FIXTURES / f"{name}.expected.jsonl", outputs)
        print(f"{name}: {len(inputs)} in -> {len(outputs)} out")


if __name__ == "__main__":
    main()

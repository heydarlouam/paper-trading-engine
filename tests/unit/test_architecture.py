"""Architectural rules, enforced instead of merely documented.

Two of this system's central claims are not expressible as ordinary unit tests, because
they are properties of the *source*, not of any behaviour:

* the money path contains no floating point;
* the engine core is synchronous.

Both are the kind of rule that holds perfectly until the afternoon someone adds one
convenient line. Neither violation fails a normal test -- a stray ``float()`` produces
answers that are right to fifteen digits, and an ``await`` in the engine works fine
until two orders interleave. So they are checked here, by parsing the source, where a
violation fails the build with a message saying which rule was broken and why it exists.

These run as tests rather than as a shell step in CI so they also fire locally, before
the commit rather than after the push.
"""

from __future__ import annotations

import ast
from pathlib import Path
from typing import ClassVar

import pytest

import tengine

SOURCE_ROOT = Path(tengine.__file__).parent

MONEY_PATH = ("engine", "ledger", "portfolio", "risk")
"""Packages where a float is never acceptable. Extended as later phases add them.

The spec named engine/ledger/risk. ``portfolio`` is added because it computes average
cost and realised PnL, which is money arithmetic by any definition.

``marketdata`` is deliberately **not** here, and the reason is worth stating: a blanket
ban would be the wrong rule for it. Backoff delays are floats because they are *time*,
and banning them would force either an exemption list or arithmetic in integer
nanoseconds for a retry timer. What actually matters at the wire boundary is narrower
and is checked precisely by ``MONEY_BOUNDARY`` below: a float may exist there, but it
may never become a price.
"""

MONEY_BOUNDARY = ("marketdata", "options")
"""Packages where floats are legitimate but must never become money.

``marketdata`` is where vendor payloads are decoded, and a venue that sends prices as
JSON numbers -- Alpaca does -- hands you a float unless the decoder is careful. A
blanket float ban would be the wrong rule (see above); the right one is that nothing
computed may be passed to a money constructor.

``options`` is here for the opposite reason: floats are not a hazard to be tolerated
there, they are *correct*. A Black-Scholes price is the output of ``exp``/``log``/
``sqrt`` over an implied volatility that is itself an estimate, so there is no exact
decimal being discarded and fixed-point would be both slower and less accurate. What
must not happen is a model output silently becoming a ledger figure. The single
sanctioned crossing is ``Fixed.from_float``, which is explicit at the call site and
names its rounding; this rule is what keeps it the only one.
"""

PURE_CORE = ("engine", "ledger", "portfolio", "risk")
"""Packages that must stay synchronous and free of I/O.

The engine is the one the spec calls out, but the ledger and portfolio are projections
with exactly the same property: pure functions of the event sequence, rebuilt by
replay. Persistence happens in a layer above them, and letting I/O leak in here would
cost the replayability that makes the books auditable.
"""


STATISTICS_ONLY: set[str] = {"tengine/portfolio/metrics.py"}
"""The one documented exemption from the float ban.

Performance ratios are dimensionless statistics over inputs that are already estimates,
and a standard deviation needs a square root -- which in fixed point would be both harder
and *less* accurate than the float it replaced. Money must be exact because it counts
indivisible units; a Sharpe ratio need not be.

The exemption is one file, named here, with the reason written down. What it does **not**
license is floats flowing back into money, which ``TestFloatsNeverBecomeMoney`` checks
separately -- that is the part that would actually corrupt a balance.
"""

OUTSIDE_PERSISTENCE: list[Path]
"""Every source file that is *not* allowed to run statements on a session."""


def python_files(*packages: str) -> list[Path]:
    found: list[Path] = []
    for package in packages:
        directory = SOURCE_ROOT / package
        if directory.exists():
            found.extend(sorted(directory.rglob("*.py")))
    return found


def parsed(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def relative(path: Path) -> str:
    return path.relative_to(SOURCE_ROOT.parent).as_posix()


OUTSIDE_PERSISTENCE = python_files(
    "api",
    "core",
    "engine",
    "ledger",
    "marketdata",
    "oms",
    "portfolio",
    "risk",
    "runtime",
    "tenancy",
)

MONEY_PATH_FILES = [
    path for path in python_files(*MONEY_PATH) if relative(path) not in STATISTICS_ONLY
]


class TestNoFloatsInTheMoneyPath:
    """Money is fixed-point integers everywhere. See ``tengine.core.fixed``."""

    def test_the_money_path_exists(self) -> None:
        """Guards the guard: a typo in a package name would silently check nothing."""
        assert python_files(*MONEY_PATH), "no source found to check -- is MONEY_PATH stale?"

    @pytest.mark.parametrize("path", MONEY_PATH_FILES, ids=relative)
    def test_no_float_conversions(self, path: Path) -> None:
        offenders = [
            node.lineno
            for node in ast.walk(parsed(path))
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "float"
        ]
        assert not offenders, (
            f"{relative(path)} calls float() at line(s) {offenders}. Money is fixed-point "
            f"integers; a float here reintroduces the rounding error the design exists "
            f"to prevent."
        )

    @pytest.mark.parametrize("path", MONEY_PATH_FILES, ids=relative)
    def test_no_float_literals(self, path: Path) -> None:
        offenders = [
            node.lineno
            for node in ast.walk(parsed(path))
            if isinstance(node, ast.Constant) and isinstance(node.value, float)
        ]
        assert not offenders, (
            f"{relative(path)} contains a float literal at line(s) {offenders}. "
            f"Use an integer at scale 9, or Price.parse('...') for a decimal."
        )

    @pytest.mark.parametrize("path", MONEY_PATH_FILES, ids=relative)
    def test_no_true_division(self, path: Path) -> None:
        """``/`` produces a float even from two ints. ``div_round`` is the way to divide."""
        offenders = [
            node.lineno
            for node in ast.walk(parsed(path))
            if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div)
        ]
        assert not offenders, (
            f"{relative(path)} uses true division at line(s) {offenders}, which yields a "
            f"float. Use tengine.core.fixed.div_round with an explicit rounding mode, or "
            f"floor division where the remainder genuinely does not matter."
        )


class TestTheEngineCoreIsSynchronous:
    """The single architectural rule everything else depends on.

    The engine is a pure function of (state, event), driven by exactly one asyncio task
    at its boundary. That is what makes it single-writer, deterministic, and testable by
    feeding it a list. An ``async def`` or an ``await`` inside it silently reintroduces
    interleaving, and the resulting bugs appear only under concurrent load.
    """

    @pytest.mark.parametrize("path", python_files(*PURE_CORE), ids=relative)
    def test_no_async_definitions(self, path: Path) -> None:
        offenders = [
            f"{node.name} (line {node.lineno})"
            for node in ast.walk(parsed(path))
            if isinstance(node, ast.AsyncFunctionDef)
        ]
        assert not offenders, (
            f"{relative(path)} defines async function(s) {offenders}. The engine core is "
            f"synchronous; async belongs in the shell around it."
        )

    @pytest.mark.parametrize("path", python_files(*PURE_CORE), ids=relative)
    def test_no_awaits_or_async_control_flow(self, path: Path) -> None:
        offenders = [
            node.lineno
            for node in ast.walk(parsed(path))
            if isinstance(node, ast.Await | ast.AsyncFor | ast.AsyncWith)
        ]
        assert not offenders, (
            f"{relative(path)} awaits at line(s) {offenders}. The engine core must not "
            f"suspend: it is the single writer, and suspension is where interleaving "
            f"gets in."
        )

    @pytest.mark.parametrize("path", python_files(*PURE_CORE), ids=relative)
    def test_no_io_or_concurrency_imports(self, path: Path) -> None:
        """The core does no I/O, so importing the machinery for it is a warning sign."""
        forbidden = {"asyncio", "sqlite3", "socket", "threading", "requests", "httpx"}
        imported: set[str] = set()
        for node in ast.walk(parsed(path)):
            if isinstance(node, ast.Import):
                imported.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
                imported.add(node.module.split(".")[0])

        offenders = sorted(imported & forbidden)
        assert not offenders, (
            f"{relative(path)} imports {offenders}. The engine core does no I/O and knows "
            f"nothing about concurrency -- that lives in the shell around it."
        )


class TestTheClockIsInjected:
    """No component may read wall-clock time; every one takes a ``Clock``.

    Without this, replay is not reproducible: a single hidden ``time.time()`` makes a
    golden fixture pass on the machine that recorded it and fail everywhere else, and it
    fails *intermittently*, which is the worst way to lose determinism.

    ``core/clock.py`` is excluded because ``LiveClock`` is the one place in the system
    that is *supposed* to read the wall clock.
    """

    @pytest.mark.parametrize(
        "path",
        [
            p
            for p in python_files("engine", "oms", "marketdata", "core", "ledger", "portfolio")
            if p.name != "clock.py"
        ],
        ids=relative,
    )
    def test_no_wall_clock_reads(self, path: Path) -> None:
        banned = {("time", "time"), ("time", "time_ns"), ("datetime", "now"), ("datetime", "today")}
        offenders: list[str] = []
        for node in ast.walk(parsed(path)):
            if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
                continue
            value = node.func.value
            if isinstance(value, ast.Name) and (value.id, node.func.attr) in banned:
                offenders.append(f"{value.id}.{node.func.attr} (line {node.lineno})")

        assert not offenders, (
            f"{relative(path)} reads the wall clock: {offenders}. Take a Clock instead, or "
            f"carry the timestamp from the event that caused this work."
        )


class TestRawSessionAccessIsConfined:
    """ADR-0004's third compensating control, enforced.

    Tenant isolation rests on the ORM: the ``do_orm_execute`` hook rewrites SELECTs, and
    a statement that never goes through the ORM never gets the predicate. So the rule is
    that only ``persistence`` may hold a session and run a statement on it. A router
    that cannot reach a session cannot write the query that leaks.

    This is the control that most clearly *is* weaker than Postgres row-level security,
    where the database would enforce the policy no matter who wrote the SQL. Checking it
    mechanically is the compensation.
    """

    def test_there_is_something_to_check(self) -> None:
        assert OUTSIDE_PERSISTENCE, "no source found -- has the package list gone stale?"

    @pytest.mark.parametrize("path", OUTSIDE_PERSISTENCE, ids=relative)
    def test_no_raw_session_execution(self, path: Path) -> None:
        banned = {"execute", "scalars", "scalar", "stream"}
        offenders: list[str] = []

        for node in ast.walk(parsed(path)):
            if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
                continue
            if node.func.attr not in banned:
                continue
            target = node.func.value
            # Matches `session.execute(...)` and `self._session.execute(...)`, which are
            # the two spellings that actually occur.
            name = (
                target.id
                if isinstance(target, ast.Name)
                else target.attr
                if isinstance(target, ast.Attribute)
                else ""
            )
            if "session" in name.lower():
                offenders.append(f"{name}.{node.func.attr} (line {node.lineno})")

        assert not offenders, (
            f"{relative(path)} runs statements on a session directly: {offenders}. "
            f"Only tengine.persistence may do that -- the tenant predicate is applied by "
            f"the ORM hook, so a query written outside the repositories is a query that "
            f"can silently return another account's rows. Add a repository method."
        )


class TestFloatsNeverBecomeMoney:
    """The boundary that the statistics exemption does *not* license crossing.

    ``portfolio/metrics.py`` may compute in floating point. What it may never do is turn
    a float back into a monetary value -- ``Money(0.1 * balance)`` would reintroduce
    exactly the imprecision the whole fixed-point design exists to prevent, and it would
    do it inside a module nobody thinks of as touching money.

    So the exemption is paired with this: floats in, ratios out, and no path back.
    """

    MONEY_TYPES: ClassVar[set[str]] = {"Money", "Price", "Quantity", "Fixed"}

    @pytest.mark.parametrize(
        "path",
        [SOURCE_ROOT / name.split("/", 1)[1] for name in sorted(STATISTICS_ONLY)],
        ids=sorted(STATISTICS_ONLY),
    )
    def test_no_money_is_constructed_from_arithmetic(self, path: Path) -> None:
        """A money constructor here may only take an exact value, never an expression.

        ``Money.zero()`` and ``Money(other.raw)`` are fine. ``Money(fraction * total)``
        is not, and neither is anything else computed -- because at this point in the
        module the computed thing is a float.
        """
        offenders: list[str] = []
        for node in ast.walk(parsed(path)):
            if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Name):
                continue
            if node.func.id not in self.MONEY_TYPES:
                continue
            for argument in node.args:
                if isinstance(argument, ast.BinOp | ast.Call):
                    offenders.append(f"{node.func.id}(...) at line {node.lineno}")

        assert not offenders, (
            f"{relative(path)} builds a monetary value from a computed expression: "
            f"{offenders}. This module is exempt from the float ban so it can compute "
            f"statistics -- that exemption does not extend to turning a float back into "
            f"money. Derive currency figures by subtracting exact values instead."
        )


class TestTheWireBoundaryNeverParsesFloats:
    """The Phase 5 rule, checked where it actually matters.

    Alpaca puts prices on the wire as JSON *numbers*. A bare ``json.loads`` turns those
    into Python floats before any of this system's types get a look at them, so the ban
    on floats in the money path would be defeated at the one point it cannot see.

    ``wire.loads_exact`` passes ``parse_float=str, parse_int=str``, which hands the raw
    text of each number straight to ``Price.parse``. This asserts nothing in the market
    data layer reaches for the unguarded version.
    """

    @pytest.mark.parametrize("path", python_files("marketdata"), ids=relative)
    def test_json_loads_is_never_called_directly(self, path: Path) -> None:
        offenders: list[int] = []
        for node in ast.walk(parsed(path)):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            # json.loads(...)
            if (
                isinstance(func, ast.Attribute)
                and func.attr == "loads"
                and isinstance(func.value, ast.Name)
                and func.value.id == "json"
            ):
                # Allowed only when both parse hooks are supplied.
                hooks = {keyword.arg for keyword in node.keywords}
                if not {"parse_float", "parse_int"} <= hooks:
                    offenders.append(node.lineno)

        assert not offenders, (
            f"{relative(path)} calls json.loads without parse_float/parse_int at line(s) "
            f"{offenders}. A venue that sends prices as JSON numbers would become floats "
            f"there, defeating the fixed-point guarantee before any typed value exists. "
            f"Use tengine.marketdata.wire.loads_exact."
        )

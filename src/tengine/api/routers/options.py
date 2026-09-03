"""Option chains, Greeks, and implied volatility.

Every endpoint here is **CPU-bound**, which makes this router the one place in the API
where the asyncio rule from the spec actually bites. A 1,001-step binomial lattice is
roughly a million floating-point operations, and a chain of forty contracts is forty of
them. Run inline in a coroutine, that blocks the event loop for the whole computation --
not just for this request, but for every other request, every WebSocket push, and the
engine's own boundary task. The symptom is not an error; it is a server that mysteriously
stutters under load.

So the pricing runs through ``asyncio.to_thread``. The functions being called are pure,
synchronous, and touch no shared state, which is exactly what makes moving them to a
thread safe -- and is a direct payoff from keeping ``options/`` free of I/O and mutation.
The GIL is released around the arithmetic-heavy parts, and even where it is not, the
loop stays responsive because the coroutine has yielded.

A chain is priced as a **batch** in one thread hop rather than one hop per contract. Forty
``to_thread`` calls would add forty scheduling round-trips to hide forty small
computations, which costs more than it saves.

Volatility is an input here, not an observation. There is no options feed on the free
tier, so a chain is priced from a supplied volatility and the spot the engine last saw;
``docs/data-caveats.md`` says so plainly, and the response repeats it in-band so a number
cannot be lifted out of the API without its caveat.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from tengine.api.deps import get_current_user, get_engine, get_session
from tengine.api.schemas import (
    ImpliedVolatilityIn,
    ImpliedVolatilityOut,
    OptionChainOut,
    OptionQuoteOut,
)
from tengine.core.clock import LiveClock
from tengine.core.events import InstrumentId
from tengine.core.fixed import Money, Price, Rounding
from tengine.engine.state import EngineState
from tengine.options.binomial import binomial_greeks, early_exercise_premium
from tengine.options.blackscholes import Greeks, PricingInputs, greeks
from tengine.options.contracts import (
    ExerciseStyle,
    OptionContract,
    OptionRight,
    parse_occ_symbol,
)
from tengine.options.iv import NoImpliedVolatility, implied_volatility
from tengine.persistence.models import User
from tengine.persistence.repositories import InstrumentRepository
from tengine.tenancy.scoping import mark_unscoped

router = APIRouter(prefix="/options", tags=["options"])

_UNPROCESSABLE = 422
_clock = LiveClock()

_CAVEAT = (
    "Theoretical values. There is no options feed on the free tier, so these are priced "
    "from the supplied volatility and the last quote the engine saw -- not from traded "
    "option prices."
)

_STRIKE_STEP = Price.parse("5")
"""Chain spacing. Real chains vary it by price and expiry; one step is honest here
because inventing a per-symbol schedule would imply a listing calendar we do not have."""


def _price_one(
    contract: OptionContract,
    spot: Price,
    volatility: float,
    rate: float,
    now_ns: int,
    *,
    american: bool,
    steps: int,
) -> tuple[Greeks, float]:
    """Price and Greeks for one contract, plus its early-exercise premium.

    Synchronous and pure, which is what makes it safe to hand to a worker thread.
    """
    inputs = PricingInputs(
        spot=spot.to_float(),
        strike=contract.strike.to_float(),
        time_to_expiry=contract.year_fraction(now_ns),
        volatility=volatility,
        rate=rate,
    )

    if american and contract.style is ExerciseStyle.AMERICAN and not inputs.is_degenerate:
        computed = binomial_greeks(inputs, contract.right, steps=steps)
        premium = early_exercise_premium(inputs, contract.right, steps=steps)
        return computed, premium

    return greeks(inputs, contract.right), 0.0


def _to_quote(
    contract: OptionContract, computed: Greeks, premium: float, now_ns: int, spot: Price
) -> OptionQuoteOut:
    """Convert model output to the wire.

    ``Money.from_float`` is the single sanctioned crossing back from floating point, and
    it is deliberately visible here: this is the boundary where a model's estimate
    becomes a figure a user will read as a price. Greeks stay as floats, because they
    are dimensionless sensitivities and not money.
    """
    return OptionQuoteOut(
        symbol=contract.occ_symbol,
        underlying=str(contract.underlying),
        expiry=datetime.fromtimestamp(contract.expiry_ns / 1e9, tz=UTC).date().isoformat(),
        strike=str(contract.strike),
        right=contract.right.value,
        style=contract.style.value,
        multiplier=contract.multiplier,
        theoretical_price=str(Money.from_float(computed.price, Rounding.HALF_EVEN)),
        intrinsic=str(contract.intrinsic_price(spot)),
        delta=computed.delta,
        gamma=computed.gamma,
        vega=computed.vega,
        theta=computed.theta,
        rho=computed.rho,
        early_exercise_premium=premium,
        days_to_expiry=max(contract.expiry_ns - now_ns, 0) // 86_400_000_000_000,
    )


async def _resolve_spot(symbol: str, session: AsyncSession, engine: EngineState) -> Price:
    """The mid of the last quote the engine saw.

    The mid rather than the last trade, for the same reason fills use the bid and ask:
    a last price is a stale artefact of whoever traded most recently, while the mid is
    where the market currently is.
    """
    mark_unscoped(session)
    instrument = await InstrumentRepository(session).by_symbol(symbol)
    if instrument is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="unknown symbol")

    quote = engine.last_quote(InstrumentId(instrument.id))
    if quote is None:
        raise HTTPException(
            status_code=_UNPROCESSABLE,
            detail=f"no quote for {symbol} yet; an option cannot be priced without a spot",
        )
    return Price((quote.bid.raw + quote.ask.raw) // 2)


@router.get("/chain/{symbol}", response_model=OptionChainOut)
async def option_chain(
    symbol: str,
    expiry_days: int = Query(30, ge=0, le=1095),
    strikes: int = Query(5, ge=1, le=25, description="Strikes either side of the money"),
    volatility: float = Query(0.25, gt=0.0, le=5.0),
    rate: float = Query(0.0, ge=-0.1, le=0.5),
    american: bool = Query(default=False, description="Price on a binomial lattice"),
    steps: int = Query(201, ge=3, le=1001),
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
    engine: EngineState = Depends(get_engine),
) -> OptionChainOut:
    """A chain around the money, priced and with Greeks.

    ``american=true`` switches to the lattice, which is correct for equity options and
    materially slower. It is opt-in rather than the default because the difference is
    nil for calls on non-dividend-paying stock -- the case most requests are -- and the
    response reports ``early_exercise_premium`` so the size of the gap is visible rather
    than assumed.
    """
    spot = await _resolve_spot(symbol, session, engine)
    now_ns = _clock.now_ns()
    expiry_ns = now_ns + expiry_days * 86_400_000_000_000

    # Centre the ladder on the strike nearest the spot, so the chain is symmetric about
    # the money rather than about an arbitrary round number.
    step = _STRIKE_STEP.raw
    centre = ((spot.raw + step // 2) // step) * step
    contracts = [
        OptionContract(
            underlying=InstrumentId(symbol),
            expiry_ns=expiry_ns,
            strike=Price(strike_raw),
            right=right,
        )
        for offset in range(-strikes, strikes + 1)
        if (strike_raw := centre + offset * step) > 0
        for right in OptionRight
    ]

    def price_all() -> list[tuple[Greeks, float]]:
        return [
            _price_one(contract, spot, volatility, rate, now_ns, american=american, steps=steps)
            for contract in contracts
        ]

    # One hop for the whole chain, not one per contract.
    priced = await asyncio.to_thread(price_all)

    return OptionChainOut(
        underlying=symbol,
        spot=str(spot),
        volatility=volatility,
        rate=rate,
        model="binomial" if american else "black-scholes",
        caveat=_CAVEAT,
        contracts=[
            _to_quote(contract, computed, premium, now_ns, spot)
            for contract, (computed, premium) in zip(contracts, priced, strict=True)
        ],
    )


@router.get("/quote/{occ_symbol}", response_model=OptionQuoteOut)
async def option_quote(
    occ_symbol: str,
    volatility: float = Query(0.25, gt=0.0, le=5.0),
    rate: float = Query(0.0, ge=-0.1, le=0.5),
    american: bool = Query(default=False),
    steps: int = Query(201, ge=3, le=1001),
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
    engine: EngineState = Depends(get_engine),
) -> OptionQuoteOut:
    """Price one contract, named by its OCC symbol."""
    try:
        contract = parse_occ_symbol(occ_symbol)
    except ValueError as error:
        raise HTTPException(status_code=_UNPROCESSABLE, detail=str(error)) from error

    spot = await _resolve_spot(str(contract.underlying), session, engine)
    now_ns = _clock.now_ns()

    computed, premium = await asyncio.to_thread(
        _price_one, contract, spot, volatility, rate, now_ns, american=american, steps=steps
    )
    return _to_quote(contract, computed, premium, now_ns, spot)


@router.post("/implied-volatility", response_model=ImpliedVolatilityOut)
async def solve_implied_volatility(
    body: ImpliedVolatilityIn,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
    engine: EngineState = Depends(get_engine),
) -> ImpliedVolatilityOut:
    """Invert the model: given a price, find the volatility that reproduces it.

    A refusal here is a 422 and not a 500. A price outside the no-arbitrage bounds, or
    one sitting exactly on the floor with no intrinsic value, has no implied volatility
    -- that is a fact about the input, not a failure of the server, and the message says
    which of the two it was.
    """
    try:
        contract = parse_occ_symbol(body.symbol)
    except ValueError as error:
        raise HTTPException(status_code=_UNPROCESSABLE, detail=str(error)) from error

    spot = (
        Price.parse(body.spot)
        if body.spot is not None
        else await _resolve_spot(str(contract.underlying), session, engine)
    )
    now_ns = _clock.now_ns()

    inputs = PricingInputs(
        spot=spot.to_float(),
        strike=contract.strike.to_float(),
        time_to_expiry=contract.year_fraction(now_ns),
        volatility=0.25,  # a starting point only; the solver replaces it
        rate=body.rate,
    )

    try:
        solved = await asyncio.to_thread(
            implied_volatility,
            Price.parse(body.market_price).to_float(),
            inputs,
            contract.right,
        )
    except NoImpliedVolatility as error:
        raise HTTPException(status_code=_UNPROCESSABLE, detail=str(error)) from error

    return ImpliedVolatilityOut(
        symbol=contract.occ_symbol,
        spot=str(spot),
        market_price=body.market_price,
        implied_volatility=solved.volatility,
        iterations=solved.iterations,
        used_bisection=solved.used_bisection,
        converged=solved.converged,
    )

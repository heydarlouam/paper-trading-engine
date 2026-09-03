"""Options: contracts, pricing, Greeks, implied volatility, and expiration.

Written from scratch rather than wrapping ``py_vollib`` or QuantLib. For a portfolio
project the implementation *is* the artifact: a dependency that prints the right number
demonstrates that a library exists, while a Newton-Raphson solver with a bisection
fallback demonstrates knowing why the naive version diverges.

Floating point is used throughout and that is correct here. An option price is the output
of ``exp``/``log``/``sqrt`` over an implied volatility that is itself an estimate; there
is no exact decimal being discarded. The single crossing back into money is
``Fixed.from_float``, and the architecture test enforces that nothing else does it.
"""

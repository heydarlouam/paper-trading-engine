"""Risk: buying power, Reg-T margin, pre-trade checks, and the margin-call machine.

Everything here is pure and synchronous, like the engine and the ledger. The heartbeat
that drives the margin monitor lives in ``tengine.runtime``; the decisions it makes are
computed here, so they can be tested by passing in a snapshot and comparing a value.
"""

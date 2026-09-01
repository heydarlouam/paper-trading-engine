"""The imperative shell: the asyncio machinery wrapped around the synchronous core.

Everything in ``engine``, ``ledger``, and ``portfolio`` is pure and synchronous.
Everything that awaits, opens a file, or touches the database lives here.
"""

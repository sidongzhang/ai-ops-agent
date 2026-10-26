"""A shared deadline for automatic reference preparation, never for tool execution."""
import asyncio
import math
import time
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

CURRENT = ContextVar('reference_preparation_deadline', default=None)

class PreparationExpired(TimeoutError):
    pass

@dataclass(frozen=True)
class Deadline:
    expires: float
    report: object = None
    def remaining(self):
        value = self.expires - time.monotonic()
        if value <= 0: raise PreparationExpired('reference preparation deadline')
        return value

def issue(reason):
    budget=CURRENT.get()
    if budget and budget.report:budget.report(reason)

def remaining(default):
    budget = CURRENT.get()
    return min(default, budget.remaining()) if budget else default


def post(url, *, timeout, **kwargs):
    import httpx
    budget = CURRENT.get()
    if budget is None:
        return httpx.post(url, timeout=timeout, **kwargs)
    # HTTPX read timeouts are per read, not a wall-clock limit. asyncio's timeout
    # cancels the actual request (also for a peer which trickles response bytes).
    async def request():
        async with httpx.AsyncClient(timeout=remaining(timeout)) as client:
            return await asyncio.wait_for(client.post(url, **kwargs), timeout=budget.remaining())
    return asyncio.run(request())


@contextmanager
def connection(engine):
    budget = CURRENT.get()
    if budget is None:
        with engine.connect() as conn: yield conn
        return
    budget.remaining()
    if engine.dialect.name != 'postgresql':
        with engine.connect() as conn: yield conn
        return
    # A dedicated, unpooled read connection cannot wait in the application's
    # shared pool. libpq connect_timeout is integral; the caller still stops
    # waiting at its own deadline and keeps this worker slot until real exit.
    from sqlalchemy import create_engine, text
    from sqlalchemy.pool import NullPool
    bounded = create_engine(engine.url, poolclass=NullPool,
        connect_args={'connect_timeout': max(1, math.ceil(budget.remaining()))})
    try:
        with bounded.connect() as conn:
            ms = str(max(1, int(budget.remaining() * 1000)))
            conn.execute(text("SELECT set_config('statement_timeout', :ms, true)"), {'ms': ms})
            conn.execute(text("SELECT set_config('lock_timeout', :ms, true)"), {'ms': ms})
            yield conn
    finally:
        bounded.dispose()

@contextmanager
def session(engine):
    """Keep legacy Session behavior outside preparation; bound its connection inside."""
    from sqlmodel import Session
    if CURRENT.get() is None:
        with Session(engine) as db: yield db
    else:
        with connection(engine) as conn:
            with Session(bind=conn) as db: yield db

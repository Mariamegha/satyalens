"""Test doubles for the database session (no PostgreSQL needed)."""

import asyncio
from types import TracebackType
from typing import Any

# Password used in test settings; tests assert it never leaks into responses.
TEST_DB_PASSWORD = "test-only-password"


class FakeSession:
    """Stands in for AsyncSession: records lifecycle, controls `execute` outcome."""

    def __init__(self, error: BaseException | None = None, delay: float = 0.0) -> None:
        self.error = error
        self.delay = delay
        self.executed: list[str] = []
        self.entered = False
        self.closed = False

    async def __aenter__(self) -> "FakeSession":
        self.entered = True
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.closed = True

    async def execute(self, statement: Any) -> None:
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.error is not None:
            raise self.error
        self.executed.append(str(statement))


class FakeSessionFactory:
    """Stands in for async_sessionmaker: hands out FakeSessions and remembers them."""

    def __init__(self, **session_kwargs: Any) -> None:
        self.session_kwargs = session_kwargs
        self.sessions: list[FakeSession] = []

    def __call__(self) -> FakeSession:
        session = FakeSession(**self.session_kwargs)
        self.sessions.append(session)
        return session

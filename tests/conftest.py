from __future__ import annotations

import asyncio
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))


class TestClock:
    __test__ = False

    def __init__(self) -> None:
        self.now = datetime(2026, 12, 12, 10, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **delta: int) -> None:
        self.now += timedelta(**delta)


@pytest.fixture
def test_clock() -> TestClock:
    return TestClock()


class DelayedReply:
    """Hold an async response until released, then replay it without real sleeps."""

    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.response: Any = None
        self.calls = 0

    async def send(self, *args: Any, **kwargs: Any) -> Any:
        self.calls += 1
        self.started.set()
        await self.release.wait()
        return self.response


@pytest.fixture
def delayed_reply() -> DelayedReply:
    return DelayedReply()

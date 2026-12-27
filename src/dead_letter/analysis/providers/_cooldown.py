"""One shared Retry-After cooldown per directory run; standard library only.

The SDK still owns retries within one message. This gate only delays the next
request any worker sends after a 429 that named a wait, so concurrent workers
honor one provider cooldown instead of each discovering it separately.
"""

from __future__ import annotations

import asyncio
import math
import random as _random
import time
import weakref
from datetime import timezone
from email.utils import parsedate_to_datetime

MAX_COOLDOWN_SECONDS = 120.0
JITTER_FRACTION = 0.25


def _seconds(raw: str, scale: float) -> float | None:
    try:
        value = float(raw.strip()) * scale
    except ValueError:
        return None
    return value if math.isfinite(value) and value >= 0 else None


def retry_after_seconds(headers, *, wall=time.time) -> float | None:
    """retry-after-ms, then numeric retry-after, then an HTTP-date; None if none is valid."""
    raw = headers.get("retry-after-ms")
    if raw is not None:
        value = _seconds(raw, 0.001)
        if value is not None:
            return value
    raw = headers.get("retry-after")
    if raw is None:
        return None
    value = _seconds(raw, 1.0)
    if value is not None:
        return value
    try:
        when = parsedate_to_datetime(raw)
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        return max(0.0, when.timestamp() - wall())
    except (TypeError, ValueError, IndexError, OverflowError):
        return None


class CooldownGate:
    """A single resume-at time on a monotonic clock, shared by a run's workers.

    A 429 can only move the time later. A wait beyond MAX_COOLDOWN_SECONDS sets
    no cooldown and marks the gate exceeded, for the caller to stop the run.
    Each request takes a ticket (the cooldown generation) when it is sent; 429s
    sent before the same cooldown began join that cooldown, so a burst of
    concurrent rejections is one event.
    """

    def __init__(self, *, clock=time.monotonic, sleep=None, random=_random.random, wall=time.time):
        self._clock = clock
        self._sleep = sleep or asyncio.sleep
        self._random = random
        self._wall = wall
        self.resume_at = -math.inf
        self.generation = 0
        self.exceeded = False
        self._joined: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()
        self._strong_joined: dict = {}

    def ticket(self) -> int:
        return self.generation

    def observe(self, status: int, headers, ticket: int, owner) -> int | None:
        """Record one response; return the cooldown a 429 joined, else None."""
        cooldown = None
        if status == 429:
            delay = retry_after_seconds(headers, wall=self._wall)
            if delay is not None and delay > MAX_COOLDOWN_SECONDS:
                self.exceeded = True
            elif delay is not None:
                self.resume_at = max(self.resume_at, self._clock() + delay)
                cooldown = ticket + 1
                self.generation = max(self.generation, cooldown)
        try:
            self._joined[owner] = cooldown
        except TypeError:
            self._strong_joined[owner] = cooldown
        return cooldown

    def joined(self, owner) -> int | None:
        """The cooldown joined by the owner's latest response, read once."""
        try:
            return self._joined.pop(owner, None)
        except TypeError:
            return self._strong_joined.pop(owner, None)

    async def wait(self) -> None:
        """Return once the cooldown has passed, plus per-waiter jitter."""
        while True:
            remaining = self.resume_at - self._clock()
            if remaining <= 0:
                return
            # Up to a quarter extra, so released workers do not all fire at once.
            await self._sleep(remaining * (1 + JITTER_FRACTION * self._random()))

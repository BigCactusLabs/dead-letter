"""Shared Retry-After cooldown gate for directory runs; stdlib clocks are injected."""

import asyncio
from email.utils import format_datetime
from datetime import datetime, timezone

import pytest

from dead_letter.analysis.providers._cooldown import (
    MAX_COOLDOWN_SECONDS, CooldownGate, retry_after_seconds,
)

WALL = 1_800_000_000.0


class Clock:
    def __init__(self):
        self.now = 500.0
        self.sleeps = []

    def __call__(self):
        return self.now

    async def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


def gate(clock, random=lambda: 0.0):
    return CooldownGate(clock=clock, sleep=clock.sleep, random=random, wall=lambda: WALL)


def http_date(offset):
    return format_datetime(datetime.fromtimestamp(WALL + offset, timezone.utc), usegmt=True)


@pytest.mark.parametrize("headers,expected", [
    ({"retry-after-ms": "1500", "retry-after": "9"}, 1.5),
    ({"retry-after-ms": "bogus", "retry-after": "9"}, 9.0),
    ({"retry-after-ms": "-5", "retry-after": "2.5"}, 2.5),
    ({"retry-after": "2.5"}, 2.5),
    ({"retry-after": " 7 "}, 7.0),
    ({"retry-after": http_date(30)}, 30.0),
    ({"retry-after": http_date(-30)}, 0.0),
    ({"retry-after": "soon"}, None),
    ({"retry-after": "-1"}, None),
    ({"retry-after": "nan"}, None),
    ({"retry-after": "inf"}, None),
    ({"retry-after-ms": "1e400"}, None),
    ({}, None),
])
def test_retry_after_order_ms_then_seconds_then_http_date(headers, expected):
    assert retry_after_seconds(headers, wall=lambda: WALL) == expected


def test_cooldown_only_moves_later_on_the_monotonic_clock():
    clock = Clock()
    cooldown = gate(clock)
    ticket = cooldown.ticket()
    assert cooldown.observe(429, {"retry-after": "10"}, ticket, "a") == 1
    assert cooldown.resume_at == 510.0
    cooldown.observe(429, {"retry-after": "2"}, ticket, "b")
    assert cooldown.resume_at == 510.0  # A shorter, later Retry-After never shortens it.
    clock.now += 5
    cooldown.observe(429, {"retry-after": "20"}, cooldown.ticket(), "c")
    assert cooldown.resume_at == 525.0
    for status, headers in ((200, {"retry-after": "99"}), (503, {"retry-after": "99"}), (429, {})):
        assert cooldown.observe(status, headers, cooldown.ticket(), "d") is None
    assert cooldown.resume_at == 525.0 and not cooldown.exceeded


def test_wait_uses_monotonic_time_and_rechecks_a_later_deadline():
    clock = Clock()
    cooldown = gate(clock)
    asyncio.run(cooldown.wait())
    assert clock.sleeps == []  # No cooldown: no sleep and no jitter.
    cooldown.observe(429, {"retry-after": http_date(4)}, cooldown.ticket(), "a")
    original = clock.sleep

    async def extend_once(seconds):
        await original(seconds)
        if len(clock.sleeps) == 1:
            cooldown.observe(429, {"retry-after": "3"}, cooldown.ticket(), "b")

    cooldown._sleep = extend_once
    asyncio.run(cooldown.wait())
    assert clock.sleeps == [4.0, 3.0] and clock.now == 507.0


@pytest.mark.parametrize("draw", [0.0, 0.5, 0.999999])
def test_release_jitter_stays_within_a_quarter_of_the_wait(draw):
    clock = Clock()
    cooldown = gate(clock, random=lambda: draw)
    cooldown.observe(429, {"retry-after-ms": "8000"}, cooldown.ticket(), "a")
    asyncio.run(cooldown.wait())
    [slept] = clock.sleeps
    assert 8.0 <= slept < 8.0 * 1.25
    assert slept == pytest.approx(8.0 * (1 + 0.25 * draw))


def test_jitter_spreads_concurrent_waiters():
    clock = Clock()
    draws = iter([0.1, 0.9, 0.5])
    cooldown = gate(clock, random=lambda: next(draws))
    cooldown.observe(429, {"retry-after": "4"}, cooldown.ticket(), "a")

    async def sleep(seconds):
        clock.sleeps.append(seconds)
        await asyncio.sleep(0)  # Let every waiter compute its release first.
        clock.now = max(clock.now, 500.0 + seconds)

    cooldown._sleep = sleep

    async def three():
        await asyncio.gather(*(cooldown.wait() for _ in range(3)))

    asyncio.run(three())
    assert sorted(clock.sleeps) == pytest.approx([4.1, 4.5, 4.9])


def test_cap_is_inclusive_and_beyond_it_sets_no_cooldown():
    clock = Clock()
    cooldown = gate(clock)
    assert MAX_COOLDOWN_SECONDS == 120
    assert cooldown.observe(429, {"retry-after": "120"}, cooldown.ticket(), "a") == 1
    assert cooldown.resume_at == 620.0 and not cooldown.exceeded
    assert cooldown.observe(429, {"retry-after": "121"}, cooldown.ticket(), "b") is None
    assert cooldown.exceeded and cooldown.resume_at == 620.0


def test_concurrent_429s_sent_before_one_cooldown_join_it():
    clock = Clock()
    cooldown = gate(clock)
    tickets = [cooldown.ticket() for _ in range(3)]  # Three requests in flight.
    joined = [cooldown.observe(429, {"retry-after": "1"}, ticket, owner)
              for owner, ticket in zip("abc", tickets)]
    assert joined == [1, 1, 1]
    # A request sent after that cooldown began starts the next one.
    assert cooldown.observe(429, {"retry-after": "1"}, cooldown.ticket(), "d") == 2
    assert [cooldown.joined(owner) for owner in "abcd"] == [1, 1, 1, 2]
    assert cooldown.joined("a") is None  # Read once.
    cooldown.observe(503, {}, cooldown.ticket(), "a")
    assert cooldown.joined("a") is None

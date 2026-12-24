"""CPU time that does not depend on the speed of the machine."""

from __future__ import annotations

import re
import statistics
import time
from collections.abc import Callable
from typing import TypeVar

T = TypeVar("T")

# CPU time of _reference_work() on the Apple Silicon Mac the time limits were set on.
# Hosted CI runners need up to about ten times as long for the same tests.
_REFERENCE_SECONDS = 0.0035


def _reference_work() -> int:
    counts: dict[str, int] = {}
    for match in re.finditer(r"([a-z]+)(\d+);", "".join(f"name{n}value{n % 97};" for n in range(8_000))):
        key = match[1] + str(int(match[2]) % 501)
        counts[key] = counts.get(key, 0) + len(match[0])
    return sum(counts.values())


def _cpu_seconds(run: Callable[[], T]) -> tuple[T, float]:
    start = time.process_time()
    result = run()
    return result, time.process_time() - start


def reference_seconds(run: Callable[[], T], repeats: int = 2) -> tuple[T, float]:
    """Return what ``run`` returns and its best CPU time, as if on the reference machine.

    A slower machine is measured with a fixed piece of work before and after each
    repeat, and the time is divided by how much slower it is. A limit on the result
    therefore means the same everywhere. A plain limit in seconds that suits a fast
    machine fails on a slow CI runner. Time spent waiting is not counted.
    """
    speeds = [_cpu_seconds(_reference_work)[1]]
    samples = []
    for _ in range(repeats):
        samples.append(_cpu_seconds(run))
        speeds.append(_cpu_seconds(_reference_work)[1])
    result, seconds = min(samples, key=lambda sample: sample[1])
    return result, seconds / max(1.0, statistics.median(speeds) / _REFERENCE_SECONDS)

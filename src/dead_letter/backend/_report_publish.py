"""Shared collision-safe report publication helpers and recovery status labels."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

from dead_letter.core._pipeline import _open_collision_safe_output
from dead_letter.core.stream_report import StreamingReport

RECOVERY_STATUSES = ("new", "reused", "recovered", "retried")
RECOVERY_INDEX = {name: idx for idx, name in enumerate(RECOVERY_STATUSES)}


def reserve_collision_safe_path(
    root: Path,
    *,
    filename: str = ".dead-letter-report.json",
    reserve_fn: Callable[[Path], tuple[Any, Path]] | None = None,
) -> Path:
    """Reserve a collision-safe placeholder file under ``root`` and return its path.

    Removes the placeholder if closing its handle fails.
    """
    opener = reserve_fn or _open_collision_safe_output
    handle, reserved = opener(root / filename)
    try:
        handle.close()
    except BaseException:
        reserved.unlink(missing_ok=True)
        raise
    return reserved


def publish_collision_safe_report(
    report: StreamingReport,
    root: Path,
    *,
    filename: str = ".dead-letter-report.json",
    reserve_fn: Callable[[Path], tuple[Any, Path]] | None = None,
    **kwargs: Any,
) -> Path:
    """Publish a streaming report under a reserved collision-safe name.

    Removes the placeholder file if closing the handle or finishing fails.
    """
    reserved = reserve_collision_safe_path(root, filename=filename, reserve_fn=reserve_fn)
    try:
        return report.finish(root, filename=reserved.name, **kwargs)
    except BaseException:
        reserved.unlink(missing_ok=True)
        raise

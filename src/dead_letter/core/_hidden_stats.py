"""Hidden-text counters, apart from the CSS and HTML modules that fill them.

Every message needs the counters; only HTML messages need ``hidden_text``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(slots=True)
class HiddenTextStats:
    """Count and reason labels for removed hidden text. Never holds content."""

    count: int = 0
    reasons: set[str] = field(default_factory=set)

    def record(self, reason: str) -> None:
        self.count += 1
        self.reasons.add(reason)

    def as_diagnostics(self) -> dict[str, Any] | None:
        if self.count <= 0:
            return None
        return {"count": self.count, "reasons": sorted(self.reasons)}

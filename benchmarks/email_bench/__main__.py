"""Module execution entry point (`python -m benchmarks.email_bench ...`)."""

from __future__ import annotations

from .cli import main

if __name__ == "__main__":
    raise SystemExit(main())

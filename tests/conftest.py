"""Bounded property tests in CI, with an opt-in longer local profile."""

from __future__ import annotations

import errno
import os
from pathlib import Path

import pytest
from hypothesis import HealthCheck, settings


settings.register_profile("ci", derandomize=True, max_examples=30, deadline=500, print_blob=True)
settings.register_profile(
    "fuzz", max_examples=300, deadline=None, print_blob=True,
    suppress_health_check=(HealthCheck.too_slow,),
)
settings.load_profile(os.environ.get("HYPOTHESIS_PROFILE", "ci"))


@pytest.fixture
def requires_exclusive_rename(tmp_path: Path) -> None:
    """Probe the actual test volume before checking the real rename primitive."""
    from dead_letter.core._rename import NoReplaceRenameUnavailable, rename_noreplace

    source = tmp_path / ".rename-probe-source"
    source.touch()
    try:
        rename_noreplace(source, tmp_path / ".rename-probe-target")
    except NoReplaceRenameUnavailable as exc:
        pytest.skip(str(exc))
    except OSError as exc:
        if exc.errno in {errno.ENOTSUP, errno.EOPNOTSUPP, errno.EINVAL, errno.ENOSYS}:
            pytest.skip(f"test volume has no exclusive rename: {exc}")
        raise

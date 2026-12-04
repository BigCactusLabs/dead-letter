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


_NO_EXCLUSIVE_RENAME_OPT_OUT = "DEAD_LETTER_TESTS_ALLOW_NO_EXCLUSIVE_RENAME"


def check_exclusive_rename(directory: Path) -> None:
    """Fail unless the real rename primitive works on this volume.

    A broken primitive and a volume without the call look alike, so the gate
    skips only when the developer opts out for a temp volume without the call.
    """
    from dead_letter.core._rename import NoReplaceRenameUnavailable, rename_noreplace

    source = directory / ".rename-probe-source"
    source.touch()
    try:
        rename_noreplace(source, directory / ".rename-probe-target")
    except OSError as exc:
        if os.environ.get(_NO_EXCLUSIVE_RENAME_OPT_OUT) != "1":
            code = errno.errorcode.get(exc.errno, "no errno") if exc.errno else "no errno"
            pytest.fail(
                f"exclusive rename failed on the test volume ({code}): {exc}. "
                f"On a temp volume without the call (FAT, exFAT, some network mounts), "
                f"set {_NO_EXCLUSIVE_RENAME_OPT_OUT}=1 to skip these tests.",
                pytrace=False,
            )
        if isinstance(exc, NoReplaceRenameUnavailable):
            pytest.skip(str(exc))
        if exc.errno in {errno.ENOTSUP, errno.EOPNOTSUPP, errno.EINVAL, errno.ENOSYS}:
            pytest.skip(f"test volume has no exclusive rename: {exc}")
        raise


@pytest.fixture
def requires_exclusive_rename(tmp_path: Path) -> None:
    check_exclusive_rename(tmp_path)

from __future__ import annotations

import os
import re
import sys
from collections.abc import Callable
from pathlib import Path

import pytest
from httpx import AsyncClient

# A ~user whose home directory cannot be determined, made so on every OS by
# make_home_indeterminate (Windows would guess a sibling profile directory).
UNKNOWN_USER = "~dead_letter_no_such_user_402"


async def csrf_headers(client: AsyncClient) -> dict[str, str]:
    response = await client.get("/api/session")
    return {"X-Dead-Letter-CSRF": response.json()["csrf_token"]}


def make_home_indeterminate(monkeypatch: pytest.MonkeyPatch, user: str = UNKNOWN_USER) -> None:
    """Make ``user`` (as a first path component) expand to nothing, as an unknown POSIX user does.

    ``Path.expanduser()`` raises RuntimeError when ``os.path.expanduser`` leaves
    the ``~`` in place. On Windows, ntpath instead returns a sibling of the
    current profile for any other user name, so tests that need the error
    patch it rather than rely on the platform.
    """
    real = os.path.expanduser

    def expanduser(path):
        if isinstance(path, str) and re.split(r"[\\/]", path, maxsplit=1)[0] == user:
            return path
        return real(path)

    monkeypatch.setattr(os.path, "expanduser", expanduser)


def report_other_hard_link(monkeypatch: pytest.MonkeyPatch, others: Callable[[], list[Path]]) -> list[str]:
    """Make macOS answer F_GETPATH with another hard link of the open file.

    Opening that link just before the query, as an indexer or virus scanner may,
    is enough. Returns the list of names macOS reports from now on.
    """
    if sys.platform != "darwin":
        pytest.skip("F_GETPATH is macOS-only")
    import fcntl

    real, reported = fcntl.fcntl, []

    def fcntl_after_other_open(fd, cmd, arg=0):
        if cmd != fcntl.F_GETPATH:
            return real(fd, cmd, arg)
        for other in others():
            os.close(os.open(other, os.O_RDONLY))
        answer = real(fd, cmd, arg)
        reported.append(Path(os.fsdecode(answer.split(b"\0", 1)[0])).name)
        return answer

    monkeypatch.setattr(fcntl, "fcntl", fcntl_after_other_open)
    return reported

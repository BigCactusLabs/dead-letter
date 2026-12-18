from __future__ import annotations

import os
import re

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

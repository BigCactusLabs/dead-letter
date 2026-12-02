"""Source reads bound to one descriptor, and the directory admission walk."""

from __future__ import annotations

import errno
import os
from pathlib import Path

from dead_letter.core import _pipeline


def _eml(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "From: Sender <sender@example.com>\n"
        "To: Reader <reader@example.com>\n"
        "Subject: Synthetic\n"
        "Date: Thu, 05 Mar 2026 10:20:00 +0000\n"
        "MIME-Version: 1.0\n"
        "Content-Type: text/plain; charset=utf-8\n"
        "\n"
        f"{body}\n",
        encoding="utf-8",
    )
    return path


class _ListingThatFails:
    """An os.scandir stand-in that yields some entries, then raises OSError."""

    def __init__(self, entries: list[os.DirEntry], fail_after: int) -> None:
        self._entries = iter(entries[:fail_after])
        self.closed = False

    def __iter__(self):
        return self

    def __next__(self) -> os.DirEntry:
        try:
            return next(self._entries)
        except StopIteration:
            raise OSError(errno.EIO, "synthetic listing failure") from None

    def close(self) -> None:
        self.closed = True

    def __enter__(self):
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()


def test_listing_error_midway_keeps_earlier_entries_and_other_directories(
    tmp_path: Path, monkeypatch
) -> None:
    root = (tmp_path / "root").resolve()
    for name in ("top.eml", "broken/a_sub/inner.eml", "broken/b.eml", "broken/c.eml",
                 "broken/d.eml", "other/o.eml"):
        _eml(root / name, name)
    real_scandir = os.scandir
    listings: list[_ListingThatFails] = []

    def scandir(path):
        if Path(path) != root / "broken":
            return real_scandir(path)
        with real_scandir(path) as entries:
            ordered = sorted(entries, key=lambda entry: entry.name)
        listing = _ListingThatFails(ordered, fail_after=2)  # a_sub, then b.eml
        listings.append(listing)
        return listing

    monkeypatch.setattr(os, "scandir", scandir)

    admitted = _pipeline._iter_source_eml_files(root)

    assert [path.relative_to(root).as_posix() for path in admitted] == [
        "broken/a_sub/inner.eml",
        "broken/b.eml",
        "other/o.eml",
        "top.eml",
    ]
    assert len(listings) == 1 and listings[0].closed

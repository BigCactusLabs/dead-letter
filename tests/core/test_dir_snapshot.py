"""Single-walk directory snapshot helpers behind MCP convert_directory (#318)."""

from __future__ import annotations

import os
from pathlib import Path

from dead_letter.core import convert_dir
from dead_letter.core._pipeline import _admit_source_eml_files, _convert_admitted_eml_files, _iter_source_eml_files
from dead_letter.core.types import ConvertOptions


def _write_eml(path: Path, subject: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f"From: a@example.com\nTo: b@example.com\nSubject: {subject}\n"
        "Date: Thu, 05 Mar 2026 10:20:00 +0000\nContent-Type: text/plain\n\nBody\n",
        encoding="utf-8",
    )


class _ScandirCounter:
    """Wrap os.scandir to count directory entries consumed and track closing."""

    def __init__(self, monkeypatch):
        self.iterators: list[_CountingIterator] = []
        real = os.scandir

        def _scandir(path):
            iterator = _CountingIterator(real(path))
            self.iterators.append(iterator)
            return iterator

        monkeypatch.setattr(os, "scandir", _scandir)

    @property
    def consumed(self) -> int:
        return sum(iterator.consumed for iterator in self.iterators)

    @property
    def all_closed(self) -> bool:
        return all(iterator.closed for iterator in self.iterators)


class _CountingIterator:
    def __init__(self, inner):
        self._inner = inner
        self.consumed = 0
        self.closed = False

    def __iter__(self):
        return self

    def __next__(self):
        entry = next(self._inner)
        self.consumed += 1
        return entry

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.close()

    def close(self):
        self.closed = True
        self._inner.close()


def _reference_rglob_admission(source_dir: Path) -> list[Path]:
    """The pre-#318 rglob discovery, kept as the reference for admission rules."""
    files: list[Path] = []
    seen: set[Path] = set()
    for candidate in source_dir.rglob("*"):
        if candidate.suffix.lower() != ".eml" or not candidate.is_file():
            continue
        try:
            resolved = candidate.resolve()
            if not resolved.is_relative_to(source_dir) or resolved in seen:
                continue
        except OSError:
            continue
        seen.add(resolved)
        files.append(candidate)
    return sorted(files)


def test_limit_stops_after_one_file_past_the_cap(monkeypatch, tmp_path: Path):
    for index in range(200):
        _write_eml(tmp_path / f"{index:03d}.eml", f"m{index}")
    counter = _ScandirCounter(monkeypatch)

    files = _admit_source_eml_files(tmp_path.resolve(), limit=10)

    assert len(files) == 11
    # Entries are read lazily: the walk stops consuming the flat directory at
    # the 11th match instead of reading all 200 entries first.
    assert counter.consumed == 11
    assert counter.all_closed


def test_limit_stops_reading_a_nested_directory(monkeypatch, tmp_path: Path):
    for index in range(200):
        _write_eml(tmp_path / "nested" / "deeper" / f"{index:03d}.eml", f"m{index}")
    counter = _ScandirCounter(monkeypatch)

    files = _admit_source_eml_files(tmp_path.resolve(), limit=10)

    assert len(files) == 11
    # One entry each for the two directories, then 11 matches.
    assert counter.consumed == 13
    assert counter.all_closed


def test_admission_rules_match_reference_walk(tmp_path: Path):
    root = tmp_path / "src"
    _write_eml(root / "top.eml", "Top")
    _write_eml(root / "UPPER.EML", "Upper")
    _write_eml(root / ".hidden.eml", "Hidden")
    _write_eml(root / "a" / "b" / "deep.eml", "Deep")
    (root / "notes.txt").write_text("not mail", encoding="utf-8")
    (root / "dir.eml").mkdir()
    _write_eml(root / "dir.eml" / "inner.eml", "Inner")
    outside = tmp_path / "outside"
    _write_eml(outside / "escape.eml", "Escape")
    (root / "escape.eml").symlink_to(outside / "escape.eml")
    (root / "linked-dir").symlink_to(outside, target_is_directory=True)
    (root / "a" / "same-dir-alias.eml").symlink_to(root / "a" / "b" / "deep.eml")
    (root / "dangling.eml").symlink_to(root / "missing.eml")
    resolved_root = root.resolve()

    unlimited = _iter_source_eml_files(resolved_root)
    limited = sorted(_admit_source_eml_files(resolved_root, limit=50))
    reference = _reference_rglob_admission(resolved_root)

    assert limited == unlimited
    assert {p.resolve() for p in unlimited} == {p.resolve() for p in reference}
    names = {p.relative_to(resolved_root).as_posix() for p in unlimited}
    assert {"top.eml", "UPPER.EML", ".hidden.eml", "dir.eml/inner.eml"} <= names
    assert names.isdisjoint({"escape.eml", "dangling.eml", "notes.txt", "dir.eml"})
    assert not any(name.startswith("linked-dir/") for name in names)
    assert len(unlimited) == len(reference) == 5


def test_limit_at_or_under_cap_matches_unlimited_walk(tmp_path: Path):
    for index in range(50):
        _write_eml(tmp_path / f"d{index % 3}" / f"{index:02d}.eml", f"m{index}")
    root = tmp_path.resolve()

    assert sorted(_admit_source_eml_files(root, limit=50)) == _iter_source_eml_files(root)
    assert _iter_source_eml_files(root) == _reference_rglob_admission(root)


def test_limit_not_reached_matches_unlimited_walk(tmp_path: Path):
    for index in range(5):
        _write_eml(tmp_path / "sub" / f"{index}.eml", f"m{index}")
    (tmp_path / "alias.eml").symlink_to(tmp_path / "sub" / "0.eml")
    root = tmp_path.resolve()

    assert sorted(_admit_source_eml_files(root, limit=5)) == _iter_source_eml_files(root)
    assert len(_iter_source_eml_files(root)) == 5


def test_admitted_snapshot_matches_convert_dir_layout(tmp_path: Path):
    source = tmp_path / "src"
    _write_eml(source / "top.eml", "Top")
    _write_eml(source / "clients" / "acme" / "deep.eml", "Deep")
    root = source.resolve()
    options = ConvertOptions(dry_run=True)

    via_dir = convert_dir(root, output=tmp_path / "a", options=options)
    via_snapshot = _convert_admitted_eml_files(
        root, _admit_source_eml_files(root, limit=50), output=tmp_path / "b", options=options
    )

    def layout(results, out):
        return sorted(
            (r.source, r.success, r.output.relative_to(out).as_posix() if r.output else None)
            for r in results
        )

    assert layout(via_snapshot, tmp_path / "b") == layout(via_dir, tmp_path / "a")
    assert not (tmp_path / "a").exists() and not (tmp_path / "b").exists()


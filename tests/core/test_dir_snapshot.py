"""Single-walk directory snapshot helpers behind MCP convert_directory (#318)."""

from __future__ import annotations

from pathlib import Path

from dead_letter.core import convert_dir
from dead_letter.core._pipeline import _convert_admitted_eml_files, _iter_source_eml_files
from dead_letter.core.types import ConvertOptions


def _write_eml(path: Path, subject: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f"From: a@example.com\nTo: b@example.com\nSubject: {subject}\n"
        "Date: Thu, 05 Mar 2026 10:20:00 +0000\nContent-Type: text/plain\n\nBody\n",
        encoding="utf-8",
    )


def test_limit_stops_after_one_file_past_the_cap(monkeypatch, tmp_path: Path):
    for index in range(30):
        _write_eml(tmp_path / f"{index:02d}.eml", f"m{index}")
    real_rglob = Path.rglob
    yielded: list[Path] = []

    def _counting(self, pattern, *args, **kwargs):
        for item in real_rglob(self, pattern, *args, **kwargs):
            yielded.append(item)
            yield item

    monkeypatch.setattr(Path, "rglob", _counting)

    files = _iter_source_eml_files(tmp_path.resolve(), limit=10)

    assert len(files) == 11
    assert files == sorted(files)
    assert len(yielded) == 11


def test_limit_not_reached_matches_unlimited_walk(tmp_path: Path):
    for index in range(5):
        _write_eml(tmp_path / "sub" / f"{index}.eml", f"m{index}")
    (tmp_path / "alias.eml").symlink_to(tmp_path / "sub" / "0.eml")
    root = tmp_path.resolve()

    assert _iter_source_eml_files(root, limit=5) == _iter_source_eml_files(root)
    assert len(_iter_source_eml_files(root)) == 5


def test_admitted_snapshot_matches_convert_dir_layout(tmp_path: Path):
    source = tmp_path / "src"
    _write_eml(source / "top.eml", "Top")
    _write_eml(source / "clients" / "acme" / "deep.eml", "Deep")
    root = source.resolve()
    options = ConvertOptions(dry_run=True)

    via_dir = convert_dir(root, output=tmp_path / "a", options=options)
    via_snapshot = _convert_admitted_eml_files(
        root, _iter_source_eml_files(root), output=tmp_path / "b", options=options
    )

    def layout(results, out):
        return sorted(
            (r.source, r.success, r.output.relative_to(out).as_posix() if r.output else None)
            for r in results
        )

    assert layout(via_snapshot, tmp_path / "b") == layout(via_dir, tmp_path / "a")
    assert not (tmp_path / "a").exists() and not (tmp_path / "b").exists()


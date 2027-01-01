"""``iter_convert_dir``: eager listing, lazy conversion, and files replaced in between."""

from __future__ import annotations

import os
import shutil
from collections.abc import Generator
from pathlib import Path
from typing import Any, cast

import pytest

from dead_letter.core import ConvertOptions, ConvertResult, _pipeline, convert_dir, iter_convert_dir
from dead_letter.core.mime import APPLEDOUBLE_MAGIC


def _eml(path: Path, body: str = "Body") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f"From: a@example.com\nSubject: {path.stem}\nDate: Thu, 05 Mar 2026 10:20:00 +0000\n\n{body}\n",
        encoding="utf-8",
    )
    return path


def _start(*args: Any, **kwargs: Any) -> Generator[ConvertResult, None, None]:
    return cast("Generator[ConvertResult, None, None]", iter_convert_dir(*args, **kwargs))


@pytest.fixture
def root(tmp_path: Path) -> Path:
    directory = tmp_path.resolve() / "mail"
    directory.mkdir()
    return directory


def _symlink(link: Path, target: Path) -> None:
    try:
        link.symlink_to(target, target_is_directory=target.is_dir())
    except OSError:
        pytest.skip("symlinks are unavailable")


def test_bad_directory_raises_at_the_call(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        iter_convert_dir(tmp_path / "missing")
    with pytest.raises(ValueError, match="Expected a directory"):
        iter_convert_dir(_eml(tmp_path / "a.eml"))


def test_empty_directory_yields_nothing(root: Path) -> None:
    assert list(iter_convert_dir(str(root))) == []


def test_files_are_converted_one_at_a_time(root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sources = [_eml(root / f"{name}.eml") for name in "abc"]
    converted: list[str] = []
    original = _pipeline._convert

    def record(path: Path, **kwargs: Any) -> ConvertResult:
        converted.append(path.name)
        return original(path, **kwargs)

    monkeypatch.setattr(_pipeline, "_convert", record)
    out = tmp_path / "out"
    results = _start(root, output=out, options=ConvertOptions(delete_eml=True))
    assert converted == [] and not out.exists()

    first = next(results)
    assert (first.success, first.source, first.output) == (True, sources[0], out / "a.md")
    assert converted == ["a.eml"]
    results.close()

    assert list(results) == []
    assert [source.exists() for source in sources] == [False, True, True]
    assert [path.name for path in out.iterdir()] == ["a.md"]


def test_break_leaves_the_rest_untouched(root: Path, tmp_path: Path) -> None:
    for name in "abc":
        _eml(root / f"{name}.eml")
    for _result in iter_convert_dir(root, output=tmp_path / "out", options=ConvertOptions(delete_eml=True)):
        break
    assert sorted(path.name for path in root.iterdir()) == ["b.eml", "c.eml"]


def test_later_changes_to_the_options_have_no_effect(root: Path, tmp_path: Path) -> None:
    for name in "ab":
        _eml(root / f"{name}.eml")
    options = ConvertOptions()
    results = iter_convert_dir(root, output=tmp_path / "out", options=options)
    next(results)
    options.delete_eml = True
    assert next(results).success
    assert (root / "b.eml").exists()


def test_results_match_convert_dir(root: Path, tmp_path: Path) -> None:
    _eml(root / "z.eml")
    _eml(root / "UPPER.EML")
    _eml(root / "sub" / "deep.eml")
    _eml(root / "sub.md" / "inner.eml")
    _eml(root / "._real.eml")
    (root / "._sidecar.eml").write_bytes(APPLEDOUBLE_MAGIC + b"\x00" * 40)
    (root / "note.txt").write_text("not mail", encoding="utf-8")
    outside = _eml(tmp_path / "outside" / "secret.eml", "SECRET")
    _symlink(root / "escape.eml", outside)
    _symlink(root / "linked", outside.parent)
    _symlink(root / "alias.eml", root / "z.eml")
    _symlink(root / "text.eml", root / "note.txt")

    expected = convert_dir(root, output=tmp_path / "expected")
    actual = list(iter_convert_dir(root, output=tmp_path / "actual"))

    def summary(results: list[ConvertResult], out: Path) -> list[tuple[object, ...]]:
        return [
            (item.source, item.output and item.output.relative_to(out), item.subject, item.success, item.error)
            for item in results
        ]

    assert summary(actual, tmp_path / "actual") == summary(expected, tmp_path / "expected")
    failures = [item for item in actual if not item.success]
    assert [item.source.name for item in failures] == ["text.eml"]
    assert "Expected a .eml, .emlx or .msg file" in (failures[0].error or "")
    names = [item.source.relative_to(root).as_posix() for item in actual]
    assert len(names) == len(set(names)) == 6
    assert "SECRET" not in "".join(
        path.read_text(encoding="utf-8") for path in (tmp_path / "actual").rglob("*.md") if path.is_file()
    )


def test_dry_run_and_default_output(root: Path) -> None:
    _eml(root / "a.eml")
    (dry,) = iter_convert_dir(root, options=ConvertOptions(dry_run=True))
    assert (dry.success, dry.dry_run, dry.output) == (True, True, None)
    (written,) = iter_convert_dir(root)
    assert written.output == root / "a.md"


def test_failed_file_does_not_stop_the_rest(root: Path) -> None:
    for name in "abc":
        _eml(root / f"{name}.eml")
    results = iter_convert_dir(root)
    (root / "b.eml").unlink()
    assert [result.success for result in results] == [True, False, True]


def test_directory_removed_before_the_first_result(root: Path) -> None:
    _eml(root / "a.eml")
    _eml(root / "b.eml")
    results = iter_convert_dir(root)
    shutil.rmtree(root)
    failures = list(results)
    assert [(item.success, item.source.name) for item in failures] == [(False, "a.eml"), (False, "b.eml")]
    assert all("Cannot verify the admitted source file" in (item.error or "") for item in failures)


@pytest.mark.parametrize("delete", [False, True])
@pytest.mark.parametrize("swap", ["outside-link", "other-inode", "in-tree-link", "loop", "directory"])
def test_replaced_file_is_neither_read_nor_deleted(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, swap: str, delete: bool,
) -> None:
    _eml(root / "a.eml")
    victim = _eml(root / "b.eml")
    outside = _eml(tmp_path / "outside" / "secret.eml", "SECRET")
    if victim.stat().st_ino == 0:
        pytest.skip("the filesystem has no inode numbers")
    out = tmp_path / "out"
    results = iter_convert_dir(root, output=out, options=ConvertOptions(delete_eml=delete))
    assert next(results).success

    if swap == "other-inode":
        os.replace(_eml(tmp_path / "staged.eml", "SECRET"), victim)
    else:
        victim.unlink()
        if swap == "directory":
            victim.mkdir()
        else:
            hidden = _eml(root / "hidden.txt", "SECRET")
            _symlink(victim, {"outside-link": outside, "in-tree-link": hidden, "loop": victim}[swap])
    parsed: list[object] = []
    monkeypatch.setattr(_pipeline, "parse_eml_bytes", lambda raw, **_kwargs: parsed.append(raw))

    (result,) = results
    assert (result.success, result.source, result.output) == (False, victim, None)
    assert parsed == []
    assert os.path.lexists(victim) and outside.exists()
    assert [path.name for path in out.iterdir()] == ["a.md"]


def test_swap_after_the_path_check_is_refused(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The opened descriptor decides, not the path that was checked before it."""
    victim = _eml(root / "a.eml")
    replacement = _eml(tmp_path / "staged.eml", "SECRET")
    original = _pipeline._read_source

    def swap_then_read(source: Path, admission: Any = None) -> Any:
        if replacement.exists():
            os.replace(replacement, victim)
        return original(source, admission)

    results = iter_convert_dir(root, output=tmp_path / "out", options=ConvertOptions(delete_eml=True))
    monkeypatch.setattr(_pipeline, "_read_source", swap_then_read)
    (result,) = results
    assert result.success is False
    assert "SECRET" in victim.read_text(encoding="utf-8")
    assert not (tmp_path / "out").exists()


@pytest.fixture
def no_inodes(monkeypatch: pytest.MonkeyPatch) -> None:
    """The listing sees no inode numbers; files opened later have them, as on another mount."""
    original = _pipeline._scan_eml_paths

    def without_inodes(source_dir: Path, *, identities: dict[Path, tuple[int, int]], **kwargs: Any) -> Any:
        retained = original(source_dir, identities=identities, **kwargs)
        identities.update({path: (device, 0) for path, (device, _inode) in identities.items()})
        return retained

    monkeypatch.setattr(_pipeline, "_scan_eml_paths", without_inodes)


def test_files_without_inode_numbers_are_still_converted(root: Path, tmp_path: Path, no_inodes: None) -> None:
    _eml(root / "a.eml")
    victim = _eml(root / "b.eml")
    outside = _eml(tmp_path / "outside" / "secret.eml", "SECRET")
    results = iter_convert_dir(root, output=tmp_path / "out")
    assert next(results).success
    victim.unlink()
    _symlink(victim, outside)
    assert [item.success for item in results] == [False]
    assert outside.exists()


@pytest.mark.parametrize("delete", [False, True])
def test_redirect_inside_the_tree_is_refused_without_inode_numbers(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, no_inodes: None, delete: bool,
) -> None:
    victim = _eml(root / "a.eml")
    other = _eml(root / "b.eml", "SECRET")
    before = other.read_bytes()
    results = iter_convert_dir(root, output=tmp_path / "out", options=ConvertOptions(delete_eml=delete))
    victim.unlink()
    _symlink(victim, other)
    opened: list[Path] = []
    original = _pipeline._read_source

    def record(source: Path, admission: Any = None) -> Any:
        opened.append(source)
        return original(source, admission)

    monkeypatch.setattr(_pipeline, "_read_source", record)
    (first, second) = results
    assert (first.success, first.source, first.output) == (False, victim, None)
    assert second.success == (not delete)  # Without the redirect, only a deletion is refused.
    assert opened == ([] if delete else [other])
    assert other.read_bytes() == before and victim.is_symlink()


def test_deletion_is_refused_before_reading_without_inode_numbers(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, no_inodes: None,
) -> None:
    source = _eml(root / "a.eml")
    dry = iter_convert_dir(root, output=tmp_path / "out", options=ConvertOptions(delete_eml=True, dry_run=True))
    assert [result.success for result in dry] == [True]  # A dry run deletes nothing.

    monkeypatch.setattr(_pipeline, "_read_source", lambda *_args: pytest.fail("the file was read"))
    (result,) = iter_convert_dir(root, output=tmp_path / "out", options=ConvertOptions(delete_eml=True))
    assert (result.success, result.source, result.output) == (False, source, None)
    assert result.error == f"Cannot verify source identity before deletion: {source}"
    assert source.exists() and not (tmp_path / "out").exists()


def test_appledouble_candidates_are_probed_at_the_call(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _eml(root / "a.eml")
    sidecar = root / "._a.eml"
    sidecar.write_bytes(APPLEDOUBLE_MAGIC + b"\x00" * 40)
    probed: list[Path] = []
    original = _pipeline.is_appledouble_sidecar

    def record(path: Path) -> bool:
        probed.append(path)
        return original(path)

    monkeypatch.setattr(_pipeline, "is_appledouble_sidecar", record)
    results = iter_convert_dir(root, options=ConvertOptions(dry_run=True))
    assert probed == [sidecar]
    assert [result.source.name for result in results] == ["a.eml"]

"""Shared path helpers for the CLI, MCP and watch commands."""

from __future__ import annotations

import errno
import os
import sys
from pathlib import Path

import pytest

from dead_letter.backend.filesystem import (
    canonicalize_existing_prefix,
    check_directory_destination,
    expand_user_path,
    path_exists,
    path_is_dir,
    path_is_file,
    path_is_within,
    resolve_user_path,
)

from .helpers import UNKNOWN_USER, make_home_indeterminate


@pytest.fixture
def root(tmp_path: Path) -> Path:
    root = tmp_path.resolve()
    (root / "mail" / "nested").mkdir(parents=True)
    (root / "mail" / "hello.eml").write_text("hello", encoding="utf-8")
    return root


def _symlink(link: Path, target: Path) -> Path:
    try:
        link.symlink_to(target, target_is_directory=target.is_dir())
    except OSError as exc:
        if getattr(exc, "winerror", None) == 1314:
            pytest.skip("creating symlinks requires Windows symlink privileges")
        raise
    return link


# --- path_is_within ---------------------------------------------------------


def test_path_is_within_compares_components_not_prefixes(root: Path) -> None:
    mail = root / "mail"
    assert path_is_within(mail, mail)
    assert path_is_within(mail / "nested" / "deep.eml", mail)
    assert path_is_within(mail / "missing" / "x.eml", mail)
    assert not path_is_within(root, mail)
    assert not path_is_within(root / "mailbox" / "x.eml", mail)
    assert not path_is_within(root / "other", mail)


def test_path_is_within_for_a_root_that_does_not_exist(root: Path) -> None:
    missing = root / "new" / "out"
    assert path_is_within(missing / "a.md", missing)
    assert not path_is_within(root / "new", missing)
    assert not path_is_within(root / "new" / "outer", missing)
    assert not path_is_within(root / "mail", missing)


def test_path_is_within_sees_through_symlinks_on_either_side(root: Path) -> None:
    mail = root / "mail"
    alias = _symlink(root / "alias", mail)
    assert path_is_within(alias, mail)
    assert path_is_within(alias / "nested" / "x.eml", mail)
    assert path_is_within(mail / "nested" / "x.eml", alias)
    # A root that does not exist yet matches through its existing ancestor.
    assert path_is_within(mail / "out" / "x.eml", alias / "out")
    assert not path_is_within(mail / "other" / "x.eml", alias / "out")
    assert not path_is_within(root / "elsewhere", alias)


def test_path_is_within_matches_letter_case_aliases(root: Path) -> None:
    alias = root / "MAIL"
    if not alias.exists():
        pytest.skip("volume has case-sensitive names")
    assert path_is_within(alias / "nested" / "x.eml", root / "mail")
    assert path_is_within(root / "mail" / "nested" / "x.eml", alias)


def test_path_is_within_without_inode_numbers_is_lexical(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    alias = _symlink(root / "alias", root / "mail")
    real_stat = Path.stat

    def no_inode(self: Path, *args, **kwargs) -> os.stat_result:
        values = list(real_stat(self, *args, **kwargs))
        values[1] = 0
        return os.stat_result(values)

    monkeypatch.setattr(Path, "stat", no_inode)
    assert path_is_within(root / "mail" / "x.eml", root / "mail")
    # Every path would share inode 0, so identity must not be used.
    assert not path_is_within(alias / "x.eml", root / "mail")
    assert not path_is_within(root / "other", root / "mail")


def test_path_is_within_without_inode_numbers_folds_ambiguous_names(
    root: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    cabinet = root / "Mail" / "Caf\u00e9"
    cabinet.mkdir(parents=True, exist_ok=True)
    real_stat = Path.stat

    def no_inode(self: Path, *args, **kwargs) -> os.stat_result:
        values = list(real_stat(self, *args, **kwargs))
        values[1] = 0
        return os.stat_result(values)

    monkeypatch.setattr(Path, "stat", no_inode)
    # Nothing can show that these are different directories, so they count as one.
    assert path_is_within(root / "mail" / "cafe\u0301" / "msg.eml", cabinet)
    assert path_is_within(root / "MAIL", root / "Mail")
    assert not path_is_within(root / "mail" / "cafeteria" / "msg.eml", cabinet)
    assert not path_is_within(root / "mail", cabinet)


def test_canonicalize_existing_prefix_keeps_the_missing_tail(root: Path) -> None:
    alias = _symlink(root / "alias", root / "mail")
    assert canonicalize_existing_prefix(alias / "new" / "Out") == root / "mail" / "new" / "Out"
    assert canonicalize_existing_prefix(alias / "hello.eml") == root / "mail" / "hello.eml"
    if (root / "MAIL").exists() and sys.platform == "darwin":
        assert canonicalize_existing_prefix(root / "MAIL" / "new") == root / "mail" / "new"


# --- expand_user_path and resolve_user_path ---------------------------------


def test_expand_user_path_expands_only_a_leading_tilde(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(name, str(root))
    assert expand_user_path("~") == root
    assert expand_user_path("~/mail/hello.eml") == root / "mail" / "hello.eml"
    assert expand_user_path(Path("~") / "mail") == root / "mail"
    assert expand_user_path("mail/~/x") == Path("mail/~/x")
    assert expand_user_path("mail/../x") == Path("mail/../x")


def test_resolve_user_path_is_absolute_and_normalized(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(name, str(root))
    monkeypatch.chdir(root)
    alias = _symlink(root / "alias", root / "mail")
    assert resolve_user_path("mail/nested/../hello.eml") == root / "mail" / "hello.eml"
    assert resolve_user_path("~/missing/x.eml") == root / "missing" / "x.eml"
    assert resolve_user_path(alias / "nested") == root / "mail" / "nested"


@pytest.mark.parametrize("function", [expand_user_path, resolve_user_path])
def test_indeterminate_home_is_a_value_error_naming_the_argument(monkeypatch: pytest.MonkeyPatch, function) -> None:
    make_home_indeterminate(monkeypatch)
    with pytest.raises(ValueError, match="^--output names a home directory that cannot be determined$"):
        function(f"{UNKNOWN_USER}/mail", label="--output")
    with pytest.raises(ValueError, match="^path names a home directory"):
        function(UNKNOWN_USER)


@pytest.mark.parametrize("raw", ["a\0b", "bad\ud800name"])
def test_resolve_user_path_rejects_unusable_text(raw: str) -> None:
    with pytest.raises(ValueError):
        resolve_user_path(raw)


# --- predicates -------------------------------------------------------------


def test_predicates_on_each_kind_of_path(root: Path) -> None:
    kinds = {
        root / "mail": (True, True, False),
        root / "mail" / "hello.eml": (True, False, True),
        root / "missing": (False, False, False),
        root / "mail" / "hello.eml" / "child": (False, False, False),
    }
    for path, expected in kinds.items():
        assert (path_exists(path), path_is_dir(path), path_is_file(path)) == expected, path


def test_predicates_follow_symlinks_and_reject_dangling_ones(root: Path) -> None:
    alias = _symlink(root / "alias", root / "mail")
    dangling = _symlink(root / "dangling", root / "missing")
    assert (path_exists(alias), path_is_dir(alias), path_is_file(alias)) == (True, True, False)
    assert (path_exists(dangling), path_is_dir(dangling), path_is_file(dangling)) == (False, False, False)


# --- check_directory_destination --------------------------------------------


def test_directory_destination_may_exist_or_be_creatable(root: Path) -> None:
    before = sorted(root.rglob("*"))
    check_directory_destination(root / "mail")
    check_directory_destination(root / "new" / "deeper" / "still")
    check_directory_destination(_symlink(root / "alias", root / "mail") / "new")
    assert sorted(root.rglob("*")) == sorted([*before, root / "alias"])  # nothing was created


def test_directory_destination_blocked_by_a_file(root: Path) -> None:
    blocker = root / "mail" / "hello.eml"
    with pytest.raises(FileExistsError) as caught:
        check_directory_destination(blocker)
    assert caught.value.errno == errno.EEXIST
    assert caught.value.filename == str(blocker)
    with pytest.raises(OSError) as nested:
        check_directory_destination(blocker / "out")
    assert not isinstance(nested.value, FileExistsError)


def test_directory_destination_reports_a_symlink_loop(root: Path) -> None:
    loop = _symlink(root / "loop", root / "loop")
    for path in (loop, loop / "out"):
        with pytest.raises(OSError):
            check_directory_destination(path)

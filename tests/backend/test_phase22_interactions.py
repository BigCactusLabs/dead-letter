"""Cross-feature CLI interaction tests for Maildir and Apple Mail .mbox directories."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

from dead_letter.backend import cli

POSTMARK = b"From sender@example.test Thu Jun 11 00:38:38 2020\n"
MESSAGE = b"From: sender@example.test\nSubject: Hello there\n\nBody text\n\n"
EMLX = b"%d\n" % len(MESSAGE) + MESSAGE + b'<?xml version="1.0"?>\n<plist version="1.0"><dict/></plist>\n'
needs_symlinks = pytest.mark.skipif(sys.platform == "win32", reason="needs unprivileged symlinks")


def _json(capsys: pytest.CaptureFixture[str], stream: str = "out") -> dict[str, Any]:
    captured = capsys.readouterr()
    text = captured.out if stream == "out" else captured.err
    return json.loads(text)


def _tree(root: Path) -> list[str]:
    return sorted(p.relative_to(root).as_posix() for p in root.rglob("*"))


def _make_maildir(path: Path) -> Path:
    for sub in ("cur", "new", "tmp"):
        (path / sub).mkdir(parents=True, exist_ok=True)
    return path


def _make_export_package(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    (path / "mbox").write_bytes(POSTMARK + MESSAGE)
    return path


def _make_mail_store(path: Path) -> Path:
    (path / "Messages").mkdir(parents=True, exist_ok=True)
    (path / "Messages" / "1.emlx").write_bytes(EMLX)
    return path


def test_maildir_named_mbox_converts_as_maildir_even_with_emlx_named_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    box = _make_maildir(tmp_path / "export.mbox")
    (box / "cur" / "1700000000.host.emlx").write_bytes(MESSAGE)
    before = _tree(box)

    assert cli.main(["convert", "export.mbox", "--delete-eml", "--json"]) == 1
    assert _json(capsys, "err")["error_code"] == "delete_eml_unsupported"

    assert cli.main(["convert", "export.mbox", "--mbox-bundles", "--json"]) == 1
    assert _json(capsys, "err")["error_code"] == "mbox_options_unsupported"

    assert cli.main(["convert", "export.mbox", "--json"]) == 0
    payload = _json(capsys)
    assert payload["mode"] == "maildir"
    assert payload["summary"] == {"total": 1, "written": 1, "skipped": 0, "errors": 0}
    assert (tmp_path / "export.mbox.markdown" / "hello-there.md").is_file()
    assert _tree(box) == before


def test_maildir_named_mbox_with_input_format_eml_uses_apple_mail_classification(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    # Without .emlx files: classified as plain_directory (EML-only).
    plain_box = _make_maildir(tmp_path / "plain.mbox")
    (plain_box / "cur" / "note.eml").write_bytes(MESSAGE)
    assert cli.main(["convert", "plain.mbox", "--input-format", "eml", "--output", "out-plain", "--json"]) == 0
    payload = _json(capsys)
    assert payload["mode"] == "directory"
    assert payload["summary"] == {"total": 1, "written": 1, "skipped": 0, "errors": 0}

    # With an .emlx file: classified as mail_store, keeping store protections active.
    emlx_box = _make_maildir(tmp_path / "storelike.mbox")
    (emlx_box / "cur" / "1.emlx").write_bytes(EMLX)
    before = _tree(emlx_box)
    assert cli.main(["convert", "storelike.mbox", "--input-format", "eml", "--json"]) == 1
    assert _json(capsys, "err")["error_code"] == "apple_mail_output_required"
    assert cli.main(["convert", "storelike.mbox", "--input-format", "eml", "--delete-eml", "--output", "out-s", "--json"]) == 1
    assert _json(capsys, "err")["error_code"] == "delete_eml_unsupported"
    assert _tree(emlx_box) == before


def test_input_format_with_apple_mail_export_package(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    pkg = _make_export_package(tmp_path / "Work.mbox")
    before = _tree(pkg)

    assert cli.main(["convert", "Work.mbox", "--input-format", "eml", "--json"]) == 1
    assert _json(capsys, "err")["error_code"] == "input_format_unsupported"

    assert cli.main(["convert", "Work.mbox", "--input-format", "maildir", "--json"]) == 1
    assert _json(capsys, "err")["error_code"] == "input_unusable"
    assert _tree(pkg) == before


def test_input_format_with_apple_mail_store_preserves_store_protections(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    store = _make_mail_store(tmp_path / "INBOX.mbox")
    before = _tree(store)

    # --input-format eml must never bypass Apple Mail store protection.
    assert cli.main(["convert", "INBOX.mbox", "--input-format", "eml", "--json"]) == 1
    assert _json(capsys, "err")["error_code"] == "apple_mail_output_required"

    assert cli.main(["convert", "INBOX.mbox", "--input-format", "eml", "--delete-eml", "--output", "out", "--json"]) == 1
    assert _json(capsys, "err")["error_code"] == "delete_eml_unsupported"

    assert cli.main(["convert", "INBOX.mbox", "--input-format", "maildir", "--json"]) == 1
    assert _json(capsys, "err")["error_code"] == "input_unusable"

    # With an external --output, --input-format eml converts safely without modifying the store.
    assert cli.main(["convert", "INBOX.mbox", "--input-format", "eml", "--output", "out", "--json"]) == 0
    payload = _json(capsys)
    assert payload["mode"] == "directory"
    assert payload["summary"] == {"total": 1, "written": 1, "skipped": 0, "errors": 0}
    assert _tree(store) == before


def test_input_format_with_ambiguous_apple_mail_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    both = _make_export_package(tmp_path / "Both.mbox")
    _make_mail_store(both)
    before = _tree(both)

    assert cli.main(["convert", "Both.mbox", "--input-format", "eml", "--json"]) == 1
    assert _json(capsys, "err")["error_code"] == "apple_mail_ambiguous"

    assert cli.main(["convert", "Both.mbox", "--input-format", "maildir", "--json"]) == 1
    assert _json(capsys, "err")["error_code"] == "input_unusable"
    assert _tree(both) == before


@needs_symlinks
def test_symlink_named_mbox_to_maildir_vs_apple_mail_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    box = _make_maildir(tmp_path / "RealMaildir")
    (box / "new" / "1.host").write_bytes(MESSAGE)
    link_md = tmp_path / "LinkMaildir.mbox"
    link_md.symlink_to(box, target_is_directory=True)

    assert cli.main(["convert", "LinkMaildir.mbox", "--output", "out-md", "--json"]) == 0
    assert _json(capsys)["mode"] == "maildir"

    store = _make_mail_store(tmp_path / "RealStore")
    link_st = tmp_path / "LinkStore.mbox"
    link_st.symlink_to(store, target_is_directory=True)

    assert cli.main(["convert", "LinkStore.mbox", "--json"]) == 1
    assert _json(capsys, "err")["error_code"] == "apple_mail_output_required"

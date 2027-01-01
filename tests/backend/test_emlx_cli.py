"""``dead-letter convert`` and ``diagnostics`` on Apple Mail ``.emlx`` files."""

from __future__ import annotations

import io
import json
import sys
from pathlib import Path
from typing import Any

import pytest

from dead_letter.backend import cli
from dead_letter.backend.watch import _EmlFilter
from watchfiles import Change

MESSAGE = b"From: a@example.com\nSubject: Hello there\n\nBody text\n"
PLIST = (
    b'<?xml version="1.0" encoding="UTF-8"?>\n<plist version="1.0"><dict>'
    b"<key>flags</key><integer>1</integer><key>remote-id</key><string>77</string></dict></plist>\n"
)
EMLX = b"%d\n" % len(MESSAGE) + MESSAGE + PLIST
CODE = "delete_partial_emlx_unsupported"
BROKEN = [(MESSAGE, "emlx_invalid_length"), (b"99999\n" + MESSAGE, "emlx_truncated")]


@pytest.fixture
def workdir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path.resolve()
    (root / "mail.emlx").write_bytes(EMLX)
    monkeypatch.chdir(root)
    return root


def _json(capsys: pytest.CaptureFixture[str], stream: str = "out") -> dict[str, Any]:
    captured = capsys.readouterr()
    assert (captured.err if stream == "out" else captured.out) == ""
    return json.loads(getattr(captured, stream))


@pytest.mark.parametrize("argv", [["convert", "mail.emlx"], ["mail.emlx"]])
def test_convert(workdir: Path, capsys: pytest.CaptureFixture[str], argv: list[str]) -> None:
    assert cli.main(argv) == 0
    assert capsys.readouterr().err == ""
    markdown = (workdir / "hello-there.md").read_text(encoding="utf-8")
    assert "source: mail.emlx\n" in markdown and "source_emlx:\n" in markdown and markdown.endswith("\nBody text\n")
    assert (workdir / "mail.emlx").read_bytes() == EMLX


def test_stdout_matches_the_file(workdir: Path, capfdbinary: pytest.CaptureFixture[bytes]) -> None:
    assert cli.main(["convert", "mail.emlx", "--stdout"]) == 0
    captured = capfdbinary.readouterr()
    assert captured.err == b"" and list(workdir.iterdir()) == [workdir / "mail.emlx"]
    assert cli.main(["convert", "mail.emlx"]) == 0
    assert (workdir / "hello-there.md").read_bytes() == captured.out


def test_directory_json_and_report(workdir: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (workdir / "in").mkdir()
    (workdir / "in" / "a.eml").write_bytes(MESSAGE)
    (workdir / "in" / "b.emlx").write_bytes(EMLX)
    (workdir / "in" / "c.emlx").write_bytes(MESSAGE)
    assert cli.main(["convert", "in", "--output", "out", "--json", "--report"]) == 1
    payload = _json(capsys)
    assert payload["summary"] == {"total": 3, "written": 2, "skipped": 0, "errors": 1}
    assert [(item["source"], item.get("error_code")) for item in payload["results"]] == [
        ("a.eml", None), ("b.emlx", None), ("c.emlx", "emlx_invalid_length"),
    ]
    report = json.loads(Path(payload["report_path"]).read_text(encoding="utf-8"))
    assert report["results"][2]["error"]["code"] == "emlx_invalid_length"


def test_delete_eml(workdir: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["convert", "mail.emlx", "--delete-eml", "--json"]) == 0
    assert _json(capsys)["results"][0]["success"] is True
    assert [path.name for path in workdir.iterdir()] == ["hello-there.md"]


@pytest.mark.parametrize("extra", [[], ["--dry-run"], ["--report", "--output", "out"]])
def test_delete_eml_refuses_a_partial_file(workdir: Path, capsys: pytest.CaptureFixture[str], extra: list[str]) -> None:
    (workdir / "mail.emlx").rename(workdir / "1.Partial.emlx")
    argv = ["convert", "1.Partial.emlx", "--delete-eml", *extra]
    assert cli.main([*argv, "--json"]) == 1
    error = _json(capsys, "err")
    assert (error["error_code"], error["stage"]) == (CODE, "convert")
    assert cli.main(argv) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == "--delete-eml is not supported for a .partial.emlx file; the source is always preserved\n"
    assert [path.name for path in workdir.iterdir()] == ["1.Partial.emlx"]


def test_delete_eml_refuses_a_link_to_a_partial_file(workdir: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (workdir / "mail.emlx").rename(workdir / "1.partial.emlx")
    try:
        (workdir / "link.emlx").symlink_to(workdir / "1.partial.emlx")
    except OSError:
        pytest.skip("symlinks are unavailable")
    assert cli.main(["convert", "link.emlx", "--delete-eml", "--json"]) == 1
    assert _json(capsys, "err")["error_code"] == CODE
    assert (workdir / "1.partial.emlx").exists()


def test_directory_delete_keeps_partial_files(workdir: Path, capsys: pytest.CaptureFixture[str]) -> None:
    # Also when the directory itself has such a name.
    source = workdir / "in.partial.emlx"
    source.mkdir()
    for name in ("a.eml", "b.emlx", "c.partial.emlx"):
        (source / name).write_bytes(MESSAGE if name == "a.eml" else EMLX)
    assert cli.main(["convert", source.name, "--output", "out", "--delete-eml", "--json"]) == 1
    payload = _json(capsys)
    assert [item.get("error_code") for item in payload["results"]] == [None, None, CODE]
    assert [path.name for path in source.iterdir()] == ["c.partial.emlx"]


def test_delete_eml_refuses_ambiguous_emlx_framing(workdir: Path, capsys: pytest.CaptureFixture[str]) -> None:
    ambiguous = b"17\nSubject: Test\n\nOKLOST" + PLIST
    (workdir / "mail.emlx").write_bytes(ambiguous)

    assert cli.main(["convert", "mail.emlx", "--delete-eml", "--json"]) == 1
    payload = _json(capsys)
    assert payload["results"] == [
        {"source": "mail.emlx", "output": None, "success": False, "error_code": "delete_ambiguous_emlx_unsupported"},
    ]
    assert (workdir / "mail.emlx").read_bytes() == ambiguous
    assert [path.name for path in workdir.iterdir()] == ["mail.emlx"]

    assert cli.main(["convert", "mail.emlx", "--delete-eml"]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.startswith("mail.emlx: delete_ambiguous_emlx_unsupported: ")
    assert (workdir / "mail.emlx").read_bytes() == ambiguous
    assert [path.name for path in workdir.iterdir()] == ["mail.emlx"]


@pytest.mark.parametrize(("raw", "code"), BROKEN)
def test_format_errors(workdir: Path, capsys: pytest.CaptureFixture[str], raw: bytes, code: str) -> None:
    (workdir / "mail.emlx").write_bytes(raw)
    for argv in (["convert", "mail.emlx"], ["convert", "mail.emlx", "--stdout"], ["diagnostics", "mail.emlx"]):
        assert cli.main(argv) == 1
        captured = capsys.readouterr()
        assert captured.out == ""
        assert captured.err.startswith(f"mail.emlx: {code}: The .emlx file ") and captured.err.count("\n") == 1
    assert cli.main(["convert", "mail.emlx", "--json"]) == 1
    assert _json(capsys)["results"] == [
        {"source": "mail.emlx", "output": None, "success": False, "error_code": code},
    ]
    assert cli.main(["diagnostics", "mail.emlx", "--json"]) == 1
    error = _json(capsys, "err")
    assert (error["error_code"], error["stage"]) == (code, "diagnostics")
    assert ".emlx" in error["hint"]
    assert list(workdir.iterdir()) == [workdir / "mail.emlx"]


@pytest.mark.parametrize(("name", "raw", "state", "codes"), [
    ("mail.emlx", EMLX, "normal", []),
    ("1.partial.emlx", EMLX, "degraded", ["emlx_partial_content_missing"]),
    ("2.emlx", EMLX[:-len(PLIST)], "degraded", ["emlx_metadata_unreadable"]),
])
def test_diagnostics(
    workdir: Path, capsys: pytest.CaptureFixture[str], name: str, raw: bytes, state: str, codes: list[str],
) -> None:
    (workdir / name).write_bytes(raw)
    before = sorted(workdir.iterdir())
    assert cli.main(["diagnostics", name, "--json"]) == 0
    diagnostics = _json(capsys)["diagnostics"]
    assert (diagnostics["state"], [item["code"] for item in diagnostics["warnings"]]) == (state, codes)
    assert cli.main(["diagnostics", name]) == 0
    text = capsys.readouterr().out
    assert f"file: {name}\n" in text and all(code in text for code in codes)
    assert sorted(workdir.iterdir()) == before


def test_stdin_is_not_sniffed(
    workdir: Path, monkeypatch: pytest.MonkeyPatch, capfdbinary: pytest.CaptureFixture[bytes],
) -> None:
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(EMLX)))
    assert cli.main(["convert", "-", "--stdout"]) == 0
    markdown = capfdbinary.readouterr().out
    assert b"source_emlx" not in markdown and b"subject: Hello there" not in markdown


def test_watch_ignores_emlx(workdir: Path) -> None:
    (workdir / "a.eml").write_bytes(MESSAGE)
    selects = _EmlFilter(workdir)
    assert selects(Change.added, str(workdir / "a.eml"))
    assert not selects(Change.added, str(workdir / "mail.emlx"))


def test_help_names_emlx(capsys: pytest.CaptureFixture[str]) -> None:
    for command in ("convert", "diagnostics"):
        with pytest.raises(SystemExit):
            cli.main([command, "--help"])
        assert ".emlx" in capsys.readouterr().out

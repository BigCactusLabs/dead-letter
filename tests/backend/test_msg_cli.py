"""``dead-letter convert`` and ``diagnostics`` on Outlook ``.msg`` files, and the surfaces that refuse them."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from watchfiles import Change

from dead_letter.backend import cli, mcp_server
from dead_letter.backend.watch import _EmlFilter
from dead_letter.core import convert_bytes
from tests.core.test_msg import build_cfb, build_msg

MSG = build_msg()
EML = b"From: a@example.com\nSubject: Eml\n\nBody text\n"
CODE = "delete_msg_unsupported"
BROKEN = [
    (EML, "msg_invalid_format"), (MSG[:700], "msg_truncated"),
    (build_cfb({f"__substg1.0_{n:08X}": b"" for n in range(5000)}), "msg_budget_exceeded"),
]


@pytest.fixture
def workdir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path.resolve()
    (root / "mail.msg").write_bytes(MSG)
    monkeypatch.chdir(root)
    return root


def _json(capsys: pytest.CaptureFixture[str], stream: str = "out") -> dict[str, Any]:
    captured = capsys.readouterr()
    assert (captured.err if stream == "out" else captured.out) == ""
    return json.loads(getattr(captured, stream))


@pytest.mark.parametrize("argv", [["convert", "mail.msg"], ["mail.msg"]])
def test_convert(workdir: Path, capsys: pytest.CaptureFixture[str], argv: list[str]) -> None:
    assert cli.main(argv) == 0
    assert capsys.readouterr().err == ""
    markdown = (workdir / "hello-there.md").read_text(encoding="utf-8")
    assert "source: mail.msg\n" in markdown and "source_msg:\n" in markdown and markdown.endswith("\nBody text\n")
    assert (workdir / "mail.msg").read_bytes() == MSG


def test_stdout_matches_the_file(workdir: Path, capfdbinary: pytest.CaptureFixture[bytes]) -> None:
    assert cli.main(["convert", "mail.msg", "--stdout"]) == 0
    captured = capfdbinary.readouterr()
    assert captured.err == b"" and list(workdir.iterdir()) == [workdir / "mail.msg"]
    assert cli.main(["convert", "mail.msg"]) == 0
    assert (workdir / "hello-there.md").read_bytes() == captured.out


def test_directory_json_and_report(workdir: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (workdir / "in").mkdir()
    for name, raw in (("a.eml", EML), ("b.msg", MSG), ("c.msg", EML)):
        (workdir / "in" / name).write_bytes(raw)
    assert cli.main(["convert", "in", "--output", "out", "--json", "--report"]) == 1
    payload = _json(capsys)
    assert payload["summary"] == {"total": 3, "written": 2, "skipped": 0, "errors": 1}
    assert [(item["source"], item.get("error_code")) for item in payload["results"]] == [
        ("a.eml", None), ("b.msg", None), ("c.msg", "msg_invalid_format"),
    ]
    report = json.loads(Path(payload["report_path"]).read_text(encoding="utf-8"))
    assert report["results"][2]["error"]["code"] == "msg_invalid_format"


@pytest.mark.parametrize("extra", [[], ["--report", "--output", "out"]])
def test_delete_eml_is_refused(workdir: Path, capsys: pytest.CaptureFixture[str], extra: list[str]) -> None:
    argv = ["convert", "mail.msg", "--delete-eml", *extra]
    assert cli.main([*argv, "--json"]) == 1
    error = _json(capsys, "err")
    assert (error["error_code"], error["stage"]) == (CODE, "convert") and "--delete-eml" in error["hint"]
    assert cli.main(argv) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == "--delete-eml is not supported for a .msg file; the source is always preserved\n"
    assert [path.name for path in workdir.iterdir()] == ["mail.msg"]


def test_delete_eml_dry_run_previews(workdir: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["convert", "mail.msg", "--delete-eml", "--dry-run", "--json"]) == 0
    assert _json(capsys)["results"][0]["success"] is True
    assert [path.name for path in workdir.iterdir()] == ["mail.msg"]


def test_directory_delete_keeps_msg_files(workdir: Path, capsys: pytest.CaptureFixture[str]) -> None:
    source = workdir / "in.msg"  # A directory can have such a name too.
    source.mkdir()
    (source / "a.eml").write_bytes(EML)
    (source / "b.msg").write_bytes(MSG)
    assert cli.main(["convert", source.name, "--output", "out", "--delete-eml", "--json"]) == 1
    payload = _json(capsys)
    assert [item.get("error_code") for item in payload["results"]] == [None, CODE]
    assert [path.name for path in source.iterdir()] == ["b.msg"]


@pytest.mark.parametrize(("raw", "code"), BROKEN)
def test_format_errors(workdir: Path, capsys: pytest.CaptureFixture[str], raw: bytes, code: str) -> None:
    (workdir / "mail.msg").write_bytes(raw)
    for argv in (["convert", "mail.msg"], ["convert", "mail.msg", "--stdout"], ["diagnostics", "mail.msg"]):
        assert cli.main(argv) == 1
        captured = capsys.readouterr()
        assert captured.out == ""
        assert captured.err.startswith(f"mail.msg: {code}: The .msg file ") and captured.err.count("\n") == 1
    assert cli.main(["diagnostics", "mail.msg", "--json"]) == 1
    error = _json(capsys, "err")
    assert (error["error_code"], error["stage"]) == (code, "diagnostics") and ".msg" in error["hint"]
    assert list(workdir.iterdir()) == [workdir / "mail.msg"]


@pytest.mark.parametrize(("extra", "rows", "codes"), [
    ({}, [], []),
    ({0x1009: b"damaged"}, [], ["msg_rtf_unreadable"]),
    ({}, [{0x3705: 2, 0x3707: "a.doc"}], ["msg_external_reference_attachment"]),
    ({}, [{0x3705: 6, 0x3701: {"CONTENTS": b"x"}}], ["msg_ole_attachment_skipped"]),
    ({}, [{0x3705: 1, 0x3707: "a.doc"}], ["msg_part_unreadable"]),
])
def test_diagnostics(
    workdir: Path, capsys: pytest.CaptureFixture[str], extra: dict[int, Any], rows: list[dict[int, Any]],
    codes: list[str],
) -> None:
    (workdir / "mail.msg").write_bytes(build_msg(extra, attachments=rows))
    assert cli.main(["diagnostics", "mail.msg", "--json"]) == 0
    diagnostics = _json(capsys)["diagnostics"]
    assert [item["code"] for item in diagnostics["warnings"]] == codes
    assert diagnostics["state"] == ("degraded" if codes else "normal")
    assert cli.main(["diagnostics", "mail.msg"]) == 0
    text = capsys.readouterr().out
    assert "file: mail.msg\n" in text and all(code in text for code in codes)
    assert list(workdir.iterdir()) == [workdir / "mail.msg"]


def test_help_names_msg(capsys: pytest.CaptureFixture[str]) -> None:
    for command in ("convert", "diagnostics"):
        with pytest.raises(SystemExit):
            cli.main([command, "--help"])
        assert ".msg" in capsys.readouterr().out


def test_watch_ignores_msg(workdir: Path) -> None:
    (workdir / "a.eml").write_bytes(EML)
    selects = _EmlFilter(workdir)
    assert selects(Change.added, str(workdir / "a.eml"))
    assert not selects(Change.added, str(workdir / "mail.msg"))


def test_in_memory_conversion_does_not_recognize_msg() -> None:
    output = convert_bytes(MSG, source_name="mail.msg")
    assert "source_msg" not in (output.markdown or "") and output.metadata["subject"] != "Hello there"


@pytest.mark.parametrize("linked", [False, True])
def test_mcp_tools_refuse_msg(workdir: Path, linked: bool) -> None:
    source = workdir / "mail.msg"
    if linked:
        source = workdir / "link.eml"
        try:
            source.symlink_to(workdir / "mail.msg")
        except OSError:
            pytest.skip("symlinks are unavailable")
    before = sorted(workdir.iterdir())
    for call in (
        lambda: mcp_server.convert_eml(str(source)),
        lambda: mcp_server.get_diagnostics(eml_path=str(source)),
        lambda: mcp_server.convert_eml_to_bundle(str(source), bundle_root=str(workdir / "out")),
    ):
        try:
            text = str(call())
        except Exception as exc:
            text = str(exc)
        assert "Hello there" not in text and "Body text" not in text and ".eml" in text
    assert sorted(workdir.iterdir()) == before

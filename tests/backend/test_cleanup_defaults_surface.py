"""One set of cleanup defaults for ``convert``, ``watch``, ``diagnostics`` and MCP; HTML recovery stays apart."""

from __future__ import annotations

import base64
import json
from email.message import EmailMessage
from pathlib import Path

import pytest

from dead_letter.backend import cli, mcp_server, watch_cli
from dead_letter.core import ConvertOptions

PNG = b"\x89PNG\r\n\x1a\n" + bytes(24)
DATA_URI = "data:image/png;base64," + base64.b64encode(PNG).decode()
COMMANDS = {
    "convert": ["convert", "mail.eml"],
    "watch": ["watch", "inbox", "--output", "notes"],
    "diagnostics": ["diagnostics", "mail.eml"],
}
STRIP_FLAGS = (
    "strip_signatures", "strip_tracking_pixels", "strip_signature_images", "strip_hidden_text",
    "strip_disclaimers", "strip_quoted_headers",
)
OTHER_FLAGS = ("embed_inline_images", "include_all_headers", "include_raw_html", "no_calendar_summary")
# Written out, so that a change of the shared table cannot change the expectation.
EXPECTED = {
    None: ((True, True, True, True, False, False), (False, False, False, False)),
    "default": ((True, True, True, True, False, False), (False, False, False, False)),
    "clean": ((True, True, True, True, True, True), (False, False, False, False)),
    "verbose": ((False, False, False, False, False, False), (False, True, True, False)),
    "raw": ((False, False, False, False, False, False), (False, False, False, False)),
}


def _flags(options: ConvertOptions) -> tuple[tuple[bool, ...], tuple[bool, ...]]:
    return (
        tuple(getattr(options, name) for name in STRIP_FLAGS),
        tuple(getattr(options, name) for name in OTHER_FLAGS),
    )


def _recovery(options: ConvertOptions) -> tuple[bool, bool]:
    return options.allow_fallback_on_html_error, options.allow_html_repair_on_panic


def _parsed(command: str, *extra: str) -> ConvertOptions:
    return cli._content_options(cli.build_parser().parse_args([*COMMANDS[command], *extra]))


@pytest.mark.parametrize("command", COMMANDS)
@pytest.mark.parametrize("preset", EXPECTED)
def test_cli_cleanup_and_recovery(command: str, preset: str | None) -> None:
    options = _parsed(command, *([] if preset is None else ["--preset", preset]))
    assert _flags(options) == EXPECTED[preset]
    assert _recovery(options) == (False, False)
    recovering = _parsed(command, "--allow-fallback-on-html-error", "--allow-html-repair-on-panic")
    assert _flags(recovering) == EXPECTED[None] and _recovery(recovering) == (True, True)


@pytest.mark.parametrize("preset", [name for name in EXPECTED if name])
def test_python_and_mcp_share_cleanup_and_differ_in_recovery(preset: str) -> None:
    python, mcp = ConvertOptions.from_preset(preset), mcp_server._resolve_options(preset)
    assert _flags(python) == _flags(mcp) == EXPECTED[preset]
    assert _recovery(python) == (False, False)
    assert _recovery(mcp) == (True, True)


def test_omitted_presets_agree_everywhere() -> None:
    assert _flags(ConvertOptions()) == _flags(mcp_server._resolve_options()) == EXPECTED[None]
    for command in COMMANDS:
        assert _parsed(command) == ConvertOptions() == ConvertOptions.from_preset("default")


@pytest.mark.parametrize("command", COMMANDS)
def test_documented_migration_keeps_hidden_text_stripping(command: str) -> None:
    options = _parsed(command, "--no-strip-signatures", "--no-strip-tracking-pixels", "--no-strip-signature-images")
    assert _flags(options) == ((False, False, False, True, False, False), (False, False, False, False))
    # The warning in the docs: this one drops the hidden-text defence too.
    assert _parsed(command, "--preset", "raw").strip_hidden_text is False


def _signed_mail(path: Path) -> bytes:
    message = EmailMessage()
    message["From"] = "sender@example.com"
    message["Subject"] = "note"
    message.set_content(
        '<p>Hello.</p><div class="gmail_signature">Ann<img src="cid:sig@x"></div>', subtype="html",
    )
    message.add_related(PNG, "image", "png", cid="<sig@x>", filename="sig.png", disposition="inline")
    path.write_bytes(bytes(message))
    return bytes(message)


def test_convert_delete_eml_embeds_the_signature_image(tmp_path: Path) -> None:
    source = tmp_path / "mail.eml"
    _signed_mail(source)
    argv = ["convert", str(source), "--output", str(tmp_path / "out.md"), "--embed-inline-images"]
    assert cli.main([*argv, "--delete-eml"]) == 0
    assert not source.exists()
    assert DATA_URI in (tmp_path / "out.md").read_text(encoding="utf-8")


def test_dry_run_delete_eml_previews_embedding_and_keeps_the_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = tmp_path / "mail.eml"
    raw = _signed_mail(source)
    results = []
    real = cli.core_convert

    def spy(path: Path, **kwargs):
        results.append(real(path, **kwargs))
        return results[-1]

    monkeypatch.setattr(cli, "core_convert", spy)
    argv = ["convert", str(source), "--output", str(tmp_path / "out"), "--dry-run", "--delete-eml", "--report"]
    assert cli.main([*argv, "--embed-inline-images"]) == 0
    assert cli.main(argv) == 0

    assert [result.attachments for result in results] == [["sig.png"], []]
    assert source.read_bytes() == raw
    assert [path.name for path in (tmp_path / "out").iterdir()] == [".dead-letter-report.json"]
    report = json.loads((tmp_path / "out" / ".dead-letter-report.json").read_text(encoding="utf-8"))
    assert report["options"]["dry_run"] is True and report["options"]["delete_eml"] is False


@pytest.mark.parametrize("dry_run", [False, True])
def test_watch_passes_delete_eml_to_core(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, dry_run: bool) -> None:
    (tmp_path / "in").mkdir()
    seen: list[ConvertOptions] = []

    async def session(**kwargs) -> int:
        seen.append(kwargs["options"])
        return 0

    monkeypatch.setattr(watch_cli, "_run_watch_session", session)
    argv = ["watch", str(tmp_path / "in"), "--output", str(tmp_path / "out"), "--delete-eml", "--embed-inline-images"]
    assert cli.main([*argv, *(["--dry-run"] if dry_run else [])]) == 0
    (options,) = seen
    assert (options.delete_eml, options.dry_run, options.embed_inline_images) == (True, dry_run, True)

    source = tmp_path / "in" / "mail.eml"
    raw = _signed_mail(source)
    result = watch_cli._convert_flat(
        source, input_root=tmp_path / "in", output_root=tmp_path / "out", options=options,
    )
    assert result.success, result.error
    assert result.attachments == ["sig.png"]
    if dry_run:
        assert source.read_bytes() == raw and result.output is None
    else:
        assert not source.exists()
        assert DATA_URI in result.output.read_text(encoding="utf-8")

from __future__ import annotations

import argparse

import pytest

from dead_letter.backend import cli

COMMANDS = {
    "convert": ["convert", "mail.eml"],
    "watch": ["watch", "inbox", "--output", "notes"],
}


def _options(command: str, *extra: str):
    args: argparse.Namespace = cli.build_parser().parse_args([*COMMANDS[command], *extra])
    return cli._to_core_options(args) if command == "convert" else cli._content_options(args)


@pytest.mark.parametrize("command", COMMANDS)
def test_cli_strip_hidden_text_default_true(command: str) -> None:
    assert _options(command).strip_hidden_text is True


@pytest.mark.parametrize("command", COMMANDS)
def test_cli_no_strip_hidden_text(command: str) -> None:
    assert _options(command, "--no-strip-hidden-text").strip_hidden_text is False
    assert _options(command, "--strip-hidden-text").strip_hidden_text is True


@pytest.mark.parametrize(("preset", "expected"), [
    ("default", True), ("clean", True), ("verbose", False), ("raw", False),
])
@pytest.mark.parametrize("command", COMMANDS)
def test_cli_preset_sets_strip_hidden_text_unless_overridden(command: str, preset: str, expected: bool) -> None:
    assert _options(command, "--preset", preset).strip_hidden_text is expected
    override = "--no-strip-hidden-text" if expected else "--strip-hidden-text"
    assert _options(command, "--preset", preset, override).strip_hidden_text is not expected


@pytest.mark.parametrize("extra", [
    [], ["--preset", "clean"], ["--preset", "raw", "--strip-hidden-text"],
    ["--no-strip-signatures", "--strip-disclaimers", "--include-all-headers"],
    ["--thread-mode", "structured", "--thread-order", "latest-first", "--no-calendar-summary"],
    ["--allow-fallback-on-html-error", "--allow-html-repair-on-panic", "--embed-inline-images"],
])
def test_watch_resolves_content_options_like_convert(extra: list[str]) -> None:
    assert _options("watch", *extra) == _options("convert", *extra)

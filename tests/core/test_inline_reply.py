"""Plain-text inline replies must not be attributed to the quoted sender."""

from email.message import EmailMessage
from pathlib import Path

import pytest

from dead_letter.core import convert
from dead_letter.core.types import ConvertOptions


def _render(tmp_path: Path, message_text: str, mode: str) -> str:
    source = tmp_path / "inline.eml"
    output = tmp_path / "inline.md"
    message = EmailMessage()
    message["From"] = "sender@example.test"
    message["Subject"] = "Inline replies"
    message.set_content(message_text)
    source.write_bytes(bytes(message))
    result = convert(source, output=output, options=ConvertOptions(thread_mode=mode))
    assert result.success, result.error
    return output.read_text().split("---\n", 2)[2].strip()


@pytest.mark.parametrize("intro", ["Answers inline below:\n\n", ""])
@pytest.mark.parametrize("mode", ["structured", "latest"])
def test_plain_inline_replies_preserve_ownership(tmp_path, intro, mode):
    body = _render(tmp_path, intro + (
        "On Mon, Mar 2, 2026 at 9:30 AM Alice <alice@example.test> wrote:\n"
        "> Should we drain the pool first?\n\n"
        "Yes, drain one zone at a time.\n\n"
        "> What surge maximum should we set?\n"
        ">> Is the rollout urgent?\n\n"
        "Keep the maximum at two."
    ), mode)

    if mode == "latest":
        assert body == (intro + "Yes, drain one zone at a time.\n\nKeep the maximum at two.").strip()
    else:
        assert "From Alice" in body
        assert (
            body.index("> Should we drain the pool first?")
            < body.index("\nYes, drain one zone at a time.")
            < body.index("> What surge maximum should we set?")
            < body.index("\nKeep the maximum at two.")
        )
        assert ">> Is the rollout urgent?" in body
        assert "> Yes, drain" not in body
        assert "> Keep the maximum" not in body

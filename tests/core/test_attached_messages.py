"""Attached messages (message/rfc822 parts) render as delimited sections (#340)."""

from __future__ import annotations

import base64
from email.message import EmailMessage
from pathlib import Path

from dead_letter.core._pipeline import _build_rendered_markdown
from dead_letter.core.mime import MAX_EMBEDDED_MESSAGE_DEPTH, MAX_EMBEDDED_MESSAGES, parse_eml
from dead_letter.core.types import ConvertOptions


def _message(subject: str, sender: str, body: str, html: str | None = None) -> EmailMessage:
    message = EmailMessage()
    message["Subject"] = subject
    message["From"] = sender
    message["To"] = "legal@northwind.example"
    message["Date"] = "Mon, 02 Mar 2026 10:00:00 +0000"
    message.set_content(body)
    if html is not None:
        message.add_alternative(html, subtype="html")
    return message


def _render(tmp_path: Path, message: EmailMessage | bytes, **options: object) -> tuple[str, list[str], dict | None]:
    source = tmp_path / "outer.eml"
    source.write_bytes(message if isinstance(message, bytes) else message.as_bytes())
    result, _parsed, rendered, diagnostics = _build_rendered_markdown(source, ConvertOptions(**options))
    assert result.success
    return rendered.body, list(rendered.front_matter["attachments"]), diagnostics


def test_attached_message_follows_the_outer_body_in_both_thread_modes(tmp_path: Path) -> None:
    inner = _message("Change order 7 signed", "Victor Hale <victor@contractor.example>", "Change order adds two days.\n")
    outer = _message("Fwd: Change order 7 signed", "Dana <dana@northwind.example>", "Forwarding as an attached message.\n")
    outer.add_attachment(inner)

    for mode in ("latest", "structured"):
        body, attachments, _ = _render(tmp_path, outer, thread_mode=mode)
        assert body == (
            "Forwarding as an attached message.\n\n"
            "## Attached message from Victor Hale victor@contractor.example"
            " (2026-03-02T10:00:00+00:00) — Change order 7 signed\n\n"
            "Change order adds two days."
        )
        assert attachments == ["change-order-7-signed.eml"]


def test_attached_message_gets_the_outer_message_safety_passes(tmp_path: Path) -> None:
    inner = _message(
        "Quote <img src=x onerror=alert(1)>",
        "Rita <rita@venue.example>",
        "plain alternative\n",
        html=(
            '<p>Visible inner text<span style="display:none">HIDDEN_INNER_PAYLOAD</span></p>'
            "<script>alert(1)</script>"
        ),
    )
    outer = _message("Fwd: quote", "Dana <dana@northwind.example>", "See attached.\n")
    outer.add_attachment(inner)

    body, _, diagnostics = _render(tmp_path, outer)

    assert "Visible inner text" in body
    assert "HIDDEN_INNER_PAYLOAD" not in body
    assert "alert(1)</script>" not in body
    assert "<img" not in body
    assert "&lt;img src=x onerror=alert(1)&gt;" in body
    assert diagnostics is not None
    assert diagnostics["stripped_hidden_text"] == {"count": 1, "reasons": ["css_display_none"]}

    kept, _, _ = _render(tmp_path, outer, strip_hidden_text=False)
    assert "HIDDEN_INNER_PAYLOAD" in kept


def test_plain_text_attached_message_is_escaped(tmp_path: Path) -> None:
    inner = _message("Note", "Sam <sam@example.com>", "<script>alert(1)</script>\n## Not a heading from HTML\n")
    outer = _message("Fwd: note", "Dana <dana@northwind.example>", "Outer.\n")
    outer.add_attachment(inner)

    body, _, _ = _render(tmp_path, outer)

    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in body
    assert "<script>" not in body


def test_attached_message_without_a_sender_uses_the_fallback_heading(tmp_path: Path) -> None:
    inner = EmailMessage()
    inner.set_content("Body without headers.\n")
    outer = _message("Fwd", "Dana <dana@northwind.example>", "Outer.\n")
    outer.add_attachment(inner)

    body, attachments, _ = _render(tmp_path, outer)

    assert body == "Outer.\n\n## Attached message\n\nBody without headers."
    assert attachments == ["forwarded-message.eml"]


def test_nested_attached_messages_stop_at_the_depth_bound(tmp_path: Path) -> None:
    levels = MAX_EMBEDDED_MESSAGE_DEPTH + 2
    message = _message(f"Level {levels}", "Deep <deep@example.com>", f"TEXT_LEVEL_{levels}\n")
    for level in range(levels - 1, 0, -1):
        parent = _message(f"Level {level}", "Deep <deep@example.com>", f"TEXT_LEVEL_{level}\n")
        parent.add_attachment(message)
        message = parent
    outer = _message("Fwd: chain", "Dana <dana@northwind.example>", "Outer.\n")
    outer.add_attachment(message)

    body, attachments, _ = _render(tmp_path, outer)

    positions = [body.index(f"TEXT_LEVEL_{level}") for level in range(1, MAX_EMBEDDED_MESSAGE_DEPTH + 1)]
    assert positions == sorted(positions)
    assert f"TEXT_LEVEL_{MAX_EMBEDDED_MESSAGE_DEPTH + 1}" not in body
    assert body.count("## Attached message from") == MAX_EMBEDDED_MESSAGE_DEPTH
    assert attachments == ["level-1.eml"]


def test_attached_messages_past_the_count_bound_stay_attachments_only(tmp_path: Path) -> None:
    total = MAX_EMBEDDED_MESSAGES + 3
    outer = _message("Fwd: many", "Dana <dana@northwind.example>", "Outer.\n")
    for index in range(total):
        outer.add_attachment(_message(f"Item {index}", "Sam <sam@example.com>", f"ITEM_TEXT_{index}_END\n"))

    body, attachments, _ = _render(tmp_path, outer)

    assert body.count("## Attached message from") == MAX_EMBEDDED_MESSAGES
    assert f"ITEM_TEXT_{MAX_EMBEDDED_MESSAGES - 1}_END" in body
    assert f"ITEM_TEXT_{MAX_EMBEDDED_MESSAGES}_END" not in body
    assert len(attachments) == total


def test_base64_encoded_and_digest_attached_messages_render(tmp_path: Path) -> None:
    inner = _message("Encoded", "Enc <enc@example.com>", "ENCODED_INNER_TEXT\n").as_bytes()
    encoded = (
        b"From: dana@northwind.example\r\nSubject: Fwd\r\nMIME-Version: 1.0\r\n"
        b'Content-Type: multipart/mixed; boundary="b"\r\n\r\n'
        b"--b\r\nContent-Type: text/plain\r\n\r\nOuter.\r\n"
        b"--b\r\nContent-Type: message/rfc822\r\nContent-Transfer-Encoding: base64\r\n\r\n"
        + base64.encodebytes(inner).replace(b"\n", b"\r\n")
        + b"--b--\r\n"
    )
    body, _, _ = _render(tmp_path, encoded)
    assert body.startswith("Outer.\n\n## Attached message from Enc enc@example.com")
    assert "ENCODED_INNER_TEXT" in body

    first = _message("Digest one", "One <one@example.com>", "DIGEST_ONE\n").as_bytes()
    second = _message("Digest two", "Two <two@example.com>", "DIGEST_TWO\n").as_bytes()
    digest = (
        b"From: list@example.com\r\nSubject: Digest\r\nMIME-Version: 1.0\r\n"
        b'Content-Type: multipart/mixed; boundary="o"\r\n\r\n'
        b"--o\r\nContent-Type: text/plain\r\n\r\nDigest cover.\r\n"
        b'--o\r\nContent-Type: multipart/digest; boundary="d"\r\n\r\n'
        b"--d\r\n\r\n" + first + b"\r\n--d\r\n\r\n" + second + b"\r\n--d--\r\n--o--\r\n"
    )
    body, _, _ = _render(tmp_path, digest)
    assert body.startswith("Digest cover.")
    assert body.index("DIGEST_ONE") < body.index("DIGEST_TWO")
    assert body.count("## Attached message from") == 2


def test_parse_eml_exposes_embedded_messages_without_payloads(tmp_path: Path) -> None:
    inner = _message("Inner", "Sam <sam@example.com>", "inner text\n")
    inner.add_attachment(b"%PDF-1.4", maintype="application", subtype="pdf", filename="spec.pdf")
    outer = _message("Fwd", "Dana <dana@northwind.example>", "Outer.\n")
    outer.add_attachment(inner)
    source = tmp_path / "outer.eml"
    source.write_bytes(outer.as_bytes())

    parsed = parse_eml(source)

    (embedded,) = parsed.embedded_messages
    assert embedded.subject == "Inner"
    assert embedded.attachments == ["spec.pdf"]
    assert embedded.attachment_parts == []
    # Unchanged: the outer message already lists the attached message's own attachments.
    assert parsed.attachments == ["inner.eml", "spec.pdf"]

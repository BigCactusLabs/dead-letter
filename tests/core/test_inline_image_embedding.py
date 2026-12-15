"""Inline images embedded as data URIs carry only decoded, re-encoded bytes."""

from __future__ import annotations

import base64
import re
from pathlib import Path

import pytest
from markdown_it import MarkdownIt

from dead_letter.core import ConvertOptions, convert
from dead_letter.core.attachments import collect_inline_cid_data_uris

_TAGS = "".join(chr(0xE0000 + ord(c)) for c in "HIDDEN")
_CANONICAL_URI_RE = re.compile(
    r"data:[!#$%&'*+\-.^_`{|}~0-9a-z]+/[!#$%&'*+\-.^_`{|}~0-9a-z]+;base64,"
    r"(?:[A-Za-z0-9+/]{4})*(?:[A-Za-z0-9+/]{2}==|[A-Za-z0-9+/]{3}=)?"
)


def _convert_related(
    tmp_path: Path, payload: str, *, content_type: str = "image/png"
) -> str:
    source = tmp_path / "m.eml"
    source.write_bytes(
        (
            "From: alice@example.com\r\nSubject: test\r\nMIME-Version: 1.0\r\n"
            'Content-Type: multipart/related; boundary="R"\r\n\r\n'
            "--R\r\nContent-Type: text/html; charset=utf-8\r\n\r\n"
            '<p>Look</p><img alt="pic" src="cid:pic@x">\r\n'
            f"--R\r\nContent-Type: {content_type}; charset=utf-8\r\nContent-ID: <pic@x>\r\n"
            'Content-Disposition: inline; filename="pic.png"\r\nContent-Transfer-Encoding: base64\r\n\r\n'
            f"{payload}\r\n--R--\r\n"
        ).encode("utf-8")
    )
    result = convert(
        source,
        output=tmp_path / "m.md",
        options=ConvertOptions(embed_inline_images=True),
    )
    assert result.success, result.error
    return Path(result.output).read_text(encoding="utf-8")


def _live_tokens(markdown: str) -> list[str]:
    md = MarkdownIt("commonmark")
    md.validateLink = lambda _url: True
    found = []
    stack = list(md.parse(markdown))
    while stack:
        token = stack.pop()
        if token.type in {"html_block", "html_inline", "link_open"}:
            found.append(token.type)
        stack.extend(token.children or [])
    return found


@pytest.mark.parametrize(
    "payload",
    [
        "iVBORw0KGgo=)<img/src=x/onerror=alert(1)>[click](javascript:alert(2))" + _TAGS,
        "iVBORw0KGgo=)<img/src=x/onerror=alert(1)>[click](javascript:alert(2))",
    ],
)
def test_text_after_inline_image_padding_never_reaches_the_markdown(tmp_path: Path, payload: str) -> None:
    markdown = _convert_related(tmp_path, payload)

    # The bytes before the padding are what a bundle would write; they are
    # embedded re-encoded, and nothing after the padding is copied.
    assert markdown.strip().splitlines()[-1] == "![pic](data:image/png;base64,iVBORw0KGgo=)"
    assert "onerror" not in markdown and "javascript" not in markdown
    assert not any(0xE0000 <= ord(c) <= 0xE007F for c in markdown)
    assert _live_tokens(markdown) == []


@pytest.mark.parametrize("payload", ["A", "A)<!>", "===="])
def test_undecodable_inline_image_is_not_embedded(tmp_path: Path, payload: str) -> None:
    markdown = _convert_related(tmp_path, payload)

    assert markdown.strip().splitlines()[-1] == "![pic](cid:pic@x)"
    assert "data:" not in markdown
    assert _live_tokens(markdown) == []


def test_inline_image_uri_is_reencoded_from_decoded_bytes(tmp_path: Path) -> None:
    # Decoders skip characters outside the base64 alphabet; the URI must not.
    markdown = _convert_related(tmp_path, "iVBO<>)Rw0K\r\n  Ggo=")

    assert (
        markdown.strip().splitlines()[-1]
        == "![pic](data:image/png;base64,iVBORw0KGgo=)"
    )
    assert _live_tokens(markdown) == []


@pytest.mark.parametrize(
    "content_type",
    [
        "image/png",
        "IMAGE/PNG",
        "image/svg+xml",
        "application/x-thing.v1",
        "image/x-icon~1",
    ],
)
def test_token_media_types_are_embedded_without_parameters(content_type: str) -> None:
    uris = collect_inline_cid_data_uris(
        [
            {
                "content-id": "<a@x>",
                "mail_content_type": content_type,
                "content_transfer_encoding": "base64",
                "payload": "TE9H\nTw==",
            }
        ]
    )

    assert uris == {"a@x": f"data:{content_type.lower()};base64,TE9HTw=="}


@pytest.mark.parametrize(
    "content_type",
    [
        "image/png; name=a.png",
        "image/png)",
        "image/png)<img src=x onerror=1>",
        "image/png(cid:b)",
        "image/<svg>",
        "image",
        "image/",
        "/png",
        "image/png/x",
        "image/pn g",
        "image/p\u00e9ng",
        "image/png\x00",
        '"image/png"',
        "image/[png]",
        "",
    ],
)
def test_media_types_outside_the_token_grammar_are_not_embedded(
    content_type: str,
) -> None:
    uris = collect_inline_cid_data_uris(
        [
            {
                "content-id": "<a@x>",
                "mail_content_type": content_type,
                "content_transfer_encoding": "base64",
                "payload": "TE9HTw==",
            }
        ]
    )

    assert uris == {}


@pytest.mark.parametrize(
    ("payload", "decoded"),
    [
        ("TE9HTw==", b"LOGO"),
        ("TE9H\r\nTw==", b"LOGO"),
        # Missing padding is recovered, as for the attachment a bundle writes.
        ("TE9HTw", b"LOGO"),
        ("T E 9 H T w = =", b"LOGO"),
        ("TE9H*Tw==)", b"LOGO"),
        # Text after the padding is dropped, never copied.
        ("TE9HTw==)<img src=x onerror=1>", b"LOGO"),
        ("AAAA", b"\x00\x00\x00"),
        ("/+/+", b"\xff\xef\xfe"),
        ("_-_-", b""),
        ("A", b""),
        ("", b""),
    ],
)
def test_every_embedded_uri_is_canonical_base64_of_the_decoded_bytes(
    payload: str, decoded: bytes
) -> None:
    part = {
        "content-id": "<a@x>",
        "mail_content_type": "image/png",
        "content_transfer_encoding": "base64",
        "payload": payload,
    }

    uris = collect_inline_cid_data_uris([part])

    if not decoded:
        assert uris == {}
        return
    assert uris == {
        "a@x": "data:image/png;base64," + base64.b64encode(decoded).decode("ascii")
    }
    assert _CANONICAL_URI_RE.fullmatch(uris["a@x"])

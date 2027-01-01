"""MarkItDown plugin, against a double of the markitdown 0.1.10 plugin and converter contract."""

from __future__ import annotations

import importlib
import io
import sys
from collections.abc import Iterator
from dataclasses import dataclass
from types import ModuleType
from typing import Any

import pytest
import yaml

from dead_letter.core import ConvertOptions, convert_bytes
from dead_letter.integrations import DeadLetterConversionError
from dead_letter.integrations import markitdown as plugin

POSTMARK = b"From sender@example.invalid Thu Jun 11 00:38:38 2020\n"
EML = (
    b"From: a@example.com\nSubject: =?utf-8?q?Quarterly=0A__report?=\nContent-Type: text/html\n\n"
    b"<p>Visible</p><p style='display:none'>RAWSECRET</p>\n"
)


class DocumentConverterResult:
    def __init__(self, markdown: str, *, title: str | None = None) -> None:
        self.markdown = markdown
        self.title = title


class DocumentConverter:
    def accepts(self, file_stream: Any, stream_info: Any, **kwargs: Any) -> bool:
        raise NotImplementedError

    def convert(self, file_stream: Any, stream_info: Any, **kwargs: Any) -> DocumentConverterResult:
        raise NotImplementedError


@dataclass(kw_only=True, frozen=True)
class StreamInfo:
    mimetype: str | None = None
    extension: str | None = None
    charset: str | None = None
    filename: str | None = None
    local_path: str | None = None
    url: str | None = None


class PlainTextConverter(DocumentConverter):
    """The upstream fallback: it returns the raw source of any text."""

    def accepts(self, file_stream: Any, stream_info: Any, **kwargs: Any) -> bool:
        return True

    def convert(self, file_stream: Any, stream_info: Any, **kwargs: Any) -> DocumentConverterResult:
        return DocumentConverterResult(markdown=file_stream.read().decode())


class MarkItDown:
    """The parts of the upstream dispatcher that a plugin depends on."""

    def __init__(self) -> None:
        self.converters: list[tuple[float, DocumentConverter]] = []
        self.register_converter(PlainTextConverter(), priority=10.0)

    def register_converter(self, converter: DocumentConverter, *, priority: float = 0.0) -> None:
        self.converters.insert(0, (priority, converter))

    def convert_stream(self, stream: Any, info: StreamInfo, **kwargs: Any) -> DocumentConverterResult:
        start = stream.tell()
        for _priority, converter in sorted(self.converters, key=lambda item: item[0]):
            accepted = converter.accepts(stream, info, **kwargs)
            assert stream.tell() == start, "accepts() must restore the stream position"
            if accepted:
                try:
                    return converter.convert(stream, info, **kwargs)
                except Exception:
                    pass
                finally:
                    stream.seek(start)
        raise RuntimeError("no converter")


def _double() -> ModuleType:
    module = ModuleType("markitdown")
    vars(module).update(
        DocumentConverter=DocumentConverter, DocumentConverterResult=DocumentConverterResult,
        StreamInfo=StreamInfo, PRIORITY_SPECIFIC_FILE_FORMAT=0.0, PRIORITY_GENERIC_FILE_FORMAT=10.0,
    )
    return module


@pytest.fixture
def adapter() -> Iterator[Any]:
    with pytest.MonkeyPatch.context() as patch:
        patch.setitem(sys.modules, "markitdown", _double())
        yield importlib.reload(plugin)
    importlib.reload(plugin)


def _accepts(adapter: Any, raw: bytes = EML, **info: Any) -> bool:
    stream = io.BytesIO(b"prefix" + raw)
    stream.seek(6)
    accepted = adapter.DeadLetterConverter().accepts(stream, StreamInfo(**info), llm_client=object())
    assert stream.tell() == 6 and not stream.closed
    return accepted


# Import guard ------------------------------------------------------------------


def test_without_markitdown_only_use_fails() -> None:
    with pytest.MonkeyPatch.context() as patch:
        patch.setitem(sys.modules, "markitdown", None)
        module: Any = importlib.reload(plugin)
        with pytest.raises(ImportError, match="pip install markitdown"):
            module.DeadLetterConverter()
        with pytest.raises(ImportError, match="pip install markitdown"):
            module.register_converters(object())
    importlib.reload(plugin)


def test_an_unrelated_import_error_is_not_masked() -> None:
    broken = ModuleType("markitdown")

    def missing(_name: str) -> Any:
        raise ModuleNotFoundError("No module named 'magika'", name="magika")

    vars(broken)["__getattr__"] = missing
    try:
        with pytest.MonkeyPatch.context() as patch:
            patch.setitem(sys.modules, "markitdown", broken)
            with pytest.raises(ModuleNotFoundError, match="magika"):
                importlib.reload(plugin)
    finally:
        importlib.reload(plugin)


# Plugin hook --------------------------------------------------------------------


def test_plugin_registers_one_converter_ahead_of_plain_text(adapter: Any) -> None:
    assert adapter.__plugin_interface_version__ == 1
    host = MarkItDown()
    options = ConvertOptions(strip_hidden_text=False)
    adapter.register_converters(
        host, options=options, on_error="raise", max_bytes=10**6, llm_client=object(), style_map="x", keep_data_uris=True,
    )
    options.strip_hidden_text = True  # Too late to matter.
    (priority, converter), _plain = host.converters
    assert priority == 0.0
    assert isinstance(converter, DocumentConverter) and isinstance(converter, adapter.DeadLetterConverter)
    assert "RAWSECRET" in host.convert_stream(io.BytesIO(EML), StreamInfo(extension=".eml")).markdown


def test_arguments_are_checked_eagerly(adapter: Any) -> None:
    for kwargs in (
        {"on_error": "skip"}, {"max_bytes": 0}, {"preset": "missing"},
        {"options": ConvertOptions(), "preset": "clean"},
    ):
        with pytest.raises(ValueError):
            adapter.DeadLetterConverter(**kwargs)
        with pytest.raises(ValueError):
            adapter.register_converters(MarkItDown(), **kwargs)


# accepts ------------------------------------------------------------------------


@pytest.mark.parametrize("info", [
    {"extension": ".eml"},
    {"extension": ".EML", "mimetype": "text/plain"},
    {"mimetype": "message/rfc822"},
    {"mimetype": "Message/RFC822 ; charset=utf-8", "extension": ".txt"},
    {"filename": "Mail.EML"},
    {"local_path": "/tmp/box/mail.eml"},
])
def test_declared_messages_are_accepted(adapter: Any, info: dict[str, str]) -> None:
    assert _accepts(adapter, **info)


@pytest.mark.parametrize("info", [
    {},
    {"extension": ".txt"},
    {"mimetype": "text/plain"},
    {"extension": ".txt", "filename": "mail.eml"},
    {"mimetype": "text/plain", "local_path": "/tmp/mail.eml"},
    {"filename": "mail.eml.txt"},
    {"extension": ".mbox"},
    {"extension": ".MBOX", "mimetype": "message/rfc822"},
    {"extension": ".eml", "mimetype": "application/mbox; charset=binary"},
    {"extension": ".emlx"},
    {"extension": ".EMLX", "mimetype": "message/rfc822"},
    {"filename": "1.emlx", "mimetype": "message/rfc822"},
    {"local_path": "/tmp/1.partial.emlx", "mimetype": "message/rfc822"},
    {"extension": ".msg"},
    {"extension": ".MSG", "mimetype": "message/rfc822"},
    {"filename": "1.msg", "mimetype": "message/rfc822"},
    {"local_path": "/tmp/1.msg", "mimetype": "message/rfc822"},
])
def test_anything_else_is_declined_even_if_it_looks_like_mail(adapter: Any, info: dict[str, str]) -> None:
    assert not _accepts(adapter, **info)


def test_mailbox_named_like_a_message_fails_closed(adapter: Any) -> None:
    host = MarkItDown()
    adapter.register_converters(host)
    for postmark in (POSTMARK, POSTMARK.replace(b"\n", b"\r\n"), POSTMARK.rstrip()):
        payload = postmark + (EML if postmark.endswith(b"\n") else b"")
        assert _accepts(adapter, payload, extension=".eml")
        result = host.convert_stream(io.BytesIO(payload), StreamInfo(extension=".eml", filename="disguised.eml"))
        assert result.title is None
        assert "error_code: mbox_not_supported\n" in result.markdown
        assert "RAWSECRET" not in result.markdown and "disguised.eml" not in result.markdown
        with pytest.raises(DeadLetterConversionError) as caught:
            adapter.DeadLetterConverter(on_error="raise").convert(
                io.BytesIO(payload), StreamInfo(extension=".eml", filename="disguised.eml"),
            )
        assert caught.value.error_code == "mbox_not_supported"
    # Prose that starts with the word is not a postmark, and neither is an endless line.
    prose = adapter.DeadLetterConverter().convert(io.BytesIO(b"From here: x\n\nBody\n"), StreamInfo(extension=".eml"))
    assert "Body" in prose.markdown and "mbox_not_supported" not in prose.markdown
    long_line = adapter.DeadLetterConverter().convert(io.BytesIO(b"From " + b"x" * 10_000), StreamInfo(extension=".eml"))
    assert "mbox_not_supported" not in long_line.markdown
    empty = adapter.DeadLetterConverter().convert(io.BytesIO(b""), StreamInfo(extension=".eml"))
    assert "error_code: empty_message\n" in empty.markdown


def test_short_reads_and_long_postmark_fail_closed(adapter: Any) -> None:
    host = MarkItDown()
    adapter.register_converters(host)
    second = (
        b"From: b@example.com\nSubject: Second\nContent-Type: text/html\n\n"
        b"<p>Two</p><p hidden>SECONDSECRET</p>\n"
    )

    class ShortReadStream(io.BytesIO):
        def read(self, size: int | None = -1, /) -> bytes:
            limit = 8 if size is None or size < 0 else min(size, 8)
            return super().read(limit)

    short_result = host.convert_stream(
        ShortReadStream(POSTMARK + EML + b"\n" + POSTMARK + second),
        StreamInfo(extension=".eml", filename="short.eml"),
    )
    assert "error_code: mbox_not_supported\n" in short_result.markdown
    assert "SECONDSECRET" not in short_result.markdown and "RAWSECRET" not in short_result.markdown

    # Valid MBOX postmark padded beyond 4,096 bytes (within core's 1 MiB line limit).
    long_postmark = b"From sender@example.invalid " + b" " * 4100 + b"Thu Jun 11 00:38:38 2020\n"
    long_result = host.convert_stream(
        io.BytesIO(long_postmark + EML + b"\n" + POSTMARK + second),
        StreamInfo(extension=".eml", filename="padded.eml"),
    )
    assert "error_code: mbox_not_supported\n" in long_result.markdown
    assert "SECONDSECRET" not in long_result.markdown and "RAWSECRET" not in long_result.markdown


def test_pathlike_local_path_is_handled_safely(adapter: Any) -> None:
    from pathlib import Path

    host = MarkItDown()
    adapter.register_converters(host)
    result = host.convert_stream(
        io.BytesIO(EML),
        StreamInfo(extension=".eml", local_path=Path("/Users/me/private/mail.eml")),  # type: ignore[arg-type]
    )
    assert "source: mail.eml" in result.markdown
    assert "private" not in result.markdown and "RAWSECRET" not in result.markdown
    # Even a non-string/non-PathLike broken metadata value stays inside the stub boundary.
    bad = host.convert_stream(
        io.BytesIO(EML),
        StreamInfo(extension=".eml", filename=12345),  # type: ignore[arg-type]
    )
    assert "RAWSECRET" not in bad.markdown


# convert ------------------------------------------------------------------------


def test_conversion_result_and_title(adapter: Any) -> None:
    stream = io.BytesIO(EML)
    info = StreamInfo(extension=".eml", filename="Re: Q3 invoice.eml")
    result = adapter.DeadLetterConverter().convert(stream, info)
    assert type(result) is DocumentConverterResult
    assert result.title == "Quarterly report"
    assert result.markdown == convert_bytes(EML, source_name="Re_ Q3 invoice.eml").markdown
    assert "Visible" in result.markdown and "RAWSECRET" not in result.markdown
    assert not stream.closed
    untitled = adapter.DeadLetterConverter().convert(io.BytesIO(b"From: a@b.c\n\nBody\n"), StreamInfo())
    assert untitled.title is None and "source: message.eml" in untitled.markdown


def test_local_path_never_reaches_the_document(adapter: Any) -> None:
    info = StreamInfo(extension=".eml", local_path="/Users/me/private/mail.eml")
    markdown = adapter.DeadLetterConverter().convert(io.BytesIO(EML), info).markdown
    assert "source: mail.eml" in markdown and "private" not in markdown


def test_host_arguments_never_become_conversion_options(adapter: Any) -> None:
    converter = adapter.DeadLetterConverter()
    plain = converter.convert(io.BytesIO(EML), StreamInfo(extension=".eml"))
    noisy = converter.convert(
        io.BytesIO(EML), StreamInfo(extension=".eml"), strip_hidden_text=False, include_raw_html=True,
        options=ConvertOptions(strip_hidden_text=False), preset="raw", max_bytes=1, on_error="raise",
        keep_data_uris=True, llm_client=object(), style_map="x", url="https://example.com", file_extension=".eml",
    )
    assert noisy.markdown == plain.markdown


class _Unreadable(io.BytesIO):
    def read(self, size: int | None = -1, /) -> bytes:
        raise OSError("RAWSECRET")


class _TextStream(io.StringIO):
    pass


@pytest.mark.parametrize(("stream", "max_bytes", "code"), [
    (io.BytesIO(EML), 20, "message_too_large"),
    (io.BytesIO(b""), 20, "empty_message"),
    (_Unreadable(EML), 20, "stream_read_error"),
])
def test_failure_returns_a_stub_instead_of_the_raw_source(
    adapter: Any, stream: Any, max_bytes: int, code: str,
) -> None:
    host = MarkItDown()
    adapter.register_converters(host, max_bytes=max_bytes)
    result = host.convert_stream(stream, StreamInfo(extension=".eml", filename="Offer.eml"))
    assert result.title is None
    _empty, front_matter, body = result.markdown.split("---\n")
    assert yaml.safe_load(front_matter) == {
        "converter": "dead-letter", "conversion_failed": True, "error_code": code,
        "dead_letter_untrusted_content": True,
    }
    assert body.strip().count("\n") == 0 and "withheld" in body
    for secret in ("RAWSECRET", "Subject", "Offer", "a@example.com"):
        assert secret not in result.markdown


def test_misbehaving_stream_also_gives_a_stub(adapter: Any) -> None:
    result = adapter.DeadLetterConverter().convert(_TextStream("RAWSECRET"), StreamInfo(extension=".eml"))
    assert "error_code: conversion_failed" in result.markdown and "RAWSECRET" not in result.markdown
    with pytest.raises(TypeError):
        adapter.DeadLetterConverter(on_error="raise").convert(_TextStream("x"), StreamInfo(extension=".eml"))


def test_stub_never_shows_an_unexpected_error_code(adapter: Any) -> None:
    for code in (None, "", "bad\ninjected: 1", "x" * 65):
        assert "error_code: conversion_failed\n" in adapter._failure_stub(code)


def test_raise_mode_raises_a_conversion_error(adapter: Any) -> None:
    converter = adapter.DeadLetterConverter(max_bytes=20, on_error="raise")
    with pytest.raises(DeadLetterConversionError) as caught:
        converter.convert(io.BytesIO(EML), StreamInfo(extension=".eml", filename="/x/m.eml"))
    assert (caught.value.source, caught.value.error_code) == ("m.eml", "message_too_large")

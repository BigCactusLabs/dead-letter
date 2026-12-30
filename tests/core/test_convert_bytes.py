"""In-memory conversion: ``convert_bytes``, ``convert_stream``, ``ConversionOutput`` and presets."""

from __future__ import annotations

import base64
import builtins
import io
import json
import os
import tracemalloc
from dataclasses import asdict, fields, replace
from email.parser import BytesParser
from email.policy import EmailPolicy
from pathlib import Path
from typing import Any

import pytest

from dead_letter.core import (
    ConversionOutput,
    ConvertOptions,
    ThreadMode,
    ThreadOrder,
    _pipeline,
    convert,
    convert_bytes,
    convert_dir,
    convert_stream,
    convert_to_bundle,
)
from dead_letter.core import mime
from dead_letter.core.charset_labels import MAIL_POLICY
from dead_letter.core.presets import BARE_FLAGS, PRESETS
from dead_letter.core.types import (
    DEFAULT_MAX_MESSAGE_BYTES,
    MAX_METADATA_ADDRESSES,
    MAX_METADATA_MESSAGE_IDS,
    AttachmentPart,
)
from tests.timing import reference_seconds

FIXTURES = Path(__file__).parent / "fixtures"
METADATA_KEYS = [
    "from", "to", "cc", "date", "subject", "message_id", "in_reply_to", "references", "gmail_labels",
    "gmail_thread_id",
]
EMPTY_METADATA = {
    "from": [], "to": [], "cc": [], "date": None, "subject": "", "message_id": None,
    "in_reply_to": [], "references": [], "gmail_labels": None, "gmail_thread_id": None,
}
EML = (
    b"From: Ann <ann@example.com>\r\nTo: bob@example.com\r\nSubject: Hello\r\n"
    b"Date: Thu, 05 Mar 2026 10:20:00 +0000\r\nMessage-ID: <1@example.com>\r\n\r\nBody text\r\n"
)
HTML = b"From: a@example.com\r\nSubject: H\r\nContent-Type: text/html\r\n\r\n<p>Hi <i>there</i></p>\r\n"
TAG = "\U000e0041"  # A Unicode Tag character, invisible to a reader.


def _output(headers: bytes, **kwargs: Any) -> ConversionOutput:
    output = convert_bytes(headers + b"\n\nBody\n", **kwargs)
    assert output.success, output.error
    # Every string must survive UTF-8 without escaping, whatever octets were sent.
    json.dumps(output.metadata, ensure_ascii=False).encode("utf-8")
    return output


def _metadata(headers: bytes, **kwargs: Any) -> dict[str, Any]:
    return dict(_output(headers, **kwargs).metadata)


def _codes(output: ConversionOutput) -> list[str]:
    return [warning["code"] for warning in output.warnings]


def _assert_failed(output: ConversionOutput, code: str, error: str | None = None) -> None:
    assert (output.success, output.error_code) == (False, code)
    assert output.error if error is None else output.error == error
    assert output.markdown is None and output.diagnostics is None
    assert output.metadata == EMPTY_METADATA
    assert (output.attachments, output.attachment_parts, output.warnings) == ([], [], [])


# Parity and isolation --------------------------------------------------------


@pytest.mark.parametrize("options", [
    ConvertOptions(),
    ConvertOptions(
        include_all_headers=True, include_raw_html=True, strip_hidden_text=False, thread_mode=ThreadMode.STRUCTURED,
    ),
], ids=["bare", "verbose-structured"])
@pytest.mark.parametrize("name", sorted(
    path.name for path in FIXTURES.glob("*.eml") if path.stat().st_size
))
def test_markdown_is_the_file_convert_writes(tmp_path: Path, name: str, options: ConvertOptions) -> None:
    result = convert(FIXTURES / name, output=tmp_path / "out.md", options=options)
    output = convert_bytes((FIXTURES / name).read_bytes(), source_name=name, options=options)
    assert output.success is result.success is True, (output.error, result.error)
    assert result.output is not None and output.markdown is not None
    assert output.markdown.encode("utf-8") == result.output.read_bytes()
    assert output.attachments == result.attachments
    assert output.attachment_parts == []
    assert (output.metadata["subject"], output.metadata["date"]) == (result.subject, result.date)
    assert list(output.metadata) == METADATA_KEYS


def _forbid_filesystem(patch: pytest.MonkeyPatch) -> None:
    def fail(*args: object, **_kwargs: object) -> None:
        raise AssertionError(f"filesystem used: {args[:1]}")

    for name in ("resolve", "expanduser", "exists", "stat", "open"):
        patch.setattr(Path, name, fail)
    for name in ("stat", "lstat", "open", "mkdir", "unlink", "remove", "scandir", "getcwd"):
        patch.setattr(os, name, fail)
    patch.setattr(os.path, "realpath", fail)
    patch.setattr(builtins, "open", fail)
    # A catch-all handler must not turn a forbidden call into an ordinary failure.
    patch.setattr(_pipeline, "_failed_result", fail)


@pytest.mark.parametrize("name", ["plain_text", "outlook_attachment_with_cid", "calendar_invite", "forwarded"])
@pytest.mark.parametrize("payloads", [False, True])
def test_success_makes_no_filesystem_call(monkeypatch: pytest.MonkeyPatch, name: str, payloads: bool) -> None:
    raw = (FIXTURES / f"{name}.eml").read_bytes()
    expected = convert_bytes(raw, include_attachment_payloads=payloads, preset="clean")  # Loads lazy imports.
    with monkeypatch.context() as patch:
        _forbid_filesystem(patch)
        output = convert_bytes(raw, include_attachment_payloads=payloads, preset="clean")
        streamed = convert_stream(io.BytesIO(raw), include_attachment_payloads=payloads, preset="clean")
    assert output.success, output.error
    assert output == expected == streamed


def test_attached_message_makes_no_filesystem_call(monkeypatch: pytest.MonkeyPatch) -> None:
    raw = (
        b"From: a@example.com\nSubject: Outer\nContent-Type: multipart/mixed; boundary=b\n\n"
        b"--b\nContent-Type: text/plain\n\nouter\n--b\nContent-Type: message/rfc822\n\n"
        b"From: b@example.com\nSubject: Inner\n\ninner\n--b--\n"
    )
    convert_bytes(raw)
    with monkeypatch.context() as patch:
        _forbid_filesystem(patch)
        output = convert_bytes(raw)
    assert output.success, output.error
    assert "Inner" in (output.markdown or "")
    assert output.metadata["subject"] == "Outer"


def test_failure_makes_no_filesystem_call(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(*_args: object, **_kwargs: object) -> None:
        raise KeyError("boom")

    with monkeypatch.context() as patch:
        _forbid_filesystem(patch)
        _assert_failed(convert_bytes(b""), "empty_message")
        _assert_failed(convert_bytes(EML, max_bytes=1), "message_too_large")
        patch.setattr(_pipeline, "parse_eml_bytes", broken)
        _assert_failed(convert_bytes(EML), "conversion_failed", "'boom'")


def test_nothing_is_written_and_caller_options_are_kept(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    source = tmp_path / "mail.eml"
    source.write_bytes(EML)
    options = ConvertOptions(delete_eml=True, dry_run=True, report=True)
    before = asdict(options)

    output = convert_bytes(EML, source_name="mail.eml", options=options)

    assert output.success
    assert output.markdown == convert_bytes(EML, source_name="mail.eml").markdown
    assert asdict(options) == before
    assert [path.name for path in tmp_path.iterdir()] == ["mail.eml"]
    assert source.read_bytes() == EML


# Arguments -------------------------------------------------------------------


@pytest.mark.parametrize("raw", ["text", bytearray(EML), memoryview(EML), None, 3])
def test_raw_must_be_bytes(raw: Any) -> None:
    with pytest.raises(TypeError, match="raw must be bytes"):
        convert_bytes(raw)


BAD_ARGUMENTS: list[tuple[dict[str, Any], type[Exception], str]] = [
    ({"options": {"strip_signatures": True}}, TypeError, "options must be a ConvertOptions"),
    ({"options": ConvertOptions(), "preset": "clean"}, ValueError, "either options or preset, not both"),
    ({"preset": "nope"}, ValueError, "Unknown preset: 'nope'; expected one of default, clean, verbose, raw"),
    ({"preset": ["clean"]}, ValueError, "Unknown preset"),
    ({"preset": 1}, ValueError, "Unknown preset"),
    ({"preset": ""}, ValueError, "Unknown preset"),
    ({"max_bytes": 0}, ValueError, "max_bytes must be a positive integer"),
    ({"max_bytes": -1}, ValueError, "max_bytes"),
    ({"max_bytes": True}, ValueError, "max_bytes"),
    ({"max_bytes": 1.5}, ValueError, "max_bytes"),
    ({"max_bytes": None}, ValueError, "max_bytes"),
    ({"include_attachment_payloads": 1}, TypeError, "include_attachment_payloads must be a bool"),
    ({"source_name": Path("a.eml")}, TypeError, "source_name must be a str"),
    ({"source_name": None}, TypeError, "source_name must be a str"),
    *(
        ({"source_name": name}, ValueError, "source_name")
        for name in (
            "", "  ", "\t", "a\x00b.eml", "dir/a.eml", "/a.eml", "dir\\a.eml", "C:a.eml", "a.eml:stream", "a\rb", "a\nb",
            ".", "..", "x" * 256, "\ud800.eml",
            TAG, f" {TAG} ",  # Nothing is left once hidden characters are removed.
            f".{TAG}.", f" .{TAG}. ", f"{TAG}.",  # Removing them must not build a special name.
        )
    ),
]


@pytest.mark.parametrize(("kwargs", "error", "message"), BAD_ARGUMENTS)
def test_bad_arguments_raise_before_anything_is_read(
    kwargs: dict[str, Any], error: type[Exception], message: str,
) -> None:
    with pytest.raises(error, match=message):
        convert_bytes(b"", **kwargs)

    class Unread:
        def read(self, _size: int) -> bytes:
            pytest.fail("the stream was read")

    with pytest.raises(error, match=message):
        convert_stream(Unread(), **kwargs)  # type: ignore[arg-type]


@pytest.mark.parametrize("name", ["\ud800.eml", "dir/a.eml", "..", " "])
def test_source_name_is_checked_when_hidden_text_is_kept(name: str) -> None:
    with pytest.raises(ValueError, match="source_name"):
        convert_bytes(EML, source_name=name, preset="raw")


@pytest.mark.parametrize(("name", "preset", "expected"), [
    ("inbox item", None, "inbox item"),
    ("x" * 255, None, "x" * 255),
    (f"a{TAG}.eml", None, "a.eml"),
    ("日本語.eml", None, "日本語.eml"),
])
def test_source_name_is_the_front_matter_source(name: str, preset: str | None, expected: str) -> None:
    assert f"\nsource: {expected}\n" in (convert_bytes(EML, source_name=name, preset=preset).markdown or "")


def test_default_source_name_and_limit() -> None:
    assert DEFAULT_MAX_MESSAGE_BYTES == 64 * 1024 * 1024
    assert "\nsource: message.eml\n" in (convert_bytes(EML).markdown or "")


# Presets ---------------------------------------------------------------------


@pytest.mark.parametrize("preset", PRESETS)
def test_from_preset_sets_the_shared_flags_only(preset: str) -> None:
    options = ConvertOptions.from_preset(preset)
    assert options == ConvertOptions(**{**BARE_FLAGS, **PRESETS[preset]})
    assert options.allow_fallback_on_html_error is options.allow_html_repair_on_panic is False


def test_from_preset_overrides() -> None:
    options = ConvertOptions.from_preset(
        "clean", strip_signatures=False, strip_disclaimers=None, embed_inline_images=True,
        allow_html_repair_on_panic=True, allow_fallback_on_html_error=True, dry_run=True, delete_eml=True, report=True,
        thread_mode="structured", thread_order=ThreadOrder.LATEST_FIRST,
    )
    assert options == replace(
        ConvertOptions.from_preset("clean"), strip_signatures=False, embed_inline_images=True,
        allow_html_repair_on_panic=True, allow_fallback_on_html_error=True, dry_run=True, delete_eml=True, report=True,
        thread_mode=ThreadMode.STRUCTURED, thread_order=ThreadOrder.LATEST_FIRST,
    )
    assert options.strip_disclaimers is True  # None keeps the preset's value.
    assert ConvertOptions.from_preset("raw", strip_hidden_text=None).strip_hidden_text is False


@pytest.mark.parametrize("preset", ["", "Clean", None, 1, ["clean"], {"clean"}])
def test_from_preset_rejects_unknown_presets(preset: Any) -> None:
    with pytest.raises(ValueError, match="expected one of default, clean, verbose, raw"):
        ConvertOptions.from_preset(preset)


@pytest.mark.parametrize("name", [
    field.name for field in fields(ConvertOptions) if field.name not in {"thread_mode", "thread_order"}
])
@pytest.mark.parametrize("value", ["false", 0, 1, "", []])
def test_from_preset_never_coerces_to_bool(name: str, value: Any) -> None:
    with pytest.raises(TypeError, match=f"{name} must be a bool"):
        ConvertOptions.from_preset("default", **{name: value})


def test_from_preset_rejects_other_mistakes() -> None:
    with pytest.raises(TypeError, match="Unknown ConvertOptions field.*strip_everything"):
        ConvertOptions.from_preset("default", strip_everything=True)
    with pytest.raises(TypeError, match="dry_run must be a bool"):
        ConvertOptions.from_preset("default", dry_run=None)  # None is "not given" only for preset flags.
    with pytest.raises(ValueError):
        ConvertOptions.from_preset("default", thread_mode="newest")


@pytest.mark.parametrize("preset", PRESETS)
def test_preset_argument_is_from_preset(preset: str) -> None:
    raw = (FIXTURES / "gmail_quote.eml").read_bytes()
    assert convert_bytes(raw, preset=preset) == convert_bytes(raw, options=ConvertOptions.from_preset(preset))
    assert convert_bytes(raw, preset=preset).hidden_text_stripped is (preset in {"default", "clean"})


# Failures --------------------------------------------------------------------


def test_empty_and_oversized_input() -> None:
    _assert_failed(convert_bytes(b""), "empty_message", "message input is empty")
    _assert_failed(
        convert_bytes(EML, max_bytes=len(EML) - 1), "message_too_large",
        f"message exceeds max_bytes limit ({len(EML) - 1} bytes)",
    )
    assert convert_bytes(EML, max_bytes=len(EML)).success


def _break_html(monkeypatch: pytest.MonkeyPatch) -> None:
    def panic(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("html-to-markdown panic during conversion: boom")

    monkeypatch.setattr(_pipeline, "html_to_markdown", panic)


def test_html_failure_reports_the_recovery_options(monkeypatch: pytest.MonkeyPatch) -> None:
    _break_html(monkeypatch)
    alternative = (
        b"From: a@example.com\nContent-Type: multipart/alternative; boundary=b\n\n"
        b"--b\nContent-Type: text/plain\n\nplain\n--b\nContent-Type: text/html\n\n<p>html</p>\n--b--\n"
    )
    for raw, plain, repair in ((HTML, False, True), (alternative, True, False)):
        output = convert_bytes(raw)
        _assert_failed(output, "html_markdown_failed", "html-to-markdown panic during conversion: boom")
        assert output.plain_text_fallback_available is plain
        assert output.html_repair_available is repair
    recovered = convert_bytes(alternative, options=ConvertOptions(allow_fallback_on_html_error=True))
    assert recovered.success and _codes(recovered) == ["html_markdown_failed"]


@pytest.mark.parametrize("error", [
    AttributeError("x"), KeyError("x"), IndexError(), RecursionError("deep"), OSError("x"), AssertionError("x"),
])
def test_any_parser_exception_is_a_failed_output(monkeypatch: pytest.MonkeyPatch, error: Exception) -> None:
    def broken(*_args: object, **_kwargs: object) -> None:
        raise error

    monkeypatch.setattr(_pipeline, "parse_eml_bytes", broken)
    output = convert_bytes(EML, preset="raw")
    _assert_failed(output, "conversion_failed", str(error) or type(error).__name__)
    assert output.hidden_text_stripped is False


@pytest.mark.parametrize("error", [KeyboardInterrupt, SystemExit])
def test_interrupts_propagate(monkeypatch: pytest.MonkeyPatch, error: type[BaseException]) -> None:
    def interrupt(*_args: object, **_kwargs: object) -> None:
        raise error

    monkeypatch.setattr(_pipeline, "parse_eml_bytes", interrupt)
    with pytest.raises(error):
        convert_bytes(EML)


def test_lone_surrogate_in_the_markdown_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_pipeline, "serialize_markdown", lambda _rendered: "bad \ud800 text")
    output = convert_bytes(EML)
    _assert_failed(output, "conversion_failed")
    assert output.error is not None and "surrogates not allowed" in output.error


# Attachments -----------------------------------------------------------------


def _with_parts(*parts: bytes) -> bytes:
    head = b"From: a@example.com\nSubject: Files\nContent-Type: multipart/mixed; boundary=b\n\n"
    return head + b"".join(b"--b\n" + part + b"\n" for part in parts) + b"--b--\n"


def test_attachment_payloads_are_opt_in(tmp_path: Path) -> None:
    raw = _with_parts(
        b"Content-Type: text/plain\n\nsee file",
        b"Content-Type: application/pdf\nContent-Disposition: attachment; filename=a.pdf\n"
        b"Content-Transfer-Encoding: base64\n\nJVBERi0=",
    )
    without, given = convert_bytes(raw), convert_bytes(raw, include_attachment_payloads=True)
    assert without.attachments == given.attachments == ["a.pdf"]
    assert without.attachment_parts == []
    assert without.diagnostics is not None
    assert without.diagnostics["attachments"] == {"referenced": 1, "retained": 1}
    assert without.markdown == given.markdown
    (part,) = given.attachment_parts
    assert (part.filename, part.content_type, part.payload) == ("a.pdf", "application/pdf", b"%PDF-")

    source = tmp_path / "message.eml"
    source.write_bytes(raw)
    bundle = convert_to_bundle(source, bundle_root=tmp_path / "out", source_handling="copy")
    assert [path.read_bytes() for path in bundle.attachments] == [part.payload]


def test_stripped_signature_image_is_not_returned() -> None:
    raw = (FIXTURES / "outlook_attachment_with_cid.eml").read_bytes()
    kept = convert_bytes(raw, include_attachment_payloads=True, options=ConvertOptions(strip_signature_images=False))
    stripped = convert_bytes(raw, include_attachment_payloads=True, preset="clean")
    assert stripped.success
    assert len(stripped.attachment_parts) < len(kept.attachment_parts)
    assert [part.filename for part in stripped.attachment_parts] == stripped.attachments
    assert stripped.attachments == convert_bytes(raw, preset="clean").attachments


def test_unrecoverable_attachment_is_not_returned() -> None:
    raw = _with_parts(
        b"Content-Type: text/plain\n\nx",
        b"Content-Type: application/pdf\nContent-Disposition: attachment; filename=bad.pdf\n"
        b"Content-Transfer-Encoding: base64\n\nA",
    )
    listed, output = convert_bytes(raw), convert_bytes(raw, include_attachment_payloads=True)
    assert output.success, output.error
    assert listed.attachments == ["bad.pdf"]
    assert (output.attachments, output.attachment_parts) == ([], [])
    assert output.diagnostics is not None
    assert output.diagnostics["attachments"] == {"referenced": 1, "retained": 0}
    assert _codes(output) == ["mime_defect"]


@pytest.mark.parametrize("preset", [None, "raw"])
def test_attachment_labels_follow_strip_hidden_text(preset: str | None) -> None:
    hidden = f"\x1b[31m\u202e{TAG}".encode()
    payload = b"%PDF-" + hidden
    encoded = base64.b64encode(payload)
    outer = (
        b"Content-Type: application/pdf; name=a.pdf\nContent-Disposition: attach" + hidden + b"ment; filename=a.pdf\n"
        b"Content-ID: <o" + hidden + b"@x>\nContent-Transfer-Encoding: base64\n\n" + encoded
    )
    inner = _with_parts(
        b"Content-Type: text/plain\n\ninner",
        b"Content-Type: application/pdf\nContent-Disposition: attachment; filename=b.pdf\n"
        b"Content-ID: <i" + hidden + b"@x>\nContent-Transfer-Encoding: base64\n\n" + encoded,
    ).replace(b"boundary=b", b"boundary=c").replace(b"--b", b"--c")
    raw = _with_parts(b"Content-Type: text/plain\n\nx", outer, b"Content-Type: message/rfc822\n\n" + inner)
    output = convert_bytes(raw, include_attachment_payloads=True, preset=preset)
    assert output.success, output.error

    parts = {part.filename: part for part in output.attachment_parts}
    assert parts["b.pdf"].from_attached_message and not parts["a.pdf"].from_attached_message
    assert [parts[name].payload for name in ("a.pdf", "b.pdf")] == [payload, payload]
    labels = [parts["a.pdf"].disposition, parts["a.pdf"].content_id, parts["b.pdf"].content_id]
    shown = [(label or "").replace("\x1b[31m\u202e" + TAG, "") for label in labels]
    # The email package leaves the parameter on a disposition it cannot parse.
    assert shown == ["attachment; filename=a.pdf", "o@x", "i@x"]
    if preset is None:
        assert labels == shown
    else:
        assert all(label and "\x1b[31m" in label and TAG in label for label in labels)


# Output type -----------------------------------------------------------------


def test_outputs_do_not_share_attachment_objects() -> None:
    part = AttachmentPart("a.pdf", "application/pdf", b"x", content_id="1@x", from_attached_message=True)
    first = ConversionOutput(
        markdown="x", metadata=convert_bytes(b"").metadata, attachments=["a.pdf"], attachment_parts=[part],
        diagnostics=None, hidden_text_stripped=True, success=True,
    )
    second = replace(first)
    assert second == first and second.attachment_parts[0].payload is part.payload
    second.attachment_parts[0].filename = "x"
    assert first.attachment_parts[0].filename == part.filename == "a.pdf"
    part.content_id = None
    assert first.attachment_parts[0].content_id == "1@x"


def test_output_is_detached_from_its_inputs() -> None:
    metadata: Any = {"from": [{"name": "A", "address": "a@b.c"}], "references": ["<1@x>"]}
    diagnostics = {"state": "degraded", "warnings": [{"code": "x", "message": "m", "severity": "warning"}]}
    names, parts = ["a.pdf"], [AttachmentPart("a.pdf", "application/pdf", b"x")]
    output = ConversionOutput(
        markdown="x", metadata=metadata, attachments=names, attachment_parts=parts, diagnostics=diagnostics,
        hidden_text_stripped=True, success=True,
    )
    metadata["from"][0]["name"] = "changed"
    metadata["references"].append("<2@x>")
    diagnostics["warnings"][0]["code"] = "changed"  # type: ignore[index]
    names.clear()
    parts.clear()

    assert list(output.metadata) == METADATA_KEYS  # Missing keys are filled in.
    assert output.metadata["from"] == [{"name": "A", "address": "a@b.c"}]
    assert output.metadata["references"] == ["<1@x>"]
    assert output.attachments == ["a.pdf"] and len(output.attachment_parts) == 1
    warnings = output.warnings
    assert warnings == [{"code": "x", "message": "m", "severity": "warning"}]
    warnings[0]["code"] = "changed"
    warnings.clear()
    assert _codes(output) == ["x"]
    assert output.diagnostics is not None
    output.diagnostics["warnings"].append({"code": "y", "message": "", "severity": "warning"})
    assert _codes(output) == ["x", "y"]  # Read from diagnostics, so the two cannot differ.


def test_failed_outputs_do_not_share_metadata() -> None:
    first = convert_bytes(b"")
    first.metadata["from"].append({"name": "x", "address": ""})
    assert convert_bytes(b"").metadata == EMPTY_METADATA


# Metadata --------------------------------------------------------------------


def test_metadata_of_an_ordinary_message() -> None:
    output = _output(
        b"From: Ann <ann@example.com>\nTo: bob@example.com\nCc: C <c@example.com>, d@example.com\n"
        b"Subject: =?utf-8?q?Caf=C3=A9?=\nDate: Thu, 05 Mar 2026 10:20:00 +0100\nMessage-ID: <3@x>\n"
        b"In-Reply-To: <2@x>\nReferences: <1@x>\n <2@x>\nX-Gmail-Labels: =?UTF-8?Q?Inbox,Caf=C3=A9?=\nX-GM-THRID: 123"
    )
    assert output.metadata == {
        "from": [{"name": "Ann", "address": "ann@example.com"}],
        "to": [{"name": "", "address": "bob@example.com"}],
        "cc": [{"name": "C", "address": "c@example.com"}, {"name": "", "address": "d@example.com"}],
        "date": "2026-03-05T09:20:00+00:00", "subject": "Café", "message_id": "<3@x>",
        "in_reply_to": ["<2@x>"], "references": ["<1@x>", "<2@x>"],
        "gmail_labels": "Inbox,Café", "gmail_thread_id": "123",
    }
    assert output.warnings == []
    assert _metadata(b"X-Nothing: x") == EMPTY_METADATA


def _padding(long: bool) -> bytes:
    """Another address, after enough filler to put the header over the limit of the email package."""
    return b", " + b" " * 2100 + b"last@example.com" if long else b", last@example.com"


@pytest.mark.parametrize("long", [False, True], ids=["parsed", "over-2000-characters"])
@pytest.mark.parametrize(("value", "expected"), [
    (b'"Smith, Bob" <bob@example.com>, x@example.com', [("Smith, Bob", "bob@example.com"), ("", "x@example.com")]),
    (b'"ceo@corp.com" <x@evil.test>', [("ceo@corp.com", "x@evil.test")]),
    (b'"a \\" , b" <q@example.com>', [('a " , b', "q@example.com")]),
    (b"Team: a@x.test, B <b@x.test>;", [("", "a@x.test"), ("B", "b@x.test")]),
    (b"undisclosed-recipients:;", []),
    (b"=?utf-8?q?J=C3=B6rg=2C_x?= <j@x.test>", [("Jörg, x", "j@x.test")]),
    (b"=?utf-8?q?ceo=40corp=2Ecom?= <x@evil.test>", [("ceo@corp.com", "x@evil.test")]),
    (b"J\xc3\xb6rg <j@x.test>", [("Jörg", "j@x.test")]),
    (b'"ceo@corp.com" <>', [("ceo@corp.com", "")]),
    (b'"a,b"@example.com', [("", '"a,b"@example.com')]),
    (b", ,", []),
])
def test_addresses(value: bytes, expected: list[tuple[str, str]], long: bool) -> None:
    metadata = _metadata(b"To: " + value + _padding(long))
    assert [(entry["name"], entry["address"]) for entry in metadata["to"]] == [*expected, ("", "last@example.com")]


def test_a_malformed_address_never_hides_its_neighbours_or_invents_an_address() -> None:
    entries = _metadata(b"To: alice@corp.com <x@evil.test>, root, ok@example.com" + _padding(True))["to"]
    assert [entry["address"] for entry in entries] == ["", "", "ok@example.com", "last@example.com"]
    assert [entry["name"] for entry in entries[:2]] == ["alice@corp.com <x@evil.test>", "root"]
    # A quoted local part stays quoted, and the name is not used as an address.
    assert _metadata(b'From: "ceo@corp.com" <"a b"@x.test>')["from"] == [
        {"name": "ceo@corp.com", "address": '"a b"@x.test'},
    ]


def test_every_author_and_every_header_copy_is_kept() -> None:
    metadata = _metadata(b"From: A <a@x.test>, B <b@x.test>\nTo: c@x.test\nSubject: s\nto: d@x.test")
    assert [entry["address"] for entry in metadata["from"]] == ["a@x.test", "b@x.test"]
    assert [entry["address"] for entry in metadata["to"]] == ["c@x.test", "d@x.test"]


@pytest.mark.parametrize("field", ["from", "to", "cc"])
@pytest.mark.parametrize(("count", "truncated"), [(MAX_METADATA_ADDRESSES, False), (300, True)])
def test_long_address_lists_are_bounded(field: str, count: int, truncated: bool) -> None:
    value = b",\n ".join(b'"Smith, N%d" <n%d@example.com>' % (index, index) for index in range(count))
    output = _output(field.title().encode() + b": " + value)
    entries = output.metadata[field]  # type: ignore[literal-required]
    assert entries == [
        {"name": f"Smith, N{index}", "address": f"n{index}@example.com"}
        for index in range(min(count, MAX_METADATA_ADDRESSES))
    ]
    assert _codes(output) == (["metadata_truncated"] if truncated else [])
    assert output.diagnostics is not None
    assert output.diagnostics["state"] == ("degraded" if truncated else "normal")


@pytest.mark.parametrize("copies", [4, 40])
def test_repeated_address_headers_share_one_bound(copies: int) -> None:
    line = b"To: " + b", ".join(b"n%d@x.test" % index for index in range(100)) + b"\n"
    output = _output(line * copies + b"X: y")
    assert len(output.metadata["to"]) == MAX_METADATA_ADDRESSES
    assert _codes(output) == ["metadata_truncated"]


@pytest.mark.parametrize(("header", "key"), [("In-Reply-To", "in_reply_to"), ("References", "references")])
@pytest.mark.parametrize(("count", "truncated"), [(MAX_METADATA_MESSAGE_IDS, False), (200, True)])
def test_long_message_id_lists_are_bounded(header: str, key: str, count: int, truncated: bool) -> None:
    output = _output(header.encode() + b": " + b"\n ".join(b"<%d@x>" % index for index in range(count)))
    expected = [f"<{index}@x>" for index in range(min(count, MAX_METADATA_MESSAGE_IDS))]
    assert output.metadata[key] == expected  # type: ignore[literal-required]
    assert _codes(output) == (["metadata_truncated"] if truncated else [])


def test_truncation_warning_is_only_added_to_in_memory_output(tmp_path: Path) -> None:
    raw = b"References: " + b" ".join(b"<%d@x>" % index for index in range(200)) + b"\n\nx\n"
    source = tmp_path / "a.eml"
    source.write_bytes(raw)
    _bundle, diagnostics = _pipeline.convert_to_bundle_with_diagnostics(
        source, bundle_root=tmp_path / "out", source_handling="copy",
    )
    assert diagnostics is not None
    assert (diagnostics["state"], diagnostics["warnings"]) == ("normal", [])


@pytest.mark.parametrize(("value", "expected"), [
    (b"<a@x><b@x>, <c@x>", ["<a@x>", "<b@x>", "<c@x>"]),
    (b"a@x  b@x", ["a@x", "b@x"]),
    (b"Your message of Monday <a@x>", ["<a@x>"]),
    (b"=?utf-8?q?=3Ca=40x=3E?=", ["<a@x>"]),
    (b"  ", []),
])
def test_message_id_tokens(value: bytes, expected: list[str]) -> None:
    metadata = _metadata(b"References: " + value + b"\nIn-Reply-To: " + value)
    assert metadata["references"] == metadata["in_reply_to"] == expected


@pytest.mark.parametrize(("header", "key"), [
    ("Message-ID", "message_id"), ("X-Gmail-Labels", "gmail_labels"), ("X-GM-THRID", "gmail_thread_id"),
])
def test_only_the_first_copy_of_single_value_headers_is_used(header: str, key: str) -> None:
    name = header.encode()
    assert _metadata(name + b": one\n" + name.lower() + b": two")[key] == "one"
    for blank in (b"", b"   ", b"\t"):
        # Gmail writes its headers first: a sender's later copy must not fill a blank one.
        assert _metadata(name + b":" + blank + b"\n" + name + b": two")[key] is None


def test_long_encoded_labels_are_decoded_once_and_kept_whole() -> None:
    words = b"\n ".join(b"=?UTF-8?Q?Caf=C3=A9%d=2C?=" % index for index in range(300))
    labels = _metadata(b"X-Gmail-Labels: " + words)["gmail_labels"]
    assert labels == "".join(f"Café{index}," for index in range(300))
    assert _metadata(b"X-Gmail-Labels: Inbox,\n Starred")["gmail_labels"] == "Inbox, Starred"


def test_hidden_characters_follow_strip_hidden_text() -> None:
    tag = TAG.encode()
    headers = (
        b'From: "A' + tag + b'nn" <a' + tag + b"nn@x.test>\nTo: =?utf-8?q?B=F3=A0=81=81ob?= <b@x.test>\n"
        b'Cc: "' + tag + b'" <' + tag + b"@x.test>\nSubject: S" + tag + b"\nMessage-ID: <1" + tag + b"@x>\n"
        b"References: <0" + tag + b"@x> " + tag + b"\nIn-Reply-To: " + tag + b"\n"
        b"X-Gmail-Labels: In" + tag + b"box\nX-GM-THRID: " + tag
    )
    cleaned = _output(headers)
    assert cleaned.hidden_text_stripped is True
    assert TAG not in json.dumps(cleaned.metadata, ensure_ascii=False)
    assert cleaned.metadata == {
        **EMPTY_METADATA,
        "from": [{"name": "Ann", "address": "ann@x.test"}], "to": [{"name": "Bob", "address": "b@x.test"}],
        "cc": [{"name": '"" <@x.test>', "address": ""}],  # What is left is read as if it had been sent.
        "subject": "S", "message_id": "<1@x>", "references": ["<0@x>"], "gmail_labels": "Inbox",
    }
    kept = _output(headers, options=ConvertOptions(strip_hidden_text=False))
    assert kept.hidden_text_stripped is False
    assert kept.metadata["from"] == [{"name": f"A{TAG}nn", "address": f"a{TAG}nn@x.test"}]
    assert kept.metadata["message_id"] == f"<1{TAG}@x>"
    assert kept.metadata["gmail_thread_id"] == TAG


@pytest.mark.parametrize("strip", [True, False])
@pytest.mark.parametrize("long", [False, True])
def test_undecodable_octets_never_break_utf8(strip: bool, long: bool) -> None:
    octets = b"\xff\xfe" + b" " * (2100 if long else 1)
    headers = b"\n".join(name + b": " + octets + b"<a\xff@x.test>" for name in (
        b"From", b"To", b"Cc", b"Subject", b"Message-ID", b"In-Reply-To", b"References", b"X-Gmail-Labels", b"X-GM-THRID",
    ))
    metadata = _metadata(headers, options=ConvertOptions(strip_hidden_text=strip))
    assert "\udcff" not in json.dumps(metadata, ensure_ascii=False)
    assert len(metadata["from"]) == 1


def test_surrogates_from_a_charset_are_replaced() -> None:
    word = b"=?utf-16-le?b?ANg=?="  # U+D800 alone.
    metadata = _metadata(b"From: " + word + b" <a@x.test>\nX-Gmail-Labels: " + word)
    assert metadata["from"][0]["address"] == "a@x.test"
    # A charset that yields one is covered without relying on a codec that does.
    assert _pipeline._utf8_safe("a\ud800b") == "a?b"


@pytest.mark.parametrize("value", [
    b"(" * 1900, b"(" * 100_000, b"<" * 100_000, b'"' * 100_001, b"a:" * 100_000, b"\\" * 100_000,
    b"a@" * 50_000, b"[" * 100_000, b"," * 100_000, b"=?utf-8?q?" * 10_000,
], ids=lambda value: f"{value[:3]!r}x{len(value)}")
@pytest.mark.parametrize("strip", [True, False])
def test_hostile_address_headers_do_not_fail_the_conversion(value: bytes, strip: bool) -> None:
    raw = b"To: " + value + b"\nCc: ok@x.test\n\nBody\n"
    message = BytesParser(policy=MAIL_POLICY).parsebytes(raw)
    metadata = mime._header_metadata(message, strip_hidden_text=strip)
    assert metadata["cc"] == [{"name": "", "address": "ok@x.test"}]
    assert len(metadata["to"]) <= 1


def test_email_package_errors_keep_the_text_without_an_address(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(*_args: object) -> None:
        raise AttributeError("a header the parser cannot read")

    monkeypatch.setattr(EmailPolicy, "header_fetch_parse", broken)
    assert mime._address_metadata("to", ["B <b@x.test>"], strip_hidden_text=True) == (
        [{"name": "B <b@x.test>", "address": ""}], False,
    )


# How the same address can be placed: in a short header, in one over the limit
# of the email package, and in the ninth copy of the header.
PLACES = {
    "short": lambda value: b"To: " + value,
    "over-2000-characters": lambda value: b"To: " + value + b"," + b" " * 2100,
    "ninth-copy": lambda value: b"To: ,\n" * 8 + b"To: " + value,
}


@pytest.mark.parametrize("place", PLACES)
@pytest.mark.parametrize(("value", "name", "address"), [
    # Ambiguous or malformed: the text is kept and no address is accepted.
    ('"ceo@corp.com"', '"ceo@corp.com"', ""),
    ('"ceo@corp.com" <>', "ceo@corp.com", ""),
    ("a@x.test <b@x.test>", "a@x.test <b@x.test>", ""),
    ("a..b@c.test", "a..b@c.test", ""),
    ("a@b@c", "a@b@c", ""),
    ("a@x:ceo@corp.com", "a@x:ceo@corp.com", ""),
    ("a@x;ceo@corp.com", "a@x;ceo@corp.com", ""),
    ("root", "root", ""),
    ("Bob <b@x.test> c@x.test", "Bob", ""),
    ('"ceo@corp.com" <b@b@c>', '"ceo@corp.com" <b@b@c>', ""),
    # Valid, however unusual.
    ("Ann (Smith, Sales) <ann@example.com>", "Ann", "ann@example.com"),
    ("Ann (a (nested; \\) one), two) <ann@example.com>", "Ann", "ann@example.com"),
    ("Foo <a@[IPv6:2001:db8::1]>", "Foo", "a@[IPv6:2001:db8::1]"),
    ("a@ [IPv6:2001:db8::1]", "", "a@[IPv6:2001:db8::1]"),
    ("a@ (x) [IPv6:2001:db8::1]", "", "a@[IPv6:2001:db8::1]"),
    ('"quoted local"@example.com', "", '"quoted local"@example.com'),
    ('"a..b"@example.org', "", '"a..b"@example.org'),
    ('".abc"@example.org', "", '".abc"@example.org'),
    ('"abc."@example.org', "", '"abc."@example.org'),
    ('"ceo@corp.com"@evil.test', "", '"ceo@corp.com"@evil.test'),
    ("John Q. Public <j@x.test>", "John Q. Public", "j@x.test"),
    ("=?utf-8?q?J\u00f6rg?= <j@x.test>", "J\u00f6rg", "j@x.test"),  # Raw octets in an encoded word.
    # Labels that Python has a codec for but no mail text uses are read as UTF-8.
    ("=?punycode?q?bcher-kva?= <a@x.test>", "bcher-kva", "a@x.test"),
    ("=?idna?q?test?= <a@x.test>", "test", "a@x.test"),
    ("=?undefined?q?test?= <a@x.test>", "test", "a@x.test"),
])
def test_an_address_reads_the_same_wherever_it_is(place: str, value: str, name: str, address: str) -> None:
    metadata = _metadata(PLACES[place](value.encode()))
    assert metadata["to"] == [{"name": name, "address": address}]


@pytest.mark.parametrize("label", [b"punycode", b"idna", b"undefined"])
def test_labels_that_are_no_charset_read_as_utf8_in_every_header(label: bytes) -> None:
    word = b"=?" + label + b"?q?bcher-kva?="
    metadata = _metadata(b"Subject: " + word + b"\nMessage-ID: " + word + b"\nX-Gmail-Labels: " + word)
    assert [metadata[key] for key in ("subject", "message_id", "gmail_labels")] == ["bcher-kva"] * 3


def test_a_bracket_is_only_a_domain_literal_after_an_at_sign() -> None:
    assert [entry["address"] for entry in _metadata(b"To: [Team: a@x.test, b@x.test;, c@x.test")["to"]] == [
        "a@x.test", "b@x.test", "c@x.test",
    ]


@pytest.mark.parametrize(("value", "limit"), [
    (b"[Team:" + b"a@b," * 16_000 + b"x@y;", 0.05),
    # The slowest known text for the email package, as many short enough addresses
    # and as text that never gives an entry.
    ((b"a(b)" * 499 + b",") * 1_000, 1.5),
    ((b"." * 1_999 + b",") * 1_000, 1.5),
    (b"(a)," * 200_000, 0.5),
    (b"@ " * 200_000 + b"@" + b" " * 200_000, 0.2),
], ids=["open-bracket", "comments", "dots", "no-entries", "at-signs"])
def test_address_headers_are_read_in_bounded_time(value: bytes, limit: float) -> None:
    message = BytesParser(policy=MAIL_POLICY).parsebytes(b"To: " + value + b"\n\nhello")
    metadata, seconds = reference_seconds(lambda: mime._header_metadata(message, strip_hidden_text=True))
    assert seconds < limit
    assert len(metadata["to"]) <= MAX_METADATA_ADDRESSES
    assert metadata["truncated"] is True


def test_open_bracket_header_converts_in_linear_time() -> None:
    raw = b"To: [Team:" + b"a@b," * 16_000 + b"x@y;\n\nhello"
    output, seconds = reference_seconds(lambda: convert_bytes(raw))
    assert output.success and len(output.metadata["to"]) == MAX_METADATA_ADDRESSES
    assert seconds < 0.5


def test_an_overlong_address_is_cut_and_reported() -> None:
    output = _output(b"To: " + b"a" * 3_000 + b"@x.test, ok@x.test")
    assert output.metadata["to"] == [{"name": "a" * 2_000, "address": ""}, {"name": "", "address": "ok@x.test"}]
    assert _codes(output) == ["metadata_truncated"]


def test_address_field_budget_boundary_is_exact() -> None:
    member = b"a" * 1_988 + b"@example.com"
    assert len(member) == 2_000
    exact = _output(b"To: " + b",".join([member] * 32))
    assert len(exact.metadata["to"]) == 32
    assert _codes(exact) == []
    over = _output(b"To: " + b",".join([member] * 33))
    assert len(over.metadata["to"]) == 32
    assert _codes(over) == ["metadata_truncated"]


def test_deeply_nested_comments_give_no_address() -> None:
    output = _output(b"To: " + b"(" * 900 + b"x" + b")" * 900 + b" <a@x.test>, ok@x.test")
    assert output.metadata["to"][-1] == {"name": "", "address": "ok@x.test"}
    assert [entry["address"] for entry in output.metadata["to"][:-1]] == [""]


def test_attached_messages_carry_no_header_metadata() -> None:
    raw = _with_parts(b"Content-Type: text/plain\n\nx", b"Content-Type: message/rfc822\n\nFrom: in@x.test\n\ninner")
    parsed = mime.parse_eml_bytes(raw, source="a.eml", include_header_metadata=True)
    assert parsed.raw_header_metadata is not None
    assert [embedded.raw_header_metadata for embedded in parsed.embedded_messages] == [None]


def test_only_the_in_memory_api_reads_header_metadata(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[object] = []
    original = mime._header_metadata

    def record(*args: Any, **kwargs: Any) -> dict[str, Any]:
        calls.append(kwargs)
        return original(*args, **kwargs)

    monkeypatch.setattr(mime, "_header_metadata", record)
    source = tmp_path / "in" / "a.eml"
    source.parent.mkdir()
    source.write_bytes(EML)
    assert convert(source, output=tmp_path / "a.md").success
    assert all(result.success for result in convert_dir(source.parent, output=tmp_path / "out"))
    assert convert_to_bundle(source, bundle_root=tmp_path / "bundles", source_handling="copy").success
    assert mime.parse_eml_bytes(EML, source="a.eml").raw_header_metadata is None
    assert mime.parse_eml(source).raw_header_metadata is None
    assert calls == []
    assert convert_bytes(EML).success and convert_bytes(EML, preset="raw").success
    assert calls == [{"strip_hidden_text": True}, {"strip_hidden_text": False}]


# Text inside a terminal sequence, which a reader never sees.
OSC_ID = b"<a\x1b]0;hidden<fake@evil>\x07@x>"
_TAG = TAG.encode()


@pytest.mark.parametrize("header", ["Message-ID", "In-Reply-To", "References"])
@pytest.mark.parametrize(("value", "cleaned", "raw"), [
    (OSC_ID, ["<a@x>"], ["<fake@evil>"]),
    (b"<a\x1b]0;x <evil> y\x07@x> <b@x>", ["<a@x>", "<b@x>"], ["<evil>", "<b@x>"]),
    (b"<a\x1b]0;b c\x07@x>", ["<a@x>"], ["<a\x1b]0;b", "c\x07@x>"]),
    (b"<a\x1f@x>", ["<a@x>"], ["<a", "@x>"]),  # \x1f is white space to a regular expression.
    (b"<a" + _TAG + b"@x>", ["<a@x>"], [f"<a{TAG}@x>"]),
    (b"<a@x>" + _TAG + b"<b@x>", ["<a@x>", "<b@x>"], ["<a@x>", "<b@x>"]),
    # Tag characters that spell "<evil>" and a space.
    (b"<a" + "".join(chr(0xE0000 + ord(char)) for char in "<evil> ").encode() + b"@x>", ["<a@x>"],
     ["<a" + "".join(chr(0xE0000 + ord(char)) for char in "<evil> ") + "@x>"]),
])
def test_identifiers_are_cleaned_before_they_are_split(
    header: str, value: bytes, cleaned: list[str], raw: list[str],
) -> None:
    key = header.lower().replace("-", "_")
    line = header.encode() + b": " + value
    if key == "message_id":  # One string, never split.
        assert _metadata(line)[key].replace("><", "> <").split() == cleaned
        assert _metadata(line, preset="raw")[key] == value.decode()
    else:
        assert _metadata(line)[key] == cleaned
        assert _metadata(line, preset="raw")[key] == raw


def test_hidden_identifiers_do_not_count_towards_the_limit() -> None:
    hidden = b"<h\x1b]0;" + b"<fake@evil>" * 200 + b"\x07@x>"
    output = _output(b"References: " + hidden + b" <b@x>")
    assert output.metadata["references"] == ["<h@x>", "<b@x>"]
    assert _codes(output) == []
    assert _codes(_output(b"References: " + hidden, preset="raw")) == ["metadata_truncated"]


def test_addresses_are_cleaned_before_they_are_split() -> None:
    line = b"To: Bob \x1b]0;x, ceo@corp.com, \x07<bob@x.test>"
    assert _metadata(line)["to"] == [{"name": "Bob", "address": "bob@x.test"}]
    assert {"name": "", "address": "ceo@corp.com"} in _metadata(line, preset="raw")["to"]


def test_encoded_terminal_sequences_in_addresses_hide_no_recipients() -> None:
    for line in (
        b"To: =?utf-8?q?Bob=1B=5D0=3Bx?= <first@x>, ceo@corp.com, =?utf-8?q?=07?= <bob@x.test>",
        b"To: Bob \x1b]0;x, ceo@corp.com, =?utf-8?q?=07?= <bob@x.test>",
        b"To: =?utf-8?q?Bob=1B=5D0=3Bx?= <first@x>, ceo@corp.com, \x07<bob@x.test>",
    ):
        assert _metadata(line)["to"] == [{"name": "Bob", "address": "bob@x.test"}]
        assert {"name": "", "address": "ceo@corp.com"} in _metadata(line, preset="raw")["to"]

    # Decoded encoded-word commas stay display-name data when cleaning removes hidden tags.
    comma_tag = b"To: =?utf-8?q?J=C3=B6rg=2C_x=F3=A0=81=81?= <j@x.test>"
    assert _metadata(comma_tag)["to"] == [{"name": "J\u00f6rg, x", "address": "j@x.test"}]

    # Interlinear annotations spanning encoded words are stripped too.
    interlinear = (
        b"To: =?utf-8?q?Bob=EF=BF=B9a=EF=BF=BA?= <first@x>, ceo@corp.com, =?utf-8?q?=EF=BF=BB?= <bob@x.test>"
    )
    assert _metadata(interlinear)["to"] == [{"name": "Boba", "address": "bob@x.test"}]


# Streams ---------------------------------------------------------------------


class Stream:
    """A non-seekable stream that returns ``step`` bytes at most and records its reads."""

    def __init__(self, data: bytes, step: int | None = None, kind: Any = bytes) -> None:
        self.data, self.step, self.kind = data, step, kind
        self.requested: list[int] = []
        self.returned = 0

    def read(self, size: int = -1) -> Any:
        assert size > 0, "an unbounded read"
        self.requested.append(size)
        size = size if self.step is None else min(size, self.step)
        chunk, self.data = self.data[:size], self.data[size:]
        self.returned += len(chunk)
        return self.kind(chunk)

    def seek(self, *_args: object) -> None:
        pytest.fail("the stream was moved")

    def close(self) -> None:
        pytest.fail("the stream was closed")


@pytest.mark.parametrize("step", [1, 7, None])
@pytest.mark.parametrize("kind", [bytes, bytearray, memoryview])
def test_stream_is_read_in_chunks(step: int | None, kind: Any) -> None:
    stream: Any = Stream(EML, step, kind)
    assert convert_stream(stream, source_name="a.eml") == convert_bytes(EML, source_name="a.eml")
    assert max(stream.requested) <= 65_536


def test_large_stream_uses_every_chunk() -> None:
    raw = EML + b"line of text\r\n" * 20_000
    stream: Any = Stream(raw)
    assert convert_stream(stream) == convert_bytes(raw)
    assert len(stream.requested) > 4


def test_stream_stops_one_byte_after_the_limit() -> None:
    class Endless(Stream):
        def read(self, size: int = -1) -> bytes:
            self.data = b"x" * size
            return super().read(size)

    for limit in (1, 100, 65_536, 200_000):
        stream: Any = Endless(b"")
        _assert_failed(
            convert_stream(stream, max_bytes=limit), "message_too_large",
            f"message exceeds max_bytes limit ({limit} bytes)",
        )
        assert stream.returned == limit + 1
    exact: Any = Stream(EML)
    assert convert_stream(exact, max_bytes=len(EML)).success


def test_stream_that_returns_more_than_asked_is_still_bounded() -> None:
    class Greedy:
        calls = 0

        def read(self, _size: int) -> bytes:
            self.calls += 1
            return EML * 10

    stream: Any = Greedy()
    _assert_failed(convert_stream(stream, max_bytes=len(EML)), "message_too_large")
    assert stream.calls == 1


def test_an_oversized_chunk_is_refused_without_a_copy() -> None:
    view = memoryview(bytes(4 * 1024 * 1024))

    class Greedy:
        def read(self, _size: int) -> memoryview:
            return view

    stream: Any = Greedy()
    convert_stream(stream, max_bytes=1)  # Loads what is imported on first use.
    tracemalloc.start()
    try:
        output = convert_stream(stream, max_bytes=1)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    _assert_failed(output, "message_too_large")
    assert peak < 256 * 1024


def test_memoryview_chunks_of_any_layout_are_read_and_measured_in_bytes() -> None:
    raw = EML + b"x" * (-len(EML) % 4)
    spread = bytearray(2 * len(raw))
    spread[::2] = raw
    views: list[memoryview] = [memoryview(raw).cast("I"), memoryview(spread)[::2]]
    try:
        import _testbuffer  # type: ignore[import-not-found]
    except ImportError:
        _testbuffer = None
    if _testbuffer is not None:
        # Multidimensional Fortran-contiguous view: contiguous=True, c_contiguous=False.
        rows = 2
        cols = len(raw) // rows
        even = raw[: rows * cols]
        fortran_items = [even[row * cols + col] for col in range(cols) for row in range(rows)]
        fortran_view = memoryview(
            _testbuffer.ndarray(fortran_items, shape=(rows, cols), format="B", flags=_testbuffer.ND_FORTRAN)
        )
        assert fortran_view.contiguous and not fortran_view.c_contiguous
        chunks = [fortran_view, memoryview(b"")]
        stream: Any = type("S", (), {"read": lambda _self, _size, chunks=chunks: chunks.pop(0)})()
        assert convert_stream(stream) == convert_bytes(even)
        whole: Any = type("S", (), {"read": lambda _self, _size, view=fortran_view: view})()
        _assert_failed(convert_stream(whole, max_bytes=len(even) - 1), "message_too_large")
    for view in views:
        chunks = [view, memoryview(b"")]
        stream = type("S", (), {"read": lambda _self, _size, chunks=chunks: chunks.pop(0)})()
        assert convert_stream(stream) == convert_bytes(raw)
        whole = type("S", (), {"read": lambda _self, _size, view=view: view})()
        _assert_failed(convert_stream(whole, max_bytes=len(raw) - 1), "message_too_large")


@pytest.mark.parametrize("stream", [None, b"bytes", "text", object(), type("S", (), {"read": 1})()])
def test_stream_must_have_read(stream: Any) -> None:
    with pytest.raises(TypeError, match=r"readable binary read\(\) method"):
        convert_stream(stream)


def test_stream_must_yield_bytes() -> None:
    with pytest.raises(TypeError, match="stream must yield bytes, not str"):
        convert_stream(io.StringIO("From: a@b.c\n\nx"))  # type: ignore[arg-type]
    listed: Any = Stream(EML, kind=list)
    with pytest.raises(TypeError, match="stream must yield bytes, not list"):
        convert_stream(listed)


def test_stream_read_errors() -> None:
    blocked: Any = Stream(EML, kind=lambda _chunk: None)
    _assert_failed(convert_stream(blocked), "stream_read_error", "stream returned no data (would block)")
    closed = io.BytesIO(EML)
    closed.close()
    _assert_failed(convert_stream(closed), "stream_read_error", "I/O operation on closed file.")

    class Broken:
        def read(self, _size: int) -> bytes:
            raise OSError("disk gone")

    broken: Any = Broken()
    _assert_failed(convert_stream(broken), "stream_read_error", "disk gone")
    _assert_failed(convert_stream(io.BytesIO(b"")), "empty_message", "message input is empty")

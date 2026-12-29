from __future__ import annotations

from dataclasses import fields
from pathlib import Path

from dead_letter.core.types import (
    BodyCandidate,
    ConversationTrace,
    ConversationZone,
    ConvertOptions,
    ConvertResult,
    MimeModel,
    PartDefect,
    StrippedImage,
    StrippedImageCategory,
    ThreadMode,
    ThreadOrder,
    Zone,
    ZoneKind,
)


def test_convert_result_normalizes_paths_to_absolute() -> None:
    result = ConvertResult(
        source=Path("fixtures/mail.eml"),
        output=Path("out/mail.md"),
        subject="Subject",
        sender="sender@example.com",
        date="2026-03-05T12:00:00+00:00",
        attachments=["agenda.pdf"],
        success=True,
        error=None,
        error_code=None,
        plain_text_fallback_available=None,
        dry_run=False,
    )

    assert result.source.is_absolute()
    assert result.output is not None
    assert result.output.is_absolute()


def test_convert_result_allows_dry_run_without_output() -> None:
    result = ConvertResult(
        source=Path("fixtures/mail.eml"),
        output=None,
        subject="Subject",
        sender="sender@example.com",
        date=None,
        attachments=[],
        success=True,
        error=None,
        error_code=None,
        plain_text_fallback_available=None,
        dry_run=True,
    )

    assert result.output is None
    assert result.dry_run is True


def test_zone_defaults_and_metadata_copy() -> None:
    metadata = {"client": "gmail"}
    zone = Zone(kind=ZoneKind.QUOTED, content="quoted text", metadata=metadata)

    assert zone.kind is ZoneKind.QUOTED
    assert zone.source_kind == "plain"
    assert zone.metadata["client"] == "gmail"

    metadata["client"] = "outlook"
    assert zone.metadata["client"] == "gmail"

    html_zone = Zone(kind=ZoneKind.BODY, content="**converted**", source_kind="html")
    assert html_zone.source_kind == "html"


def test_convert_options_contract_defaults() -> None:
    options = ConvertOptions()

    assert options.strip_signatures is True
    assert options.strip_disclaimers is False
    assert options.strip_quoted_headers is False
    assert options.strip_signature_images is True
    assert options.strip_tracking_pixels is True
    assert options.strip_hidden_text is True
    assert options.embed_inline_images is False
    assert options.include_all_headers is False
    assert options.include_raw_html is False
    assert options.no_calendar_summary is False
    assert options.allow_fallback_on_html_error is False
    assert options.allow_html_repair_on_panic is False
    assert options.delete_eml is False
    assert options.dry_run is False
    assert options.thread_mode is ThreadMode.LATEST
    assert options.thread_order is ThreadOrder.OLDEST_FIRST


def test_convert_options_contract_fields() -> None:
    assert [field.name for field in fields(ConvertOptions)] == [
        "strip_signatures",
        "strip_disclaimers",
        "strip_quoted_headers",
        "strip_signature_images",
        "strip_tracking_pixels",
        "embed_inline_images",
        "include_all_headers",
        "include_raw_html",
        "no_calendar_summary",
        "allow_fallback_on_html_error",
        "allow_html_repair_on_panic",
        "delete_eml",
        "dry_run",
        "thread_mode",
        "thread_order",
        "report",
        "strip_hidden_text",
    ]


def test_convert_options_positional_slots_preserve_dry_run_and_delete_eml() -> None:
    # Regression (F1): adding strip_hidden_text must never shift pre-existing
    # positional slots (passing True in the 13th dry_run slot must not set delete_eml).
    options = ConvertOptions(
        False, False, False, False, False,
        False, False, False, False, False, False,
        False,  # delete_eml (slot 12)
        True,   # dry_run (slot 13)
    )
    assert options.delete_eml is False
    assert options.dry_run is True
    assert options.strip_hidden_text is True


def test_convert_options_normalizes_string_thread_mode() -> None:
    options = ConvertOptions(thread_mode="latest", thread_order="oldest-first")  # type: ignore[arg-type]

    assert options.thread_mode is ThreadMode.LATEST
    assert options.thread_order is ThreadOrder.OLDEST_FIRST


def test_convert_options_rejects_unknown_thread_mode() -> None:
    import pytest

    with pytest.raises(ValueError):
        ConvertOptions(thread_mode="garbage")  # type: ignore[arg-type]


def test_convert_result_exposes_structured_error_metadata() -> None:
    result = ConvertResult(
        source=Path("fixtures/mail.eml"),
        output=None,
        subject="Subject",
        sender="sender@example.com",
        date=None,
        attachments=[],
        success=False,
        error="html-to-markdown panic during conversion: boom",
        error_code="html_markdown_failed",
        plain_text_fallback_available=True,
        dry_run=False,
    )

    assert result.error_code == "html_markdown_failed"
    assert result.plain_text_fallback_available is True


def test_conversion_output_contract_fields() -> None:
    from dead_letter.core.types import ConversionOutput, EmailMetadata

    assert [field.name for field in fields(ConversionOutput)] == [
        "markdown",
        "metadata",
        "attachments",
        "attachment_parts",
        "diagnostics",
        "hidden_text_stripped",
        "success",
        "error",
        "error_code",
        "plain_text_fallback_available",
        "html_repair_available",
    ]
    assert list(EmailMetadata.__annotations__) == [
        "from", "to", "cc", "date", "subject", "message_id", "in_reply_to", "references", "gmail_labels",
        "gmail_thread_id",
    ]


def test_parsed_email_header_metadata_is_optional() -> None:
    from dead_letter.core.types import ParsedEmail

    (field,) = [field for field in fields(ParsedEmail) if field.name == "raw_header_metadata"]
    assert field.kw_only is True
    assert field.default is None


def test_zone_kind_supports_forward_and_candidate_kinds() -> None:
    assert ZoneKind.FORWARD_HEADER.value == "forward_header"
    assert ZoneKind.FORWARDED_BODY.value == "forwarded_body"
    assert ZoneKind.SIGNATURE_CANDIDATE.value == "signature_candidate"
    assert ZoneKind.DISCLAIMER_CANDIDATE.value == "disclaimer_candidate"


def test_mime_model_copies_mutable_inputs() -> None:
    defect = PartDefect(part_id="1", code="bad_header", message="x", severity="warning")
    candidate = BodyCandidate(kind="html", content="<p>x</p>", source_part_id="html-1")
    model = MimeModel(parts=["1"], defects=[defect], body_candidates=[candidate])

    assert model.parts == ["1"]
    assert model.defects[0].code == "bad_header"
    assert model.body_candidates[0].source_part_id == "html-1"


def test_conversation_trace_defaults_are_stable() -> None:
    trace = ConversationTrace(selected_body_kind="html")

    assert trace.selected_body_kind == "html"
    assert trace.rules_triggered == []
    assert trace.fallback_used is None


def test_conversation_zone_copies_metadata() -> None:
    metadata = {"client_hint": "gmail"}

    zone = ConversationZone(
        kind=ZoneKind.BODY,
        content="Latest reply",
        source_kind="html",
        metadata=metadata,
    )

    metadata["client_hint"] = "outlook"

    assert zone.metadata["client_hint"] == "gmail"


def test_stripped_image_category_values() -> None:
    assert StrippedImageCategory.SIGNATURE_IMAGE == "signature_image"
    assert StrippedImageCategory.TRACKING_PIXEL == "tracking_pixel"


def test_stripped_image_dataclass() -> None:
    img = StrippedImage(
        category=StrippedImageCategory.SIGNATURE_IMAGE,
        reason="gmail_signature_wrapper",
        reference="cid:logo.png",
    )
    assert img.category == "signature_image"
    assert img.reason == "gmail_signature_wrapper"
    assert img.reference == "cid:logo.png"


def test_convert_options_image_stripping_defaults() -> None:
    opts = ConvertOptions()
    assert opts.strip_signature_images is True
    assert opts.strip_tracking_pixels is True


def test_public_core_package_exports_thread_enums() -> None:
    from dead_letter.core import ThreadMode as CoreThreadMode
    from dead_letter.core import ThreadOrder as CoreThreadOrder
    from dead_letter import ThreadMode as TopThreadMode
    from dead_letter import ThreadOrder as TopThreadOrder

    assert CoreThreadMode is TopThreadMode
    assert CoreThreadOrder is TopThreadOrder
    assert CoreThreadMode.LATEST.value == "latest"
    assert CoreThreadOrder.OLDEST_FIRST.value == "oldest-first"


def test_source_resolved_initvar_preserves_public_and_skips_internal_resolve(monkeypatch, tmp_path: Path) -> None:
    from dataclasses import asdict

    from dead_letter.core import mime, types
    from dead_letter.core.types import ParsedEmail

    rel = Path("fixtures/mail.eml")
    resolved = rel.resolve()

    # Public callers still resolve relative paths automatically.
    public_parsed = ParsedEmail(
        source=rel,
        subject="Hi",
        sender="a@example.com",
        date=None,
        text_body="body",
        html_body=None,
        headers={},
        attachments=[],
    )
    public_result = ConvertResult(
        source=rel,
        output=None,
        subject="Hi",
        sender="a@example.com",
        date=None,
        attachments=[],
        success=True,
        error=None,
        dry_run=True,
    )
    public_bytes = mime.parse_eml_bytes(b"Subject: Hi\r\n\r\nbody\r\n", source=rel)
    assert public_parsed.source == resolved
    assert public_result.source == resolved
    assert public_bytes.source == resolved

    # InitVar stays out of fields() / asdict() / repr().
    assert "_source_resolved" not in [f.name for f in fields(ParsedEmail)]
    assert "_source_resolved" not in [f.name for f in fields(ConvertResult)]
    assert "_source_resolved" not in asdict(public_result)
    assert "_source_resolved" not in repr(public_result)

    # Internal callers passing _source_resolved=True skip resolve().
    def fail_resolve(*_args, **_kwargs):
        raise AssertionError("unexpected Path.resolve() / resolve_path() call")

    monkeypatch.setattr(Path, "resolve", fail_resolve)
    monkeypatch.setattr(types, "resolve_path", fail_resolve)

    internal_parsed = ParsedEmail(
        source=resolved,
        subject="Hi",
        sender="a@example.com",
        date=None,
        text_body="body",
        html_body=None,
        headers={},
        attachments=[],
        _source_resolved=True,
    )
    internal_result = ConvertResult(
        source=resolved,
        output=None,
        subject="Hi",
        sender="a@example.com",
        date=None,
        attachments=[],
        success=True,
        error=None,
        dry_run=True,
        _source_resolved=True,
    )
    eml_path = tmp_path / "mail.eml"
    internal_bytes = mime.parse_eml_bytes(b"Subject: Hi\r\n\r\nbody\r\n", source=eml_path, _source_resolved=True)
    assert internal_parsed == public_parsed
    assert internal_result == public_result
    assert internal_bytes.source is eml_path

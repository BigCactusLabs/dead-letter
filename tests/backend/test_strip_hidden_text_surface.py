from __future__ import annotations

from dead_letter.backend import cli
from dead_letter.backend.schemas import (
    JobOptions,
    MboxJobOptions,
    QualityDiagnostics,
    StrippedHiddenTextInfo,
)


def test_schema_defaults_strip_hidden_text_true() -> None:
    assert JobOptions().strip_hidden_text is True
    assert MboxJobOptions().strip_hidden_text is True
    assert JobOptions(strip_hidden_text=False).model_dump()["strip_hidden_text"] is False


def _diag(**extra):
    return {
        "state": "normal",
        "selected_body": "html",
        "segmentation_path": "html",
        "confidence": "high",
        **extra,
    }


def test_quality_diagnostics_stripped_hidden_text_optional() -> None:
    assert QualityDiagnostics.model_validate(_diag()).stripped_hidden_text is None
    diag = QualityDiagnostics.model_validate(
        _diag(stripped_hidden_text={"count": 2, "reasons": ["css_display_none", "unicode_tag_smuggling"]})
    )
    assert diag.stripped_hidden_text == StrippedHiddenTextInfo(
        count=2, reasons=["css_display_none", "unicode_tag_smuggling"]
    )


def _convert_args(*extra: str):
    parser = cli.build_parser()
    return parser.parse_args(["convert", "mail.eml", *extra])


def test_cli_strip_hidden_text_default_true() -> None:
    assert cli._to_core_options(_convert_args()).strip_hidden_text is True


def test_cli_no_strip_hidden_text() -> None:
    assert cli._to_core_options(_convert_args("--no-strip-hidden-text")).strip_hidden_text is False
    assert cli._to_core_options(_convert_args("--strip-hidden-text")).strip_hidden_text is True

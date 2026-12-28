from __future__ import annotations

import pytest

from dead_letter.backend.schemas import JobOptions, QualityDiagnostics, StrippedImageInfo


def test_job_options_image_stripping_defaults() -> None:
    opts = JobOptions()
    assert opts.strip_signature_images is False
    assert opts.strip_tracking_pixels is False


def test_job_options_round_trip() -> None:
    opts = JobOptions(strip_signature_images=True, strip_tracking_pixels=True)
    dumped = opts.model_dump()
    assert dumped["strip_signature_images"] is True
    assert dumped["strip_tracking_pixels"] is True


def test_stripped_image_info_model() -> None:
    info = StrippedImageInfo(
        category="signature_image",
        reason="gmail_signature_wrapper",
        reference="cid:logo.png",
    )
    assert info.category == "signature_image"


def test_quality_diagnostics_with_stripped_images() -> None:
    diag = QualityDiagnostics(
        state="normal",
        selected_body="html",
        segmentation_path="html",
        confidence="high",
        stripped_images=[
            StrippedImageInfo(
                category="tracking_pixel",
                reason="dimension_heuristic",
                reference="https://t.example.com/pixel.gif",
            )
        ],
    )
    assert len(diag.stripped_images) == 1


def test_quality_diagnostics_empty_stripped_images_default() -> None:
    diag = QualityDiagnostics(
        state="normal",
        selected_body="html",
        segmentation_path="html",
        confidence="high",
    )
    assert diag.stripped_images == []


def test_quality_diagnostics_preserves_attachments() -> None:
    diag = QualityDiagnostics.model_validate(
        {
            "state": "normal",
            "selected_body": "html",
            "segmentation_path": "html",
            "client_hint": "outlook",
            "confidence": "high",
            "fallback_used": None,
            "warnings": [],
            "stripped_images": [],
            "attachments": {"referenced": 1, "retained": 1},
        }
    )
    assert diag.attachments is not None
    assert diag.attachments.referenced == 1
    assert diag.attachments.retained == 1
    assert diag.model_dump()["attachments"] == {"referenced": 1, "retained": 1}


@pytest.mark.parametrize("hint", ["front", "proton", "yahoo"])
def test_quality_diagnostics_accepts_wrapper_client_hints(hint: str) -> None:
    diag = QualityDiagnostics(
        state="normal",
        selected_body="html",
        segmentation_path="html",
        client_hint=hint,
        confidence="high",
    )
    assert diag.client_hint == hint


def test_quality_diagnostics_attachments_default_none() -> None:
    diag = QualityDiagnostics(
        state="normal",
        selected_body="html",
        segmentation_path="html",
        confidence="high",
    )
    assert diag.attachments is None


def test_quality_diagnostics_accepts_empty_visible_html_fallback() -> None:
    diag = QualityDiagnostics.model_validate(
        {
            "state": "review_recommended",
            "selected_body": "html",
            "segmentation_path": "plain_fallback",
            "client_hint": "generic",
            "confidence": "low",
            "fallback_used": "empty_visible_html_plain_text_fallback",
            "warnings": [
                {
                    "code": "empty_visible_html_plain_text_fallback",
                    "message": "selected HTML body produced no visible Markdown; rendered the text/plain alternative instead",
                    "severity": "warning",
                }
            ],
        }
    )
    assert diag.fallback_used == "empty_visible_html_plain_text_fallback"
    assert diag.state == "review_recommended"

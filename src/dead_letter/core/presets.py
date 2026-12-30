"""Conversion presets shared by the CLI and the MCP server.

Standard library only: CLI startup imports this module, so it must never load
the conversion pipeline.
"""

from __future__ import annotations

from collections.abc import Mapping

# Cleanup and formatting flags without a preset. They match the ConvertOptions
# defaults and PRESETS["default"]. The HTML recovery options
# (allow_fallback_on_html_error, allow_html_repair_on_panic) are a separate
# policy and never belong in these maps.
BARE_FLAGS: dict[str, bool] = {
    "strip_signatures": True,
    "strip_disclaimers": False,
    "strip_quoted_headers": False,
    "strip_signature_images": True,
    "strip_tracking_pixels": True,
    "strip_hidden_text": True,
    "embed_inline_images": False,
    "include_all_headers": False,
    "include_raw_html": False,
    "no_calendar_summary": False,
}

# Every preset names every BARE_FLAGS key, so none changes when a bare default does.
PRESETS: dict[str, dict[str, bool]] = {
    "default": {
        "strip_signatures": True,
        "strip_disclaimers": False,
        "strip_quoted_headers": False,
        "strip_signature_images": True,
        "strip_tracking_pixels": True,
        "strip_hidden_text": True,
        "embed_inline_images": False,
        "include_all_headers": False,
        "include_raw_html": False,
        "no_calendar_summary": False,
    },
    "clean": {
        "strip_signatures": True,
        "strip_disclaimers": True,
        "strip_quoted_headers": True,
        "strip_signature_images": True,
        "strip_tracking_pixels": True,
        "strip_hidden_text": True,
        "embed_inline_images": False,
        "include_all_headers": False,
        "include_raw_html": False,
        "no_calendar_summary": False,
    },
    "verbose": {
        "strip_signatures": False,
        "strip_disclaimers": False,
        "strip_quoted_headers": False,
        "strip_signature_images": False,
        "strip_tracking_pixels": False,
        "strip_hidden_text": False,
        "embed_inline_images": False,
        "include_all_headers": True,
        "include_raw_html": True,
        "no_calendar_summary": False,
    },
    "raw": {
        "strip_signatures": False,
        "strip_disclaimers": False,
        "strip_quoted_headers": False,
        "strip_signature_images": False,
        "strip_tracking_pixels": False,
        "strip_hidden_text": False,
        "embed_inline_images": False,
        "include_all_headers": False,
        "include_raw_html": False,
        "no_calendar_summary": False,
    },
}

PRESET_NAMES = tuple(PRESETS)


def resolve_preset_flags(preset: str | None, overrides: Mapping[str, bool | None]) -> dict[str, bool]:
    """Return a real bool for every flag: bare defaults, then the preset, then overrides.

    ``None`` in ``overrides`` means "not given". It never reaches the result,
    where a falsy ``strip_hidden_text`` would silently keep hidden text.
    """
    flags = dict(BARE_FLAGS)
    if preset is not None:
        flags.update(PRESETS[preset])
    flags.update({name: bool(value) for name, value in overrides.items() if value is not None})
    return flags

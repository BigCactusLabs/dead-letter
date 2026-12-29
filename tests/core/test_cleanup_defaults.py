"""Literal pins of the cleanup defaults and presets, and of what is not in them.

Every expected value is written out: a comparison of one table with another
would pass however both changed.
"""

from __future__ import annotations

from dataclasses import fields

import pytest

from dead_letter.core import ConvertOptions
from dead_letter.core.presets import BARE_FLAGS, PRESET_NAMES, PRESETS, resolve_preset_flags
from dead_letter.core.types import ThreadMode, ThreadOrder

DEFAULT = {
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
CLEAN = {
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
}
VERBOSE = {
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
}
RAW = {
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
}
EXPECTED = {"default": DEFAULT, "clean": CLEAN, "verbose": VERBOSE, "raw": RAW}
RECOVERY = ("allow_fallback_on_html_error", "allow_html_repair_on_panic")


def test_bare_flags_are_pinned() -> None:
    assert BARE_FLAGS == DEFAULT


def test_presets_are_pinned_total_maps() -> None:
    assert PRESETS == EXPECTED
    assert PRESET_NAMES == ("default", "clean", "verbose", "raw")
    for name, flags in PRESETS.items():
        assert flags.keys() == BARE_FLAGS.keys(), name
        assert not flags.keys() & set(RECOVERY), name


def test_bare_convert_options_are_pinned() -> None:
    options = ConvertOptions()
    assert {field.name: getattr(options, field.name) for field in fields(options)} == {
        **DEFAULT,
        "allow_fallback_on_html_error": False,
        "allow_html_repair_on_panic": False,
        "delete_eml": False,
        "dry_run": False,
        "thread_mode": ThreadMode.LATEST,
        "thread_order": ThreadOrder.OLDEST_FIRST,
        "report": False,
    }


def test_positional_slots_are_unchanged() -> None:
    options = ConvertOptions(*[False] * 11, True, True)
    assert (options.delete_eml, options.dry_run) == (True, True)
    assert options.strip_hidden_text is True
    assert ConvertOptions(False).strip_signatures is False
    with pytest.raises(TypeError):
        ConvertOptions(*[False] * 13, ThreadMode.LATEST, ThreadOrder.OLDEST_FIRST, False, False)  # type: ignore[misc]


@pytest.mark.parametrize("preset", EXPECTED)
def test_from_preset_sets_cleanup_and_never_recovery(preset: str) -> None:
    options = ConvertOptions.from_preset(preset)
    assert {name: getattr(options, name) for name in DEFAULT} == EXPECTED[preset]
    assert [getattr(options, name) for name in RECOVERY] == [False, False]
    # Recovery is available, but only when the caller names it.
    assert ConvertOptions.from_preset(preset, allow_html_repair_on_panic=True).allow_html_repair_on_panic is True


def test_default_preset_is_the_bare_default() -> None:
    assert ConvertOptions.from_preset("default") == ConvertOptions()
    assert resolve_preset_flags(None, {}) == resolve_preset_flags("default", {}) == DEFAULT


def test_a_preset_does_not_inherit_bare_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in BARE_FLAGS:
        monkeypatch.setitem(BARE_FLAGS, name, not DEFAULT[name])
    for preset, expected in EXPECTED.items():
        assert resolve_preset_flags(preset, {}) == expected

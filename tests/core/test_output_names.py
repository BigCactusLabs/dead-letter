"""Names derived from a subject or a source stem are never Windows device names."""

import os
from pathlib import Path

import pytest

from dead_letter.core import convert, convert_dir, convert_to_bundle
from dead_letter.core._pipeline import _bundle_slug, _resolve_output_target, _slug_for_output

_opens_a_device = pytest.mark.skipif(os.name == "nt", reason="Windows can open a device for this file name")


def _mail(path, subject):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"From: a@example.com\nSubject: {subject}\n\nBody\n", encoding="utf-8")
    return path


@pytest.mark.parametrize(("subject", "name"), [
    ("NUL", "_nul.md"), ("Re: aux", "_aux.md"), ("Com1", "_com1.md"), ("lpt9", "_lpt9.md"), ("prn!", "_prn.md"),
    ("con", "_con.md"), ("CONIN$", "conin.md"), ("com10", "com10.md"), ("nul report", "nul-report.md"),
])
def test_subject_that_names_a_device(tmp_path, subject, name):
    source = _mail(tmp_path / "in" / "mail.eml", subject)
    assert convert(source).output == tmp_path / "in" / name
    result = convert(source, output=tmp_path / "out")
    assert result.output == tmp_path / "out" / name
    assert "Body" in result.output.read_text(encoding="utf-8")


def test_names_from_a_reserved_source_stem_or_an_explicit_path():
    # The naming functions alone: no such file is opened, so this runs on Windows too.
    assert _slug_for_output("", Path("aux.eml")) == "_aux"
    assert _bundle_slug(Path("com1.report.eml")) == "_com1.report"
    assert _bundle_slug(Path("com10.report.eml")) == "com10.report"
    assert _resolve_output_target(Path("mail.eml"), "nul", "aux.md") == Path("aux.md")


@_opens_a_device
def test_source_stem_that_names_a_device(tmp_path):
    source = _mail(tmp_path / "in" / "aux.eml", "")
    result = convert(source, output=tmp_path / "out")
    assert result.output == tmp_path / "out" / "_aux.md"


def test_collision_suffix_and_length_limit(tmp_path):
    source = _mail(tmp_path / "in" / "mail.eml", "nul")
    names = [convert(source, output=tmp_path / "out").output.name for _ in range(3)]
    assert names == ["_nul.md", "_nul-2.md", "_nul-3.md"]
    assert _slug_for_output("a" * 300, source) == "a" * 100


@_opens_a_device
def test_explicit_output_path_is_not_changed(tmp_path):
    source = _mail(tmp_path / "in" / "mail.eml", "hello")
    assert convert(source, output=tmp_path / "aux.md").output == tmp_path / "aux.md"


def test_convert_dir_names(tmp_path):
    _mail(tmp_path / "in" / "a.eml", "nul")
    _mail(tmp_path / "in" / "sub" / "b.eml", "nul")
    results = convert_dir(tmp_path / "in", output=tmp_path / "out")
    assert sorted(result.output.relative_to(tmp_path / "out").as_posix() for result in results) == [
        "_nul.md", "sub/_nul.md",
    ]


@_opens_a_device
def test_bundle_directory_for_a_reserved_source_stem(tmp_path):
    source = _mail(tmp_path / "in" / "com1.report.eml", "s")
    names = []
    for _ in range(2):
        result = convert_to_bundle(source, bundle_root=tmp_path / "out", source_handling="copy")
        assert result.bundle is not None
        names.append(result.bundle.name)
    assert names == ["_com1.report", "_com1.report-2"]


def test_unnamed_attached_message(tmp_path):
    source = tmp_path / "mail.eml"
    source.write_bytes(
        b"Subject: s\r\nContent-Type: message/rfc822\r\n\r\nSubject: nul\r\n\r\nInner"
    )
    result = convert_to_bundle(source, bundle_root=tmp_path / "out", source_handling="copy")
    assert [path.name for path in result.attachments] == ["_nul.eml"]

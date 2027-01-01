"""EML conversion diagnostics use stderr and preserve the exit status."""

from dead_letter.backend.cli import main

EML = b"From: a@example.com\r\nSubject: Test\r\n\r\nBody\r\n"


def test_missing_eml_prints_result_error(tmp_path, capsys):
    source = tmp_path / "missing.eml"

    assert main(["convert", str(source)]) == 1

    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == f"missing.eml: conversion_error: {source.resolve()}\n"


def test_non_eml_prints_one_error(tmp_path, capsys):
    source = tmp_path / "notes.txt"
    source.write_bytes(EML)

    assert main(["convert", str(source)]) == 1

    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == f"notes.txt: conversion_error: Expected a .eml, .emlx or .msg file: {source.resolve()}\n"


def test_directory_reports_each_failed_eml(tmp_path, capsys):
    source = tmp_path / "source"
    source.mkdir()
    nested = source / "nested"
    nested.mkdir()
    for path in (source / "first.eml", nested / "second.eml"):
        path.write_bytes(EML)
    blocked_output = tmp_path / "output"
    blocked_output.write_text("A file blocks conversion output.")

    assert main(["convert", str(source), "--output", str(blocked_output)]) == 1

    captured = capsys.readouterr()
    assert captured.out == ""
    assert sorted(line.split(": ", 2)[:2] for line in captured.err.splitlines()) == [
        ["first.eml", "conversion_error"], ["nested/second.eml", "conversion_error"],
    ]

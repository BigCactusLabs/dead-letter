"""Analysis CLI argument errors and redirected output without live provider access."""

import io
import json
import sys

import pytest

from dead_letter.analysis import directory, service, sidecar
from dead_letter.backend import cli
from tests.backend.test_analysis_eml import email_file


def test_preview_prints_non_ascii_text_to_cp1252_stdout(tmp_path, monkeypatch):
    source = email_file(tmp_path, body="Please review 会議.")
    source = source.rename(tmp_path / "会議.eml")
    captured = io.BytesIO()
    with io.TextIOWrapper(captured, encoding="cp1252") as stdout, monkeypatch.context() as patch:
        patch.setattr(sys, "stdout", stdout)
        assert cli.main(["analyze", str(source), "--provider", "typesafe", "--dry-run", "--show-state"]) == 0
        stdout.flush()
        result = json.loads(captured.getvalue().decode("ascii"))

    assert result["source_reference"] == source.name
    assert result["state"]["message"]["authored_segments"][0]["text"] == "Please review 会議."


@pytest.mark.parametrize("option", ["--max-retries", "--timeout-seconds", "--max-context-segments"])
def test_top_level_parser_returns_usage_for_blank_analysis_option(capsys, option):
    with pytest.raises(SystemExit) as error:
        cli.main(["--", "analyze", "message.eml", "--provider", "typesafe", option, ""])

    assert error.value.code == 2
    captured = capsys.readouterr()
    assert not captured.out
    assert "usage: dead-letter analyze" in captured.err
    assert option in captured.err


@pytest.mark.parametrize("mode", ["preview", "stdout", "sidecar", "directory"])
@pytest.mark.parametrize(("option", "value", "code"), [
    ("--alias-max-age", "-1", "invalid_alias_max_age"),
    ("--alias-max-age", "nan", "invalid_alias_max_age"),
    ("--alias-max-age", "inf", "invalid_alias_max_age"),
    ("--alias-max-age", "", "invalid_alias_max_age"),
    ("--max-retries", "4", "invalid_provider_retries"),
    ("--max-retries", "", "invalid_provider_retries"),
    ("--timeout-seconds", "0", "invalid_provider_timeout"),
    ("--timeout-seconds", "301", "invalid_provider_timeout"),
    ("--timeout-seconds", "nan", "invalid_provider_timeout"),
    ("--timeout-seconds", " ", "invalid_provider_timeout"),
    ("--budget-seconds", "0", "invalid_provider_budget"),
    ("--budget-seconds", "-1", "invalid_provider_budget"),
    ("--budget-seconds", "301", "invalid_provider_budget"),
    ("--budget-seconds", "nan", "invalid_provider_budget"),
    ("--budget-seconds", " ", "invalid_provider_budget"),
    ("--max-context-segments", "-1", "invalid_context_limit"),
    ("--max-context-segments", "101", "invalid_context_limit"),
    ("--max-context-segments", "", "invalid_context_limit"),
    ("--model", "private invalid model", "invalid_model_identifier"),
    ("--model", "", "invalid_model_identifier"),
    ("--identity", " ", "invalid_focus_identity"),
])
def test_invalid_cli_value_is_refused_before_preflight(
    tmp_path, monkeypatch, capsys, mode, option, value, code,
):
    def unexpected_preflight(**kwargs):
        pytest.fail("provider preflight")

    for module in (service, sidecar, directory):
        monkeypatch.setattr(module, "preflight", unexpected_preflight)
    source_dir = tmp_path / "mail"
    source_dir.mkdir()
    source = email_file(source_dir)
    output = tmp_path / "output"
    path = source
    mode_args = []
    if mode == "preview":
        mode_args = ["--dry-run"]
    elif mode == "sidecar":
        mode_args = ["--output", str(output)]
    elif mode == "directory":
        path = source_dir
        mode_args = ["--output-dir", str(output)]

    assert cli.main(["analyze", str(path), "--provider", "typesafe", *mode_args, option, value]) == 2
    captured = capsys.readouterr()
    assert not captured.out
    assert json.loads(captured.err)["error_code"] == code
    assert "private invalid model" not in captured.err
    assert not output.exists()

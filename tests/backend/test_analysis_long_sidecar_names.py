"""Long output names support probing, no-clobber publication, and attempt records."""

import asyncio
import hashlib
import json
import sys
from pathlib import Path

import pytest

from dead_letter.analysis import analyze_directory, directory, sidecar
from dead_letter.analysis.providers.typesafe import TypeSafeProvider
from tests.backend.test_analysis_eml import email_file


@pytest.mark.parametrize("name", ["a" * 213 + ".json", "b" * 250 + ".json", "界" * 83 + "z.json"])
def test_long_sidecar_name_can_be_written_and_preserves_utf8(tmp_path, name):
    target = tmp_path / name
    result = {"label": "会議", "execution_status": "succeeded"}
    assert not sidecar._validate_destination(target)
    sidecar._publish(target, result)
    content = target.read_bytes()
    assert "会議".encode() in content
    assert json.loads(content) == result
    assert sidecar._validate_destination(target)
    with pytest.raises(FileExistsError):
        sidecar._publish(target, {"label": "replacement"})
    assert target.read_bytes() == content
    assert list(tmp_path.iterdir()) == [target]


def test_long_sidecar_name_can_record_a_separate_attempt(tmp_path):
    target = tmp_path / ("c" * 250 + ".json")
    result = {"execution_status": "failed"}
    sidecar._record_attempt(target, result)
    assert result["sidecar"]["outcome"] == "attempt_recorded"
    assert not target.exists()
    assert not sidecar._validate_destination(target)
    [attempts] = tmp_path.iterdir()
    [record] = attempts.iterdir()
    assert str(record) == result["sidecar"]["path"]
    assert json.loads(record.read_bytes()) == {"execution_status": "failed"}


@pytest.mark.parametrize("collision", [False, True])
def test_directory_plans_long_attempt_path_before_creating_directories(
    tmp_path, monkeypatch, collision,
):
    source = tmp_path / "mail"
    nested = source / "subdirectory"
    nested.mkdir(parents=True)
    output = tmp_path / "output"
    stem = "m" * (255 - len(".analysis.json"))
    message = email_file(nested, '<div class="gmail_quote"><blockquote>Earlier message.</blockquote></div>', html=True)
    message.rename(nested / f"{stem}.eml")
    result_name = f"{stem}.analysis.json"
    name_hash = hashlib.sha256(result_name.encode()).hexdigest()
    attempts = f".dl-{name_hash}.attempts"
    if collision:
        reserved = nested / attempts
        reserved.mkdir()
        email_file(reserved)

    def forbidden(*args, **kwargs):
        pytest.fail("provider call")

    monkeypatch.setattr(TypeSafeProvider, "evaluate", forbidden)
    monkeypatch.setattr(directory, "preflight", forbidden if collision else lambda **kwargs: None)
    summary = asyncio.run(analyze_directory(source, output, provider="typesafe", allow_remote=True))
    if collision:
        assert summary["counts"]["failed"] == 2
        assert {item["error_code"] for item in summary["items"]} == {"analysis_output_collision"}
        assert not output.exists()
    else:
        assert summary["counts"]["skipped"] == 1
        assert summary["items"][0]["error_code"] == "no_authored_text"
        [record] = (output / nested.name / attempts).iterdir()
        assert json.loads(record.read_bytes())["execution_status"] == "skipped"


@pytest.mark.skipif(sys.platform != "win32", reason="Windows extended-length paths")
def test_windows_long_attempts_use_existing_output_spelling(tmp_path):
    # Avoid the legacy total path limit while testing the component limit.
    root = tmp_path.resolve()
    if not str(root).startswith("\\\\"):
        root = Path("\\\\?\\" + str(root))
    target = root / ("A" * 246 + ".json")
    alias = target.with_name(target.name.lower())
    target.write_bytes(b"{}")
    try:
        if not alias.exists():
            pytest.skip("case-sensitive directory")
        for path in (target, alias):
            sidecar._record_attempt(path, {"execution_status": "failed"})
        [attempts] = [entry for entry in root.iterdir() if entry.is_dir()]
        assert attempts.name == f".dl-{hashlib.sha256(target.name.encode()).hexdigest()}.attempts"
        assert len(list(attempts.glob("*.json"))) == 2
    finally:
        target.unlink()

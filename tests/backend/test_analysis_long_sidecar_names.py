"""Long output names support probing, no-clobber publication, and attempt records."""

import asyncio
import hashlib
import json
import os
import sys
import unicodedata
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


def _host_case_insensitive(directory_path) -> bool:
    upper = directory_path / "Probe_Case_A"
    lower = directory_path / "probe_case_a"
    upper.write_text("x", encoding="utf-8")
    try:
        return lower.exists() and os.path.samefile(upper, lower)
    finally:
        upper.unlink()


def _host_normalization_insensitive(directory_path) -> bool:
    nfc = directory_path / unicodedata.normalize("NFC", "probe_\u00e9")
    nfd = directory_path / unicodedata.normalize("NFD", "probe_\u00e9")
    nfc.write_text("x", encoding="utf-8")
    try:
        return nfd.exists() and os.path.samefile(nfc, nfd)
    finally:
        nfc.unlink()


@pytest.mark.parametrize("target_exists", [False, True])
def test_long_attempts_directory_follows_volume_case_sensitivity(tmp_path, target_exists):
    case_insensitive = _host_case_insensitive(tmp_path)
    upper = tmp_path / ("A" * 246 + ".json")
    lower = tmp_path / ("a" * 246 + ".json")
    if target_exists:
        upper.write_text("{}", encoding="utf-8")
        assert (lower.exists() and os.path.samefile(upper, lower)) is case_insensitive

    upper_dir = sidecar._attempts_directory(upper)
    lower_dir = sidecar._attempts_directory(lower)
    if case_insensitive:
        assert upper_dir == lower_dir
    else:
        assert upper_dir != lower_dir

    for target in (upper, lower):
        sidecar._record_attempt(target, {"execution_status": "failed"})
    attempt_dirs = [p for p in tmp_path.iterdir() if p.is_dir()]
    if case_insensitive:
        assert len(attempt_dirs) == 1
        assert len(list(attempt_dirs[0].glob("*.json"))) == 2
    else:
        assert len(attempt_dirs) == 2
        assert all(len(list(d.glob("*.json"))) == 1 for d in attempt_dirs)


@pytest.mark.parametrize("filler_len", [244, 240])
def test_long_attempts_directory_follows_volume_normalization(tmp_path, filler_len):
    norm_insensitive = _host_normalization_insensitive(tmp_path)
    nfc = tmp_path / (unicodedata.normalize("NFC", "\u00e9") + "a" * filler_len + ".json")
    nfd = tmp_path / (unicodedata.normalize("NFD", "\u00e9") + "a" * filler_len + ".json")
    nfc.write_text("{}", encoding="utf-8")
    assert (nfd.exists() and os.path.samefile(nfc, nfd)) is norm_insensitive

    for target in (nfc, nfd):
        sidecar._record_attempt(target, {"execution_status": "failed"})
    attempt_dirs = [p for p in tmp_path.iterdir() if p.is_dir()]
    if norm_insensitive:
        assert len(attempt_dirs) == 1
        assert len(list(attempt_dirs[0].glob("*.json"))) == 2
    else:
        assert len(attempt_dirs) == 2
        assert all(len(list(d.glob("*.json"))) == 1 for d in attempt_dirs)


@pytest.mark.parametrize(
    ("case_insensitive", "norm_insensitive", "same_case", "same_norm", "same_sharp_s"),
    [
        (False, False, False, False, False),
        (True, False, True, False, True),
        (False, True, False, True, False),
        (True, True, True, True, True),
    ],
)
def test_long_attempts_hash_canonicalization_matrix(
    tmp_path, monkeypatch, case_insensitive, norm_insensitive, same_case, same_norm, same_sharp_s,
):
    monkeypatch.setattr(
        sidecar, "_filesystem_name_semantics",
        lambda _parent: (case_insensitive, norm_insensitive),
    )
    monkeypatch.setattr(sidecar, "_is_name_too_long", lambda _parent, _name: True)

    upper = tmp_path / ("A" * 246 + ".json")
    lower = tmp_path / ("a" * 246 + ".json")
    assert (sidecar._attempts_directory(upper) == sidecar._attempts_directory(lower)) is same_case

    nfc = tmp_path / (unicodedata.normalize("NFC", "\u00e9") + "a" * 244 + ".json")
    nfd = tmp_path / (unicodedata.normalize("NFD", "\u00e9") + "a" * 244 + ".json")
    assert (sidecar._attempts_directory(nfc) == sidecar._attempts_directory(nfd)) is same_norm

    sharp = tmp_path / ("\u00df" + "a" * 244 + ".json")
    double_s = tmp_path / ("ss" + "a" * 244 + ".json")
    assert (sidecar._attempts_directory(sharp) == sidecar._attempts_directory(double_s)) is same_sharp_s


@pytest.mark.parametrize("collision", [False, True])
def test_directory_plans_uppercase_long_attempt_path_consistently(tmp_path, monkeypatch, collision):
    source = tmp_path / "mail"
    nested = source / "subdirectory"
    nested.mkdir(parents=True)
    output = tmp_path / "output"
    stem = "M" * (255 - len(".analysis.json"))
    message = email_file(
        nested, '<div class="gmail_quote"><blockquote>Earlier message.</blockquote></div>', html=True,
    )
    message.rename(nested / f"{stem}.eml")
    planned = sidecar._attempts_directory(output / nested.name / f"{stem}.analysis.json")
    if collision:
        reserved = nested / planned.name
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
        [record] = (output / nested.name / planned.name).iterdir()
        assert json.loads(record.read_bytes())["execution_status"] == "skipped"


def test_swap_ascii_case_preserves_non_ascii_and_vanished_entry_is_inconclusive(tmp_path):
    assert sidecar._swap_ascii_case("AbC-\u00df-123.json") == "aBc-\u00df-123.JSON"
    missing = tmp_path / "vanished.tmp"
    assert sidecar._same_non_symlink_entry(missing, tmp_path / "VANISHED.TMP") is None


def test_long_attempts_canonical_literal_and_casefold_expansion_branches(tmp_path, monkeypatch):
    monkeypatch.setattr(sidecar, "_filesystem_name_semantics", lambda _parent: (True, True))

    # When only the decomposed spelling exceeds the filesystem limit, both
    # spellings share the canonical literal `.attempts` directory.
    nfc = tmp_path / (unicodedata.normalize("NFC", "\u00e9") + "a" * 240 + ".json")
    nfd = tmp_path / (unicodedata.normalize("NFD", "\u00e9") + "a" * 240 + ".json")
    monkeypatch.setattr(sidecar, "_is_name_too_long", lambda _parent, name: len(name) > 255)
    assert sidecar._attempts_directory(nfd) == sidecar._attempts_directory(nfc)
    assert sidecar._attempts_directory(nfd) == tmp_path / (nfc.name + ".attempts")

    # When casefold expands a 255-byte name past a 255-byte limit (e.g. U+0130 -> 3 bytes),
    # both spellings still enter the probe and hash identically.
    monkeypatch.setattr(sidecar, "_is_name_too_long", lambda _parent, name: len(os.fsencode(name)) > 255)
    compact = tmp_path / ("\u0130" + "a" * 239 + ".json")
    expanded = tmp_path / ("i\u0307" + "a" * 239 + ".json")
    assert len(os.fsencode(compact.name + ".attempts")) == 255
    assert len(os.fsencode(expanded.name + ".attempts")) == 256
    assert sidecar._attempts_directory(compact) == sidecar._attempts_directory(expanded)
    assert sidecar._attempts_directory(compact).name.startswith(".dl-")


def test_hardlinked_case_siblings_are_skipped_by_case_probe(tmp_path):
    first = tmp_path / "Alpha.txt"
    second = tmp_path / "aLPHA.TXT"
    first.write_text("x", encoding="utf-8")
    try:
        os.link(first, second)
    except OSError:
        pytest.skip("cannot create distinct case-variant hard link on this filesystem")
    assert sidecar._same_non_symlink_entry(first, second) is None


@pytest.mark.parametrize(
    ("winerror", "name", "expected"),
    [
        (123, "a" * 256, True),
        (123, "a" * 255, False),
        (123, "\U0001f600" * 128, True),  # 256 UTF-16 code units
        (123, "\U0001f600" * 127 + "a", False),  # 255 UTF-16 code units
        (206, "short.attempts", True),
        (5, "a" * 260, False),
    ],
)
def test_is_name_too_long_classifies_windows_error_123_by_utf16_units(
    tmp_path, monkeypatch, winerror, name, expected,
):
    class _WinOSError(OSError):
        def __init__(self, code: int) -> None:
            super().__init__(f"WinError {code}")
            self.winerror = code

    def fake_lstat(self):
        raise _WinOSError(winerror)

    monkeypatch.setattr(Path, "lstat", fake_lstat)
    assert sidecar._is_name_too_long(tmp_path, name) is expected


@pytest.mark.skipif(sys.platform != "win32", reason="Windows extended-length paths")
def test_windows_extended_path_records_long_name_attempts(tmp_path):
    # Avoid the legacy total path limit while testing the component limit.
    root = tmp_path.resolve()
    if not str(root).startswith("\\\\"):
        root = Path("\\\\?\\" + str(root))
    target = root / ("a" * 246 + ".json")
    sidecar._record_attempt(target, {"execution_status": "failed"})
    [attempts] = root.iterdir()
    assert attempts.name == f".dl-{hashlib.sha256(target.name.encode()).hexdigest()}.attempts"
    assert len(list(attempts.glob("*.json"))) == 1

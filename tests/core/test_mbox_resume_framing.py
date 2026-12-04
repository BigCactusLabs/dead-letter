"""Resume hits are framed and hashed without staging a temporary EML."""

from __future__ import annotations

import pathlib
from contextlib import closing

import pytest

from dead_letter.core import mbox as framer
from dead_letter.core.mbox import MboxFormatError, MboxLimits, iter_mbox
from dead_letter.core.mbox_import import convert_mbox
from dead_letter.core.types import ConvertOptions

POSTMARK = b"From sender@example.test Thu Jun 11 00:38:38 2020\n"


def mailbox(tmp_path, count=40, body_lines=2000):
    path = tmp_path / "source.mbox"
    body = b"".join(b"Synthetic body line %d for resume accounting.\n" % line for line in range(body_lines))
    path.write_bytes(b"".join(
        POSTMARK + b"From: sender@example.test\nSubject: Synthetic %d\n\n" % n + body + b"\n"
        for n in range(1, count + 1)
    ))
    return path


class _Counted:
    def __init__(self, inner, counter):
        self.inner, self.counter = inner, counter

    def write(self, data):
        self.counter["bytes"] += len(data)
        return self.inner.write(data)

    def __enter__(self):
        self.inner.__enter__()
        return self

    def __exit__(self, *args):
        return self.inner.__exit__(*args)

    def __getattr__(self, name):
        return getattr(self.inner, name)


def count_staged_eml_writes(monkeypatch):
    counter = {"bytes": 0, "opens": 0}
    real_open = pathlib.Path.open

    def counting_open(self, *args, **kwargs):
        handle = real_open(self, *args, **kwargs)
        if self.name == "message.eml":
            counter["opens"] += 1
            return _Counted(handle, counter)
        return handle

    monkeypatch.setattr(pathlib.Path, "open", counting_open)
    return counter


@pytest.mark.parametrize("bundles", [False, True])
def test_completed_rerun_writes_no_staged_eml_bytes(tmp_path, monkeypatch, bundles):
    source = mailbox(tmp_path)
    root = tmp_path / "out"
    first_counter = count_staged_eml_writes(monkeypatch)
    first = list(convert_mbox(source, output=root, resume=True, bundles=bundles))
    assert all(row.success for row in first)
    # A first run stages every admitted message, as before.
    assert first_counter["bytes"] >= source.stat().st_size - 40 * len(POSTMARK) - 40
    first_counter.update(bytes=0, opens=0)
    second = list(convert_mbox(source, output=root, resume=True, bundles=bundles))
    assert [row.recovery["status"] for row in second] == ["reused"] * 40
    assert [row.output for row in second] == [row.output for row in first]
    assert first_counter["bytes"] == 0


def test_hinted_miss_materializes_identical_output(tmp_path):
    source = mailbox(tmp_path, count=3, body_lines=5)
    root = tmp_path / "out"
    first = list(convert_mbox(source, output=root, resume=True))
    original = first[1].output.read_bytes()
    first[1].output.unlink()  # complete phase, output removed: a hinted miss.
    second = list(convert_mbox(source, output=root, resume=True))
    assert [row.recovery["status"] for row in second] == ["reused", "retried", "reused"]
    assert second[1].output.read_bytes() == original


def test_hinted_hit_with_modified_output_still_conflicts(tmp_path, monkeypatch):
    source = mailbox(tmp_path, count=3, body_lines=5)
    root = tmp_path / "out"
    first = list(convert_mbox(source, output=root, resume=True))
    first[1].output.write_text("user edit", encoding="utf-8")
    counter = count_staged_eml_writes(monkeypatch)
    second = list(convert_mbox(source, output=root, resume=True))
    assert second[0].recovery["status"] == "reused"
    assert second[-1].success is False and second[-1].error["code"] == "mbox_resume_conflict"
    assert first[1].output.read_text(encoding="utf-8") == "user edit"
    assert counter["bytes"] == 0


SAMPLES = {
    "preserve": POSTMARK + b"Subject: a\n\nBody\n>From quoted\n\n" + POSTMARK + b"Subject: b\r\n\r\nCRLF body\r\n",
    "mboxrd": POSTMARK + b"Subject: a\n>From: not unescaped in headers\n\n>From one\n>>From two\nplain\n\n"
              + POSTMARK + b"Subject: empty body\n\n",
    "mboxo": POSTMARK + b"Subject: a\n\n>From one\n>>From two\n\n" + POSTMARK + b"Subject: b\n\nend\n",
    "mboxcl": POSTMARK + b"Subject: a\nContent-Length: 18\n\n>From kept body\n\n\n" + POSTMARK + b"Subject: b\n\n>From x\n",
    "mboxcl2": POSTMARK + b"Subject: a\nContent-Length: 32\n\nFrom sender@example.test inside\n\n"
               + POSTMARK + b"Subject: b\nContent-Length: 6\n\n>From\n\n",
}


@pytest.mark.parametrize("unescape", list(SAMPLES))
def test_materialized_eml_matches_eager_framing(tmp_path, unescape):
    source = tmp_path / "sample.mbox"
    extra = b"" if unescape == "mboxcl2" else POSTMARK + b"Subject: big\n\n" + b"x" * 300 + b"\n" + POSTMARK
    source.write_bytes(SAMPLES[unescape] + extra)
    limits = MboxLimits(max_line_bytes=128)
    with closing(iter_mbox(source, limits=limits, unescape=unescape)) as records:
        eager = [(r.index, r.sha256, r.error_code, r.framing_diagnostic, r.path.read_bytes() if r.path else None)
                 for r in records]
    lazy = []
    with closing(framer._frame_mbox(source, limits=limits, unescape=unescape, defer=lambda index: True)) as frames:
        for record, materialize in frames:
            assert record.path is None
            assert (materialize is None) == (record.error_code is not None)
            lazy.append((record.index, record.sha256, record.error_code, record.framing_diagnostic,
                         materialize().read_bytes() if materialize else None))
    assert lazy == eager
    assert sum(row[4] is not None for row in eager) >= 2
    if unescape != "mboxcl2":
        assert any(row[2] == "mbox_line_too_long" for row in eager)
        assert any(row[2] == "mbox_empty_message" for row in eager)


def test_materialize_is_only_valid_before_advancing(tmp_path):
    source = mailbox(tmp_path, count=2, body_lines=1)
    with closing(framer._frame_mbox(source, defer=lambda index: True)) as frames:
        _, first = next(frames)
        next(frames)
        with pytest.raises(RuntimeError):
            first()


def test_materialize_fails_closed_when_source_changes(tmp_path):
    source = mailbox(tmp_path, count=2, body_lines=1)
    with closing(framer._frame_mbox(source, defer=lambda index: True)) as frames:
        _, materialize = next(frames)
        data = bytearray(source.read_bytes())
        data[len(POSTMARK) + 10] ^= 1
        source.write_bytes(bytes(data))
        with pytest.raises(MboxFormatError):
            materialize()


@pytest.mark.parametrize("body_lines", [1, 3000])
def test_materialize_rejects_bytes_that_no_longer_hash(tmp_path, monkeypatch, body_lines):
    # Even if metadata checks passed, the replayed range must match its hash.
    # Exercise records which fit inside the read buffer as well as larger ones.
    source = mailbox(tmp_path, count=2, body_lines=body_lines)
    monkeypatch.setattr(framer, "_check_source", lambda *args: None)
    with closing(framer._frame_mbox(source, defer=lambda index: True)) as frames:
        _, materialize = next(frames)
        with source.open("r+b") as stream:
            stream.seek(len(POSTMARK) + 10)
            stream.write(b"#")
        with pytest.raises(MboxFormatError):
            materialize()


def test_fresh_import_output_is_unchanged_by_deferral_support(tmp_path):
    source = mailbox(tmp_path, count=3, body_lines=3)
    plain = list(convert_mbox(source, output=tmp_path / "plain", options=ConvertOptions()))
    resumed = list(convert_mbox(source, output=tmp_path / "resumed", resume=True))
    assert [row.output.read_bytes() for row in plain] == [row.output.read_bytes() for row in resumed]

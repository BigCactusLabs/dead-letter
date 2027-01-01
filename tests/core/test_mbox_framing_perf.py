"""Chunked body framing is byte-for-byte the line-by-line framing it replaced."""

from __future__ import annotations

import hashlib
import io
import random
from contextlib import closing
from pathlib import Path

import pytest

from dead_letter.core import mbox as framer
from dead_letter.core.mbox import MboxCancelled, MboxFormatError, MboxLimits

POSTMARK = b"From sender@example.test Thu Jun 11 00:38:38 2020\n"
DIALECTS = ("preserve", "mboxrd", "mboxo", "mboxcl", "mboxcl2")
DEFAULT_CHUNK = framer._BODY_CHUNK_BYTES
# Adversarially small chunks, up to one exactly as long as the longest legal line.
SMALL_CHUNKS = (5, 7, 13, 32, 64, 128)
SMALL_LINE = 128
BY_LINE = 1 << 40  # Larger than any line limit, so the line path is kept.


def reference(data, unescape, limits):
    """The original loop: one readline per physical line, nothing skipped.

    Returns every (record fields, staged bytes) pair and the archive failure.
    """
    rows = []
    stream = io.BytesIO(data)
    framed = unescape in ("mboxcl", "mboxcl2")
    index = offset = envelope_offset = message_offset = size = 0
    line_start = in_headers = True
    error = framing = record_end = None
    digest, staged, lengths = hashlib.sha256(), bytearray(), framer._ContentLength()
    try:
        while True:
            start = offset
            remaining = len(data) - offset
            if record_end is not None and start < record_end:
                remaining = record_end - start
            fragment = stream.readline(min(limits.max_line_bytes + 1, remaining))
            offset += len(fragment)
            envelope = (
                line_start and len(fragment) <= limits.max_line_bytes
                and bool(framer._ENVELOPE.fullmatch(fragment))
                and (record_end is None or start == record_end)
            )
            if start == record_end:
                assert envelope or not fragment
                record_end = None
            if envelope or not fragment:
                if index and framed and in_headers:
                    framing = framer._length_fallback(unescape, index, envelope_offset)
                if index:
                    code = error or ("mbox_empty_message" if not size else None)
                    rows.append(((index, envelope_offset, message_offset, start, digest.hexdigest(), code, framing),
                                 None if code else bytes(staged)))
                if not fragment:
                    return rows, None
                index += 1
                envelope_offset, message_offset, size = start, offset, 0
                line_start = in_headers = True
                error = framing = None
                digest, staged, lengths = hashlib.sha256(), bytearray(), framer._ContentLength()
                continue
            if not index:
                raise MboxFormatError("Non-empty MBOX must begin with a supported From postmark")
            digest.update(fragment)
            size += len(fragment)
            if size > limits.max_message_bytes:
                error = error or "mbox_message_too_large"
            if len(fragment) > limits.max_line_bytes or not line_start:
                error = error or "mbox_line_too_long"
            if in_headers and line_start and not fragment.startswith((b" ", b"\t")):
                name, colon, value = fragment.partition(b":")
                field = bool(colon) and name.rstrip(b" \t").lower() == b"content-length"
                if field and not framed:
                    raise MboxFormatError(
                        f"Message {index} at byte {envelope_offset} uses Content-Length; "
                        "mboxcl/mboxcl2 framing requires selecting that dialect explicitly"
                    )
                lengths.close()
                if field:
                    lengths.open()
                    lengths.feed(value)
            elif in_headers:
                lengths.feed(fragment)
            unquoted = not in_headers and line_start and (
                (unescape == "mboxrd" and fragment.lstrip(b">").startswith(b"From "))
                or (unescape in ("mboxo", "mboxcl") and fragment.startswith(b">From "))
            )
            staged += fragment[1:] if unquoted and fragment[:1] == b">" else fragment
            if in_headers and line_start and fragment in (b"\n", b"\r\n"):
                in_headers = False
                if framed:
                    length = lengths.result()
                    if length is not None:
                        record_end = framer._framed_end(stream, offset, length, len(data), limits.max_line_bytes)
                        stream.seek(offset)
                    if record_end is None:
                        framing = framer._length_fallback(unescape, index, envelope_offset)
            line_start = fragment.endswith(b"\n")
    except MboxFormatError as failure:
        return rows, str(failure)


def framed_rows(source, unescape, limits, defer):
    rows = []
    try:
        with closing(framer._frame_mbox(
            source, limits=limits, unescape=unescape, defer=(lambda index: True) if defer else None,
        )) as frames:
            for record, materialize in frames:
                assert record.path is None or not defer
                path = materialize() if materialize else record.path
                rows.append(((record.index, record.envelope_offset, record.message_offset, record.end_offset,
                              record.sha256, record.error_code, record.framing_diagnostic),
                             path.read_bytes() if path else None))
    except MboxFormatError as failure:
        return rows, str(failure)
    return rows, None


def assert_parity(monkeypatch, tmp_path, data, unescape, *, message=1 << 20, line=SMALL_LINE, chunks=SMALL_CHUNKS):
    """Compare every chunk size, eager and replayed, and return the rows."""
    source = tmp_path / "parity.mbox"
    source.write_bytes(data)
    limits = MboxLimits(max_message_bytes=message, max_line_bytes=line)
    expected = reference(data, unescape, limits)
    for chunk in (*chunks, BY_LINE):
        monkeypatch.setattr(framer, "_BODY_CHUNK_BYTES", chunk)
        for defer in (False, True):
            assert framed_rows(source, unescape, limits, defer) == expected, (chunk, defer)
    return expected[0]


def mail(body, unescape="preserve", *, separator=b"\n"):
    """One stored message, with a truthful Content-Length where it is required."""
    length = b"Content-Length: %d\n" % len(body) if unescape == "mboxcl2" else b""
    return POSTMARK + b"Subject: s\n" + length + b"\n" + body + separator


def codes(rows):
    return [fields[5] for fields, _ in rows]


@pytest.mark.parametrize("unescape", DIALECTS)
@pytest.mark.parametrize("quoted", [b">From x\n", b">>>From x\n", b">>>>>>>From x\n", b">>>x\n", b"a >From x\n",
                                    b"> From x\n", b"From x\n", b">From\n", b">\nFrom x\n"])
def test_quoting_at_every_chunk_offset(monkeypatch, tmp_path, unescape, quoted):
    for pad in range(33):
        body = b"y" * pad + b"\n" + quoted * 2 + b"end\n"
        rows = assert_parity(monkeypatch, tmp_path, mail(body, unescape) * 2, unescape, chunks=(5, 7, 13, 32))
        assert codes(rows) == [None, None]


def test_unquoting_results_are_the_documented_ones(monkeypatch, tmp_path):
    body = b">From a\n>>From b\nx >From c\n"
    unquoted = {"preserve": body, "mboxcl2": body, "mboxrd": b"From a\n>From b\nx >From c\n",
                "mboxo": b"From a\n>>From b\nx >From c\n", "mboxcl": b"From a\n>>From b\nx >From c\n"}
    for unescape, expected in unquoted.items():
        (_, staged), = assert_parity(monkeypatch, tmp_path, mail(body, unescape), unescape)
        assert staged.partition(b"\n\n")[2] == expected + b"\n"


@pytest.mark.parametrize("unescape", DIALECTS)
def test_postmark_at_every_chunk_offset(monkeypatch, tmp_path, unescape):
    for pad in range(66):
        data = mail(b"y" * pad + b"\n", unescape) + mail(b"second\n", unescape)
        assert codes(assert_parity(monkeypatch, tmp_path, data, unescape)) == [None, None]


@pytest.mark.parametrize("unescape", ["preserve", "mboxrd", "mboxo", "mboxcl"])
def test_final_postmark_without_newline_is_an_empty_message(monkeypatch, tmp_path, unescape):
    for pad in range(66):
        rows = assert_parity(monkeypatch, tmp_path, mail(b"y" * pad + b"\n") + POSTMARK[:-1], unescape)
        assert codes(rows) == [None, "mbox_empty_message"]


@pytest.mark.parametrize("unescape", ["mboxcl", "mboxcl2"])
def test_length_framed_body_is_never_scanned(monkeypatch, tmp_path, unescape):
    body = b"before\n" + POSTMARK + b">From quoted\n" + POSTMARK * 2
    one = POSTMARK + b"Content-Length: %d\n\n" % len(body) + body + b"\n"
    assert codes(assert_parity(monkeypatch, tmp_path, one * 3, unescape)) == [None] * 3
    # The same body with a wrong length falls back to scanning, or refuses to.
    wrong = one.replace(b"Content-Length: ", b"Content-Length: 9")
    rows = assert_parity(monkeypatch, tmp_path, wrong + mail(b"z\n"), unescape)
    scanned = [None, None, "mbox_empty_message", None, None]
    assert codes(rows) == (scanned if unescape == "mboxcl" else [])


def postmark(length):
    """A postmark line valid in everything but, possibly, its length."""
    head, tail = b"From ", b" Thu Jun 11 00:38:38 2020\n"
    return head + b"a" * (length - len(head) - len(tail)) + tail


SCALES = pytest.mark.parametrize("line, chunks", [(SMALL_LINE, SMALL_CHUNKS), (DEFAULT_CHUNK, (DEFAULT_CHUNK,))])


@SCALES
@pytest.mark.parametrize("excess, accepted", [(-1, True), (0, True), (1, False), (2, False)])
def test_over_long_postmark_is_not_an_envelope(monkeypatch, tmp_path, line, chunks, excess, accepted):
    data = mail(b"body\n") + postmark(line + excess) + b"Subject: t\n\nx\n"
    rows = assert_parity(monkeypatch, tmp_path, data, "preserve", line=line, chunks=chunks)
    assert codes(rows) == ([None, None] if accepted else ["mbox_line_too_long"])


@SCALES
@pytest.mark.parametrize("unescape", ["preserve", "mboxrd", "mboxo", "mboxcl"])
def test_postmark_after_an_over_long_fragment(monkeypatch, tmp_path, line, chunks, unescape):
    def count(body):
        return len(assert_parity(monkeypatch, tmp_path, mail(body) + b"tail\n", unescape, line=line, chunks=chunks))

    # Mid-line after a fragment of line + 1 bytes: not an envelope.
    assert count(b"x" * (line + 1) + POSTMARK) == 1
    # That fragment's last byte is itself the newline: the next line is one.
    assert count(b"x" * line + b"\n" + POSTMARK) == 2
    # Over-long in several fragments, then a real line start.
    assert count(b"x" * (3 * line) + b"\n" + POSTMARK) == 2
    assert count(b"x" * (line + 1) + b">From x\n>From y\n") == 1


@SCALES
@pytest.mark.parametrize("unescape", DIALECTS)
def test_exact_line_limit(monkeypatch, tmp_path, line, chunks, unescape):
    # The limit counts the newline.
    cases = [(b"x" * (line - 1) + b"\n", None), (b"x" * line + b"\n", "mbox_line_too_long")]
    if unescape != "mboxcl2":  # Length-framed records always end with a separator EOL.
        cases += [(b"x" * line, None), (b"x" * (line + 1), "mbox_line_too_long")]
    for stored, error in cases:
        data = mail(b"a\n" + stored, unescape, separator=b"\n" if unescape == "mboxcl2" else b"")
        rows = assert_parity(monkeypatch, tmp_path, data, unescape, line=line, chunks=chunks)
        assert codes(rows) == [error]


@SCALES
@pytest.mark.parametrize("unescape", DIALECTS)
def test_first_exceeded_limit_wins(monkeypatch, tmp_path, line, chunks, unescape):
    long_line = b"x" * (line + 10) + b"\n"
    short = b"short line\n"
    filler = short * (3 * line // len(short))

    def code(body, message):
        rows = assert_parity(monkeypatch, tmp_path, mail(body, unescape) + mail(b"ok\n", unescape), unescape,
                             message=message, line=line, chunks=chunks)
        assert codes(rows)[1:] == [None]
        return codes(rows)[0]

    # One fragment crosses both limits: the message limit is checked first.
    assert code(long_line, line) == "mbox_message_too_large"
    # The long line comes first, and the message only later grows too large.
    assert code(long_line + filler, 2 * line) == "mbox_line_too_long"
    # The message is already too large when the long line arrives.
    assert code(filler + long_line, 2 * line) == "mbox_message_too_large"
    assert code(filler + long_line, len(filler) + 100 + 2 * line) == "mbox_line_too_long"


@pytest.mark.parametrize("unescape", DIALECTS)
def test_exact_message_limit(monkeypatch, tmp_path, unescape):
    data = mail(b"line of body\n" * 20, unescape)
    stored = len(data) - len(POSTMARK)
    for message, error in [(stored, None), (stored - 1, "mbox_message_too_large")]:
        rows = assert_parity(monkeypatch, tmp_path, data * 2, unescape, message=message)
        assert codes(rows) == [error, error]


TOKENS = (b"\n", b"\n", b"\r\n", b">", b">>>", b"From ", b">From ", b"\n>From x\n", b"\n>>From y\n", b"\n" + POSTMARK,
          b"\n" + POSTMARK[:-1], POSTMARK, b"\n\n" + POSTMARK + b"Subject: t\n\n", b"word", b" ", b"z" * 40, b"z" * 130,
          b"Content-Length: 12\n", b"\n" + POSTMARK + b"Content-Length: 30\n\n", b"\x00\xff\r")


@pytest.mark.parametrize("unescape", DIALECTS)
def test_random_archives(monkeypatch, tmp_path, unescape):
    rng = random.Random(f"framing-{unescape}")
    for _ in range(120):
        body = b"".join(rng.choices(TOKENS, k=rng.randrange(40)))
        data = b"".join(mail(body, unescape) for _ in range(2)) + mail(b"z\n", unescape)
        assert_parity(monkeypatch, tmp_path, data, unescape, message=rng.choice((60, 300, 1 << 20)),
                      chunks=(5, 13, 64, 128))


@pytest.mark.parametrize("unescape", DIALECTS)
def test_default_chunks_over_large_bodies(monkeypatch, tmp_path, unescape):
    rng = random.Random(f"large-{unescape}")
    lines = (b"b" * 76 + b"\n", b">From quoted\n", b">>From deeper\n", b"From prose\n", b"\n", b"c" * 70_000 + b"\n")
    bodies = [b"".join(rng.choices(lines, weights=(900, 20, 20, 20, 20, 1), k=5000)) for _ in range(3)]
    data = b"".join(mail(body, unescape) for body in bodies)
    rows = assert_parity(monkeypatch, tmp_path, data, unescape, message=1 << 24, line=1 << 20, chunks=(DEFAULT_CHUNK,))
    assert codes(rows) == [None] * 3


class ObservedReader:
    """Count source reads, and run a hook after each one."""

    def __init__(self, handle, after):
        self.handle, self.after = handle, after

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return self.handle.__exit__(*args)

    def __getattr__(self, name):
        return getattr(self.handle, name)

    def read(self, size=-1):
        value = self.handle.read(size)
        self.after("read", len(value))
        return value

    def readline(self, size):
        value = self.handle.readline(size)
        self.after("readline", len(value))
        return value


def observe(monkeypatch, source, after):
    real_open = Path.open

    def opener(path, *args, **kwargs):
        handle = real_open(path, *args, **kwargs)
        return ObservedReader(handle, after) if path == source else handle

    monkeypatch.setattr(Path, "open", opener)


@pytest.mark.parametrize("unescape", DIALECTS)
@pytest.mark.parametrize("phase", ["eager", "deferred", "replay", "oversized"])
def test_cancellation_mid_body_is_bounded_and_cleans_up(monkeypatch, tmp_path, unescape, phase):
    source = tmp_path / "archive.mbox"
    source.write_bytes(mail((b"b" * 76 + b"\n") * 20_000, unescape))
    original = source.read_bytes()
    threshold = 300_000
    seen = {"bytes": 0, "armed": phase != "replay"}
    staging = []
    real_temporary = framer.TemporaryDirectory

    def after(_kind, count):
        seen["bytes"] += count if seen["armed"] else 0

    def temporary(*args, **kwargs):
        result = real_temporary(*args, **kwargs)
        staging.append(Path(result.name))
        return result

    observe(monkeypatch, source, after)
    monkeypatch.setattr(framer, "TemporaryDirectory", temporary)
    with closing(framer._frame_mbox(
        source, unescape=unescape, cancel_requested=lambda: seen["bytes"] >= threshold,
        limits=MboxLimits(max_message_bytes=1000) if phase == "oversized" else None,
        defer=(lambda index: True) if phase in ("deferred", "replay") else None,
    )) as frames:
        if phase == "replay":
            _, materialize = next(frames)
            seen["armed"] = True
            with pytest.raises(MboxCancelled):
                materialize()
        else:
            with pytest.raises(MboxCancelled):
                next(frames)
    assert threshold <= seen["bytes"] <= threshold + DEFAULT_CHUNK
    assert staging and not any(path.exists() for path in staging)
    assert source.read_bytes() == original


@pytest.mark.parametrize("unescape", DIALECTS)
def test_body_reads_scale_with_bytes_not_lines(monkeypatch, tmp_path, unescape):
    source = tmp_path / "archive.mbox"
    source.write_bytes(mail((b"b" * 76 + b"\n") * 50_000, unescape) * 2)
    size = source.stat().st_size
    calls = {"read": [], "readline": []}
    observe(monkeypatch, source, lambda kind, count: calls[kind].append(count))
    with closing(framer._frame_mbox(source, unescape=unescape, defer=lambda index: True)) as frames:
        for _, materialize in frames:
            assert materialize is not None
            materialize()
    # 100,000 lines framed and replayed; only headers and boundaries are read by line.
    assert len(calls["readline"]) < 40
    assert len(calls["read"]) < 300
    assert sum(calls["read"]) < 2.2 * size


def test_small_messages_do_not_amplify_reads(monkeypatch, tmp_path):
    source = tmp_path / "archive.mbox"
    source.write_bytes(mail(b"short\n" * 100) * 200)
    calls = []
    observe(monkeypatch, source, lambda _kind, count: calls.append(count))
    with closing(framer._frame_mbox(source)) as frames:
        assert sum(1 for _ in frames) == 200
    assert sum(calls) <= 200 * framer._FIRST_CHUNK_BYTES + source.stat().st_size


@pytest.mark.parametrize("unescape", DIALECTS)
def test_replay_rejects_changed_body_bytes(monkeypatch, tmp_path, unescape):
    source = tmp_path / "archive.mbox"
    source.write_bytes(mail((b"b" * 76 + b"\n") * 5000, unescape))
    # Only the digest can notice: metadata checks are disabled.
    monkeypatch.setattr(framer, "_check_source", lambda *args: None)
    with closing(framer._frame_mbox(source, unescape=unescape, defer=lambda index: True)) as frames:
        _, materialize = next(frames)
        assert materialize is not None
        materialize()
        with source.open("r+b") as stream:
            stream.seek(200_000)
            stream.write(b"#")
        with pytest.raises(MboxFormatError, match="changed during import"):
            materialize()


def test_source_truncated_mid_body_fails_closed(monkeypatch, tmp_path):
    source = tmp_path / "archive.mbox"
    one = mail((b"b" * 76 + b"\n") * 5000)
    source.write_bytes(one * 2)
    monkeypatch.setattr(framer, "_check_source", lambda *args: None)
    with closing(framer._frame_mbox(source)) as frames:
        next(frames)
        with source.open("r+b") as stream:
            stream.truncate(len(one) + 200_000)
        with pytest.raises(MboxFormatError, match="ended before its original size"):
            next(frames)


@pytest.mark.parametrize("unescape", DIALECTS)
def test_replay_cancellation_fires_on_final_chunk(monkeypatch, tmp_path, unescape):
    source = tmp_path / "archive.mbox"
    source.write_bytes(mail(b"x\n" * 1000, unescape))
    armed = {"replay": False, "cancelled": False}

    def after(kind, count):
        if armed["replay"] and count > 0 and kind == "read":
            armed["cancelled"] = True

    observe(monkeypatch, source, after)
    with closing(framer._frame_mbox(
        source, unescape=unescape,
        cancel_requested=lambda: armed["cancelled"],
        defer=lambda _index: True,
    )) as frames:
        _record, materialize = next(frames)
        assert materialize is not None
        armed["replay"] = True
        with pytest.raises(MboxCancelled):
            materialize()


def test_replay_cancellation_fires_after_empty_speculative_read_before_long_readline(monkeypatch, tmp_path):
    source = tmp_path / "archive.mbox"
    source.write_bytes(mail(b"a" * 70_000 + b"\n", "mboxrd"))
    armed = {"replay": False, "cancelled": False}
    events: list[str] = []

    def after(kind, count):
        if armed["replay"] and count > 0:
            events.append(kind)
            if kind == "read":
                armed["cancelled"] = True

    observe(monkeypatch, source, after)
    with closing(framer._frame_mbox(
        source, unescape="mboxrd",
        cancel_requested=lambda: armed["cancelled"],
        defer=lambda _index: True,
    )) as frames:
        _record, materialize = next(frames)
        assert materialize is not None
        armed["replay"] = True
        with pytest.raises(MboxCancelled):
            materialize()
    # Two header readlines followed by the speculative body read; must stop
    # right there instead of falling through to the 70 KiB fallback readline.
    assert events == ["readline", "readline", "read"]


@pytest.mark.parametrize("unescape", ["mboxcl", "mboxcl2"])
def test_length_framed_body_never_evaluates_envelope_regex(monkeypatch, tmp_path, unescape):
    source = tmp_path / "archive.mbox"
    short_postmark = b"From inside@example.test Thu Jun 11 00:38:38 2020\n"
    long_postmark = b"From long@example.test Thu Jun 11 00:38:38 2020 remote from " + b"r" * 5_000 + b"\n"
    body = long_postmark + short_postmark + b"plain line\n"
    source.write_bytes(mail(body, "mboxcl2") + mail(b"second\n", "mboxcl2"))
    checked: list[bytes] = []
    real_envelope = framer._ENVELOPE

    class SpyEnvelope:
        def fullmatch(self, data, *args):
            checked.append(data[args[0]:args[1]] if args else data)
            return real_envelope.fullmatch(data, *args)

    monkeypatch.setattr(framer, "_ENVELOPE", SpyEnvelope())
    with closing(framer._frame_mbox(source, unescape=unescape)) as frames:
        records = [record for record, _ in frames]
    assert len(records) == 2
    assert all(r.error_code is None and r.framing_diagnostic is None for r in records)
    assert long_postmark not in checked
    assert short_postmark not in checked
    # Only the actual outer record boundaries (and _framed_end validation) may be checked.
    assert all(item == POSTMARK for item in checked)

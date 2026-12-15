"""NUL normalization belongs at the snapshot boundary before analysis hashes text."""

import hashlib
from dataclasses import replace

import pytest

from dead_letter.analysis import Segment, message_from_snapshot, prepare_eml
from dead_letter.core.snapshot import SnapshotZone, read_snapshot
from tests.backend.test_analysis_eml import email_file


def test_eml_nul_removal_preserves_source_and_hashes_normalized_state(tmp_path):
    source = email_file(tmp_path, body="Please read Q1\0FY26\tand reply.")
    raw = source.read_bytes()
    prepared = prepare_eml(source)
    request = prepared.request
    [segment] = request.payload()["state"]["message"]["authored_segments"]
    assert segment["text"] == "Please read Q1FY26\tand reply."
    assert prepared.snapshot.source_sha256 == hashlib.sha256(raw).hexdigest()
    assert request.state_sha256 == hashlib.sha256(request.state_json.encode()).hexdigest()
    assert source.read_bytes() == raw
    clean = tmp_path / "clean"
    clean.mkdir()
    assert request.state_sha256 == prepare_eml(
        email_file(clean, body="Please read Q1FY26\tand reply."),
    ).request.state_sha256


def test_snapshot_projection_removes_only_nul_from_included_text(tmp_path):
    snapshot = read_snapshot(email_file(tmp_path))
    snapshot = replace(
        snapshot, subject="Sub\0ject", sender="Sen\0der", sent_at="D\0ate",
        to=("Recip\0ient",), cc=("Co\0py",),
        zones=(
            SnapshotZone("authored", "body", "A\0B\x01\t\r\n", "plain", "X\0Y", "D\0ate"),
            SnapshotZone("merged-header", "forward_header", "Fo\0rward", "plain"),
            SnapshotZone("merged-body", "forwarded_body", "Bo\0dy", "plain"),
            SnapshotZone("trailing-header", "forward_header", "Tr\0ailing header", "plain"),
        ),
    )
    message = message_from_snapshot(snapshot)
    assert (message.subject, message.sender, message.sent_at) == ("Subject", "Sender", "Date")
    assert (message.to, message.cc) == (("Recipient",), ("Copy",))
    assert [part.text for part in message.segments] == ["AB\x01\t\r\n", "Forward\n\nBody", "Trailing header"]
    assert (message.segments[0].author, message.segments[0].sent_at) == ("XY", "Date")
    assert message.segments[1].id == "merged-body"
    with pytest.raises(ValueError, match="^invalid_normalized_evidence$"):
        Segment("caller-supplied", "authored", "\0")

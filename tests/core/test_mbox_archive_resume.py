"""Resume with cooperative cancellation and compressed input (#272), synthetic only."""
from __future__ import annotations

import hashlib
import io
import json
import os
import sqlite3
import tarfile
import zipfile
from contextlib import closing
from pathlib import Path

import pytest
import yaml

from dead_letter.core import convert_mbox_archive
from dead_letter.core.mbox import MboxCancelled
from dead_letter.core.mbox_import import convert_mbox

POSTMARK = b"From sender@example.test Thu Jun 11 00:38:38 2020\n"
MAIL = b"".join(
    POSTMARK + f"From: a@example.test\nSubject: {n}\n\nBody {n}\n\n".encode() for n in range(3)
)


def _archive(path: Path, entries) -> Path:
    if path.suffix == ".zip":
        with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as out:
            for name, data in entries:
                out.writestr(name, data)
    else:
        with tarfile.open(path, "w:gz") as out:
            for name, data in entries:
                info = tarfile.TarInfo(name)
                info.size = len(data)
                out.addfile(info, io.BytesIO(data))
    return path


def _staging(tmp_path: Path) -> Path:
    staging = tmp_path / "staging"
    staging.mkdir(exist_ok=True)
    return staging


@pytest.mark.parametrize("timeout", [None, 30.0])
def test_cancelled_resume_retries_only_unfinished_records(tmp_path, timeout):
    source = tmp_path / "mail.mbox"
    source.write_bytes(MAIL)
    root = tmp_path / "out"
    stop = {"now": False}
    with closing(convert_mbox(
        source, output=root, bundles=True, resume=True, timeout_seconds=timeout,
        cancel_requested=lambda: stop["now"],
    )) as results:
        first = next(results)
        stop["now"] = True
        with pytest.raises(MboxCancelled):
            next(results)
    assert first.success and first.recovery == {"status": "new", "attempt": 1}
    kept = first.output.stat()
    rerun = list(convert_mbox(source, output=root, bundles=True, resume=True, timeout_seconds=timeout))
    assert [row.recovery["status"] for row in rerun] == ["reused", "new", "new"]
    assert all(row.success for row in rerun)
    assert rerun[0].output.stat().st_ino == kept.st_ino
    assert len(list(root.glob("*/message.md"))) == 3


def test_cancel_before_fingerprinting_leaves_no_output(tmp_path):
    source = tmp_path / "mail.mbox"
    source.write_bytes(MAIL)
    root = tmp_path / "out"
    with pytest.raises(MboxCancelled):
        next(convert_mbox(source, output=root, resume=True, cancel_requested=lambda: True))
    assert not root.exists()


def test_cancel_while_fingerprinting_stops_between_chunks(tmp_path):
    source = tmp_path / "mail.mbox"
    # Several hash chunks, so a cancel lands before the whole file is read.
    source.write_bytes(POSTMARK + b"Subject: big\n\n" + b"x" * (3 << 20) + b"\n")
    root = tmp_path / "out"
    calls = []

    def cancel():
        calls.append(None)
        return len(calls) >= 2

    with pytest.raises(MboxCancelled):
        next(convert_mbox(source, output=root, resume=True, cancel_requested=cancel))
    assert len(calls) == 2
    assert not root.exists()


@pytest.mark.parametrize("suffix", [".zip", ".tgz"])
def test_compressed_resume_restages_and_keeps_archive_provenance(tmp_path, suffix):
    container = _archive(tmp_path / ("takeout" + suffix), [
        ("Takeout/a.mbox", MAIL), ("Takeout/b.mbox", POSTMARK + b"Subject: b\n\nb\n"),
    ])
    root = tmp_path / "out"
    options = dict(member="Takeout/a.mbox", staging_dir=_staging(tmp_path), output=root, bundles=True, resume=True)
    with closing(convert_mbox_archive(container, **options)) as results:
        first = next(results)
    assert first.success and first.recovery["status"] == "new"
    # Each run stages to a new private path; the journal is bound to the archive.
    assert not list((tmp_path / "staging").iterdir())
    rerun = list(convert_mbox_archive(container, **options))
    assert [row.recovery["status"] for row in rerun] == ["reused", "new", "new"]
    assert not list((tmp_path / "staging").iterdir())
    for row in rerun:
        assert row.source.startswith("a.mbox#message-")
        assert row.mbox["archive"] == container.name
        assert row.mbox["container"]["member_name"] == "Takeout/a.mbox"
    front = yaml.safe_load(rerun[2].output.read_text().split("---", 2)[1])
    assert front["source_mbox"]["archive"] == container.name
    assert front["source_mbox"]["container"]["member_name"] == "Takeout/a.mbox"
    # Non-resumed output of the same member is byte-identical.
    plain = tmp_path / "plain"
    assert all(row.success for row in convert_mbox_archive(
        container, member="Takeout/a.mbox", staging_dir=_staging(tmp_path), output=plain, bundles=True,
    ))
    for message in plain.glob("*/message.md"):
        assert (root / message.relative_to(plain)).read_bytes() == message.read_bytes()


def test_compressed_resume_rejects_other_member_or_changed_archive(tmp_path):
    container = _archive(tmp_path / "takeout.zip", [("a.mbox", MAIL), ("b.mbox", MAIL)])
    root = tmp_path / "out"
    common = dict(staging_dir=_staging(tmp_path), output=root, bundles=True, resume=True)
    assert all(row.success for row in convert_mbox_archive(container, member="a.mbox", **common))
    [other] = list(convert_mbox_archive(container, member="b.mbox", **common))
    assert other.mbox is None and other.error["code"] == "mbox_resume_mismatch"
    moved = container.rename(tmp_path / "renamed.zip")
    [renamed] = list(convert_mbox_archive(moved, member="a.mbox", **common))
    assert renamed.error["code"] == "mbox_resume_mismatch"
    assert len(list(root.glob("*/message.md"))) == 3


@pytest.mark.skipif(os.name == "nt", reason="POSIX permission bits")
def test_compressed_resume_staging_stays_private(tmp_path):
    container = _archive(tmp_path / "takeout.zip", [("a.mbox", MAIL)])
    seen = []

    def check(path, written):
        seen.append(path.parent.stat().st_mode & 0o077)

    list(convert_mbox_archive(
        container, staging_dir=_staging(tmp_path), output=tmp_path / "out", bundles=True,
        resume=True, staging_check=check,
    ))
    assert seen and set(seen) == {0}


def _hash_spy(monkeypatch):
    from dead_letter.core import mbox_resume

    hashed = []
    real = mbox_resume._digest

    def spy(path, **kwargs):
        result = real(path, **kwargs)
        hashed.append((Path(path).name, result[0]))
        return result

    monkeypatch.setattr(mbox_resume, "_digest", spy)
    return hashed


def _big_mailbox(count=4, lines=20_000):
    # >2 MiB multi-MB member without creating hundreds of bundle directories.
    body = b"".join(b"Synthetic staged line %d.\n" % line for line in range(lines))
    return b"".join(POSTMARK + b"From: a@example.test\nSubject: %d\n\n" % n + body + b"\n" for n in range(count))


@pytest.mark.parametrize("suffix", [".zip", ".tgz"])
def test_compressed_resume_does_not_rehash_the_staged_member(tmp_path, monkeypatch, suffix):
    mailbox = _big_mailbox()
    assert len(mailbox) > 2 * 1024 * 1024
    source = _archive(tmp_path / f"mail{suffix}", [("Takeout/mail.mbox", mailbox)])
    hashed = _hash_spy(monkeypatch)
    rows = list(convert_mbox_archive(
        source, staging_dir=_staging(tmp_path), output=tmp_path / "out", bundles=True, resume=True,
    ))
    assert len(rows) == 4 and all(row.success for row in rows)
    # Outputs are still hashed for receipts; the multi-MB member never is.
    assert not [entry for entry in hashed if entry[0] == "member.mbox"]
    hashed.clear()
    rerun = list(convert_mbox_archive(
        source, staging_dir=_staging(tmp_path), output=tmp_path / "out", bundles=True, resume=True,
    ))
    assert [row.recovery["status"] for row in rerun] == ["reused"] * 4
    assert not [entry for entry in hashed if entry[0] == "member.mbox"]


def _tamper_before_resume(monkeypatch, change):
    from dead_letter.core import mbox_resume

    real = mbox_resume.convert_mbox_resumable

    def tampered(source, *args, **kwargs):
        change(source)
        return real(source, *args, **kwargs)

    monkeypatch.setattr(mbox_resume, "convert_mbox_resumable", tampered)


@pytest.mark.parametrize("change", ["rewrite_in_place", "replace"])
def test_tampered_staged_member_is_fully_rehashed(tmp_path, monkeypatch, change):
    original = MAIL
    tampered_bytes = MAIL.replace(b"Body 1", b"Evil 1")
    assert len(tampered_bytes) == len(original)

    def modify(path):
        if change == "replace":
            replacement = path.with_name("replacement")
            replacement.write_bytes(tampered_bytes)
            os.replace(replacement, path)
        else:
            # Same inode and size; only the modification time differs. Set it
            # explicitly: coarse filesystem clocks may not move it on their own.
            before = path.stat()
            path.write_bytes(tampered_bytes)
            os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns + 1_000_000))

    source = _archive(tmp_path / "mail.zip", [("mail.mbox", original)])
    _tamper_before_resume(monkeypatch, modify)
    hashed = _hash_spy(monkeypatch)
    rows = list(convert_mbox_archive(source, staging_dir=_staging(tmp_path), output=tmp_path / "out", resume=True))
    # The staging digest no longer describes the file, so every byte is hashed.
    assert ("member.mbox", len(tampered_bytes)) in hashed
    with sqlite3.connect(tmp_path / "out" / ".dead-letter-resume" / "journal.sqlite3") as db:
        contract = json.loads(db.execute("SELECT contract FROM meta").fetchone()[0])
    assert contract["sha256"] == hashlib.sha256(tampered_bytes).hexdigest()
    assert contract["archive"]["member_sha256"] == hashlib.sha256(original).hexdigest()
    assert all(row.success for row in rows)


def test_forged_or_foreign_fingerprint_falls_back_to_full_hash(tmp_path):
    from dead_letter.core import mbox_resume

    member = tmp_path / "member.mbox"
    member.write_bytes(MAIL)
    info = member.stat()
    signature = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)
    genuine = mbox_resume.StagedDigest(signature, len(MAIL), "0" * 64)
    assert mbox_resume._staged_digest(member, genuine) == (len(MAIL), "0" * 64)
    for forged in (
        mbox_resume.StagedDigest((*signature[:3], signature[3] + 1), len(MAIL), "0" * 64),
        mbox_resume.StagedDigest((signature[0], signature[1] + 1, *signature[2:]), len(MAIL), "0" * 64),
        mbox_resume.StagedDigest(signature, len(MAIL) + 1, "0" * 64),
        mbox_resume.StagedDigest(signature, len(MAIL), "not-a-digest"),
        {"signature": signature, "size": len(MAIL), "sha256": "0" * 64},
    ):
        assert mbox_resume._staged_digest(member, forged) is None
    link = tmp_path / "link.mbox"
    link.symlink_to(member)
    assert mbox_resume._staged_digest(link, genuine) is None


def test_zero_inode_staged_digest_falls_back_and_digest_is_unsupported(tmp_path, monkeypatch):
    from dead_letter.core import mbox_resume

    member = tmp_path / "member.mbox"
    member.write_bytes(MAIL)
    info = member.stat()
    zero_signature = (info.st_dev, 0, info.st_size, info.st_mtime_ns)
    staged = mbox_resume.StagedDigest(zero_signature, len(MAIL), "0" * 64)

    real_lstat = Path.lstat
    real_fstat = os.fstat

    def zero_lstat(self: Path, *args, **kwargs):
        value = real_lstat(self, *args, **kwargs)
        if self == member:
            return os.stat_result((value.st_mode, 0, *tuple(value)[2:10]))
        return value

    def zero_fstat(fd: int):
        value = real_fstat(fd)
        if value.st_ino == info.st_ino and value.st_dev == info.st_dev:
            return os.stat_result((value.st_mode, 0, *tuple(value)[2:10]))
        return value

    with monkeypatch.context() as patched:
        patched.setattr(Path, "lstat", zero_lstat)
        patched.setattr(os, "fstat", zero_fstat)

        assert mbox_resume._staged_digest(member, staged) is None
        with pytest.raises(mbox_resume.MboxResumeError, match="without inode numbers") as caught_before:
            mbox_resume._digest(member)
        assert caught_before.value.code == "mbox_resume_unsupported"

    # Also verify the post-open fstat zero-inode check raises mbox_resume_unsupported.
    monkeypatch.setattr(os, "fstat", zero_fstat)
    with pytest.raises(mbox_resume.MboxResumeError, match="without inode numbers") as caught_opened:
        mbox_resume._digest(member)
    assert caught_opened.value.code == "mbox_resume_unsupported"


def test_framing_rechecks_the_staged_identity_on_its_descriptor(tmp_path):
    from dead_letter.core import mbox as framer
    from dead_letter.core.mbox import MboxFormatError

    member = tmp_path / "member.mbox"
    member.write_bytes(MAIL)
    info = member.stat()
    good = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)
    with closing(framer._frame_mbox(member, expected_signature=good)) as frames:
        assert len(list(frames)) == 3
    with closing(framer._frame_mbox(member, expected_signature=(*good[:3], good[3] - 1))) as frames:
        with pytest.raises(MboxFormatError):
            next(frames)


def test_public_entry_points_do_not_accept_a_fingerprint(tmp_path):
    source = tmp_path / "mail.mbox"
    source.write_bytes(MAIL)
    with pytest.raises(TypeError):
        list(convert_mbox(source, output=tmp_path / "out", resume=True, staged=object()))
    archive = _archive(tmp_path / "mail.zip", [("mail.mbox", MAIL)])
    with pytest.raises(TypeError):
        list(convert_mbox_archive(archive, output=tmp_path / "out2", resume=True, staged=object()))

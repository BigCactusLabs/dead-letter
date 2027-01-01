"""Real filesystem/process tests of the stdlib-only resume journal."""

import importlib.util
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
import warnings
from contextlib import closing
from pathlib import Path

import pytest

# Load the persistence layer by path. Its _rename import still runs
# dead_letter/core/__init__.py, so this loads the conversion pipeline too.
MODULE = Path(__file__).resolve().parents[2] / "src/dead_letter/core/mbox_resume.py"
spec = importlib.util.spec_from_file_location("resume_journal_test", MODULE)
resume = importlib.util.module_from_spec(spec)
spec.loader.exec_module(resume)
IDENTITY = {"index": 1, "sha256": "a" * 64, "message_offset": 50, "end_offset": 99}
CONTRACT = {"schema": 1, "source": "synthetic"}
PAYLOAD = b"Synthetic complete markdown\n"


def database(root, suffix=""):
    return root / ".dead-letter-resume" / f"journal.sqlite3{suffix}"


def header_mode(root):
    """The header's read and write versions: (1, 1) rollback journal, (2, 2) WAL."""
    return tuple(database(root).read_bytes()[18:20])


def saved_rows(root, scratch, *, wal=True):
    """What a later run would find, read from a copy so nothing is recovered in place."""
    scratch.mkdir()
    for suffix in ("", "-wal") if wal else ("",):
        if database(root, suffix).exists():
            shutil.copyfile(database(root, suffix), scratch / f"journal.sqlite3{suffix}")
    with closing(sqlite3.connect(scratch / "journal.sqlite3")) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='records'").fetchone():
            return []
        return db.execute("SELECT id, phase, attempt FROM records ORDER BY id").fetchall()


def to_rollback_journal(root):
    with closing(sqlite3.connect(database(root))) as db:
        assert db.execute("PRAGMA journal_mode=DELETE").fetchone() == ("delete",)
    assert header_mode(root) == (1, 1)


def fill_disk(journal, phase):
    """Make SQLite itself report SQLITE_FULL while it writes ``phase``.

    A temporary trigger needs pages beyond the database's page limit. Both
    belong to this connection only, so the next run has room again.
    """
    event = "INSERT" if phase == "started" else "UPDATE"
    journal.db.execute(f"""CREATE TEMP TRIGGER fill AFTER {event} ON main.records WHEN NEW.phase='{phase}'
        BEGIN INSERT INTO records VALUES (9999, zeroblob(1000000), 'filler', 1, NULL, NULL, NULL); END""")
    [pages] = journal.db.execute("PRAGMA page_count").fetchone()
    journal.db.execute(f"PRAGMA max_page_count={pages}")


def assert_sanitized(error, code, root):
    assert error.code == "mbox_resume_io_error"
    assert code in error.message
    for private in (str(root), ".dead-letter-resume", "journal.sqlite3", "disk is full", "disk I/O"):
        assert private not in str(error)


def faulty_connection(monkeypatch, statement, fault):
    """Run ``fault`` instead of ``statement`` on every connection opened from here on."""
    real = sqlite3.connect

    class Faulty(sqlite3.Connection):
        def execute(self, sql, *args):
            return fault(super().execute) if sql == statement else super().execute(sql, *args)

    monkeypatch.setattr(resume.sqlite3, "connect", lambda *args, **kwargs: real(*args, factory=Faulty, **kwargs))


def prepared(journal):
    attempt = journal.start(IDENTITY)
    output = journal.stage(IDENTITY) / journal.name(IDENTITY)
    output.write_bytes(PAYLOAD)
    journal.prepare(IDENTITY, {"state": "normal"})
    return attempt


def test_prepared_recovery_and_reuse(tmp_path):
    with resume.ResumeJournal(tmp_path, CONTRACT) as journal:
        prepared(journal)
    with resume.ResumeJournal(tmp_path, CONTRACT) as journal:
        output, receipt, status, attempt = journal.recover(IDENTITY)
        assert output.read_bytes() == PAYLOAD
        assert (status, attempt) == ("recovered", 1)
        assert receipt == {"diagnostics": {"state": "normal"}}
        assert not journal.stage(IDENTITY).exists()
        assert journal.recover(IDENTITY)[2:] == ("reused", 1)
    assert len(list(tmp_path.glob("*.md"))) == 1


def test_changed_source_or_options_rejected(tmp_path):
    with resume.ResumeJournal(tmp_path, CONTRACT) as journal:
        prepared(journal)
    with pytest.raises(resume.MboxResumeError, match="mbox_resume_mismatch"):
        with resume.ResumeJournal(tmp_path, {**CONTRACT, "options": "different"}):
            pytest.fail("must reject mismatched contract")
    with resume.ResumeJournal(tmp_path, CONTRACT) as journal:
        assert journal.load(IDENTITY)["phase"] == "prepared"


def test_foreign_output_never_overwritten(tmp_path):
    with resume.ResumeJournal(tmp_path, CONTRACT) as journal:
        output = tmp_path / journal.name(IDENTITY)
        output.write_bytes(b"user file")
        with pytest.raises(resume.MboxResumeError, match="without a reusable receipt"):
            journal.start(IDENTITY)
        assert output.read_bytes() == b"user file"
        assert journal.load(IDENTITY) is None


@pytest.mark.parametrize("phase", ["prepared", "complete"])
def test_modified_output_is_a_conflict(tmp_path, phase):
    with resume.ResumeJournal(tmp_path, CONTRACT) as journal:
        prepared(journal)
        if phase == "complete":
            journal.recover(IDENTITY)
        output = tmp_path / journal.name(IDENTITY)
        output.write_bytes(b"user changes")
        with pytest.raises(resume.MboxResumeError, match="was modified"):
            journal.recover(IDENTITY)
        assert output.read_bytes() == b"user changes"


def test_missing_completed_output_retries(tmp_path):
    with resume.ResumeJournal(tmp_path, CONTRACT) as journal:
        prepared(journal)
        output = journal.recover(IDENTITY)[0]
        output.unlink()
        assert journal.recover(IDENTITY) is None
        assert prepared(journal) == 2
        assert journal.recover(IDENTITY)[0].read_bytes() == PAYLOAD


def test_failed_attempt_retries_and_keeps_count(tmp_path):
    with resume.ResumeJournal(tmp_path, CONTRACT) as journal:
        journal.start(IDENTITY)
        journal.failed(IDENTITY, {"code": "conversion_error"})
        assert journal.load(IDENTITY)["phase"] == "failed"
        assert prepared(journal) == 2


def test_owned_partial_staging_is_replaced_not_published(tmp_path):
    with resume.ResumeJournal(tmp_path, CONTRACT) as journal:
        journal.start(IDENTITY)
        pending = journal.stage(IDENTITY) / journal.name(IDENTITY)
        pending.write_bytes(b"partial")
    with resume.ResumeJournal(tmp_path, CONTRACT) as journal:
        assert journal.recover(IDENTITY) is None
        assert prepared(journal) == 2
        assert journal.recover(IDENTITY)[0].read_bytes() == PAYLOAD


def test_unknown_staging_file_is_not_deleted(tmp_path):
    with resume.ResumeJournal(tmp_path, CONTRACT) as journal:
        journal.start(IDENTITY)
        unexpected = journal.stage(IDENTITY) / "user-file.txt"
        unexpected.write_text("keep")
        with pytest.raises(resume.MboxResumeError, match="Unexpected files"):
            journal.start(IDENTITY)
        assert unexpected.read_text() == "keep"


def test_modified_prepared_artifact_not_published(tmp_path):
    with resume.ResumeJournal(tmp_path, CONTRACT) as journal:
        prepared(journal)
        pending = journal.stage(IDENTITY) / journal.name(IDENTITY)
        pending.write_bytes(b"changed")
        with pytest.raises(resume.MboxResumeError, match="artifact was modified"):
            journal.recover(IDENTITY)
        assert not list(tmp_path.glob("*.md"))


@pytest.mark.parametrize("bad_identity", [
    {**IDENTITY, "sha256": "../outside"}, {**IDENTITY, "index": True},
    {**IDENTITY, "index": -1}, {**IDENTITY, "index": 2**70},
])
def test_invalid_record_cannot_choose_paths(tmp_path, bad_identity):
    with resume.ResumeJournal(tmp_path, CONTRACT) as journal:
        with pytest.raises(resume.MboxResumeError, match="Invalid resume record"):
            journal.start(bad_identity)


def test_changed_offsets_cannot_reuse(tmp_path):
    with resume.ResumeJournal(tmp_path, CONTRACT) as journal:
        prepared(journal)
        with pytest.raises(resume.MboxResumeError, match="identity or phase"):
            journal.recover({**IDENTITY, "end_offset": 100})


@pytest.mark.parametrize("column,value", [
    ("phase", "unknown"), ("attempt", -1), ("digest", "../outside"),
    ("size", -1), ("receipt", "{}"), ("receipt", "null"),
    ("receipt", '{"diagnostics": [], "output": "../outside"}'),
])
def test_corrupt_receipts_fail_closed(tmp_path, column, value):
    with resume.ResumeJournal(tmp_path, CONTRACT) as journal:
        prepared(journal)
        with journal.db:
            journal.db.execute(f"UPDATE records SET {column}=?", (value,))
        with pytest.raises(resume.MboxResumeError):
            journal.recover(IDENTITY)
        assert not list(tmp_path.glob("*.md"))


def test_oversized_receipt_withholds_output(tmp_path):
    with resume.ResumeJournal(tmp_path, CONTRACT) as journal:
        journal.start(IDENTITY)
        (journal.stage(IDENTITY) / journal.name(IDENTITY)).write_bytes(PAYLOAD)
        with pytest.raises(resume.MboxResumeError, match="receipt exceeds"):
            journal.prepare(IDENTITY, {"huge": "x" * resume.MAX_RECEIPT_BYTES})
        assert journal.load(IDENTITY)["phase"] == "started"
        assert not list(tmp_path.glob("*.md"))


def test_no_link_support_never_falls_back_to_copy(tmp_path, monkeypatch):
    with resume.ResumeJournal(tmp_path, CONTRACT) as journal:
        prepared(journal)
        def no_link(*args, **kwargs):
            raise OSError("unsupported")
        monkeypatch.setattr(resume.os, "link", no_link)
        with pytest.raises(OSError, match="unsupported"):
            journal.recover(IDENTITY)
        assert journal.load(IDENTITY)["phase"] == "prepared"
        assert not list(tmp_path.glob("*.md"))


def test_publication_race_preserves_competing_file(tmp_path, monkeypatch):
    with resume.ResumeJournal(tmp_path, CONTRACT) as journal:
        prepared(journal)
        def racing_link(src, dst):
            Path(dst).write_bytes(b"someone else's file")
            raise FileExistsError()
        monkeypatch.setattr(resume.os, "link", racing_link)
        with pytest.raises(resume.MboxResumeError, match="changed during publication"):
            journal.recover(IDENTITY)
        assert (tmp_path / journal.name(IDENTITY)).read_bytes() == b"someone else's file"


@pytest.mark.skipif(os.name == "nt", reason="symlink creation requires separate Windows privilege")
@pytest.mark.parametrize("target", ["output", "database", "lock", "stage"])
def test_links_are_rejected_without_touching_target(tmp_path, target):
    root = tmp_path / "out"
    outside = tmp_path / "outside"
    outside.write_bytes(PAYLOAD)
    with resume.ResumeJournal(root, CONTRACT) as journal:
        prepared(journal)
        if target == "output":
            (root / journal.name(IDENTITY)).symlink_to(outside)
            with pytest.raises(resume.MboxResumeError):
                journal.recover(IDENTITY)
        elif target == "stage":
            journal._cleanup(IDENTITY)
            journal.stage(IDENTITY).symlink_to(tmp_path, target_is_directory=True)
            with pytest.raises(resume.MboxResumeError):
                journal.recover(IDENTITY)
    if target in {"database", "lock"}:
        linked = root / ".dead-letter-resume" / ("journal.sqlite3" if target == "database" else "lock")
        linked.unlink()
        linked.symlink_to(outside)
        with pytest.raises(resume.MboxResumeError):
            with resume.ResumeJournal(root, CONTRACT):
                pytest.fail("must reject linked state")
    assert outside.read_bytes() == PAYLOAD


# Child timing (#399). The parent kills the child at CHILD_LIMIT seconds after
# spawn. The child dumps every thread's stack and exits at CHILD_DUMP seconds
# after spawn, measured from the parent's clock so a slow interpreter start
# cannot push the dump past the kill. Each phase mark goes to stderr.
# The limit only guards against a hang; it is not a performance assertion. It is
# 60 s because other projects have measured Python starts of 7 s or more and
# first-read stalls of 18 s on hosted Windows runners, and CPython's own tests
# allow 30 s before calling an operation too long. A child slower than
# CHILD_SLOW still passes with a warning, which keeps the evidence of slow runs.
CHILD_LIMIT = 60
CHILD_DUMP = 50
CHILD_SLOW = 5

BOOTSTRAP = """
import faulthandler, sys, time
spawned = float(sys.argv[6])
faulthandler.dump_traceback_later(max(0.5, spawned + float(sys.argv[7]) - time.time()), exit=True)
def mark(label):
    print(f'{time.time() - spawned:7.3f}s {label}', file=sys.stderr, flush=True)
mark('interpreter started')
import importlib.util, json, os
from pathlib import Path
spec = importlib.util.spec_from_file_location('resume_child', sys.argv[1])
m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
mark('module loaded')
root = Path(sys.argv[2]); point = sys.argv[3]
i = json.loads(sys.argv[4]); contract = json.loads(sys.argv[5])
with m.ResumeJournal(root, contract) as j:
    mark('journal opened')
    if point == 'lock':
        (root / 'ready').touch()
        time.sleep(60)
    j.start(i)
    mark('started')
    p = j.stage(i) / j.name(i)
    if point == 'started': os._exit(77)
    p.write_bytes(b'Synthetic complete markdown\\n')
    mark('staged')
    if point == 'staged': os._exit(77)
    j.prepare(i, {'state': 'normal'})
    mark('prepared')
    if point == 'prepared': os._exit(77)
    original = m.os.link
    def crash_after_link(src, dst):
        original(src, dst)
        os._exit(77)
    if point == 'published': m.os.link = crash_after_link
    def exit_committed(identity):
        mark('committed')
        os._exit(77)
    if point == 'committed': j._cleanup = exit_committed
    j.recover(i)
    mark('recovered')
    os._exit(77)
"""


def command(root, point):
    return [sys.executable, "-c", BOOTSTRAP, str(MODULE), str(root), point,
            json.dumps(IDENTITY), json.dumps(CONTRACT), repr(time.time()), str(CHILD_DUMP)]


def run_child(root, point):
    started = time.monotonic()
    try:
        result = subprocess.run(command(root, point), timeout=CHILD_LIMIT, capture_output=True)
    except subprocess.TimeoutExpired as exc:
        stderr = (exc.stderr or b"").decode(errors="replace")
        pytest.fail(f"{point} child still running after {CHILD_LIMIT}s; its stderr:\n{stderr}")
    stderr = result.stderr.decode(errors="replace")
    assert result.returncode == 77, stderr
    elapsed = time.monotonic() - started
    if elapsed > CHILD_SLOW:
        # Passing but slow: keep the phase times in the CI log (#399).
        warnings.warn(f"{point} child took {elapsed:.1f}s (#399):\n{stderr}", stacklevel=2)


@pytest.mark.parametrize("point", ["started", "staged", "prepared", "published", "committed"])
def test_process_death_reconciles_every_publication_boundary(tmp_path_factory, tmp_path, point):
    run_child(tmp_path, point)
    # The commit survives only in the -wal the dead process left behind.
    assert database(tmp_path, "-wal").stat().st_size > 0
    assert not database(tmp_path, "-shm").exists()
    phase = {"staged": "started", "published": "prepared", "committed": "complete"}.get(point, point)
    scratch = tmp_path_factory.mktemp("copies")
    assert saved_rows(tmp_path, scratch / "with") == [(1, phase, 1)]
    assert saved_rows(tmp_path, scratch / "without", wal=False) == []
    with resume.ResumeJournal(tmp_path, CONTRACT) as journal:
        assert not database(tmp_path, "-shm").exists()
        recovered = journal.recover(IDENTITY)
        if point in {"started", "staged"}:
            assert recovered is None
            assert prepared(journal) == 2
            recovered = journal.recover(IDENTITY)
        else:
            assert recovered is not None
            assert recovered[3] == 1  # No second conversion attempt.
        assert recovered[0].read_bytes() == PAYLOAD
        assert journal.load(IDENTITY)["phase"] == "complete"
        assert not journal.stage(IDENTITY).exists()
        assert len(list(tmp_path.glob("*.md"))) == 1
        recovered_row = {**journal.load(IDENTITY), "attempt": None}
    assert sorted(path.name for path in database(tmp_path).parent.iterdir()) == ["journal.sqlite3", "lock"]
    uninterrupted = tmp_path_factory.mktemp("uninterrupted")
    with resume.ResumeJournal(uninterrupted, CONTRACT) as journal:
        prepared(journal)
        assert journal.recover(IDENTITY)[0].read_bytes() == recovered[0].read_bytes()
        assert {**journal.load(IDENTITY), "attempt": None} == recovered_row


def test_lock_rejects_second_process_and_releases_after_kill(tmp_path):
    import time
    child = subprocess.Popen(command(tmp_path, "lock"), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        deadline = time.monotonic() + 10
        while not (tmp_path / "ready").exists():
            assert child.poll() is None
            assert time.monotonic() < deadline
            time.sleep(0.01)
        with pytest.raises(resume.MboxResumeError, match="mbox_resume_busy"):
            with resume.ResumeJournal(tmp_path, CONTRACT):
                pytest.fail("must not admit a second writer")
    finally:
        child.kill()
        child.communicate(timeout=10)
    with resume.ResumeJournal(tmp_path, CONTRACT) as journal:
        prepared(journal)
        assert journal.recover(IDENTITY)[0].read_bytes() == PAYLOAD


def plant(path, kind, outside):
    if kind == "directory":
        path.mkdir()
    elif kind == "fifo":
        os.mkfifo(path)
    else:
        path.symlink_to(outside if kind == "link" else outside.with_name("missing"))


@pytest.mark.parametrize("kind", [
    "directory", *(pytest.param(kind, marks=pytest.mark.skipif(os.name == "nt", reason="needs POSIX links and FIFOs"))
                   for kind in ("link", "dangling", "fifo")),
])
@pytest.mark.parametrize("suffix", ["-wal", "-shm", "-journal"])
@pytest.mark.parametrize("existing", [True, False])
def test_planted_sidecars_are_refused_before_sqlite_opens(tmp_path, monkeypatch, existing, suffix, kind):
    root, outside = tmp_path / "out", tmp_path / "outside"
    outside.write_bytes(PAYLOAD)
    if existing:
        with resume.ResumeJournal(root, CONTRACT) as journal:
            prepared(journal)
        before = database(root).read_bytes()
    else:
        database(root).parent.mkdir(parents=True)
    planted = database(root, suffix)
    plant(planted, kind, outside)
    info = planted.lstat()
    with monkeypatch.context() as patch:
        patch.setattr(resume.sqlite3, "connect", lambda *args, **kwargs: pytest.fail("SQLite must not be opened"))
        with pytest.raises(resume.MboxResumeError) as caught:
            with resume.ResumeJournal(root, CONTRACT):
                pytest.fail("must reject a planted sidecar")
    assert caught.value.code == "mbox_resume_conflict"
    assert caught.value.message == "Resume database files must be regular files"
    assert outside.read_bytes() == PAYLOAD and not outside.with_name("missing").exists()
    assert os.path.samestat(planted.lstat(), info)
    if existing:
        assert database(root).read_bytes() == before
        planted.rmdir() if kind == "directory" else planted.unlink()
        with resume.ResumeJournal(root, CONTRACT) as journal:
            assert journal.recover(IDENTITY)[2] == "recovered"
    else:
        assert not database(root).exists()


@pytest.mark.parametrize("defect", ["mismatch", "no-contract", "no-meta-table"])
def test_refused_journal_keeps_its_journal_mode(tmp_path, defect):
    with resume.ResumeJournal(tmp_path, CONTRACT) as journal:
        prepared(journal)
    to_rollback_journal(tmp_path)
    if defect != "mismatch":
        with closing(sqlite3.connect(database(tmp_path))) as db, db:
            db.execute("DELETE FROM meta" if defect == "no-contract" else "DROP TABLE meta")
    before = database(tmp_path).read_bytes()
    contract = {**CONTRACT, "options": "different"} if defect == "mismatch" else CONTRACT
    with pytest.raises(resume.MboxResumeError) as caught:
        with resume.ResumeJournal(tmp_path, contract):
            pytest.fail("must refuse this journal")
    assert caught.value.code == ("mbox_resume_mismatch" if defect == "mismatch" else "mbox_resume_conflict")
    assert header_mode(tmp_path) == (1, 1)
    assert database(tmp_path).read_bytes() == before
    for suffix in ("-wal", "-shm", "-journal"):
        assert not database(tmp_path, suffix).exists()


def test_matching_rollback_journal_database_is_switched_and_resumed(tmp_path):
    with resume.ResumeJournal(tmp_path, CONTRACT) as journal:
        prepared(journal)
    to_rollback_journal(tmp_path)
    with resume.ResumeJournal(tmp_path, CONTRACT) as journal:
        assert journal.recover(IDENTITY)[2:] == ("recovered", 1)
    assert header_mode(tmp_path) == (2, 2)


def test_mismatch_after_a_crash_keeps_the_committed_receipts(tmp_path):
    run_child(tmp_path, "prepared")
    db_before = database(tmp_path).read_bytes()
    wal_before = database(tmp_path, "-wal").read_bytes()
    assert len(wal_before) > 0
    with pytest.raises(resume.MboxResumeError, match="mbox_resume_mismatch"):
        with resume.ResumeJournal(tmp_path, {**CONTRACT, "options": "different"}):
            pytest.fail("the contract is readable only through the -wal file")
    assert database(tmp_path).read_bytes() == db_before
    assert database(tmp_path, "-wal").read_bytes() == wal_before
    with resume.ResumeJournal(tmp_path, CONTRACT) as journal:
        assert journal.recover(IDENTITY)[2:] == ("recovered", 1)


@pytest.mark.parametrize("existing", [False, True])
def test_refused_wal_falls_back_to_delete_with_extra(tmp_path, monkeypatch, existing):
    if existing:
        with resume.ResumeJournal(tmp_path, CONTRACT) as journal:
            journal.start(IDENTITY)
        to_rollback_journal(tmp_path)
    faulty_connection(monkeypatch, "PRAGMA journal_mode=WAL", lambda execute: execute("SELECT 'delete'"))
    with resume.ResumeJournal(tmp_path, CONTRACT) as journal:
        assert journal.db.execute("PRAGMA journal_mode").fetchone() == ("delete",)
        assert journal.db.execute("PRAGMA synchronous").fetchone() == (3,)  # EXTRA, never FULL (2).
        assert prepared(journal) == (2 if existing else 1)
        assert journal.recover(IDENTITY)[0].read_bytes() == PAYLOAD
        assert not database(tmp_path, "-wal").exists()
    assert header_mode(tmp_path) == (1, 1)
    assert sorted(path.name for path in database(tmp_path).parent.iterdir()) == ["journal.sqlite3", "lock"]


def test_every_transition_is_its_own_durable_commit_without_shared_memory(tmp_path_factory, tmp_path):
    scratch = tmp_path_factory.mktemp("copies")
    with resume.ResumeJournal(tmp_path, CONTRACT) as journal:
        pragma = {name: journal.db.execute(f"PRAGMA {name}").fetchone()[0]
                  for name in ("journal_mode", "locking_mode", "synchronous", "wal_autocheckpoint")}
        assert pragma == {
            "journal_mode": "wal", "locking_mode": "exclusive", "synchronous": 2, "wal_autocheckpoint": 1000,
        }

        def committed(phase, attempt=1):
            assert not database(tmp_path, "-shm").exists()
            assert not journal.db.in_transaction
            assert saved_rows(tmp_path, scratch / f"{phase}-{attempt}") == [(1, phase, attempt)]

        journal.start(IDENTITY)
        committed("started")
        journal.failed(IDENTITY, {"code": "conversion_error"})
        committed("failed")
        journal.start(IDENTITY)
        committed("started", 2)
        (journal.stage(IDENTITY) / journal.name(IDENTITY)).write_bytes(PAYLOAD)
        journal.prepare(IDENTITY, None)
        committed("prepared", 2)
        journal.recover(IDENTITY)
        committed("complete", 2)
        assert database(tmp_path, "-wal").stat().st_size > 0
        with closing(sqlite3.connect(database(tmp_path), timeout=0)) as second:
            with pytest.raises(sqlite3.OperationalError) as caught:
                second.execute("SELECT * FROM records")
        assert caught.value.sqlite_errorname == "SQLITE_BUSY"
    assert sorted(path.name for path in database(tmp_path).parent.iterdir()) == ["journal.sqlite3", "lock"]
    assert saved_rows(tmp_path, scratch / "closed", wal=False) == [(1, "complete", 2)]


def test_reopening_a_wal_database_creates_no_shared_memory(tmp_path, monkeypatch):
    with resume.ResumeJournal(tmp_path, CONTRACT) as journal:
        prepared(journal)
    assert header_mode(tmp_path) == (2, 2)
    real, seen = sqlite3.connect, []

    class Watched(sqlite3.Connection):
        def execute(self, sql, *args):
            cursor = super().execute(sql, *args)
            # SQLite removes the file again on close, so look after every statement.
            seen.append(sql)
            assert not database(tmp_path, "-shm").exists(), sql
            return cursor

    monkeypatch.setattr(resume.sqlite3, "connect", lambda *args, **kwargs: real(*args, factory=Watched, **kwargs))
    with resume.ResumeJournal(tmp_path, CONTRACT) as journal:
        assert journal.recover(IDENTITY)[2] == "recovered"
    with pytest.raises(resume.MboxResumeError, match="mbox_resume_mismatch"):
        with resume.ResumeJournal(tmp_path, {**CONTRACT, "options": "different"}):
            pytest.fail("must reject mismatched contract")
    assert "PRAGMA locking_mode=EXCLUSIVE" in seen
    assert sorted(path.name for path in database(tmp_path).parent.iterdir()) == ["journal.sqlite3", "lock"]


def test_long_runs_checkpoint_while_open(tmp_path_factory, tmp_path):
    filler = {**IDENTITY, "filler": "x" * 200_000}
    with resume.ResumeJournal(tmp_path, CONTRACT) as journal:
        for _ in range(40):
            journal.start(filler)
        assert database(tmp_path, "-wal").stat().st_size < 6_000_000  # Of 8 MB written.
        assert not database(tmp_path, "-shm").exists()
        assert saved_rows(tmp_path, tmp_path_factory.mktemp("copy") / "open") == [(1, "started", 40)]


def test_missing_wal_after_a_crash_is_a_conflict_not_an_overwrite(tmp_path):
    run_child(tmp_path, "committed")
    database(tmp_path, "-wal").unlink()
    [output] = tmp_path.glob("*.md")
    with resume.ResumeJournal(tmp_path, CONTRACT) as journal:
        assert journal.recover(IDENTITY) is None
        with pytest.raises(resume.MboxResumeError, match="without a reusable receipt"):
            journal.start(IDENTITY)
    assert output.read_bytes() == PAYLOAD


@pytest.mark.parametrize("phase", ["started", "prepared", "complete"])
def test_disk_full_keeps_earlier_commits_and_resumes(tmp_path_factory, tmp_path, phase):
    with pytest.raises(resume.MboxResumeError) as caught:
        with resume.ResumeJournal(tmp_path, CONTRACT) as journal:
            if phase != "started":
                journal.start(IDENTITY)
                (journal.stage(IDENTITY) / journal.name(IDENTITY)).write_bytes(PAYLOAD)
            if phase == "complete":
                journal.prepare(IDENTITY, {"state": "normal"})
            fill_disk(journal, phase)
            try:
                {"started": lambda: journal.start(IDENTITY),
                 "prepared": lambda: journal.prepare(IDENTITY, {"state": "normal"}),
                 "complete": lambda: journal.recover(IDENTITY)}[phase]()
            finally:
                assert not journal.db.in_transaction
    assert_sanitized(caught.value, "SQLITE_FULL", tmp_path)
    assert caught.value.__cause__.sqlite_errorname == "SQLITE_FULL"
    # The -wal still holds every earlier commit and nothing of the failed one.
    assert database(tmp_path, "-wal").stat().st_size > 0
    earlier = {"started": [], "prepared": [(1, "started", 1)], "complete": [(1, "prepared", 1)]}[phase]
    assert saved_rows(tmp_path, tmp_path_factory.mktemp("copy") / "failed") == earlier
    with resume.ResumeJournal(tmp_path, CONTRACT) as journal:
        recovered = journal.recover(IDENTITY)
        assert (recovered is not None) is (phase == "complete")
        if recovered is None:
            assert prepared(journal) == (1 if phase == "started" else 2)
            recovered = journal.recover(IDENTITY)
        assert recovered[0].read_bytes() == PAYLOAD
    assert not database(tmp_path, "-wal").exists()


def sqlite_error(name):
    error = sqlite3.OperationalError("disk is full at /private/path")
    error.sqlite_errorname = name
    return error


@pytest.mark.parametrize("active", [False, True])
def test_failed_checkpoint_on_close_keeps_wal_and_never_masks(tmp_path_factory, tmp_path, monkeypatch, active):
    attempted = []

    def full(execute):
        attempted.append(True)
        raise sqlite_error("SQLITE_FULL")

    with monkeypatch.context() as patch:
        faulty_connection(patch, "PRAGMA wal_checkpoint(TRUNCATE)", full)
        with pytest.raises(RuntimeError if active else resume.MboxResumeError) as caught:
            with resume.ResumeJournal(tmp_path, CONTRACT) as journal:
                prepared(journal)
                if active:
                    journal.db.execute("BEGIN")
                    journal.db.execute("DELETE FROM records")
                    raise RuntimeError("the import's own error")
    assert attempted == ([] if active else [True])
    if not active:
        assert_sanitized(caught.value, "SQLITE_FULL", tmp_path)
    # Abnormal exits (including non-SQLite exceptions) must keep -wal untouched
    # instead of letting sqlite3_close() run an unchecked implicit checkpoint.
    assert database(tmp_path, "-wal").stat().st_size > 0
    assert saved_rows(tmp_path, tmp_path_factory.mktemp("copy") / "failed") == [(1, "prepared", 1)]
    with resume.ResumeJournal(tmp_path, CONTRACT) as journal:
        assert journal.recover(IDENTITY)[2:] == ("recovered", 1)
    assert not database(tmp_path, "-wal").exists()


@pytest.mark.parametrize("row", ["1, 5, 0", "0, 5, 4"])
def test_incomplete_checkpoint_is_reported(tmp_path, monkeypatch, row):
    with monkeypatch.context() as patch:
        faulty_connection(patch, "PRAGMA wal_checkpoint(TRUNCATE)", lambda execute: execute(f"SELECT {row}"))
        with pytest.raises(resume.MboxResumeError, match="checkpoint did not finish") as caught:
            with resume.ResumeJournal(tmp_path, CONTRACT) as journal:
                prepared(journal)
    assert caught.value.code == "mbox_resume_io_error"
    assert database(tmp_path, "-wal").stat().st_size > 0
    with resume.ResumeJournal(tmp_path, CONTRACT) as journal:
        assert journal.recover(IDENTITY)[2] == "recovered"


def test_failed_rollback_does_not_hide_the_first_error(tmp_path, monkeypatch):
    real = sqlite3.connect

    class Faulty(sqlite3.Connection):
        broken = False

        def commit(self):
            if self.broken:
                raise sqlite_error("SQLITE_FULL")
            super().commit()

        def rollback(self):
            raise sqlite_error("SQLITE_IOERR")

    with monkeypatch.context() as patch:
        patch.setattr(resume.sqlite3, "connect", lambda *args, **kwargs: real(*args, factory=Faulty, **kwargs))
        with pytest.raises(resume.MboxResumeError) as caught:
            with resume.ResumeJournal(tmp_path, CONTRACT) as journal:
                journal.db.broken = True
                journal.start(IDENTITY)
    assert_sanitized(caught.value, "SQLITE_FULL", tmp_path)
    with resume.ResumeJournal(tmp_path, CONTRACT) as journal:
        assert journal.load(IDENTITY) is None


def test_unreadable_database_is_reported_without_private_text(tmp_path):
    database(tmp_path).parent.mkdir()
    database(tmp_path).write_bytes(b"not a database, but the user's file" * 200)
    before = database(tmp_path).read_bytes()
    with pytest.raises(resume.MboxResumeError) as caught:
        with resume.ResumeJournal(tmp_path, CONTRACT):
            pytest.fail("must reject a foreign file")
    assert_sanitized(caught.value, "SQLITE_NOTADB", tmp_path)
    assert database(tmp_path).read_bytes() == before


# A file-size limit makes the kernel refuse real writes, as a full disk would.
LIMITED = """
import importlib.util, json, resource, sys
from pathlib import Path
spec = importlib.util.spec_from_file_location('resume_child', sys.argv[1])
m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
root, point, identity, contract = Path(sys.argv[2]), sys.argv[3], json.loads(sys.argv[4]), json.loads(sys.argv[5])
state = root / '.dead-letter-resume'
def limit(size):
    resource.setrlimit(resource.RLIMIT_FSIZE, (size, resource.RLIM_INFINITY))
try:
    with m.ResumeJournal(root, contract) as j:
        j.start(identity)
        (j.stage(identity) / j.name(identity)).write_bytes(b'Synthetic complete markdown\\n')
        if point == 'commit':
            limit((state / 'journal.sqlite3-wal').stat().st_size + 100)  # Tear the next frame.
        j.prepare(identity, {'state': 'normal'})
        if point == 'checkpoint':
            limit((state / 'journal.sqlite3').stat().st_size)
except m.MboxResumeError as exc:
    print(json.dumps([exc.code, exc.message]))
"""


@pytest.mark.skipif(os.name == "nt", reason="needs POSIX resource limits")
@pytest.mark.parametrize("point", ["commit", "checkpoint"])
def test_writes_refused_by_the_operating_system_are_recoverable(tmp_path_factory, tmp_path, point):
    child = subprocess.run(
        [sys.executable, "-c", LIMITED, str(MODULE), str(tmp_path), point, json.dumps(IDENTITY), json.dumps(CONTRACT)],
        capture_output=True, timeout=CHILD_LIMIT,
    )
    assert child.returncode == 0, child.stderr.decode()
    assert_sanitized(resume.MboxResumeError(*json.loads(child.stdout)), "SQLITE_", tmp_path)
    assert database(tmp_path, "-wal").stat().st_size > 0
    phase = "started" if point == "commit" else "prepared"
    assert saved_rows(tmp_path, tmp_path_factory.mktemp("copy") / "failed") == [(1, phase, 1)]
    with resume.ResumeJournal(tmp_path, CONTRACT) as journal:
        recovered = journal.recover(IDENTITY)
        if point == "commit":
            assert recovered is None and prepared(journal) == 2
            recovered = journal.recover(IDENTITY)
        assert recovered[0].read_bytes() == PAYLOAD
    assert not database(tmp_path, "-wal").exists()

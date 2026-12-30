"""Watch root spelling/identity (issue #382 item 1) and watcher failure diagnostics (item 3)."""

from __future__ import annotations

import asyncio
import errno
import os
import sys
import threading
from pathlib import Path

import pytest
from watchfiles import Change

from dead_letter.backend import watch
from dead_letter.backend.watch import WatchManager
from dead_letter.core.types import ConvertOptions

from .helpers import report_other_hard_link


class _Processor:
    """Record the paths handed over for conversion."""

    def __init__(self) -> None:
        self.paths: list[Path] = []
        self.received = asyncio.Event()

    async def process_file(self, path: Path, options: ConvertOptions) -> object:
        self.paths.append(path)
        self.received.set()
        return object()


def _case_alias(path: Path) -> Path:
    """Return `path` spelled with different letter case, or skip on case-sensitive volumes."""
    alias = path.with_name(path.name.swapcase())
    if alias == path or not alias.exists() or not os.path.samefile(alias, path):
        pytest.skip("volume has case-sensitive names")
    return alias


def _symlink_alias(target: Path, link: Path) -> Path:
    try:
        link.symlink_to(target, target_is_directory=True)
    except OSError as exc:
        if getattr(exc, "winerror", None) == 1314 or exc.errno in {errno.EPERM, errno.ENOTSUP}:
            pytest.skip(f"cannot create a symlink here: {exc}")
        raise
    return link


@pytest.fixture
def inbox(tmp_path: Path) -> Path:
    # A real spelling: no symlinks (macOS tmp dirs live below /private).
    path = Path(os.path.realpath(tmp_path)) / "Inbox"
    path.mkdir()
    return path


@pytest.fixture(params=["polling", "native"])
def watch_backend(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> str:
    if request.param == "polling":
        monkeypatch.setenv("WATCHFILES_FORCE_POLLING", "true")
    else:
        monkeypatch.delenv("WATCHFILES_FORCE_POLLING", raising=False)
    return request.param


# --- path-below-root helper -------------------------------------------------


def test_watch_root_matches_both_spellings_lexically(tmp_path: Path) -> None:
    # Neither root exists, so only the lexical fast path can match.
    registration, display = tmp_path / "missing" / "inbox", tmp_path / "missing" / "INBOX"
    root = watch._WatchRoot(registration, display)
    assert root.relative(registration / "a.eml") == Path("a.eml")
    assert root.relative(display / "sub" / "a.eml") == Path("sub/a.eml")
    assert root.key(display / "sub" / "a.eml") == registration / "sub" / "a.eml"
    assert root.relative(tmp_path / "missing" / "other" / "a.eml") is None
    assert root.key(tmp_path / "a.eml") is None


def test_watch_root_matches_symlink_alias_by_identity(inbox: Path) -> None:
    alias = _symlink_alias(inbox, inbox.parent / "inbox-link")
    root = watch._WatchRoot(inbox)
    # Below the alias, including a file that does not exist (yet).
    assert root.relative(alias / "sub" / "a.eml") == Path("sub/a.eml")
    assert root.key(alias / "missing.eml") == inbox / "missing.eml"
    assert root.key(alias) == inbox
    sibling = inbox.parent / "Other"
    sibling.mkdir()
    assert root.relative(sibling / "a.eml") is None


def test_watch_root_matches_case_alias_by_identity(inbox: Path) -> None:
    alias = _case_alias(inbox)
    root = watch._WatchRoot(inbox)
    assert root.key(alias / "a.eml") == inbox / "a.eml"
    # The display spelling is matched lexically even when it is the alias.
    assert watch._WatchRoot(inbox, alias).relative(alias / "x" / "a.eml") == Path("x/a.eml")


def test_watch_root_ignores_unstatable_ancestors(inbox: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    alias = _symlink_alias(inbox, inbox.parent / "inbox-link")
    root = watch._WatchRoot(inbox)
    real_stat = Path.stat

    def flaky_stat(path: Path, *args, **kwargs):
        if path.name == "locked":
            raise PermissionError(errno.EACCES, "Permission denied", str(path))
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", flaky_stat)
    assert root.relative(alias / "locked" / "a.eml") == Path("locked/a.eml")


def test_watch_root_keeps_hard_links_apart(inbox: Path) -> None:
    first = inbox / "First.eml"
    first.write_bytes(b"Subject: hi\n\n")
    (inbox / "sub").mkdir()
    others = [inbox / "Second.eml", inbox / "sub" / "First.eml"]
    for other in others:
        os.link(first, other)
    root = watch._WatchRoot(inbox)
    for path in (first, *others, *reversed(others), first):
        assert root.key(path) == path
    # A case alias still maps to the spelling on disk.
    alias = _case_alias(first)
    os.close(os.open(first, os.O_RDONLY))
    assert root.key(alias) == first


def test_watch_root_key_survives_macos_reporting_another_hard_link(
    inbox: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    part, final = inbox / ".download-1.part", inbox / "hello.eml"
    part.write_bytes(b"Subject: hi\n\n")
    os.link(part, final)
    reported = report_other_hard_link(monkeypatch, lambda: [part])
    assert watch._WatchRoot(inbox).key(final) == final
    assert part.name in reported


def test_registration_path_uses_the_os_spelling(inbox: Path) -> None:
    alias = _symlink_alias(inbox, inbox.parent / "inbox-link")
    assert watch._registration_path(alias) == inbox
    if sys.platform == "darwin":
        assert watch._registration_path(_case_alias(inbox)) == inbox


def test_eml_filter_uses_identity_for_alias_events(inbox: Path) -> None:
    alias = _symlink_alias(inbox, inbox.parent / "inbox-link")
    file_filter = watch._EmlFilter(watch._WatchRoot(inbox), inbox / "out")
    assert file_filter(Change.added, str(alias / "a.eml"))
    assert file_filter(Change.added, str(alias / "sub" / "a.eml"))
    (inbox / "out").mkdir()
    assert not file_filter(Change.added, str(alias / "out" / "a.eml"))
    assert not file_filter(Change.added, str(inbox / "out" / "sub" / "a.eml"))
    # A sibling merely sharing the output directory's prefix does not count.
    assert file_filter(Change.added, str(alias / "outbox" / "a.eml"))
    assert file_filter(Change.added, str(alias / "out.eml"))
    outside = inbox.parent / "Elsewhere"
    outside.mkdir()
    assert not file_filter(Change.added, str(outside / "a.eml"))


@pytest.mark.anyio
async def test_dedupe_matches_across_spellings(inbox: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    alias = _case_alias(inbox)

    async def fake_awatch(_directory: Path, *, stop_event: asyncio.Event, **_kwargs):
        await stop_event.wait()
        yield set()

    monkeypatch.setattr(watch, "awatch", fake_awatch)
    manager = WatchManager()
    await manager.start(alias, ConvertOptions(), _Processor())
    try:
        target = alias / "a.eml"
        target.write_bytes(b"Subject: x\n\n")
        manager._remember_recent_path(target)
        # Remembered under the spelling the watcher reports.
        assert list(manager._recent_paths) == [inbox / "a.eml"]
        assert manager._is_recent_duplicate(inbox / "a.eml")
        assert manager._is_recent_duplicate(target)
    finally:
        await manager.stop()


@pytest.mark.anyio
async def test_status_keeps_user_spelling_and_registers_os_spelling(
    inbox: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    alias = _case_alias(inbox) if sys.platform == "darwin" else inbox
    registered: list[Path] = []

    async def fake_awatch(directory: Path, *, stop_event: asyncio.Event, **_kwargs):
        registered.append(directory)
        await stop_event.wait()
        yield set()

    monkeypatch.setattr(watch, "awatch", fake_awatch)
    manager = WatchManager()
    await manager.start(alias, ConvertOptions(), _Processor())
    try:
        assert manager.status().path == str(alias.resolve())
        assert registered == [inbox]
    finally:
        await manager.stop()


# --- failure diagnostics ----------------------------------------------------




def test_record_failure_unwraps_group_to_non_permission_leaf(tmp_path: Path) -> None:
    manager = WatchManager()
    manager._record_failure(None, ExceptionGroup("unhandled errors in a TaskGroup", [RuntimeError("boom")]))
    error = manager.status().last_error
    assert error is not None
    assert error.code == "watch_processing_error"
    assert error.message == "boom"
    assert error.path is None
    assert manager.status().failed_events == 1


def test_record_failure_unwraps_nested_groups_and_prefers_permission_leaf(tmp_path: Path) -> None:
    manager = WatchManager()
    denied = PermissionError(errno.EACCES, "Permission denied", str(tmp_path / "shared"))
    nested = ExceptionGroup("outer", [ExceptionGroup("inner", [ValueError("other"), ExceptionGroup("deep", [denied])])])
    manager._record_failure(None, nested)
    error = manager.status().last_error
    assert error is not None
    assert error.code == "watch_permission_denied"
    assert error.path == str(tmp_path / "shared")
    assert "shared" in error.message
    assert "Permission denied" in error.message
    assert "TaskGroup" not in error.message and "outer" not in error.message


def test_record_failure_unwraps_nested_group_to_first_leaf(tmp_path: Path) -> None:
    manager = WatchManager()
    manager._record_failure(None, ExceptionGroup("a", [ExceptionGroup("b", [KeyError("k")]), ValueError("v")]))
    error = manager.status().last_error
    assert error is not None
    assert error.code == "watch_processing_error"
    assert error.message == "'k'"


def test_record_failure_classifies_rust_watcher_permission_text(tmp_path: Path) -> None:
    from watchfiles._rust_notify import WatchfilesRustInternalError

    leaf = WatchfilesRustInternalError(
        "error in underlying watcher: IO error for operation on /x/shared/a.eml: "
        'Permission denied (os error 13) about ["/x/shared/a.eml"]'
    )
    manager = WatchManager()
    manager._record_failure(None, ExceptionGroup("unhandled errors in a TaskGroup", [leaf]))
    error = manager.status().last_error
    assert error is not None
    assert error.code == "watch_permission_denied"
    assert "/x/shared/a.eml" in error.message
    assert error.path is None
    # A candidate path still wins as the structured path.
    candidate = tmp_path / "c.eml"
    manager._record_failure(candidate, leaf)
    assert manager.status().last_error.path == str(candidate.resolve())
    # Rust watcher errors that are not about permissions stay generic.
    manager._record_failure(None, WatchfilesRustInternalError("error in underlying watcher: queue overflow"))
    assert manager.status().last_error.code == "watch_processing_error"
    # Text alone does not make a non-watcher error a permission error.
    manager._record_failure(None, RuntimeError("permission denied by policy"))
    assert manager.status().last_error.code == "watch_processing_error"


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("failure", "code"),
    [
        (ExceptionGroup("unhandled errors in a TaskGroup", [OSError(errno.ENOSPC, "inotify watch limit reached")]),
         "watch_processing_error"),
        (FileNotFoundError(errno.ENOENT, "No such file or directory"), "watch_processing_error"),
        (ExceptionGroup("unhandled errors in a TaskGroup", [PermissionError(errno.EACCES, "Permission denied")]),
         "watch_permission_denied"),
    ],
)
async def test_failed_native_registration_ends_session_and_records_error(
    inbox: Path, monkeypatch: pytest.MonkeyPatch, failure: BaseException, code: str,
) -> None:
    async def failing_awatch(_directory: Path, **_kwargs):
        raise failure
        yield set()  # pragma: no cover - makes this an async generator

    monkeypatch.setattr(watch, "awatch", failing_awatch)
    manager = WatchManager()
    await manager.start(inbox, ConvertOptions(), _Processor())
    try:
        async with asyncio.timeout(2):
            while manager.status().active:
                await asyncio.sleep(0.01)
        status = manager.status()
        assert status.failed_events == 1
        assert status.last_error is not None
        assert status.last_error.code == code
        assert "TaskGroup" not in status.last_error.message
    finally:
        await manager.stop()


@pytest.mark.anyio
@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permission bits")
async def test_polling_permission_error_is_reported_as_permission_denied(
    inbox: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        pytest.skip("root bypasses directory permissions")
    monkeypatch.setenv("WATCHFILES_FORCE_POLLING", "true")
    shared = inbox / "shared"
    shared.mkdir()
    (shared / "a.eml").write_bytes(b"Subject: x\n\n")
    shared.chmod(0o644)  # readable listing, but not searchable
    manager = WatchManager()
    try:
        await manager.start(inbox, ConvertOptions(), _Processor())
        async with asyncio.timeout(10):
            while manager.status().last_error is None:
                await asyncio.sleep(0.02)
        error = manager.status().last_error
        assert error.code == "watch_permission_denied"
        assert "shared" in error.message
        assert "unhandled errors in a TaskGroup" not in error.message
    finally:
        await manager.stop()
        shared.chmod(0o755)


# --- live Watch sessions under an aliased root -------------------------------


async def _wait_for(predicate, timeout: float = 10.0) -> None:
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(0.02)


@pytest.mark.anyio
async def test_live_watch_under_alias_skips_nested_output(inbox: Path, watch_backend: str) -> None:
    alias = _case_alias(inbox)
    processor = _Processor()
    manager = WatchManager(stable_poll_interval=0.005)
    # The output directory does not exist yet and is named through the alias.
    await manager.start(alias, ConvertOptions(), processor, output_root=alias / "archive")
    try:
        assert manager.status().path == str(alias.resolve())
        (inbox / "archive" / "sub").mkdir(parents=True)
        (inbox / "archive" / "b.eml").write_bytes(b"Subject: archived\n\n")
        (inbox / "archive" / "sub" / "c.eml").write_bytes(b"Subject: archived\n\n")
        sentinel = inbox / "new.eml"
        sentinel.write_bytes(b"Subject: new\n\n")
        await _wait_for(lambda: processor.paths)
        await asyncio.sleep(1.0)  # a further polling round for any stragglers
        # Paths keep the user's chosen spelling of the Watch root.
        assert processor.paths == [alias.resolve() / "new.eml"]
        assert manager.status().failed_events == 0
    finally:
        await manager.stop()


@pytest.mark.anyio
async def test_replacement_under_aliased_watch_root_is_processed_again(inbox: Path, watch_backend: str) -> None:
    alias = _case_alias(inbox)
    note = alias / "note.eml"
    processor = _Processor()
    manager = WatchManager(stable_poll_interval=0.005)
    note.write_bytes(b"Subject: first\n\nbody")
    # The polling watcher compares modification times in whole seconds.
    os.utime(note, (1_700_000_000, 1_700_000_000))
    await manager.start(alias, ConvertOptions(), processor)
    try:
        await _wait_for(lambda: len(processor.paths) == 1)
        await asyncio.sleep(0.6)
        assert len(processor.paths) == 1  # late events for the unchanged file
        note.write_bytes(b"Subject: second\n\nnew message")
        await _wait_for(lambda: len(processor.paths) == 2)
        await asyncio.sleep(1.0)
        assert processor.paths == [alias.resolve() / "note.eml"] * 2
        assert list(manager._recent_paths) == [inbox / "note.eml"]
        assert manager.status().failed_events == 0
    finally:
        await manager.stop()


# --- cross-family review regressions (F1-F5, F7, F8 + NFD / Data volume) ----


def test_watch_root_key_canonicalizes_case_alias_below_root(inbox: Path) -> None:
    """F1: a case alias nested below the Watch root maps to the same key."""
    nested = inbox / "SubFolder"
    nested.mkdir()
    target = nested / "note.eml"
    target.write_bytes(b"Subject: hi\n\n")
    alias_nested = _case_alias(nested)
    root = watch._WatchRoot(inbox)
    assert root.key(alias_nested / "note.eml") == inbox / "SubFolder" / "note.eml"
    # Even a not-yet-created file inside the aliased subfolder gets the canonical parent spelling.
    assert root.key(alias_nested / "upcoming.eml") == inbox / "SubFolder" / "upcoming.eml"


@pytest.mark.anyio
async def test_watch_loop_splits_base_exception_group_with_cancelled_error(
    inbox: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """F2: BaseExceptionGroup mixing CancelledError and an ordinary error records the error."""
    async def failing_awatch(_directory: Path, **_kwargs):
        raise BaseExceptionGroup("mixed", [asyncio.CancelledError(), RuntimeError("watcher broke")])
        yield set()  # pragma: no cover

    monkeypatch.setattr(watch, "awatch", failing_awatch)
    manager = WatchManager()
    await manager.start(inbox, ConvertOptions(), _Processor())
    try:
        async with asyncio.timeout(2):
            while manager.status().active:
                await asyncio.sleep(0.01)
        status = manager.status()
        assert status.failed_events == 1
        assert status.last_error is not None
        assert status.last_error.code == "watch_processing_error"
        assert "watcher broke" in status.last_error.message
    finally:
        await manager.stop()


def test_record_failure_includes_path_for_filenameless_permission_error(inbox: Path) -> None:
    """F3: filename-less PermissionError still includes candidate or watch root in message."""
    manager = WatchManager()
    manager._status.path = str(inbox)
    manager._record_failure(None, PermissionError(errno.EACCES, "Permission denied"))
    error = manager.status().last_error
    assert error is not None
    assert error.code == "watch_permission_denied"
    assert str(inbox) in error.message

    candidate = inbox / "locked.eml"
    manager._record_failure(candidate, PermissionError(errno.EACCES, "Permission denied"))
    error2 = manager.status().last_error
    assert error2 is not None
    assert error2.code == "watch_permission_denied"
    assert str(candidate.resolve()) in error2.message


def test_watcher_permission_classification_ignores_path_and_handles_windows(tmp_path: Path) -> None:
    """F4: classify OS error clause only, not path text; support Windows Access is denied."""
    from watchfiles._rust_notify import WatchfilesRustInternalError

    manager = WatchManager()
    spoofed_name = WatchfilesRustInternalError(
        'error in underlying watcher: IO error for operation on /x/eacces.eml: '
        'No such file or directory (os error 2) about ["/x/eacces.eml"]'
    )
    manager._record_failure(None, spoofed_name)
    assert manager.status().last_error is not None
    assert manager.status().last_error.code == "watch_processing_error"

    win_denied = WatchfilesRustInternalError(
        'error in underlying watcher: IO error for operation on C:\\mail\\sub: '
        'Access is denied. (os error 5) about ["C:\\mail\\sub"]'
    )
    manager._record_failure(None, win_denied)
    assert manager.status().last_error is not None
    assert manager.status().last_error.code == "watch_permission_denied"


@pytest.mark.anyio
async def test_process_candidate_blocks_symlink_into_output(inbox: Path) -> None:
    """F7: a symlink inside Watch root pointing into the output directory is rejected before admission."""
    output = inbox / "out"
    output.mkdir()
    real_mail = output / "hidden.eml"
    real_mail.write_bytes(b"Subject: converted\n\n")
    link = inbox / "sneaky.eml"
    try:
        link.symlink_to(real_mail)
    except OSError as exc:
        if getattr(exc, "winerror", None) == 1314 or exc.errno in {errno.EPERM, errno.ENOTSUP}:
            pytest.skip(f"cannot create symlink: {exc}")
        raise

    processor = _Processor()
    manager = WatchManager(stable_poll_interval=0.001)
    manager._root = watch._WatchRoot(inbox)
    manager._status.path = str(inbox)
    manager._status.active = True
    manager._file_filter = watch._EmlFilter(manager._root, output)
    manager._stop_event = asyncio.Event()
    assert not manager._file_filter(Change.added, str(link))
    assert await manager._process_candidate(link, ConvertOptions(), processor) is True
    assert processor.paths == []


def test_registration_path_rejects_unterminated_fgetpath_buffer(
    inbox: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """F8: an unterminated F_GETPATH buffer falls back to realpath instead of returning garbage."""
    if sys.platform != "darwin":
        pytest.skip("F_GETPATH is macOS-only")
    import fcntl

    monkeypatch.setattr(fcntl, "fcntl", lambda *_args, **_kwargs: b"A" * 1024)
    assert watch._registration_path(inbox) == Path(os.path.realpath(inbox, strict=True))


@pytest.mark.anyio
@pytest.mark.skipif(sys.platform != "darwin", reason="macOS APFS NFD and Data-volume firmlink spellings")
async def test_macos_nfd_and_data_volume_spellings_deliver_live_events(tmp_path: Path, watch_backend: str) -> None:
    """Item 1 (macOS): NFD spelling of NFC folder and /System/Volumes/Data spelling both submit live mail."""
    import unicodedata

    base = Path(os.path.realpath(tmp_path))
    nfc_inbox = base / unicodedata.normalize("NFC", "CaféInbox")
    nfc_inbox.mkdir()
    nfd_inbox = base / unicodedata.normalize("NFD", "CaféInbox")
    spellings: list[Path] = []
    if nfd_inbox.exists() and os.path.samefile(nfd_inbox, nfc_inbox):
        spellings.append(nfd_inbox)
    data_inbox = Path("/System/Volumes/Data") / str(nfc_inbox).lstrip("/")
    if data_inbox.exists() and os.path.samefile(data_inbox, nfc_inbox):
        spellings.append(data_inbox)
    if not spellings:
        pytest.skip("neither NFD nor /System/Volumes/Data alias available on this volume")

    for idx, alias in enumerate(spellings):
        processor = _Processor()
        manager = WatchManager(stable_poll_interval=0.005)
        await manager.start(alias, ConvertOptions(), processor)
        try:
            assert manager.status().path == str(alias.resolve())
            mail = nfc_inbox / f"live-{idx}.eml"
            mail.write_bytes(b"Subject: live\n\nbody")
            await _wait_for(lambda: processor.paths)
            assert [path.name for path in processor.paths] == [f"live-{idx}.eml"]
            assert manager.status().failed_events == 0
        finally:
            await manager.stop()
            mail.unlink(missing_ok=True)


# --- non-regular files under the Watch root ----------------------------------


class _FifoRescue:
    """Open blocked FIFO readers for writing after a deadline so a hang fails instead of stalling the run."""

    def __init__(self, *fifos: Path, after: float = 5.0) -> None:
        self.fifos = list(fifos)
        self.after = after
        self.rescued = False
        self._done = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def _run(self) -> None:
        if self._done.wait(self.after):
            return
        while not self._done.is_set():
            for fifo in self.fifos:
                try:
                    fd = os.open(fifo, os.O_WRONLY | os.O_NONBLOCK)
                except OSError:
                    continue  # ENXIO: nothing is blocked reading it
                os.close(fd)
                self.rescued = True
            self._done.wait(0.05)

    def __enter__(self) -> _FifoRescue:
        self._thread.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self._done.set()
        self._thread.join()


@pytest.mark.anyio
@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs os.mkfifo")
async def test_fifo_present_at_start_does_not_block_watch(inbox: Path, watch_backend: str) -> None:
    fifo = inbox / "pipe.eml"
    os.mkfifo(fifo)
    (inbox / "sub").mkdir()
    nested = inbox / "sub" / "pipe.eml"
    os.mkfifo(nested)
    processor = _Processor()
    manager = WatchManager(stable_poll_interval=0.005)
    with _FifoRescue(fifo, nested) as rescue:
        await manager.start(inbox, ConvertOptions(), processor)
        try:
            (inbox / "real.eml").write_bytes(b"Subject: real\n\n")
            await _wait_for(lambda: processor.paths or rescue.rescued)
            await asyncio.sleep(0.5)
        finally:
            await manager.stop()
    assert not rescue.rescued, "Watch opened a FIFO and blocked the event loop"
    assert [path.name for path in processor.paths] == ["real.eml"]


@pytest.mark.anyio
@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs os.mkfifo")
async def test_fifo_created_while_watch_runs_does_not_block_watch(inbox: Path, watch_backend: str) -> None:
    fifo = inbox / "pipe.eml"
    processor = _Processor()
    manager = WatchManager(stable_poll_interval=0.005)
    with _FifoRescue(fifo) as rescue:
        await manager.start(inbox, ConvertOptions(), processor)
        try:
            os.mkfifo(fifo)
            await asyncio.sleep(1.0)  # let the watcher report the FIFO first
            (inbox / "real.eml").write_bytes(b"Subject: real\n\n")
            await _wait_for(lambda: processor.paths or rescue.rescued)
            await asyncio.sleep(0.5)
        finally:
            await manager.stop()
    assert not rescue.rescued, "Watch opened a FIFO and blocked the event loop"
    assert [path.name for path in processor.paths] == ["real.eml"]


@pytest.mark.skipif(sys.platform != "darwin" or not hasattr(os, "mkfifo"), reason="F_GETPATH open is macOS-only")
def test_os_canonical_path_open_does_not_block_if_fifo_passes_type_check(
    inbox: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A path swapped for a FIFO between the stat and the open must not block the open."""
    fifo = inbox / "pipe.eml"
    os.mkfifo(fifo)
    monkeypatch.setattr(watch.stat, "S_ISREG", lambda _mode: True)
    with _FifoRescue(fifo) as rescue:
        watch._os_canonical_path(fifo)
    assert not rescue.rescued, "_os_canonical_path opened a FIFO without O_NONBLOCK"


# --- candidates that cannot be resolved ---------------------------------------


@pytest.mark.anyio
@pytest.mark.parametrize("failure", ["loop", "python-3.12", "unresolvable"])
async def test_unresolvable_candidate_does_not_end_the_watch(
    inbox: Path, monkeypatch: pytest.MonkeyPatch, failure: str,
) -> None:
    first, second = inbox / "loop-a.eml", inbox / "loop-b.eml"
    _symlink_alias(second, first)
    _symlink_alias(first, second)
    (inbox / "old.eml").write_bytes(b"Subject: old\n\n")
    if failure == "python-3.12":
        real_resolve = Path.resolve

        def resolve(path: Path, strict: bool = False) -> Path:
            if path.name.startswith("loop-"):
                raise RuntimeError(f"Symlink loop from {path}")
            return real_resolve(path, strict)

        monkeypatch.setattr(Path, "resolve", resolve)
    elif failure == "unresolvable":
        real_resolve_path = watch.resolve_path

        def resolve_path(path: Path) -> Path:
            if path.name.startswith("loop-"):
                raise OSError(errno.ELOOP, "Too many levels of symbolic links", str(path))
            return real_resolve_path(path)

        monkeypatch.setattr(watch, "resolve_path", resolve_path)

    processor = _Processor()
    emit = asyncio.Event()

    async def events(_directory: Path, *, watch_filter, stop_event: asyncio.Event, **_kwargs):
        await emit.wait()
        for path in (first, second):
            assert isinstance(watch_filter(Change.added, str(path)), bool)
        # The consumer must cope even with an event that passed the filter.
        yield {(Change.added, str(path)) for path in (first, second, inbox / "new.eml")}
        await stop_event.wait()

    monkeypatch.setattr(watch, "awatch", events)
    manager = WatchManager(stable_poll_interval=0.001)
    await manager.start(inbox, ConvertOptions(), processor)
    try:
        (inbox / "new.eml").write_bytes(b"Subject: new\n\n")
        emit.set()
        await _wait_for(lambda: len(processor.paths) == 2)
        assert manager.status().active
        assert manager.status().failed_events == 0
        manager._record_failure(first, RuntimeError("boom"))
        error = manager.status().last_error
        assert error is not None and error.path is not None and error.message == "boom"
        assert Path(error.path).name.startswith("loop-")
    finally:
        await manager.stop()
    assert sorted(path.name for path in processor.paths) == ["new.eml", "old.eml"]


@pytest.mark.anyio
async def test_changed_dot_underscore_candidate_is_not_a_failure(
    inbox: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    candidate = inbox / "._mail.eml"
    candidate.write_bytes(b"Subject: x\n\n")
    errors = [watch.CandidateChangedError("changed"), watch.NotRegularFileError("fifo")]

    def probe(_path: Path) -> bool:
        raise errors.pop()

    monkeypatch.setattr(watch, "_is_appledouble", probe)
    processor = _Processor()
    manager = WatchManager(stable_poll_interval=0.001)
    manager._status.path = str(inbox)
    # Not done: a pending event schedules another check.
    assert await manager._process_candidate(candidate, ConvertOptions(), processor) is False
    assert await manager._process_candidate(candidate, ConvertOptions(), processor) is False
    assert processor.paths == []

import asyncio
import json
import os
import threading
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
from watchfiles import Change

from dead_letter.backend import watch, watch_cli
from dead_letter.backend.watch import WatchManager
from dead_letter.core import _pipeline
from dead_letter.core.types import ConvertOptions


@pytest.mark.anyio
async def test_quiet_period_restarts_after_write(tmp_path, monkeypatch):
    candidate = tmp_path / "note.eml"
    candidate.write_bytes(b"Subject: draft\n\nfirst half")
    manager = WatchManager()
    now = 0.0
    changed_at = None
    observations = 0

    async def advance(interval):
        nonlocal now, changed_at, observations
        now += interval
        if changed_at is None and now >= 0.7:
            candidate.write_bytes(b"Subject: done\n\nfirst and second half")
            changed_at = now
        elif changed_at is not None:
            observations += 1

    monkeypatch.setattr(watch, "monotonic", lambda: now)
    monkeypatch.setattr(asyncio, "sleep", advance)
    assert await manager._wait_for_stable_file(candidate) == candidate.resolve()
    assert changed_at is not None
    assert now - changed_at >= 2 - 1e-9
    assert observations >= 2


@pytest.mark.parametrize("window", [None, 60.0])
def test_dedupe_suppresses_only_the_observed_file(tmp_path, window):
    source = tmp_path / "same.eml"
    source.write_bytes(b"Subject: first\n\nbody")
    manager = WatchManager(dedupe_window_seconds=window)
    manager._remember_recent_path(source)
    assert manager._is_recent_duplicate(source)
    assert manager._drop_recent_duplicates([source], watch.monotonic()) == []
    before = source.stat()
    source.rename(tmp_path / "first.eml")
    source.write_bytes(b"Subject: later\n\nbody")
    os.utime(source, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert not manager._is_recent_duplicate(source)
    assert manager._drop_recent_duplicates([source], watch.monotonic()) == [source]


@pytest.mark.anyio
async def test_new_version_arriving_during_submission_is_rechecked(tmp_path, monkeypatch):
    source = tmp_path / "same.eml"
    source.write_bytes(b"Subject: initial\n\nfirst")
    admitted, replaced, submitted = asyncio.Event(), asyncio.Event(), asyncio.Event()
    versions = []

    class Processor:
        async def process_file(self, path, options):
            versions.append(path.read_bytes())
            if len(versions) == 1:
                admitted.set()
                await replaced.wait()
            else:
                submitted.set()

    async def events(directory, *, stop_event, **kwargs):
        await admitted.wait()
        source.rename(tmp_path / "saved")
        source.write_bytes(b"Subject: replacement\n\nsecond")
        yield {(Change.added, str(source))}
        replaced.set()
        await stop_event.wait()

    monkeypatch.setattr(watch, "awatch", events)
    manager = WatchManager(stable_poll_interval=0.001)
    await manager.start(tmp_path, ConvertOptions(), Processor())
    try:
        await asyncio.wait_for(submitted.wait(), 1)
    finally:
        await manager.stop()
    assert versions == [b"Subject: initial\n\nfirst", b"Subject: replacement\n\nsecond"]


@pytest.mark.anyio
async def test_watch_ignores_only_the_output_directory_below_root(tmp_path, monkeypatch):
    # The output directory's name also appears above the root and beside it.
    root = tmp_path / "Cabinet" / "Mail"
    inbox, stage, cabinet = root / "Inbox", root / "Inbox" / "Cabinet", root / "Cabinet"
    for loc in (stage, cabinet):
        loc.mkdir(parents=True)
    payload = b"Subject: synthetic\n\nbody"
    for loc in (inbox, stage, cabinet):
        (loc / "startup.eml").write_bytes(payload)
    live = asyncio.Event()
    processed = []

    class Processor:
        async def process_file(self, path, options):
            processed.append(path)

    async def events(directory, *, watch_filter, stop_event, **kwargs):
        await live.wait()
        changes = {(Change.added, str(loc / "live.eml")) for loc in (inbox, stage, cabinet)}
        yield {change for change in changes if watch_filter(*change)}
        await stop_event.wait()

    monkeypatch.setattr(watch, "awatch", events)
    manager = WatchManager(stable_poll_interval=0.001)
    await manager.start(root, ConvertOptions(), Processor(), output_root=cabinet)
    try:
        for loc in (inbox, stage, cabinet):
            (loc / "live.eml").write_bytes(payload)
        live.set()
        async with asyncio.timeout(2):
            while len(processed) < 4:
                await asyncio.sleep(0.01)
        await asyncio.sleep(0.05)
    finally:
        await manager.stop()
    assert sorted(processed) == sorted((loc / name).resolve() for loc in (inbox, stage) for name in ("startup.eml", "live.eml"))
    assert manager.status().files_processed == 4
    assert manager.status().failed_events == 0
    assert manager.status().last_error is None


@pytest.mark.parametrize("alias_type", ["symlink", "case"])
def test_live_and_startup_filters_exclude_aliased_output(tmp_path, alias_type):
    mail = tmp_path / "Mail"
    cabinet = mail / "Cabinet"
    existing = cabinet / "kept" / "old.eml"
    existing.parent.mkdir(parents=True)
    existing.write_bytes(b"Subject: archived\n\nbody")
    inbox = mail / "Inbox"
    inbox.mkdir()
    outside = inbox / "new.eml"
    outside.write_bytes(b"Subject: incoming\n\nbody")
    alias = mail / "cabinet"
    if alias_type == "case":
        if not alias.exists():
            pytest.skip("volume has case-sensitive names")
    else:
        alias = mail / "archive-link"
        try:
            alias.symlink_to(cabinet, target_is_directory=True)
        except OSError as exc:
            if getattr(exc, "winerror", None) == 1314:
                pytest.skip("creating symlinks requires Windows symlink privileges")
            raise
    manager = WatchManager()
    manager._file_filter = watch._EmlFilter(mail, alias)
    assert manager._snapshot_existing_eml_files(mail) == [outside.resolve()]
    for file in (existing, alias / "kept" / "old.eml"):
        assert not manager._file_filter(Change.added, str(file))
    assert manager._file_filter(Change.modified, str(outside))


def test_output_filter_does_not_stat_unreadable_eml_entry(tmp_path, monkeypatch):
    inbox, cabinet = tmp_path / "Inbox", tmp_path / "Cabinet"
    inbox.mkdir()
    cabinet.mkdir()
    candidate = inbox / "note.eml"
    candidate.write_bytes(b"Subject: synthetic\n\nbody")
    file_filter = watch._EmlFilter(inbox, cabinet)
    stat = Path.stat

    def inaccessible_file(path, *args, **kwargs):
        if path == candidate:
            raise PermissionError(path)
        return stat(path, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", inaccessible_file)
    # Stability/admission owns file checks. One unreadable entry must not
    # terminate the Watch event consumer or suppress other candidates.
    assert file_filter(Change.added, str(candidate))


# --- sources that change while they wait for a conversion ----------------------


def _link(link, target):
    try:
        link.symlink_to(target)
    except OSError as exc:
        if getattr(exc, "winerror", None) == 1314:
            pytest.skip("creating symlinks requires Windows symlink privileges")
        raise


def _mail(subject):
    return f"From: a@example.com\nSubject: {subject}\n\nbody\n".encode()


async def _until(predicate):
    async with asyncio.timeout(5):
        while not predicate():
            await asyncio.sleep(0.002)


def _events(capsys):
    return [json.loads(line) for line in capsys.readouterr().out.splitlines()]


def _events_from(live):
    """A stand-in for awatch() that reports each path put into ``live``."""
    async def events(directory, *, stop_event, **kwargs):
        while not stop_event.is_set():
            try:
                yield {(Change.modified, str(live.get_nowait()))}
            except asyncio.QueueEmpty:
                await asyncio.sleep(0.002)
    return events


MODES = {
    "flat": (False, "copy", ConvertOptions()),
    "flat-delete": (False, "copy", ConvertOptions(delete_eml=True)),
    "bundle-copy": (True, "copy", ConvertOptions()),
    "bundle-move": (True, "move", ConvertOptions()),
}


class _Queued:
    """A watch over one mail file whose conversions the test can hold back."""

    def __init__(self, tmp_path, monkeypatch, mode):
        root = tmp_path.resolve()
        self.inbox, self.out, self.outside = root / "in", root / "out", root / "outside.eml"
        self.inbox.mkdir()
        self.out.mkdir()
        self.outside.write_bytes(_mail("EXTERNAL"))
        self.source = self.inbox / "note.eml"
        self.source.write_bytes(_mail("Original"))
        bundle, handling, self.options = MODES[mode]
        self.processor = watch_cli._CliWatchProcessor(
            input_root=self.inbox, output_root=self.out, bundle=bundle, source_handling=handling,
            json_output=True, pinned_output=watch_cli._pin_output(self.out),
        )
        self.entered = 0
        self.outcomes = []
        self.reads = []
        self.live = asyncio.Queue()
        self.manager = WatchManager(stable_poll_interval=0.001)
        self._pinned = self.processor._pinned_output
        convert, real_open = self.processor.process_admitted_file, _pipeline._open_regular_file

        async def process_admitted_file(path, options, **kwargs):
            self.entered += 1
            self.outcomes.append(await convert(path, options, **kwargs))
            return self.outcomes[-1]

        @contextmanager
        def recording_open(path, **kwargs):
            with real_open(path, **kwargs) as (handle, opened):
                def read(*args):
                    self.reads.append(opened.st_ino)
                    return handle.read(*args)
                yield SimpleNamespace(read=read, fileno=handle.fileno), opened

        self.processor.process_admitted_file = process_admitted_file
        monkeypatch.setattr(watch, "awatch", _events_from(self.live))
        monkeypatch.setattr(_pipeline, "_open_regular_file", recording_open)

    async def start(self):
        await self.manager.start(self.inbox, self.options, self.processor, output_root=self.out)

    def written(self):
        return [path for path in self.out.rglob("*") if path.is_file()]


@pytest.mark.anyio
@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("change", ["symlink-outside", "moved-outside", "moved-to-ignored", "missing", "fifo"])
async def test_queued_source_that_leaves_the_watch_is_not_touched(tmp_path, monkeypatch, capsys, mode, change):
    if change == "fifo" and not hasattr(os, "mkfifo"):
        pytest.skip("needs os.mkfifo")
    queued = _Queued(tmp_path, monkeypatch, mode)
    await queued.processor._lock.acquire()
    await queued.start()
    try:
        await _until(lambda: queued.entered == 1)
        if change.startswith("moved"):
            # The link still names the very file that was found stable.
            folder = tmp_path.resolve() / "elsewhere" if change == "moved-outside" else queued.inbox / ".git"
            folder.mkdir()
            queued.source.rename(folder / "note.eml")
            _link(queued.source, folder / "note.eml")
        else:
            queued.source.unlink()
        if change == "symlink-outside":
            _link(queued.source, queued.outside)
        elif change == "fifo":
            os.mkfifo(queued.source)
        queued.processor._lock.release()
        await _until(lambda: queued.outcomes)
        await asyncio.sleep(0.05)
    finally:
        await queued.manager.stop()
    assert queued.outcomes == [watch.AdmittedOutcome(admitted=False)]
    assert queued.reads == []
    assert queued.outside.read_bytes() == _mail("EXTERNAL")
    assert os.path.lexists(queued.source) is (change != "missing")
    if change.startswith("moved"):
        assert queued.source.read_bytes() == _mail("Original")
    assert queued.written() == [] and _events(capsys) == []
    status = queued.manager.status()
    assert (status.files_detected, status.files_processed, status.failed_events) == (0, 0, 0)
    assert (queued.processor.converted, queued.processor.skipped, queued.processor.errors) == (0, 0, 0)


@pytest.mark.anyio
@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("event", [False, True])
async def test_queued_source_replaced_in_place_converts_once(tmp_path, monkeypatch, capsys, mode, event):
    queued = _Queued(tmp_path, monkeypatch, mode)
    await queued.processor._lock.acquire()
    await queued.start()
    try:
        await _until(lambda: queued.entered == 1)
        replacement = tmp_path / "replacement"
        replacement.write_bytes(_mail("Replacement"))
        replacement.replace(queued.source)
        if event:
            queued.live.put_nowait(queued.source)
            await asyncio.sleep(0.02)
        queued.processor._lock.release()
        await _until(lambda: queued.processor.converted)
        queued.live.put_nowait(queued.source)
        await asyncio.sleep(0.1)
    finally:
        await queued.manager.stop()
    # The replacement was checked for stability again, not converted at once.
    assert [outcome.admitted for outcome in queued.outcomes] == [False, True]
    assert [entry["event"] for entry in _events(capsys)] == ["converted"]
    (note,) = [path for path in queued.written() if path.suffix == ".md"]
    assert "Replacement" in note.read_text(encoding="utf-8")
    assert queued.manager.status().files_detected == 1


@pytest.mark.anyio
@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("change", ["symlink-outside", "missing", "in-root"])
async def test_source_swapped_just_before_the_open_is_not_read(tmp_path, monkeypatch, capsys, mode, change):
    queued = _Queued(tmp_path, monkeypatch, mode)
    recording_open = _pipeline._open_regular_file
    external = queued.outside.stat().st_ino
    original = queued.source.stat().st_ino
    swapped = []

    @contextmanager
    def swap_then_open(path, **kwargs):
        if not swapped:
            swapped.append(path)
            queued.source.rename(tmp_path / "set-aside")
            if change == "symlink-outside":
                _link(queued.source, queued.outside)
            elif change == "in-root":
                queued.source.write_bytes(_mail("Replacement"))
        with recording_open(path, **kwargs) as opened:
            yield opened

    monkeypatch.setattr(_pipeline, "_open_regular_file", swap_then_open)
    await queued.start()
    try:
        await _until(lambda: queued.outcomes)
        if change == "in-root":
            await _until(lambda: queued.processor.converted)
        await asyncio.sleep(0.05)
    finally:
        await queued.manager.stop()
    assert queued.outcomes[0] == watch.AdmittedOutcome(admitted=False, recheck=change == "in-root")
    assert external not in queued.reads and original not in queued.reads
    assert queued.outside.read_bytes() == _mail("EXTERNAL")
    names = [entry["event"] for entry in _events(capsys)]
    if change == "in-root":
        assert names == ["converted"]
        assert len(queued.outcomes) == 2 and queued.outcomes[1].admitted
    else:
        assert names == [] and queued.written() == []
        assert queued.manager.status().files_detected == 0


@pytest.mark.parametrize("inode", [0, 7])
def test_admission_compares_what_the_file_system_can_tell(tmp_path, inode):
    def found(dev=1, ino=inode, size=5, mtime=9):
        return SimpleNamespace(st_dev=dev, st_ino=ino, st_size=size, st_mtime_ns=mtime)

    admission = _pipeline._Admission(tmp_path, tmp_path / "a.eml", (1, inode), (1, inode, 5, 9))
    assert _pipeline._matches_admission(found(), admission)
    assert not _pipeline._matches_admission(found(size=6), admission)
    assert not _pipeline._matches_admission(found(mtime=10), admission)
    assert not _pipeline._matches_admission(found(dev=2), admission)
    assert not _pipeline._matches_admission(found(ino=8), admission)
    assert not _pipeline._matches_admission(found(dev=2, ino=8), admission)
    # Directory conversion admits by identity alone.
    listed = _pipeline._Admission(tmp_path, tmp_path / "a.eml", (1, 7))
    assert _pipeline._matches_admission(found(ino=7, size=6), listed)
    assert not _pipeline._matches_admission(found(ino=8), listed)


@pytest.mark.anyio
@pytest.mark.parametrize("mode", list(MODES))
@pytest.mark.parametrize("stage", ["before-open", "before-remove"])
async def test_same_inode_escape_after_lock_check_is_refused(tmp_path, monkeypatch, capsys, mode, stage):
    if stage == "before-remove" and mode in {"flat", "bundle-copy"}:
        pytest.skip("non-destructive modes do not remove the source")
    queued = _Queued(tmp_path, monkeypatch, mode)
    escaped = tmp_path.resolve() / "moved-outside.eml"
    moved = False

    def move_outside_and_link():
        nonlocal moved
        if moved:
            return
        moved = True
        queued.source.rename(escaped)
        _link(queued.source, escaped)

    if stage == "before-open":
        real_validate = _pipeline._validate_source

        def validate_after_escape(path):
            move_outside_and_link()
            return real_validate(path)

        monkeypatch.setattr(_pipeline, "_validate_source", validate_after_escape)
    else:
        real_render = _pipeline._build_rendered_markdown

        def render_then_escape(*args, **kwargs):
            rendered = real_render(*args, **kwargs)
            move_outside_and_link()
            return rendered

        monkeypatch.setattr(_pipeline, "_build_rendered_markdown", render_then_escape)

    await queued.start()
    try:
        await _until(lambda: bool(queued.outcomes))
        await asyncio.sleep(0.05)
    finally:
        await queued.manager.stop()
        if queued._pinned is not None:
            queued._pinned.close()

    assert moved
    assert escaped.read_bytes() == _mail("Original")
    assert queued.written() == []
    if stage == "before-open":
        assert queued.reads == []
        assert _events(capsys) == []
        assert queued.manager.status().files_detected == 0
    else:
        events = _events(capsys)
        assert [e["event"] for e in events] == ["failed"]
        assert events[0]["source"] == "note.eml"


# --- symlinks into ignored directories -----------------------------------------


@pytest.mark.anyio
@pytest.mark.parametrize("target", [".git/secret.eml", ".venv/secret.eml", ".#draft.eml"])
async def test_symlink_to_an_ignored_file_is_never_selected(tmp_path, monkeypatch, target):
    inbox = tmp_path.resolve() / "in"
    hidden = inbox / target
    hidden.parent.mkdir(parents=True)
    hidden.write_bytes(_mail("Hidden"))
    link, plain = inbox / "link.eml", inbox / "plain.eml"
    _link(link, hidden)
    plain.write_bytes(_mail("Plain"))
    processed = []

    class Processor:
        async def process_file(self, path, options):
            processed.append(path)

    async def events(directory, *, watch_filter, stop_event, **kwargs):
        assert not watch_filter(Change.added, str(link))
        yield {(Change.added, str(link))}  # as if it had passed the filter
        await stop_event.wait()

    monkeypatch.setattr(watch, "awatch", events)
    manager = WatchManager(stable_poll_interval=0.001)
    await manager.start(inbox, ConvertOptions(), Processor())
    try:
        assert manager._snapshot_existing_eml_files(inbox) == [plain]
        assert not manager._verify_source(hidden)
        assert await manager._process_candidate(link, ConvertOptions(), Processor())
        await _until(lambda: processed)
        await asyncio.sleep(0.05)
    finally:
        await manager.stop()
    assert processed == [plain]


def test_ignored_names_above_the_root_do_not_reject_a_resolved_target(tmp_path):
    inbox = tmp_path.resolve() / ".venv" / "in"
    inbox.mkdir(parents=True)
    file_filter = watch._EmlFilter(inbox)
    assert file_filter.allows_resolved_target(inbox / "mail.eml")
    assert not file_filter.allows_resolved_target(inbox / ".venv" / "mail.eml")
    assert not file_filter.allows_resolved_target(inbox.parent / "mail.eml")


@pytest.mark.anyio
async def test_watched_root_below_ignored_ancestor_processes_startup_and_live_mail(tmp_path, monkeypatch):
    inbox = tmp_path.resolve() / ".venv" / "in"
    (inbox / "sub").mkdir(parents=True)
    (inbox / ".git").mkdir()
    (inbox / ".venv").mkdir()
    existing_mail = inbox / "sub" / "existing.eml"
    existing_mail.write_bytes(_mail("Existing"))
    (inbox / ".git" / "hidden.eml").write_bytes(_mail("Git"))
    (inbox / ".venv" / "hidden.eml").write_bytes(_mail("Venv"))
    live_mail = inbox / "sub" / "live.eml"
    live_ready = asyncio.Event()
    processed: list[Path] = []

    class Processor:
        async def process_file(self, path, options):
            processed.append(path)

    async def events(directory, *, watch_filter, stop_event, **kwargs):
        await live_ready.wait()
        candidates = [
            (Change.added, str(live_mail)),
            (Change.added, str(inbox / ".git" / "hidden.eml")),
            (Change.added, str(inbox / ".venv" / "hidden.eml")),
        ]
        yield {item for item in candidates if watch_filter(*item)}
        await stop_event.wait()

    monkeypatch.setattr(watch, "awatch", events)
    manager = WatchManager(stable_poll_interval=0.001)
    await manager.start(inbox, ConvertOptions(), Processor())
    try:
        await _until(lambda: existing_mail in processed)
        live_mail.write_bytes(_mail("Live"))
        live_ready.set()
        await _until(lambda: len(processed) == 2)
        await asyncio.sleep(0.05)
    finally:
        await manager.stop()
    assert sorted(processed) == sorted([existing_mail, live_mail])
    assert manager.status().failed_events == 0


@pytest.mark.anyio
async def test_non_eml_symlink_target_is_ignored_without_watcher_error(tmp_path, monkeypatch):
    inbox = tmp_path.resolve() / "in"
    inbox.mkdir()
    target = inbox / "script.py"
    target.write_text("print('not mail')\n", encoding="utf-8")
    alias = inbox / "alias.eml"
    _link(alias, target)
    plain = inbox / "plain.eml"
    plain.write_bytes(_mail("Plain"))
    processed: list[Path] = []

    class Processor:
        async def process_file(self, path, options):
            processed.append(path)

    async def events(directory, *, watch_filter, stop_event, **kwargs):
        assert not watch_filter(Change.added, str(alias))
        yield {(Change.added, str(alias))}  # simulate bypassing watch_filter
        await stop_event.wait()

    monkeypatch.setattr(watch, "awatch", events)
    manager = WatchManager(stable_poll_interval=0.001)
    await manager.start(inbox, ConvertOptions(), Processor())
    try:
        assert manager._snapshot_existing_eml_files(inbox) == [plain]
        assert not manager._verify_source(target)
        assert await manager._process_candidate(alias, ConvertOptions(), Processor())
        await _until(lambda: processed == [plain])
        await asyncio.sleep(0.05)
    finally:
        await manager.stop()
    assert processed == [plain]
    assert manager.status().failed_events == 0
    assert manager.status().last_error is None


@pytest.mark.anyio
async def test_startup_live_buffer_coalesces_duplicates_and_releases_under_load(tmp_path, monkeypatch):
    inbox = tmp_path.resolve() / "in"
    inbox.mkdir()
    existing = [inbox / f"00-old-{i}.eml" for i in range(2)]
    for path in existing:
        path.write_bytes(_mail(path.stem))
    live_paths = [inbox / f"99-live-{i}.eml" for i in range(6)]
    for path in live_paths:
        path.write_bytes(_mail(path.stem))

    scan_started = asyncio.Event()
    real_scan = WatchManager._snapshot_existing_eml_files
    loop = asyncio.get_running_loop()
    release_thread = threading.Event()

    def slow_scan(self, directory):
        found = real_scan(self, directory)
        loop.call_soon_threadsafe(scan_started.set)
        assert release_thread.wait(5)
        return found

    processed: list[Path] = []
    yielded_batches = 0

    class Processor:
        async def process_file(self, path, options):
            processed.append(path)

    async def events(directory, *, stop_event, **kwargs):
        nonlocal yielded_batches
        await scan_started.wait()
        # Flood duplicate and distinct live events before startup finishes.
        for _ in range(3):
            yield {(Change.added, str(live_paths[0])), (Change.added, str(live_paths[1]))}
            yielded_batches += 1
        release_thread.set()
        for path in live_paths[2:]:
            yield {(Change.added, str(path))}
            yielded_batches += 1
        await stop_event.wait()

    monkeypatch.setattr(WatchManager, "_snapshot_existing_eml_files", slow_scan)
    monkeypatch.setattr(watch, "awatch", events)
    manager = WatchManager(stable_poll_interval=0.001, max_concurrent_checks=1, max_pending_paths=2)
    await manager.start(inbox, ConvertOptions(), Processor())
    try:
        await _until(lambda: len(processed) == len(existing) + len(live_paths))
    finally:
        await manager.stop()
    assert set(processed) == set(existing + live_paths)
    assert yielded_batches == 7


# --- volumes without inode numbers ----------------------------------------------


@pytest.fixture
def no_inodes(monkeypatch):
    real_stat = Path.stat

    def stat(path, *args, **kwargs):
        found = real_stat(path, *args, **kwargs)
        return os.stat_result([found.st_mode, 0, *list(found)[2:]])

    monkeypatch.setattr(Path, "stat", stat)


@pytest.mark.usefixtures("no_inodes")
def test_case_variant_output_is_excluded_without_inodes(tmp_path):
    root = tmp_path.resolve()
    (root / "Mail" / "Cabinet").mkdir(parents=True)
    (root / "Mail" / "Inbox").mkdir()
    for name in ("Cabinet/msg.eml", "Inbox/new.eml"):
        (root / "Mail" / name).write_bytes(_mail("x"))
    file_filter = watch._EmlFilter(root / "Mail", root / "mail" / "cabinet")
    assert not file_filter(Change.added, str(root / "Mail" / "Cabinet" / "msg.eml"))
    assert file_filter(Change.added, str(root / "Mail" / "Inbox" / "new.eml"))
    manager = WatchManager()
    manager._file_filter = file_filter
    assert manager._snapshot_existing_eml_files(root / "Mail") == [root / "Mail" / "Inbox" / "new.eml"]


@pytest.mark.anyio
@pytest.mark.usefixtures("no_inodes")
async def test_case_variant_overlap_is_refused_without_inodes(tmp_path):
    (tmp_path / "Mail" / "Cabinet").mkdir(parents=True)
    manager = WatchManager()
    for source, output in (("Mail", "mail"), ("Mail/Cabinet", "mail")):
        with pytest.raises(ValueError, match="output directory"):
            await manager.start(tmp_path / source, ConvertOptions(), object(), output_root=tmp_path / output)
    assert not manager.status().active


@pytest.mark.usefixtures("no_inodes")
def test_watch_root_without_inodes_trusts_only_the_os_spelling(tmp_path):
    inbox = tmp_path.resolve() / "Inbox"
    inbox.mkdir()
    root = watch._WatchRoot(inbox)
    alias = tmp_path.resolve() / "INBOX"
    # A case-sensitive volume makes INBOX another directory, which is outside.
    expected = Path("a.eml") if alias.exists() else None
    if alias.exists() and watch.canonicalize_existing_prefix(alias) != inbox:
        pytest.skip("this platform does not report the spelling on disk")
    assert root.relative(alias / "a.eml") == expected


# --- failed conversions ----------------------------------------------------------


@pytest.mark.anyio
@pytest.mark.parametrize("failure", ["result", "exception"])
async def test_failed_conversion_is_retried_on_the_next_event(tmp_path, monkeypatch, failure):
    source = tmp_path.resolve() / "note.eml"
    source.write_bytes(_mail("Note"))
    live, attempts = asyncio.Queue(), []

    class Processor:
        async def process_file(self, path, options):
            attempts.append(path)
            if len(attempts) == 1 and failure == "exception":
                raise RuntimeError("boom")
            return SimpleNamespace(success=len(attempts) > 1)

    monkeypatch.setattr(watch, "awatch", _events_from(live))
    manager = WatchManager(stable_poll_interval=0.001)
    await manager.start(tmp_path, ConvertOptions(), Processor())
    try:
        await _until(lambda: len(attempts) == 1)
        await asyncio.sleep(0.02)
        assert not manager._is_recent_duplicate(source)
        live.put_nowait(source)
        await _until(lambda: len(attempts) == 2)
        await _until(lambda: manager._is_recent_duplicate(source))
        live.put_nowait(source)
        await asyncio.sleep(0.05)
    finally:
        await manager.stop()
    assert attempts == [source, source]
    assert manager.status().files_detected == 2


@pytest.mark.anyio
@pytest.mark.parametrize("failure", ["result", "exception"])
async def test_in_flight_event_retries_a_failed_conversion_without_looping(tmp_path, monkeypatch, failure):
    source = tmp_path.resolve() / "note.eml"
    source.write_bytes(_mail("Note"))
    live = asyncio.Queue()
    entered, release = asyncio.Event(), asyncio.Event()
    attempts = 0

    class Processor:
        async def process_file(self, path, options):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                entered.set()
                await release.wait()
                if failure == "exception":
                    raise RuntimeError("transient")
                return SimpleNamespace(success=False)
            return SimpleNamespace(success=True)

    monkeypatch.setattr(watch, "awatch", _events_from(live))
    manager = WatchManager(stable_poll_interval=0.001)
    await manager.start(tmp_path, ConvertOptions(), Processor())
    try:
        await asyncio.wait_for(entered.wait(), 2)
        # Deliver an unchanged-signature event while the failing attempt is in flight.
        live.put_nowait(source)
        await asyncio.sleep(0.02)
        release.set()
        await _until(lambda: attempts == 2)
        await _until(lambda: manager._is_recent_duplicate(source))
        await asyncio.sleep(0.05)
    finally:
        await manager.stop()
    assert attempts == 2
    assert manager.status().files_detected == 2


@pytest.mark.anyio
@pytest.mark.parametrize("failure", ["result", "exception"])
async def test_failed_conversion_without_new_event_does_not_retry_loop(tmp_path, monkeypatch, failure):
    source = tmp_path.resolve() / "note.eml"
    source.write_bytes(_mail("Note"))
    live = asyncio.Queue()
    attempts = 0

    class Processor:
        async def process_file(self, path, options):
            nonlocal attempts
            attempts += 1
            if failure == "exception":
                raise RuntimeError("permanent")
            return SimpleNamespace(success=False)

    monkeypatch.setattr(watch, "awatch", _events_from(live))
    manager = WatchManager(stable_poll_interval=0.001)
    await manager.start(tmp_path, ConvertOptions(), Processor())
    try:
        await _until(lambda: attempts == 1)
        await asyncio.sleep(0.05)
    finally:
        await manager.stop()
    assert attempts == 1

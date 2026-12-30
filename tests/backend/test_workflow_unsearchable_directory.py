import asyncio
import os

import pytest

from dead_letter.backend.filesystem import is_link, path_is_within
from dead_letter.backend.watch import WatchManager
from dead_letter.core.types import ConvertOptions


@pytest.fixture
def locked(tmp_path):
    if os.name == "nt" or os.geteuid() == 0:
        pytest.skip("requires POSIX directory search permissions for a non-root user")
    folder = tmp_path / "Inbox" / "shared"
    child = folder / "child"
    child.mkdir(parents=True)
    original_mode = folder.stat().st_mode
    folder.chmod(0o644)
    try:
        try:
            child.stat()
        except PermissionError:
            pass
        else:
            pytest.skip("this filesystem permits searching a directory with mode 0644")
        yield folder
    finally:
        folder.chmod(original_mode)


def test_containment_with_unsearchable_candidate_ancestor(locked, tmp_path):
    alias = tmp_path / "alias"
    alias.symlink_to(locked, target_is_directory=True)
    candidate = locked / "child" / "mail.eml"
    assert path_is_within(candidate, alias)
    assert not path_is_within(candidate, tmp_path / "other")


def test_containment_with_unsearchable_root_anchor(locked, tmp_path):
    alias = tmp_path / "alias"
    alias.symlink_to(locked, target_is_directory=True)
    root = locked / "child"
    assert not is_link(root / "out")
    assert path_is_within(alias / "child" / "mail.eml", root)
    assert not path_is_within(alias / "different" / "mail.eml", root)


@pytest.mark.skipif(os.name == "nt", reason="requires POSIX symlinks")
def test_containment_skips_symlink_loop_on_either_side(tmp_path):
    loop = tmp_path / "loop"
    loop.symlink_to(loop)
    root = tmp_path / "Cabinet"
    root.mkdir()
    assert not path_is_within(loop / "child", root)
    assert not path_is_within(root, loop / "child")


@pytest.mark.anyio
async def test_watch_processes_readable_sibling_of_unsearchable_directory(locked, tmp_path, monkeypatch):
    # Exercise startup discovery without racing live filesystem notifications
    # or permission errors from the OS event backend.
    async def no_arrivals(directory, *, stop_event, **kwargs):
        yield set()
        await stop_event.wait()

    monkeypatch.setattr("dead_letter.backend.watch.awatch", no_arrivals)
    inbox = locked.parent
    source = inbox / "ok.eml"
    source.write_bytes(b"Subject: synthetic\n\nreadable")
    processed = []

    class Processor:
        async def process_file(self, path, options):
            processed.append(path)

    watcher = WatchManager(stable_poll_interval=0.001)
    # The output itself sits below the unsearchable folder, so containment
    # checks cannot inspect it.
    await watcher.start(inbox, ConvertOptions(), Processor(), output_root=locked / "child" / "out")
    try:
        async with asyncio.timeout(3):
            while not processed:
                await asyncio.sleep(0.01)
        status = watcher.status()
        assert status.active
        assert status.files_processed == 1
        assert status.failed_events == 0
    finally:
        await watcher.stop()
    assert processed == [source.resolve()]

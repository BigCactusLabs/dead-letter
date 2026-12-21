"""A symlink loop in a caller path gives one result on every supported Python (#407).

Python 3.12's ``Path.resolve()`` raises RuntimeError for a loop; 3.13+ returns a
path that fails when it is used. Each case runs with the real ``resolve()`` and
with one that raises as 3.12's does, so any interpreter covers both.
"""

from __future__ import annotations

import os
import sys
import zipfile
from pathlib import Path

import pytest

from dead_letter.core import convert, convert_dir, convert_to_bundle
from dead_letter.core.mbox import iter_mbox
from dead_letter.core.mbox_archive import convert_mbox_archive
from dead_letter.core.mbox_import import convert_mbox
from dead_letter.core.types import ConvertOptions

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX symlink loop")

EML = b"From: alice@example.com\nSubject: hi\n\nhello\n"
MBOX = b"From x Mon Jan  1 00:00:00 2024\nFrom: a@example.com\nSubject: s\n\nbody\n"


@pytest.fixture(params=["native", "python-3.12"])
def root(request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path.resolve()
    for name in ("loop", "loop.mbox", "loop.zip", "loop.eml"):
        (root / name).symlink_to(root / name)
    (root / "mail.mbox").write_bytes(MBOX)
    (root / "mail.eml").write_bytes(EML)
    with zipfile.ZipFile(root / "mail.zip", "w") as archive:
        archive.writestr("mail.mbox", MBOX)
    if request.param == "python-3.12":
        original = Path.resolve

        def resolve(self: Path, strict: bool = False) -> Path:
            if any(part.startswith("loop") for part in self.parts):
                raise RuntimeError(f"Symlink loop from {str(self)!r}")
            return original(self, strict=strict)

        monkeypatch.setattr(Path, "resolve", resolve)
    return root


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize(("importer", "name", "message"), [
    (convert_mbox, "loop.mbox", "Expected a regular exported MBOX file: loop.mbox"),
    (convert_mbox_archive, "loop.zip", "Expected a regular exported archive file"),
])
def test_looping_source_is_an_archive_level_failure(
    root: Path, importer, name: str, message: str, dry_run: bool,
) -> None:
    (result,) = importer(root / name, options=ConvertOptions(dry_run=dry_run))

    assert (result.success, result.mbox, result.output) == (False, None, None)
    assert result.error is not None
    assert result.error["code"] == "mbox_archive_error"
    assert message in result.error["message"]


@pytest.mark.parametrize("output", ["loop", "loop/out"])
@pytest.mark.parametrize(("importer", "name"), [(convert_mbox, "mail.mbox"), (convert_mbox_archive, "mail.zip")])
def test_looping_output_fails_per_message_and_not_in_a_dry_run(
    root: Path, importer, name: str, output: str,
) -> None:
    (result,) = importer(root / name, output=root / output)

    assert result.mbox is not None and not result.success
    assert result.error is not None and result.error["code"] == "conversion_error"

    (planned,) = importer(root / name, output=root / output, options=ConvertOptions(dry_run=True))

    assert planned.success and planned.output is None


def test_iter_mbox_refuses_a_looping_source(root: Path) -> None:
    with pytest.raises(ValueError, match="^Expected a regular exported MBOX file: "):
        list(iter_mbox(root / "loop.mbox"))


def test_ordinary_symlinked_source_and_output_still_resolve(root: Path) -> None:
    (root / "real").mkdir()
    (root / "alias").symlink_to(root / "real")
    (root / "alias.mbox").symlink_to(root / "mail.mbox")

    (result,) = convert_mbox(root / "alias.mbox", output=root / "alias")

    assert result.success and result.output is not None
    assert result.output.parent == root / "real"
    assert result.source.startswith("mail.mbox")


def test_looping_eml_paths_through_the_pipeline(root: Path) -> None:
    dry = ConvertOptions(dry_run=True)
    for options in (ConvertOptions(), dry):
        single = convert(root / "loop.eml", options=options)
        bundle = convert_to_bundle(root / "loop.eml", bundle_root=root / "b", options=options)
        assert (single.success, single.source) == (False, root / "loop.eml")
        assert (bundle.success, bundle.source) == (False, root / "loop.eml")
        with pytest.raises(FileNotFoundError):
            convert_dir(root / "loop", options=options)

    assert not convert_to_bundle(root / "mail.eml", bundle_root=root / "loop" / "b", source_handling="copy").success
    planned = convert_to_bundle(root / "mail.eml", bundle_root=root / "loop" / "b", options=dry)
    assert planned.success and planned.bundle is not None
    assert os.fspath(planned.bundle).startswith(os.fspath(root / "loop" / "b"))
    assert (root / "mail.eml").read_bytes() == EML

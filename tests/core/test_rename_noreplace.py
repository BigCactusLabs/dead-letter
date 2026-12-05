"""The atomic no-replace rename shared by upload publication and MBOX resume."""

from __future__ import annotations

import ctypes
import errno
import os
import sys
from pathlib import Path
from typing import Any

import pytest

from dead_letter.core import _rename as rename_module
from dead_letter.core import mbox_resume as resume
from dead_letter.core._rename import NoReplaceRenameUnavailable, rename_noreplace

exclusive_call = pytest.mark.skipif(
    sys.platform not in ("linux", "darwin"), reason="renameat2 and renamex_np exist only on Linux and macOS",
)
posix_only = pytest.mark.skipif(os.name == "nt", reason="Windows uses os.rename, which never replaces")


def _files(tmp_path: Path, existing: bytes | None = None) -> tuple[Path, Path]:
    source, target = tmp_path / ".upload.part", tmp_path / "hello.eml"
    source.write_bytes(b"complete")
    if existing is not None:
        target.write_bytes(existing)
    return source, target


def _raising(error: BaseException):
    def rename(_source: Path, _target: Path) -> None:
        raise error

    return rename


@pytest.mark.usefixtures("requires_exclusive_rename")
def test_moves_to_a_free_name(tmp_path: Path) -> None:
    source, target = _files(tmp_path)

    rename_noreplace(source, target)

    assert not source.exists()
    assert target.read_bytes() == b"complete"


@pytest.mark.parametrize("existing", [b"existing", b""])
@pytest.mark.usefixtures("requires_exclusive_rename")
def test_never_replaces_an_existing_file(tmp_path: Path, existing: bytes) -> None:
    source, target = _files(tmp_path, existing)

    with pytest.raises(FileExistsError) as caught:
        rename_noreplace(source, target)

    assert caught.value.errno == errno.EEXIST
    assert source.read_bytes() == b"complete"
    assert target.read_bytes() == existing


@exclusive_call
@pytest.mark.usefixtures("requires_exclusive_rename")
def test_uses_the_exclusive_call_on_the_real_filesystem(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # renamex_np(RENAME_EXCL) on macOS, renameat2(RENAME_NOREPLACE) on Linux;
    # never a replacing rename, which could overwrite the destination.
    def replacing_rename(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("must not fall back to a replacing rename")

    monkeypatch.setattr(os, "rename", replacing_rename)
    monkeypatch.setattr(os, "replace", replacing_rename)
    source, target = _files(tmp_path, b"existing")

    with pytest.raises(FileExistsError):
        rename_noreplace(source, target)
    rename_noreplace(source, tmp_path / "hello-2.eml")

    assert target.read_bytes() == b"existing"
    assert (tmp_path / "hello-2.eml").read_bytes() == b"complete"
    assert not source.exists()


@posix_only
def test_platform_without_the_call_is_unavailable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source, target = _files(tmp_path)
    monkeypatch.setattr(sys, "platform", "sunos5")

    with pytest.raises(NoReplaceRenameUnavailable) as caught:
        rename_noreplace(source, target)
    monkeypatch.undo()

    assert isinstance(caught.value, OSError)
    assert source.read_bytes() == b"complete"
    assert not target.exists()


@exclusive_call
def test_missing_symbol_is_unavailable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    class LibcWithoutRename:
        pass

    source, target = _files(tmp_path)
    monkeypatch.setattr(ctypes, "CDLL", lambda *_args, **_kwargs: LibcWithoutRename())

    with pytest.raises(NoReplaceRenameUnavailable):
        rename_noreplace(source, target)
    monkeypatch.undo()

    assert source.read_bytes() == b"complete"
    assert not target.exists()


def test_mbox_resume_reports_an_unavailable_rename_as_unsupported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    unavailable = NoReplaceRenameUnavailable("Atomic no-replace rename is unavailable")
    monkeypatch.setattr(resume, "rename_noreplace", _raising(unavailable))

    with pytest.raises(resume.MboxResumeError) as caught:
        resume._rename_directory_noreplace(tmp_path / "pending", tmp_path / "bundle")

    assert (caught.value.code, caught.value.message) == (
        "mbox_resume_unsupported", "Exclusive bundle publication is unavailable",
    )
    assert caught.value.__cause__ is unavailable


@pytest.mark.parametrize("error", [
    FileExistsError(errno.EEXIST, "File exists"),
    OSError(errno.ENOTSUP, "Operation not supported"),
    OSError(errno.EIO, "Input/output error"),
])
def test_mbox_resume_passes_rename_errors_through(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: OSError,
) -> None:
    monkeypatch.setattr(resume, "rename_noreplace", _raising(error))

    with pytest.raises(OSError) as caught:
        resume._rename_directory_noreplace(tmp_path / "pending", tmp_path / "bundle")

    assert caught.value is error


# The requires_exclusive_rename gate -------------------------------------------

_OPT_OUT = "DEAD_LETTER_TESTS_ALLOW_NO_EXCLUSIVE_RENAME"


def _assert_gate_fails(directory: Path) -> str:
    from tests.conftest import check_exclusive_rename

    with pytest.raises(pytest.fail.Exception) as caught:
        try:
            check_exclusive_rename(directory)
        except pytest.skip.Exception as exc:
            # A skip here is the regression this gate exists to prevent.
            raise AssertionError(f"the gate skipped instead of failing: {exc}") from None
    return str(caught.value)


@pytest.mark.parametrize("error", [
    OSError(errno.EINVAL, "Invalid argument"),
    NoReplaceRenameUnavailable("Atomic no-replace rename is unavailable"),
], ids=["EINVAL", "unavailable"])
def test_rename_gate_fails_without_the_opt_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: OSError,
) -> None:
    from tests import conftest

    monkeypatch.delenv(_OPT_OUT, raising=False)
    monkeypatch.setattr(conftest, "_volume_supports_exclusive_rename", lambda _dir: None)
    monkeypatch.setattr(rename_module, "rename_noreplace", _raising(error))

    message = _assert_gate_fails(tmp_path)

    assert _OPT_OUT in message


@pytest.mark.parametrize("error", [
    OSError(errno.EINVAL, "Invalid argument"),
    NoReplaceRenameUnavailable("Atomic no-replace rename is unavailable"),
], ids=["EINVAL", "unavailable"])
def test_rename_gate_skips_with_the_opt_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: OSError,
) -> None:
    from tests.conftest import check_exclusive_rename

    monkeypatch.setenv(_OPT_OUT, "1")
    monkeypatch.setattr(rename_module, "rename_noreplace", _raising(error))

    with pytest.raises(pytest.skip.Exception):
        check_exclusive_rename(tmp_path)


def test_rename_gate_passes_on_the_real_volume(tmp_path: Path) -> None:
    from tests.conftest import check_exclusive_rename

    check_exclusive_rename(tmp_path)
    assert not (tmp_path / ".rename-probe-source").exists()
    assert not (tmp_path / ".rename-probe-target").exists()


@pytest.mark.parametrize("code", [
    errno.ENOTSUP,
    errno.EOPNOTSUPP,
    errno.EINVAL,
    errno.ENOSYS,
])
def test_rename_gate_auto_skips_when_volume_probe_says_unsupported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code: int,
) -> None:
    from tests import conftest

    monkeypatch.delenv(_OPT_OUT, raising=False)
    monkeypatch.setattr(conftest, "_volume_supports_exclusive_rename", lambda _dir: False)
    monkeypatch.setattr(
        rename_module, "rename_noreplace", _raising(OSError(code, os.strerror(code))),
    )

    with pytest.raises(pytest.skip.Exception):
        conftest.check_exclusive_rename(tmp_path)

    assert not (tmp_path / ".rename-probe-source").exists()


def test_rename_gate_fails_when_unsupported_volume_has_unavailable_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests import conftest

    monkeypatch.delenv(_OPT_OUT, raising=False)
    monkeypatch.setattr(conftest, "_volume_supports_exclusive_rename", lambda _dir: False)
    monkeypatch.setattr(
        rename_module,
        "rename_noreplace",
        _raising(NoReplaceRenameUnavailable("Atomic no-replace rename is unavailable")),
    )

    _assert_gate_fails(tmp_path)


@pytest.mark.parametrize("opt_out", [False, True], ids=["default", "opt_out"])
def test_rename_gate_fails_when_unsupported_volume_hits_io_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, opt_out: bool,
) -> None:
    from tests import conftest

    if opt_out:
        monkeypatch.setenv(_OPT_OUT, "1")
    else:
        monkeypatch.delenv(_OPT_OUT, raising=False)
    monkeypatch.setattr(conftest, "_volume_supports_exclusive_rename", lambda _dir: False)
    monkeypatch.setattr(
        rename_module, "rename_noreplace", _raising(OSError(errno.EIO, "Input/output error")),
    )

    if opt_out:
        with pytest.raises(OSError) as caught:
            conftest.check_exclusive_rename(tmp_path)
        assert caught.value.errno == errno.EIO
    else:
        _assert_gate_fails(tmp_path)


@pytest.mark.parametrize("code", [errno.ENOTSUP, errno.EINVAL])
def test_rename_gate_requires_opt_out_when_volume_probe_is_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code: int,
) -> None:
    from tests import conftest

    monkeypatch.setattr(conftest, "_volume_supports_exclusive_rename", lambda _dir: None)
    monkeypatch.setattr(
        rename_module, "rename_noreplace", _raising(OSError(code, os.strerror(code))),
    )

    monkeypatch.delenv(_OPT_OUT, raising=False)
    message = _assert_gate_fails(tmp_path)
    assert _OPT_OUT in message

    monkeypatch.setenv(_OPT_OUT, "1")
    with pytest.raises(pytest.skip.Exception):
        conftest.check_exclusive_rename(tmp_path)


def test_rename_gate_fails_when_volume_probe_confirms_support(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests import conftest

    monkeypatch.delenv(_OPT_OUT, raising=False)
    monkeypatch.setattr(conftest, "_volume_supports_exclusive_rename", lambda _dir: True)
    monkeypatch.setattr(
        rename_module,
        "rename_noreplace",
        _raising(OSError(errno.ENOTSUP, "Operation not supported")),
    )

    message = _assert_gate_fails(tmp_path)
    assert _OPT_OUT in message


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS getattrlist live probe")
def test_darwin_live_probe_matches_working_volume(
    requires_exclusive_rename: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests import conftest

    supported = conftest._volume_supports_exclusive_rename(tmp_path)
    assert supported in {True, None}
    assert supported is not False
    monkeypatch.delenv(_OPT_OUT, raising=False)
    monkeypatch.setattr(
        rename_module,
        "rename_noreplace",
        _raising(OSError(errno.ENOTSUP, "Operation not supported")),
    )

    _assert_gate_fails(tmp_path)


@pytest.mark.parametrize(
    ("rc", "buf_length", "valid_bits", "cap_bits", "expected"),
    [
        (0, 36, 0x00080000, 0x00080000, True),
        (0, 36, 0x00080000, 0, False),
        (0, 36, 0, 0x00080000, None),
        (0, 36, 0, 0, None),
        (-1, 36, 0x00080000, 0x00080000, None),
        (0, 16, 0x00080000, 0x00080000, None),
    ],
    ids=["valid-cap", "valid-nocap", "invalid-with-cap", "invalid-zero", "error-rc", "truncated"],
)
def test_darwin_getattrlist_probe_interprets_capabilities(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    rc: int,
    buf_length: int,
    valid_bits: int,
    cap_bits: int,
    expected: bool | None,
) -> None:
    from tests import conftest

    observed: list[tuple[bytes, int, int, int]] = []

    def fake_getattrlist(
        path: bytes,
        attr_list_ptr: Any,
        buf_ptr: Any,
        buf_size: int,
        options: int,
    ) -> int:
        attr_list = ctypes.cast(attr_list_ptr, ctypes.POINTER(conftest._DarwinAttrList)).contents
        observed.append((path, attr_list.bitmapcount, attr_list.volattr, options))
        assert buf_size == ctypes.sizeof(conftest._DarwinVolCapabilitiesBuf)
        buf = ctypes.cast(
            buf_ptr, ctypes.POINTER(conftest._DarwinVolCapabilitiesBuf),
        ).contents
        buf.length = buf_length
        buf.valid[conftest._VOL_CAPABILITIES_INTERFACES] = valid_bits
        buf.capabilities[conftest._VOL_CAPABILITIES_INTERFACES] = cap_bits
        return rc

    class FakeLibc:
        def __init__(self) -> None:
            self.getattrlist = fake_getattrlist

    monkeypatch.setattr(ctypes, "CDLL", lambda *_args, **_kwargs: FakeLibc())

    assert conftest._darwin_volume_supports_exclusive_rename(tmp_path) is expected
    assert observed == [(
        os.fsencode(tmp_path),
        conftest._ATTR_BIT_MAP_COUNT,
        conftest._ATTR_VOL_INFO | conftest._ATTR_VOL_CAPABILITIES,
        0,
    )]


def test_darwin_getattrlist_probe_handles_missing_symbol_and_cdll_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests import conftest

    class LibcWithoutGetattrlist:
        pass

    monkeypatch.setattr(ctypes, "CDLL", lambda *_args, **_kwargs: LibcWithoutGetattrlist())
    assert conftest._darwin_volume_supports_exclusive_rename(tmp_path) is None

    def failing_cdll(*_args: object, **_kwargs: object) -> object:
        raise OSError("cannot load libc")

    monkeypatch.setattr(ctypes, "CDLL", failing_cdll)
    assert conftest._darwin_volume_supports_exclusive_rename(tmp_path) is None


_SYNTHETIC_MOUNTINFO = "\n".join([
    "22 1 0:21 / /proc rw,nosuid,nodev,noexec,relatime - proc proc rw",
    "36 35 8:1 / / rw,relatime - ext4 /dev/sda1 rw",
    "41 36 0:45 /sub /mnt/net\\040share rw,nosuid shared:1 master:2 - nfs4 server:/export rw,vers=4.2",
    "55 36 8:17 /dir\\040one /media/My\\040Drive rw,relatime shared:7 - exfat /dev/sdb1 rw",
    "56 36 8:18 / /media/usb-fat rw,relatime shared:8 propagate_from:3 - vfat /dev/sdb2 rw",
    "57 36 8:19 / /media/ntfs rw,relatime - fuseblk /dev/sdc1 rw",
    "58 36 8:1 /var/tmp /tmp rw,relatime shared:1 - ext4 /dev/sda1 rw",
    "59 36 9:1 /a /mnt/conflict-a rw - ext4 /dev/md0 rw",
    "60 36 9:1 /b /mnt/conflict-b rw - nfs4 server:/other rw",
    "malformed line without separator",
    "1 2 3:4 / /short - ext4",
])


@pytest.mark.parametrize(
    ("dev_id", "expected"),
    [
        ("8:1", "ext4"),
        ("0:45", "nfs4"),
        ("8:17", "exfat"),
        ("8:18", "vfat"),
        ("8:19", "fuseblk"),
        ("9:1", None),
        ("99:99", None),
        ("3:4", None),
    ],
    ids=[
        "bind-mounted-ext4",
        "optional-fields-and-space-nfs4",
        "escaped-spaces-exfat",
        "multiple-optional-fields-vfat",
        "fuseblk",
        "conflicting-fs-types",
        "missing-device",
        "malformed-short-left",
    ],
)
def test_linux_mountinfo_parser_handles_realistic_entries(
    dev_id: str, expected: str | None,
) -> None:
    from tests.conftest import _linux_fs_type_from_mountinfo

    assert _linux_fs_type_from_mountinfo(_SYNTHETIC_MOUNTINFO, dev_id) == expected


@pytest.mark.parametrize(
    ("fs_type", "expected"),
    [
        ("ext2", True),
        ("ext3", True),
        ("ext4", True),
        ("xfs", True),
        ("btrfs", True),
        ("tmpfs", True),
        ("vfat", True),
        ("exfat", True),
        ("msdos", True),
        ("f2fs", True),
        ("zfs", True),
        ("overlay", True),
        ("ramfs", True),
        ("nfs", False),
        ("nfs4", False),
        ("ecryptfs", False),
        ("9p", False),
        ("fuseblk", None),
        ("fuse.sshfs", None),
    ],
)
def test_linux_volume_probe_classifies_filesystems(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fs_type: str, expected: bool | None,
) -> None:
    from tests.conftest import _linux_volume_supports_exclusive_rename

    mountinfo = tmp_path / "mountinfo"
    mountinfo.write_text(
        f"36 35 42:7 / /mnt/test\\040dir rw,relatime shared:1 - {fs_type} /dev/test rw\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(os, "major", lambda _dev: 42, raising=False)
    monkeypatch.setattr(os, "minor", lambda _dev: 7, raising=False)

    assert _linux_volume_supports_exclusive_rename(tmp_path, mountinfo_path=mountinfo) is expected


def test_linux_volume_probe_returns_none_when_mountinfo_unreadable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.conftest import _linux_volume_supports_exclusive_rename

    monkeypatch.setattr(os, "major", lambda _dev: 42, raising=False)
    monkeypatch.setattr(os, "minor", lambda _dev: 7, raising=False)

    assert _linux_volume_supports_exclusive_rename(
        tmp_path, mountinfo_path=tmp_path / "missing-mountinfo",
    ) is None


@posix_only
def test_volume_probe_dispatches_by_platform(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests import conftest

    monkeypatch.setattr(conftest, "_darwin_volume_supports_exclusive_rename", lambda _dir: False)
    monkeypatch.setattr(conftest, "_linux_volume_supports_exclusive_rename", lambda _dir: True)

    monkeypatch.setattr(sys, "platform", "darwin")
    assert conftest._volume_supports_exclusive_rename(tmp_path) is False

    monkeypatch.setattr(sys, "platform", "linux")
    assert conftest._volume_supports_exclusive_rename(tmp_path) is True

    monkeypatch.setattr(sys, "platform", "sunos5")
    assert conftest._volume_supports_exclusive_rename(tmp_path) is None


def test_volume_probe_returns_true_on_windows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests import conftest

    monkeypatch.setattr(os, "name", "nt")
    assert conftest._volume_supports_exclusive_rename(tmp_path) is True

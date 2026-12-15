"""Bounded property tests in CI, with an opt-in longer local profile."""

from __future__ import annotations

from contextlib import suppress
import ctypes
import errno
import os
import sys
from pathlib import Path

import pytest
from hypothesis import HealthCheck, settings


# The deadline is per example. On a shared CI runner under pytest-xdist an
# example that takes 4 ms has stalled for 1.2 s and 2.0 s, so the limit only
# has to catch an example that is orders of magnitude too slow.
settings.register_profile("ci", derandomize=True, max_examples=30, deadline=5000, print_blob=True)
settings.register_profile(
    "fuzz", max_examples=300, deadline=None, print_blob=True,
    suppress_health_check=(HealthCheck.too_slow,),
)
settings.load_profile(os.environ.get("HYPOTHESIS_PROFILE", "ci"))


_NO_EXCLUSIVE_RENAME_OPT_OUT = "DEAD_LETTER_TESTS_ALLOW_NO_EXCLUSIVE_RENAME"
_UNSUPPORTED_RENAME_ERRNOS = frozenset({
    errno.ENOTSUP,
    errno.EOPNOTSUPP,
    errno.EINVAL,
    errno.ENOSYS,
})

# Darwin <sys/attr.h> volume capability constants for getattrlist(2).
_ATTR_BIT_MAP_COUNT = 5
_ATTR_VOL_CAPABILITIES = 0x00020000
_ATTR_VOL_INFO = 0x80000000
_VOL_CAPABILITIES_INTERFACES = 1
_VOL_CAP_INT_RENAME_EXCL = 0x00080000

# Linux kernel filesystems: vfat/exfat/msdos support RENAME_NOREPLACE via VFS
# directory locking, whereas nfs/nfs4/ecryptfs/9p unconditionally reject flags.
_LINUX_NO_EXCLUSIVE_RENAME_FS = frozenset({"nfs", "nfs4", "ecryptfs", "9p"})
_LINUX_EXCLUSIVE_RENAME_FS = frozenset({
    "ext2",
    "ext3",
    "ext4",
    "xfs",
    "btrfs",
    "tmpfs",
    "vfat",
    "exfat",
    "msdos",
    "f2fs",
    "zfs",
    "overlay",
    "ramfs",
})


class _DarwinAttrList(ctypes.Structure):
    _fields_ = [
        ("bitmapcount", ctypes.c_ushort),
        ("reserved", ctypes.c_uint16),
        ("commonattr", ctypes.c_uint32),
        ("volattr", ctypes.c_uint32),
        ("dirattr", ctypes.c_uint32),
        ("fileattr", ctypes.c_uint32),
        ("forkattr", ctypes.c_uint32),
    ]


class _DarwinVolCapabilitiesBuf(ctypes.Structure):
    _fields_ = [
        ("length", ctypes.c_uint32),
        ("capabilities", ctypes.c_uint32 * 4),
        ("valid", ctypes.c_uint32 * 4),
    ]


def _darwin_volume_supports_exclusive_rename(directory: Path) -> bool | None:
    """Query macOS ``getattrlist(ATTR_VOL_CAPABILITIES)`` for ``VOL_CAP_INT_RENAME_EXCL``."""
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        getattrlist = libc.getattrlist
        getattrlist.argtypes = [
            ctypes.c_char_p,
            ctypes.POINTER(_DarwinAttrList),
            ctypes.c_void_p,
            ctypes.c_size_t,
            ctypes.c_ulong,
        ]
        getattrlist.restype = ctypes.c_int
    except (AttributeError, OSError):
        return None

    attr_list = _DarwinAttrList(
        bitmapcount=_ATTR_BIT_MAP_COUNT,
        volattr=_ATTR_VOL_INFO | _ATTR_VOL_CAPABILITIES,
    )
    attr_buf = _DarwinVolCapabilitiesBuf()
    try:
        encoded = os.fsencode(directory)
    except (OSError, TypeError, ValueError):
        return None
    rc = getattrlist(
        encoded,
        ctypes.byref(attr_list),
        ctypes.byref(attr_buf),
        ctypes.sizeof(attr_buf),
        0,
    )
    if rc != 0 or attr_buf.length < ctypes.sizeof(attr_buf):
        return None
    valid = attr_buf.valid[_VOL_CAPABILITIES_INTERFACES]
    if not (valid & _VOL_CAP_INT_RENAME_EXCL):
        return None
    capabilities = attr_buf.capabilities[_VOL_CAPABILITIES_INTERFACES]
    return bool(capabilities & _VOL_CAP_INT_RENAME_EXCL)


def _linux_fs_type_from_mountinfo(mountinfo: str, dev_id: str) -> str | None:
    """Return the unique filesystem type for ``dev_id`` ('major:minor') in mountinfo."""
    matched: set[str] = set()
    for line in mountinfo.splitlines():
        before, sep, after = line.partition(" - ")
        if not sep:
            continue
        left_fields = before.split()
        right_fields = after.split()
        if len(left_fields) < 6 or not right_fields:
            continue
        if left_fields[2] == dev_id:
            matched.add(right_fields[0])
    if len(matched) != 1:
        return None
    return next(iter(matched))


def _linux_volume_supports_exclusive_rename(
    directory: Path,
    *,
    mountinfo_path: Path = Path("/proc/self/mountinfo"),
) -> bool | None:
    """Return whether ``directory``'s Linux filesystem supports ``RENAME_NOREPLACE``."""
    try:
        st = directory.stat()
        dev_id = f"{os.major(st.st_dev)}:{os.minor(st.st_dev)}"
        mountinfo = mountinfo_path.read_text(encoding="utf-8", errors="replace")
    except (AttributeError, OSError):
        return None
    fs_type = _linux_fs_type_from_mountinfo(mountinfo, dev_id)
    if fs_type in _LINUX_NO_EXCLUSIVE_RENAME_FS:
        return False
    if fs_type in _LINUX_EXCLUSIVE_RENAME_FS:
        return True
    return None


def _volume_supports_exclusive_rename(directory: Path) -> bool | None:
    """Probe whether ``directory``'s filesystem supports atomic no-replace rename.

    Returns ``True`` when the OS confirms support, ``False`` when the OS
    confirms the volume lacks support, or ``None`` when capability is unknown.
    """
    if os.name == "nt":
        return True
    if sys.platform == "darwin":
        return _darwin_volume_supports_exclusive_rename(directory)
    if sys.platform == "linux":
        return _linux_volume_supports_exclusive_rename(directory)
    return None


def check_exclusive_rename(directory: Path) -> None:
    """Fail unless the real rename primitive works on this volume.

    A broken primitive and a volume without the call look alike, so the gate
    auto-skips only when the OS confirms the volume lacks exclusive rename;
    otherwise it fails unless the developer explicitly opts out for an unknown
    filesystem.
    """
    from dead_letter.core._rename import NoReplaceRenameUnavailable, rename_noreplace

    source = directory / ".rename-probe-source"
    target = directory / ".rename-probe-target"
    source.touch()
    try:
        rename_noreplace(source, target)
    except OSError as exc:
        with suppress(OSError):
            source.unlink(missing_ok=True)
        supported = _volume_supports_exclusive_rename(directory)
        if (
            supported is False
            and not isinstance(exc, NoReplaceRenameUnavailable)
            and exc.errno in _UNSUPPORTED_RENAME_ERRNOS
        ):
            pytest.skip(f"test volume does not support exclusive rename: {exc}")
        if os.environ.get(_NO_EXCLUSIVE_RENAME_OPT_OUT) == "1":
            if isinstance(exc, NoReplaceRenameUnavailable):
                pytest.skip(str(exc))
            if exc.errno in _UNSUPPORTED_RENAME_ERRNOS:
                pytest.skip(f"test volume has no exclusive rename: {exc}")
            raise
        code = errno.errorcode.get(exc.errno, "no errno") if exc.errno else "no errno"
        capability = {True: "supported", False: "unsupported", None: "unknown"}[supported]
        pytest.fail(
            f"exclusive rename failed on the test volume ({code}, capability={capability}): {exc}. "
            f"On a temp volume without the call whose filesystem capability is unknown, "
            f"set {_NO_EXCLUSIVE_RENAME_OPT_OUT}=1 to skip these tests.",
            pytrace=False,
        )
    else:
        with suppress(OSError):
            target.unlink(missing_ok=True)


@pytest.fixture
def requires_exclusive_rename(tmp_path: Path) -> None:
    check_exclusive_rename(tmp_path)

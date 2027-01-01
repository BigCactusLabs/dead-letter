"""Opt-in MBOX recovery: durable receipts and no-clobber publication.

The journal is local, private application state, not a portable/trusted input
format. It contains no executable paths. MIME conversion stays in mbox_import.
"""

from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import sqlite3
import stat
import sys
from contextlib import ExitStack, closing, contextmanager, suppress
from dataclasses import asdict, replace
from importlib.metadata import version
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Iterator, cast

from dead_letter.core._rename import NoReplaceRenameUnavailable, rename_noreplace
from dead_letter.core.mbox import _REPLACED_ERRNOS

if TYPE_CHECKING:
    from dead_letter.core.apple_mail import StoreOutput
    from dead_letter.core.mbox import UnescapeMode
    from dead_letter.core.mbox_isolation import _BatchItem, _WorkerRunResult

MAX_RECEIPT_BYTES = 1024 * 1024
_HEX = re.compile(r"[0-9a-f]{64}\Z")
# os.link errnos meaning the output filesystem cannot provide no-clobber links.
_NO_LINK_ERRNOS = frozenset(
    getattr(errno, name) for name in ("EPERM", "ENOTSUP", "EOPNOTSUPP", "EXDEV") if hasattr(errno, name)
)
_STATE_NAME = ".dead-letter-resume"


class MboxResumeError(ValueError):
    """A recovery conflict; never permission to remove a user's output."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code, self.message = code, message


def _conflict(message: str) -> MboxResumeError:
    return MboxResumeError("mbox_resume_conflict", message)


def _io_error(exc: OSError | sqlite3.Error) -> MboxResumeError:
    """Name only a known errno/SQLite code; never paths, strerror or parser text."""
    reason = None
    if isinstance(exc, OSError):
        reason = errno.errorcode.get(exc.errno) if type(exc.errno) is int else None
    else:
        name = getattr(exc, "sqlite_errorname", None)
        reason = name if isinstance(name, str) and re.fullmatch(r"SQLITE_[A-Z_]+", name) else None
    detail = f" ({reason})" if reason else ""
    return MboxResumeError("mbox_resume_io_error", f"Resume import failed{detail}; journal and outputs retained")


def _json(value: Any) -> str:
    encoded = json.dumps(value, ensure_ascii=True, sort_keys=True, allow_nan=False)
    if len(encoded) > MAX_RECEIPT_BYTES:
        raise MboxResumeError("mbox_resume_receipt_limit", "Resume receipt exceeds 1 MiB")
    return encoded


def _signature(value: os.stat_result) -> tuple[int, ...]:
    return value.st_dev, value.st_ino, value.st_size, value.st_mtime_ns


def _same_file_identity(left: os.stat_result, right: os.stat_result) -> bool:
    """True when both stats carry a usable inode for the same file."""
    return bool(left.st_ino) and bool(right.st_ino) and os.path.samestat(left, right)


class StagedDigest:
    """Size and SHA-256 computed while a private archive member was written.

    Internal only: created by archive staging, never read from a caller path,
    a journal or user input. ``signature`` is the staged file's post-write
    (st_dev, st_ino, st_size, st_mtime_ns); any mismatch means a full rehash.
    """

    __slots__ = ("sha256", "signature", "size")

    def __init__(self, signature: tuple[int, int, int, int], size: int, sha256: str) -> None:
        self.signature, self.size, self.sha256 = signature, size, sha256


def _staged_digest(path: Path, staged: StagedDigest) -> tuple[int, str] | None:
    """Reuse a staging-time digest only for the very file it described."""
    if type(staged) is not StagedDigest or not _HEX.fullmatch(staged.sha256):
        return None
    try:
        before = path.lstat()
        if not stat.S_ISREG(before.st_mode):
            return None
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
        try:
            opened = os.fstat(fd)
        finally:
            os.close(fd)
    except OSError:
        return None
    if (
        not stat.S_ISREG(opened.st_mode) or not _same_file_identity(before, opened)
        or _signature(opened) != staged.signature or opened.st_size != staged.size
    ):
        return None
    return staged.size, staged.sha256


def _directory(path: Path) -> None:
    if not stat.S_ISDIR(path.lstat().st_mode) or path.is_junction():
        raise _conflict("Resume directories must not be links or special files")


def _sync_directory(path: Path) -> None:
    # Python offers no portable Windows directory flush. This is explicitly
    # weaker than a power-loss guarantee; SQLite still flushes its own files.
    if os.name != "nt":
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def _digest(
    path: Path, *, sync: bool = False, check: Callable[[], None] | None = None,
    expected_signature: tuple[int, int, int, int] | None = None,
) -> tuple[int, str]:
    flags = (os.O_RDWR if sync else os.O_RDONLY) | getattr(os, "O_NOFOLLOW", 0)
    flags |= getattr(os, "O_NONBLOCK", 0)
    before = path.lstat()
    if not stat.S_ISREG(before.st_mode):
        raise _conflict("Resume artifacts must be regular files, not links")
    if before.st_ino <= 0:
        raise MboxResumeError(
            "mbox_resume_unsupported",
            "Cannot verify resume artifact identity on a filesystem without inode numbers",
        )
    fd = os.open(path, flags)
    with os.fdopen(fd, "rb") as stream:
        opened = os.fstat(stream.fileno())
        if not stat.S_ISREG(opened.st_mode):
            raise _conflict("Resume artifact changed while opening")
        if opened.st_ino <= 0:
            raise MboxResumeError(
                "mbox_resume_unsupported",
                "Cannot verify resume artifact identity on a filesystem without inode numbers",
            )
        if not _same_file_identity(before, opened):
            raise _conflict("Resume artifact changed while opening")
        if expected_signature is not None and _signature(opened) != expected_signature:
            raise _conflict("MBOX changed before fingerprinting")
        if check is None:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        else:
            # A whole-archive pass can take minutes; stop between chunks.
            hasher = hashlib.sha256()
            while chunk := stream.read(1 << 20):
                check()
                hasher.update(chunk)
            digest = hasher.hexdigest()
        if sync:
            os.fsync(stream.fileno())
        if _signature(opened) != _signature(os.fstat(stream.fileno())):
            raise _conflict("Resume artifact changed while hashing")
    if _signature(opened) != _signature(path.lstat()):
        raise _conflict("Resume artifact changed while hashing")
    return opened.st_size, digest


@contextmanager
def _lock(path: Path) -> Iterator[None]:
    if path.exists() or path.is_symlink():
        if not stat.S_ISREG(path.lstat().st_mode):
            raise _conflict("Resume lock must be a regular file")
    fd = os.open(path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise _conflict("Resume lock must be a regular file")
        try:
            if os.name == "nt":
                import msvcrt
                # A persistent byte-range lock; never delete/recreate this file.
                if os.fstat(fd).st_size == 0:
                    os.write(fd, b"\0")
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise MboxResumeError("mbox_resume_busy", "Another import holds the resume lock") from exc
        try:
            yield
        finally:
            if os.name == "nt":
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


# The layout is fixed-depth; neither a receipt nor a MIME filename can choose
# an arbitrary path. The count and JSON caps bound manifest memory per record.
MAX_BUNDLE_FILES = 4096
_LIMIT_MESSAGES = frozenset({"Resume receipt exceeds 1 MiB", "Resume bundle exceeds the file-count limit"})


def _rename_directory_noreplace(source: Path, target: Path) -> None:
    """Publish a complete directory without replacing even an empty destination."""
    try:
        rename_noreplace(source, target)
    except NoReplaceRenameUnavailable as exc:
        raise MboxResumeError("mbox_resume_unsupported", "Exclusive bundle publication is unavailable") from exc


def _probe_bundle_publication(state: Path) -> None:
    """Test the actual filesystem's no-replace behavior before converting mail."""
    from tempfile import TemporaryDirectory

    try:
        with TemporaryDirectory(prefix=".publish-probe-", dir=state) as temporary:
            source, target = Path(temporary) / "source", Path(temporary) / "target"
            source.mkdir()
            target.mkdir()
            before = target.stat()
            if not before.st_ino:
                raise MboxResumeError(
                    "mbox_resume_unsupported", "Filesystem cannot verify bundle directory identity"
                )
            (source / "probe").write_bytes(b"probe")
            try:
                _rename_directory_noreplace(source, target)
            except FileExistsError:
                pass
            else:
                raise MboxResumeError("mbox_resume_unsupported", "Filesystem did not preserve an existing destination")
            after = target.stat()
            if not after.st_ino:
                raise MboxResumeError(
                    "mbox_resume_unsupported", "Filesystem cannot verify bundle directory identity"
                )
            if not _same_file_identity(before, after) or (source / "probe").read_bytes() != b"probe":
                raise _conflict("Bundle publication probe was modified")
            target.rmdir()
            _rename_directory_noreplace(source, target)
            if source.exists() or (target / "probe").read_bytes() != b"probe":
                raise MboxResumeError("mbox_resume_unsupported", "Filesystem did not publish the probe directory")
    except OSError as exc:
        raise MboxResumeError("mbox_resume_unsupported", "Filesystem cannot provide exclusive bundle publication") from exc


def supports_bundle_resume(directory: Path) -> bool:
    """Whether ``directory``'s filesystem provides exclusive bundle publication.

    Leaves no files behind. Callers that cannot resume may still run an
    ordinary import; the journal repeats this probe before binding a layout.
    """
    try:
        _probe_bundle_publication(directory)
    except MboxResumeError:
        return False
    return True


def _bundle_names(bundle: Path, *, complete: bool) -> set[str]:
    _directory(bundle)
    with os.scandir(bundle) as entries:
        names = {entry.name for _, entry in zip(range(4), entries)}
    if not names <= {"message.md", "source.eml", "attachments"}:
        raise _conflict("Unexpected files in resume bundle; nothing was removed")
    if complete and not {"message.md", "source.eml"} <= names:
        raise _conflict("Resume bundle is missing a required file")
    if "attachments" in names:
        _directory(bundle / "attachments")
    return names


def _regular_member(path: Path) -> None:
    if not stat.S_ISREG(path.lstat().st_mode):
        raise _conflict("Resume bundle members must be regular files, not links or directories")


def _bundle_files(bundle: Path, *, complete: bool = True) -> tuple[bool, list[Path]]:
    names = _bundle_names(bundle, complete=complete)
    paths = [bundle / name for name in sorted(names - {"attachments"})]
    if "attachments" in names:
        with os.scandir(bundle / "attachments") as entries:
            for entry in entries:
                if len(paths) >= MAX_BUNDLE_FILES:
                    raise MboxResumeError("mbox_resume_receipt_limit", "Resume bundle exceeds the file-count limit")
                paths.append(bundle / "attachments" / entry.name)
    for path in paths:
        _regular_member(path)
    return "attachments" in names, sorted(paths)


def _check_bundle_layout(bundle: Path) -> None:
    """Validate a possibly partial or over-limit bundle in constant memory.

    The fixed-depth layout and regular-file rules of ``_bundle_files``, checked
    one directory entry at a time: cleanup never builds the member list, so an
    attachment count beyond the manifest cap costs no parent memory.
    """
    names = _bundle_names(bundle, complete=False)
    for name in names - {"attachments"}:
        _regular_member(bundle / name)
    if "attachments" in names:
        with os.scandir(bundle / "attachments") as entries:
            for entry in entries:
                _regular_member(bundle / "attachments" / entry.name)


def _manifest_fingerprint(manifest: Any) -> tuple[int, str]:
    if not isinstance(manifest, dict) or set(manifest) != {"attachments", "files"}:
        raise _conflict("Invalid bundle manifest")
    members = manifest["files"]
    if type(manifest["attachments"]) is not bool or not isinstance(members, dict):
        raise _conflict("Invalid bundle manifest types")
    if not {"message.md", "source.eml"} <= members.keys() or len(members) > MAX_BUNDLE_FILES:
        raise _conflict("Invalid bundle manifest membership")
    total = 0
    for name, fingerprint in members.items():
        if name not in {"message.md", "source.eml"}:
            if not isinstance(name, str) or not name.startswith("attachments/") or not manifest["attachments"]:
                raise _conflict("Invalid bundle manifest path")
            leaf = name[len("attachments/"):]
            if leaf in {"", ".", ".."} or any(char in leaf for char in ("/", "\\", "\0")):
                raise _conflict("Invalid bundle manifest basename")
        if (
            not isinstance(fingerprint, list) or len(fingerprint) != 2
            or type(fingerprint[0]) is not int or fingerprint[0] < 0
            or not isinstance(fingerprint[1], str) or not _HEX.fullmatch(fingerprint[1])
        ):
            raise _conflict("Invalid bundle member fingerprint")
        total += fingerprint[0]
    if total >= 2**63:
        raise _conflict("Invalid bundle byte count")
    return total, hashlib.sha256(_json(manifest).encode("ascii")).hexdigest()


def _bundle_snapshot(bundle: Path, *, sync: bool = False) -> tuple[dict[str, Any], int]:
    attachments, paths = _bundle_files(bundle)
    before = bundle.lstat()
    if before.st_ino <= 0:
        raise MboxResumeError("mbox_resume_unsupported", "Resume bundle directory has no usable inode identity")
    nested = (bundle / "attachments").lstat() if attachments else None
    if nested is not None and nested.st_ino <= 0:
        raise MboxResumeError("mbox_resume_unsupported", "Resume bundle directory has no usable inode identity")
    manifest = {"attachments": attachments, "files": {
        path.relative_to(bundle).as_posix(): list(_digest(path, sync=sync)) for path in paths
    }}
    _manifest_fingerprint(manifest)
    if sync:
        if attachments:
            _sync_directory(bundle / "attachments")
        _sync_directory(bundle)
    if _signature(bundle.lstat()) != _signature(before) or (
        nested is not None and _signature((bundle / "attachments").lstat()) != _signature(nested)
    ):
        raise _conflict("Resume bundle changed while hashing")
    # Only the inode: st_dev can change across a remount or reboot. The
    # same-filesystem requirement is checked live when the journal opens.
    return manifest, before.st_ino


def _unique_json_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate receipt field")
        result[key] = value
    return result


@contextmanager
def _replaced_output_is_a_conflict() -> Iterator[None]:
    """Report a replaced or linked output directory as a conflict, other errors as they are."""
    from dead_letter.core.apple_mail import AppleMailMboxError

    try:
        yield
    except (AppleMailMboxError, OSError) as exc:
        if isinstance(exc, OSError) and exc.errno is not None and exc.errno not in _REPLACED_ERRNOS:
            raise
        raise _conflict("The output directory was replaced or leads through a link; nothing was written there") from exc


class ResumeJournal:
    """One record in memory, SQLite receipts on disk, one active writer per root.

    With ``pinned_output``, which pins ``root``, every change below ``root``
    first checks that the path still leads there, and a publication checks again.
    """

    def __init__(
        self, root: Path, contract: dict[str, Any], *, bundles: bool = False,
        pinned_output: StoreOutput | None = None,
    ) -> None:
        self.root = root
        self.pinned = pinned_output
        self.state = root / _STATE_NAME
        self.bundles = bundles
        self.contract = _json({**contract, "bundles": bundles})
        self._stack = ExitStack()
        self._wal_mode = False
        # Default to preserving -wal on close; clear only after an explicit
        # clean-exit checkpoint succeeds so refused opens and abnormal exits
        # never trigger SQLite's implicit close-time checkpoint.
        self._keep_wal = True

    def __enter__(self) -> ResumeJournal:
        try:
            if self.pinned is None:
                self.root.mkdir(parents=True, exist_ok=True)
                _directory(self.root)
                self.state.mkdir(mode=0o700, exist_ok=True)
            else:
                self._pin_state(self.pinned)
            _directory(self.state)
            self._stack.enter_context(_lock(self.state / "lock"))
            if self.bundles:
                # Probe before binding the layout, so a refusal leaves no contract.
                if self.state.stat().st_dev != self.root.stat().st_dev:
                    raise MboxResumeError("mbox_resume_unsupported", "Bundle staging and output must share a filesystem")
                _probe_bundle_publication(self.state)
            database = self.state / "journal.sqlite3"
            # Do not let SQLite follow, replay or remove linked database files.
            # Use lstat directly so symlink targets are never stat'd and
            # dangling Windows junctions are caught before SQLite opens them.
            wal_preexisted = False
            for suffix in ("", "-journal", "-wal", "-shm"):
                path = self.state / f"journal.sqlite3{suffix}"
                try:
                    info = path.lstat()
                except FileNotFoundError:
                    continue
                if not stat.S_ISREG(info.st_mode) or path.is_junction():
                    raise _conflict("Resume database files must be regular files")
                if suffix == "-wal":
                    wal_preexisted = True
            # Preserve any pre-existing -wal across a refused open; if no -wal
            # existed, arm _keep_wal right before mode selection/writes so a
            # read-only mismatch refusal does not leave an empty 0-byte -wal.
            self._keep_wal = wal_preexisted
            self.db = self._stack.enter_context(closing(sqlite3.connect(database, timeout=0)))
            self._stack.callback(self._before_close)
            self.db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, MAX_RECEIPT_BYTES + 65536)
            self.db.execute("PRAGMA trusted_schema=OFF")
            # Set before WAL is first entered, this keeps the WAL index in private
            # memory: no -shm file, and no second connection of any kind. It must
            # precede cache_size, which reads the schema and so opens the WAL.
            self.db.execute("PRAGMA locking_mode=EXCLUSIVE")
            self.db.execute("PRAGMA cache_size=-2048")
            # Selecting WAL rewrites the database header, so a journal that
            # belongs to another import must be refused before that.
            bound = self._check_contract()
            self._keep_wal = True
            self._select_journal_mode()
            with self._transaction():
                self.db.execute("CREATE TABLE IF NOT EXISTS meta (id INTEGER PRIMARY KEY, contract TEXT NOT NULL)")
                self.db.execute("""CREATE TABLE IF NOT EXISTS records (
                    id INTEGER PRIMARY KEY, identity TEXT NOT NULL, phase TEXT NOT NULL,
                    attempt INTEGER NOT NULL, receipt TEXT, size INTEGER, digest TEXT)""")
                if not bound:
                    self.db.execute("INSERT INTO meta VALUES (1, ?)", (self.contract,))
            _sync_directory(self.state)
            _sync_directory(self.root)
            return self
        except sqlite3.Error as exc:
            self._keep_wal = True
            self._stack.close()
            raise _io_error(exc) from exc
        except BaseException:
            self._stack.close()
            raise

    def __exit__(self, exc_type: type[BaseException] | None, *args: object) -> None:
        try:
            self._rollback()
            if exc_type is None:
                if self._wal_mode:
                    self.check_output()
                    self._checkpoint()
                self._keep_wal = False
        finally:
            self._stack.close()

    def _check_contract(self) -> bool:
        """Whether a saved contract matches; raises on any other. Read-only.

        The first read also replays whatever an interrupted run left in -wal
        (or in a hot rollback journal), so this sees every committed receipt.
        """
        tables = {name for (name,) in self.db.execute("SELECT lower(name) FROM sqlite_master WHERE type='table'")}
        saved = None
        if "meta" in tables:
            saved = self.db.execute("SELECT contract FROM meta WHERE id=1").fetchone()
        if saved is None:
            if "records" in tables and self.db.execute("SELECT 1 FROM records LIMIT 1").fetchone():
                raise _conflict("Resume journal has records but no source contract")
            return False
        if saved[0] != self.contract:
            raise MboxResumeError(
                "mbox_resume_mismatch",
                "Source, output, converter or options differ from the resume journal; "
                "use a new output directory",
            )
        return True

    def _select_journal_mode(self) -> None:
        """Use WAL, or the equally durable rollback journal where it is refused.

        SQLite reports a refused mode by returning the old one, not by raising.
        FULL syncs the WAL on every commit. In DELETE mode only EXTRA also syncs
        the directory after a commit, so the two are always chosen together.
        """
        # Set FULL before switching modes so upgrading a DELETE header is synced
        # even on SQLite builds with a lower SQLITE_DEFAULT_SYNCHRONOUS.
        self.db.execute("PRAGMA synchronous=FULL")
        row = self.db.execute("PRAGMA journal_mode=WAL").fetchone()
        mode = str(row[0]).lower() if row and row[0] is not None else ""
        self._wal_mode = mode == "wal"
        if self._wal_mode:
            self.db.execute("PRAGMA wal_autocheckpoint=1000")
        else:
            fallback = self.db.execute("PRAGMA journal_mode=DELETE").fetchone()
            fallback_mode = str(fallback[0]).lower() if fallback and fallback[0] is not None else ""
            if fallback_mode != "delete":
                raise MboxResumeError(
                    "mbox_resume_unsupported",
                    "SQLite journal mode could not be set to WAL or DELETE",
                )
            self.db.execute("PRAGMA synchronous=EXTRA")

    def _rollback(self) -> None:
        if self.db.in_transaction:
            with suppress(sqlite3.Error):
                self.db.rollback()

    @contextmanager
    def _transaction(self) -> Iterator[None]:
        """One durable commit. A failure keeps the earlier ones and the -wal file."""
        try:
            yield
            self.db.commit()
        except BaseException as exc:
            # The first error is the one to report, not a failed rollback.
            self._rollback()
            if isinstance(exc, sqlite3.Error):
                self._keep_wal = True
                raise _io_error(exc) from exc
            raise

    def _checkpoint(self) -> None:
        """Move every commit into the database, so a clean close leaves one file."""
        try:
            row = self.db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        except sqlite3.Error as exc:
            self._keep_wal = True
            raise _io_error(exc) from exc
        if row is None or row[0] != 0 or row[1] != row[2]:
            self._keep_wal = True
            raise MboxResumeError(
                "mbox_resume_io_error", "Resume journal checkpoint did not finish; journal and outputs retained",
            )

    def _before_close(self) -> None:
        """Keep SQLite from implicitly checkpointing or removing -wal on close
        unless a clean exit already completed our explicit checkpoint.
        """
        option = getattr(sqlite3, "SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE", None)
        if self._keep_wal and option is not None:
            with suppress(sqlite3.Error, ValueError):
                self.db.setconfig(option, True)

    def _pin_state(self, pinned: StoreOutput) -> None:
        with _replaced_output_is_a_conflict():
            pinned.pin()
            entered = pinned.open_directory((_STATE_NAME,), create=True, mode=0o700)
            if entered is not None:
                os.close(entered)

    def check_output(self) -> None:
        """Refuse a pinned output or state directory that was replaced meanwhile."""
        if self.pinned is not None:
            with _replaced_output_is_a_conflict():
                self.pinned.check_directory((_STATE_NAME,), None)

    def name(self, identity: dict[str, Any]) -> str:
        index, digest = identity.get("index"), identity.get("sha256")
        if type(index) is not int or not 1 <= index < 2**63 or not isinstance(digest, str) or not _HEX.fullmatch(digest):
            raise _conflict("Invalid resume record identity")
        return f"{index:08d}-{digest[:16]}" + ("" if self.bundles else ".md")

    def stage(self, identity: dict[str, Any]) -> Path:
        # This path is derived from the current scanner, never from saved JSON.
        return self.state / self.name(identity).removesuffix(".md")

    def load(self, identity: dict[str, Any]) -> dict[str, Any] | None:
        self.name(identity)
        row = self.db.execute(
            "SELECT identity, phase, attempt, receipt, size, digest FROM records WHERE id=?", (identity["index"],),
        ).fetchone()
        if row is None:
            return None
        original, phase, attempt, receipt, size, digest = row
        if original != _json(identity) or phase not in {"started", "prepared", "complete", "failed"}:
            raise _conflict("Resume record identity or phase is inconsistent")
        if type(attempt) is not int or attempt < 1:
            raise _conflict("Invalid resume attempt count")
        if phase in {"prepared", "complete"}:
            if type(size) is not int or size < 0 or not isinstance(digest, str) or not _HEX.fullmatch(digest):
                raise _conflict("Invalid resume output fingerprint")
            if not isinstance(receipt, str) or len(receipt) > MAX_RECEIPT_BYTES:
                raise _conflict("Invalid resume receipt")
            try:
                receipt = json.loads(receipt, object_pairs_hook=_unique_json_fields)
            except (ValueError, RecursionError) as exc:
                raise _conflict("Invalid resume receipt") from exc
            fields = {"diagnostics", "manifest", "directory_id"} if self.bundles else {"diagnostics"}
            if not isinstance(receipt, dict) or set(receipt) != fields:
                raise _conflict("Invalid resume receipt fields")
            if receipt["diagnostics"] is not None and not isinstance(receipt["diagnostics"], dict):
                raise _conflict("Invalid resume diagnostics")
            if self.bundles:
                if _manifest_fingerprint(receipt["manifest"]) != (size, digest):
                    raise _conflict("Bundle manifest fingerprint is inconsistent")
                if type(receipt["directory_id"]) is not int or receipt["directory_id"] <= 0:
                    raise _conflict("Invalid bundle directory identity")
        return dict(phase=phase, attempt=attempt, receipt=receipt, size=size, digest=digest)

    def _cleanup(self, identity: dict[str, Any]) -> None:
        self.check_output()
        stage = self.stage(identity)
        if not stage.exists() and not stage.is_symlink():
            return
        _directory(stage)
        # No recursive deletion: only the exact, journal-owned staging file.
        with os.scandir(stage) as entries:
            names = [entry.name for _, entry in zip(range(2), entries)]
        name = self.name(identity)
        if names not in ([], [name]):
            raise _conflict("Unexpected files in resume staging; nothing was removed")
        if names:
            if self.bundles:
                row = self.load(identity)
                if row is None or row["phase"] == "complete":
                    raise _conflict("Unexpected staging beside a completed bundle; nothing was removed")
                _check_bundle_layout(stage / name)
                # The manifest was not committed. Retain partial files privately
                # rather than recursively deleting unknown attachment contents.
                abandoned = self.state / f".abandoned-{name}-{row['attempt']}"
                if self._limit_failure(identity) and not os.path.lexists(self._limit_copy(identity)):
                    # One copy per over-limit record; retained_limit() then
                    # fails reruns without reconverting into another copy.
                    abandoned = self._limit_copy(identity)
                _rename_directory_noreplace(stage, abandoned)
                _sync_directory(self.state)
                return
            (stage / name).unlink()
        stage.rmdir()
        _sync_directory(self.state)

    def _limit_copy(self, identity: dict[str, Any]) -> Path:
        return self.state / f".abandoned-{self.name(identity)}-limit"

    def _limit_failure(self, identity: dict[str, Any]) -> str | None:
        """The fixed message of a recorded receipt-limit failure, if any."""
        row = self.db.execute("SELECT phase, receipt FROM records WHERE id=?", (identity["index"],)).fetchone()
        if row is None or row[0] != "failed" or not isinstance(row[1], str) or len(row[1]) > MAX_RECEIPT_BYTES:
            return None
        try:
            error = json.loads(row[1], object_pairs_hook=_unique_json_fields)
        except (ValueError, RecursionError):
            return None
        if not isinstance(error, dict) or error.get("code") != "mbox_resume_receipt_limit":
            return None
        return error.get("message") if error.get("message") in _LIMIT_MESSAGES else None

    def retained_limit(self, identity: dict[str, Any]) -> dict[str, str] | None:
        """The failure to repeat for a record whose over-limit bundle is retained.

        Under one contract a record converts deterministically, so a rerun
        records a new failed attempt instead of reconverting into a new copy.
        """
        if not self.bundles or not os.path.lexists(self._limit_copy(identity)):
            return None
        row = self.load(identity)
        if row is None or row["phase"] not in {"started", "failed"}:
            return None
        message = self._limit_failure(identity) or "Resume bundle exceeds a receipt limit"
        return {"code": "mbox_resume_receipt_limit", "message": message, "stage": "resume"}

    def start(self, identity: dict[str, Any]) -> int:
        self.check_output()
        previous = self.load(identity)
        target = self.root / self.name(identity)
        if os.path.lexists(target):
            raise _conflict(f"Output for record {identity['index']} already exists without a reusable receipt")
        if previous is not None:
            self._cleanup(identity)
        elif os.path.lexists(self.stage(identity)):
            raise _conflict("Unowned resume staging directory already exists")
        attempt = 1 if previous is None else previous["attempt"] + 1
        # Commit intent BEFORE creating staging; a crash leaves owned partial work.
        with self._transaction():
            self.db.execute(
                "INSERT OR REPLACE INTO records VALUES (?, ?, 'started', ?, NULL, NULL, NULL)",
                (identity["index"], _json(identity), attempt),
            )
        self.check_output()
        self.stage(identity).mkdir(mode=0o700)
        _sync_directory(self.state)
        return attempt

    def failed(self, identity: dict[str, Any], error: dict[str, str] | None) -> None:
        self.check_output()
        with self._transaction():
            self.db.execute(
                "UPDATE records SET phase='failed', receipt=? WHERE id=?", (_json(error), identity["index"]),
            )
        self._cleanup(identity)

    def prepare(self, identity: dict[str, Any], diagnostics: dict[str, Any] | None) -> None:
        self.check_output()
        if self.bundles:
            self._prepare_bundle(identity, diagnostics)
            return
        # Size-check the receipt first; an oversized one leaves the record started.
        receipt = _json({"diagnostics": diagnostics})
        stage = self.stage(identity)
        _directory(stage)
        size, digest = _digest(stage / self.name(identity), sync=True)
        _sync_directory(stage)
        with self._transaction():
            self.db.execute(
                "UPDATE records SET phase='prepared', receipt=?, size=?, digest=? WHERE id=?",
                (receipt, size, digest, identity["index"]),
            )

    def receipt_hint(self, index: int) -> bool:
        """Whether recover() may reuse this index; a framing hint, not a check.

        True only selects hash-only framing for the record. recover() still
        validates the full identity, receipt and output bytes, and a miss
        stages the record from its validated byte range before conversion.
        """
        row = self.db.execute("SELECT phase FROM records WHERE id=?", (index,)).fetchone()
        return row is not None and row[0] in ("prepared", "complete")

    def peek_reusable(self, identity: dict[str, Any]) -> tuple[Path, dict[str, Any], str, int] | None:
        """The verified result of a completed record, without changing anything.

        Accepts and rejects an existing output exactly as recover() does, but
        never publishes, syncs or writes the journal, so a record may be looked
        at while earlier ones are still converting. None means not complete, or
        the output is wholly missing, or needs_recovery().
        """
        self.check_output()
        row = self.load(identity)
        target = self.root / self.name(identity)
        if (
            row is None or row["phase"] != "complete"
            or os.path.lexists(self.stage(identity)) or not os.path.lexists(target)
        ):
            return None
        if self.bundles:
            manifest, directory_id = _bundle_snapshot(target)
            if manifest != row["receipt"]["manifest"] or directory_id != row["receipt"]["directory_id"]:
                raise _conflict(f"Bundle for record {identity['index']} was modified or replaced; nothing was overwritten")
            return target / "message.md", row["receipt"], "reused", row["attempt"]
        if _digest(target) != (row["size"], row["digest"]):
            raise _conflict(f"Output for record {identity['index']} was modified; nothing was overwritten")
        return target, row["receipt"], "reused", row["attempt"]

    def needs_recovery(self, identity: dict[str, Any]) -> bool:
        """Whether recover() may publish or write for this record. Read-only."""
        row = self.load(identity)
        return row is not None and (
            row["phase"] == "prepared"
            or (row["phase"] == "complete" and os.path.lexists(self.root / self.name(identity)))
        )

    def recover(self, identity: dict[str, Any]) -> tuple[Path, dict[str, Any], str, int] | None:
        self.check_output()
        row = self.load(identity)
        if row is None or row["phase"] not in {"prepared", "complete"}:
            return None
        if self.bundles:
            return self._recover_bundle(identity, row)
        target = self.root / self.name(identity)
        expected = (row["size"], row["digest"])
        if os.path.lexists(target):
            if _digest(target) != expected:
                raise _conflict(f"Output for record {identity['index']} was modified; nothing was overwritten")
            if row["phase"] == "complete" and not os.path.lexists(self.stage(identity)):
                # Verified and already durable: no directory sync or journal write.
                return target, row["receipt"], "reused", row["attempt"]
        else:
            if row["phase"] == "complete":
                return None  # A removed output must be retried, not called complete.
            stage = self.stage(identity)
            if not os.path.lexists(stage):
                return None
            _directory(stage)
            pending = stage / self.name(identity)
            if not os.path.lexists(pending):
                return None
            if _digest(pending) != expected:
                raise _conflict("Prepared resume artifact was modified")
            self.check_output()
            try:
                # Atomic no-replace publication on the same filesystem. Never
                # fall back to rename/replace or a partially visible copy.
                os.link(pending, target)
            except FileExistsError:
                if _digest(target) != expected:
                    raise _conflict(f"Output for record {identity['index']} changed during publication") from None
            except OSError as exc:
                if exc.errno in _NO_LINK_ERRNOS:
                    raise MboxResumeError(
                        "mbox_resume_io_error", "Output filesystem does not support hard links required for resume",
                    ) from exc
                raise
        self.check_output()
        _sync_directory(self.root)
        with self._transaction():
            self.db.execute("UPDATE records SET phase='complete' WHERE id=?", (identity["index"],))
        self._cleanup(identity)
        outcome = "reused" if row["phase"] == "complete" else "recovered"
        return target, row["receipt"], outcome, row["attempt"]


    def _prepare_bundle(self, identity: dict[str, Any], diagnostics: dict[str, Any] | None) -> None:
        stage = self.stage(identity)
        _directory(stage)
        bundle = stage / self.name(identity)
        # Check both limits before hashing: an equal-length placeholder digest
        # gives the final receipt size, so an over-limit record costs no hashing.
        attachments, paths = _bundle_files(bundle)
        directory_id = bundle.lstat().st_ino
        if directory_id <= 0:
            raise MboxResumeError("mbox_resume_unsupported", "Resume bundle directory has no usable inode identity")
        _json({"diagnostics": diagnostics, "directory_id": directory_id, "manifest": {
            "attachments": attachments,
            "files": {path.relative_to(bundle).as_posix(): [path.lstat().st_size, "0" * 64] for path in paths},
        }})
        manifest, directory_id = _bundle_snapshot(bundle, sync=True)
        size, digest = _manifest_fingerprint(manifest)
        _sync_directory(stage)
        receipt = _json({"diagnostics": diagnostics, "manifest": manifest, "directory_id": directory_id})
        with self._transaction():
            self.db.execute(
                "UPDATE records SET phase='prepared', receipt=?, size=?, digest=? WHERE id=?",
                (receipt, size, digest, identity["index"]),
            )

    def _publish_bundle(self, pending: Path, target: Path) -> None:
        _rename_directory_noreplace(pending, target)

    def _recover_bundle(self, identity: dict[str, Any], row: dict[str, Any]) -> tuple[Path, dict[str, Any], str, int] | None:
        target = self.root / self.name(identity)
        stage = self.stage(identity)
        present = os.path.lexists(target)
        if present:
            candidate = target
        else:
            if row["phase"] == "complete" or not os.path.lexists(stage):
                return None  # Retry a wholly missing bundle, never patch an edited one.
            _directory(stage)
            candidate = stage / self.name(identity)
            if not os.path.lexists(candidate):
                return None
        manifest, directory_id = _bundle_snapshot(candidate)
        if manifest != row["receipt"]["manifest"] or directory_id != row["receipt"]["directory_id"]:
            raise _conflict(f"Bundle for record {identity['index']} was modified or replaced; nothing was overwritten")
        if present and row["phase"] == "complete" and not os.path.lexists(stage):
            # Verified and already durable: no directory sync or journal write.
            return target / "message.md", row["receipt"], "reused", row["attempt"]
        if not present:
            self.check_output()
            try:
                self._publish_bundle(candidate, target)
            except FileExistsError as exc:
                # Even an identical foreign bundle is not the staged directory.
                raise _conflict(f"Output for record {identity['index']} appeared during bundle publication") from exc
        self.check_output()
        _sync_directory(self.root)
        if os.path.lexists(stage):
            _directory(stage)
            _sync_directory(stage)
        with self._transaction():
            self.db.execute("UPDATE records SET phase='complete' WHERE id=?", (identity["index"],))
        self._cleanup(identity)
        outcome = "reused" if row["phase"] == "complete" else "recovered"
        return target / "message.md", row["receipt"], outcome, row["attempt"]


def _engine_fingerprint() -> dict[str, Any]:
    """Invalidate editable-checkout changes as well as published versions."""
    root = Path(__file__).parent
    digest = hashlib.sha256()
    for path in sorted(root.glob("*.py")) + [root.parent / "_mbox_worker.py", root.parent / "__init__.py"]:
        digest.update(path.name.encode())
        # Package sources, not resume artifacts: symlinked installs are fine.
        with path.open("rb") as stream:
            digest.update(hashlib.file_digest(stream, "sha256").digest())
    dependencies = ("mail-parser", "nh3", "html-to-markdown", "selectolax", "idna")
    return {"source_sha256": digest.hexdigest(), "python": list(sys.version_info[:3]),
            "dependencies": {name: version(name) for name in dependencies}}


def _convert_parallel(
    journal: ResumeJournal, source: Path, label: Path, options: Any, limits: Any, *,
    unescape: UnescapeMode, timeout: float, budgets: Any, workers: int,
    archive: dict[str, Any] | None, provenance: Callable[[Any], dict[str, Any]],
    cancel_requested: Callable[[], bool] | None,
    expected_signature: tuple[int, int, int, int] | None,
    package: str | None = None,
) -> Iterator[Any]:
    """The resumable import loop for more than one worker.

    Every journal write and publication happens on the consuming thread, in
    archive order: start() for a whole batch before its workers launch, the rest
    for one record immediately before its result is yielded. A record whose
    recovery could write anything waits until no earlier record is pending.
    """
    from dead_letter.core.mbox import _frame_mbox
    from dead_letter.core.mbox_import import MboxConversion, _convert_record
    from dead_letter.core.mbox_isolation import (
        _BatchItem, _WorkerJob, _convert_in_batches, _private_workspace, _publish_worker_result, _unlink_staged,
    )

    bundles = journal.bundles
    pinned_options: dict[str, Any] = {} if journal.pinned is None else {"pinned_output": journal.pinned}

    def plan(record: Any, materialize: Callable[[], Path] | None, first: bool, fits: bool) -> _BatchItem | None:
        identity = record.provenance(source)
        locator = f"{label.name}#message-{record.index:08d}"
        if first:
            cached = journal.recover(identity)
        else:
            try:
                cached = journal.peek_reusable(identity)
                if cached is None and journal.needs_recovery(identity):
                    return None
            except (MboxResumeError, OSError, sqlite3.Error):
                return None  # recover() reports it once the earlier records are settled.
        if cached is not None:
            output, receipt, outcome, attempt = cached
            reused = MboxConversion(locator, output, True, provenance(record), receipt["diagnostics"])
            reused.recovery = {"status": outcome, "attempt": attempt}
            return _BatchItem(lambda _run: reused, already_published=first)
        if not fits and (materialize is not None or record.path is not None):
            return None
        if materialize is not None:
            # A likely hit missed: stage the EML only now.
            record = replace(record, path=materialize())
        retained = journal.retained_limit(identity)
        job = None
        if retained is not None:
            _unlink_staged(record.path)
        elif record.path is not None:
            job = _WorkerJob(record, label, options, bundles, unescape, timeout, budgets, archive, package)
        attempts: list[int] = []

        def finish(run: _WorkerRunResult | None) -> Any:
            if run is not None:
                result = _publish_worker_result(
                    run, journal.stage(identity), cancel_requested=cancel_requested, **pinned_options,
                )
            elif retained is not None:
                result = MboxConversion(locator, None, False, provenance(record), error=retained)
            else:  # Rejected while framing; nothing is converted.
                result = _convert_record(
                    record, label, journal.stage(identity), options, bundles=bundles, unescape=unescape, archive=archive,
                    package=package, **pinned_options,
                )
            if result.success:
                expected = journal.stage(identity) / journal.name(identity)
                if bundles:
                    expected /= "message.md"
                if result.output != expected:
                    raise _conflict("Converter returned an unexpected resume artifact")
                try:
                    journal.prepare(identity, result.diagnostics)
                except MboxResumeError as exc:
                    if exc.code != "mbox_resume_receipt_limit":
                        raise
                    # As in a serial run: withhold and fail only this record.
                    error = {"code": exc.code, "message": exc.message, "stage": "resume"}
                    journal.failed(identity, error)
                    result = MboxConversion(result.source, None, False, result.mbox, error=error)
                else:
                    published = journal.recover(identity)
                    assert published is not None
                    result.output = published[0]
            else:
                journal.failed(identity, result.error)
            [attempt] = attempts
            result.recovery = {"status": "new" if attempt == 1 else "retried", "attempt": attempt}
            return result

        return _BatchItem(finish, job, begin=lambda: attempts.append(journal.start(identity)))

    # Outlives the framer, as in a non-resumed parallel import.
    with _private_workspace("dead-letter-mbox-") as staging, closing(_frame_mbox(
        source, limits=limits, unescape=unescape, defer=journal.receipt_hint,
        expected_signature=expected_signature, cancel_requested=cancel_requested,
        unique_staging=True, staging_dir=Path(staging),
    )) as frames, closing(_convert_in_batches(
        frames, plan, workers=workers, cancel_requested=cancel_requested,
    )) as results:
        yield from results


def convert_mbox_resumable(
    source: Path, root: Path, options: Any, limits: Any, *, unescape: str,
    timeout_seconds: float | None, budgets: Any, bundles: bool = False,
    archive: dict[str, Any] | None = None, container: Path | None = None,
    cancel_requested: Callable[[], bool] | None = None, staged: StagedDigest | None = None,
    workers: int = 1, label: Path | None = None, package: str | None = None,
    expected_signature: tuple[int, int, int, int] | None = None, pinned_output: StoreOutput | None = None,
) -> Iterator[Any]:
    """Implementation behind convert_mbox(resume=True); immutable MBOX only.

    For a compressed import ``source`` is the privately staged member, which a
    rerun stages again at a new path. The contract then binds the resolved
    ``container`` path and the member metadata instead of the staging path; the
    member's SHA-256 still binds its bytes. ``cancel_requested`` raises
    ``MboxCancelled`` between bounded reads or while a worker runs; the record
    in progress stays unprepared and is retried by the next run.

    ``staged`` is the digest archive staging computed while writing ``source``.
    It replaces the full rehash only while the opened file still has the exact
    post-write identity; framing then requires that identity on its own
    descriptor. Anything else hashes every byte, as for a plain MBOX.

    ``workers`` changes only how many messages convert at once, never an output,
    so it is not part of the contract and may differ between runs.

    For an Apple Mail package ``source`` is the inner ``mbox``, whose path and
    bytes the contract binds. ``label`` is the package that names the records,
    ``package`` marks their provenance, and both are bound too, so a package
    never shares a journal with a flat import of the same file.
    ``expected_signature`` is the file identity admitted at classification, and
    ``pinned_output`` pins ``root``: once it is replaced, the import ends with
    ``mbox_resume_conflict``.
    """
    from dead_letter.core.mbox import (
        MboxFormatError, _BoundSourceChangedError, _frame_mbox, _raise_if_cancelled,
    )
    from dead_letter.core.mbox_import import MboxConversion, _convert_record
    from dead_letter.core.mbox_isolation import MboxBudgetError, convert_record_isolated

    if (archive is None) != (container is None):
        raise ValueError("MBOX resume archive metadata and container must be given together")
    mode = cast("UnescapeMode", unescape)
    label_path = label or (Path(archive["member_name"]) if archive is not None else source)
    provenance_options: dict[str, Any] = {"archive": archive} if archive is not None else {}
    if package is not None:
        provenance_options["package"] = package
    cancel_options: dict[str, Any] = {"cancel_requested": cancel_requested} if cancel_requested is not None else {}
    pinned_options: dict[str, Any] = {} if pinned_output is None else {"pinned_output": pinned_output}

    def provenance(record: Any) -> dict[str, Any]:
        # Same provenance as a non-resumed import of this source or member.
        value = {**record.provenance(label_path), "unescape": unescape}
        if archive is not None:
            value["archive"] = archive["container_basename"]
            value["container"] = dict(archive)
        if package is not None:
            value["package"] = package
        return value

    admitted = expected_signature is not None

    def source_signature() -> tuple[int, ...]:
        if not admitted:
            return _signature(source.stat())
        try:
            info = source.lstat()
        except OSError as exc:
            if exc.errno in _REPLACED_ERRNOS:
                raise _conflict("MBOX was removed or replaced since it was admitted") from exc
            raise
        if not stat.S_ISREG(info.st_mode) or source.is_junction():
            raise _conflict("MBOX was replaced by a link or special file")
        return _signature(info)

    try:
        _raise_if_cancelled(cancel_requested)
        before = source_signature()
        if expected_signature is not None and before != expected_signature:
            raise _conflict("MBOX changed before fingerprinting")
        reused = None
        if staged is not None and archive is not None and staged.signature == before:
            reused = _staged_digest(source, staged)
        if reused is None:
            try:
                size, digest = _digest(
                    source, check=lambda: _raise_if_cancelled(cancel_requested), expected_signature=expected_signature,
                )
            except OSError as exc:
                if admitted and exc.errno in _REPLACED_ERRNOS:
                    raise _conflict("MBOX changed while fingerprinting") from exc
                raise
        else:
            size, digest = reused
            expected_signature = cast(StagedDigest, staged).signature
        if source_signature() != before:
            raise _conflict("MBOX changed while fingerprinting")
        conversion = asdict(options)
        conversion.pop("report", None)  # A report can be added/rebuilt without reconversion.
        contract = dict(schema=1, source=str(container or source), bytes=size, sha256=digest, output=str(root),
                        options=conversion, limits=asdict(limits), unescape=unescape,
                        timeout_seconds=timeout_seconds, budgets=asdict(budgets) if budgets else None,
                        engine=_engine_fingerprint())
        if archive is not None:
            contract["archive"] = dict(archive)
        if package is not None:
            contract["package"] = package
            contract["package_label"] = label_path.name
        with ResumeJournal(root, contract, bundles=bundles, pinned_output=pinned_output) as journal:
            if source_signature() != before:
                raise _conflict("MBOX changed before framing")
            if timeout_seconds is not None and workers > 1:
                yield from _convert_parallel(
                    journal, source, label_path, options, limits, unescape=mode, timeout=timeout_seconds,
                    budgets=budgets, workers=workers, archive=archive, provenance=provenance,
                    cancel_requested=cancel_requested, expected_signature=expected_signature, package=package,
                )
            else:
                with closing(_frame_mbox(
                    source, limits=limits, unescape=mode, defer=journal.receipt_hint,
                    expected_signature=expected_signature, **cancel_options,
                )) as records:
                    for record, materialize in records:
                        _raise_if_cancelled(cancel_requested)
                        # The staged member name is fixed, so the journal identity
                        # is stable across reruns that stage it again.
                        identity = record.provenance(source)
                        locator = f"{label_path.name}#message-{record.index:08d}"
                        cached = journal.recover(identity)
                        if cached is not None:
                            output, receipt, outcome, attempt = cached
                            result = MboxConversion(
                                locator, output, True, provenance(record), receipt["diagnostics"],
                            )
                        else:
                            if materialize is not None:
                                # A likely hit missed: stage the EML only now.
                                record = replace(record, path=materialize())
                            retained = journal.retained_limit(identity)
                            attempt = journal.start(identity)
                            outcome = "new" if attempt == 1 else "retried"
                            if retained is not None:
                                journal.failed(identity, retained)
                                result = MboxConversion(
                                    locator, None, False, provenance(record), error=retained,
                                )
                            elif timeout_seconds is not None and record.path is not None:
                                result = convert_record_isolated(
                                    record, label_path, journal.stage(identity), options, bundles=bundles,
                                    unescape=mode, timeout=timeout_seconds, budgets=budgets,
                                    **provenance_options, **cancel_options, **pinned_options,
                                )
                            else:
                                result = _convert_record(
                                    record, label_path, journal.stage(identity), options,
                                    bundles=bundles, unescape=mode, **provenance_options, **pinned_options,
                                )
                            if result.success:
                                expected = journal.stage(identity) / journal.name(identity)
                                if bundles:
                                    expected /= "message.md"
                                if result.output != expected:
                                    raise _conflict("Converter returned an unexpected resume artifact")
                                try:
                                    journal.prepare(identity, result.diagnostics)
                                except MboxResumeError as exc:
                                    if exc.code != "mbox_resume_receipt_limit":
                                        raise
                                    # One untrusted message must not stop the import:
                                    # withhold its output and fail only this record.
                                    error = {"code": exc.code, "message": exc.message, "stage": "resume"}
                                    journal.failed(identity, error)
                                    result = MboxConversion(result.source, None, False, result.mbox, error=error)
                                else:
                                    published = journal.recover(identity)
                                    assert published is not None
                                    result.output = published[0]
                            else:
                                journal.failed(identity, result.error)
                        result.recovery = {"status": outcome, "attempt": attempt}
                        yield result
            if source_signature() != before:
                raise _conflict("MBOX changed during resumed import")
    except (MboxResumeError, MboxBudgetError) as exc:
        yield MboxConversion(label_path.name, None, False, error={
            "code": exc.code, "message": exc.message, "stage": "resume",
        })
    except MboxFormatError as exc:
        if admitted and isinstance(exc, _BoundSourceChangedError):
            yield MboxConversion(label_path.name, None, False, error={
                "code": "mbox_resume_conflict", "message": str(exc), "stage": "resume",
            })
            return
        # Fixed framing text, reported as the non-resume path does.
        message = str(exc).replace(str(source), label_path.name)
        if archive is not None:
            message = json.dumps(message[:512], ensure_ascii=True)
        yield MboxConversion(label_path.name, None, False, error={
            "code": "mbox_archive_error", "message": message, "stage": "mbox",
        })
    except (OSError, sqlite3.Error) as exc:
        error = _io_error(exc)
        yield MboxConversion(label_path.name, None, False, error={
            "code": error.code, "message": error.message, "stage": "resume",
        })

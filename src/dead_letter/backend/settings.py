"""Persistent workflow settings for the local UI/backend app."""

from __future__ import annotations

import errno
import json
import logging
import os
import stat
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from dead_letter.backend.filesystem import check_directory_destination, expand_user_path, resolve_path


@dataclass(frozen=True, slots=True)
class WorkflowSettings:
    inbox_path: Path
    cabinet_path: Path


SettingsLoadErrorCode = Literal[
    "settings_unreadable",
    "settings_malformed",
    "settings_rejected",
    "settings_folder_missing",
]

_LOAD_ERROR_MESSAGES: dict[SettingsLoadErrorCode, str] = {
    "settings_unreadable": "Saved workflow settings could not be read. Choose Inbox and Cabinet folders again.",
    "settings_malformed": "Saved workflow settings are malformed. Choose Inbox and Cabinet folders again.",
    "settings_rejected": (
        "Saved workflow settings nest Inbox and Cabinet inside each other. Choose separate folders again."
    ),
    "settings_folder_missing": (
        "A saved Inbox or Cabinet folder is not a usable folder. Choose Inbox and Cabinet folders again."
    ),
}


@dataclass(frozen=True, slots=True)
class SettingsLoadError:
    code: SettingsLoadErrorCode
    message: str


@dataclass(frozen=True, slots=True)
class SettingsLoadResult:
    settings: WorkflowSettings | None
    error: SettingsLoadError | None


def _load_error(code: SettingsLoadErrorCode) -> SettingsLoadError:
    return SettingsLoadError(code=code, message=_LOAD_ERROR_MESSAGES[code])


def default_settings_path() -> Path:
    home = Path.home()
    if sys.platform == "darwin":
        return home / "Library" / "Application Support" / "dead-letter" / "settings.json"
    if sys.platform.startswith("win"):
        return home / "AppData" / "Roaming" / "dead-letter" / "settings.json"
    return home / ".config" / "dead-letter" / "settings.json"


def path_is_within(path: Path, root: Path) -> bool:
    """Compare resolved paths, including filesystem aliases of existing ancestors.

    If the root cannot be inspected, match its nearest accessible ancestor
    by identity and the remaining components exactly. Volumes without inode
    information still get the resolved lexical check.
    """
    if path.is_relative_to(root):
        return True
    anchor = root
    while True:
        try:
            root_stat = anchor.stat()
            break
        except OSError:
            if anchor == anchor.parent:
                return False
            anchor = anchor.parent
    if not root_stat.st_ino:
        return False
    tail = root.relative_to(anchor).parts
    for ancestor in (path, *path.parents):
        try:
            if os.path.samestat(ancestor.stat(), root_stat):
                return path.relative_to(ancestor).parts[:len(tail)] == tail
        except OSError:
            continue
    return False


def _absolute_folder(value: str | Path, label: str) -> Path:
    path = expand_user_path(value, label=f"{label} path")
    if not path.is_absolute():
        raise ValueError(f"{label} path must be absolute.")
    return resolve_path(path)


# The OS refuses the folder path itself; a save reports these as invalid input.
_REFUSED_FOLDER_ERRNOS = frozenset({errno.ELOOP, errno.ENAMETOOLONG, errno.ENOTDIR, errno.EEXIST})


def _prepare_folder(path: Path, label: str, *, create: bool) -> None:
    """Check (or create) a workflow folder; a path the OS refuses is a ValueError."""
    try:
        if create:
            path.mkdir(parents=True, exist_ok=True)
        else:
            check_directory_destination(path)
    except OSError as exc:
        if exc.errno in _REFUSED_FOLDER_ERRNOS:
            raise ValueError(f"{label} path cannot be used as a folder: {exc.strerror}") from exc
        raise


def validate_workflow_paths(*, inbox_path: str | Path, cabinet_path: str | Path) -> WorkflowSettings:
    inbox = _absolute_folder(inbox_path, "Inbox")
    cabinet = _absolute_folder(cabinet_path, "Cabinet")

    if path_is_within(cabinet, inbox):
        raise ValueError("Cabinet must be separate from Inbox and cannot be nested inside it.")
    if path_is_within(inbox, cabinet):
        raise ValueError("Inbox cannot be nested inside Cabinet.")

    return WorkflowSettings(inbox_path=inbox, cabinet_path=cabinet)


def _refuse_non_utf8(path: Path, label: str) -> None:
    """Refuse a resolved path that a client could not send back.

    save() reports the message; load_result() reports only its fixed code.
    """
    try:
        str(path).encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValueError(
            f"{label} path resolves to a name that is not valid UTF-8 and cannot be saved."
        ) from exc


class SettingsStore:
    def __init__(self, path: str | Path | None = None) -> None:
        self._path = Path(path or default_settings_path()).expanduser().resolve()

    @property
    def path(self) -> Path:
        return self._path

    def load(self) -> WorkflowSettings | None:
        return self.load_result().settings

    def load_result(self) -> SettingsLoadResult:
        """Read the saved settings once and classify why they cannot be used.

        Warnings for rejected files name only the settings file and a fixed
        code, never its content, the saved folders, or exception text.
        """
        logger = logging.getLogger(__name__)
        try:
            text = self._path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return SettingsLoadResult(settings=None, error=None)
        except UnicodeDecodeError:
            return self._failed("settings_malformed")
        except OSError as exc:
            logger.warning("Cannot read workflow settings at %s: %s", self._path, exc)
            return SettingsLoadResult(settings=None, error=_load_error("settings_unreadable"))

        try:
            payload = json.loads(text)
        except (json.JSONDecodeError, ValueError):
            return self._failed("settings_malformed")
        if not isinstance(payload, dict):
            return self._failed("settings_malformed")
        raw_inbox = payload.get("inbox_path")
        raw_cabinet = payload.get("cabinet_path")
        if not isinstance(raw_inbox, str) or not isinstance(raw_cabinet, str):
            return self._failed("settings_malformed")
        try:
            raw_inbox.encode("utf-8")
            raw_cabinet.encode("utf-8")
        except UnicodeEncodeError:
            return self._failed("settings_malformed")

        try:
            if "\x00" in raw_inbox or "\x00" in raw_cabinet:
                raise ValueError("embedded null character")
            inbox = _absolute_folder(raw_inbox, "Inbox")
            cabinet = _absolute_folder(raw_cabinet, "Cabinet")
            # A saved folder may since have been replaced by a symlink.
            _refuse_non_utf8(inbox, "Inbox")
            _refuse_non_utf8(cabinet, "Cabinet")
        except (OSError, RuntimeError, ValueError):
            return self._failed("settings_folder_missing")

        try:
            nested = path_is_within(cabinet, inbox) or path_is_within(inbox, cabinet)
        except (OSError, ValueError):
            return self._failed("settings_folder_missing")
        if nested:
            return self._failed("settings_rejected")

        for folder in (inbox, cabinet):
            try:
                if not stat.S_ISDIR(folder.stat().st_mode):
                    return self._failed("settings_folder_missing")
            except (FileNotFoundError, PermissionError):
                # A deleted folder is recreated on use; an unsearchable
                # ancestor does not make the saved settings unusable.
                continue
            except (OSError, ValueError):
                return self._failed("settings_folder_missing")
        return SettingsLoadResult(settings=WorkflowSettings(inbox_path=inbox, cabinet_path=cabinet), error=None)

    def _failed(self, code: SettingsLoadErrorCode) -> SettingsLoadResult:
        logging.getLogger(__name__).warning("Ignoring workflow settings at %s (%s)", self._path, code)
        return SettingsLoadResult(settings=None, error=_load_error(code))

    def save(self, *, inbox_path: str | Path, cabinet_path: str | Path) -> WorkflowSettings:
        settings = validate_workflow_paths(inbox_path=inbox_path, cabinet_path=cabinet_path)
        _refuse_non_utf8(settings.inbox_path, "Inbox")
        _refuse_non_utf8(settings.cabinet_path, "Cabinet")
        # Refuse an unusable Cabinet before the Inbox is created.
        _prepare_folder(settings.inbox_path, "Inbox", create=False)
        _prepare_folder(settings.cabinet_path, "Cabinet", create=False)
        _prepare_folder(settings.inbox_path, "Inbox", create=True)
        # The Inbox now has a physical identity even if both names were new.
        validate_workflow_paths(inbox_path=settings.inbox_path, cabinet_path=settings.cabinet_path)
        _prepare_folder(settings.cabinet_path, "Cabinet", create=True)
        self._path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        encoded = (
            json.dumps(
                {
                    "inbox_path": str(settings.inbox_path),
                    "cabinet_path": str(settings.cabinet_path),
                },
                indent=2,
                sort_keys=True,
            )
            + "\n"
        ).encode("utf-8")
        fd, tmp_name = tempfile.mkstemp(
            prefix=".settings-", suffix=".tmp", dir=self._path.parent,
        )
        handle = None
        try:
            handle = os.fdopen(fd, "wb")
            with handle:
                handle.write(encoded)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, self._path)
        except BaseException:
            if handle is None:
                try:
                    os.close(fd)
                except OSError:
                    pass
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise
        return settings

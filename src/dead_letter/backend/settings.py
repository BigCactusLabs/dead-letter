"""Persistent workflow settings for the local UI/backend app."""

from __future__ import annotations

import json
import logging
import os
import stat
import sys
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True, slots=True)
class WorkflowSettings:
    inbox_path: Path
    cabinet_path: Path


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
    path = Path(value).expanduser()
    if not path.is_absolute():
        raise ValueError(f"{label} path must be absolute.")
    return path.resolve()


def validate_workflow_paths(*, inbox_path: str | Path, cabinet_path: str | Path) -> WorkflowSettings:
    inbox = _absolute_folder(inbox_path, "Inbox")
    cabinet = _absolute_folder(cabinet_path, "Cabinet")

    if path_is_within(cabinet, inbox):
        raise ValueError("Cabinet must be separate from Inbox and cannot be nested inside it.")
    if path_is_within(inbox, cabinet):
        raise ValueError("Inbox cannot be nested inside Cabinet.")

    return WorkflowSettings(inbox_path=inbox, cabinet_path=cabinet)


class SettingsStore:
    def __init__(self, path: str | Path | None = None) -> None:
        self._path = Path(path or default_settings_path()).expanduser().resolve()

    @property
    def path(self) -> Path:
        return self._path

    def load(self) -> WorkflowSettings | None:
        try:
            if not self._path.exists():
                return None
            payload = json.loads(self._path.read_text(encoding="utf-8"))
        except OSError as exc:
            logging.getLogger(__name__).warning("Cannot read workflow settings at %s: %s", self._path, exc)
            return None
        except (json.JSONDecodeError, UnicodeDecodeError):
            return None

        if not isinstance(payload, dict):
            return None

        try:
            settings = validate_workflow_paths(
                inbox_path=payload["inbox_path"],
                cabinet_path=payload["cabinet_path"],
            )
        except (KeyError, TypeError, ValueError):
            return None
        for folder in (settings.inbox_path, settings.cabinet_path):
            try:
                if not stat.S_ISDIR(folder.stat().st_mode):
                    return None
            except OSError:
                continue
        return settings

    def save(self, *, inbox_path: str | Path, cabinet_path: str | Path) -> WorkflowSettings:
        settings = validate_workflow_paths(inbox_path=inbox_path, cabinet_path=cabinet_path)
        settings.inbox_path.mkdir(parents=True, exist_ok=True)
        # The Inbox now has a physical identity even if both names were new.
        validate_workflow_paths(inbox_path=settings.inbox_path, cabinet_path=settings.cabinet_path)
        settings.cabinet_path.mkdir(parents=True, exist_ok=True)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._path.write_text(
            json.dumps(
                {
                    "inbox_path": str(settings.inbox_path),
                    "cabinet_path": str(settings.cabinet_path),
                },
                indent=2,
                sort_keys=True,
            )
            + "\n",
            encoding="utf-8",
        )
        return settings

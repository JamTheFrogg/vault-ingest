"""Recordings from a folder or from picked files, read through the same four methods as the USB phone
(`usb_present`, `storage_readable`, `list_recordings`, `copy_recording`), so one list and one ledger serve all three.

A folder can be anything the system shows as files: a phone the desktop mounted, an SD card, a synced folder.
Nothing in it is ever written, renamed or deleted.
"""
from __future__ import annotations

import logging
import os
import shutil
import sys
from pathlib import Path

from .parsers import AUDIO_EXTENSIONS, SUPPORTED_EXTENSIONS
from .phone import PhoneRecording
from .sessions import from_timestamp

log = logging.getLogger("vault_ingest")

FOLDER_EXTENSIONS = AUDIO_EXTENSIONS        # a folder is listed for recordings only
FILE_EXTENSIONS = SUPPORTED_EXTENSIONS      # picked files may also be transcripts
GVFS_PREFIX = "mtp:host="
# Where voice recorders keep their files, below a storage ("Internal storage", "Internal shared storage", an SD
# card). Tried in this order when the Import screen suggests a recordings folder.
RECORDER_FOLDERS = ("Recordings/Voice Recorder", "Voice Recorder", "Recordings", "Music/Recordings",
                    "MIUI/sound_recorder", "Sounds", "Recorder", "EasyVoiceRecorder")


def _recording(path: Path) -> PhoneRecording | None:
    try:
        stat = path.stat()
    except OSError:
        return None
    if not path.is_file() or stat.st_size <= 0 or path.name.startswith((".", "~$")):
        return None
    return PhoneRecording(path.name, str(path), stat.st_size, from_timestamp(stat.st_mtime))


def _copy(rec: PhoneRecording, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(rec.phone_path, dest)
    if dest.stat().st_size != rec.size:
        raise RuntimeError(f"Copied {rec.name} is {dest.stat().st_size} bytes, expected {rec.size}")


class FolderSource:
    """The files directly in one folder. Subfolders are not searched."""

    def __init__(self, folder: str | Path):
        self.folder = Path(folder)
        self.last_access = "none"

    def usb_present(self) -> bool:
        """The folder is there (a mounted phone or a card that was taken out is not)."""
        try:
            return self.folder.is_dir()
        except OSError:
            return False

    def storage_readable(self) -> bool:
        try:
            with os.scandir(self.folder) as entries:
                next(iter(entries), None)
        except OSError:
            self.last_access = "none"
            return False
        self.last_access = "ready"
        return True

    def list_recordings(self) -> list[PhoneRecording]:
        with os.scandir(self.folder) as entries:
            paths = [Path(entry.path) for entry in entries]
        return [rec for rec in map(_recording, paths) if rec is not None]

    def local_path(self, rec: PhoneRecording) -> Path:
        """Where the file can be read in place (to hash it without a copy)."""
        return Path(rec.phone_path)

    def copy_recording(self, rec: PhoneRecording, dest: Path) -> None:
        _copy(rec, dest)


class FilesSource:
    """Files the user picked or dropped into the window. Paths that are gone are left out of the list."""

    def __init__(self, paths=()):
        self.paths: list[Path] = []
        self.last_access = "ready"
        self.add(paths)

    def add(self, paths) -> list[str]:
        """Add files to the set. Returns the names that were not taken (not a file, or not a supported type)."""
        refused = []
        for raw in paths:
            path = Path(raw)
            if path.suffix.lower() not in FILE_EXTENSIONS or _recording(path) is None:
                refused.append(path.name or str(raw))
            elif path not in self.paths:
                self.paths.append(path)
        return refused

    def remove(self, keys) -> None:
        gone = {str(key) for key in keys}
        self.paths = [path for path in self.paths if str(path) not in gone]

    def usb_present(self) -> bool:
        return True

    def storage_readable(self) -> bool:
        return True

    def list_recordings(self) -> list[PhoneRecording]:
        return [rec for rec in map(_recording, self.paths) if rec is not None]

    def local_path(self, rec: PhoneRecording) -> Path:
        return Path(rec.phone_path)

    def copy_recording(self, rec: PhoneRecording, dest: Path) -> None:
        _copy(rec, dest)


# ------------------------------------------------------------------ where the recordings are
def suggest_folders(list_children, limit: int = 6) -> list[str]:
    """Recorder folders that exist, as `Storage/Recordings/Voice Recorder` in the spelling the device uses.
    `list_children(parts)` gives the folder names below a path, or None when it is not there (the phone and a
    mounted folder both answer it); each path is asked for once."""
    asked: dict[tuple, list[str] | None] = {}

    def children(parts: list[str]) -> list[str]:
        key = tuple(parts)
        if key not in asked:
            asked[key] = list_children(list(parts))
        return asked[key] or []

    found: list[str] = []
    for storage in children([]):
        for folder in RECORDER_FOLDERS:
            walked: list[str] | None = [storage]
            for part in folder.split("/"):
                match = next((name for name in children(walked) if name.casefold() == part.casefold()), None)
                if match is None:
                    walked = None
                    break
                walked.append(match)
            if walked is not None and "/".join(walked) not in found:
                found.append("/".join(walked))
                if len(found) >= limit:
                    return found
    return found


# ------------------------------------------------------------------ a phone the Linux desktop mounted
def child_folders(path: Path) -> list[str] | None:
    """Names of the folders in `path`, or None when it cannot be listed."""
    try:
        with os.scandir(path) as entries:
            return sorted((entry.name for entry in entries if entry.is_dir() and not entry.name.startswith(".")),
                          key=str.casefold)
    except OSError:
        return None


def gvfs_root(uid: int | None = None) -> Path:
    return Path(f"/run/user/{os.getuid() if uid is None else uid}/gvfs")


def mounted_phones(root: Path | None = None) -> list[dict]:
    """Phones a GNOME-family desktop mounted over MTP: `{"name", "path", "folders"}`, where `folders` are the
    recorder folders found on it (full paths, likeliest first). Empty on Windows, macOS and desktops that do not
    mount there (KDE)."""
    if root is None:
        if not sys.platform.startswith("linux"):
            return []
        root = gvfs_root()
    found = []
    for name in child_folders(root) or []:
        if not name.startswith(GVFS_PREFIX):
            continue
        mount = root / name

        def children(parts: list[str], mount=mount) -> list[str] | None:
            return child_folders(mount.joinpath(*parts))

        found.append({"name": name[len(GVFS_PREFIX):] or name, "path": str(mount),
                      "folders": [str(mount.joinpath(*folder.split("/"))) for folder in suggest_folders(children)]})
    return found

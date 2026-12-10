"""Batch names, staged paths and file identity for the B2 mover (rules 35, 37, 40)."""

import ctypes
from ctypes import wintypes
import os
import re

from lrclean import paths
from lrclean.mover_seams import Ctx

_GET_VOLUME_INFORMATION = None
_GET_VOLUME_PATH_NAME = None


def _volume_path_fn():
    """Return the bound Win32 `GetVolumePathNameW` callable."""
    global _GET_VOLUME_PATH_NAME
    if _GET_VOLUME_PATH_NAME is None:
        fn = ctypes.WinDLL("kernel32", use_last_error=True).GetVolumePathNameW
        fn.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD]
        fn.restype = wintypes.BOOL
        _GET_VOLUME_PATH_NAME = fn
    return _GET_VOLUME_PATH_NAME


def _volume_info_fn():
    """Return the bound Win32 `GetVolumeInformationW` callable."""
    global _GET_VOLUME_INFORMATION
    if _GET_VOLUME_INFORMATION is None:
        fn = ctypes.WinDLL("kernel32", use_last_error=True).GetVolumeInformationW
        fn.argtypes = [
            wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(wintypes.DWORD),
            ctypes.POINTER(wintypes.DWORD), wintypes.LPWSTR, wintypes.DWORD,
        ]
        fn.restype = wintypes.BOOL
        _GET_VOLUME_INFORMATION = fn
    return _GET_VOLUME_INFORMATION


def filesystem_of(path: str) -> str | None:
    """Return the filesystem name (e.g. 'NTFS', 'exFAT', 'FAT32') for `path`'s resolved volume without writing, or None."""
    if os.name != "nt" or not paths.volume(path):
        return None
    query = paths.fs_path(path)
    vol_buf = ctypes.create_unicode_buffer(max(261, len(query) + 2))
    if not _volume_path_fn()(query, vol_buf, len(vol_buf)):
        return None
    root = vol_buf.value
    if not root:
        return None
    if not root.endswith("\\"):
        root += "\\"
    buf = ctypes.create_unicode_buffer(261)
    if not _volume_info_fn()(paths.fs_path(root), None, 0, None, None, None, buf, len(buf)):
        return None
    return buf.value or None


def batch_name(started: str) -> str:
    """Convert an ISO timestamp string into a compact batch identifier without dashes or colons."""
    return started.replace("-", "").replace(":", "")


def valid_batch(text: str) -> bool:
    """Return True if text matches the YYYYMMDDTHHMMSSZ batch identifier format."""
    return re.fullmatch(r"[0-9]{8}T[0-9]{6}Z", text) is not None


def staged_path(base: str, batch: str, original: str) -> str:
    """Compute and return the staging path under base/work/staging/batch for an absolute drive path, raising ValueError if invalid."""
    drive = paths.volume(original)
    after = original[original.index(":") + 1:] if drive else ""
    rest = after.replace("/", "\\").strip("\\")
    if not after.startswith(("\\", "/")) or not rest or ":" in rest or ".." in rest.split("\\"):
        raise ValueError(f"not a plain absolute path with a drive letter: {original!r}")
    return os.path.join(base, "work", "staging", batch, drive[0], *rest.split("\\"))


def resolve(folder: str, name: str, ctx: Ctx) -> list[str]:
    """Return all directory entries in folder whose normalized name matches name."""
    return [entry for entry in ctx.seams.listdir(paths.fs_path(folder)) if paths.norm(entry) == paths.norm(name)]


def distinct(stats) -> bool:
    """Return True when every stat in stats refers to a distinct (st_dev, st_ino) file."""
    return len({(st.st_dev, st.st_ino) for st in stats}) == len(stats)


def other_volume(a, b) -> bool:
    """Return True when stats a and b reside on different volumes (st_dev)."""
    return a.st_dev != b.st_dev


def _folders_down(photo_root: str, target: str) -> list[str] | None:
    """Return ancestor directories from photo_root down to target's parent, or None if target is not below photo_root."""
    chain, folder = [], os.path.dirname(target)
    while paths.norm(folder) != paths.norm(photo_root):
        parent = os.path.dirname(folder)
        if parent == folder:
            return None
        chain.append(folder)
        folder = parent
    return [photo_root, *reversed(chain)]


def link_in_path(photo_root: str, target: str, ctx: Ctx) -> str:
    """The first link from photo_root down; the target's absolute path when it is not strictly below photo_root."""
    folders = _folders_down(photo_root, target)
    if folders is None:
        return os.path.abspath(target)
    return next((folder for folder in folders if ctx.seams.is_link(paths.fs_path(folder))), "")

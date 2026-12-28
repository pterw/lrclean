"""The seams, write folders, stopped flag, stall watch and work-folder reservation of the B2 mover.

Rules 33, 38 and 43.
"""

import contextlib
import ctypes
from ctypes import wintypes
import os
import tempfile
import threading
import time
from typing import NamedTuple

from lrclean import hashing, paths, store


class Seams(NamedTuple):
    stat: object
    attrs_of: object
    is_link: object
    opener: object
    rename: object
    remove: object
    rmdir: object
    makedirs: object
    listdir: object
    append: object
    write: object
    clock: object
    abort: object
    now: object
    reservation: object = None


def append(path: str, data: bytes) -> None:
    """Append `data` to `path` and flush and fsync to disk; returns None."""
    with open(paths.fs_path(path), "ab") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())


def write(path: str, data: bytes) -> None:
    """Atomically write `data` to `path` via a sibling temp file, fsync, and replace; returns None."""
    target = paths.fs_path(os.path.abspath(path))
    fd, temp = tempfile.mkstemp(dir=os.path.dirname(target), suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, target)
    except BaseException:
        with contextlib.suppress(OSError):
            os.remove(temp)
        raise


REAL = Seams(os.stat, None, lambda p: os.path.islink(p) or os.path.isjunction(p), hashing.open_binary,
             os.rename, os.remove, os.rmdir, os.makedirs, os.listdir, append, write, time.monotonic,
             os._exit, store.utc_now)


class Folders(NamedTuple):
    base: str
    photo_root: str


class WriteRefused(ValueError):
    pass


class Stopped(RuntimeError):
    pass


class Busy(Exception):
    """Another mover holds this work folder."""


_ERROR_ALREADY_EXISTS = 183


def _folder_stat(path: str):
    """Return the stat of `path` through `paths.fs_path`."""
    return os.stat(paths.fs_path(path))


def _create_mutex(name: str) -> tuple[int, int]:
    """Create the named mutex `name`, returning `(handle, last_error)`; a zero handle means no mutex."""
    fn = ctypes.WinDLL("kernel32", use_last_error=True).CreateMutexW
    fn.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
    fn.restype = wintypes.HANDLE
    ctypes.set_last_error(0)
    handle = fn(None, False, name)
    error = ctypes.get_last_error()
    return (int(handle) if handle else 0), error


def _close_handle(handle: int) -> None:
    """Close the Windows handle `handle`, raising `OSError` with its cause if `CloseHandle` fails."""
    fn = ctypes.WinDLL("kernel32", use_last_error=True).CloseHandle
    fn.argtypes = [wintypes.HANDLE]
    fn.restype = wintypes.BOOL
    ctypes.set_last_error(0)
    if not fn(handle):
        error = ctypes.get_last_error()
        raise OSError(error, f"CloseHandle failed with error {error}")


class Reservation:
    """A reservation of one work folder: a Windows named mutex closed once after its last user releases it.

    The reservation starts with one user, the command. `retain` adds a worker and `release` ends one, under
    one lock; the last release closes the handle exactly once. As a context manager it returns itself and
    releases on exit: a close error is raised when the body ended well, and added as a note to the body's
    exception when the body raised.
    """

    def __init__(self, handle: int):
        self._handle = handle
        self._users = 1
        self._lock = threading.Lock()

    def retain(self) -> None:
        """Add one user to the reservation."""
        with self._lock:
            if self._users <= 0:
                raise RuntimeError("the reservation is already released")
            self._users += 1

    def release(self) -> None:
        """End one user's claim; the last release closes the mutex handle exactly once."""
        with self._lock:
            if self._users <= 0:
                raise RuntimeError("the reservation is already released")
            self._users -= 1
            if self._users:
                return
            handle, self._handle = self._handle, 0
        _close_handle(handle)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        if exc is None:
            self.release()
            return False
        try:
            self.release()
        except OSError as close_exc:
            exc.add_note(f"the work-folder reservation could not be closed: {close_exc}")
        return False


def reserve(base: str) -> Reservation:
    """Reserve the work folder of `base` with a Windows named mutex, raising `Busy` or `OSError`.

    The key is the work folder's volume and file index as plain decimal integers, never a path spelling,
    batch, user or command. An unreadable stat, a zero file index, or no handle raises `OSError`;
    an existing mutex raises `Busy` after closing the contender's handle.
    """
    work = os.path.join(base, "work")
    st = _folder_stat(work)
    dev, ino = int(st.st_dev), int(st.st_ino)
    if not ino:
        raise OSError(f"cannot identify the work folder {work}: volume {dev}, file index {ino}")
    name = f"Global\\lrclean-mover-{dev}-{ino}"
    handle, error = _create_mutex(name)
    if not handle:
        raise OSError(error, f"cannot create the mover mutex {name}: Windows error {error}")
    if error == _ERROR_ALREADY_EXISTS:
        _close_handle(handle)
        raise Busy(f"another mover is already running in this work folder ({work})")
    return Reservation(handle)


class Ctx(NamedTuple):
    seams: Seams
    folders: Folders
    base: str
    batch: str
    stop: threading.Event


def new_ctx(seams: Seams, folders: Folders, base: str, batch: str) -> Ctx:
    """Construct and return a new mover `Ctx` with an unset stop event."""
    return Ctx(seams, folders, base, batch, threading.Event())


def _folder(folders: Folders, kind: str):
    """Return the configured folder root for `kind`, or None if `kind` is unknown."""
    return {"journal": os.path.join(folders.base, "work", "journal"),
            "out": os.path.join(folders.base, "out"),
            "staging": os.path.join(folders.base, "work", "staging"),
            "source": folders.photo_root}.get(kind)


def allowed(folders: Folders, path: str, kind: str) -> bool:
    """Decide whether absolute `path` lies within the folder allowed for `kind` (rule 38); returns bool.

    Each name is compared as it is spelled, because `fs_path` opens it so. A path that names no exact file (a stream,
    a device, a `.` or `..` part) is refused, also when it seems to lie in the folder.
    """
    folder = _folder(folders, kind)
    if folder is None:
        return False
    key, root = paths.file_key(path), paths.file_key(folder).rstrip("\\")
    return bool(key and root and (key.startswith(root + "\\") or (kind != "source" and key == root)))


def check_write(folders: Folders, path: str, kind: str) -> None:
    """Enforce folder containment for `path` and `kind`, raising `WriteRefused` if outside; returns None."""
    if not allowed(folders, path, kind):
        raise WriteRefused(f"{kind} write refused outside its folder: {path}")


def guard(ctx: Ctx, path: str, kind: str) -> None:
    """Check write containment for `path` and raise `Stopped` if the stall watch fired; returns None."""
    check_write(ctx.folders, path, kind)
    if ctx.stop.is_set():
        raise Stopped("the stall watch stopped the mover")


def watch(work, *, ctx: Ctx, stall_seconds: float, journal_write, poll: float = 0.05) -> tuple[object, bool]:
    """Run `work(tick)` under a stall watchdog thread, returning `(result, stalled)`.

    A worker retains the context's reservation before its thread starts and releases it in its `finally`,
    so a stalled watcher that returns or unwinds never admits a contender while the worker could still write.
    """
    clock = ctx.seams.clock
    reservation = ctx.seams.reservation
    last = [clock()]
    finished = threading.Event()
    outcome: list = []
    errors: list[BaseException] = []

    def tick():
        if ctx.stop.is_set():
            raise Stopped("the stall watch stopped the mover")
        last[0] = clock()

    def run():
        try:
            outcome.append(work(tick))
        except BaseException as exc:  # re-raised by the caller of watch
            errors.append(exc)
        finally:
            try:
                if reservation is not None:
                    reservation.release()
            finally:
                finished.set()

    thread = threading.Thread(target=run, daemon=True)
    if reservation is not None:
        reservation.retain()
    try:
        thread.start()
    except RuntimeError:  # no thread runs: release the worker's reference
        if reservation is not None:
            reservation.release()
        raise
    while not finished.wait(poll):
        if clock() - last[0] > stall_seconds:
            seconds = clock() - last[0]
            if seconds <= stall_seconds:  # a tick landed in between
                continue
            ctx.stop.set()
            journal_write("stalled", seconds=seconds)
            ctx.seams.abort(5)
            return None, True
    if errors:
        raise errors[0]
    return outcome[0], False

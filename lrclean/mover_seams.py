"""The seams, write folders, stopped flag and stall watch of the B2 mover (rules 38, 43)."""

import contextlib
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


def append(path: str, data: bytes) -> None:
    """Append `data` to `path` and flush and fsync to disk; returns None."""
    with open(path, "ab") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())


def write(path: str, data: bytes) -> None:
    """Atomically write `data` to `path` via a sibling temp file, fsync, and replace; returns None."""
    fd, temp = tempfile.mkstemp(dir=os.path.dirname(os.path.abspath(path)), suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)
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


class Ctx(NamedTuple):
    seams: Seams
    folders: Folders
    base: str
    batch: str
    stop: threading.Event


def new_ctx(seams: Seams, folders: Folders, base: str, batch: str) -> Ctx:
    """Construct and return a new mover `Ctx` with an unset stop event."""
    return Ctx(seams, folders, base, batch, threading.Event())


def _key(path: str) -> str:
    """Return the normalized absolute path key for `path`."""
    return paths.norm(os.path.abspath(path))


def _folder(folders: Folders, kind: str):
    """Return the configured folder root for `kind`, or None if `kind` is unknown."""
    return {"journal": os.path.join(folders.base, "work", "journal"),
            "out": os.path.join(folders.base, "out"),
            "staging": os.path.join(folders.base, "work", "staging"),
            "source": folders.photo_root}.get(kind)


def allowed(folders: Folders, path: str, kind: str) -> bool:
    """Decide whether absolute `path` lies within the folder allowed for `kind`; returns bool."""
    folder = _folder(folders, kind)
    if folder is None or not os.path.isabs(path):
        return False
    key, root = _key(path), _key(folder).rstrip("/")
    return key.startswith(root + "/") or (kind != "source" and key == root)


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
    """Run `work(tick)` under a stall watchdog thread, returning `(result, stalled)`."""
    clock = ctx.seams.clock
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
            finished.set()

    threading.Thread(target=run, daemon=True).start()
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

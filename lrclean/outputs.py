"""Write the files of out/ so a stopped run never leaves a cut file under its final name."""

import csv
import io
import os

from lrclean import paths


def csv_bytes(header, rows) -> bytes:
    """Build CSV bytes for `header` and `rows` with a UTF-8 BOM and CRLF records; return them."""
    text = io.StringIO(newline="")
    writer = csv.writer(text)
    writer.writerow(header)
    writer.writerows(rows)
    return text.getvalue().encode("utf-8-sig")


def replace_all(out_dir: str, files, *, last: str = "") -> list[str]:
    """Atomically write `files` (name -> bytes) into `out_dir`, removing old `last` first; return target paths.

    Writes every `<name>.tmp` with flush and fsync, removes `last` when it exists, then replaces each target in
    `files` order. On OSError, removes every `.tmp` file, ignoring cleanup errors, and re-raises the first error.
    """
    targets = [os.path.join(out_dir, name) for name in files]
    os.makedirs(paths.fs_path(out_dir), exist_ok=True)
    try:
        for name, data in files.items():
            with open(paths.fs_path(os.path.join(out_dir, name) + ".tmp"), "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
        if last:
            summary = os.path.join(out_dir, last)
            if os.path.exists(paths.fs_path(summary)):
                os.remove(paths.fs_path(summary))
        for target in targets:
            os.replace(paths.fs_path(target + ".tmp"), paths.fs_path(target))
    except OSError:
        for target in targets:
            try:
                os.remove(paths.fs_path(target + ".tmp"))
            except OSError:
                pass  # already replaced, never created, or locked: the original error is raised
        raise
    return targets

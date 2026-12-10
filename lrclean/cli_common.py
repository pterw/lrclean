"""Shared context, exit codes, errors, and cross-group helpers for CLI commands."""

import argparse
import contextlib
import os
import sys
from typing import Any, NamedTuple

from lrclean import backup_plan, classify, inventory, mover_gate, store

OK, CONFIG_ERROR, LIGHTROOM_RUNNING, STEP_MISSING, STALLED, HELD = 0, 2, 3, 4, 5, 6

class ConfigError(Exception):
    def __init__(self, key: str, detail: str = ""):
        super().__init__(key, detail)
        self.key, self.detail = key, detail

    def __str__(self) -> str:
        return f"{self.key}: {self.detail}" if self.detail else self.key


class StepMissing(Exception):
    """A required earlier step has not run."""


class _Run(NamedTuple):
    args: argparse.Namespace
    cfg: dict
    conn: Any
    base: str
    processes: Any
    now: Any
    stat: Any
    attrs_of: Any
    exists: Any
    volume_of: Any
    free_bytes: Any
    clock: Any
    opener: Any
    writer: Any
    rename: Any
    abort: Any
    scandir: Any
    seams: Any = None  # the B2 mover's `Seams`, built by `main`
    journals: Any = None  # the paths of the mover journals a command opened (the wrapper names them)
    filesystem_of: Any = None


def _exclude(run: _Run) -> list[str]:
    """Return configured exclude paths plus the tool base directory."""
    return [*run.cfg["exclude"], run.base]


_EXCLUDE_ADVICE = ("Add an unreadable subfolder (for a file in a subfolder, the folder that holds it) "
                   "to exclude in work/config.json. For a file directly in a root, move it to a subfolder and "
                   "exclude that folder; excluding the root does not help. Make an unlistable root readable "
                   "or remove it from the config. Run inventory again.")


def _partial_lines(run: _Run, roots: list[str]) -> list[str]:
    """Explain each partial root and give exclude advice if a path could not be read."""
    lines = []
    advise_exclude = False
    for state in classify.root_states(run.conn, roots):
        if state.status != "partial":
            continue
        rows = run.conn.execute('SELECT path_orig FROM "file" WHERE scan_id = ? AND ext = ? ORDER BY id',
                                (state.scan_id, inventory.UNREADABLE))
        unreadable = "; ".join(row["path_orig"] for row in rows)
        if unreadable:
            lines.append(f"partial root {state.root}: could not read {unreadable}")
            advise_exclude = True
        else:
            lines.append(f"partial root {state.root}: the scan did not finish. Run inventory again.")
    if advise_exclude:
        lines.append(_EXCLUDE_ADVICE)
    return lines


def _require_archive_roots(run: _Run) -> list[str]:
    """Validate and return configured archive roots, raising ConfigError when missing, linked, or invalid."""
    roots = run.cfg.get("archive_roots")
    if roots is None:
        raise ConfigError("archive_roots", "missing")
    linked = mover_gate.first_root_link(roots, run.seams.is_link)
    if linked:
        raise ConfigError("archive_roots", linked)
    try:
        backup_plan.check_archive_roots(
            roots, library_roots=run.cfg["library_roots"], own_dir=run.base,
            volume_of=run.volume_of)
    except ValueError as exc:
        raise ConfigError("archive_roots", str(exc)) from exc
    return roots


@contextlib.contextmanager
def database(run: _Run, mode: str):
    """Open the work database for `mode` (`create`, `write`, or `read`), yield `_Run` with `conn`,
    and close it on exit; convert `store.NotReady` into `StepMissing`."""
    db_path = os.path.join(run.base, "work", "lrclean.sqlite")
    try:
        if mode == "create":
            conn = store.connect(db_path)
        elif mode in ("write", "read"):
            conn = store.open_existing(db_path, read_only=(mode == "read"))
        else:
            raise ValueError(f"unknown database open mode: {mode}")
    except store.NotReady as exc:
        if exc.reason == "missing":
            raise StepMissing(f"run catalogs first: there is no work database at {db_path}") from exc
        raise StepMissing(
            f"the work database at {db_path} was made by an older lrclean: run catalogs to update it, "
            "then run the steps after it again (inventory, hash, and the command you ran)"
        ) from exc
    try:
        yield run._replace(conn=conn)
    finally:
        conn.close()


def _refuse(refusal) -> None:
    """Raise refusal when non-None; otherwise return None."""
    if refusal:
        raise refusal


def _fail(code: int, message: str) -> int:
    """Print message to stderr and return exit code."""
    print(message, file=sys.stderr)
    return code

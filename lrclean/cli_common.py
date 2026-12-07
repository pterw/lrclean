"""Shared context, exit codes, errors, and cross-group helpers for CLI commands."""

import argparse
import os
import sys
from typing import Any, NamedTuple

from lrclean import backup_plan, catalogs, classify, inventory, paths, store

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
    """Validate and return configured archive roots, raising ConfigError when missing or invalid."""
    roots = run.cfg.get("archive_roots")
    if roots is None:
        raise ConfigError("archive_roots", "missing")
    try:
        backup_plan.check_archive_roots(
            roots, library_roots=run.cfg["library_roots"], own_dir=run.base,
            volume_of=run.volume_of)
    except ValueError as exc:
        raise ConfigError("archive_roots", str(exc)) from exc
    return roots


def _latest_catalogs(conn) -> list:
    """Return all catalog rows belonging to the latest catalogs scans."""
    ids = [s["id"] for s in store.latest_scans(conn, "catalogs")]
    if not ids:
        return []
    sql = f'SELECT * FROM "catalog" WHERE scan_id IN ({",".join("?" * len(ids))}) ORDER BY id'
    return conn.execute(sql, ids).fetchall()


def _unseen_catalogs(run: _Run) -> tuple[list[str], list[str]]:
    """Catalogs found now that the latest catalogs scan did not store, and folders that could not be listed."""
    stored = {paths.norm(c["source_path"]) for c in _latest_catalogs(run.conn)}
    unseen, unlisted = [], []
    for root in run.cfg["catalog_roots"]:
        if os.path.isdir(paths.fs_path(root)):
            found, failed = catalogs.find_catalogs(root, run.base, _exclude(run), run.scandir)
            unseen += [p for p in found if paths.norm(p) not in stored]
            unlisted += failed
    return unseen, unlisted


def _stale_catalogs(run: _Run) -> list[str]:
    """Return sorted paths of stored catalogs whose on-disk files changed or gained a lock."""
    return sorted(c["source_path"] for c in _latest_catalogs(run.conn)
                  if catalogs.is_stale(c["source_path"], c["size"], c["mtime_ns"],
                                       c["wal_bytes"] or 0, c["has_lock"] or 0, run.stat))


def _coverage_of(run: _Run, stale: list[str], unseen: list[str], unlisted: list[str]) -> classify.Coverage:
    """Compute and return catalog coverage from config roots, stale catalogs, unseen catalogs, and unlisted folders."""
    cfg = run.cfg
    gone, non_dir = classify.absent_catalog_roots(cfg["catalog_roots"], stat=run.stat)
    return classify.coverage(
        run.conn, catalog_roots=cfg["catalog_roots"], excluded_catalogs=cfg["excluded_catalogs"],
        stale_catalogs=stale, unseen_catalogs=unseen, unlisted_folders=unlisted,
        gone_roots=gone, non_dir_roots=non_dir,
    )


def _refuse(refusal) -> None:
    """Raise refusal when non-None; otherwise return None."""
    if refusal:
        raise refusal


def _fail(code: int, message: str) -> int:
    """Print message to stderr and return exit code."""
    print(message, file=sys.stderr)
    return code

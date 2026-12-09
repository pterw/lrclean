"""Command line entry point, configuration validation, and dispatch for lrclean."""

import argparse
import json
import ntpath
import os
import sqlite3
import sys
import time

from lrclean import (backup, backup_plan, catalogs, cli_analysis, cli_backup, cli_common,
                   cli_mover, copy_out, hashing, mover_gate, mover_seams, paths, store)

LIST_KEYS = ("library_roots", "backup_roots", "catalog_roots", "exclude", "old_states",
             "excluded_catalogs", "archive_roots")
KEYS = ("library_roots", "backup_roots", "catalog_roots", "photo_root", "group_depth",
        "exclude", "live_catalog", "old_states", "excluded_catalogs")


def _valid(key: str, value) -> bool:
    """Return True if configuration `value` satisfies the expected type and bounds for `key`."""
    if key in LIST_KEYS:
        return isinstance(value, list) and all(isinstance(item, str) for item in value)
    if key == "group_depth":
        return type(value) is int and value >= 1
    if key == "live_catalog":
        return value is None or isinstance(value, str)
    return isinstance(value, str)


def load_config(path: str) -> dict:
    """Load, type-check, and path-validate `config.json` at `path`, returning the configuration dict."""
    try:
        with open(path, encoding="utf-8-sig") as handle:
            data = json.load(handle)
    except (OSError, ValueError) as exc:
        raise cli_common.ConfigError(path, f"cannot read the configuration file ({exc})") from exc
    if not isinstance(data, dict):
        raise cli_common.ConfigError(path, "the configuration file is not a JSON object")
    for key in KEYS:
        if key not in data or not _valid(key, data[key]):
            raise cli_common.ConfigError(key, "missing or of the wrong type")
    if "archive_roots" in data and not _valid("archive_roots", data["archive_roots"]):
        raise cli_common.ConfigError("archive_roots", "must be a list of strings")
    for key in (*LIST_KEYS, "photo_root", "live_catalog"):
        for item in _path_items(data.get(key)):
            _check_spelling(key, item)
    _check_overlaps(data)
    return data


def _path_items(value) -> list[str]:
    """Normalize a configuration path value (list, string, or None) into a list of path strings."""
    if isinstance(value, list):
        return value
    return [] if value is None else [value]


def _check_spelling(key: str, item: str) -> None:
    """Validate one configuration path `item` for control chars, absoluteness, and clean segments; return None."""
    if any(ord(char) < 32 for char in item):
        raise cli_common.ConfigError(key, f"{item!r} holds a control character; write each backslash twice "
                               "or use forward slashes")
    if not ntpath.isabs(item):
        raise cli_common.ConfigError(key, f"{item!r} is not an absolute path")
    if item.startswith("\\\\?\\") and "/" in item:
        raise cli_common.ConfigError(key, f"{item!r} holds a forward slash in an extended path")
    spelling = item.replace("\\", "/")
    if "//" in spelling[1:]:  # allow the leading pair in UNC and extended paths
        raise cli_common.ConfigError(key, f"{item!r} holds an empty path segment")
    if {".", ".."} & set(spelling.split("/")):
        raise cli_common.ConfigError(key, f"{item!r} holds a '.' or '..' segment")


def _overlap(first: str, second: str) -> bool:
    """Return True when either path is inside or equal to the other."""
    return backup_plan.is_inside(first, second) or backup_plan.is_inside(second, first)


def _check_overlaps(cfg: dict) -> None:
    """Refuse overlapping roots within a category or between `library_roots` and `backup_roots`; return None."""
    for key in ("library_roots", "backup_roots", "catalog_roots"):
        roots = cfg[key]
        for number, first in enumerate(roots):
            for second in roots[number + 1:]:
                if _overlap(first, second):
                    raise cli_common.ConfigError(key, f"{first!r} and {second!r} are the same folder or one holds the "
                                           "other; keep only one of them (the outer one)")
    for library in cfg["library_roots"]:
        for backup in cfg["backup_roots"]:
            if _overlap(library, backup):
                raise cli_common.ConfigError("backup_roots", f"library_roots entry {library!r} and backup_roots entry "
                                                  f"{backup!r} are the same folder or one holds the other; "
                                                  "keep the library and its backup in separate folders")


_COMMANDS = {"catalogs": cli_analysis._catalogs, "inventory": cli_analysis._inventory,
             "hash": cli_analysis._hash, "report": cli_analysis._report, "verify": cli_analysis._verify,
             "rejects": cli_analysis._with_old_note(cli_analysis._rejects_run, "rejects-summary.md"),
             "copies": cli_analysis._with_old_note(cli_analysis._copies_run, copy_out.SUMMARY),
             "backup-plan": cli_backup._backup_plan, "backup-run": cli_backup._backup_run,
             "backup-verify": cli_backup._backup_verify, "stage": cli_mover._mover(cli_mover._stage),
             "undo": cli_mover._mover(cli_mover._undo), "purge": cli_mover._mover(cli_mover._purge)}
_OPEN_MODE = {
    "catalogs": "create",
    "inventory": "write",
    "hash": "write",
    "verify": "write",
    "report": "read",
    "rejects": "read",
    "copies": "read",
    "backup-plan": "read",
    "stage": "read",
    "purge": "read",
    "backup-run": "none",
    "backup-verify": "none",
    "undo": "none",
}


def _positive_seconds(text: str) -> float:
    """Parse `text` as a finite positive float of seconds, raising `ArgumentTypeError` otherwise."""
    value = float(text)
    if not 0 < value < float("inf"):  # false for nan, zero, negatives and inf
        raise argparse.ArgumentTypeError("must be a finite number greater than 0")
    return value


def _parser() -> argparse.ArgumentParser:
    """Build and return the CLI `ArgumentParser` with all subcommands and options."""
    parser = argparse.ArgumentParser(prog="lrclean")
    parser.add_argument("--base", default=".", help="the tool's folder (work/ and out/)")
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("catalogs", "inventory", "hash", "report", "rejects", "copies"):
        commands.add_parser(name)
    commands.add_parser("backup-plan")
    run_parser = commands.add_parser("backup-run")
    run_parser.add_argument("manifest")
    run_parser.add_argument("--apply", action="store_true")
    run_parser.add_argument("--stall-seconds", type=_positive_seconds, default=120)
    commands.add_parser("backup-verify").add_argument("manifest")
    commands.add_parser("verify").add_argument("folder")
    stage = commands.add_parser("stage")
    stage.add_argument("list")
    stage.add_argument("--approved-sha256", required=True)
    stage.add_argument("--only", action="append")
    purge = commands.add_parser("purge")
    purge.add_argument("batch")
    purge.add_argument("--approved-sha256")
    commands.add_parser("undo").add_argument("batch")
    for name in ("stage", "purge", "undo"):
        commands.choices[name].add_argument("--apply", action="store_true")
    for name in ("stage", "purge"):
        commands.choices[name].add_argument("--stall-seconds", type=_positive_seconds, default=120)
    return parser


def _check_base_outside_roots(cfg: dict, base: str) -> None:
    """Refuse configured roots that lie inside or equal the tool folder `base`."""
    for key in ("library_roots", "backup_roots", "catalog_roots"):
        for root in cfg[key]:
            if backup_plan.is_inside(root, base):
                raise cli_common.ConfigError(key, f"root {root} is the tool folder or lies inside it ({base})")
    if backup_plan.is_inside(cfg["photo_root"], base):
        raise cli_common.ConfigError(
            "photo_root",
            f"{cfg['photo_root']!r} is the tool folder or lies inside it; move the tool folder "
            f"{base!r} outside the photo folder",
        )


def _check_root_links(cfg: dict, is_link) -> None:
    """Refuse configured roots (`library_roots`, `backup_roots`, `catalog_roots`, `photo_root`) that are links."""
    for key in ("library_roots", "backup_roots", "catalog_roots", "photo_root"):
        items = [cfg[key]] if key == "photo_root" else cfg[key]
        detail = mover_gate.first_root_link(items, is_link)
        if detail:
            raise cli_common.ConfigError(key, detail)


def _dispatch(run: cli_common._Run) -> int:
    """Run the command for `run.args.command`, opening the work database first when main owns it."""
    cmd = run.args.command
    if cmd in ("inventory", "hash", "verify", "report", "backup-plan"):
        with cli_common.database(run, _OPEN_MODE[cmd]) as db_run:
            return _COMMANDS[cmd](db_run)
    return _COMMANDS[cmd](run)


_HANDLED_ERRORS = (
    sqlite3.DatabaseError,
    OSError,
    cli_common.ConfigError,
    mover_gate.Refusal,
    catalogs.LightroomRunning,
    cli_common.StepMissing,
)


def _exit_for_error(exc: Exception, command: str, db_path: str) -> tuple[int, str]:
    """Map a handled CLI exception to its `(exit_code, stderr_message)` pair."""
    if isinstance(exc, sqlite3.DatabaseError):
        return cli_common.HELD, f"{command} stopped on a database error at {db_path} ({exc})"
    if isinstance(exc, OSError):  # a file of the tool folder that cannot be written (the movers say more)
        return cli_common.HELD, f"{command} stopped on an error ({exc})"
    if isinstance(exc, cli_common.ConfigError):
        return cli_common.CONFIG_ERROR, f"configuration error: {exc}"
    if isinstance(exc, mover_gate.Refusal):
        return exc.code, exc.message
    if isinstance(exc, catalogs.LightroomRunning):
        return cli_common.LIGHTROOM_RUNNING, str(exc)
    if isinstance(exc, cli_common.StepMissing):
        return cli_common.STEP_MISSING, str(exc)
    raise exc


def main(argv: list[str] | None = None, *, processes=catalogs.running_processes,
         now=store.utc_now, stat=os.stat, attrs_of=None, exists=os.path.exists,
         volume_of=paths.volume, free_bytes=backup_plan.free_space, clock=time.monotonic,
         opener=hashing.open_binary, writer=backup.open_part, rename=os.rename,
         abort=os._exit, scandir=os.scandir, is_link=mover_seams.REAL.is_link, remove=os.remove,
         rmdir=os.rmdir, makedirs=os.makedirs, listdir=os.listdir, append=mover_seams.append,
         write=mover_seams.write) -> int:
    """Parse arguments, validate config and tool-folder containment, dispatch command, and return exit code."""
    for stream in (sys.stdout, sys.stderr):  # a path outside the code page must never stop the output
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="backslashreplace")
    args = _parser().parse_args(argv)
    base = os.path.abspath(args.base)
    db_path = os.path.join(base, "work", "lrclean.sqlite")
    try:
        cfg = load_config(os.path.join(base, "work", "config.json"))
        _check_base_outside_roots(cfg, base)
        if args.command != "undo":
            _check_root_links(cfg, is_link)
        run = cli_common._Run(args, cfg, None, base, processes, now, stat, attrs_of, exists, volume_of, free_bytes,
                   clock, opener, writer, rename, abort, scandir,
                   mover_seams.Seams(stat, attrs_of, is_link, opener, rename, remove, rmdir, makedirs, listdir,
                                     append, write, clock, abort, now), [])
        if args.command in ("stage", "undo", "purge"):
            cli_common._refuse(mover_gate.link_refusal(base, is_link, listdir))
        if args.command == "backup-plan":
            cli_backup._require_connected(run)
        return _dispatch(run)
    except _HANDLED_ERRORS as exc:
        return cli_common._fail(*_exit_for_error(exc, args.command, db_path))

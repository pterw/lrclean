"""Command line entry point, argument parsing, dispatch, and error mapping for lrclean."""

import argparse
import os
import sqlite3
import sys
import time

from lrclean import (__version__, backup, backup_plan, catalogs, cli_analysis, cli_backup, cli_common,
                   cli_mover, config, copy_out, hashing, mover_files, mover_gate, mover_seams, paths, store)

_COMMANDS = {"catalogs": cli_analysis._catalogs, "inventory": cli_analysis._inventory,
             "hash": cli_analysis._hash, "report": cli_analysis._report, "verify": cli_analysis._verify,
             "rejects": cli_analysis._with_old_note(cli_analysis._rejects_run, "rejects-summary.md"),
             "copies": cli_analysis._with_old_note(cli_analysis._copies_run, copy_out.SUMMARY),
             "backup-plan": cli_backup._backup_plan, "backup-run": cli_backup._backup_run,
             "backup-verify": cli_backup._backup_verify, "stage": cli_mover._mover(cli_mover._stage),
             "undo": cli_mover._mover(cli_mover._undo), "purge": cli_mover._mover(cli_mover._purge)}
_OPEN_MODE = {
    "inventory": "write",
    "hash": "write",
    "verify": "write",
    "report": "read",
    "backup-plan": "read",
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
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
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


def _check_base_outside_roots(cfg: config.Config, base: str) -> None:
    """Refuse configured roots that lie inside or equal the tool folder `base`."""
    for key in ("library_roots", "backup_roots", "catalog_roots"):
        for root in getattr(cfg, key):
            if paths.is_inside(root, base):
                raise config.ConfigError(key, f"root {root} is the tool folder or lies inside it ({base})")
    if paths.is_inside(cfg.photo_root, base):
        raise config.ConfigError(
            "photo_root",
            f"{cfg.photo_root!r} is the tool folder or lies inside it; move the tool folder "
            f"{base!r} outside the photo folder",
        )


def _check_root_links(cfg: config.Config, is_link) -> None:
    """Refuse configured roots (`library_roots`, `backup_roots`, `catalog_roots`, `photo_root`) that are links."""
    for key in ("library_roots", "backup_roots", "catalog_roots", "photo_root"):
        items = [getattr(cfg, key)] if key == "photo_root" else getattr(cfg, key)
        detail = mover_gate.first_root_link(items, is_link)
        if detail:
            raise config.ConfigError(key, detail)


def _dispatch(run: cli_common._Run) -> int:
    """Run the command for `run.args.command`, opening the work database first when main owns it."""
    cmd = run.args.command
    if cmd in _OPEN_MODE:
        with cli_common.database(run, _OPEN_MODE[cmd]) as db_run:
            return _COMMANDS[cmd](db_run)
    return _COMMANDS[cmd](run)


_HANDLED_ERRORS = (
    sqlite3.DatabaseError,
    OSError,
    config.ConfigError,
    mover_gate.Refusal,
    catalogs.LightroomRunning,
    cli_common.StepMissing,
)


def _exit_for_error(exc: Exception, command: str, db_path: str) -> tuple[int, str]:
    """Map a handled CLI exception to its `(exit_code, stderr_message)` pair."""
    handlers = (
        (sqlite3.DatabaseError, lambda e: (cli_common.HELD, f"{command} stopped on a database error at {db_path} ({e})")),
        (OSError, lambda e: (cli_common.HELD, f"{command} stopped on an error ({paths.error_text(e)})")),
        (config.ConfigError, lambda e: (cli_common.CONFIG_ERROR, f"configuration error: {e}")),
        (mover_gate.Refusal, lambda e: (e.code, e.message)),
        (catalogs.LightroomRunning, lambda e: (cli_common.LIGHTROOM_RUNNING, str(e))),
        (cli_common.StepMissing, lambda e: (cli_common.STEP_MISSING, str(e))),
    )
    for exc_type, build in handlers:
        if isinstance(exc, exc_type):
            return build(exc)
    raise exc


def main(argv: list[str] | None = None, *, processes=catalogs.running_processes,
         now=store.utc_now, stat=os.stat, attrs_of=None, exists=os.path.exists,
         volume_of=paths.volume, free_bytes=backup_plan.free_space, clock=time.monotonic,
         opener=hashing.open_binary, writer=backup.open_part, rename=os.rename,
         abort=os._exit, scandir=os.scandir, is_link=mover_seams.REAL.is_link, remove=os.remove,
         rmdir=os.rmdir, makedirs=os.makedirs, listdir=os.listdir, append=mover_seams.append,
         write=mover_seams.write, filesystem_of=mover_files.filesystem_of) -> int:
    """Parse arguments, validate config and tool-folder containment, dispatch command, and return exit code."""
    for stream in (sys.stdout, sys.stderr):  # a path outside the code page must never stop the output
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="backslashreplace")
    args = _parser().parse_args(argv)
    base = os.path.abspath(args.base)
    db_path = os.path.join(base, "work", "lrclean.sqlite")
    try:
        spelled = paths.strip_prefix(os.path.normpath(os.path.join(os.getcwd(), args.base)))  # abspath drops an ending
        if why := paths.bad_part(spelled):
            raise config.ConfigError(
                "--base", f"{spelled!r}: {why}; Windows can drop that ending and open another folder")
        cfg = config.load_config(os.path.join(base, "work", "config.json"))
        _check_base_outside_roots(cfg, base)
        if args.command != "undo":
            _check_root_links(cfg, is_link)
        run = cli_common._Run(args, cfg, None, base, processes, now, stat, attrs_of, exists, volume_of, free_bytes,
                   clock, opener, writer, rename, abort, scandir,
                   mover_seams.Seams(stat, attrs_of, is_link, opener, rename, remove, rmdir, makedirs, listdir,
                                     append, write, clock, abort, now), [], filesystem_of=filesystem_of)
        if args.command in ("stage", "undo", "purge"):
            cli_common._refuse(mover_gate.link_refusal(base, is_link, listdir))
        if args.command == "backup-plan":
            cli_backup._require_nameable_photo_root(run)
            cli_backup._require_connected(run)
        return _dispatch(run)
    except _HANDLED_ERRORS as exc:
        return cli_common._fail(*_exit_for_error(exc, args.command, db_path))

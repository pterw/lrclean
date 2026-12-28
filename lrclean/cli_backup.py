"""CLI command handlers for backup planning, execution, and manifest verification."""

import os
from collections import Counter

from lrclean import backup, backup_plan, backup_verify, cli_common, config, paths

def _require_nameable_photo_root(run: cli_common._Run) -> None:
    """Refuse a `photo_root` whose files no manifest can name (rule 16), so that no plan is written that `backup-run`
    refuses. The test takes a path below the root: a share without a folder has no key itself, but its files have
    one."""
    root = run.cfg.photo_root
    if not paths.file_key(os.path.join(root, "photo")):
        raise config.ConfigError("photo_root", f"no manifest can name a file below {root!r}; write it as C:\\Photos or "
                                               "\\\\server\\share, and give a drive without a letter one first")


def _require_connected_drive(run: cli_common._Run, root: str) -> None:
    """Raise `ConfigError` if the drive anchor of `root` does not exist; return None."""
    anchor = os.path.splitdrive(os.path.abspath(root))[0]
    if anchor and not run.exists(anchor + "\\"):
        raise config.ConfigError("archive_roots", f"the drive of {root} is not connected")


def _require_connected(run: cli_common._Run) -> list[str]:
    """The archive roots, each on a drive that is connected (its free space cannot be read otherwise)."""
    roots = cli_common._require_archive_roots(run)
    for root in roots:
        _require_connected_drive(run, root)
    return roots


def _backup_plan(run: cli_common._Run) -> int:
    """Execute the `backup-plan` subcommand, write manifests and summary to `out/`, and return `OK`."""
    roots = run.cfg.archive_roots
    try:
        plan = backup_plan.plan_manifests(
            run.conn, library_roots=run.cfg.library_roots, photo_root=run.cfg.photo_root,
            archive_roots=roots, own_dir=run.base, exclude=cli_common._exclude(run), attrs_of=run.attrs_of,
            stat=run.stat, free_bytes=run.free_bytes)
    except backup_plan.ManifestError as exc:
        partial = cli_common._partial_lines(run, run.cfg.library_roots)
        if partial:  # the only ManifestError of plan_manifests is "no library root has a complete files scan"
            raise cli_common.StepMissing("\n".join([f"{exc}.", *partial])) from exc
        raise cli_common.StepMissing(f"run inventory first: {exc}") from exc
    written = backup_plan.write_plan(os.path.join(run.base, "out"), plan)
    for root, path in zip(plan.roots, written):
        print(f"{path}: folders={root.folders} files={root.files} bytes={root.bytes}")
    return cli_common.OK


def _manifest_rows(run: cli_common._Run, check) -> tuple[list, int]:
    """Read the manifest and run `check(rows)`; any manifest fault is a configuration error."""
    try:
        rows = backup_plan.read_manifest(run.args.manifest)
        return rows, check(rows)
    except backup_plan.ManifestError as exc:
        raise config.ConfigError("manifest", str(exc)) from exc


def _backup_run(run: cli_common._Run) -> int:
    """Execute `backup-run` in dry-run or `--apply` mode and return the backup exit code."""
    roots = cli_common._require_archive_roots(run)

    def check(rows):
        n = backup_plan.archive_index(rows, roots)
        _require_connected_drive(run, roots[n - 1])
        backup.check_manifest(rows, n=n, archive_roots=roots, library_roots=run.cfg.library_roots,
                              free_bytes=run.free_bytes, exists=run.exists)
        return n

    rows, n = _manifest_rows(run, check)
    journal_dir = os.path.join(run.base, "work", "journal")
    if not run.args.apply:
        verdicts = backup.dry_run(rows, journal_dir=journal_dir, n=n, stat=run.stat,
                                  attrs_of=run.attrs_of, exists=run.exists)
        for i, verdict in verdicts:
            print(f"{i} {verdict} {rows[i].dest}")
        return cli_common.OK
    outcome = backup.run_manifest(
        rows, journal_dir=journal_dir, n=n, started=run.now(),
        stall_seconds=run.args.stall_seconds, clock=run.clock, abort=run.abort, now=run.now,
        stat=run.stat, attrs_of=run.attrs_of, opener=run.opener, writer=run.writer,
        rename=run.rename)
    for result in outcome.results:
        print(f"{result.row} {result.state} {result.dest}")
    tally = Counter(result.state for result in outcome.results)
    print(", ".join(f"{state}={count}" for state, count in sorted(tally.items())))
    return backup.exit_code(outcome)


def _backup_verify(run: cli_common._Run) -> int:
    """Execute `backup-verify`, write `backup-verified-<n>.csv`, and return its verification exit code."""
    roots = cli_common._require_archive_roots(run)

    def check(rows):
        """Return the archive root index, after every path is known to name one exact file (rule 23)."""
        n = backup_plan.archive_index(rows, roots)
        for row in rows:
            backup_plan.check_row_paths(row)
        return n

    rows, n = _manifest_rows(run, check)
    path = os.path.join(run.base, "out", f"backup-verified-{n}.csv")
    written = {paths.norm(path), paths.norm(path + ".tmp")}
    if any(paths.norm(name) in written for row in rows for name in (row.source, row.dest)):
        raise config.ConfigError("manifest", f"the verified list would replace a manifest file: {path}")
    items = backup_verify.verify_manifest(rows, stat=run.stat, attrs_of=run.attrs_of,
                                          opener=run.opener)
    backup_verify.write_verified(path, items)
    print(f"verified list written to {path}")
    return backup_verify.verify_exit_code(items)

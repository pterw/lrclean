"""CLI command handlers and output formatting for stage, undo, and purge."""

import os
import sys
from collections import Counter

from lrclean import (backup_plan, cli_common, config, mover_files, mover_gate, mover_journal, mover_list,
                   mover_purge, mover_seams, mover_stage, mover_undo, paths, reject_archive,
                   scan_state, store)

def _mover(command):
    """A refusal of the B2 mover gives its own code; any other `ValueError` (a list, a journal) is exit 2;
    an `OSError` (a rename, a remove, a journal append, the results file) is exit 6 and names the journal.
    An `--apply` run reserves the work folder first: contention or a failed reservation is exit 6, and a failed
    close is exit 6 only after a command that returned."""
    def guarded(run: cli_common._Run) -> int:
        """Run command under the work-folder reservation for an apply run, mapping errors to exit codes."""
        if not run.args.apply:
            return _command(run, command)
        try:
            reservation = mover_seams.reserve(run.base)
        except mover_seams.Busy as exc:
            return cli_common._fail(cli_common.HELD, _busy_stop(run, exc))
        except OSError as exc:
            return cli_common._fail(cli_common.HELD, _reserve_stop(run, exc))
        run = run._replace(seams=run.seams._replace(reservation=reservation))
        try:
            with reservation:
                return _command(run, command)
        except OSError as exc:
            return cli_common._fail(cli_common.HELD, _close_stop(run, exc))
    return guarded


def _command(run: cli_common._Run, command) -> int:
    """Run command, mapping ValueError to ConfigError and OSError to HELD with the journal text."""
    try:
        return command(run)
    except ValueError as exc:
        raise config.ConfigError(run.args.command, str(exc)) from exc
    except OSError as exc:
        return cli_common._fail(cli_common.HELD, _io_stop(run, exc))


def _busy_stop(run: cli_common._Run, exc: Exception) -> str:
    """Format the refusal when another mover holds the work folder."""
    return (f"{run.args.command} cannot start: {exc}; let the other mover finish and check the batch "
            "before trying again")


def _reserve_stop(run: cli_common._Run, exc: OSError) -> str:
    """Format the failure to establish the work-folder reservation, naming its cause."""
    return f"{run.args.command} cannot reserve its work folder ({paths.error_text(exc)}); nothing was done"


def _close_stop(run: cli_common._Run, exc: OSError) -> str:
    """Format the failure to close the work-folder reservation after the command ran."""
    return (f"{run.args.command} ran, but its work-folder reservation could not be closed "
            f"({paths.error_text(exc)}); "
            "the command's effects stand, so check the batch and the journal before trying again")


def _io_stop(run: cli_common._Run, exc: OSError) -> str:
    """Format the error message for an OSError, naming the active journal path if one exists."""
    head = f"{run.args.command} stopped on an error ({paths.error_text(exc)})"
    journal = next(iter(run.journals), None)
    if journal is None or not run.exists(paths.fs_path(journal)):
        return f"{head}: no journal was written and nothing moved"
    return f"{head}: the journal {journal} holds the state; the next undo or purge reads it"


def _open_journal(run: cli_common._Run, ctx, batch: str):
    """Open the batch's mover journal, record its path on run.journals, and return it."""
    journal = mover_journal.Journal(os.path.join(run.base, "work", "journal", f"mover-{batch}.jsonl"), ctx)
    run.journals.append(journal.path)
    return journal


def _mover_ctx(run: cli_common._Run, batch: str):
    """Build and return a mover Ctx for the given batch and configured photo root."""
    return mover_seams.new_ctx(run.seams, mover_seams.Folders(run.base, run.cfg.photo_root), run.base, batch)


def _read_bytes(run: cli_common._Run, path: str) -> bytes:
    """Read and return raw bytes from path via run.opener, raising ConfigError on OSError."""
    try:
        with run.opener(path) as handle:
            return handle.read()
    except OSError as exc:
        raise config.ConfigError(path, f"cannot be read ({paths.error_text(exc)})") from exc


_REASONS = {
    "archive_mismatch": "an archive copy (named) differs from the file, or is not on its own volume, so the row stays",
    "twin_mismatch": "the twin (named) differs from the file, or is not on its own volume, so the row stays",
    "no_archive_copy": "no verified archive copy at the path named: it is missing or differs from what "
                       "backup-verify recorded",
    "read_error": "a file of the row (named) could not be read, so the row stays",
    "staged_changed": "the staged file (named) is not the one that was staged",
    "staged_missing": "the staged file is gone",
    "changed": "the file (named) changed since the list was made",
    "missing": "the file (named) is not there",
    "placeholder": "the file (named) is an online-only placeholder with no content on this disk",
    "name_ambiguous": "the name differs from another file's only by case, so the file cannot be told apart",
    "shared_sidecar": "a sidecar of the row belongs to another row of the list too, so the row stays",
    "other_volume": "the staging folder is on another volume than the file, so it cannot be renamed there",
    "staging_exists": "a file is already at the staged path",
    "rename_failed": "a rename failed and the row's files were put back",
    "unplaced": "the journal cannot say where a file of the row is: the row stays for you to look at",
    "family_incomplete": "not every file of the row is staged, so the row stays",
    "outside_folders": "a path of the journal lies outside the photo and staging folders",
    "purged": "the row was purged and cannot be restored",
    "parent_link": "a folder on the path of the original is a link",
    "parent_missing": "the folder of the original is gone",
    "original_exists": "a file is already at the original path",
    "never_moved": "the stage step never ran: the file is at its original path and was never moved, "
                   "so there is nothing to restore",
}


def _reasons(results: list, overrides: dict | None = None) -> None:
    """One sentence per reason code that held, refused or skipped a row, once, in the order first seen."""
    reasons = {**_REASONS, **(overrides or {})}
    codes = dict.fromkeys(r.reason for r in results if r.state in ("held", "refused", "skipped") and r.reason)
    for code in codes:
        print(f"{code}: {reasons.get(code, 'see the journal')}")


def _show(results: list, renames: dict | None = None, overrides: dict | None = None) -> None:
    """One line per row; the files of a row where it was (or would be) staged or restored, or is held on them.
    `renames` (an undo dry run): the staged path of each (row, original), shown as `<staged> -> <original>`."""
    for result in results:
        print(f"{result.index} {result.state} {result.source}" + (f" {result.reason}" if result.reason else ""))
        if result.state in ("would_stage", "staged", "would_restore", "restored", "held"):
            for path in result.files:
                print(f"    {renames[result.index, path]} -> {path}" if renames and result.state == "would_restore"
                      else f"    {path}")
    tally = Counter(result.state for result in results)
    print(", ".join(f"{state}={count}" for state, count in sorted(tally.items())) or "no rows")
    _reasons(results, overrides)


def _held(results: list, results_name: str | None = None) -> int:
    """`results_name`: the results file this run wrote (`out/<op>-<batch>.csv`), named last when rows are held."""
    count = sum(result.state in ("held", "refused") for result in results)
    if count:
        print(f"{count} row(s) held or refused: their files stayed where they are; the reasons are listed above",
              file=sys.stderr)
        if results_name:
            print(f"read {results_name} for each row; held rows stay where they are", file=sys.stderr)
    return cli_common.HELD if count else cli_common.OK


def _write_results(run: cli_common._Run, op: str, batch: str, ctx, journal) -> None:
    """Write the results file and say which batch, journal and results file the run left."""
    path = os.path.join(run.base, "out", f"{op}-{batch}.csv")
    mover_journal.write_results(path, op, mover_journal.read_journal(journal.path, ctx), ctx)
    _finished(batch, journal, path)


def _finished(batch: str, journal, results_path: str | None, *, file=None) -> None:
    """Print the batch name and any journal or results path to file (stdout by default)."""
    print(f"batch {batch}", file=file)
    if journal is not None:
        print(f"journal {journal.path}", file=file)
    if results_path:
        print(f"results {results_path}", file=file)


def _with_stall_notice(ctx: mover_seams.Ctx, journal, apply: bool) -> mover_seams.Ctx:
    """Name the batch and any journal before abort, using only facts already in hand."""
    def abort(code):
        """Print batch and journal notice to stderr before calling ctx.seams.abort."""
        _finished(ctx.batch, journal if apply else None, None, file=sys.stderr)
        ctx.seams.abort(code)

    return ctx._replace(seams=ctx.seams._replace(abort=abort))


def _load_journal(run: cli_common._Run):
    """Validate the batch name, read its journal with a start line, and return (ctx, journal, entries)."""
    batch = run.args.batch
    if not mover_files.valid_batch(batch):
        raise config.ConfigError("batch", f"not a batch name (YYYYMMDDTHHMMSSZ): {batch}")
    ctx = _mover_ctx(run, batch)
    journal = _open_journal(run, ctx, batch)
    try:
        lines = mover_journal.read_journal(journal.path, ctx)
    except OSError as exc:
        raise config.ConfigError(journal.path, f"the journal cannot be read ({paths.error_text(exc)})") from exc
    if not any(line["event"] == "start" for line in lines):
        raise config.ConfigError(journal.path, "the journal has no start line")
    return ctx, journal, mover_journal.entries(lines)


def _refusals_phase1(run: cli_common._Run, op: str, roots: list[str], sources: list, approval) -> None:
    """Gather phase 1 mover gate facts (requiring no database) and raise the first Refusal, if any."""
    facts = mover_gate.gather_phase1(
        run.cfg, roots, run.base, run.stat, run.processes, sources,
        op=op, filesystem_of=run.filesystem_of or mover_files.filesystem_of,
    )
    cli_common._refuse(mover_gate.first_refusal(op, facts, approval))


def _refusals_phase2(run: cli_common._Run, op: str, ctx, list_sha256: str | None = None,
                     listing=mover_list.REJECTS) -> None:
    """Gather phase 2 mover gate facts (requiring the work database) and raise the first Refusal, if any."""
    stale = scan_state.stale_catalogs(run.conn, stat=run.stat)
    coverage = scan_state.coverage_now(
        run.conn, catalog_roots=run.cfg.catalog_roots,
        excluded_catalogs=run.cfg.excluded_catalogs,
        own_dir=run.base, exclude=cli_common._exclude(run), stale=stale,
        scandir=run.scandir, stat=run.stat,
    )
    facts = mover_gate.gather_phase2(op, cfg=run.cfg, ctx=ctx, conn=run.conn, stale=stale,
                                     coverage=coverage, list_sha256=list_sha256, listing=listing)
    cli_common._refuse(mover_gate.first_refusal(op, facts, None))


def _prepare_stage_selection(run: cli_common._Run) -> tuple[mover_list.ListKind, str, list[str], frozenset[str], list]:
    """Read, approve, and select rows from the removal list; return `(listing, computed, roots, shared, chosen)`."""
    args = run.args
    listing = mover_list.check_list_path(args.list, run.base)
    data = _read_bytes(run, os.path.join(run.base, "out", listing.name))
    computed = mover_list.list_sha256(data)
    cli_common._refuse(mover_gate.list_approved(computed, args.approved_sha256))
    roots = cli_common._require_archive_roots(run)
    rows = mover_list.read_list(data, len(roots), listing.kind)
    shared = frozenset(paths.norm(path) for path in mover_list.shared_sidecars(rows).values())
    try:
        chosen = mover_list.select(rows, args.only or [])
    except mover_list.ListError as exc:
        raise mover_list.ListError(f"{exc}; a row is named by its source as written in the list (the full path)") \
            from exc
    return listing, computed, roots, shared, chosen


def _stopped_placement(row_index: int, lines: list[dict], ctx) -> tuple[list[str], list[str]]:
    """Inspect endpoint files for a rollback-halted row; return `(observed_staged, uncertain)`."""
    observed_staged, uncertain = [], []
    for entry in mover_journal.entries(lines):
        if entry.row != row_index or entry.state not in ("open_restore", "open_stage", "staged"):
            continue
        if entry.state in ("open_restore", "open_stage"):
            where = mover_journal.place(entry, ctx)
            if (entry.state, where) in (("open_restore", "not_done"), ("open_stage", "done")):
                observed_staged.append(entry.staged)
            elif (entry.state, where) not in (("open_restore", "done"), ("open_stage", "not_done")):
                uncertain.append(entry.staged)
        else:
            orig = mover_journal._exists(ctx, entry.original)
            staged = mover_journal._exists(ctx, entry.staged)
            if (orig, staged) == (False, True):
                observed_staged.append(entry.staged)
            elif (orig, staged) != (True, False):
                uncertain.append(entry.staged)
    return observed_staged, uncertain


def _show_stopped_stage(run: cli_common._Run, outcome, batch: str, ctx, journal) -> int:
    """Report a rollback-halted stage run truthfully with observed staged paths or uncertainty, and return HELD."""
    try:
        lines = mover_journal.read_journal(journal.path, ctx)
    except (OSError, ValueError):
        lines = None
    halted = outcome.results[-1]
    if lines is None:
        observed_staged, confirmed_staged = [], False
    else:
        observed_staged, uncertain = _stopped_placement(halted.index, lines, ctx)
        confirmed_staged = bool(observed_staged and not uncertain)
    display = [*outcome.results[:-1],
               halted._replace(reason="rollback_failed",
                               files=tuple(observed_staged) if confirmed_staged else ())]
    detail = ("a rename failed and rolling back the row failed; file(s) remain in staging "
              "(observed path presence only, see the journal)"
              if confirmed_staged else
              "a rename failed and rolling back the row failed; placement is uncertain (see the journal)")
    _show(display, overrides={"rollback_failed": detail})
    if confirmed_staged:
        print(f"stage stopped: rollback failed; file(s) observed in staging (presence only): "
              f"{', '.join(observed_staged)}; read {journal.path}", file=sys.stderr)
    else:
        print(f"stage stopped: rollback failed; file placement is uncertain; read {journal.path}", file=sys.stderr)
    results_path = os.path.join(run.base, "out", f"stage-{batch}.csv")
    wrote_results = False
    if lines is not None:
        try:
            mover_journal.write_results(results_path, "stage", lines, ctx)
            wrote_results = True
        except OSError as exc:
            print(f"stage stopped: results file could not be written ({paths.error_text(exc)}); "
                  f"read {journal.path}", file=sys.stderr)
    _finished(batch, journal, results_path if wrote_results else None)
    if wrote_results:
        print(f"results written to out/stage-{batch}.csv", file=sys.stderr)
    return cli_common.HELD


def _stage(run: cli_common._Run) -> int:
    """Execute or dry-run the stage subcommand for an approved removal list and return an exit code."""
    args = run.args
    listing, computed, roots, shared, chosen = _prepare_stage_selection(run)
    batch = mover_files.batch_name(run.now())
    ctx = _mover_ctx(run, batch)
    _refusals_phase1(run, "stage", roots, [row.source for row in chosen], None)
    with cli_common.database(run, "read") as run:
        _refusals_phase2(run, "stage", ctx, computed, listing)
        try:
            evidence = reject_archive.load_evidence(os.path.join(run.base, "out"), roots, exists=run.exists,
                                                    stat=run.stat)
        except backup_plan.ManifestError as exc:
            raise config.ConfigError("out", str(exc)) from exc
        start = {"list_sha256": computed, "approved_sha256": mover_list.approved_sha(args.approved_sha256),
                 "scans": [["catalogs", s["id"]] for s in store.latest_scans(run.conn, "catalogs")]}
        journal = _open_journal(run, ctx, batch)
        ctx = _with_stall_notice(ctx, journal, args.apply)
        outcome = mover_stage.run_stage(chosen, evidence=evidence, ctx=ctx, journal=journal, start=start,
                                        stall_seconds=args.stall_seconds, apply=args.apply, shared_paths=shared)
        print(f"SHA-256 of the list: {computed}")
        if outcome.stalled:
            _show(outcome.results)
            return cli_common.STALLED
        if outcome.stopped and args.apply:
            return _show_stopped_stage(run, outcome, batch, ctx, journal)
        _show(outcome.results)
        if args.apply:
            _write_results(run, "stage", batch, ctx, journal)
        else:
            print("dry run: nothing was changed; --apply would stage the rows marked would_stage."
                  " File contents are hashed only with --apply, so --apply can still hold a row marked would_stage")
        return _held(outcome.results, f"out/stage-{batch}.csv" if args.apply else None)


def _undo(run: cli_common._Run) -> int:
    """Execute or dry-run the undo subcommand for a batch journal and return an exit code."""
    ctx, journal, entries = _load_journal(run)
    apply = run.args.apply
    results = _say_never_moved(mover_undo.run_undo(entries, ctx=ctx, journal=journal, start={}, apply=apply),
                               entries, ctx)
    _show(results, _staged_map(entries))
    todo = any(result.state in ("would_restore", "restored") for result in results)
    if not todo and not any(_is_staged(ctx, entry.staged) for entry in entries):
        print(f"nothing to undo: no file of batch {run.args.batch} is staged any more")
    if apply:
        _finished(run.args.batch, journal, None)
    elif todo:
        print("dry run: nothing was changed; --apply would restore the rows marked would_restore")
    return _held(results)


def _staged_map(entries) -> dict[tuple[int, str], str]:
    """Map each (row, original) pair in entries to its staged path."""
    return {(entry.row, entry.original): entry.staged for entry in entries}


def _held_at_staged(results: list, looked: list) -> list:
    """Output only: for a `family_incomplete` held purge row whose implicated file is confirmed in staging,
    show its staged path under the row while keeping the row's original name."""
    staged = _staged_map([*mover_purge.purge_set(looked),
                          *(entry for entry, look in looked if (entry.state, look) in mover_purge.OPEN_IN_STAGING)])
    return [result._replace(files=tuple(staged.get((result.index, path), path) for path in result.files))
            if result.state == "held" and result.reason == "family_incomplete" else result
            for result in results]


def _say_never_moved(results: list, entries: list, ctx) -> list:
    """A skipped row with an open stage step that looking places at the original path never moved: say so.
    Output only: the row's state and the files are the undo's own."""
    opened = {result.index for result in results if result.state == "skipped"}
    never = {entry.row for entry in entries if entry.row in opened and entry.state == "open_stage"
             and mover_journal.place(entry, ctx) == "not_done"}
    return [result._replace(reason="never_moved") if result.index in never else result for result in results]


def _purge(run: cli_common._Run) -> int:
    """Execute or dry-run the purge subcommand for an approved purge set and return an exit code."""
    args = run.args
    ctx, journal, entries = _load_journal(run)
    roots = cli_common._require_archive_roots(run)
    looked = mover_purge.look_all(entries, ctx)  # one look per entry: the digest, the set and the run share it
    computed = mover_purge.purge_sha256(looked)
    approval = mover_gate.purge_approved(computed, args.approved_sha256) if args.apply else None
    _refusals_phase1(run, "purge", roots, [entry.original for entry in entries], approval)
    with cli_common.database(run, "read") as run:
        _refusals_phase2(run, "purge", ctx)
        ctx = _with_stall_notice(ctx, journal, args.apply)
        results = mover_purge.run_purge(looked, roots=roots, ctx=ctx, journal=journal,
                                        start={"purge_sha256": computed}, stall_seconds=args.stall_seconds,
                                        apply=args.apply)
        print(f"SHA-256 of the purge set: {computed}")
        _show(_held_at_staged(results, looked))
        if any((entry.state, look) in mover_purge.OPEN_IN_STAGING for entry, look in looked):
            print("an open stage or restore step remains in staging; run undo to check or restore it, "
                  "or inspect the journal")
        if ctx.stop.is_set():
            return cli_common.STALLED
        if not results:
            _nothing_to_purge(args.batch, looked)
        if args.apply:
            _write_results(run, "purge", args.batch, ctx, journal)
        elif results:
            _show_purge_set(mover_purge.purge_set(looked), results)
        return _held(results)


def _nothing_to_purge(batch: str, looked: list) -> None:
    """Print why no files in batch remain to be purged."""
    # an open stage step (no `end`) that is done or unplaced is a result, so here it was never carried out
    if any(entry.state == "open_stage" for entry, _ in looked):
        print(f"nothing to purge: the stage step of batch {batch} was never carried out; the file is at its "
              "original path (nothing to purge, nothing to undo)")
    else:
        print(f"nothing to purge: no file of batch {batch} is staged any more")


def _is_staged(ctx, path: str) -> bool:
    """Return True if path currently exists on disk according to ctx.seams.stat."""
    try:
        ctx.seams.stat(paths.fs_path(path))
    except OSError:
        return False
    return True


def _show_purge_set(files: list, results: list) -> None:
    """What `purge --apply` would delete: the files of the would_purge rows with their bytes and the total they
    free; the files of held rows apart, under their row and reason (they stay, but the SHA-256 covers them)."""
    by_row = {result.index: result for result in results}
    free = [entry for entry in files if by_row[entry.row].state == "would_purge"]
    print("files that --apply would delete:")
    for entry in free:
        print(f"    {entry.staged} {entry.bytes} bytes")
    print(f"total {sum(entry.bytes for entry in free)} bytes would be freed")
    held = [entry for entry in files if by_row[entry.row].state != "would_purge"]
    last = None
    for entry in held:
        if entry.row != last:
            print(f"held, not deleted: row {entry.row} {by_row[entry.row].reason}")
            last = entry.row
        print(f"    {entry.staged} {entry.bytes} bytes")
    if held:
        print("the SHA-256 above covers the whole purge set: every staged file listed, held rows' files included")
    print("dry run: nothing was changed; --apply with this SHA-256 would purge the rows marked would_purge."
          " File contents are hashed only with --apply, so --apply can still hold a row marked would_purge")

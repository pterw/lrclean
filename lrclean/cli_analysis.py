"""CLI command handlers for analysis, reporting, rejects, and unrecorded copies."""

import os
from typing import Any, NamedTuple

from lrclean import (backup_plan, backups, catalogs, classify, cli_common, copies, copy_out,
                     hashing, inventory, mover_gate, mover_list, paths, reject_archive, reject_out,
                     reject_twin, rejects, report, report_build, scan_state)


def _scan_roots(run: cli_common._Run) -> list[str]:
    """Return the combined `library_roots` and `backup_roots` list in walk order."""
    return [*run.cfg["library_roots"], *run.cfg["backup_roots"]]


def _catalogs(run: cli_common._Run) -> int:
    """Execute the `catalogs` subcommand to snapshot and index catalogs, returning `OK`."""
    cli_common._refuse(mover_gate.link_refusal(run.base, run.seams.is_link, run.seams.listdir))
    names = run.processes()
    if any(name.startswith("lightroom") for name in names):
        raise catalogs.LightroomRunning("Lightroom is running: refusing to copy a catalog")
    with cli_common.database(run, "create") as run:
        ids = catalogs.scan_catalogs(
            run.conn, catalog_roots=run.cfg["catalog_roots"], own_dir=run.base,
            exclude=cli_common._exclude(run), work_dir=os.path.join(run.base, "work"),
            live_catalog=run.cfg["live_catalog"], old_states=run.cfg["old_states"],
            processes=run.processes, now=run.now)
        latest = scan_state.latest_catalogs(run.conn)
        bad = sum(1 for c in latest if c["status"] in ("unreadable", "partial"))
        print(f"catalogs stored: {len(ids)} ({bad} unreadable or partial)")
        this_run = set(ids)  # a catalog stored unreadable by an earlier run is not printed again
        for row in latest:
            if row["id"] in this_run and row["status"] == "unreadable":
                print(f"unreadable: {row['source_path']}: {row['reason']}")
        return cli_common.OK


def _inventory(run: cli_common._Run) -> int:
    """Execute the `inventory` subcommand across library and backup roots, returning `OK`."""
    try:
        ids = inventory.scan_files(
            run.conn, _scan_roots(run), catalog_roots=run.cfg["catalog_roots"],
            exclude=cli_common._exclude(run), own_dir=run.base, now=run.now, attrs_of=run.attrs_of,
            scandir=run.scandir)
    except inventory.NoCatalogScan as exc:
        raise cli_common.StepMissing(f"run catalogs first: {exc}") from exc
    except ValueError as exc:
        raise cli_common.ConfigError("library_roots, backup_roots", str(exc)) from exc
    print(f"files scans stored: {len(ids)}")
    for line in cli_common._partial_lines(run, _scan_roots(run)):
        print(line)
    return cli_common.OK


def _hash(run: cli_common._Run) -> int:
    """Execute the `hash` subcommand for library and backup files, returning `OK`."""
    _, missing = scan_state.library_scan_ids(run.conn, run.cfg["library_roots"])
    if missing:
        raise cli_common.StepMissing(missing)
    counts = hashing.hash_files(
        run.conn, library_roots=run.cfg["library_roots"],
        backup_roots=run.cfg["backup_roots"], stat=run.stat, now=run.now)
    print(", ".join(f"{name}={n}" for name, n in counts.items()))
    return cli_common.OK


def _verify(run: cli_common._Run) -> int:
    """Execute the `verify` subcommand for raw files under `run.args.folder`, returning `OK`."""
    _, missing = scan_state.library_scan_ids(run.conn, run.cfg["library_roots"])
    if missing:
        raise cli_common.StepMissing(missing)
    bad = scan_state.scan_without_device(run.conn, _scan_roots(run))
    if bad:
        raise cli_common.StepMissing(scan_state.NO_DEVICE.format(root=bad))
    folder = os.path.abspath(run.args.folder)
    try:
        counts = backups.verify(
            run.conn, folder, library_roots=run.cfg["library_roots"],
            backup_roots=run.cfg["backup_roots"], stat=run.stat, now=run.now)
    except backups.NoRawUnder as exc:
        related = [root for root in run.cfg["library_roots"]
                   if backup_plan.is_inside(folder, root) or backup_plan.is_inside(root, folder)]
        partial = cli_common._partial_lines(run, related)
        if partial:
            why = f"verify stopped: no raw file under {folder} is in the latest files scans."
            raise cli_common.StepMissing("\n".join([why, *partial])) from exc
        raise cli_common.StepMissing(f"run inventory first: no raw file under {folder} is in the latest files scans") from exc
    print(", ".join(f"{name}={n}" for name, n in counts.items()))
    return cli_common.OK


def _old_report_note(base: str) -> str:
    """Return a warning note if an existing `out/summary.md` predates a failed freshness check, else `''`."""
    summary = os.path.join(base, "out", "summary.md")
    if not os.path.exists(summary):
        return ""
    generated = report.read_generated(summary)
    when = f"Generated: {generated}" if generated else "it carries no generation time"
    return f"\nthe report in {os.path.dirname(summary)} is older than the latest scans and must not be acted on ({when})"


def _report(run: cli_common._Run) -> int:
    """Execute the `report` subcommand, write all 11 report sections to `out/`, and return `OK`."""
    cfg = run.cfg
    config = report_build.ReportConfig(
        library_roots=cfg["library_roots"],
        backup_roots=cfg["backup_roots"],
        catalog_roots=cfg["catalog_roots"],
        photo_root=cfg["photo_root"],
        group_depth=cfg["group_depth"],
        exclude=cfg["exclude"],
        own_dir=run.base,
        live_catalog=cfg["live_catalog"],
        old_states=cfg["old_states"],
        excluded_catalogs=cfg["excluded_catalogs"],
    )
    try:
        result = report_build.build_report(
            run.conn, config, stat=run.stat, exists=run.exists, scandir=run.scandir, now=run.now,
        )
    except report_build.ReportNotFresh as exc:
        message = f"{exc}{_old_report_note(run.base)}" if exc.note_old_report else str(exc)
        raise cli_common.StepMissing(message) from exc
    out_dir = os.path.join(run.base, "out")
    report.write_report(out_dir, result.sections, result.coverage, result.limits)
    print(f"report written to {out_dir}")
    return cli_common.OK


def _old_rejects_note(base: str, name: str) -> str:
    """Return a warning note if an existing `out/<name>` summary predates a `StepMissing` refusal, else `''`."""
    summary = os.path.join(base, "out", name)
    if not os.path.exists(summary):
        return ""
    generated = report.read_generated(summary)
    when = f"Generated: {generated}" if generated else "it carries no generation time"
    return (f"\nthe reports in {os.path.dirname(summary)} are older than the latest scans and must not be "
            f"acted on (out/{name}; {when})")


class _Prologue(NamedTuple):
    roots: list
    views: list
    cov: classify.Coverage
    evidence: Any
    out_dir: str
    summary: reject_out.SummaryInput


def _prologue_config(run: cli_common._Run) -> list[str]:
    """Validate archive_roots and excluded live_catalog before opening the work database."""
    cfg = run.cfg
    roots = cli_common._require_archive_roots(run)
    if len(roots) < 2:
        raise cli_common.ConfigError("archive_roots", "archive_roots must name at least two roots")
    live = cfg["live_catalog"]
    if live is not None and paths.norm(live) in {paths.norm(p) for p in cfg["excluded_catalogs"]}:
        raise cli_common.ConfigError("excluded_catalogs", "the live catalog is excluded and could keep nothing")
    return roots


def _prologue(run: cli_common._Run, roots: list[str]) -> _Prologue:
    """What `rejects` and `copies` read before they decide: the latest `catalogs` scans once (both summaries
    name that read), the views, the freshness checks, the coverage and the archive evidence."""
    cfg = run.cfg
    live = cfg["live_catalog"]
    scans = scan_state.catalog_scans(run.conn)
    views = rejects.latest_views(run.conn, excluded_catalogs=cfg["excluded_catalogs"])
    bad = catalogs.unmatched_entry(live, cfg["old_states"], [v.source for v in views])
    if bad:
        raise cli_common.StepMissing(bad)
    stale = scan_state.stale_catalogs(run.conn, stat=run.stat)
    expected = {paths.norm(v.source): catalogs.role_of(v.source, live, cfg["old_states"])
                for v in views}
    gone, non_dir = classify.absent_catalog_roots(cfg["catalog_roots"], stat=run.stat)
    live_kind = classify.stale_causes(
        run.conn, [live] if live is not None else (),
        catalog_roots=cfg["catalog_roots"], gone_roots=gone, non_dir_roots=non_dir,
    ).get(paths.norm(live) if live is not None else "", "catalog_changed")
    try:
        rejects.check_fresh(views, live_catalog=live, stale=stale, expected_roles=expected,
                            live_stale_kind=live_kind)
    except rejects.StaleFlags as exc:
        raise cli_common.StepMissing(str(exc)) from exc
    unseen, unlisted = scan_state.unseen_catalogs(
        run.conn, catalog_roots=cfg["catalog_roots"], own_dir=run.base,
        exclude=cli_common._exclude(run), scandir=run.scandir,
    )
    cov = scan_state.coverage_of(
        run.conn, catalog_roots=cfg["catalog_roots"], excluded_catalogs=cfg["excluded_catalogs"],
        stale=stale, unseen=unseen, unlisted=unlisted, stat=run.stat,
    )
    out_dir = os.path.join(run.base, "out")
    try:
        evidence = reject_archive.load_evidence(out_dir, roots, exists=run.exists, stat=run.stat)
    except backup_plan.ManifestError as exc:
        raise cli_common.ConfigError("out", str(exc)) from exc
    return _Prologue(roots, views, cov, evidence, out_dir,
                     reject_out.SummaryInput(run.now(), scans, views, cov.limiting))


def _rejects_run(run: cli_common._Run) -> int:
    """Execute the `rejects` subcommand, write reject outputs to `out/`, and return `OK`."""
    roots = _prologue_config(run)
    with cli_common.database(run, "read") as run:
        pro = _prologue(run, roots)
        files_sidecars = {r["path_norm"]: r["path_orig"]
                          for r in classify.inventoried_files(run.conn, run.cfg["library_roots"])
                          if r["ext"] in paths.SIDECAR_EXTS}
        found = rejects.decide(pro.views, pro.evidence, coverage_complete=pro.cov.complete, stat=run.stat,
                               attrs_of=run.attrs_of,
                               hashes=reject_twin.load_hashes(run.conn, run.cfg["library_roots"]),
                               files_sidecars=files_sidecars)
        reject_out.write_outputs(pro.out_dir, found, roots=len(pro.roots), summary=pro.summary)
        print(f"reject check written to {pro.out_dir}: {len(found)} rejects")
        return cli_common.OK


def _unhashed(conn, files, hashes, photo_root: str) -> int:
    """Photos under `photo_root` that `hash` has not covered (RC-150): no valid sample, or a member of a
    (size, sample) group of two or more with no counted full hash. Placeholders are not counted."""
    rows = {h["file_id"]: h for h in conn.execute('SELECT file_id, file_index, size, mtime_ns, sample FROM "hash"')}
    groups: dict[tuple, set] = {}
    missing = set()
    for r in files:
        if (r["ext"] not in paths.PHOTO_EXTS or r["placeholder"]
                or not backup_plan.is_inside(r["path_orig"], photo_root, below_only=True)):
            continue
        h = rows.get(r["id"])
        if h and h["sample"] and hashing.stored_hash_matches_file(
                (h["size"], h["mtime_ns"], h["file_index"]), (r["size"], r["mtime_ns"], r["file_index"])):
            groups.setdefault((r["size"], h["sample"]), set()).add(r["path_norm"])
        else:
            missing.add(r["path_norm"])
    grouped = {pn for members in groups.values() if len(members) > 1 for pn in members}
    return len(missing | (grouped - hashes.by_path.keys()))


def _copies_run(run: cli_common._Run) -> int:
    """Execute the `copies` subcommand, write unrecorded-copy outputs to `out/`, and return `OK`."""
    roots = _prologue_config(run)
    with cli_common.database(run, "read") as run:
        pro = _prologue(run, roots)
        cfg = run.cfg
        try:
            purged = copies.read_purged(pro.out_dir)
        except copies.PurgeResultError as exc:
            raise cli_common.ConfigError("out", str(exc)) from exc
        files = classify.inventoried_files(run.conn, cfg["library_roots"])
        hashes = reject_twin.load_hashes(run.conn, cfg["library_roots"])
        try:
            built = copies.build(files, pro.views, pro.evidence, hashes, purged,
                                 photo_root=cfg["photo_root"], coverage=pro.cov, stat=run.stat, attrs_of=run.attrs_of)
        except copies.Incomplete as exc:
            raise cli_common.StepMissing(str(exc)) from exc
        unhashed = _unhashed(run.conn, files, hashes, cfg["photo_root"])
        list_path = copy_out.write_outputs(pro.out_dir, built, roots=len(pro.roots), summary=pro.summary,
                                           unhashed=unhashed)[0]
        print(f"copies written to {pro.out_dir}: {len(built.rows)} rows")
        with open(list_path, "rb") as handle:
            print(f"SHA-256 of the list: {mover_list.list_sha256(handle.read())}")
        if unhashed:
            print(copy_out.unhashed_line(unhashed))
        return cli_common.OK


def _with_old_note(command, summary: str):
    """Run `command`; a refusal for stale or incomplete evidence (exit 4) says the reports of `summary`'s run
    must not be acted on. A configuration refusal (exit 2) says nothing of them."""
    def noted(run: cli_common._Run) -> int:
        note = _old_rejects_note(run.base, summary)
        try:
            return command(run)
        except cli_common.StepMissing as exc:
            raise cli_common.StepMissing(f"{exc}{note}") from exc
    return noted

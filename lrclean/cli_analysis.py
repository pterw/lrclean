"""CLI command handlers for analysis, reporting, rejects, and unrecorded copies."""

import os
from typing import Any, NamedTuple

from lrclean import (backup_plan, backups, catalog_views, catalogs, classify, cli_common, copies,
                   copy_out, file_views, hashing, inventory, mover_gate, mover_list, paths,
                   reject_archive, reject_out, reject_twin, rejects, report, store, verdict_views)

AS_STORED = "; describes the scans as stored: a file deleted, changed or excluded since is not read again (run inventory and hash again)"

LIMITS = {
    1: "counts every recorded file type, whatever its extension" + AS_STORED,
    2: "photo and sidecar records only; other recorded types were not checked" + AS_STORED,
    3: "only library files with a readable, complete catalog and scan coverage can be safe; "
       "its rows are checked again when the report is written",
    4: "files whose verdict needs a person to look",
    5: "only complete backup roots can hold a copy; roots not read are listed in section 11" + AS_STORED,
    6: "library photo files on complete roots only" + AS_STORED,
    7: "library photo files on complete roots only; a catalog that could not be read may record them"
       + AS_STORED,
    8: "photo and sidecar records of the live catalog only; other recorded types were not checked"
       + AS_STORED,
    9: "library roots whose latest files scan is complete" + AS_STORED,
    10: "library photo files outside the photo root" + AS_STORED,
    11: "roots, folders, files and catalogs the scans could not read",
}


def _scan_roots(run: cli_common._Run) -> list[str]:
    """Return the combined `library_roots` and `backup_roots` list in walk order."""
    return [*run.cfg["library_roots"], *run.cfg["backup_roots"]]


def _library_scan_ids(conn, library_roots: list[str]) -> list[int]:
    """Return latest `files` scan IDs for `library_roots`, raising `StepMissing` if any root was not scanned."""
    latest = {paths.norm(s["root"]): s["id"] for s in store.latest_scans(conn, "files")}
    ids = []
    for root in library_roots:
        if paths.norm(root) not in latest:
            raise cli_common.StepMissing(f"run inventory first: no files scan for {root}")
        ids.append(latest[paths.norm(root)])
    return ids


def _catalogs(run: cli_common._Run) -> int:
    """Execute the `catalogs` subcommand to snapshot and index catalogs, returning `OK`."""
    cli_common._refuse(mover_gate.link_refusal(run.base, run.seams.is_link, run.seams.listdir))
    names = run.processes()
    if any(name.startswith("lightroom") for name in names):
        raise catalogs.LightroomRunning("Lightroom is running: refusing to copy a catalog")
    ids = catalogs.scan_catalogs(
        run.conn, catalog_roots=run.cfg["catalog_roots"], own_dir=run.base,
        exclude=cli_common._exclude(run), work_dir=os.path.join(run.base, "work"),
        live_catalog=run.cfg["live_catalog"], old_states=run.cfg["old_states"],
        processes=run.processes, now=run.now)
    latest = cli_common._latest_catalogs(run.conn)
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
    _library_scan_ids(run.conn, run.cfg["library_roots"])
    counts = hashing.hash_files(
        run.conn, library_roots=run.cfg["library_roots"],
        backup_roots=run.cfg["backup_roots"], stat=run.stat, now=run.now)
    print(", ".join(f"{name}={n}" for name, n in counts.items()))
    return cli_common.OK


def _verify(run: cli_common._Run) -> int:
    """Execute the `verify` subcommand for raw files under `run.args.folder`, returning `OK`."""
    _library_scan_ids(run.conn, run.cfg["library_roots"])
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


def _check_fresh(run: cli_common._Run) -> None:
    """Verify inventory freshness against catalog scans and configured role entries, raising `StepMissing` if stale."""
    file_ids = _library_scan_ids(run.conn, run.cfg["library_roots"])
    wanted = {paths.norm(r) for r in run.cfg["catalog_roots"]}
    catalog_ids = [s["id"] for s in store.latest_scans(run.conn, "catalogs")
                   if paths.norm(s["root"]) in wanted]
    try:
        if file_ids and catalog_ids and max(catalog_ids) > min(file_ids):
            raise cli_common.StepMissing("run inventory again: the catalogs were scanned after the files")
        _check_one_inventory(run)
        bad = catalogs.unmatched_entry(
            run.cfg["live_catalog"], run.cfg["old_states"],
            [c["source_path"] for c in cli_common._latest_catalogs(run.conn)],
        )
        if bad:
            raise cli_common.StepMissing(bad)
    except cli_common.StepMissing as exc:
        raise cli_common.StepMissing(f"{exc}{_old_report_note(run.base)}") from exc


def _check_one_inventory(run: cli_common._Run) -> None:
    """The latest files scans, in walk order, come from one inventory run: their ids only grow."""
    latest = {paths.norm(s["root"]): s["id"] for s in store.latest_scans(run.conn, "files")}
    seen = 0
    for root in _scan_roots(run):
        scan_id = latest.get(paths.norm(root))
        if scan_id is None:
            continue
        if scan_id < seen:
            raise cli_common.StepMissing(f"run inventory again: {root} was last scanned by an earlier inventory run")
        seen = scan_id


def _old_report_note(base: str) -> str:
    """Return a warning note if an existing `out/summary.md` predates a failed freshness check, else `''`."""
    summary = os.path.join(base, "out", "summary.md")
    if not os.path.exists(summary):
        return ""
    generated = report.read_generated(summary)
    when = f"Generated: {generated}" if generated else "it carries no generation time"
    return f"\nthe report in {os.path.dirname(summary)} is older than the latest scans and must not be acted on ({when})"


def _catalog_scans(conn) -> list[dict]:
    """Return summary dicts for the latest `catalogs` scans."""
    return [{"kind": "catalogs", "id": s["id"], "root": s["root"], "status": s["status"],
             "finished": s["finished"]} for s in store.latest_scans(conn, "catalogs")]


def _coverage(run: cli_common._Run, stale: list[str], cov: classify.Coverage) -> dict:
    """Assemble and return the report coverage metadata dict for roots, catalogs, limiting causes, and scans."""
    cfg = run.cfg
    skip = {paths.norm(p) for p in cfg["excluded_catalogs"]}
    stale_set = set(stale)
    cats = []
    for cat in cli_common._latest_catalogs(run.conn):
        counted = paths.norm(cat["source_path"]) not in skip
        limits = counted and (cat["status"] in ("unreadable", "partial")
                              or cat["source_path"] in stale_set)
        cats.append({"catalog": cat["source_path"], "status": cat["status"],
                     "reason": cat["reason"] or "", "limits_coverage": limits})
    roots = [{"root": s.root, "status": s.status}
             for s in classify.root_states(run.conn, _scan_roots(run))]
    wanted = {paths.norm(r) for r in _scan_roots(run)}
    scans = _catalog_scans(run.conn) + [
        {"kind": "files", "id": s["id"], "root": s["root"], "status": s["status"],
         "finished": s["finished"]}
        for s in store.latest_scans(run.conn, "files") if paths.norm(s["root"]) in wanted
    ]
    return {"roots": roots, "catalogs": cats, "limiting": cov.limiting,
            "generated": run.now(), "scans": scans}


def _report(run: cli_common._Run) -> int:
    """Execute the `report` subcommand, write all 11 report sections to `out/`, and return `OK`."""
    _check_fresh(run)
    cfg, conn = run.cfg, run.conn
    stale = cli_common._stale_catalogs(run)
    unseen, unlisted = cli_common._unseen_catalogs(run)
    cov = cli_common._coverage_of(run, stale, unseen, unlisted)
    coverage = _coverage(run, stale, cov)
    library, backup = cfg["library_roots"], cfg["backup_roots"]
    excluded = cfg["excluded_catalogs"]
    verdicts = classify.verdicts(
        conn, library_roots=library, excluded_catalogs=excluded, coverage=cov, stat=run.stat)
    sections = {
        1: catalog_views.catalog_inventory_rows(conn, excluded_catalogs=excluded),
        2: catalog_views.shoot_catalog_rows(
            conn, library_roots=library, backup_roots=backup, excluded_catalogs=excluded,
            exists=run.exists),
        3: verdict_views.safe_candidate_rows(verdicts),
        4: verdict_views.needs_eye_rows(verdicts),
        5: backups.external_copy_rows(
            conn, photo_root=cfg["photo_root"], group_depth=cfg["group_depth"],
            library_roots=library, backup_roots=backup),
        6: file_views.pair_rows(conn, library_roots=library, excluded_catalogs=excluded,
                                coverage_complete=cov.complete),
        7: verdict_views.large_unreferenced_rows(verdicts, coverage_complete=cov.complete),
        8: catalog_views.missing_rows(
            conn, live_catalog=cfg["live_catalog"], library_roots=library,
            backup_roots=backup, drive_exists=run.exists),
        9: file_views.container_rows(conn, library_roots=library, coverage_complete=cov.complete),
        10: file_views.loose_rows(conn, library_roots=library, photo_root=cfg["photo_root"]),
        11: file_views.not_read_rows(conn, library_roots=library, backup_roots=backup, coverage=cov),
    }
    out_dir = os.path.join(run.base, "out")
    report.write_report(out_dir, sections, coverage, LIMITS)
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


def _prologue(run: cli_common._Run) -> _Prologue:
    """What `rejects` and `copies` read before they decide: the latest `catalogs` scans once (both summaries
    name that read), the views, the freshness checks, the coverage and the archive evidence."""
    cfg = run.cfg
    roots = cli_common._require_archive_roots(run)
    if len(roots) < 2:
        raise cli_common.ConfigError("archive_roots", "archive_roots must name at least two roots")
    live = cfg["live_catalog"]
    if live is not None and paths.norm(live) in {paths.norm(p) for p in cfg["excluded_catalogs"]}:
        raise cli_common.ConfigError("excluded_catalogs", "the live catalog is excluded and could keep nothing")
    scans = _catalog_scans(run.conn)
    views = rejects.latest_views(run.conn, excluded_catalogs=cfg["excluded_catalogs"])
    bad = catalogs.unmatched_entry(live, cfg["old_states"], [v.source for v in views])
    if bad:
        raise cli_common.StepMissing(bad)
    stale = cli_common._stale_catalogs(run)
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
    cov = cli_common._coverage_of(run, stale, *cli_common._unseen_catalogs(run))
    out_dir = os.path.join(run.base, "out")
    try:
        evidence = reject_archive.load_evidence(out_dir, roots, exists=run.exists, stat=run.stat)
    except backup_plan.ManifestError as exc:
        raise cli_common.ConfigError("out", str(exc)) from exc
    return _Prologue(roots, views, cov, evidence, out_dir,
                     reject_out.SummaryInput(run.now(), scans, views, cov.limiting))


def _rejects_run(run: cli_common._Run) -> int:
    """Execute the `rejects` subcommand, write reject outputs to `out/`, and return `OK`."""
    pro = _prologue(run)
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
        if h and h["sample"] and (h["size"], h["mtime_ns"], h["file_index"]) == (r["size"], r["mtime_ns"], r["file_index"]):
            groups.setdefault((r["size"], h["sample"]), set()).add(r["path_norm"])
        else:
            missing.add(r["path_norm"])
    grouped = {pn for members in groups.values() if len(members) > 1 for pn in members}
    return len(missing | (grouped - hashes.by_path.keys()))


def _copies_run(run: cli_common._Run) -> int:
    """Execute the `copies` subcommand, write unrecorded-copy outputs to `out/`, and return `OK`."""
    pro = _prologue(run)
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

"""Orchestrate phase A report freshness checks, coverage, verdicts, and 11 materialized sections."""

import os
from dataclasses import dataclass
from typing import Any

from lrclean import (backups, catalog_views, catalogs, classify, file_views, paths, scan_state,
                     store, verdict_views)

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


@dataclass(frozen=True)
class ReportConfig:
    """Configuration inputs required to verify freshness and build all report sections."""

    library_roots: list[str]
    backup_roots: list[str]
    catalog_roots: list[str]
    photo_root: str
    group_depth: int
    exclude: list[str]
    own_dir: str
    live_catalog: str | None
    old_states: list[str]
    excluded_catalogs: list[str]


@dataclass(frozen=True)
class ReportResult:
    """Eagerly materialized report sections, coverage metadata, and section limit notes."""

    sections: dict[int, list[dict]]
    coverage: dict[str, Any]
    limits: dict[int, str]


class ReportNotFresh(Exception):
    """Required catalog or inventory scans are missing, out of order, or unmatched."""

    def __init__(self, message: str, *, note_old_report: bool = True):
        super().__init__(message)
        self.note_old_report: bool = note_old_report


def _check_one_inventory(conn, scan_roots: list[str]) -> None:
    """Decide whether latest files scans in walk order come from one inventory run; raise ReportNotFresh otherwise."""
    latest = {paths.norm(s["root"]): s["id"] for s in store.latest_scans(conn, "files")}
    seen = 0
    for root in scan_roots:
        scan_id = latest.get(paths.norm(root))
        if scan_id is None:
            continue
        if scan_id < seen:
            raise ReportNotFresh(
                f"run inventory again: {root} was last scanned by an earlier inventory run",
                note_old_report=True,
            )
        seen = scan_id


def _check_fresh(conn, config: ReportConfig) -> None:
    """Decide whether stored scans are complete and fresh relative to config; raise ReportNotFresh otherwise."""
    file_ids, missing = scan_state.library_scan_ids(conn, config.library_roots)
    if missing:
        raise ReportNotFresh(missing, note_old_report=False)
    wanted = {paths.norm(r) for r in config.catalog_roots}
    catalog_ids = [
        s["id"] for s in store.latest_scans(conn, "catalogs") if paths.norm(s["root"]) in wanted
    ]
    if file_ids and catalog_ids and max(catalog_ids) > min(file_ids):
        raise ReportNotFresh(
            "run inventory again: the catalogs were scanned after the files",
            note_old_report=True,
        )
    _check_one_inventory(conn, [*config.library_roots, *config.backup_roots])
    bad = catalogs.unmatched_entry(
        config.live_catalog,
        config.old_states,
        [c["source_path"] for c in scan_state.latest_catalogs(conn)],
    )
    if bad:
        raise ReportNotFresh(bad, note_old_report=True)
    no_device = scan_state.scan_without_device(conn, [*config.library_roots, *config.backup_roots])
    if no_device:
        raise ReportNotFresh(scan_state.NO_DEVICE.format(root=no_device), note_old_report=True)


def _coverage(
    conn,
    config: ReportConfig,
    stale: list[str],
    cov: classify.Coverage,
    *,
    now,
) -> dict[str, Any]:
    """Assemble and return the report coverage metadata dict for roots, catalogs, limiting causes, and scans."""
    scan_roots = [*config.library_roots, *config.backup_roots]
    skip = {paths.norm(p) for p in config.excluded_catalogs}
    stale_set = set(stale)
    cats = []
    for cat in scan_state.latest_catalogs(conn):
        counted = paths.norm(cat["source_path"]) not in skip
        limits = counted and (cat["status"] in ("unreadable", "partial") or cat["source_path"] in stale_set)
        cats.append(
            {
                "catalog": cat["source_path"],
                "status": cat["status"],
                "reason": cat["reason"] or "",
                "limits_coverage": limits,
            }
        )
    roots = [{"root": s.root, "status": s.status} for s in classify.root_states(conn, scan_roots)]
    wanted = {paths.norm(r) for r in scan_roots}
    scans = scan_state.catalog_scans(conn) + [
        {"kind": "files", "id": s["id"], "root": s["root"], "status": s["status"], "finished": s["finished"]}
        for s in store.latest_scans(conn, "files")
        if paths.norm(s["root"]) in wanted
    ]
    return {
        "roots": roots,
        "catalogs": cats,
        "limiting": cov.limiting,
        "generated": now(),
        "scans": scans,
    }


def build_report(
    conn,
    config: ReportConfig,
    *,
    stat=os.stat,
    exists=os.path.exists,
    scandir=os.scandir,
    now=store.utc_now,
) -> ReportResult:
    """Verify scan freshness, observe current disk state via seams, classify verdicts, and return a ReportResult."""
    _check_fresh(conn, config)
    stale = scan_state.stale_catalogs(conn, stat=stat)
    unseen, unlisted = scan_state.unseen_catalogs(
        conn,
        catalog_roots=config.catalog_roots,
        own_dir=config.own_dir,
        exclude=[*config.exclude, config.own_dir],
        scandir=scandir,
    )
    cov = scan_state.coverage_of(
        conn,
        catalog_roots=config.catalog_roots,
        excluded_catalogs=config.excluded_catalogs,
        stale=stale,
        unseen=unseen,
        unlisted=unlisted,
        stat=stat,
    )
    coverage = _coverage(conn, config, stale, cov, now=now)
    library, backup = config.library_roots, config.backup_roots
    excluded = config.excluded_catalogs
    verdicts = classify.verdicts(
        conn,
        library_roots=library,
        excluded_catalogs=excluded,
        coverage=cov,
        stat=stat,
    )
    sections = {
        1: catalog_views.catalog_inventory_rows(conn, excluded_catalogs=excluded),
        2: catalog_views.shoot_catalog_rows(
            conn,
            library_roots=library,
            backup_roots=backup,
            excluded_catalogs=excluded,
            exists=exists,
        ),
        3: verdict_views.safe_candidate_rows(verdicts),
        4: verdict_views.needs_eye_rows(verdicts),
        5: backups.external_copy_rows(
            conn,
            photo_root=config.photo_root,
            group_depth=config.group_depth,
            library_roots=library,
            backup_roots=backup,
        ),
        6: file_views.pair_rows(
            conn,
            library_roots=library,
            excluded_catalogs=excluded,
            coverage_complete=cov.complete,
        ),
        7: verdict_views.large_unreferenced_rows(verdicts, coverage_complete=cov.complete),
        8: catalog_views.missing_rows(
            conn,
            live_catalog=config.live_catalog,
            library_roots=library,
            backup_roots=backup,
            drive_exists=exists,
        ),
        9: file_views.container_rows(conn, library_roots=library, coverage_complete=cov.complete),
        10: file_views.loose_rows(conn, library_roots=library, photo_root=config.photo_root),
        11: file_views.not_read_rows(conn, library_roots=library, backup_roots=backup, coverage=cov),
    }
    return ReportResult(sections=sections, coverage=coverage, limits=dict(LIMITS))

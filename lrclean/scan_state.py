"""Shared queries over stored scan state and current catalog disk state."""

import os

from lrclean import catalogs, classify, paths, store

NO_DEVICE = ("run inventory again, then hash: the latest files scan of {root} was stored by an older lrclean "
             "and holds no device numbers")


def catalog_scans(conn) -> list[dict]:
    """Return summary dicts for the latest `catalogs` scans in `store.latest_scans` order."""
    return [
        {"kind": "catalogs", "id": s["id"], "root": s["root"], "status": s["status"], "finished": s["finished"]}
        for s in store.latest_scans(conn, "catalogs")
    ]


def library_scan_ids(conn, library_roots: list[str]) -> tuple[list[int], str]:
    """Return `(scan_ids, "")` when every library root has a latest `files` scan, or `([], message)` on the first missing root."""
    latest = {paths.norm(s["root"]): s["id"] for s in store.latest_scans(conn, "files")}
    ids = []
    for root in library_roots:
        if paths.norm(root) not in latest:
            return [], f"run inventory first: no files scan for {root}"
        ids.append(latest[paths.norm(root)])
    return ids, ""


def scan_without_device(conn, roots: list[str]) -> str:
    """Return the first root whose latest `files` scan holds a row with `device IS NULL`, else `''`.

    A root without a files scan, or whose scan holds no rows, does not count. The value 0 is not empty:
    a marker has it and a share can report it, so a new `inventory` could not cure it.
    """
    if not roots:
        return ""
    latest = {paths.norm(s["root"]): s["id"] for s in store.latest_scans(conn, "files")}
    null_scans = {row["scan_id"] for row in conn.execute('SELECT scan_id FROM "file" WHERE device IS NULL')}
    for root in roots:
        scan_id = latest.get(paths.norm(root))
        if scan_id is not None and scan_id in null_scans:
            return root
    return ""


def stale_catalogs(conn, *, stat=os.stat) -> list[str]:
    """Return sorted source paths of stored catalogs whose on-disk files changed or gained a lock."""
    return sorted(
        c["source_path"]
        for c in store.latest_catalogs(conn)
        if catalogs.is_stale(
            c["source_path"], c["size"], c["mtime_ns"], c["wal_bytes"] or 0, c["has_lock"] or 0, stat
        )
    )


def unseen_catalogs(
    conn,
    *,
    catalog_roots: list[str],
    own_dir: str,
    exclude: list[str],
    scandir=os.scandir,
) -> tuple[list[str], list[str]]:
    """Return catalogs found on disk that the latest catalogs scan did not store, and folders that could not be listed."""
    stored = {paths.norm(c["source_path"]) for c in store.latest_catalogs(conn)}
    unseen, unlisted = [], []
    for root in catalog_roots:
        if os.path.isdir(paths.fs_path(root)):
            found, failed = catalogs.find_catalogs(root, own_dir, exclude, scandir)
            unseen += [p for p in found if paths.norm(p) not in stored]
            unlisted += failed
    return unseen, unlisted


def coverage_of(
    conn,
    *,
    catalog_roots: list[str],
    excluded_catalogs: list[str],
    stale: list[str],
    unseen: list[str],
    unlisted: list[str],
    stat=os.stat,
) -> classify.Coverage:
    """Decide catalog scan coverage from roots, stale catalogs, unseen catalogs, and unlisted folders."""
    gone, non_dir = classify.absent_catalog_roots(catalog_roots, stat=stat)
    return classify.coverage(
        conn,
        catalog_roots=catalog_roots,
        excluded_catalogs=excluded_catalogs,
        stale_catalogs=stale,
        unseen_catalogs=unseen,
        unlisted_folders=unlisted,
        gone_roots=gone,
        non_dir_roots=non_dir,
    )


def coverage_now(conn, *, catalog_roots: list[str], excluded_catalogs: list[str], own_dir: str,
                 exclude: list[str], stale: list[str], scandir=os.scandir, stat=os.stat) -> classify.Coverage:
    """Walk the catalog roots for catalogs that appeared, then decide coverage (rule 5) with `stale`."""
    unseen, unlisted = unseen_catalogs(
        conn, catalog_roots=catalog_roots, own_dir=own_dir, exclude=exclude, scandir=scandir,
    )
    return coverage_of(
        conn, catalog_roots=catalog_roots, excluded_catalogs=excluded_catalogs,
        stale=stale, unseen=unseen, unlisted=unlisted, stat=stat,
    )

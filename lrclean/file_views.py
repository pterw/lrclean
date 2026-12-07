"""Sections 6, 9, 10 and 11 of the report: pairs, containers, loose photos, not read.

Read-only, from rows the scans stored. Nothing here opens a file; every
lookup is a dictionary or set built once.
"""

import re
from collections import defaultdict
from collections.abc import Collection

from lrclean import classify, inventory, paths, store

APP_FOLDER_NAMES = frozenset({"program files", "program files (x86)", "programdata",
                              "appdata", "windows", "node_modules", ".git", "site-packages"})
SAME_TIME_NS = 2_000_000_000

PAIR_HOW = ("a JPEG written together with its raw (mtimes within two seconds) is a sign of a "
            "camera JPEG; a pair with other times may be an export; one pair per JPEG, whatever the "
            "number of raws of that base name in the folder, and a pair counts as same-time if "
            "any of those raws is within two seconds")
_SEP = re.compile(r"([\\/])")


def _yn(flag: bool) -> str:
    """Return 'yes' when flag is True, else 'no'."""
    return "yes" if flag else "no"


def _complete_scan_ids(conn, roots: list[str]) -> list[int]:
    """Return sorted scan IDs for roots whose latest files scan is complete."""
    return sorted(s.scan_id for s in classify.root_states(conn, roots) if s.status == "complete")


def _recorded_kinds(conn, excluded_catalogs: Collection[str]) -> tuple[set[str], set[str]]:
    """Path norms of the sidecar records and of the non-sidecar records of the latest catalogs.

    Records of an owner-excluded catalog are left out.
    """
    ids = [s["id"] for s in store.latest_scans(conn, "catalogs")]
    sidecar, own = set(), set()
    if not ids:
        return sidecar, own
    excluded = {paths.norm(p) for p in excluded_catalogs}
    sql = ('SELECT r.path_norm, r.is_sidecar, c.source_path FROM "record" r '
           'JOIN "catalog" c ON c.id = r.catalog_id '
           f'WHERE c.scan_id IN ({",".join("?" * len(ids))})')
    for row in conn.execute(sql, ids):
        if paths.norm(row["source_path"]) not in excluded:
            (sidecar if row["is_sidecar"] else own).add(row["path_norm"])
    return sidecar, own


def _pair_kind(path_norm: str, sidecar: set[str], own: set[str]) -> str:
    """Decide whether a paired JPEG is recorded as sidecar, own_photo, or uncatalogued; return that kind string."""
    if path_norm in sidecar:
        return "sidecar"
    if path_norm in own:
        return "own_photo"
    return "uncatalogued"


def _accumulate_pairs(acc, jpegs, raws, sidecar: set[str], own: set[str]) -> None:
    """Decide each paired JPEG's catalog kind and same-time status, accumulating per-folder totals into acc; returns None."""
    for key, js in jpegs.items():
        rs = raws.get(key)
        if not rs:
            continue
        for j in js:
            kind = _pair_kind(j["path_norm"], sidecar, own)
            row = acc[paths.split_path(j["path_orig"])[0]]
            row["pairs"] += 1
            row["jpeg_bytes"] += j["size"]
            row[kind + "_pairs"] += 1
            row[kind + "_bytes"] += j["size"]
            if any(abs(r["mtime_ns"] - j["mtime_ns"]) <= SAME_TIME_NS for r in rs):
                row["same_time_pairs"] += 1
                row["same_time_bytes"] += j["size"]


def pair_rows(conn, *, library_roots: list[str], excluded_catalogs: Collection[str],
              coverage_complete: bool) -> list[dict]:
    """Aggregate RAW+JPEG pairs per folder from inventoried photos and return sorted report row dicts."""
    files = classify.inventoried_files(conn, library_roots, photos_only=True)
    raws, jpegs = defaultdict(list), defaultdict(list)
    for f in files:
        folder, name = paths.split_path(f["path_norm"])
        key = (folder, name.rpartition(".")[0])
        if f["ext"] in paths.RAW_EXTS:
            raws[key].append(f)
        else:
            jpegs[key].append(f)
    sidecar, own = _recorded_kinds(conn, excluded_catalogs)
    acc = defaultdict(lambda: defaultdict(int))
    _accumulate_pairs(acc, jpegs, raws, sidecar, own)
    cols = ("pairs", "jpeg_bytes", "sidecar_pairs", "sidecar_bytes", "own_photo_pairs",
            "own_photo_bytes", "uncatalogued_pairs", "uncatalogued_bytes",
            "same_time_pairs", "same_time_bytes")
    how = PAIR_HOW if coverage_complete else (
        classify.NOT_RECORDED + "a catalog that could not be read, or that changed, may record "
        "these files; " + PAIR_HOW)
    rows = [{"folder": folder, **{c: vals[c] for c in cols}, "how_decided": how}
            for folder, vals in acc.items()]
    return sorted(rows, key=lambda r: r["folder"])


def _catalogs_by_parent(conn) -> dict[str, list]:
    """Group latest catalog rows by normalized parent folder, paired with each catalog's stem."""
    ids = [s["id"] for s in store.latest_scans(conn, "catalogs")]
    by_parent = defaultdict(list)
    if not ids:
        return by_parent
    sql = f'SELECT source_path, status FROM "catalog" WHERE scan_id IN ({",".join("?" * len(ids))})'
    for c in conn.execute(sql, ids):
        parent, name = paths.split_path(paths.norm(c["source_path"]))
        by_parent[parent].append((name.rpartition(".")[0], c))
    return by_parent


def _reclaimable(kind: str, coverage_complete: bool) -> str:
    """Decide whether a .lrdata container is reclaimable from its kind and coverage completeness; return 'yes', 'unverified', or 'no'."""
    if kind != "cache":
        return "no"
    return "yes" if coverage_complete else "unverified"


def container_rows(conn, *, library_roots: list[str], coverage_complete: bool) -> list[dict]:
    """Build sorted report row dicts for .lrdata containers, deciding whether preview caches are reclaimable."""
    ids = _complete_scan_ids(conn, library_roots)
    if not ids:
        return []
    marks = ",".join("?" * len(ids))
    counts = {r[0]: r[1] for r in conn.execute(
        f'SELECT container, COUNT(*) FROM "file" WHERE scan_id IN ({marks}) AND container != \'\' '
        'AND ext NOT IN (?, ?, ?) GROUP BY container',
        [*ids, "lrdata", inventory.UNREADABLE, inventory.LINK])}
    by_parent = _catalogs_by_parent(conn)
    rows = []
    for f in conn.execute(f'SELECT * FROM "file" WHERE scan_id IN ({marks}) AND ext = \'lrdata\'', ids):
        kind = (paths.split_container(f["container"]) or ("unknown", ""))[0]
        parent, name = paths.split_path(f["path_norm"])
        beside = [(stem, c) for stem, c in by_parent.get(parent, [])
                  if stem and name.startswith(stem) and name[len(stem):len(stem) + 1] in (" ", ".")]
        cat = max(beside, key=lambda t: len(t[0]))[1] if beside else None
        reclaimable = _reclaimable(kind, coverage_complete)
        how = {"yes": "a preview cache can be rebuilt; catalog coverage is complete",
               "unverified": "a preview cache, but catalog coverage incomplete",
               "no": f"a {kind} container holds data that cannot be rebuilt"}[reclaimable]
        rows.append({
            "container": f["path_orig"], "type": kind, "bytes": f["size"],
            "files": counts.get(f["container"], 0),
            "catalog_beside": cat["source_path"] if cat else "none",
            "catalog_state": cat["status"] if cat else "", "reclaimable": reclaimable,
            "how_decided": how})
    return sorted(rows, key=lambda r: r["container"])


def _app_folder(folder_orig: str) -> str | None:
    """The folder up to its first application component, or None."""
    parts = _SEP.split(folder_orig)
    for i in range(0, len(parts), 2):
        if parts[i].casefold() in APP_FOLDER_NAMES:
            return "".join(parts[:i + 1])
    return None


def loose_rows(conn, *, library_roots: list[str], photo_root: str) -> list[dict]:
    """Group photo files outside photo_root by folder (collapsing app folders) and return sorted row dicts."""
    root = paths.norm(photo_root)
    acc = {}
    for f in classify.inventoried_files(conn, library_roots, photos_only=True):
        if f["path_norm"].startswith(root.rstrip("/") + "/"):
            continue
        folder = paths.split_path(f["path_orig"])[0]
        app = _app_folder(folder)
        key = (app or folder, "no" if app else "yes")
        row = acc.setdefault(key, {"folder": key[0], "raws": 0, "jpegs": 0, "bytes": 0,
                                   "listed": key[1]})
        row["raws" if f["ext"] in paths.RAW_EXTS else "jpegs"] += 1
        row["bytes"] += f["size"]
    for row in acc.values():
        row["how_decided"] = ("photo files outside the photo root, listed per folder"
                              if row["listed"] == "yes" else
                              "inside an application folder; counted, never listed per file")
    return sorted(acc.values(), key=lambda r: (r["folder"], r["listed"]))


def _root_not_read(states, backups: set[str]) -> list[dict]:
    """Decide which root scan states represent unread roots (partial, not connected, or unscanned backup); return row dicts."""
    rows = []
    for s in states:
        if s.status == "partial":
            rows.append({"kind": "partial_root", "item": s.root, "detail": "scan did not finish",
                         "how_decided": "the latest files scan is partial"})
            continue
        if s.status == "not_connected":
            rows.append({"kind": "not_connected_root", "item": s.root, "detail": "not connected",
                         "how_decided": "the drive was absent at the scan"})
            continue
        if s.status == "not_scanned" and paths.norm(s.root) in backups:
            rows.append({"kind": "not_scanned_root", "item": s.root, "detail": "not scanned",
                         "how_decided": "no files scan exists for this backup root"})
    return rows


def _file_not_read(conn, scan_ids: list[int]) -> list[dict]:
    """Decide report row kind for unreadable folders, unfollowed links, and placeholders in scan_ids; return row dicts."""
    if not scan_ids:
        return []
    sql = ('SELECT path_orig, ext, placeholder FROM "file" WHERE scan_id IN '
           f'({",".join("?" * len(scan_ids))}) AND (placeholder = 1 OR ext IN (?, ?))')
    rows = []
    for f in conn.execute(sql, [*scan_ids, inventory.UNREADABLE, inventory.LINK]):
        if f["ext"] == inventory.UNREADABLE:
            rows.append({"kind": "unreadable_folder", "item": f["path_orig"],
                         "detail": "folder could not be read",
                         "how_decided": "the scan marked this folder unreadable"})
        elif f["ext"] == inventory.LINK:
            rows.append({"kind": "link_not_followed", "item": f["path_orig"],
                         "detail": "link or junction not followed",
                         "how_decided": "the scan does not enter links or junctions"})
        else:
            rows.append({"kind": "placeholder", "item": f["path_orig"],
                         "detail": "content not read",
                         "how_decided": "a cloud placeholder; the scan never read it"})
    return rows


def _limiting_not_read(coverage: classify.Coverage) -> list[dict]:
    """Decide how_decided wording for each coverage limiting entry from its kind; return limiting_catalog row dicts."""
    kinds = coverage.kinds if len(coverage.kinds) == len(coverage.limiting) else ("",) * len(coverage.limiting)
    rows = []
    for cause, kind in zip(coverage.limiting, kinds):
        if kind == "catalog_appeared":
            how = "found in a catalog root now; not stored by the catalogs scan"
        elif kind == "folder_unlisted":
            how = "this folder under a catalog root could not be listed"
        else:
            how = "this catalog or catalog root limits coverage"
        rows.append({"kind": "limiting_catalog", "item": cause, "detail": "", "how_decided": how})
    return rows


def not_read_rows(conn, *, library_roots: list[str], backup_roots: list[str],
                  coverage: classify.Coverage) -> list[dict]:
    """Collect unread roots, unreadable folders, unfollowed links, placeholders, and coverage limits into sorted row dicts."""
    backups = {paths.norm(r) for r in backup_roots}
    states = classify.root_states(conn, [*library_roots, *backup_roots])
    scan_ids = sorted({s.scan_id for s in states if s.scan_id is not None})
    rows = [
        *_root_not_read(states, backups),
        *_file_not_read(conn, scan_ids),
        *_limiting_not_read(coverage),
    ]
    return sorted(rows, key=lambda r: (r["kind"], r["item"], r["detail"]))

"""The verdict engine: which library files may later be called safe to move.

Read-only. Every decision comes from rows the scans stored; the only
look at the disk is the `stat` parameter used for the rule 13 recheck.
"""

import os
import sqlite3
import stat as stat_module
from collections import Counter, defaultdict
from collections.abc import Collection
from typing import NamedTuple

from lrclean import hashing, inventory, paths, store

NOT_RECORDED = "not recorded by the catalogs that could be read; coverage incomplete: "


class RootState(NamedTuple):
    root: str
    scan_id: int | None
    status: str


class Coverage(NamedTuple):
    complete: bool
    limiting: list[str]
    kinds: tuple[str, ...] = ()


CURES: dict[str, str] = {
    "catalog_unreadable": "run catalogs again once the catalog can be read, or add it to excluded_catalogs",
    "root_not_connected": "connect the drive of the catalog root, then run catalogs again",
    "root_not_connected_now": "connect the drive of the catalog root, then run catalogs again",
    "root_not_a_directory": "restore the catalog root folder or update catalog_roots, then run catalogs again",
    "root_partial": "make every folder of the catalog root readable, then run catalogs again",
    "folder_unlisted": "make every folder of the catalog root readable, then run catalogs again",
    "removed_root_catalog_changed": "restore the catalog, re-add its root to catalog_roots and run catalogs again, or add it to excluded_catalogs",
    "root_not_scanned": "run catalogs again",
    "catalog_changed": "run catalogs again",
    "catalog_appeared": "run catalogs again",
}
DELEGATED_STALE_KINDS = frozenset({"removed_root_catalog_changed", "root_not_connected_now", "root_not_a_directory"})


def cure(coverage: Coverage) -> str:
    """Return deduplicated remediation instructions for `coverage.kinds`, or `'run catalogs again'`."""
    found = dict.fromkeys(CURES[kind] for kind in coverage.kinds)
    return "; ".join(found) if found else "run catalogs again"


class Verdict(NamedTuple):
    file_id: int
    path_orig: str
    size: int
    klass: str
    twin_file_id: int | None
    group: str
    recorded: bool
    how_decided: str


def _states(conn, roots: list[str], kind: str) -> list[RootState]:
    """Return `RootState` entries for each root in `roots` from the latest `kind` scans."""
    latest = {paths.norm(s["root"]): s for s in store.latest_scans(conn, kind)}
    states = []
    for root in roots:
        scan = latest.get(paths.norm(root))
        if scan is None:
            states.append(RootState(root, None, "not_scanned"))
            continue
        status = scan["status"] if scan["status"] in ("complete", "not_connected") else "partial"
        states.append(RootState(root, scan["id"], status))
    return states


def root_states(conn, roots: list[str]) -> list[RootState]:
    """Return `RootState` entries for `roots` from the latest `files` scans."""
    return _states(conn, roots, "files")


def _latest_catalogs(conn, statuses: tuple[str, ...], excluded: list[str]) -> list[sqlite3.Row]:
    """Return non-excluded catalog rows from the latest `catalogs` scans matching `statuses`."""
    scan_ids = [s["id"] for s in store.latest_scans(conn, "catalogs")]
    if not scan_ids:
        return []
    skip = {paths.norm(p) for p in excluded}
    sql = (f'SELECT * FROM "catalog" WHERE scan_id IN ({",".join("?" * len(scan_ids))})'
           f' AND status IN ({",".join("?" * len(statuses))}) ORDER BY id')
    rows = conn.execute(sql, [*scan_ids, *statuses])
    return [r for r in rows if paths.norm(r["source_path"]) not in skip]


def absent_catalog_roots(catalog_roots: Collection[str], *, stat=os.stat) -> tuple[list[str], list[str]]:
    """Return `(gone_roots, non_dir_roots)` for configured catalog roots via the `stat` seam."""
    gone, non_dir = [], []
    for root in catalog_roots:
        try:
            st = stat(paths.fs_path(root))
        except OSError:
            gone.append(root)
        else:
            if not stat_module.S_ISDIR(st.st_mode):
                non_dir.append(root)
    return gone, non_dir


def stale_causes(conn, stale_catalogs: Collection[str], *, catalog_roots: Collection[str],
                 gone_roots: Collection[str] = (),
                 non_dir_roots: Collection[str] = ()) -> dict[str, str]:
    """Map each normalized stale catalog path to its cause kind."""
    configured = {paths.norm(r) for r in catalog_roots}
    scan_roots = {s["id"]: paths.norm(s["root"]) for s in store.latest_scans(conn, "catalogs")}
    all_latest = _latest_catalogs(conn, ("ok", "partial", "empty", "unreadable"), [])
    source_root = {paths.norm(row["source_path"]): scan_roots.get(row["scan_id"]) for row in all_latest}
    gone_set = {paths.norm(r) for r in gone_roots}
    non_dir_set = {paths.norm(r) for r in non_dir_roots}
    causes: dict[str, str] = {}
    for p in stale_catalogs:
        norm = paths.norm(p)
        if norm in source_root:
            src_root = source_root[norm]
            if src_root in gone_set:
                causes[norm] = "root_not_connected_now"
                continue
            if src_root in non_dir_set:
                causes[norm] = "root_not_a_directory"
                continue
            if src_root not in configured:
                causes[norm] = "removed_root_catalog_changed"
                continue
        causes[norm] = "catalog_changed"
    return causes


def coverage(conn, *, catalog_roots: list[str], excluded_catalogs: list[str],
             stale_catalogs: Collection[str] = (),
             unseen_catalogs: Collection[str] = (),
             unlisted_folders: Collection[str] = (),
             gone_roots: Collection[str] = (),
             non_dir_roots: Collection[str] = ()) -> Coverage:
    """Decide whether catalog scan coverage is complete and return a `Coverage` with limiting causes."""
    limiting: list[str] = []
    kinds: list[str] = []

    def add(kind: str, text: str) -> None:
        limiting.append(text)
        kinds.append(kind)

    for row in _latest_catalogs(conn, ("unreadable", "partial"), excluded_catalogs):
        add("catalog_unreadable", row["source_path"])
    for state in _states(conn, catalog_roots, "catalogs"):
        if state.status != "complete":
            add(f"root_{state.status}", f"{state.root} ({state.status.replace('_', ' ')})")
    skip = {paths.norm(p) for p in excluded_catalogs}
    causes = stale_causes(conn, stale_catalogs, catalog_roots=catalog_roots,
                          gone_roots=gone_roots, non_dir_roots=non_dir_roots)
    for p in stale_catalogs:
        norm = paths.norm(p)
        if norm not in skip:
            kind = causes[norm]
            if kind in ("root_not_connected_now", "root_not_a_directory"):
                continue
            add(kind, f"{p} (changed since its snapshot)")
    for p in unseen_catalogs:
        if paths.norm(p) not in skip:
            add("catalog_appeared", f"{p} (appeared since the catalogs scan)")
    for p in unlisted_folders:
        add("folder_unlisted", f"{p} (could not be listed)")
    for root in gone_roots:
        add("root_not_connected_now", f"{root} (not connected now)")
    for root in non_dir_roots:
        add("root_not_a_directory", f"{root} (not a folder)")
    return Coverage(not limiting, limiting, tuple(kinds))


def recorded_norms(conn, *, excluded_catalogs: list[str]) -> set[str]:
    """Return normalized file paths recorded by readable non-excluded catalogs."""
    ids = [r["id"] for r in _latest_catalogs(conn, ("ok", "partial"), excluded_catalogs)]
    if not ids:
        return set()
    sql = f'SELECT path_norm FROM "record" WHERE catalog_id IN ({",".join("?" * len(ids))})'
    return {r["path_norm"] for r in conn.execute(sql, ids)}


def inventoried_files(conn, roots: list[str], *, photos_only: bool = False) -> list[sqlite3.Row]:
    """Return inventoried non-container, non-link file rows under complete `roots` (optionally photos only)."""
    ids = sorted({s.scan_id for s in root_states(conn, roots) if s.status == "complete"})
    if not ids:
        return []
    sql = (f'SELECT * FROM "file" WHERE scan_id IN ({",".join("?" * len(ids))})'
           ' AND ext NOT IN (?, ?, ?) AND COALESCE(container, \'\') NOT LIKE ? ORDER BY id')
    rows = conn.execute(sql, [*ids, "lrdata", inventory.UNREADABLE, inventory.LINK, "cache:%"]).fetchall()
    if photos_only:
        rows = [r for r in rows if r["ext"] in paths.PHOTO_EXTS]
    return rows


def eligible_files(conn, *, library_roots: list[str]) -> list[sqlite3.Row]:
    """Return inventoried photo rows under complete `library_roots`."""
    return inventoried_files(conn, library_roots, photos_only=True)


class _Hash(NamedTuple):
    sample: str
    full: str


class _Ctx(NamedTuple):
    recorded: set[str]
    cov: Coverage
    stat: object
    hashes: dict[int, _Hash]
    aliases: dict[int, str]
    group_of: dict[int, list]
    by_sample: dict[tuple, list]
    raw_stems: set[tuple[str, str]]
    unhashed: dict[tuple, int]
    memo: dict


def _valid_hashes(conn, files) -> dict[int, _Hash]:
    """Return `{file_id: _Hash}` for stored hashes whose index, size, and mtime still match `files`."""
    by_id = {f["id"]: f for f in files}
    found = {}
    for h in conn.execute('SELECT file_id, file_index, size, mtime_ns, sample, "full" FROM "hash"'):
        f = by_id.get(h["file_id"])
        if f and hashing.stored_hash_matches_file(
                (h["size"], h["mtime_ns"], h["file_index"]), (f["size"], f["mtime_ns"], f["file_index"])):
            found[f["id"]] = _Hash(h["sample"] or "", h["full"] or "")
    return found


def _kind(row) -> str:
    """Return `'raw'` if `row['ext']` is a raw extension, else `'jpeg'`."""
    return "raw" if row["ext"] in paths.RAW_EXTS else "jpeg"


def _stem(row) -> tuple[str, str]:
    """Return `(folder, stem)` for `row['path_norm']`."""
    folder, name = paths.split_path(row["path_norm"])
    return folder, name.rpartition(".")[0] or name


def _aliases(files) -> dict[int, str]:
    """Rule 10: return `{file_id: 'volume:file_index'}` for files sharing one device and nonzero file index."""
    names = defaultdict(list)
    for f in files:
        if f["file_index"]:
            names[(f["device"], f["file_index"])].append(f)
    return {row["id"]: f"{rows[0]['volume']}:{rows[0]['file_index']}"
            for rows in names.values() if len(rows) > 1 for row in rows}


def _identity_groups(files, hashes) -> dict[int, list]:
    """Group files sharing `(kind, size, full_hash)` of size >= 2 and return `{file_id: members}`."""
    groups = defaultdict(list)
    for f in files:
        h = hashes.get(f["id"])
        if h and h.full:
            key = (_kind(f), f["size"], h.full)
            groups[key].append(f)
    return {m["id"]: members for members in groups.values() if len(members) > 1 for m in members}


def _is_recorded(f, c: _Ctx) -> bool:
    """Return True when file `f`'s normalized path is in the recorded set."""
    return f["path_norm"] in c.recorded


def _changes(row, who: str, stat) -> list[str]:
    """Re-stat `row` on disk and return descriptions of any changes since the scan (rule 13)."""
    try:
        st = stat(paths.fs_path(row["path_orig"]))
    except OSError:
        return [f"{who} is gone"]
    seen = (("size", st.st_size, row["size"]), ("mtime", st.st_mtime_ns, row["mtime_ns"]),
            ("index", paths.signed64(st.st_ino), row["file_index"]))
    found = [f"{who} changed since the scan ({name})" for name, now, then in seen if now != then]
    if paths.is_placeholder(getattr(st, "st_file_attributes", 0)):
        found.append(f"{who} is now an online-only placeholder")
    return found


def _candidate(f, twin, group: str, c: _Ctx):
    """Decide whether unrecorded file `f` with recorded `twin` is `safe_candidate`, `coverage_incomplete`, or `changed_since_scan`."""
    if not c.cov.complete:
        return "coverage_incomplete", twin["id"], group, NOT_RECORDED + ";".join(c.cov.limiting)
    problems = _changes(f, "file", c.stat) + _changes(twin, "twin", c.stat)
    if problems:
        return "changed_since_scan", twin["id"], group, "; ".join(problems)
    return "safe_candidate", twin["id"], group, f"unrecorded; identical full hash to recorded {twin['path_orig']}"


def _grouped(f, members, c: _Ctx):
    """Classify file `f` in a multi-member identical-hash group and return `(klass, twin_id, group, how)`."""
    group = f"{f['size']}:{c.hashes[f['id']].full[:12]}"
    if id(members) not in c.memo:
        recs = [m for m in members if _is_recorded(m, c)]
        c.memo[id(members)] = (recs, [m for m in recs if not m["placeholder"]])
    recs, twins = c.memo[id(members)]
    if _is_recorded(f, c):
        if len(recs) >= 2:
            return "needs_eye_many_recorded", None, group, "one of several recorded identical copies"
        return "recorded", None, group, "recorded by a catalog"
    if not recs:
        return "needs_eye_no_recorded", None, group, "identical copies, none recorded"
    if not twins:
        return "not_compared", None, group, "the only recorded identical copy is a placeholder"
    return _candidate(f, twins[0], group, c)


def _ungrouped(f, c: _Ctx):
    """Classify an unrecorded, ungrouped file `f` as `unique_unrecorded` or `not_compared` and return `(klass, None, '', how)`."""
    h = c.hashes.get(f["id"])
    if not h or not h.sample:
        return "not_compared", None, "", "no valid sample hash"
    blind = c.unhashed.get((_kind(f), f["size"]), 0)
    if blind:
        return "not_compared", None, "", f"{blind} other file(s) of the same size have no usable hash"
    others = [m for m in c.by_sample[(f["size"], h.sample)] if m["id"] != f["id"]]
    if all(h.full and c.hashes[m["id"]].full and h.full != c.hashes[m["id"]].full for m in others):
        return "unique_unrecorded", None, "", "no other library file shares its size and sample"
    return "not_compared", None, "", "collides with a file not fully hashed, or identical under another kind"


def _decide(f, c: _Ctx):
    """Classify one library photo `f` into `(klass, twin_id, group, how_decided)`."""
    if f["placeholder"]:
        return "placeholder", None, "", "placeholder file; its content was not read"
    if f["id"] in c.aliases:
        return "same_file", None, c.aliases[f["id"]], "another name of the same file (same file index)"
    members = c.group_of.get(f["id"])
    if members:
        return _grouped(f, members, c)
    if _is_recorded(f, c):
        return "recorded", None, "", "recorded by a catalog"
    return _ungrouped(f, c)


def verdicts(conn, *, library_roots: list[str], excluded_catalogs: list[str],
             coverage: Coverage, stat=os.stat) -> list[Verdict]:
    """Compute and return a `Verdict` for every eligible photo across complete `library_roots`."""
    files = eligible_files(conn, library_roots=library_roots)
    hashes = _valid_hashes(conn, files)
    by_sample = defaultdict(list)
    for f in files:
        if f["id"] in hashes and hashes[f["id"]].sample:
            by_sample[(f["size"], hashes[f["id"]].sample)].append(f)
    unhashed = Counter((_kind(f), f["size"]) for f in files
                       if f["placeholder"] or not (f["id"] in hashes and hashes[f["id"]].sample))
    ctx = _Ctx(
        recorded_norms(conn, excluded_catalogs=excluded_catalogs),
        coverage,
        stat, hashes, _aliases(files), _identity_groups(files, hashes), by_sample,
        {_stem(f) for f in files if _kind(f) == "raw"}, unhashed, {})
    out = []
    for f in files:
        klass, twin, group, how = _decide(f, ctx)
        if _kind(f) == "jpeg" and _stem(f) in ctx.raw_stems:
            how += "; paired JPEG (a same-base raw is in its folder)"
        out.append(Verdict(f["id"], f["path_orig"], f["size"], klass, twin, group,
                           _is_recorded(f, ctx), how))
    return out

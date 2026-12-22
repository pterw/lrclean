"""The refusals of the whole run and the two approvals of the B2 mover (rules 32 to 34)."""

import os
import stat as stat_module
from typing import NamedTuple

from lrclean import backup_plan, catalogs, classify, list_proof, mover_files, mover_list, paths, store
from lrclean.config import Config

_RERUN = "run catalogs and {command} again: the list is older than the latest scans and must not be acted on"


class Refusal(Exception):
    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code, self.message = code, message


class RunFacts(NamedTuple):
    """One message per refusal of rules 33 and 34; an empty one means that test passed."""
    config: str
    lightroom: str
    lock: str
    freshness: str
    coverage: str


def list_approved(computed: str, approved: str) -> Refusal | None:
    """Decide whether the approved SHA-256 matches the removal list digest (rule 32); return Refusal or None."""
    return None if computed.lower() == (approved or "").lower() else Refusal(
        2, f"the SHA-256 of the list is {computed}, not the approved one: compare it and approve this one")


def purge_approved(computed: str, approved: str) -> Refusal | None:
    """Decide whether the approved SHA-256 matches the purge set digest (rule 41); return Refusal or None."""
    return None if computed.lower() == (approved or "").lower() else Refusal(
        2, f"the SHA-256 of the purge set is {computed}, not the approved one: compare it and approve this one")


def _is_dir(path: str, stat) -> bool:
    """Return True if path exists and is a directory according to stat."""
    try:
        return stat_module.S_ISDIR(stat(paths.fs_path(path)).st_mode)
    except OSError:
        return False


def _source_problem(sources, *, photo_root: str, keep_out: list[str]) -> str:
    """Check that every source is below photo_root and outside keep_out roots; return problem text or ''."""
    for source in sources:
        if not backup_plan.is_inside(source, photo_root, below_only=True):
            return f"{source} lies outside photo_root"
        for root in keep_out:
            if backup_plan.is_inside(source, root):
                return f"{source} lies inside {root}"
    return ""


def _root_problem(roots: list[str], photo_root: str, stat) -> str:
    """Return the first archive or photo-root problem before volume identification (rule 33)."""
    if len(roots) < 2:
        return "archive_roots names fewer than two roots"
    for root in roots:
        if not _is_dir(root, stat):
            return f"the archive root {root} is not a connected folder"
    if photo_root and not paths.volume(photo_root):
        return f"photo_root {photo_root} needs a drive letter"
    if not _is_dir(photo_root, stat):
        return f"photo_root {photo_root} is missing"
    return ""


def _config_problem(cfg: Config, archive_roots: list[str], base: str, stat, sources, *,
                    op: str, filesystem_of) -> str:
    """Return the first configuration problem in rule 33 order, or ''."""
    photo_root = cfg.photo_root
    problem = _root_problem(archive_roots, photo_root, stat)
    if not problem and op == "stage":
        problem = _stage_filesystem_problem(photo_root, base, filesystem_of)
    if problem:
        return problem
    live = cfg.live_catalog
    excluded = {paths.norm(p) for p in cfg.excluded_catalogs}
    if live and paths.norm(live) in excluded:
        return "the live catalog is named in excluded_catalogs"
    return _source_problem(sources, photo_root=photo_root,
                           keep_out=[*archive_roots, *cfg.backup_roots, base])


def _lightroom(processes) -> str:
    """Check running processes for Lightroom or unreadable process list; return problem text or ''."""
    try:
        names = processes()
    except RuntimeError as exc:
        return f"the process list cannot be read, so Lightroom may run: {exc}"
    running = next((name for name in names if name.lower().startswith("lightroom")), "")
    return f"Lightroom is running ({running}): close it and run the command again" if running else ""


def _latest_catalogs(conn) -> list:
    """Return catalog rows from the latest catalogs scans."""
    ids = [s["id"] for s in store.latest_scans(conn, "catalogs")]
    sql = f'SELECT * FROM "catalog" WHERE scan_id IN ({",".join("?" * len(ids))}) ORDER BY id'
    return conn.execute(sql, ids).fetchall() if ids else []


def _has_lock(source: str, stat) -> bool:
    """Return True if a .lock file exists beside source or cannot be stat'd."""
    try:
        return catalogs.neighbour_stat(source, ".lock", stat) is not None
    except OSError:
        return True  # unreadable: fail closed, as if the lock were there


def _lock(cats, stat, excluded) -> str:
    """Name every catalog with a lock; an excluded catalog is never read, so its lock says nothing (RC-124)."""
    locked = [c["source_path"] for c in cats if paths.norm(c["source_path"]) not in excluded
              and _has_lock(c["source_path"], stat)]
    return (f"a .lock lies beside {', '.join(locked)}: close Lightroom; a stale lock is cleared "
            "by you in Lightroom, never by this tool") if locked else ""


def _format_link_refusal(path: str, *, label: str = "", tail: str, volume_hint: str = "") -> str:
    """Format a link-refusal message naming `path`, its target or fallback, and `tail`."""
    try:
        target = os.readlink(paths.fs_path(path))
        where = f"points to {target}"
    except (OSError, ValueError):
        target = ""
        where = "points somewhere that cannot be read"
    extra = volume_hint if volume_hint and target.lower().startswith("\\\\?\\volume{") else ""
    return f"{path}{label} is a link (junction or symbolic link) that {where}: {tail}{extra}"


def first_root_link(roots, is_link) -> str:
    """Return the link-refusal detail for the first configured root in `roots` that is a link, or ''."""
    linked = next((root for root in roots if is_link(paths.fs_path(root))), "")
    if not linked:
        return ""
    return _format_link_refusal(
        linked,
        tail="configure its real folder instead",
        volume_hint="; give the drive a letter and configure that",
    )


def link_refusal(base: str, is_link, listdir) -> Refusal | None:
    """Exit 2 when the tool's folder or one of its own folders, `work/catalogs` and each snapshot folder in it
    included, is a link (RC-103, RC-155): a write would leave the tree."""
    work = os.path.join(base, "work")
    snapshots = os.path.join(work, "catalogs")
    folders = (base, work, snapshots, os.path.join(work, "staging"), os.path.join(work, "journal"),
               os.path.join(base, "out"))
    entries = []
    linked = next((folder for folder in folders if is_link(folder)), "")
    if not linked:
        try:
            entries = [os.path.join(snapshots, name) for name in listdir(snapshots)]
        except (FileNotFoundError, NotADirectoryError):
            pass
        except OSError as exc:
            return Refusal(2, f"{snapshots} cannot be listed ({exc}): its snapshot folders cannot be checked "
                              "for links")
        linked = next((folder for folder in entries if is_link(folder)), "")
    if not linked:
        return None
    if linked in entries:
        return Refusal(2, _format_link_refusal(
            linked, label=", a catalog's snapshot folder,", tail="it must be a real folder, so remove the link"))
    return Refusal(2, _format_link_refusal(linked, tail="the tool's folders must be real folders"))


def _summary_text(ctx, listing) -> str | None:
    """Read and decode the summary markdown for listing, or return None on OSError."""
    try:
        with ctx.seams.opener(os.path.join(ctx.base, "out", listing.summary)) as handle:
            return handle.read().decode("utf-8", errors="replace")
    except OSError:
        return None


def _unexplained_stale(cfg: Config, ctx, conn, active_stale: list[str], coverage) -> list[str]:
    """Return active stale catalogs not already explained by delegated coverage causes."""
    if not active_stale:
        return []
    catalog_roots = cfg.catalog_roots
    gone, non_dir = classify.absent_catalog_roots(catalog_roots, stat=ctx.seams.stat)
    causes = classify.stale_causes(
        conn, active_stale, catalog_roots=catalog_roots,
        gone_roots=gone, non_dir_roots=non_dir,
    )
    cov_kinds = frozenset(coverage.kinds)
    return [
        s for s in active_stale
        if coverage.complete
        or causes[paths.norm(s)] not in classify.DELEGATED_STALE_KINDS
        or causes[paths.norm(s)] not in cov_kinds
    ]


def _freshness(cfg: Config, ctx, conn, cats, stale, list_sha256, listing, excluded, coverage) -> str:
    """Verify list summary freshness, SHA-256 match, catalog roles, and staleness (rule 34); return refusal text or ''."""
    named, listed = list_proof.parse(_summary_text(ctx, listing))
    latest = {("catalogs", s["id"]) for s in store.latest_scans(conn, "catalogs")}
    live, old = cfg.live_catalog, cfg.old_states
    changed = next((c["source_path"] for c in cats
                    if c["role"] != catalogs.role_of(c["source_path"], live, old)), "")
    active_stale = [s for s in stale if paths.norm(s) not in excluded]
    stale_fresh = _unexplained_stale(cfg, ctx, conn, active_stale, coverage)
    problems = [
        ("there is no catalogs scan", not latest),
        (f"out/{listing.summary} is missing or unreadable", named is None),
        ("the scans the summary names are not the latest catalogs scans", named != latest),
        (f"the summary does not name the SHA-256 of this list, so the list is not the one {listing.command} wrote",
         not (list_sha256 and listed == list_sha256)),
        (f"a catalog changed since its snapshot: {stale_fresh[0] if stale_fresh else ''}", bool(stale_fresh)),
    ]
    found = next((text for text, bad in problems if bad), "")
    if found:
        return f"{_RERUN.format(command=listing.command)} ({found})"
    unmatched = catalogs.unmatched_entry(live, old, [c["source_path"] for c in cats])
    if unmatched:
        return f"{unmatched}; the list must not be acted on, then run {listing.command} again"
    if changed:
        return f"{_RERUN.format(command=listing.command)} (the role of {changed} is not the one stored)"
    return ""


def _stage_filesystem_problem(photo_root: str, base: str, filesystem_of) -> str:
    """Decide whether `stage` source and staging volumes are NTFS (rule 33, #19); return refusal text or ''."""
    for label, path in (("photo_root", photo_root), ("staging folder", base)):
        try:
            fs = filesystem_of(path)
        except OSError:
            fs = None
        name = fs.strip() if isinstance(fs, str) else ""
        if not name:
            return (f"{label} {path} sits on a volume whose filesystem could not be identified; "
                    "stage requires an NTFS volume (#19)")
        if name.upper() != "NTFS":
            return f"{label} {path} sits on {name}; stage requires an NTFS volume (#19)"
    return ""


def gather_phase1(cfg: Config, archive_roots: list[str], base: str, stat, processes, sources, *,
                  op: str = "stage", filesystem_of=mover_files.filesystem_of) -> RunFacts:
    """Read the phase 1 facts of rule 33 that need no work database: configuration and Lightroom."""
    config = _config_problem(cfg, archive_roots, base, stat, sources, op=op, filesystem_of=filesystem_of)
    return RunFacts(config, _lightroom(processes), "", "", "")


def gather_phase2(op: str, *, cfg: Config, ctx, conn, stale, coverage, list_sha256=None,
                  listing=mover_list.REJECTS) -> RunFacts:
    """Read the phase 2 facts of rules 33 and 34 from the work database: lock, freshness, and coverage."""
    cats = _latest_catalogs(conn)
    stat = ctx.seams.stat
    excluded = {paths.norm(p) for p in cfg.excluded_catalogs}
    fresh = "" if op == "purge" else _freshness(cfg, ctx, conn, cats, stale, list_sha256, listing, excluded, coverage)
    limits = "; ".join(coverage.limiting) or "unknown"
    return RunFacts(
        "", "", _lock(cats, stat, excluded), fresh,
        "" if coverage.complete else f"catalog coverage is incomplete ({limits}): {classify.cure(coverage)}")


def gather(op: str, *, cfg: Config, archive_roots: list[str], ctx, conn, processes, stale, coverage, sources,
           list_sha256, listing=mover_list.REJECTS, filesystem_of=mover_files.filesystem_of) -> RunFacts:
    """Read the facts of rules 33 and 34; `purge` skips the freshness test (rule 34) and gets ''."""
    phase1 = gather_phase1(cfg, archive_roots, ctx.base, ctx.seams.stat, processes, sources, op=op,
                           filesystem_of=filesystem_of)
    phase2 = gather_phase2(op, cfg=cfg, ctx=ctx, conn=conn, stale=stale, coverage=coverage,
                           list_sha256=list_sha256, listing=listing)
    return RunFacts(phase1.config, phase1.lightroom, phase2.lock, phase2.freshness, phase2.coverage)


def _refusal(code: int, message: str) -> Refusal | None:
    """Return Refusal(code, message) when message is non-empty, else None."""
    return Refusal(code, message) if message else None


def first_refusal(op: str, facts: RunFacts, approval: Refusal | None) -> Refusal | None:
    """Select the highest-priority refusal for op in rule order (rules 33-34); return Refusal or None."""
    config = _refusal(2, facts.config)
    lightroom, lock = _refusal(3, facts.lightroom), _refusal(3, facts.lock)
    if op == "stage":
        order = [approval, config, lightroom, lock, _refusal(4, facts.freshness), _refusal(4, facts.coverage)]
    elif op == "purge":
        order = [config, approval, lightroom, lock, _refusal(4, facts.coverage)]
    else:
        raise ValueError(f"unknown operation: {op}")
    return next((refusal for refusal in order if refusal), None)

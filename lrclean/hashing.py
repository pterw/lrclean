"""Resumable sample and full hashing of scanned photo files (rules 4, 7, 8, 9)."""

import hashlib
import os
from collections import defaultdict

from lrclean import paths, store

CHUNK = 64 * 1024


def open_binary(path: str):
    """Open the filesystem path of path in binary read mode and return the file handle."""
    return open(paths.fs_path(path), "rb")


def sample_hash(path: str, size: int, opener=open_binary) -> str:
    """Compute and return the SHA-256 hex digest of size plus the first and last 64 KiB chunks of path."""
    digest = hashlib.sha256(f"{size}:".encode())
    with opener(path) as handle:
        digest.update(handle.read(CHUNK))
        if size > CHUNK:
            handle.seek(max(CHUNK, size - CHUNK))
            digest.update(handle.read(CHUNK))
    return digest.hexdigest()


def full_hash(path: str, opener=open_binary) -> str:
    """Compute and return the full-file SHA-256 hex digest of path."""
    digest = hashlib.sha256()
    with opener(path) as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


_FileFacts = tuple[int | None, int | None, int | None]


def stored_hash_matches_file(stored: _FileFacts, file_facts: _FileFacts) -> bool:
    """Return whether a hash still matches the file's (size, mtime_ns, file_index) facts (rule 9)."""
    return stored == file_facts


def stat_matches_file(st: os.stat_result, file_facts: _FileFacts) -> bool:
    """Return whether the stat matches (size, mtime_ns, file_index), with a signed inode (rule 9)."""
    return (st.st_size, st.st_mtime_ns, paths.signed64(st.st_ino)) == file_facts


def hash_one(conn, file_row, *, want_full: bool, opener=open_binary, stat=os.stat,
             now=store.utc_now) -> str:
    """Sample- and optionally full-hash one file_row if unchanged and not a placeholder; return status string."""
    if file_row["placeholder"]:
        return "skipped_placeholder"
    path = file_row["path_orig"]
    try:
        st = stat(paths.fs_path(path))
        placeholder = paths.is_placeholder(getattr(st, "st_file_attributes", 0))
        file_facts = (file_row["size"], file_row["mtime_ns"], file_row["file_index"])
        if placeholder or not stat_matches_file(st, file_facts):
            conn.execute('DELETE FROM "hash" WHERE file_id = ?', (file_row["id"],))
            conn.commit()
            return "skipped_placeholder" if placeholder else "changed"
        old = conn.execute('SELECT * FROM "hash" WHERE file_id = ?',
                           (file_row["id"],)).fetchone()
        valid = old is not None and stored_hash_matches_file(
            (old["size"], old["mtime_ns"], old["file_index"]), file_facts)
        sample = old["sample"] if valid and old["sample"] else None
        full = old["full"] if valid and old["full"] else None
        if sample and (full or not want_full):
            return "reused"
        if sample is None:
            sample = sample_hash(path, file_row["size"], opener)
        if want_full and full is None:
            full = full_hash(path, opener)
    except OSError:
        return "unreadable"
    store.put_hash(conn, file_id=file_row["id"], file_index=file_row["file_index"],
                   size=file_row["size"], mtime_ns=file_row["mtime_ns"],
                   sample=sample, full=full, hashed_at=now())
    return "hashed"


def _photo_rows(conn, scan_id: int) -> list:
    """Return non-cache photo file rows for scan_id ordered by id."""
    rows = conn.execute('SELECT * FROM "file" WHERE scan_id = ? ORDER BY id', (scan_id,))
    return [r for r in rows
            if r["ext"] in paths.PHOTO_EXTS and not r["container"].startswith("cache:")]


def _sample_of(conn, file_id: int) -> str:
    """Return the stored sample hash for file_id."""
    return conn.execute('SELECT sample FROM "hash" WHERE file_id = ?',
                        (file_id,)).fetchone()["sample"]


def hash_files(conn, *, library_roots: list[str], backup_roots: list[str],
               opener=open_binary, stat=os.stat, now=store.utc_now) -> dict:
    """Hash library and size-matching backup photos across complete scans, upgrading collisions to full hashes; return status counts."""
    counts = dict.fromkeys(
        ("sampled", "full", "skipped_placeholder", "changed", "unreadable", "reused"), 0)
    kinds = {"hashed": "sampled"}

    # A file that passes the sample pass but fails only in the full pass is counted
    # under "sampled" and again under "unreadable"/"changed"; this is intended.
    def run(row, want_full):
        """Hash row via hash_one and tally its status in counts; return status."""
        status = hash_one(conn, row, want_full=want_full, opener=opener, stat=stat, now=now)
        if want_full and status == "reused":
            return status
        counts["full" if want_full and status == "hashed" else kinds.get(status, status)] += 1
        return status

    library = {paths.norm(r) for r in library_roots}
    backup = {paths.norm(r) for r in backup_roots}
    scans = [s for s in store.latest_scans(conn, "files") if s["status"] == "complete"]
    lib_rows = [r for s in scans if paths.norm(s["root"]) in library
                for r in _photo_rows(conn, s["id"])]
    groups = defaultdict(list)
    for row in lib_rows:
        if run(row, False) in ("hashed", "reused"):
            groups[(row["size"], _sample_of(conn, row["id"]))].append(row)
    for members in groups.values():
        if len(members) > 1:
            for row in members:
                run(row, True)
    sizes = {r["size"] for r in lib_rows}
    for s in scans:
        if paths.norm(s["root"]) in backup and paths.norm(s["root"]) not in library:
            for row in _photo_rows(conn, s["id"]):
                if row["size"] in sizes:
                    run(row, False)
    return counts

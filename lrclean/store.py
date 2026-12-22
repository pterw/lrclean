"""The work database: frozen schema and the few write helpers."""

import os
import sqlite3
from datetime import datetime, timezone
from urllib.parse import quote

from lrclean import paths

TABLES: dict[str, tuple[str, ...]] = {
    "scan": ("id", "root", "kind", "started", "finished", "status"),
    "catalog": ("id", "scan_id", "source_path", "snapshot_path", "role", "status",
                "size", "mtime_ns", "db_version", "wal_bytes", "has_lock", "reason"),
    "record": ("catalog_id", "path_norm", "path_orig", "via", "ext",
               "capture_time", "is_sidecar", "catalog_file_id"),
    "catalog_root": ("catalog_id", "path_norm", "path_orig", "via"),
    "file": ("id", "scan_id", "volume", "path_norm", "path_orig", "ext", "size",
             "mtime_ns", "attrs", "placeholder", "container", "file_index",
             "nlink", "checked_at", "device"),
    "hash": ("file_id", "file_index", "size", "mtime_ns", "sample", "full",
             "hashed_at"),
    "image": ("catalog_id", "path_norm", "via", "pick", "developed", "settings"),
}

_INT_COLUMNS = {
    "id", "scan_id", "catalog_id", "file_id", "size", "mtime_ns", "wal_bytes",
    "has_lock", "is_sidecar", "catalog_file_id", "attrs", "placeholder",
    "file_index", "nlink", "device", "pick", "developed",
}


def _kind(col: str) -> str:
    """Return SQLite column type ('INTEGER' or 'TEXT') for column `col`."""
    return "INTEGER" if col in _INT_COLUMNS else "TEXT"


def _create_sql(table: str, columns: tuple[str, ...]) -> str:
    """Build and return `CREATE TABLE IF NOT EXISTS` SQL statement for `table`."""
    parts = []
    for col in columns:
        kind = _kind(col)
        is_key = col == "id" or (table == "hash" and col == "file_id")
        parts.append(f'"{col}" {kind}' + (" PRIMARY KEY" if is_key else ""))
    return f'CREATE TABLE IF NOT EXISTS "{table}" ({", ".join(parts)})'


class NotReady(Exception):
    """The work database is missing or lacks a frozen column."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def _connect_existing(db_path: str) -> sqlite3.Connection:
    """Open the given path without creation, reporting missing only for confirmed disappearance."""
    path = paths.fs_path(db_path).replace(os.sep, "/")
    # A UNC or extended path keeps both leading slashes after an empty URI authority.
    prefix = "file://" if path.startswith("//") else "file:"
    try:
        return sqlite3.connect(f"{prefix}{quote(path)}?mode=rw", uri=True)
    except sqlite3.OperationalError as exc:
        if getattr(exc, "sqlite_errorcode", 0) & 0xff == sqlite3.SQLITE_CANTOPEN:
            try:
                os.stat(paths.fs_path(db_path))
            except FileNotFoundError:
                raise NotReady("missing") from exc
            except OSError:
                pass  # Absence is unconfirmed. Preserve the SQLite failure below.
        raise


def open_existing(db_path: str, *, read_only: bool) -> sqlite3.Connection:
    """Open an existing work database at `db_path`, verify frozen columns, and return the connection.

    Raises `NotReady("missing")` when nothing exists at `db_path`, or `NotReady("older")` when any
    column of `TABLES` is absent. Never creates, migrates, changes journal mode, or commits.
    """
    if not os.path.exists(paths.fs_path(db_path)):
        raise NotReady("missing")
    has_wal = os.path.exists(paths.fs_path(db_path + "-wal"))
    conn = _connect_existing(db_path)
    try:
        if read_only and has_wal:
            conn.setconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, True)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON" if read_only else "PRAGMA synchronous=NORMAL")
        for table, columns in TABLES.items():
            have = {r["name"] for r in conn.execute(f'PRAGMA table_info("{table}")')}
            if not set(columns).issubset(have):
                raise NotReady("older")
    except BaseException:
        conn.close()
        raise
    return conn


def connect(db_path: str) -> sqlite3.Connection:
    """Open or create the SQLite work database at `db_path`, migrate schema, and return the connection."""
    folder = os.path.dirname(db_path)
    if folder:
        os.makedirs(paths.fs_path(folder), exist_ok=True)
    conn = sqlite3.connect(paths.fs_path(db_path))
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        for table, columns in TABLES.items():
            conn.execute(_create_sql(table, columns))
            have = {r["name"] for r in conn.execute(f'PRAGMA table_info("{table}")')}
            for col in columns:
                if col not in have:
                    conn.execute(f'ALTER TABLE "{table}" ADD COLUMN "{col}" {_kind(col)}')
        conn.commit()
    except BaseException:
        conn.close()
        raise
    return conn


def utc_now() -> str:
    """Return current UTC timestamp formatted as `YYYY-MM-DDTHH:MM:SSZ`."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def begin_scan(conn, root: str, kind: str, now=utc_now) -> int:
    """Insert and commit a running scan row for `root` and `kind`, returning its `scan_id`."""
    scan_id = insert_row(conn, "scan", root=root, kind=kind, started=now(),
                         finished="", status="running")
    conn.commit()
    return scan_id


def finish_scan(conn, scan_id: int, status: str, now=utc_now) -> None:
    """Update scan `scan_id` with `status` and finish timestamp and commit; returns None."""
    conn.execute('UPDATE "scan" SET status = ?, finished = ? WHERE id = ?',
                 (status, now(), scan_id))
    conn.commit()


def latest_scans(conn, kind: str) -> list[sqlite3.Row]:
    """Return the latest scan row per normalized root for `kind`, ordered by scan `id`."""
    newest: dict[str, sqlite3.Row] = {}
    for row in conn.execute('SELECT * FROM "scan" WHERE kind = ? ORDER BY id', (kind,)):
        newest[paths.norm(row["root"])] = row
    return sorted(newest.values(), key=lambda r: r["id"])


def latest_catalogs(conn) -> list[sqlite3.Row]:
    """Return every catalog row of the latest `catalogs` scans, ordered by catalog `id`."""
    ids = [s["id"] for s in latest_scans(conn, "catalogs")]
    if not ids:
        return []
    sql = f'SELECT * FROM "catalog" WHERE scan_id IN ({",".join("?" * len(ids))}) ORDER BY id'
    return conn.execute(sql, ids).fetchall()


def _check(table: str, values: dict) -> None:
    """Validate `table` name and column keys in `values`, raising `ValueError` if unknown; returns None."""
    if table not in TABLES:
        raise ValueError(f"unknown table: {table}")
    unknown = sorted(set(values) - set(TABLES[table]))
    if unknown:
        raise ValueError(f"unknown column for {table}: {unknown[0]}")


def _insert(conn, verb: str, table: str, values: dict) -> int:
    """Validate and execute `<verb> INTO <table>` for `values`, returning `lastrowid`."""
    _check(table, values)
    cols = list(values)
    names = ", ".join(f'"{c}"' for c in cols)
    marks = ", ".join("?" * len(cols))
    sql = f'{verb} INTO "{table}" ({names}) VALUES ({marks})'
    return conn.execute(sql, [values[c] for c in cols]).lastrowid


def insert_row(conn, table: str, **values) -> int:
    """Insert one row into `table` without committing and return `lastrowid`."""
    return _insert(conn, "INSERT", table, values)


def insert_many(conn, table: str, rows: list[dict]) -> None:
    """Validate and insert all `rows` into `table` and commit; returns None."""
    for row in rows:
        _check(table, row)
    for row in rows:
        _insert(conn, "INSERT", table, row)
    conn.commit()


def put_hash(conn, **values) -> None:
    """Insert or replace one row in `hash` keyed by `file_id` and commit; returns None."""
    if "file_id" not in values:
        raise ValueError("put_hash needs file_id")
    _insert(conn, "INSERT OR REPLACE", "hash", values)
    conn.commit()

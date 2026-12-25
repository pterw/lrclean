"""Verify the frozen work schema and how the store opens and updates it."""

from contextlib import chdir, closing
import hashlib
import os
import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from unittest import mock

import synth
from lrclean import paths, store

SCHEMA = {
    "scan": ["id", "root", "kind", "started", "finished", "status"],
    "catalog": ["id", "scan_id", "source_path", "snapshot_path", "role", "status",
                "size", "mtime_ns", "db_version", "wal_bytes", "has_lock", "reason"],
    "record": ["catalog_id", "path_norm", "path_orig", "via", "ext", "capture_time",
               "is_sidecar", "catalog_file_id"],
    "catalog_root": ["catalog_id", "path_norm", "path_orig", "via"],
    "file": ["id", "scan_id", "volume", "path_norm", "path_orig", "ext", "size",
             "mtime_ns", "attrs", "placeholder", "container", "file_index", "nlink",
             "checked_at", "device"],
    "hash": ["file_id", "file_index", "size", "mtime_ns", "sample", "full", "hashed_at"],
    "image": ["catalog_id", "path_norm", "via", "pick", "developed", "settings"],
}


class StoreTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = os.path.join(tmp.name, "sub", "work.db")
        self.conn = store.connect(self.db)
        self.addCleanup(self.conn.close)

    def other(self):
        conn = store.connect(self.db)
        self.addCleanup(conn.close)
        return conn

    def count(self, table):
        return self.other().execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]

    def test_connect_uses_wal_so_commits_do_not_wait_for_the_disk(self):
        """GIVEN a work database opened with store.connect,
        WHEN journal_mode is queried,
        THEN SQLite is in WAL mode."""
        self.assertEqual(self.conn.execute("PRAGMA journal_mode").fetchone()[0], "wal")

    def test_schema_is_exactly_the_frozen_tables_and_columns(self):
        """GIVEN a freshly initialized database,
        WHEN its tables and columns are inspected,
        THEN they match the frozen schema in store.TABLES."""
        tables = [r[0] for r in self.conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
        self.assertEqual(tables, sorted(SCHEMA))
        for table, columns in SCHEMA.items():
            found = [r["name"] for r in self.conn.execute(f'PRAGMA table_info("{table}")')]
            self.assertEqual(found, columns, table)
            self.assertEqual(list(store.TABLES[table]), columns)

    def test_image_pick_and_developed_are_integers_and_empty_stays_empty(self):
        """GIVEN the image table,
        WHEN pick and developed store None, -1, 0, 1 or an unknown column,
        THEN integers and NULL round-trip and bad columns raise ValueError."""
        types = {r["name"]: r["type"]
                 for r in self.conn.execute('PRAGMA table_info("image")')}
        self.assertEqual(types["pick"], "INTEGER")
        self.assertEqual(types["developed"], "INTEGER")
        for value in (None, -1, 0, 1):
            store.insert_row(self.conn, "image", catalog_id=1, path_norm="a",
                             via="", pick=value, developed=value)
        self.conn.commit()
        rows = self.conn.execute("SELECT pick, developed FROM image ORDER BY rowid")
        self.assertEqual([(r["pick"], r["developed"]) for r in rows],
                         [(None, None), (-1, -1), (0, 0), (1, 1)])
        with self.assertRaises(ValueError):
            store.insert_row(self.conn, "image", flag=1)

    def old_db(self, statements):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = os.path.join(tmp.name, "old.db")
        raw = sqlite3.connect(path)
        for sql in statements:
            raw.execute(sql)
        raw.commit()
        raw.close()
        return path

    def columns(self, conn, table):
        return [(r["name"], r["type"]) for r in conn.execute(f'PRAGMA table_info("{table}")')]

    def test_connect_adds_settings_to_an_old_image_table_keeping_its_row(self):
        """GIVEN an older image table lacking settings with an existing row,
        WHEN store.connect opens it twice,
        THEN settings TEXT is added idempotently keeping the row."""
        path = self.old_db([
            'CREATE TABLE image ("catalog_id" INTEGER, "path_norm" TEXT, "via" TEXT, '
            '"pick" INTEGER, "developed" INTEGER)',
            "INSERT INTO image VALUES (1, 'a', '', 0, 1)"])
        conn = store.connect(path)
        self.addCleanup(conn.close)
        self.assertEqual(self.columns(conn, "image")[-1], ("settings", "TEXT"))
        row = conn.execute("SELECT * FROM image").fetchall()
        self.assertEqual([tuple(r) for r in row], [(1, "a", "", 0, 1, None)])
        again = store.connect(path)
        self.addCleanup(again.close)
        self.assertEqual(self.columns(again, "image"), self.columns(conn, "image"))
        self.assertEqual([tuple(r) for r in again.execute("SELECT * FROM image")],
                         [(1, "a", "", 0, 1, None)])

    def test_connect_adds_every_missing_column_to_any_table_not_only_settings(self):
        """GIVEN older catalog, record and file tables missing frozen columns,
        WHEN store.connect opens them twice,
        THEN missing columns are added as NULL idempotently."""
        head = ('CREATE TABLE catalog ("id" INTEGER PRIMARY KEY, "scan_id" INTEGER, '
                '"source_path" TEXT, "snapshot_path" TEXT, "role" TEXT, "status" TEXT, '
                '"size" INTEGER, "mtime_ns" INTEGER, ')
        cases = {
            "catalog one column": (
                "catalog",
                head + '"db_version" TEXT, "wal_bytes" INTEGER)',
                "INSERT INTO catalog (id, scan_id) VALUES (7, 1)",
                "id", {"has_lock": "INTEGER"}),
            "catalog two columns": (
                "catalog",
                head + '"has_lock" INTEGER)',
                "INSERT INTO catalog (id, scan_id) VALUES (7, 1)",
                "id", {"db_version": "TEXT", "wal_bytes": "INTEGER"}),
            "record one column": (
                "record",
                'CREATE TABLE record ("catalog_id" INTEGER, "path_norm" TEXT, "path_orig" TEXT, '
                '"via" TEXT, "ext" TEXT, "capture_time" TEXT, "is_sidecar" INTEGER)',
                "INSERT INTO record (catalog_id, path_norm) VALUES (7, 'c:/shoot-a/IMG_0001.arw')",
                "catalog_id", {"catalog_file_id": "INTEGER"}),
            "file one column": (
                "file",
                'CREATE TABLE file ("id" INTEGER PRIMARY KEY, "scan_id" INTEGER, "volume" TEXT, '
                '"path_norm" TEXT, "path_orig" TEXT, "ext" TEXT, "size" INTEGER, '
                '"mtime_ns" INTEGER, "attrs" INTEGER, "placeholder" INTEGER, "container" TEXT, '
                '"file_index" INTEGER, "nlink" INTEGER, "checked_at" TEXT)',
                "INSERT INTO file (id, scan_id) VALUES (7, 1)",
                "id", {"device": "INTEGER"}),
        }
        last_columns = {"record": ("catalog_file_id", "INTEGER"),
                        "file": ("device", "INTEGER")}
        for name, (table, create, insert, key, missing) in cases.items():
            with self.subTest(name):
                path = self.old_db([create, insert])
                conn = store.connect(path)
                self.addCleanup(conn.close)
                got = dict(self.columns(conn, table))
                self.assertEqual(sorted(got), sorted(store.TABLES[table]))
                for col, kind in missing.items():
                    self.assertEqual(got[col], kind)
                if table in last_columns:
                    self.assertEqual(self.columns(conn, table)[-1], last_columns[table])
                cols = ", ".join(missing)
                self.assertEqual(
                    tuple(conn.execute(f"SELECT {key}, {cols} FROM {table}").fetchone()),
                    (7,) + (None,) * len(missing))
                again = store.connect(path)
                self.addCleanup(again.close)
                self.assertEqual(self.columns(again, table), self.columns(conn, table))
                self.assertEqual(again.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0], 1)

    def test_insert_row_rejects_unknown_table_and_column(self):
        """GIVEN an unknown table or column name,
        WHEN store.insert_row is called,
        THEN ValueError is raised."""
        with self.assertRaises(ValueError):
            store.insert_row(self.conn, "nope", id=1)
        with self.assertRaises(ValueError):
            store.insert_row(self.conn, "scan", bogus=1)

    def test_latest_scans_newest_per_root_and_roots_grouped_by_norm(self):
        """GIVEN multiple files scans across two spellings of one root plus a catalogs scan,
        WHEN latest_scans queries files,
        THEN only the newest id per normalized root returns (Rule 1)."""
        first = store.begin_scan(self.conn, "C:\\Shoot-A", "files")
        other = store.begin_scan(self.conn, "D:\\other", "files")
        newest = store.begin_scan(self.conn, "c:/shoot-a", "files")
        store.begin_scan(self.conn, "E:\\cats", "catalogs")
        ids = [r["id"] for r in store.latest_scans(self.conn, "files")]
        self.assertEqual(ids, [other, newest])
        self.assertNotIn(first, ids)

    def test_latest_catalogs_holds_every_status_of_the_newest_scan_per_root_in_id_order(self):
        """GIVEN catalogs scans of one root in two spellings, another root, and a files scan,
        WHEN latest_catalogs returns the catalogs of the newest scan per root,
        THEN every status is kept, older and files scans are dropped, and rows are ordered by id."""
        first_root = store.begin_scan(self.conn, "C:\\cats", "catalogs")
        second_root = store.begin_scan(self.conn, "D:\\cats", "catalogs")
        newest_first_root = store.begin_scan(self.conn, "c:/cats", "catalogs")
        files = store.begin_scan(self.conn, "E:\\photos", "files")
        rows = [
            ("stale", first_root, "ok"),
            ("first", newest_first_root, "unreadable"),
            ("second", second_root, "empty"),
            ("third", newest_first_root, "ok"),
            ("files", files, "ok"),
        ]
        for source, scan_id, status in rows:
            store.insert_row(self.conn, "catalog", scan_id=scan_id, source_path=source,
                             role="shoot", status=status)
        self.conn.commit()
        self.assertGreater(newest_first_root, second_root)
        got = store.latest_catalogs(self.conn)
        self.assertEqual([r["source_path"] for r in got], ["first", "second", "third"])

    def test_begin_and_finish_scan_are_visible_to_a_second_connection(self):
        """GIVEN begin_scan and finish_scan calls,
        WHEN a second connection reads scan,
        THEN running and complete statuses with timestamps are immediately visible."""
        scan_id = store.begin_scan(self.conn, "c:/a", "files", now=lambda: "t0")
        seen = self.other().execute("SELECT * FROM scan").fetchone()
        self.assertEqual((seen["status"], seen["started"]), ("running", "t0"))
        store.finish_scan(self.conn, scan_id, "complete", now=lambda: "t1")
        seen = self.other().execute("SELECT * FROM scan").fetchone()
        self.assertEqual((seen["status"], seen["finished"]), ("complete", "t1"))

    def test_insert_many_commits(self):
        """GIVEN multiple catalog_root row dicts,
        WHEN store.insert_many executes,
        THEN a second connection immediately sees all inserted rows."""
        store.insert_many(self.conn, "catalog_root", [
            {"catalog_id": 1, "path_norm": "c:/a", "path_orig": "C:/a", "via": "absolute"},
            {"catalog_id": 2, "path_norm": "c:/b", "path_orig": "C:/b", "via": "absolute"}])
        self.assertEqual(self.count("catalog_root"), 2)

    def test_insert_many_with_a_bad_row_leaves_nothing_pending(self):
        """GIVEN a batch containing a bad column after a valid row,
        WHEN store.insert_many raises ValueError,
        THEN zero rows commit and no transaction remains open."""
        with self.assertRaises(ValueError):
            store.insert_many(self.conn, "catalog_root", [
                {"catalog_id": 1, "path_norm": "c:/a"}, {"bogus": 1}])
        self.assertFalse(self.conn.in_transaction)
        self.conn.commit()
        self.assertEqual(self.count("catalog_root"), 0)

    def test_put_hash_without_file_id_raises(self):
        """GIVEN store.put_hash called without file_id,
        WHEN executed,
        THEN ValueError is raised and no hash row is written."""
        with self.assertRaises(ValueError):
            store.put_hash(self.conn, sample="x")
        self.assertEqual(self.count("hash"), 0)

    def test_put_hash_commits_and_replaces_by_file_id(self):
        """GIVEN two put_hash calls for the same file_id,
        WHEN a second connection queries hash,
        THEN the committed second row replaces the first."""
        store.put_hash(self.conn, file_id=1, sample="s1")
        store.put_hash(self.conn, file_id=1, sample="s2")
        rows = self.other().execute("SELECT * FROM hash").fetchall()
        self.assertEqual([r["sample"] for r in rows], ["s2"])

    def test_insert_row_needs_caller_commit(self):
        """GIVEN an insert_row call without commit,
        WHEN a second connection checks before and after commit,
        THEN the row is visible only after caller commit."""
        new_id = store.insert_row(self.conn, "scan", root="c:/a", kind="files")
        self.assertEqual(new_id, 1)
        self.assertEqual(self.count("scan"), 0)
        self.conn.commit()
        self.assertEqual(self.count("scan"), 1)

    def test_utc_now_is_iso_seconds(self):
        """GIVEN the current UTC time,
        WHEN store.utc_now formats it,
        THEN it produces ISO-8601 seconds matching UTC within five seconds."""
        text = store.utc_now()
        self.assertRegex(text, r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        parsed = datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        gap = abs((datetime.now(timezone.utc) - parsed).total_seconds())
        self.assertLess(gap, 5)


class ConnectTests(unittest.TestCase):
    def test_connect_and_open_existing_use_the_database_in_a_long_folder(self):
        """GIVEN a work database in a folder whose path is longer than 247 characters,
        WHEN store.connect creates it and store.open_existing opens it read-only,
        THEN both reach the same database through the path rule (Rule 4, #21)."""
        root = synth.long_tree(self)
        folder = os.path.join(root, *["d" * 40] * 6)
        path = os.path.join(folder, "work.db")
        self.assertGreater(len(folder), 247)
        conn = store.connect(path)
        try:
            store.begin_scan(conn, "C:\\shoot-a", "catalogs", now=lambda: "t")
        finally:
            conn.close()
        existing = store.open_existing(path, read_only=True)
        try:
            self.assertEqual(existing.execute('SELECT root FROM "scan"').fetchone()[0], "C:\\shoot-a")
        finally:
            existing.close()


class _SpyConn:
    """Connection proxy that records close calls while forwarding all other operations."""

    def __init__(self, inner, closed):
        object.__setattr__(self, "_inner", inner)
        object.__setattr__(self, "_closed", closed)

    def __getattr__(self, name):
        return getattr(self._inner, name)

    def __setattr__(self, name, value):
        setattr(self._inner, name, value)

    def close(self):
        self._closed.append(True)
        self._inner.close()


def _plain_long(target) -> bool:
    """True for a path that Windows cannot open with long paths off: no prefix, and 260 characters or more."""
    return isinstance(target, str) and not target.startswith("\\\\?\\") and len(target) >= 260


class OpenExistingTests(unittest.TestCase):
    def long_database(self, *suffixes) -> str:
        """Make an empty file for the database and each suffix, all over 260 characters; return the database path."""
        path = os.path.join(synth.long_tree(self), *["d" * 40] * 6, "work.db")
        self.assertGreater(len(path), 260)
        os.makedirs(paths.fs_path(os.path.dirname(path)))
        for suffix in ("", *suffixes):
            with open(paths.fs_path(path + suffix), "wb"):
                pass
        return path

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.top = tmp.name

    def db_bytes(self, path):
        with open(path, "rb") as handle:
            return handle.read()

    def sha256(self, path):
        return hashlib.sha256(self.db_bytes(path)).hexdigest()

    def make_db(self, name, *, drop_column=None, extra_column=False):
        path = os.path.join(self.top, name)
        conn = store.connect(path)
        conn.close()
        if drop_column:
            table, col = drop_column
            cols = [c for c in store.TABLES[table] if c != col]
            raw = sqlite3.connect(path)
            raw.execute(f'CREATE TABLE "{table}_old" AS SELECT {", ".join(cols)} FROM "{table}"')
            raw.execute(f'DROP TABLE "{table}"')
            raw.execute(f'ALTER TABLE "{table}_old" RENAME TO "{table}"')
            raw.commit()
            raw.close()
        if extra_column:
            raw = sqlite3.connect(path)
            raw.execute('ALTER TABLE "scan" ADD COLUMN "extra_col" TEXT')
            raw.commit()
            raw.close()
        return path

    def test_open_existing_missing_raises_not_ready_without_creating_file(self):
        """GIVEN a missing database or one removed just after its existence check,
        WHEN either existing-database mode opens it,
        THEN the store reports it missing and leaves both the path and its parent as found."""
        exists = os.path.exists
        for read_only in (True, False):
            for vanished in (False, True):
                with self.subTest(read_only=read_only, vanished=vanished):
                    path = (self.make_db(f"vanish-{read_only}.db") if vanished
                            else os.path.join(self.top, "missing", "work.db"))
                    removed = []

                    def first_check(candidate):
                        present = exists(candidate)
                        if candidate == path and vanished and not removed:
                            self.assertTrue(present)
                            os.remove(path)
                            removed.append(path)
                        return present

                    with mock.patch.object(os.path, "exists", side_effect=first_check):
                        with self.assertRaises(store.NotReady) as caught:
                            store.open_existing(path, read_only=read_only)
                    self.assertEqual(removed, [path] if vanished else [])
                    self.assertEqual((caught.exception.reason, exists(path)), ("missing", False))
                    self.assertEqual(exists(os.path.dirname(path)), vanished)

    def test_open_existing_older_or_zero_byte_raises_not_ready_and_keeps_bytes(self):
        """GIVEN an older database missing a frozen column or a zero-byte file,
        WHEN store.open_existing is called in read or write mode,
        THEN NotReady('older') is raised and file bytes stay unchanged."""
        missing_col = self.make_db("older.db", drop_column=("image", "settings"))
        empty = os.path.join(self.top, "empty.db")
        with open(empty, "wb"):
            pass
        for label, path in (("missing column", missing_col), ("zero-byte file", empty)):
            for read_only in (True, False):
                with self.subTest(case=label, read_only=read_only):
                    before = self.db_bytes(path)
                    with self.assertRaises(store.NotReady) as caught:
                        store.open_existing(path, read_only=read_only)
                    self.assertEqual(caught.exception.reason, "older")
                    self.assertEqual(self.db_bytes(path), before)

    def test_open_existing_accepts_extra_columns(self):
        """GIVEN databases with extra columns and a distinct marker at each path,
        WHEN both existing-database modes open their legal path spellings,
        THEN each reads its own marker, even with URI punctuation or a long extended path."""
        names = ["plain.db", "a space.db", "a#b%c&d=e+f;g.db", "café-📷.db"]
        if os.name == "nt":
            extended = "\\\\?\\" + self.top
            names.extend([os.path.join(extended, "short.db"),
                          os.path.join(extended, *["long-part" * 4] * 8, "long.db")])
            self.assertGreater(len(names[-1]), 260)
        with chdir(self.top):
            for marker, name in enumerate(names, 1):
                path = self.make_db(name, extra_column=True)
                with closing(sqlite3.connect(path)) as setup:
                    setup.execute('INSERT INTO "scan" (id) VALUES (?)', (marker,))
                    setup.commit()
                for read_only in (True, False):
                    with self.subTest(name=name, read_only=read_only):
                        spelling = name if marker == 1 else path
                        with closing(store.open_existing(spelling, read_only=read_only)) as conn:
                            self.assertEqual(conn.execute('SELECT id FROM "scan"').fetchone()[0], marker)

    def test_open_existing_read_only_leaves_crash_left_wal_and_db_byte_identical_and_refuses_writes(self):
        """GIVEN a WAL database with a committed row left uncheckpointed in -wal (with and without -shm),
        WHEN store.open_existing opens it with read_only=True,
        THEN the committed row is readable, writes fail, and db and -wal remain byte-identical."""
        for remove_shm in (False, True):
            with self.subTest(remove_shm=remove_shm):
                path = self.make_db(f"wal-{remove_shm}.db")
                writer = sqlite3.connect(path)
                writer.setconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, True)
                writer.execute("PRAGMA journal_mode=WAL")
                store.begin_scan(writer, "c:/shoot-a", "catalogs", now=lambda: "t")
                writer.close()
                wal = path + "-wal"
                shm = path + "-shm"
                self.assertTrue(os.path.exists(wal) and os.path.getsize(wal) > 0)
                if remove_shm and os.path.exists(shm):
                    os.remove(shm)
                before_db, before_wal = self.sha256(path), self.sha256(wal)
                conn = store.open_existing(path, read_only=True)
                try:
                    rows = conn.execute('SELECT root FROM "scan"').fetchall()
                    self.assertEqual([r["root"] for r in rows], ["c:/shoot-a"])
                    with self.assertRaises(sqlite3.OperationalError):
                        conn.execute('INSERT INTO "scan" (root, kind, started, finished, status) '
                                     "VALUES ('x', 'y', '', '', 'ok')")
                finally:
                    conn.close()
                self.assertEqual((self.sha256(path), self.sha256(wal)), (before_db, before_wal))

    def test_open_existing_write_mode_sets_synchronous_normal_and_allows_writes(self):
        """GIVEN an existing valid database,
        WHEN store.open_existing opens it with read_only=False,
        THEN query_only is off, synchronous is NORMAL, and writes succeed."""
        path = self.make_db("rw.db")
        conn = store.open_existing(path, read_only=False)
        try:
            self.assertEqual(conn.execute("PRAGMA query_only").fetchone()[0], 0)
            self.assertEqual(conn.execute("PRAGMA synchronous").fetchone()[0], 1)
            scan_id = store.begin_scan(conn, "c:/a", "files", now=lambda: "t")
            self.assertEqual(scan_id, 1)
        finally:
            conn.close()

    def test_open_existing_closes_connection_on_error_and_propagates_database_error(self):
        """GIVEN a directory, a non-SQLite file, or an exception after sqlite3.connect,
        WHEN store.open_existing is called,
        THEN any opened connection is closed before DatabaseError or the error propagates."""
        folder = os.path.join(self.top, "dir.db")
        os.makedirs(folder)
        garbage = os.path.join(self.top, "garbage.db")
        with open(garbage, "wb") as handle:
            handle.write(b"not a sqlite database")
        for label, path in (("folder", folder), ("not sqlite", garbage)):
            for read_only in (True, False):
                with self.subTest(case=label, read_only=read_only):
                    with self.assertRaises(sqlite3.DatabaseError) as caught:
                        store.open_existing(path, read_only=read_only)
                    self.assertNotIsInstance(caught.exception, store.NotReady)
        self.assertEqual(self.db_bytes(garbage), b"not a sqlite database")

        for code, stat_error in ((sqlite3.SQLITE_BUSY, FileNotFoundError()),
                                 (sqlite3.SQLITE_CANTOPEN, PermissionError())):
            with self.subTest(connect_error=code):
                error = sqlite3.OperationalError("synthetic connect failure")
                error.sqlite_errorcode = code
                with (
                    mock.patch.object(os.path, "exists", return_value=True),
                    mock.patch.object(sqlite3, "connect", side_effect=error),
                    mock.patch.object(os, "stat", side_effect=stat_error),
                ):
                    with self.assertRaises(sqlite3.OperationalError) as caught:
                        store.open_existing(garbage, read_only=True)
                self.assertIs(caught.exception, error)

        older = self.make_db("close-check.db", drop_column=("image", "settings"))
        closed = []
        real_connect = sqlite3.connect
        with mock.patch("lrclean.store.sqlite3.connect",
                        side_effect=lambda *a, **kw: _SpyConn(real_connect(*a, **kw), closed)):
            with self.assertRaises(store.NotReady):
                store.open_existing(older, read_only=True)
        self.assertEqual(closed, [True])

    def test_long_stat_distinguishes_sqlite_cantopen_from_a_missing_database(self):
        """GIVEN an existing database at a path over 260 characters where SQLite reports SQLITE_CANTOPEN and
        only an unprefixed stat fails,
        WHEN store._connect_existing opens it,
        THEN it raises SQLite's error instead of reporting the database missing (#21)."""
        path = self.long_database()
        error = sqlite3.OperationalError("synthetic connect failure")
        error.sqlite_errorcode = sqlite3.SQLITE_CANTOPEN
        real_stat = os.stat

        def stat(target, *args, **kwargs):
            if _plain_long(target):
                raise FileNotFoundError(target)
            return real_stat(target, *args, **kwargs)

        with mock.patch.object(store.sqlite3, "connect", side_effect=error), \
                mock.patch.object(store.os, "stat", side_effect=stat):
            with self.assertRaises(sqlite3.OperationalError) as caught:
                store._connect_existing(path)
        self.assertIs(caught.exception, error)

    def test_long_read_only_open_detects_the_wal_before_connecting(self):
        """GIVEN a database and its -wal file at paths over 260 characters, where an unprefixed existence check
        sees nothing,
        WHEN store.open_existing opens it read_only,
        THEN the -wal is found through the path rule and SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE is set once (#21)."""
        path = self.long_database("-wal")
        conn = mock.MagicMock()
        real_exists = os.path.exists

        def exists(target):
            return not _plain_long(target) and real_exists(target)

        with mock.patch.object(store, "TABLES", {}), \
                mock.patch.object(store.sqlite3, "connect", return_value=conn), \
                mock.patch.object(store.os.path, "exists", side_effect=exists):
            opened = store.open_existing(path, read_only=True)
        self.assertIs(opened, conn)
        conn.setconfig.assert_called_once_with(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, True)


if __name__ == "__main__":
    unittest.main()

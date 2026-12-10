import hashlib
import io
import os
import tempfile
import unittest
import unittest.mock

from lrclean import backups, classify, hashing, paths, store


class Fixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = self.tmp.name
        self.conn = store.connect(os.path.join(self.dir, "work.db"))
        self.addCleanup(self.conn.close)
        self.opened = []

    def opener(self, path):
        self.opened.append(os.path.basename(path))
        return hashing.open_binary(path)

    def write(self, rel, data):
        full = os.path.join(self.dir, "data", rel)
        os.makedirs(paths.fs_path(os.path.dirname(full)), exist_ok=True)
        with open(paths.fs_path(full), "wb") as handle:
            handle.write(data)
        return full

    def add_scan(self, root, status="complete"):
        scan_id = store.begin_scan(self.conn, root, "files")
        store.finish_scan(self.conn, scan_id, status)
        return scan_id

    def add_file(self, scan_id, full, placeholder=0, ext=None):
        st = os.stat(paths.fs_path(full))
        file_id = store.insert_row(
            self.conn, "file", scan_id=scan_id, volume=paths.volume(full),
            path_norm=paths.norm(full), path_orig=full,
            ext=ext or full.rsplit(".", 1)[-1].lower(), size=st.st_size,
            mtime_ns=st.st_mtime_ns, attrs=0, placeholder=placeholder, container="",
            file_index=paths.signed64(st.st_ino), nlink=1, checked_at="t")
        self.conn.commit()
        return self.row(file_id)

    def row(self, file_id):
        return self.conn.execute('SELECT * FROM "file" WHERE id = ?', (file_id,)).fetchone()

    def hash_row(self, row):
        return self.conn.execute('SELECT * FROM "hash" WHERE file_id = ?', (row["id"],)).fetchone()

    def root(self, name, files, status="complete"):
        """Make `files` (name -> bytes) under data/<name> and a scan of it; returns rows."""
        base = os.path.join(self.dir, "data", name)
        scan_id = self.add_scan(base, status)
        return base, [self.add_file(scan_id, self.write(f"{name}/{n}", d)) for n, d in files.items()]

    def run_all(self, library, backup=(), **kw):
        return hashing.hash_files(self.conn, library_roots=list(library),
                                  backup_roots=list(backup), opener=self.opener, **kw)


class HashFunctionsTest(Fixture):
    def sample(self, data, name="a.arw"):
        full = self.write(name, data)
        return hashing.sample_hash(full, len(data))

    def test_sample_ignores_middle_bytes_but_full_sees_them_rule_8(self):
        """GIVEN two 300 KB files differing only in middle bytes
        WHEN sample_hash and full_hash run
        THEN sample hashes match while full hashes differ (Rule 8)."""
        size = 300 * 1024
        a = b"a" * size
        b = a[:100000] + b"X" + a[100001:]
        self.assertEqual(self.sample(a, "a.arw"), self.sample(b, "b.arw"))
        self.assertNotEqual(hashing.full_hash(self.write("a.arw", a)),
                            hashing.full_hash(self.write("b.arw", b)))

    def test_sample_differs_on_first_bytes_rule_8(self):
        """GIVEN files differing in their first byte or size
        WHEN sample_hash runs
        THEN sample hashes differ (Rule 8)."""
        self.assertNotEqual(self.sample(b"x" + b"a" * 200000, "a.arw"),
                            self.sample(b"y" + b"a" * 200000, "b.arw"))
        self.assertNotEqual(self.sample(b"a" * 100, "c.arw"), self.sample(b"a" * 101, "d.arw"))

    def test_files_up_to_128kb_are_covered_whole_rule_8(self):
        """GIVEN two 128 KB files differing near the middle
        WHEN sample_hash runs
        THEN sample hashes differ because files up to 128 KB are read whole (Rule 8)."""
        a = bytes(range(256)) * 512
        b = a[:70000] + b"X" + a[70001:]
        self.assertEqual(len(a), 128 * 1024)
        self.assertNotEqual(self.sample(a, "a.arw"), self.sample(b, "b.arw"))

    def test_full_hash_is_sha256_of_the_bytes(self):
        """GIVEN random bytes over 2 MB
        WHEN full_hash runs
        THEN the result equals hashlib.sha256 hex digest (Rule 8)."""
        data = os.urandom(2 * 1024 * 1024 + 17)
        self.assertEqual(hashing.full_hash(self.write("a.arw", data)), hashlib.sha256(data).hexdigest())

    def test_open_binary_is_read_only(self):
        """GIVEN a file opened with open_binary
        WHEN write is attempted
        THEN UnsupportedOperation is raised (Rule 15)."""
        with hashing.open_binary(self.write("a.arw", b"x")) as handle:
            with self.assertRaises(io.UnsupportedOperation):
                handle.write(b"y")

    def test_long_path_is_hashed_through_fs_path_rule_4(self):
        """GIVEN a photo at a path exceeding LONG_LIMIT
        WHEN hash_one runs with want_full=True
        THEN the file is hashed with its SHA-256 stored (Rule 4)."""
        rel = "/".join(["d" * 100] * 3) + "/IMG_0001.ARW"
        full = self.write(rel, b"abc")
        self.assertGreater(len(full), paths.LONG_LIMIT)
        scan_id = self.add_scan(os.path.join(self.dir, "data"))
        row = self.add_file(scan_id, full)
        self.assertEqual(hashing.hash_one(self.conn, row, want_full=True), "hashed")
        self.assertEqual(self.hash_row(row)["full"], hashlib.sha256(b"abc").hexdigest())

    def test_open_binary_and_restat_use_fs_path_rule_4(self):
        r"""GIVEN a photo at a path exceeding LONG_LIMIT
        WHEN hash_one runs
        THEN both stat and open receive the \\?\ fs_path (Rule 4)."""
        rel = "/".join(["d" * 100] * 3) + "/IMG_0001.ARW"
        full = self.write(rel, b"abc")
        row = self.add_file(self.add_scan(os.path.join(self.dir, "data")), full)
        seen = []

        def stat(path):
            seen.append(path)
            return os.stat(path)

        with unittest.mock.patch("builtins.open", wraps=open) as spy:
            self.assertEqual(hashing.hash_one(self.conn, row, want_full=True, stat=stat), "hashed")
        self.assertEqual(seen, [paths.fs_path(full)])
        self.assertTrue(seen[0].startswith("\\\\?\\"))
        self.assertTrue(all(c.args[0] == paths.fs_path(full) for c in spy.call_args_list))


class HashOneTest(Fixture):
    def one(self, row, **kw):
        kw.setdefault("want_full", False)
        return hashing.hash_one(self.conn, row, opener=self.opener, **kw)

    def setUp(self):
        super().setUp()
        _, (self.row_a,) = self.root("r", {"IMG_0001.ARW": b"a" * 500})

    def test_hashed_then_reused_then_upgraded_to_full_rule_9(self):
        """GIVEN a file row hashed first without then with want_full
        WHEN hash_one repeats
        THEN sample is reused without reopening, then upgraded to full, then full is reused (Rule 9)."""
        self.assertEqual(self.one(self.row_a), "hashed")
        self.assertIsNone(self.hash_row(self.row_a)["full"])
        self.assertEqual(self.one(self.row_a), "reused")
        self.assertEqual(self.opened, ["IMG_0001.ARW"])
        self.assertEqual(self.one(self.row_a, want_full=True), "hashed")
        row = self.hash_row(self.row_a)
        self.assertTrue(row["sample"] and row["full"])
        self.assertEqual(self.one(self.row_a, want_full=True), "reused")

    def test_placeholder_row_is_never_opened_rule_7(self):
        """GIVEN a file row marked placeholder=1
        WHEN hash_one runs
        THEN it returns skipped_placeholder without calling stat or opener and writes no hash row (Rule 7)."""
        scan_id = self.row_a["scan_id"]
        row = self.add_file(scan_id, self.write("r/P.ARW", b"p"), placeholder=1)

        def boom(path):
            raise AssertionError("opened")

        self.assertEqual(hashing.hash_one(self.conn, row, want_full=True, opener=boom,
                                          stat=boom), "skipped_placeholder")
        self.assertIsNone(self.hash_row(row))

    def test_stat_placeholder_attribute_skips_without_opening_rule_7(self):
        """GIVEN an already-hashed file whose fresh stat reports placeholder attribute 0x400000
        WHEN hash_one runs
        THEN it returns skipped_placeholder without reopening and deletes the stored hash (Rule 7 / Rule 9)."""
        def stat(path):
            real = os.stat(path)
            return type("S", (), {"st_file_attributes": 0x400000, "st_size": real.st_size,
                                  "st_mtime_ns": real.st_mtime_ns, "st_ino": real.st_ino})()

        self.assertEqual(self.one(self.row_a), "hashed")
        self.assertIsNotNone(self.hash_row(self.row_a))
        self.assertEqual(self.one(self.row_a, stat=stat), "skipped_placeholder")
        self.assertFalse(self.conn.in_transaction)
        self.assertEqual(self.opened, ["IMG_0001.ARW"])
        self.assertIsNone(self.hash_row(self.row_a))

    def test_replaced_file_with_same_size_and_mtime_is_changed_rule_9(self):
        """GIVEN a hashed file replaced on disk with same size and mtime but a new inode
        WHEN hash_one runs
        THEN it returns changed and deletes the stale hash row (Rule 9)."""
        self.one(self.row_a)
        path = self.row_a["path_orig"]
        other = path + ".new"
        with open(other, "wb") as handle:
            handle.write(b"b" * 500)
        os.utime(other, ns=(self.row_a["mtime_ns"], self.row_a["mtime_ns"]))
        os.replace(other, path)
        replacement = os.stat(path)
        self.assertEqual(replacement.st_size, self.row_a["size"])
        self.assertEqual(replacement.st_mtime_ns, self.row_a["mtime_ns"])
        self.assertNotEqual(paths.signed64(replacement.st_ino), self.row_a["file_index"])
        self.assertIsNotNone(self.hash_row(self.row_a))
        self.assertEqual(self.one(self.row_a, want_full=True), "changed")
        self.assertFalse(self.conn.in_transaction)
        self.assertIsNone(self.hash_row(self.row_a))

    def test_hash_row_stale_in_any_column_is_not_trusted_rule_9(self):
        """GIVEN a stored hash row with one changed size, mtime_ns, or file_index
        WHEN hash_one requests both hashes
        THEN it recomputes both digests from the file (Rule 9)."""
        columns = ("size", "mtime_ns", "file_index")
        data = b"a" * 500
        for column in columns:
            with self.subTest(column=column):
                _, (row,) = self.root(column, {"IMG_0001.ARW": data})
                self.assertEqual(len({row[key] for key in columns}), len(columns))
                self.assertEqual(self.one(row, want_full=True), "hashed")
                self.conn.execute(f'UPDATE "hash" SET {column} = {column} + 1 WHERE file_id = ?',
                                  (row["id"],))
                stale = self.hash_row(row)
                self.assertEqual([key for key in columns if stale[key] != row[key]], [column])
                self.opened.clear()

                self.assertEqual(self.one(row, want_full=True), "hashed")
                self.assertEqual(self.opened, ["IMG_0001.ARW", "IMG_0001.ARW"])
                fresh = self.hash_row(row)
                self.assertEqual(tuple(fresh[key] for key in columns), tuple(row[key] for key in columns))
                self.assertEqual(fresh["sample"], hashlib.sha256(b"500:" + data).hexdigest())
                self.assertEqual(fresh["full"], hashlib.sha256(data).hexdigest())

    def test_file_row_differing_in_any_column_from_stat_is_changed_rule_9(self):
        """GIVEN a cached hash and a file row with one fact differing from disk
        WHEN hash_one checks the file again
        THEN it reports changed and drops the cached hash without reading the file (Rule 9)."""
        columns = ("size", "mtime_ns", "file_index")
        for column in columns:
            with self.subTest(column=column):
                _, (before,) = self.root(column, {"IMG_0001.ARW": b"a" * 500})
                self.assertEqual(len({before[key] for key in columns}), len(columns))
                self.assertEqual(self.one(before), "hashed")
                self.assertIsNotNone(self.hash_row(before))
                self.conn.execute(f'UPDATE "file" SET {column} = {column} + 1 WHERE id = ?',
                                  (before["id"],))
                self.conn.commit()
                row = self.row(before["id"])
                self.assertEqual([key for key in columns if row[key] != before[key]], [column])
                self.opened.clear()

                self.assertEqual(self.one(row), "changed")
                self.assertEqual(self.opened, [])
                self.assertFalse(self.conn.in_transaction)
                self.assertIsNone(self.hash_row(row))

    def test_unsigned_stat_inode_matches_signed_file_index_rule_9(self):
        """GIVEN stat reports an inode above 2**63 whose signed value is in the file row
        WHEN hash_one checks the row against stat
        THEN it hashes the file and retains the signed index in SQLite (Rules 9 and 10)."""
        big = 2**63 + 5
        signed = -(2**63) + 5
        self.conn.execute('UPDATE "file" SET file_index = ? WHERE id = ?',
                          (signed, self.row_a["id"]))
        row = self.row(self.row_a["id"])

        def stat(path):
            real = os.stat(path)
            return type("S", (), {"st_file_attributes": 0, "st_size": real.st_size,
                                  "st_mtime_ns": real.st_mtime_ns, "st_ino": big})()

        self.assertEqual(self.one(row, stat=stat), "hashed")
        self.assertEqual(self.hash_row(row)["file_index"], signed)

    def test_oserror_is_unreadable_and_writes_nothing(self):
        """GIVEN an opener raising PermissionError
        WHEN hash_one runs
        THEN it returns unreadable and stores no hash row (Phase A hashing)."""
        def bad(path):
            raise PermissionError("denied")

        self.assertEqual(hashing.hash_one(self.conn, self.row_a, want_full=False, opener=bad),
                         "unreadable")
        self.assertIsNone(self.hash_row(self.row_a))

    def test_stat_failing_with_file_not_found_is_unreadable_and_nothing_opened(self):
        """GIVEN stat raising FileNotFoundError
        WHEN hash_one runs
        THEN it returns unreadable without opening the file or writing a hash row (Phase A hashing)."""
        def gone(path):
            raise FileNotFoundError(path)

        self.assertEqual(self.one(self.row_a, stat=gone), "unreadable")
        self.assertEqual(self.opened, [])
        self.assertIsNone(self.hash_row(self.row_a))


class HashFilesTest(Fixture):
    def test_unique_files_sampled_collisions_full_same_size_alone_nothing_rule_8(self):
        """GIVEN library files with unique sizes, a same-size sample mismatch, and a same-size sample collision
        WHEN hash_files runs
        THEN all are sampled and only the sample collision is full-hashed (Rule 8 / Rule 9)."""
        size = 200 * 1024
        base = b"a" * size
        twin = base[:100000] + b"X" + base[100001:]
        lib, rows = self.root("lib", {
            "1.ARW": base, "2.ARW": twin, "3.ARW": b"z" + base[1:], "4.ARW": b"tiny"})
        counts = self.run_all([lib])
        fulls = [self.hash_row(r)["full"] for r in rows]
        self.assertEqual([f is not None for f in fulls], [True, True, False, False])
        self.assertNotEqual(fulls[0], fulls[1])
        self.assertTrue(all(self.hash_row(r)["sample"] for r in rows))
        self.assertEqual((counts["sampled"], counts["full"]), (4, 2))

    def test_non_photo_rows_are_not_taken(self):
        """GIVEN library rows containing a sidecar .xmp and a photo .ARW
        WHEN hash_files runs
        THEN only the photo row is sampled (Rule 9 / Phase A hashing)."""
        lib, rows = self.root("lib", {"a.xmp": b"x", "b.ARW": b"y"})
        self.assertEqual(self.run_all([lib])["sampled"], 1)
        self.assertIsNone(self.hash_row(rows[0]))

    def test_backup_sampled_only_on_library_size_match_and_never_full_rule_9(self):
        """GIVEN backup files matching and not matching library file sizes
        WHEN hash_files runs
        THEN only the size-matching backup file is sampled and no backup file is full-hashed (Rule 9)."""
        lib, _ = self.root("lib", {"1.ARW": b"a" * 100})
        bak, rows = self.root("bak", {"2.ARW": b"a" * 100, "3.ARW": b"b" * 101})
        counts = self.run_all([lib], [bak])
        self.assertEqual(self.opened.count("3.ARW"), 0)
        self.assertIsNone(self.hash_row(rows[1]))
        match = self.hash_row(rows[0])
        self.assertTrue(match["sample"])
        self.assertIsNone(match["full"])
        self.assertEqual((counts["sampled"], counts["full"]), (2, 0))

    def test_unlisted_and_incomplete_roots_contribute_nothing_rule_9(self):
        """GIVEN a partial latest scan on a configured root and an unconfigured complete root
        WHEN hash_files runs
        THEN neither contributes any hashed files (Rule 1 / Rule 9)."""
        old = self.add_scan(os.path.join(self.dir, "data", "lib"))
        self.add_file(old, self.write("lib/1.ARW", b"a"))
        lib, _ = self.root("lib", {"1.ARW": b"a"}, status="partial")
        self.root("other", {"2.ARW": b"b"})
        self.assertEqual(self.run_all([lib]), dict.fromkeys(
            ("sampled", "full", "skipped_placeholder", "changed", "unreadable", "reused"), 0))
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM "hash"').fetchone()[0], 0)
        self.assertNotIn("2.ARW", self.opened)

    def test_placeholder_rows_are_counted_and_never_opened_rule_7(self):
        """GIVEN a library scan containing a normal photo and a placeholder row
        WHEN hash_files runs
        THEN the placeholder is counted in skipped_placeholder and never opened (Rule 7)."""
        lib, _ = self.root("lib", {"1.ARW": b"a"})
        scan_id = store.latest_scans(self.conn, "files")[0]["id"]
        self.add_file(scan_id, self.write("lib/P.ARW", b"p"), placeholder=1)
        counts = self.run_all([lib])
        self.assertEqual((counts["sampled"], counts["skipped_placeholder"]), (1, 1))
        self.assertNotIn("P.ARW", self.opened)

    def placeholder_stat(self, target):
        """os.stat, but `target` reports the online-only placeholder attribute."""
        def stat(path):
            real = os.stat(path)
            if paths.norm(path) != paths.norm(target):
                return real
            return type("S", (), {"st_file_attributes": 0x400000, "st_size": real.st_size,
                                  "st_mtime_ns": real.st_mtime_ns, "st_ino": real.st_ino})()
        return stat

    def test_file_that_became_a_placeholder_loses_its_stored_hash_rule_7(self):
        """GIVEN hashed backup and twin library files where one becomes an online-only placeholder
        WHEN hash_files reruns
        THEN its hash row is dropped, clearing the backup match and moving twins to not_compared (Rule 7 / Rule 9)."""
        lib, (lib_row,) = self.root("lib", {"2020/IMG_0001.ARW": b"a" * 500})
        bak, (bak_row,) = self.root("bak", {"x/IMG_0001.ARW": b"a" * 500})
        self.assertNotEqual(lib_row["id"], bak_row["id"])

        def year():
            (row,) = [r for r in backups.external_copy_rows(
                self.conn, photo_root=lib, group_depth=1, library_roots=[lib],
                backup_roots=[bak]) if r["kind"] == "year"]
            return row["copied_sampled"] + row["copied_verified"], row["no_copy"]

        self.run_all([lib], [bak])
        self.assertEqual(year(), (1, 0))
        stat = self.placeholder_stat(bak_row["path_orig"])
        attrs = [getattr(stat(paths.fs_path(r["path_orig"])), "st_file_attributes", 0)
                 for r in (lib_row, bak_row)]
        self.assertEqual([paths.is_placeholder(a) for a in attrs], [False, True])
        counts = self.run_all([lib], [bak], stat=stat)
        self.assertEqual(counts["skipped_placeholder"], 1)
        self.assertEqual(year(), (0, 1))

        with self.subTest("twin of the same kind and size"):
            twin_lib, (one, two) = self.root(
                "twins", {"IMG_0002.ARW": b"b" * 700, "IMG_0003.ARW": b"b" * 700})
            self.assertNotEqual(one["id"], two["id"])

            def classes():
                cov = classify.coverage(self.conn, catalog_roots=[], excluded_catalogs=[])
                found = classify.verdicts(self.conn, library_roots=[twin_lib], excluded_catalogs=[],
                                          coverage=cov)
                return {v.file_id: (v.klass, v.how_decided) for v in found}

            self.run_all([twin_lib])
            self.assertEqual({k for k, _ in classes().values()}, {"needs_eye_no_recorded"})
            self.run_all([twin_lib], stat=self.placeholder_stat(two["path_orig"]))
            self.assertEqual(classes(), {
                one["id"]: ("not_compared",
                            "1 other file(s) of the same size have no usable hash"),
                two["id"]: ("not_compared", "no valid sample hash")})

    def test_second_run_reuses_everything_rule_9(self):
        """GIVEN already-hashed library files
        WHEN hash_files runs a second time
        THEN all files are reused without opening any file (Rule 9)."""
        lib, _ = self.root("lib", {"1.ARW": b"a" * 50, "2.ARW": b"b" * 60})
        self.run_all([lib])
        self.opened.clear()
        counts = self.run_all([lib])
        self.assertEqual(self.opened, [])
        self.assertEqual((counts["reused"], counts["sampled"]), (2, 0))

    def test_interrupted_run_resumes_with_only_missing_files_rule_9(self):
        """GIVEN a hash_files run interrupted by KeyboardInterrupt mid-way
        WHEN resumed
        THEN prior hashes are reused and only remaining files are opened and sampled (Rule 9)."""
        lib, rows = self.root("lib", {"1.ARW": b"a", "2.ARW": b"bb", "3.ARW": b"ccc", "4.ARW": b"dddd"})

        def stopper(path):
            if path.endswith("3.ARW"):
                raise KeyboardInterrupt
            return self.opener(path)

        with self.assertRaises(KeyboardInterrupt):
            hashing.hash_files(self.conn, library_roots=[lib], backup_roots=[], opener=stopper)
        self.assertEqual([self.hash_row(r) is not None for r in rows], [True, True, False, False])
        self.opened.clear()
        counts = self.run_all([lib])
        self.assertEqual(sorted(self.opened), ["3.ARW", "4.ARW"])
        self.assertEqual((counts["reused"], counts["sampled"]), (2, 2))

    def test_rerun_after_sample_pass_still_full_hashes_collisions_and_counts_once_rule_9(self):
        """GIVEN sample-hashed colliding files with full hashes cleared
        WHEN hash_files reruns
        THEN collisions are full-hashed, counts report reused and full without double-counting, and a third run reuses all (Rule 9)."""
        data = b"a" * 300000
        lib, rows = self.root("lib", {"1.ARW": data, "2.ARW": data, "3.ARW": b"b" * 10})
        self.run_all([lib])
        self.conn.execute('UPDATE "hash" SET "full" = NULL')
        self.conn.commit()
        self.opened.clear()
        counts = self.run_all([lib])
        self.assertEqual(sorted(self.opened), ["1.ARW", "2.ARW"])
        self.assertEqual((counts["sampled"], counts["full"], counts["reused"]), (0, 2, 3))
        self.assertTrue(all(self.hash_row(r)["full"] for r in rows[:2]))
        self.assertEqual(self.run_all([lib])["reused"], 3)

    def test_unreadable_file_is_counted_and_run_continues(self):
        """GIVEN one file raising PermissionError alongside readable files
        WHEN hash_files runs
        THEN unreadable is counted, no hash row is written for it, and remaining files are sampled (Phase A hashing)."""
        lib, rows = self.root("lib", {"1.ARW": b"a", "2.ARW": b"bb", "3.ARW": b"ccc"})

        def flaky(path):
            if path.endswith("2.ARW"):
                raise PermissionError("denied")
            return self.opener(path)

        counts = hashing.hash_files(self.conn, library_roots=[lib], backup_roots=[], opener=flaky)
        self.assertEqual((counts["unreadable"], counts["sampled"]), (1, 2))
        self.assertIsNone(self.hash_row(rows[1]))


if __name__ == "__main__":
    unittest.main()

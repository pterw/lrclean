import os
import tempfile
import unittest

from lrclean import backups, classify, hashing, inventory, paths, store

BIG = 300_000


def blob(seed: int, size: int = BIG, middle: int = 0) -> bytes:
    data = bytearray([seed]) * size
    data[size // 2] = middle
    return bytes(data)


class Fixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = os.path.join(self.tmp.name, "data")
        self.conn = store.connect(os.path.join(self.tmp.name, "work.db"))
        self.addCleanup(self.conn.close)
        self.scans = {}

    def root(self, name, status="complete"):
        full = os.path.join(self.dir, name)
        os.makedirs(full, exist_ok=True)
        if status is not None:
            scan_id = store.begin_scan(self.conn, full, "files")
            store.finish_scan(self.conn, scan_id, status)
            self.scans[name] = scan_id
        return full

    def put(self, root, rel, data, placeholder=0, link_to=None):
        full = os.path.join(self.dir, root, *rel.split("/"))
        os.makedirs(paths.fs_path(os.path.dirname(full)), exist_ok=True)
        if link_to:
            os.link(link_to, full)
        else:
            with open(paths.fs_path(full), "wb") as handle:
                handle.write(data)
        st = os.stat(paths.fs_path(full))
        store.insert_row(
            self.conn, "file", scan_id=self.scans[root], volume=paths.volume(full),
            path_norm=paths.norm(full), path_orig=full, ext=full.rsplit(".", 1)[-1].lower(),
            size=st.st_size, mtime_ns=st.st_mtime_ns, attrs=0, placeholder=placeholder,
            container="", file_index=paths.signed64(st.st_ino), nlink=1, checked_at="t",
            device=paths.signed64(st.st_dev))
        self.conn.commit()
        return full

    def hash_all(self, libs, backs):
        hashing.hash_files(self.conn, library_roots=libs, backup_roots=backs)

    def rows(self, libs, backs, photo_root=None, depth=1):
        out = backups.external_copy_rows(
            self.conn, photo_root=photo_root or libs[0], group_depth=depth,
            library_roots=libs, backup_roots=backs)
        return {(r["kind"], r["folder"]): r for r in out}


class SectionFive(Fixture):
    def stale(self, path):
        self.conn.execute("UPDATE file SET mtime_ns = mtime_ns + 1 WHERE path_orig = ?", (path,))
        self.conn.commit()

    def test_sampled_match_needs_equal_size_and_sample_and_names_backup_root(self):
        """GIVEN library and backup raws with sample matches, mismatches, placeholders, and stale mtimes
        WHEN external_copy_rows runs
        THEN only fresh size-and-sample matches count as copied_sampled and backup_roots lists per-root counts (Rule 7 / Rule 9 / Section 5)."""
        lib, bk, bk2 = self.root("lib"), self.root("bk"), self.root("bk2")
        self.put("lib", "2020/shoot-a/IMG_0001.ARW", blob(1))
        self.put("lib", "2020/shoot-a/IMG_0002.ARW", blob(2))
        self.put("lib", "2021/shoot-b/IMG_0003.ARW", blob(3))
        stale_lib = self.put("lib", "2022/IMG_0004.ARW", blob(4))
        self.put("lib", "2022/IMG_0005.ARW", blob(5))
        self.put("lib", "2022/IMG_0006.ARW", blob(6))
        self.put("bk", "x/IMG_0001.ARW", blob(1))
        self.put("bk", "x/IMG_0002.ARW", blob(9))
        stale_bk = self.put("bk", "x/IMG_0005.ARW", blob(5))
        self.put("bk", "x/IMG_0006.ARW", blob(6), placeholder=1)
        self.put("bk", "x/IMG_0004.ARW", blob(4))
        self.hash_all([lib], [bk, bk2])
        self.stale(stale_lib)
        self.stale(stale_bk)
        self.put("bk", "x/IMG_0003.ARW", blob(3))
        rows = self.rows([lib], [bk, bk2])
        y20, y21, y22 = rows[("year", "2020")], rows[("year", "2021")], rows[("year", "2022")]
        self.assertEqual((y20["raws"], y20["copied_sampled"], y20["copied_verified"],
                          y20["no_copy"]), (2, 1, 0, 1))
        self.assertEqual(y20["backup_roots"], f"{bk}=1;{bk2}=0")
        self.assertEqual((y21["no_copy"], y21["copied_sampled"]), (1, 0))
        self.assertEqual((y22["raws"], y22["copied_sampled"], y22["no_copy"]), (3, 0, 3))
        self.assertEqual(y20["bytes"], 2 * BIG)

    def test_group_depth_changes_groups_and_two_named_groups_exist(self):
        """GIVEN raws at depth 1, depth 2, top of photo_root, and outside photo_root
        WHEN external_copy_rows runs with group_depth 1 and 2
        THEN grouping respects depth and assigns TOP_OF_PHOTO_ROOT and OUTSIDE groups (Section 5)."""
        lib, bk = self.root("lib"), self.root("bk")
        other = self.root("lib2")
        self.put("lib", "2020/Shoot-A/IMG_0001.ARW", blob(1))
        self.put("lib", "2020/shoot-b/IMG_0002.ARW", blob(2))
        self.put("lib", "IMG_0005.ARW", blob(5))
        self.put("lib2", "IMG_0004.ARW", blob(4))
        self.hash_all([lib, other], [bk])
        one = self.rows([lib, other], [bk], photo_root=lib, depth=1)
        two = self.rows([lib, other], [bk], photo_root=lib, depth=2)
        self.assertEqual({k[1] for k in one}, {"2020", backups.TOP_OF_PHOTO_ROOT,
                                               backups.OUTSIDE})
        self.assertEqual(one[("year", "2020")]["raws"], 2)
        self.assertEqual({k[1] for k in two}, {"2020/Shoot-A", "2020/shoot-b",
                                               backups.TOP_OF_PHOTO_ROOT, backups.OUTSIDE})
        self.assertEqual(two[("year", backups.OUTSIDE)]["raws"], 1)
        self.assertEqual(two[("year", backups.TOP_OF_PHOTO_ROOT)]["bytes"], BIG)

    def test_unread_backup_roots_give_no_copy_and_are_named_rule_1(self):
        """GIVEN complete, partial, not_connected, and unscanned backup roots
        WHEN external_copy_rows runs
        THEN unread roots contribute no copies or backup_only rows and are named in how_decided (Rule 1 / Section 5)."""
        lib, bk = self.root("lib"), self.root("bk")
        part = self.root("bk-partial", "partial")
        off = self.root("bk-off", "not_connected")
        never = self.root("bk-never", None)
        self.put("lib", "2020/IMG_0001.ARW", blob(1))
        self.put("lib", "2020/IMG_0002.ARW", blob(2))
        self.put("bk", "2020/IMG_0001.ARW", blob(1))
        self.put("bk", "2020/IMG_0007.ARW", blob(7, 5000))
        self.put("bk-partial", "2020/IMG_0002.ARW", blob(2))
        self.put("bk-partial", "2020/IMG_0008.ARW", blob(8, 6000))
        roots = [bk, part, off, never]
        self.hash_all([lib], [bk, part])
        rows = self.rows([lib], roots)
        year = rows[("year", "2020")]
        self.assertEqual((year["copied_sampled"], year["no_copy"]), (1, 1))
        self.assertEqual(year["backup_roots"], f"{bk}=1")
        for unread in (part, off, never):
            self.assertIn(unread, year["how_decided"])
        only = [r for r in rows.values() if r["kind"] == "backup_only"]
        self.assertEqual([(r["folder"], r["raws"], r["bytes"]) for r in only],
                         [("2020", 1, 5000)])
        self.assertEqual(only[0]["backup_roots"], f"{bk}=1")


class Verify(Fixture):
    def setUp(self):
        super().setUp()
        self.lib, self.bk = self.root("lib"), self.root("bk")
        self.opened = []

    def opener(self, path):
        self.opened.append(os.path.basename(path))
        return hashing.open_binary(path)

    def verify(self, folder, **kw):
        return backups.verify(self.conn, os.path.join(self.lib, folder),
                              library_roots=[self.lib], backup_roots=[self.bk],
                              opener=kw.pop("opener", self.opener), **kw)

    def test_middle_byte_difference_is_mismatch_and_exact_copy_verified_rule_8(self):
        """GIVEN sample-matched copies that are exact, middle-byte corrupted, or unreadable
        WHEN backups.verify runs on one folder
        THEN exact copies upgrade to verified, each corrupted copy counts as mismatch, unreadable is counted, and other folders are untouched (Rule 8 / Section 5)."""
        self.put("lib", "a/IMG_0001.ARW", blob(1))
        self.put("lib", "a/IMG_0002.ARW", blob(2))
        self.put("lib", "b/IMG_0003.ARW", blob(3))
        self.put("bk", "x/IMG_0001.ARW", blob(1))
        self.put("bk", "x/IMG_0002.ARW", blob(2, middle=7))
        self.put("bk", "x/IMG_0003.ARW", blob(3))
        self.put("lib", "c/IMG_0004.ARW", blob(4))
        unread = self.put("bk", "x/IMG_0004.ARW", blob(4))
        self.hash_all([self.lib], [self.bk])
        before = self.rows([self.lib], [self.bk], depth=1)
        self.assertEqual(before[("year", "a")]["copied_sampled"], 2)
        self.opened.clear()
        counts = self.verify("a")
        self.assertEqual((counts["verified"], counts["mismatch"], counts["no_copy"]), (1, 1, 0))
        self.assertNotIn("IMG_0003.ARW", self.opened)
        after = self.rows([self.lib], [self.bk], depth=1)
        a, b = after[("year", "a")], after[("year", "b")]
        self.assertEqual((a["copied_verified"], a["copied_sampled"], a["no_copy"]), (1, 0, 1))
        self.assertEqual((b["copied_verified"], b["copied_sampled"]), (0, 1))

        def deny_copy(path):
            if path == unread:
                raise OSError("denied")
            return hashing.open_binary(path)

        self.assertEqual(self.verify("c", opener=deny_copy)["unreadable"], 1)
        c = self.rows([self.lib], [self.bk], depth=1)[("year", "c")]
        self.assertEqual((c["copied_sampled"], c["copied_verified"], c["no_copy"]), (1, 0, 0))

        exact, bad_7, bad_9 = blob(5), blob(5, middle=7), blob(5, middle=9)
        self.assertEqual(len({exact, bad_7, bad_9}), 3)
        self.put("lib", "d/IMG_0005.ARW", exact)
        self.put("bk", "x/IMG_0005.ARW", exact)
        self.put("bk", "y/IMG_0005.ARW", bad_7)
        self.put("bk", "z/IMG_0005.ARW", bad_9)
        self.hash_all([self.lib], [self.bk])
        counts = self.verify("d")  # one raw, two corrupted copies: each copy counts
        self.assertEqual((counts["verified"], counts["mismatch"], counts["no_copy"]), (1, 2, 0))

        exact, bad_a, bad_b = blob(6), blob(6, middle=7), blob(6, middle=7)
        self.assertEqual(bad_a, bad_b)
        self.assertNotEqual(bad_a, exact)
        self.put("lib", "e/IMG_0006.ARW", exact)
        self.put("bk", "x/IMG_0006.ARW", exact)
        first = self.put("bk", "y/IMG_0006.ARW", bad_a)
        second = self.put("bk", "z/IMG_0006.ARW", bad_b)
        self.assertNotEqual(os.path.normcase(first), os.path.normcase(second))
        self.hash_all([self.lib], [self.bk])
        counts = self.verify("e")  # two identical corrupted copies are still two copies
        self.assertEqual((counts["verified"], counts["mismatch"]), (1, 2))

    def test_same_file_is_never_its_own_copy_hard_link_and_root_on_both_sides(self):
        """GIVEN a library raw hard-linked into a backup root, the same root on both sides,
        and a hard-linked row on another device
        WHEN external_copy_rows and backups.verify run
        THEN a file never counts as its own copy while an equal file index on another device
        counts as a copy (Rule 10 / Section 5)."""
        lib_file = self.put("lib", "a/IMG_0001.ARW", blob(1))
        bk_file = self.put("bk", "x/IMG_0001.ARW", b"", link_to=lib_file)
        self.hash_all([self.lib], [self.bk])
        year = self.rows([self.lib], [self.bk])[("year", "a")]
        self.assertEqual((year["copied_sampled"], year["copied_verified"], year["no_copy"]),
                         (0, 0, 1))
        counts = self.verify("a")
        self.assertEqual((counts["verified"], counts["no_copy"]), (0, 1))
        year = self.rows([self.lib], [self.lib, self.bk])[("year", "a")]
        self.assertEqual((year["copied_sampled"], year["no_copy"]), (0, 1))
        both = backups.verify(self.conn, os.path.join(self.lib, "a"), library_roots=[self.lib],
                              backup_roots=[self.lib])
        self.assertEqual((both["verified"], both["no_copy"]), (0, 1))
        lib_norm, bk_norm = paths.norm(lib_file), paths.norm(bk_file)
        rows = {r["path_norm"]: r for r in self.conn.execute(
            'SELECT path_norm, device, file_index FROM "file" WHERE path_norm IN (?, ?)',
            (lib_norm, bk_norm))}
        self.assertEqual(rows[lib_norm]["file_index"], rows[bk_norm]["file_index"])
        self.assertNotEqual(rows[lib_norm]["file_index"], 0)
        self.assertEqual(rows[lib_norm]["device"], rows[bk_norm]["device"])
        other_device = rows[lib_norm]["device"] + 1
        self.assertNotEqual(other_device, rows[bk_norm]["device"])
        updated = self.conn.execute('UPDATE "file" SET device = ? WHERE path_norm = ?',
                                    (other_device, bk_norm))
        self.assertEqual(updated.rowcount, 1)
        self.conn.commit()
        year = self.rows([self.lib], [self.bk])[("year", "a")]
        self.assertEqual((year["copied_sampled"], year["copied_verified"], year["no_copy"]),
                         (1, 0, 0))
        counts = self.verify("a")
        self.assertEqual((counts["verified"], counts["no_copy"]), (1, 0))
        lib_file = self.put("lib", "b/IMG_0007.ARW", blob(7))
        self.put("bk", "x/IMG_0007.ARW", b"", link_to=lib_file)
        real = self.put("bk", "y/IMG_0007.ARW", blob(7))
        self.hash_all([self.lib], [self.bk])

        def deny_real(path):
            if path == real:
                raise OSError("denied")
            return hashing.open_binary(path)

        counts = self.verify("b", opener=deny_real)
        self.assertEqual((counts["verified"], counts["unreadable"]), (0, 1))

    def test_a_backup_root_that_is_the_library_in_another_spelling_holds_no_copy(self):
        """GIVEN one library raw scanned by drive letter and again through GLOBALROOT as a backup root
        WHEN both spellings are hashed and backups.verify and external_copy_rows run
        THEN both rows store equal valid samples under one device and file index and never count as each other's copy
        (Rule 9 / Rule 10 / Section 5)."""
        os.makedirs(paths.fs_path(os.path.join(self.lib, "a")), exist_ok=True)
        with open(paths.fs_path(os.path.join(self.lib, "a", "IMG_0001.ARW")), "wb") as handle:
            handle.write(blob(1))
        global_root = "\\\\?\\GLOBALROOT\\??\\" + self.lib
        inventory.scan_files(self.conn, [self.lib, global_root], catalog_roots=[],
                             exclude=[], own_dir=os.path.join(self.tmp.name, "tool"))
        rows = self.conn.execute('SELECT * FROM "file" ORDER BY id').fetchall()
        self.assertEqual(len(rows), 2)
        lib_row, other_row = rows
        self.assertNotEqual(lib_row["id"], other_row["id"])
        self.assertTrue(lib_row["path_orig"].startswith(self.lib))
        self.assertTrue(other_row["path_orig"].startswith(global_root))
        drive = os.path.splitdrive(self.tmp.name)[0].lower()
        self.assertEqual((lib_row["volume"], other_row["volume"]), (drive, ""))
        self.assertNotEqual(lib_row["volume"], other_row["volume"])
        self.assertEqual(lib_row["file_index"], other_row["file_index"])
        self.assertNotEqual(lib_row["file_index"], 0)
        self.assertEqual(lib_row["device"], other_row["device"])
        self.hash_all([self.lib], [global_root])
        valid = classify._valid_hashes(self.conn, rows)
        self.assertEqual(set(valid), {lib_row["id"], other_row["id"]})
        samples = [valid[row["id"]].sample for row in (lib_row, other_row)]
        self.assertTrue(all(samples))
        self.assertEqual(samples[0], samples[1])
        counts = backups.verify(self.conn, self.lib, library_roots=[self.lib],
                                backup_roots=[global_root], opener=self.opener)
        self.assertEqual((counts["no_copy"], counts["verified"]), (1, 0))
        year = self.rows([self.lib], [global_root])[("year", "a")]
        self.assertEqual((year["copied_verified"], year["copied_sampled"], year["no_copy"]),
                         (0, 0, 1))

    def test_backup_file_changed_since_verify_no_longer_counts_as_copy(self):
        """GIVEN a verified backup copy overwritten on disk
        WHEN backups.verify reruns, and reruns again
        THEN changed is counted and external_copy_rows drops it to no_copy, and the last run, which finds no stored
        hash, counts the copy in not_compared (Rule 9 / Section 5)."""
        self.put("lib", "a/IMG_0001.ARW", blob(1))
        copy = self.put("bk", "x/IMG_0001.ARW", blob(1))
        self.hash_all([self.lib], [self.bk])
        self.assertEqual(self.verify("a")["verified"], 1)
        self.assertEqual(self.rows([self.lib], [self.bk])[("year", "a")]["copied_verified"], 1)
        with open(copy, "wb") as handle:
            handle.write(blob(2, size=BIG + 5))
        self.assertEqual(self.verify("a")["changed"], 1)
        year = self.rows([self.lib], [self.bk])[("year", "a")]
        self.assertEqual((year["copied_sampled"], year["copied_verified"], year["no_copy"]),
                         (0, 0, 1))
        self.assertEqual({k: n for k, n in self.verify("a").items() if n}, {"no_copy": 1, "not_compared": 1})

    def test_copy_without_a_stored_sample_is_sampled_and_verified(self):
        """GIVEN library and backup raws stored by inventory with no hash_all run
        WHEN backups.verify runs on the library folder
        THEN the uniquely named size-matching backup copy is opened, sampled and verified
        while the other-size raw is not opened (Rule 9 / #113)."""
        lib_file = self.put("lib", "a/IMG_0001.ARW", blob(1))
        copy = self.put("bk", "x/BK_0001.ARW", blob(1))
        other = self.put("bk", "x/IMG_0002.ARW", blob(2, size=BIG + 5))
        self.assertEqual(len({os.path.basename(lib_file), os.path.basename(copy),
                              os.path.basename(other)}), 3)
        self.assertNotEqual(len(blob(1)), len(blob(2, size=BIG + 5)))
        counts = self.verify("a")
        self.assertEqual((counts["verified"], counts["no_copy"], counts["not_compared"]), (1, 0, 0))
        self.assertIn(os.path.basename(copy), self.opened)
        self.assertNotIn(os.path.basename(other), self.opened)

    def test_a_backup_file_that_cannot_be_sampled_is_counted_as_not_compared(self):
        """GIVEN a library raw whose only copies are online-only, changed since the scan or locked, and no stored hash
        WHEN backups.verify runs, and runs again
        THEN both runs count each copy in not_compared beside no_copy, so no_copy alone never hides it, and a locked
        backup file of another size is not counted (Rule 9)."""
        sizes = {"placeholder": BIG + 1, "changed": BIG + 2, "locked": BIG + 3}
        denied = [self.put("bk", "x/IMG_0009.ARW", blob(9, size=BIG + 9))]
        for n, (cause, size) in enumerate(sizes.items(), start=1):
            self.put("lib", f"{cause}/IMG_000{n}.ARW", blob(n, size=size))
            copy = self.put("bk", f"x/IMG_000{n}.ARW", blob(n, size=size), placeholder=int(cause == "placeholder"))
            if cause == "changed":
                with open(copy, "wb") as handle:
                    handle.write(blob(n, size=BIG + 5))
            if cause == "locked":
                denied += [copy, self.put("bk", "y/IMG_0003.ARW", blob(n, size=size))]

        def deny(path):
            if path in denied:
                raise OSError("denied")
            return hashing.open_binary(path)

        for cause in sizes:
            for run in ("first", "second"):
                with self.subTest(cause=cause, run=run):
                    counts = self.verify(cause, opener=deny)
                    self.assertEqual({k: n for k, n in counts.items() if n},
                                     {"no_copy": 1, "not_compared": 2 if cause == "locked" else 1})

    def test_raw_without_sample_matched_copy_counts_no_copy(self):
        """GIVEN a library raw with no sample-matched backup copy
        WHEN backups.verify runs
        THEN no_copy=1 is reported (Section 5)."""
        self.put("lib", "a/IMG_0001.ARW", blob(1))
        self.put("bk", "x/IMG_0001.ARW", blob(9))
        self.hash_all([self.lib], [self.bk])
        self.assertEqual(self.verify("a")["no_copy"], 1)

    def test_placeholder_changed_and_unreadable_are_counted_rules_4_7_9(self):
        """GIVEN placeholder, changed-on-disk, unreadable, and deep (>260 char) verified raws
        WHEN backups.verify runs
        THEN each outcome is counted accurately and long paths verify via fs_path (Rule 4 / Rule 7 / Rule 9)."""
        self.put("lib", "a/IMG_0001.ARW", blob(1), placeholder=1)
        changed = self.put("lib", "a/IMG_0002.ARW", blob(2))
        self.put("lib", "a/IMG_0003.ARW", blob(3))
        long_dir = "d" * 60
        deep = self.put("lib", "/".join([long_dir] * 5) + "/IMG_0004.ARW", blob(4))
        self.assertGreater(len(deep), 260)
        for n in (2, 3, 4):
            self.put("bk", f"x/IMG_000{n}.ARW", blob(n))
        self.hash_all([self.lib], [self.bk])
        with open(changed, "wb") as handle:
            handle.write(blob(2, size=BIG + 5))

        def opener(path):
            if path.endswith("IMG_0003.ARW") and path.startswith(self.lib):
                raise OSError("denied")
            return hashing.open_binary(path)

        counts = self.verify("", opener=opener)
        self.assertEqual({k: counts[k] for k in ("skipped_placeholder", "changed",
                                                 "unreadable", "verified")},
                         {"skipped_placeholder": 1, "changed": 1, "unreadable": 1,
                          "verified": 1})


class BackupOnly(Fixture):
    def test_backup_raw_matching_no_library_raw_is_listed_with_top_folder_and_bytes(self):
        """GIVEN backup raws with a library match, no match, top-level placement, or matching only a library placeholder
        WHEN external_copy_rows runs
        THEN unrepresented backup raws become backup_only rows while placeholder-matched ones are flagged not compared (Rule 7 / Section 5)."""
        lib, bk = self.root("lib"), self.root("bk")
        self.put("lib", "2020/IMG_0001.ARW", blob(1))
        self.put("lib", "2020/IMG_0009.ARW", blob(6, 8000), placeholder=1)
        self.put("bk", "Old/IMG_0001.ARW", blob(1))
        self.put("bk", "Old/IMG_0002.ARW", blob(2, 5000))
        self.put("bk", "IMG_0003.ARW", blob(3, 7000))
        self.put("bk", "Unsure/IMG_0009.ARW", blob(6, 8000))
        self.hash_all([lib], [bk])
        only = {k[1]: r for k, r in self.rows([lib], [bk]).items() if k[0] == "backup_only"}
        self.assertEqual(only["Old"]["bytes"], 5000)
        self.assertEqual(only["Old"]["raws"], 1)
        self.assertIn("no library raw matches", only["Old"]["how_decided"])
        self.assertEqual(only[backups.TOP_OF_ROOT]["bytes"], 7000)
        self.assertEqual((only["Unsure"]["raws"], only["Unsure"]["no_copy"]), (0, 0))
        self.assertIn("1 more not compared", only["Unsure"]["how_decided"])


if __name__ == "__main__":
    unittest.main()

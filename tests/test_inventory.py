import builtins
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

import synth
from lrclean import inventory, paths, store


def _catalogs_scan(conn, root, records=(), status="ok"):
    scan_id = store.begin_scan(conn, root, "catalogs")
    cat_id = store.insert_row(
        conn, "catalog", scan_id=scan_id, source_path=root + "/a.lrcat", snapshot_path="",
        role="library", status=status, size=0, mtime_ns=0, db_version="1", wal_bytes=0, has_lock=0)
    for path in records:
        store.insert_row(conn, "record", catalog_id=cat_id, path_norm=paths.norm(path),
                         path_orig=path, via="absolute", ext="arw", capture_time="", is_sidecar=0)
    store.finish_scan(conn, scan_id, "complete")


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name
        self.root = os.path.join(self.tmp, "lib")
        os.makedirs(self.root)
        self.cat_root = os.path.join(self.tmp, "cat")
        self.conn = store.connect(os.path.join(self.tmp, "work", "w.db"))
        self.addCleanup(self.conn.close)

    def scan(self, records=(), roots=None, **kw):
        _catalogs_scan(self.conn, self.cat_root, records)
        args = dict(catalog_roots=[self.cat_root], exclude=[], own_dir=os.path.join(self.tmp, "work"))
        args.update(kw)
        return inventory.scan_files(self.conn, roots or [self.root], **args)

    def rows(self):
        return [dict(r) for r in self.conn.execute('SELECT * FROM "file" ORDER BY path_norm')]

    def status(self, scan_id):
        return self.conn.execute('SELECT status FROM scan WHERE id=?', (scan_id,)).fetchone()[0]

    def names(self):
        return [os.path.basename(r["path_orig"]) for r in self.rows()]


class ScanStatusTest(Base):
    def test_clean_walk_is_complete_and_keeps_only_photo_and_sidecar_types(self):
        """GIVEN a tree with photo, sidecar, and non-photo files
        WHEN scanned
        THEN status is complete and only photo/sidecar rows are stored (Phase A inventory)."""
        synth.make_tree(self.root, {"s/IMG_0001.ARW": b"a", "s/IMG_0001.xmp": b"b", "s/notes.txt": b"c"})
        (sid,) = self.scan()
        self.assertEqual(self.status(sid), "complete")
        self.assertEqual(self.names(), ["IMG_0001.ARW", "IMG_0001.xmp"])
        self.assertEqual(self.rows()[0]["ext"], "arw")

    def test_missing_root_is_not_connected_with_no_rows(self):
        """GIVEN a missing library root
        WHEN scanned
        THEN scan status is not_connected with no file rows (Rule 1)."""
        (sid,) = self.scan(roots=[os.path.join(self.tmp, "gone")])
        self.assertEqual(self.status(sid), "not_connected")
        self.assertEqual(self.rows(), [])

    def test_interrupt_keeps_rows_marks_partial_and_reraises(self):
        """GIVEN a walk interrupted mid-scan by KeyboardInterrupt
        WHEN scanned
        THEN partial rows are kept, status is partial, recursion limit is restored, and interrupt reraises (Rule 1)."""
        synth.make_tree(self.root, {f"s/IMG_000{i}.ARW": b"a" for i in range(4)})
        calls = []

        def attrs_of(path, st):
            calls.append(path)
            if len(calls) == 3:
                raise KeyboardInterrupt
            return 0

        before = sys.getrecursionlimit()
        with self.assertRaises(KeyboardInterrupt):
            self.scan(attrs_of=attrs_of)
        self.assertEqual(sys.getrecursionlimit(), before)
        self.assertEqual(len(self.rows()), 2)
        self.assertEqual(self.status(self.conn.execute("SELECT MAX(id) FROM scan").fetchone()[0]), "partial")

    def test_unlistable_folder_gives_marker_row_and_partial(self):
        """GIVEN an unlistable subfolder raising PermissionError
        WHEN scanned
        THEN an unreadable marker row with device 0 is stored, other files are kept, and status is
        partial (Rule 1 / Section 11)."""
        synth.make_tree(self.root, {"good/IMG_0001.ARW": b"a", "bad/IMG_0002.ARW": b"b"})

        def scandir(path):
            if os.path.basename(path) == "bad":
                raise PermissionError(path)
            return os.scandir(path)

        (sid,) = self.scan(scandir=scandir)
        self.assertEqual(self.status(sid), "partial")
        by_ext = {r["ext"]: r for r in self.rows()}
        self.assertEqual(by_ext["<unreadable>"]["size"], 0)
        self.assertEqual(by_ext["<unreadable>"]["device"], 0)
        self.assertTrue(by_ext["<unreadable>"]["path_orig"].endswith("bad"))
        self.assertIn("arw", by_ext)

    def test_stat_failure_gives_marker_row_and_partial(self):
        """GIVEN a file whose stat raises PermissionError
        WHEN scanned
        THEN an unreadable marker row is stored and status is partial (Rule 1 / Section 11)."""
        synth.make_tree(self.root, {"s/IMG_0001.ARW": b"a"})
        real = os.stat

        def failing(path, *a, **k):
            if str(path).endswith("IMG_0001.ARW"):
                raise PermissionError(path)
            return real(path, *a, **k)

        orig = inventory.os.stat
        inventory.os.stat = failing
        self.addCleanup(setattr, inventory.os, "stat", orig)
        (sid,) = self.scan()
        self.assertEqual(self.status(sid), "partial")
        self.assertEqual([r["ext"] for r in self.rows()], ["<unreadable>"])

    def test_nested_second_root_raises_and_stores_nothing(self):
        """GIVEN nested, duplicate, or prefix-sharing roots
        WHEN scan_files runs
        THEN overlapping/duplicate roots raise ValueError with no scan stored while prefix-sharing siblings succeed (guide configuration)."""
        synth.make_tree(self.root, {"s/IMG_0001.ARW": b"a"})
        _catalogs_scan(self.conn, self.cat_root)
        before = self.conn.execute('SELECT COUNT(*) FROM scan').fetchone()[0]
        with self.assertRaises(ValueError):
            inventory.scan_files(
                self.conn, [self.root, os.path.join(self.root, "S")], catalog_roots=[self.cat_root],
                exclude=[], own_dir=os.path.join(self.tmp, "work"))
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM scan').fetchone()[0], before)
        with self.subTest("same root twice"), self.assertRaises(ValueError):
            inventory.scan_files(
                self.conn, [self.root, self.root], catalog_roots=[self.cat_root],
                exclude=[], own_dir=os.path.join(self.tmp, "work"))
        with self.subTest("sibling sharing a name prefix"):
            os.makedirs(self.root + "2")
            inventory.scan_files(
                self.conn, [self.root, self.root + "2"], catalog_roots=[self.cat_root],
                exclude=[], own_dir=os.path.join(self.tmp, "work"))


class OrderTest(Base):
    def test_no_catalogs_scan_raises_and_stores_no_scan(self):
        """GIVEN a catalog root with no prior catalogs scan
        WHEN scan_files runs
        THEN NoCatalogScan is raised naming the root and no scan is stored (Rule 1)."""
        with self.assertRaises(inventory.NoCatalogScan) as ctx:
            inventory.scan_files(self.conn, [self.root], catalog_roots=[self.cat_root],
                                 exclude=[], own_dir="x")
        self.assertIn(self.cat_root, str(ctx.exception))
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM scan').fetchone()[0], 0)

    def test_one_of_two_catalog_roots_scanned_raises(self):
        """GIVEN two catalog roots where only one has been scanned
        WHEN scan_files runs
        THEN NoCatalogScan is raised and no scan is stored (Rule 1)."""
        _catalogs_scan(self.conn, self.cat_root)
        before = self.conn.execute('SELECT COUNT(*) FROM scan').fetchone()[0]
        with self.assertRaises(inventory.NoCatalogScan):
            inventory.scan_files(self.conn, [self.root], catalog_roots=[self.cat_root, self.tmp + "/other"],
                                 exclude=[], own_dir="x")
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM scan').fetchone()[0], before)


class FileFactsTest(Base):
    def test_default_attrs_and_volume_come_from_the_file_and_path(self):
        """GIVEN a photo file on disk
        WHEN scanned
        THEN stored attrs, volume, size, mtime_ns, signed file_index and device match stat and path (Rule 10)."""
        synth.make_tree(self.root, {"s/IMG_0001.ARW": b"abc"})
        target = os.path.join(self.root, "s", "IMG_0001.ARW")
        self.scan()
        (row,) = self.rows()
        st = os.stat(target)
        self.assertEqual(row["attrs"], st.st_file_attributes)
        self.assertEqual(row["volume"], paths.volume(target))
        self.assertEqual((row["size"], row["mtime_ns"]), (st.st_size, st.st_mtime_ns))
        self.assertEqual(row["file_index"], paths.signed64(st.st_ino))
        self.assertEqual(row["device"], paths.signed64(st.st_dev))
        self.assertNotEqual(row["device"], row["file_index"])

    def test_inode_and_device_of_2_63_or_more_are_stored_as_their_signed_values(self):
        """GIVEN a file whose st_ino and st_dev are >= 2**63 and differ
        WHEN scanned
        THEN file_index and device are stored as their signed 64-bit integer values (Rule 10)."""
        synth.make_tree(self.root, {"s/IMG_0001.ARW": b"abc"})
        st_ino, st_dev = 2**63 + 5, 2**63 + 9
        self.assertNotEqual(st_ino, st_dev)
        real = os.stat

        class BigIds:
            def __init__(self, st):
                self.st = st
                self.st_ino = st_ino
                self.st_dev = st_dev

            def __getattr__(self, name):
                return getattr(self.st, name)

        orig = inventory.os.stat
        inventory.os.stat = lambda path, *a, **k: (
            BigIds(real(path, *a, **k)) if str(path).endswith("IMG_0001.ARW") else real(path, *a, **k))
        self.addCleanup(setattr, inventory.os, "stat", orig)
        self.scan()
        (row,) = self.rows()
        self.assertEqual(row["file_index"], 2**63 + 5 - 2**64)
        self.assertEqual(row["device"], 2**63 + 9 - 2**64)

    def test_hard_link_gives_same_file_index_and_nlink_two(self):
        """GIVEN two hard-linked paths to the same file
        WHEN scanned
        THEN both rows share volume, device and nonzero file_index with nlink=2 (Rule 10)."""
        synth.make_tree(self.root, {"s/IMG_0001.ARW": b"abc"})
        os.link(os.path.join(self.root, "s", "IMG_0001.ARW"), os.path.join(self.root, "s", "IMG_0002.ARW"))
        self.scan()
        a, b = self.rows()
        self.assertEqual((a["volume"], a["device"], a["file_index"]),
                         (b["volume"], b["device"], b["file_index"]))
        self.assertNotEqual(a["file_index"], 0)
        self.assertEqual((a["nlink"], b["nlink"]), (2, 2))

    def test_long_path_is_inventoried_with_unprefixed_path_orig(self):
        r"""GIVEN a photo at a path over 260 characters
        WHEN scanned
        THEN listing uses the \\?\ prefix while stored path_orig stays unprefixed (Rule 4)."""
        folder = self.root
        while len(os.path.join(folder, "IMG_0001.ARW")) < 261 - 40:
            folder = os.path.join(folder, "d" * 30)
        pad = 261 - len(os.path.join(folder, "IMG_0001.ARW"))
        folder = os.path.join(folder, "p" * (pad - 1))
        full = os.path.join(folder, "IMG_0001.ARW")
        self.assertEqual(len(full), 261)
        os.makedirs(paths.fs_path(folder))
        with open(paths.fs_path(full), "wb") as handle:
            handle.write(b"x")
        asked = []

        def scandir(path):
            asked.append(path)
            return os.scandir(path)

        self.scan(scandir=scandir)
        self.assertTrue(any(p.startswith("\\\\?\\") for p in asked))
        self.assertTrue(all(len(p) <= 260 or p.startswith("\\\\?\\") for p in asked))
        (row,) = self.rows()
        self.assertEqual(row["path_orig"], full)
        self.assertFalse(row["path_orig"].startswith("\\\\?\\"))

    def test_issue32_a_photo_whose_name_ends_in_a_dot_or_space_is_inventoried(self):
        """GIVEN a folder holding photo and sidecar names ending in a dot or a space,
        WHEN the files scan walks it,
        THEN each is inventoried by the type read past those ends while path_orig and path_norm keep the full
        name (#32)."""
        folder = synth.long_tree(self)
        expected = {"IMG_0001.ARW.": "arw", "IMG_0002.ARW ": "arw", "IMG_0003.ARW.xmp ": "xmp"}
        for name in expected:
            with open(paths.fs_path(os.path.join(folder, name)), "wb") as handle:
                handle.write(b"abc")
        self.assertEqual(sorted(os.listdir(folder)), sorted(expected))
        self.scan(roots=[folder])
        rows = self.rows()
        self.assertEqual({os.path.basename(r["path_orig"]): r["ext"] for r in rows}, expected)
        self.assertEqual([r["path_norm"].rsplit("/", 1)[1] for r in rows], [paths.norm(name) for name in expected])

    def test_placeholder_attributes_are_recorded_never_opened(self):
        """GIVEN files with placeholder attributes 0x1000, 0x40000, 0x400000, or normal 0x20
        WHEN scanned
        THEN placeholder flag is set accurately without ever opening the file (Rule 7)."""
        synth.make_tree(self.root, {"s/IMG_0001.ARW": b"a"})
        real_open = builtins.open
        root = os.path.normcase(paths.fs_path(self.root))

        def guarded_open(file, *a, **k):
            if (isinstance(file, (str, bytes, os.PathLike))
                    and os.path.normcase(paths.fs_path(os.fsdecode(file))).startswith(root)):
                raise AssertionError(f"the walk opened {file}")
            return real_open(file, *a, **k)

        for attrs, flag in ((0x1000, 1), (0x40000, 1), (0x400000, 1), (0x20, 0)):
            with self.subTest(attrs=hex(attrs)):
                self.conn.execute('DELETE FROM "file"')
                builtins.open = guarded_open
                try:
                    self.scan(attrs_of=lambda p, st, a=attrs: a)
                finally:
                    builtins.open = real_open
                (row,) = self.rows()
                self.assertEqual((row["attrs"], row["placeholder"]), (attrs, flag))


class ContainerTest(Base):
    def kinds(self):
        return {os.path.basename(r["path_orig"]): r["container"] for r in self.rows()}

    def test_mobile_downloads_is_storage(self):
        """GIVEN a photo inside Mobile Downloads.lrdata
        WHEN scanned
        THEN container is classified as storage (Rule 11)."""
        synth.make_tree(self.root, {"Mobile Downloads.lrdata/IMG_0001.ARW": b"a"})
        self.scan()
        self.assertEqual(self.kinds()["IMG_0001.ARW"].split(":")[0], "storage")

    def test_previews_without_record_is_one_cache_row_with_summed_size(self):
        """GIVEN a Previews.lrdata folder with no catalog record inside
        WHEN scanned
        THEN it becomes one cache row with device 0 and summed content size (Rule 11)."""
        synth.make_tree(self.root, {"Shoot Previews.lrdata/a/x.jpg": b"1234", "Shoot Previews.lrdata/y.bin": b"56"})
        self.scan()
        (row,) = self.rows()
        self.assertEqual((row["ext"], row["size"]), ("lrdata", 6))
        self.assertEqual(row["device"], 0)
        self.assertTrue(row["container"].startswith("cache:"))

    def test_previews_with_record_under_it_is_storage_with_photos(self):
        """GIVEN a Previews.lrdata folder with a catalog record pointing inside it
        WHEN scanned
        THEN container is classified as storage and its photos are inventoried (Rule 11)."""
        folder = os.path.join(self.root, "Shoot Previews.lrdata")
        synth.make_tree(self.root, {"Shoot Previews.lrdata/IMG_0001.ARW": b"a"})
        self.scan(records=[os.path.join(folder, "IMG_0001.ARW")])
        self.assertEqual(self.kinds()["IMG_0001.ARW"].split(":")[0], "storage")

    def test_record_of_unusable_catalog_does_not_make_storage(self):
        """GIVEN a Previews.lrdata folder referenced only by an unreadable catalog
        WHEN scanned
        THEN it remains a cache container (Rule 3 / Rule 11)."""
        folder = os.path.join(self.root, "Shoot Previews.lrdata")
        synth.make_tree(self.root, {"Shoot Previews.lrdata/IMG_0001.ARW": b"a"})
        _catalogs_scan(self.conn, self.cat_root, [os.path.join(folder, "IMG_0001.ARW")], status="unreadable")
        inventory.scan_files(self.conn, [self.root], catalog_roots=[self.cat_root], exclude=[], own_dir="x")
        (row,) = self.rows()
        self.assertTrue(row["container"].startswith("cache:"))

    def test_partial_catalog_record_makes_storage(self):
        """GIVEN a Previews.lrdata folder referenced by a partial catalog
        WHEN scanned
        THEN it is classified as storage (Rule 3 / Rule 11)."""
        folder = os.path.join(self.root, "Shoot Previews.lrdata")
        synth.make_tree(self.root, {"Shoot Previews.lrdata/IMG_0001.ARW": b"a"})
        _catalogs_scan(self.conn, self.cat_root, [os.path.join(folder, "IMG_0001.ARW")], status="partial")
        inventory.scan_files(self.conn, [self.root], catalog_roots=[self.cat_root], exclude=[], own_dir="x")
        self.assertEqual(self.kinds()["IMG_0001.ARW"].split(":")[0], "storage")

    def test_record_beside_the_folder_does_not_make_storage(self):
        """GIVEN catalog records in sibling prefix-similar .lrdata folders
        WHEN scanned
        THEN the unreferenced Previews.lrdata stays a cache container (Rule 11)."""
        synth.make_tree(self.root, {"Shoot Previews.lrdata/a.jpg": b"1"})
        siblings = [os.path.join(self.root, "Shoot Previews.lrdata.bak", "Other.lrdata", "x"),
                    os.path.join(self.root, "shoot previews.lrdata0", "Other.lrdata", "y")]
        self.scan(records=siblings)
        (row,) = self.rows()
        self.assertTrue(row["container"].startswith("cache:"))

    def test_storage_is_found_when_records_arrive_unsorted(self):
        """GIVEN unsorted catalog records where a matching path lies between other .lrdata records
        WHEN scanned
        THEN the container is still matched as storage (Rule 11)."""
        synth.make_tree(self.root, {"Shoot Previews.lrdata/IMG_0001.ARW": b"a"})
        self.scan(records=[os.path.join(self.root, "z.lrdata", "a"),
                           os.path.join(self.root, "Shoot Previews.lrdata", "IMG_0001.ARW"),
                           os.path.join(self.root, "a.lrdata", "b")])
        self.assertEqual({r["container"].split(":")[0] for r in self.rows()}, {"storage"})

    def test_mobile_downloads_name_is_compared_case_folded(self):
        """GIVEN an uppercase MOBILE DOWNLOADS.LRDATA folder
        WHEN scanned
        THEN it is matched case-insensitively as storage (Rule 11)."""
        synth.make_tree(self.root, {"MOBILE DOWNLOADS.LRDATA/IMG_0001.ARW": b"a"})
        self.scan()
        self.assertEqual(self.kinds()["IMG_0001.ARW"].split(":")[0], "storage")

    def test_unknown_container_is_sized_and_photos_inventoried(self):
        """GIVEN an unrecognised .lrdata folder
        WHEN scanned
        THEN its container type is unknown, its total size is recorded, and its photos are inventoried (Rule 11)."""
        synth.make_tree(self.root, {"Other.lrdata/IMG_0001.ARW": b"abc", "Other.lrdata/z.bin": b"12"})
        self.scan()
        kinds = self.kinds()
        self.assertEqual(kinds["IMG_0001.ARW"].split(":")[0], "unknown")
        folder = next(r for r in self.rows() if r["ext"] == "lrdata")
        self.assertEqual(folder["size"], 5)

    def test_photo_in_nested_container_carries_the_innermost(self):
        """GIVEN a Mobile Downloads.lrdata nested inside an unknown .lrdata container
        WHEN scanned
        THEN the photo carries the innermost storage container (Rule 11)."""
        synth.make_tree(self.root, {"Other.lrdata/Mobile Downloads.lrdata/IMG_0001.ARW": b"a"})
        self.scan()
        value = self.kinds()["IMG_0001.ARW"]
        self.assertTrue(value.startswith("storage:") and value.endswith("mobile downloads.lrdata"))


class DeepTreeTest(Base):
    def test_700_levels_deep_is_walked_and_the_recursion_limit_is_restored(self):
        """GIVEN a directory tree 700 levels deep
        WHEN scanned
        THEN all files are inventoried and sys.getrecursionlimit is restored (walk stack / Phase A inventory)."""
        folder = self.root
        for _ in range(700):
            folder = os.path.join(folder, "d")
        os.makedirs(paths.fs_path(folder))
        self.addCleanup(shutil.rmtree, paths.fs_path(self.root), True)
        with open(paths.fs_path(os.path.join(folder, "IMG_0001.ARW")), "wb") as handle:
            handle.write(b"x")
        before = sys.getrecursionlimit()
        (sid,) = self.scan()
        self.assertEqual(self.status(sid), "complete")
        self.assertEqual(self.names(), ["IMG_0001.ARW"])
        self.assertEqual(sys.getrecursionlimit(), before)


class PruneAndLinkTest(Base):
    def test_own_dir_and_excludes_are_never_listed_or_stored(self):
        """GIVEN own_dir and an excluded top-level folder
        WHEN scanned
        THEN neither is listed or stored while non-root subfolders named like exclude are walked (Rule 14 / guide exclude)."""
        synth.make_tree(self.root, {
            "work/IMG_0001.ARW": b"a", "skip/IMG_0002.ARW": b"b", "skip2/IMG_0003.ARW": b"c",
            "keep/IMG_0004.ARW": b"d", "keep/sub/skip/IMG_0005.ARW": b"e"})
        listed = []

        def scandir(path):
            listed.append(paths.norm(path))
            return os.scandir(path)

        own = (self.root + "\\WORK").replace("/", "\\")
        excl = os.path.join(self.root, "SKIP").replace("\\", "/")
        self.scan(own_dir=own, exclude=[excl], scandir=scandir)
        self.assertNotIn(paths.norm(os.path.join(self.root, "work")), listed)
        self.assertNotIn(paths.norm(os.path.join(self.root, "skip")), listed)
        self.assertIn(paths.norm(os.path.join(self.root, "skip2")), listed)
        self.assertEqual(sorted(self.names()), ["IMG_0003.ARW", "IMG_0004.ARW", "IMG_0005.ARW"])

    def junction(self, link, target):
        made = subprocess.run(["cmd", "/c", "mklink", "/J", link, target],
                              capture_output=True, text=True, timeout=30)
        self.assertEqual(made.returncode, 0, made.stdout + made.stderr)
        self.addCleanup(os.rmdir, link)

    def test_links_are_not_entered_and_tree_is_unchanged(self):
        """GIVEN directory junctions and symlinks (including an excluded junction)
        WHEN scanned
        THEN links are not entered, non-excluded links get <link> marker rows with device 0, and the
        tree is unchanged (Rule 15)."""
        synth.make_tree(self.root, {"real/IMG_0001.ARW": b"a"})
        target = os.path.join(self.tmp, "elsewhere")
        synth.make_tree(target, {"IMG_0009.ARW": b"b"})
        junc = os.path.join(self.root, "junc")
        self.junction(junc, target)
        excluded_junc = os.path.join(self.root, "skip-junc")
        self.junction(excluded_junc, target)
        sym = os.path.join(self.root, "sym")
        made_sym = False
        try:
            os.symlink(target, sym, target_is_directory=True)
            self.addCleanup(os.rmdir, sym)
            made_sym = True
        except OSError:
            pass
        forbidden = {paths.norm(p) for p in (junc, excluded_junc, sym, target)}

        def scandir(path):
            norm = paths.norm(path)
            if any(norm == bad or norm.startswith(bad + "/") for bad in forbidden):
                self.fail(f"scandir entered link or target: {path}")
            return os.scandir(path)

        before = self.listing()
        (sid,) = self.scan(exclude=[excluded_junc], scandir=scandir)
        self.assertEqual(self.status(sid), "complete")
        self.assertEqual(self.listing(), before)
        rows = self.rows()
        links = [r for r in rows if r["ext"] == "<link>"]
        expected_links = {paths.norm(junc)} | ({paths.norm(sym)} if made_sym else set())
        self.assertEqual({r["path_norm"] for r in links}, expected_links)
        self.assertTrue(all(r["size"] == 0 for r in links))
        self.assertTrue(all(r["device"] == 0 for r in links))
        self.assertNotIn(paths.norm(excluded_junc), {r["path_norm"] for r in rows})
        for prefix in (paths.norm(junc) + "/", paths.norm(sym) + "/", paths.norm(excluded_junc) + "/"):
            self.assertFalse(any(r["path_norm"].startswith(prefix) for r in rows))
        self.assertEqual([os.path.basename(r["path_orig"]) for r in rows if r["ext"] != "<link>"],
                         ["IMG_0001.ARW"])

    def test_link_in_storage_container_is_recorded_and_link_in_cache_is_not(self):
        """GIVEN junctions inside both a storage container and a cache container
        WHEN scanned
        THEN only the storage link gets a <link> row and neither link is entered (Rule 11 / Rule 15)."""
        synth.make_tree(self.root, {
            "Mobile Downloads.lrdata/IMG_0001.ARW": b"a",
            "shoot-a previews.lrdata/x.jpg": b"1234",
        })
        target = os.path.join(self.tmp, "elsewhere")
        synth.make_tree(target, {"IMG_0009.ARW": b"b"})
        storage_link = os.path.join(self.root, "Mobile Downloads.lrdata", "IMG_0002.ARW")
        cache_link = os.path.join(self.root, "shoot-a previews.lrdata", "junc")
        self.junction(storage_link, target)
        self.junction(cache_link, target)
        forbidden = {paths.norm(p) for p in (storage_link, cache_link, target)}

        def scandir(path):
            norm = paths.norm(path)
            if any(norm == bad or norm.startswith(bad + "/") for bad in forbidden):
                self.fail(f"scandir entered link or target: {path}")
            return os.scandir(path)

        (sid,) = self.scan(scandir=scandir)
        self.assertEqual(self.status(sid), "complete")
        rows = self.rows()
        containers = {os.path.basename(r["path_orig"]): r["container"] for r in rows if r["ext"] == "lrdata"}
        storage_box = containers["Mobile Downloads.lrdata"]
        cache_box = containers["shoot-a previews.lrdata"]
        self.assertNotEqual(storage_box.split(":")[0], cache_box.split(":")[0])
        self.assertEqual(storage_box.split(":")[0], "storage")
        self.assertEqual(cache_box.split(":")[0], "cache")
        links = [r for r in rows if r["ext"] == "<link>"]
        self.assertEqual([(r["path_norm"], r["size"], r["container"]) for r in links],
                         [(paths.norm(storage_link), 0, storage_box)])
        self.assertNotIn(paths.norm(cache_link), {r["path_norm"] for r in rows})

    def listing(self):
        out = []
        for base, dirs, files in os.walk(self.root):
            dirs[:] = [d for d in dirs if not os.path.islink(os.path.join(base, d))
                       and not os.path.isjunction(os.path.join(base, d))]
            for name in files:
                st = os.stat(os.path.join(base, name))
                out.append((os.path.join(base, name), st.st_size, st.st_mtime_ns))
        return sorted(out)


if __name__ == "__main__":
    unittest.main()

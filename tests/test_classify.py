import itertools
import os
import stat as stat_module
import tempfile
import unittest
from types import SimpleNamespace

from lrclean import classify, paths, store

LIB = "C:/lib"
CAT = "C:/cat"
SHOOT = f"{CAT}/shoot-a.lrcat"
OTHER = f"{CAT}/shoot-b.lrcat"
_OPEN = []


def tearDownModule():
    for conn in _OPEN:
        conn.close()


class Scene:
    """Rows inserted literally, in the stored value forms."""

    def __init__(self, files_status="complete", cat_status="complete"):
        self.conn = store.connect(":memory:")
        _OPEN.append(self.conn)
        self.catalog_roots = (CAT,)
        self.index = itertools.count(1000)
        self.files_scan = store.insert_row(self.conn, "scan", root=LIB, kind="files",
                                           started="t", finished="t", status=files_status)
        self.cat_scan = store.insert_row(self.conn, "scan", root=CAT, kind="catalogs",
                                         started="t", finished="t", status=cat_status)
        self.live = {}

    def file(self, path, content="A", size=100, mtime=5, index=None, placeholder=0,
             container="", ext=None, scan=None, hashed=True, sample=None, full=None,
             device=1):
        name = path.rsplit("/", 1)[-1]
        ext = ext if ext is not None else paths.file_type(name)
        index = next(self.index) if index is None else index
        fid = store.insert_row(
            self.conn, "file", scan_id=scan or self.files_scan, volume=paths.volume(path),
            path_norm=paths.norm(path), path_orig=path, ext=ext, size=size, mtime_ns=mtime,
            attrs=0, placeholder=placeholder, container=container, file_index=index,
            nlink=1, checked_at="t", device=device)
        if hashed:
            store.put_hash(self.conn, file_id=fid, file_index=index, size=size, mtime_ns=mtime,
                           sample=sample if sample is not None else "s" + content,
                           full=full if full is not None else content * 12, hashed_at="t")
        self.live[paths.fs_path(path)] = SimpleNamespace(st_size=size, st_mtime_ns=mtime, st_ino=index)
        return fid

    def catalog(self, source, records=(), status="ok", via="absolute", scan=None, sidecar=0):
        cid = store.insert_row(
            self.conn, "catalog", scan_id=scan or self.cat_scan, source_path=source,
            snapshot_path="", role="shoot", status=status, size=1, mtime_ns=1,
            db_version="1", wal_bytes=0, has_lock=0)
        for rec in records:
            store.insert_row(self.conn, "record", catalog_id=cid, path_norm=paths.norm(rec),
                             path_orig=rec, via=via, ext=rec.rpartition(".")[2].lower(),
                             capture_time="", is_sidecar=sidecar)
        self.conn.commit()
        return cid

    def stat(self, path):
        if path not in self.live:
            raise FileNotFoundError(path)
        return self.live[path]

    def run(self, excluded=(), stale=(), unseen=(), unlisted=(), gone=(), stat=None):
        cov = classify.coverage(
            self.conn, catalog_roots=list(self.catalog_roots), excluded_catalogs=list(excluded),
            stale_catalogs=stale, unseen_catalogs=unseen, unlisted_folders=unlisted, gone_roots=gone,
        )
        found = classify.verdicts(
            self.conn, library_roots=[LIB], excluded_catalogs=list(excluded),
            coverage=cov, stat=stat or self.stat)
        return {v.path_orig.rsplit("/", 1)[-1] + "@" + v.path_orig.rsplit("/", 2)[-2]: v
                for v in found}


def pair(scene, **kw):
    """An unrecorded file U and a recorded identical twin T; returns the verdict of U."""
    scene.file(f"{LIB}/shoot-a/IMG_0001.ARW", **kw)
    scene.file(f"{LIB}/shoot-b/IMG_0001.ARW", **kw)
    scene.catalog(SHOOT, [f"{LIB}/shoot-b/IMG_0001.ARW"])
    return scene.run()["IMG_0001.ARW@shoot-a"]


class RootStateTests(unittest.TestCase):
    def test_rule1_only_the_latest_complete_scan_is_classified(self):
        """GIVEN a complete scan superseded by a newer complete, partial, running, or not_connected scan
        WHEN root_states and verdicts run
        THEN only the latest scan is considered and non-complete scans produce no verdicts (Rule 1)."""
        for status, expected in [("complete", "complete"), ("partial", "partial"),
                                 ("running", "partial"), ("not_connected", "not_connected")]:
            with self.subTest(status):
                scene = Scene()
                scene.file(f"{LIB}/shoot-a/IMG_0001.ARW")
                newer = store.insert_row(scene.conn, "scan", root=LIB.upper(), kind="files",
                                         started="t", finished="", status=status)
                state = classify.root_states(scene.conn, [LIB])[0]
                self.assertEqual((state.scan_id, state.status), (newer, expected))
                self.assertEqual(scene.run(), {})
                if status == "complete":
                    scene.file(f"{LIB}/shoot-b/IMG_0002.ARW", scan=newer)
                    self.assertEqual(list(scene.run()), ["IMG_0002.ARW@shoot-b"])

    def test_rule1_a_root_never_scanned_has_no_verdict(self):
        """GIVEN a configured library root with no scan rows
        WHEN root_states runs
        THEN it reports scan_id=None and status=not_scanned (Rule 1)."""
        scene = Scene()
        state = classify.root_states(scene.conn, ["C:/never"])[0]
        self.assertEqual((state.scan_id, state.status), (None, "not_scanned"))

    def test_rule1_eligible_files_skip_cache_unreadable_and_sidecars(self):
        """GIVEN photo, sidecar, cache, storage, unknown container, unreadable, and link rows
        WHEN eligible_files and inventoried_files run
        THEN eligible_files keeps only non-cache photos while inventoried_files includes sidecars (Rule 1 / Rule 11 / Rule 15)."""
        scene = Scene()
        scene.file(f"{LIB}/shoot-a/IMG_0001.ARW")
        scene.file(f"{LIB}/shoot-a/IMG_0001.xmp")
        scene.file(f"{LIB}/shoot-a/previews.lrdata", container="cache:c:/lib/shoot-a")
        scene.file(f"{LIB}/shoot-a/inside.jpg", container="cache:c:/lib/shoot-a")
        scene.file(f"{LIB}/shoot-a/store.lrdata", container="storage:c:/lib/shoot-a/store.lrdata")
        scene.file(f"{LIB}/shoot-a/other.lrdata", container="unknown:c:/lib/shoot-a/other.lrdata")
        scene.file(f"{LIB}/shoot-c", ext="<unreadable>", size=0)
        scene.file(f"{LIB}/shoot-d", ext="<link>", size=0)
        names = [r["path_orig"] for r in classify.eligible_files(scene.conn, library_roots=[LIB])]
        self.assertEqual(names, [f"{LIB}/shoot-a/IMG_0001.ARW"])
        self.assertEqual(len(classify.inventoried_files(scene.conn, [LIB])), 2)
        everything = classify.inventoried_files(scene.conn, [LIB])
        self.assertEqual(len(everything), 2)


class RecordedTests(unittest.TestCase):
    def test_rules3_5_a_file_is_recorded_by_every_spelling_and_source(self):
        """GIVEN catalog records differing in case, slash, Unicode normalization, relative via, sidecar flag, or partial catalog status
        WHEN verdicts run
        THEN the matching file is marked recorded (Rule 2 / Rule 3 / Rule 5)."""
        cases = {
            "case": (f"{LIB}/Shoot-A/img_0001.arw", {}),
            "slash": (f"{LIB}\\shoot-a\\IMG_0001.ARW", {}),
            "nfc": (f"{LIB}/shoot-a/Cafe\u0301.ARW", {}),
            "relative": (f"{LIB}/shoot-a/IMG_0001.ARW", {"via": "relative"}),
            "sidecar": (f"{LIB}/shoot-a/IMG_0001.ARW", {"sidecar": 1}),
            "partial catalog": (f"{LIB}/shoot-a/IMG_0001.ARW", {"status": "partial"}),
        }
        for name, (recorded_as, kw) in cases.items():
            with self.subTest(name):
                scene = Scene()
                on_disk = f"{LIB}/shoot-a/Caf\u00e9.ARW" if name == "nfc" else f"{LIB}/shoot-a/IMG_0001.ARW"
                scene.file(on_disk)
                scene.catalog(SHOOT, [recorded_as], **kw)
                self.assertTrue(next(iter(scene.run().values())).recorded)

    def test_rule3_a_second_catalog_records(self):
        """GIVEN a file unrecorded in the first catalog and recorded in a second catalog
        WHEN verdicts run
        THEN the file is marked recorded (Rule 3)."""
        scene = Scene()
        scene.file(f"{LIB}/shoot-a/IMG_0001.ARW")
        scene.catalog(SHOOT, [])
        scene.catalog(OTHER, [f"{LIB}/shoot-a/IMG_0001.ARW"])
        self.assertTrue(next(iter(scene.run().values())).recorded)

    def test_rule3_an_old_state_catalog_still_records(self):
        """GIVEN a file recorded only in an old_state catalog
        WHEN verdicts run
        THEN the file is marked recorded (Rule 3)."""
        scene = Scene()
        scene.file(f"{LIB}/shoot-a/IMG_0001.ARW")
        cid = scene.catalog(SHOOT, [f"{LIB}/shoot-a/IMG_0001.ARW"])
        scene.conn.execute('UPDATE "catalog" SET role = ? WHERE id = ?', ("old_state", cid))
        self.assertTrue(next(iter(scene.run().values())).recorded)

    def test_rule5_an_owner_excluded_catalog_does_not_record(self):
        """GIVEN a file recorded only in a catalog passed in excluded_catalogs
        WHEN verdicts run
        THEN the file is not marked recorded (Rule 3 / Rule 5)."""
        scene = Scene()
        scene.file(f"{LIB}/shoot-a/IMG_0001.ARW")
        scene.catalog(SHOOT, [f"{LIB}/shoot-a/IMG_0001.ARW"])
        self.assertTrue(next(iter(scene.run().values())).recorded)
        self.assertFalse(next(iter(scene.run(excluded=[SHOOT.upper()]).values())).recorded)

    def test_rule3_same_name_elsewhere_and_a_like_named_folder_are_not_recorded(self):
        """GIVEN catalog records in a different folder or like-named folder
        WHEN verdicts run
        THEN files on disk are not marked recorded (Rule 3)."""
        scene = Scene()
        scene.file(f"{LIB}/shoot-a/IMG_0001.ARW")
        scene.file(f"{LIB}/shoot-a-copy/IMG_0002.ARW", content="B")
        scene.catalog(SHOOT, [f"{LIB}/shoot-b/IMG_0001.ARW", f"{LIB}/shoot-a/IMG_0002.ARW"])
        self.assertFalse(any(v.recorded for v in scene.run().values()))

    def test_rule3_unrecorded_unreadable_and_empty_catalogs_record_nothing(self):
        """GIVEN records belonging to unreadable or empty catalogs
        WHEN recorded_norms runs
        THEN no path norms are returned (Rule 3)."""
        scene = Scene()
        scene.catalog(SHOOT, [f"{LIB}/shoot-a/IMG_0001.ARW"], status="unreadable")
        scene.catalog(OTHER, [f"{LIB}/shoot-a/IMG_0002.ARW"], status="empty")
        self.assertEqual(classify.recorded_norms(scene.conn, excluded_catalogs=[]), set())


class CoverageTests(unittest.TestCase):
    def test_rule5_a_limiting_catalog_makes_the_would_be_safe_file_incomplete(self):
        """GIVEN a second catalog with status unreadable, partial, empty, or ok
        WHEN verdicts run on a twin pair
        THEN unreadable and partial make coverage_incomplete while empty and ok allow safe_candidate (Rule 5)."""
        for status, limits in [("unreadable", True), ("partial", True), ("empty", False), ("ok", False)]:
            with self.subTest(status):
                scene = Scene()
                scene.catalog(OTHER, [], status=status)
                found = pair(scene)
                self.assertEqual(found.klass, "coverage_incomplete" if limits else "safe_candidate")
                if limits:
                    self.assertIn(OTHER, found.how_decided)
                    self.assertTrue(found.how_decided.startswith(
                        "not recorded by the catalogs that could be read; coverage incomplete: "))

    def test_rule5_exclusion_is_read_from_the_argument_at_every_verdict(self):
        """GIVEN an unreadable catalog
        WHEN verdicts run without and with that catalog in excluded_catalogs
        THEN the twin shifts from coverage_incomplete to safe_candidate (Rule 5)."""
        scene = Scene()
        scene.catalog(OTHER, [], status="unreadable")
        scene.file(f"{LIB}/shoot-a/IMG_0001.ARW")
        scene.file(f"{LIB}/shoot-b/IMG_0001.ARW")
        scene.catalog(SHOOT, [f"{LIB}/shoot-b/IMG_0001.ARW"])
        key = "IMG_0001.ARW@shoot-a"
        self.assertEqual(scene.run()[key].klass, "coverage_incomplete")
        self.assertEqual(scene.run(excluded=[OTHER.upper()])[key].klass, "safe_candidate")

    def test_rule5_a_catalog_root_not_read_whole_limits_coverage(self):
        """GIVEN a catalog root that is partial, not_connected, running, unscanned, or gone
        WHEN verdicts run
        THEN the twin becomes coverage_incomplete naming the root and cause (Rule 5)."""
        for status in ["partial", "not_connected", "running", None, "gone"]:
            with self.subTest(status):
                scene = Scene(cat_status="complete" if status in (None, "gone") else status)
                if status is None:
                    scene.catalog_roots = (CAT, "C:/never")
                scene.file(f"{LIB}/shoot-a/IMG_0001.ARW")
                scene.file(f"{LIB}/shoot-b/IMG_0001.ARW")
                scene.catalog(SHOOT, [f"{LIB}/shoot-b/IMG_0001.ARW"])
                found = scene.run(gone=[CAT] if status == "gone" else ())["IMG_0001.ARW@shoot-a"]
                self.assertEqual(found.klass, "coverage_incomplete")
                label = {"partial": "partial", "running": "partial",
                         "not_connected": "not connected", None: "not scanned",
                         "gone": "not connected now"}[status]
                root = "C:/never" if status is None else CAT
                self.assertIn(f"{root} ({label})", found.how_decided)

    def test_rule5_stale_catalogs_limit_unless_the_owner_excluded_them(self):
        """GIVEN stale, unseen, unreadable, partial, unlisted, gone, or non-directory catalog coverage conditions
        WHEN coverage and verdicts run
        THEN all limiting kinds are reported in order unless excluded (Rule 5)."""
        scene = Scene()
        scene.file(f"{LIB}/shoot-a/IMG_0001.ARW")
        scene.file(f"{LIB}/shoot-b/IMG_0001.ARW")
        scene.catalog(SHOOT, [f"{LIB}/shoot-b/IMG_0001.ARW"])
        scene.catalog(OTHER, [])
        key = "IMG_0001.ARW@shoot-a"
        stale = scene.run(stale=[OTHER])[key]
        self.assertEqual(stale.klass, "coverage_incomplete")
        self.assertIn(f"{OTHER} (changed since its snapshot)", stale.how_decided)
        self.assertEqual(scene.run(stale=[OTHER], excluded=[OTHER])[key].klass, "safe_candidate")
        cover = classify.coverage(scene.conn, catalog_roots=[CAT], excluded_catalogs=[OTHER.upper()],
                                  stale_catalogs=[OTHER])
        self.assertEqual((cover.complete, cover.limiting, cover.kinds), (True, [], ()))

        # Natural producer cases for all 9 coverage kinds plus a mixed-cause ordering check.
        removed_root = "C:/removed-cats"
        removed_cat = f"{removed_root}/old.lrcat"
        unseen_cat = f"{CAT}/late.lrcat"
        unlisted_dir = f"{CAT}/locked"
        gone_root = "C:/cats2"
        non_dir_root = "C:/cats-file"
        self.assertEqual(len({gone_root, non_dir_root, CAT}), 3)
        cases = {
            "catalog_unreadable": (
                lambda s: s.catalog(OTHER, [], status="unreadable"),
                {},
                [("catalog_unreadable", OTHER)],
            ),
            "root_not_scanned": (
                lambda s: None,
                {"catalog_roots": [CAT, "C:/never"]},
                [("root_not_scanned", "C:/never (not scanned)")],
            ),
            "root_not_connected": (
                lambda s: store.finish_scan(s.conn, store.begin_scan(s.conn, "C:/off", "catalogs"), "not_connected"),
                {"catalog_roots": [CAT, "C:/off"]},
                [("root_not_connected", "C:/off (not connected)")],
            ),
            "root_partial": (
                lambda s: store.finish_scan(s.conn, store.begin_scan(s.conn, "C:/part", "catalogs"), "partial"),
                {"catalog_roots": [CAT, "C:/part"]},
                [("root_partial", "C:/part (partial)")],
            ),
            "catalog_changed": (
                lambda s: s.catalog(OTHER, []),
                {"stale_catalogs": [OTHER]},
                [("catalog_changed", f"{OTHER} (changed since its snapshot)")],
            ),
            "removed_root_catalog_changed": (
                lambda s: (
                    lambda sid: store.insert_row(
                        s.conn, "catalog", scan_id=sid, source_path=removed_cat, snapshot_path="",
                        role="shoot", status="ok", size=1, mtime_ns=1, db_version="1", wal_bytes=0, has_lock=0,
                    )
                )(store.insert_row(s.conn, "scan", root=removed_root, kind="catalogs", started="t",
                                   finished="t", status="complete")),
                {"stale_catalogs": [removed_cat]},
                [("removed_root_catalog_changed", f"{removed_cat} (changed since its snapshot)")],
            ),
            "catalog_appeared": (
                lambda s: None,
                {"unseen_catalogs": [unseen_cat]},
                [("catalog_appeared", f"{unseen_cat} (appeared since the catalogs scan)")],
            ),
            "folder_unlisted": (
                lambda s: None,
                {"unlisted_folders": [unlisted_dir]},
                [("folder_unlisted", f"{unlisted_dir} (could not be listed)")],
            ),
            "root_not_connected_now": (
                lambda s: None,
                {"gone_roots": [gone_root]},
                [("root_not_connected_now", f"{gone_root} (not connected now)")],
            ),
            "root_not_a_directory": (
                lambda s: None,
                {"non_dir_roots": [non_dir_root]},
                [("root_not_a_directory", f"{non_dir_root} (not a folder)")],
            ),
        }
        for name, (setup, kw, want) in cases.items():
            with self.subTest(kind=name):
                s = Scene()
                setup(s)
                s.conn.commit()
                cov = classify.coverage(s.conn, catalog_roots=kw.pop("catalog_roots", [CAT]),
                                        excluded_catalogs=[], **kw)
                self.assertFalse(cov.complete)
                self.assertEqual(list(zip(cov.kinds, cov.limiting)), want)
        with self.subTest("mixed causes preserve order"):
            mixed = classify.coverage(
                scene.conn, catalog_roots=[CAT], excluded_catalogs=[],
                stale_catalogs=[OTHER], unseen_catalogs=[unseen_cat],
                unlisted_folders=[unlisted_dir], gone_roots=[gone_root],
            )
            self.assertEqual(
                list(zip(mixed.kinds, mixed.limiting)),
                [
                    ("catalog_changed", f"{OTHER} (changed since its snapshot)"),
                    ("catalog_appeared", f"{unseen_cat} (appeared since the catalogs scan)"),
                    ("folder_unlisted", f"{unlisted_dir} (could not be listed)"),
                    ("root_not_connected_now", f"{gone_root} (not connected now)"),
                ],
            )
        with self.subTest("absent_catalog_roots uses injected stat seam"):
            def fake_stat(path):
                norm = paths.norm(path)
                if norm == "c:/ok":
                    return SimpleNamespace(st_mode=stat_module.S_IFDIR | 0o755)
                if norm == "c:/file":
                    return SimpleNamespace(st_mode=stat_module.S_IFREG | 0o644)
                raise FileNotFoundError(path)

            self.assertEqual(
                classify.absent_catalog_roots(["C:/ok", "C:/gone", "C:/file"], stat=fake_stat),
                (["C:/gone"], ["C:/file"]),
            )
        with self.subTest("folder_unlisted ignores excluded_catalogs"):
            cov = classify.coverage(
                scene.conn, catalog_roots=[CAT], excluded_catalogs=[unlisted_dir.upper()],
                unlisted_folders=[unlisted_dir],
            )
            self.assertFalse(cov.complete)
            self.assertEqual(list(zip(cov.kinds, cov.limiting)),
                             [("folder_unlisted", f"{unlisted_dir} (could not be listed)")])
        with self.subTest("stale catalog under gone or non-directory root does not duplicate catalog_changed"):
            for kw_name, kind, label in (("gone_roots", "root_not_connected_now", "not connected now"),
                                         ("non_dir_roots", "root_not_a_directory", "not a folder")):
                cov = classify.coverage(
                    scene.conn, catalog_roots=[CAT], excluded_catalogs=[],
                    stale_catalogs=[SHOOT], **{kw_name: [CAT]},
                )
                self.assertEqual(list(zip(cov.kinds, cov.limiting)), [(kind, f"{CAT} ({label})")])

    def test_rule5_unseen_catalogs_limit_unless_the_owner_excluded_them(self):
        """GIVEN unseen catalogs or unlisted folders
        WHEN verdicts run with excluded_catalogs
        THEN unseen catalogs can be excluded while unlisted folders remain coverage_incomplete (Rule 5)."""
        scene = Scene()
        scene.file(f"{LIB}/shoot-a/IMG_0001.ARW")
        scene.file(f"{LIB}/shoot-b/IMG_0001.ARW")
        scene.catalog(SHOOT, [f"{LIB}/shoot-b/IMG_0001.ARW"])
        key = "IMG_0001.ARW@shoot-a"
        self.assertEqual(scene.run()[key].klass, "safe_candidate")
        unseen = scene.run(unseen=[OTHER])[key]
        self.assertEqual(unseen.klass, "coverage_incomplete")
        self.assertIn(f"{OTHER} (appeared since the catalogs scan)", unseen.how_decided)
        self.assertEqual(scene.run(unseen=[OTHER], excluded=[OTHER.upper()])[key].klass,
                         "safe_candidate")
        self.assertEqual(scene.run(unlisted=[f"{CAT}/hidden"], excluded=[f"{CAT}/hidden".upper()])[key].klass,
                         "coverage_incomplete")

    def test_rule5_each_cause_kind_names_a_cure_that_can_work(self):
        """GIVEN each coverage limiting kind and a mixed tuple
        WHEN classify.cure runs
        THEN each kind maps to its distinct workable cure without false advice and mixed causes deduplicate in order (Rule 5)."""
        unreadable = "run catalogs again once the catalog can be read, or add it to excluded_catalogs"
        connect = "connect the drive of the catalog root, then run catalogs again"
        non_dir = "restore the catalog root folder or update catalog_roots, then run catalogs again"
        readable = "make every folder of the catalog root readable, then run catalogs again"
        removed = "restore the catalog, re-add its root to catalog_roots and run catalogs again, or add it to excluded_catalogs"
        rerun = "run catalogs again"
        distinct = (unreadable, connect, non_dir, readable, removed, rerun)
        self.assertEqual(len(set(distinct)), 6)
        expected = {
            "catalog_unreadable": unreadable,
            "root_not_connected": connect,
            "root_not_connected_now": connect,
            "root_not_a_directory": non_dir,
            "root_partial": readable,
            "folder_unlisted": readable,
            "removed_root_catalog_changed": removed,
            "root_not_scanned": rerun,
            "catalog_changed": rerun,
            "catalog_appeared": rerun,
        }
        for kind, want in expected.items():
            with self.subTest(kind=kind):
                got = classify.cure(classify.Coverage(False, ["x"], (kind,)))
                self.assertEqual(got, want)
                for other in distinct:
                    if other != want and other != rerun:
                        self.assertNotIn(other, got)
        with self.subTest("mixed deduplicates in first-seen order"):
            cov = classify.Coverage(
                False, ["a", "b", "c", "d"],
                ("catalog_unreadable", "root_not_connected_now", "catalog_unreadable", "removed_root_catalog_changed"),
            )
            self.assertEqual(classify.cure(cov), f"{unreadable}; {connect}; {removed}")
        with self.subTest("empty kinds defaults to run catalogs again"):
            self.assertEqual(classify.cure(classify.Coverage(False, ["x"], ())), rerun)


class IdenticalTests(unittest.TestCase):
    def test_rule8_identical_content_under_two_names_is_a_safe_candidate(self):
        """GIVEN an unrecorded file with a recorded twin sharing size and full hash
        WHEN verdicts run
        THEN the unrecorded file is safe_candidate naming its twin_file_id and group (Rule 8)."""
        scene = Scene()
        scene.file(f"{LIB}/shoot-a/IMG_0001.ARW")
        twin = scene.file(f"{LIB}/shoot-b/IMG_0001.ARW")
        scene.catalog(SHOOT, [f"{LIB}/shoot-b/IMG_0001.ARW"])
        found = scene.run()["IMG_0001.ARW@shoot-a"]
        self.assertEqual(found.klass, "safe_candidate")
        self.assertFalse(found.recorded)
        self.assertEqual(found.group, "100:" + "A" * 12)
        self.assertEqual(found.twin_file_id, twin)
        self.assertIn(f"{LIB}/shoot-b/IMG_0001.ARW", found.how_decided)

    def test_rule8_same_name_with_different_content_is_not_identical(self):
        """GIVEN two files with the same name, size, and sample hash but different full hashes
        WHEN verdicts run
        THEN the unrecorded file is unique_unrecorded (Rule 8)."""
        scene = Scene()
        scene.file(f"{LIB}/shoot-a/IMG_0001.ARW", content="A", sample="same")
        scene.file(f"{LIB}/shoot-b/IMG_0001.ARW", content="B", sample="same")
        scene.catalog(SHOOT, [f"{LIB}/shoot-b/IMG_0001.ARW"])
        found = scene.run()["IMG_0001.ARW@shoot-a"]
        self.assertEqual(found.klass, "unique_unrecorded")
        self.assertEqual(found.group, "")

    def test_rule8_equal_sample_alone_with_an_unhashed_collision_is_not_compared(self):
        """GIVEN a sample-matching twin missing a full hash
        WHEN verdicts run
        THEN the unrecorded file is classified as not_compared (Rule 8)."""
        scene = Scene()
        scene.file(f"{LIB}/shoot-a/IMG_0001.ARW", content="A")
        scene.file(f"{LIB}/shoot-b/IMG_0001.ARW", content="A", full="")
        scene.catalog(SHOOT, [f"{LIB}/shoot-b/IMG_0001.ARW"])
        self.assertEqual(scene.run()["IMG_0001.ARW@shoot-a"].klass, "not_compared")

    def test_rule9_a_stale_hash_row_gives_not_compared(self):
        """GIVEN a file whose hash row mismatches file_index, size, or mtime_ns
        WHEN verdicts run
        THEN it is classified as not_compared (Rule 9)."""
        for field in ["file_index", "size", "mtime_ns"]:
            with self.subTest(field):
                scene = Scene()
                fid = scene.file(f"{LIB}/shoot-a/IMG_0001.ARW")
                scene.file(f"{LIB}/shoot-b/IMG_0001.ARW")
                scene.catalog(SHOOT, [f"{LIB}/shoot-b/IMG_0001.ARW"])
                scene.conn.execute(f'UPDATE "hash" SET {field} = {field} + 1 WHERE file_id = ?', (fid,))
                self.assertEqual(scene.run()["IMG_0001.ARW@shoot-a"].klass, "not_compared")

    def test_rule9_a_sample_only_file_beside_a_fully_hashed_one_is_not_compared(self):
        """GIVEN a file with only a sample hash sharing size and sample with a fully hashed twin
        WHEN verdicts run
        THEN it is classified as not_compared (Rule 9)."""
        scene = Scene()
        scene.file(f"{LIB}/shoot-a/IMG_0001.ARW", content="A", sample="same", full="")
        scene.file(f"{LIB}/shoot-b/IMG_0001.ARW", content="B", sample="same")
        scene.catalog(SHOOT, [f"{LIB}/shoot-b/IMG_0001.ARW"])
        self.assertEqual(scene.run()["IMG_0001.ARW@shoot-a"].klass, "not_compared")

    def test_rule9_duplicates_nothing_needs_every_same_size_file_compared(self):
        """GIVEN an unhashed or placeholder file of the same size vs another extension
        WHEN verdicts run
        THEN same-extension unhashed/placeholder siblings force not_compared while other-extension or different-size files stay unique_unrecorded (Rule 9)."""
        for blind in ["never hashed", "placeholder", "other kind"]:
            with self.subTest(blind):
                scene = Scene()
                scene.file(f"{LIB}/shoot-a/IMG_0001.ARW", content="B")
                scene.file(f"{LIB}/shoot-a/IMG_0002.ARW", content="C", size=7)
                name = "IMG_0003.JPG" if blind == "other kind" else "IMG_0003.ARW"
                scene.file(f"{LIB}/shoot-a/{name}", hashed=False, placeholder=int(blind == "placeholder"))
                found = scene.run()
                first = found["IMG_0001.ARW@shoot-a"]
                self.assertEqual(first.klass, "unique_unrecorded" if blind == "other kind" else "not_compared")
                if blind != "other kind":
                    self.assertIn("1 other file(s) of the same size", first.how_decided)
                self.assertEqual(found["IMG_0002.ARW@shoot-a"].klass, "unique_unrecorded")

    def test_rule9_a_recorded_identical_copy_with_a_stale_hash_leaves_the_file_not_compared(self):
        """GIVEN an unrecorded file whose recorded twin has a stale hash row
        WHEN verdicts run
        THEN the unrecorded file is classified as not_compared (Rule 9)."""
        scene = Scene()
        scene.file(f"{LIB}/shoot-a/IMG_0001.ARW")
        twin = scene.file(f"{LIB}/shoot-b/IMG_0001.ARW")
        scene.catalog(SHOOT, [f"{LIB}/shoot-b/IMG_0001.ARW"])
        scene.conn.execute('UPDATE "hash" SET size = size + 1 WHERE file_id = ?', (twin,))
        self.assertEqual(scene.run()["IMG_0001.ARW@shoot-a"].klass, "not_compared")

    def test_rule10_two_names_with_one_file_index_are_one_file(self):
        """GIVEN two paths sharing nonzero file_index 77 on one device, under two spellings, or on two devices
        WHEN verdicts run
        THEN equal device and index give same_file in one volume:index group while another device
        stays separate (Rule 10)."""
        cases = [
            ("hard link", f"{LIB}/shoot-a/IMG_0001.ARW", f"{LIB}/shoot-b/IMG_0001.ARW",
             1, 1, "equal", True),
            ("two spellings", f"{LIB}/shoot-a/IMG_0001.ARW", "W:/shoot-a/IMG_0001.ARW",
             1, 1, "differ", True),
            ("two devices", f"{LIB}/shoot-a/IMG_0001.ARW", f"{LIB}/shoot-b/IMG_0001.ARW",
             1, 2, "equal", False),
        ]
        for name, first, second, first_device, second_device, volume_relation, aliased in cases:
            with self.subTest(name):
                scene = Scene()
                scene.file(first, index=77, device=first_device)
                scene.file(second, index=77, device=second_device)
                scene.catalog(SHOOT, [second])
                rows = {r["path_orig"]: r for r in scene.conn.execute('SELECT * FROM "file"')}
                self.assertEqual((rows[first]["device"], rows[second]["device"]),
                                 (first_device, second_device))
                self.assertEqual((rows[first]["file_index"], rows[second]["file_index"]), (77, 77))
                if volume_relation == "differ":
                    self.assertNotEqual(rows[first]["volume"], rows[second]["volume"])
                else:
                    self.assertEqual(rows[first]["volume"], rows[second]["volume"])
                cov = classify.coverage(scene.conn, catalog_roots=[CAT], excluded_catalogs=[])
                found = {v.path_orig: v for v in classify.verdicts(
                    scene.conn, library_roots=[LIB], excluded_catalogs=[],
                    coverage=cov, stat=scene.stat)}
                self.assertEqual(set(found), {first, second})
                if aliased:
                    for path in (first, second):
                        self.assertEqual((found[path].klass, found[path].group),
                                         ("same_file", "c::77"))
                else:
                    self.assertNotIn("same_file", (found[first].klass, found[second].klass))
                    self.assertEqual(found[first].klass, "safe_candidate")
                self.assertTrue(found[second].recorded)

    def test_rule10_file_index_zero_never_aliases(self):
        """GIVEN two paths both having file_index=0
        WHEN verdicts run
        THEN they are not aliased as same_file and the unrecorded copy becomes safe_candidate (Rule 10)."""
        scene = Scene()
        scene.file(f"{LIB}/shoot-a/IMG_0001.ARW", index=0)
        scene.file(f"{LIB}/shoot-b/IMG_0001.ARW", index=0)
        scene.catalog(SHOOT, [f"{LIB}/shoot-b/IMG_0001.ARW"])
        self.assertEqual(scene.run()["IMG_0001.ARW@shoot-a"].klass, "safe_candidate")

    def test_rule8_a_placeholder_twin_is_rejected(self):
        """GIVEN an unrecorded file whose only recorded twin is a placeholder
        WHEN verdicts run
        THEN the placeholder is klass=placeholder and the unrecorded file is not_compared (Rule 7 / Rule 8)."""
        scene = Scene()
        scene.file(f"{LIB}/shoot-a/IMG_0001.ARW")
        scene.file(f"{LIB}/shoot-b/IMG_0001.ARW", placeholder=1)
        scene.catalog(SHOOT, [f"{LIB}/shoot-b/IMG_0001.ARW"])
        found = scene.run()
        self.assertEqual(found["IMG_0001.ARW@shoot-a"].klass, "not_compared")
        self.assertEqual(found["IMG_0001.ARW@shoot-b"].klass, "placeholder")


class ResumeTests(unittest.TestCase):
    def test_rule13_a_missing_or_changed_file_or_twin_is_changed_since_scan(self):
        """GIVEN a safe_candidate pair where file or twin is gone, changed in size/mtime/index, or became a placeholder at report stat
        WHEN verdicts run
        THEN the file becomes changed_since_scan naming who changed (Rule 13)."""
        a, b = f"{LIB}/shoot-a/IMG_0001.ARW", f"{LIB}/shoot-b/IMG_0001.ARW"
        cases = [
            ("file gone", a, None, "file"), ("twin gone", b, None, "twin"),
            ("file size", a, ("st_size", 101), "file"), ("twin size", b, ("st_size", 101), "twin"),
            ("file mtime", a, ("st_mtime_ns", 6), "file"), ("twin mtime", b, ("st_mtime_ns", 6), "twin"),
            ("file index", a, ("st_ino", 1), "file"), ("twin index", b, ("st_ino", 1), "twin"),
            ("file placeholder", a, ("st_file_attributes", 0x400000),
             "file is now an online-only placeholder"),
            ("twin placeholder", b, ("st_file_attributes", 0x1000),
             "twin is now an online-only placeholder"),
        ]
        for name, victim, change, who in cases:
            with self.subTest(name):
                scene = Scene()
                scene.file(a)
                scene.file(b)
                scene.catalog(SHOOT, [b])
                if change is None:
                    del scene.live[victim]
                else:
                    setattr(scene.live[victim], *change)
                found = scene.run()["IMG_0001.ARW@shoot-a"]
                self.assertEqual(found.klass, "changed_since_scan")
                self.assertIn(who, found.how_decided)

    def test_rule13_unchanged_files_stay_safe_and_stat_gets_the_fs_path(self):
        r"""GIVEN an unchanged safe_candidate at a path over 260 chars
        WHEN verdicts run
        THEN stat receives the \\?\ fs_path and the verdict remains safe_candidate (Rule 4 / Rule 13)."""
        scene = Scene()
        long_dir = "/".join(["C:/lib", "d" * 120, "e" * 120])
        a, b = f"{long_dir}/IMG_0001.ARW", f"{LIB}/shoot-b/IMG_0001.ARW"
        scene.file(a)
        scene.file(b)
        scene.catalog(SHOOT, [b])
        asked = []

        def stat(path):
            asked.append(path)
            return scene.stat(path)

        found = scene.run(stat=stat)["IMG_0001.ARW@" + "e" * 120]
        self.assertEqual(found.klass, "safe_candidate")
        self.assertIn(paths.fs_path(a), asked)
        self.assertTrue(paths.fs_path(a).startswith("\\\\?\\"))

    def test_rule13_a_stored_index_above_2_63_matches_its_signed_stat_value(self):
        """GIVEN a file with stored signed64 file_index from st_ino >= 2**63
        WHEN verdicts run
        THEN fresh stat matches without triggering changed_since_scan (Rule 10 / Rule 13)."""
        scene = Scene()
        scene.file(f"{LIB}/shoot-a/IMG_0001.ARW", index=paths.signed64(2**63 + 5))
        scene.file(f"{LIB}/shoot-b/IMG_0001.ARW")
        scene.catalog(SHOOT, [f"{LIB}/shoot-b/IMG_0001.ARW"])
        scene.live[f"{LIB}/shoot-a/IMG_0001.ARW"].st_ino = 2**63 + 5
        found = scene.run()["IMG_0001.ARW@shoot-a"]
        self.assertEqual(found.klass, "safe_candidate")

    def test_rule4_files_at_261_character_paths_stay_safe_with_real_stat(self):
        """GIVEN real files on disk at paths over LONG_LIMIT
        WHEN verdicts run with real os.stat
        THEN the unrecorded copy stays safe_candidate (Rule 4 / Rule 13)."""
        with tempfile.TemporaryDirectory() as tmp:
            base = os.path.abspath(tmp).replace("\\", "/")
            deep = [f"{base}/{'d' * 60}/{'e' * 60}/{'f' * 60}/g{'h' * 40}-{tag}/IMG_0001.ARW"
                    for tag in "ab"]
            self.assertGreater(len(deep[0]), paths.LONG_LIMIT)
            scene = Scene()
            for path in deep:
                os.makedirs(paths.fs_path(os.path.dirname(path).replace("/", "\\")), exist_ok=True)
                with open(paths.fs_path(path.replace("/", "\\")), "wb") as handle:
                    handle.write(b"x" * 10)
                st = os.stat(paths.fs_path(path.replace("/", "\\")))
                scene.file(path, size=st.st_size, mtime=st.st_mtime_ns, index=paths.signed64(st.st_ino))
            scene.catalog(SHOOT, [deep[1]])
            cov = classify.coverage(scene.conn, catalog_roots=[CAT], excluded_catalogs=[])
            found = classify.verdicts(scene.conn, library_roots=[LIB], excluded_catalogs=[], coverage=cov)
            self.assertEqual([v.klass for v in found], ["safe_candidate", "recorded"])


class GroupTests(unittest.TestCase):
    def three(self, recorded):
        scene = Scene()
        names = [f"{LIB}/shoot-{c}/IMG_0001.ARW" for c in "abc"]
        for name in names:
            scene.file(name)
        scene.catalog(SHOOT, [names[i] for i in recorded])
        return {k.split("@")[1]: v for k, v in scene.run().items()}

    def test_section4_three_identical_none_recorded_all_need_an_eye(self):
        """GIVEN three identical unrecorded files
        WHEN verdicts run
        THEN all three receive klass=needs_eye_no_recorded in one group (Section 4)."""
        found = self.three([])
        self.assertEqual({v.klass for v in found.values()}, {"needs_eye_no_recorded"})
        self.assertNotIn("unique_unrecorded", {v.klass for v in found.values()})
        self.assertEqual(len({v.group for v in found.values()}), 1)

    def test_section4_two_recorded_get_many_recorded_and_the_unrecorded_is_safe(self):
        """GIVEN three identical files with two recorded and one unrecorded
        WHEN verdicts run
        THEN the recorded copies get needs_eye_many_recorded and the unrecorded copy gets safe_candidate (Section 4)."""
        found = self.three([0, 1])
        self.assertEqual(found["shoot-a"].klass, "needs_eye_many_recorded")
        self.assertEqual(found["shoot-b"].klass, "needs_eye_many_recorded")
        self.assertEqual(found["shoot-c"].klass, "safe_candidate")

    def test_section3_a_lone_recorded_member_with_unrecorded_copies_stays_recorded(self):
        """GIVEN three identical files with one recorded and two unrecorded
        WHEN verdicts run
        THEN the recorded copy stays klass=recorded and unrecorded copies become safe_candidate (Section 3)."""
        found = self.three([0])
        self.assertEqual(found["shoot-a"].klass, "recorded")
        self.assertEqual(found["shoot-b"].klass, "safe_candidate")

    def test_rule12_a_pair_never_changes_the_raws_verdict(self):
        """GIVEN a raw paired with a same-stem JPEG (recorded or unrecorded, plain names or a dot and a space at their
        end) and an unpaired JPEG
        WHEN verdicts run
        THEN the raw verdict and how_decided are unchanged while only the paired JPEG notes paired JPEG (Rule 12)."""
        for raw_name, jpg_name, jpeg_recorded in [("IMG_0001.ARW", "IMG_0001.JPG", False),
                                                  ("IMG_0001.ARW", "IMG_0001.JPG", True),
                                                  ("IMG_0001.ARW.", "IMG_0001.JPG ", False)]:
            with self.subTest(raw=raw_name, jpeg_recorded=jpeg_recorded):
                raw, jpg = f"{LIB}/shoot-a/{raw_name}", f"{LIB}/shoot-a/{jpg_name}"
                scene = Scene()
                scene.file(raw, content="R")
                alone = scene.run()[f"{raw_name}@shoot-a"]
                scene.file(f"{LIB}/shoot-a/IMG_0002.JPG", content="L")
                scene.file(jpg, content="J")
                if jpeg_recorded:
                    scene.catalog(SHOOT, [jpg], sidecar=1)
                found = scene.run()
                self.assertNotIn("paired JPEG", found["IMG_0002.JPG@shoot-a"].how_decided)
                raw_now = found[f"{raw_name}@shoot-a"]
                self.assertEqual((raw_now.klass, raw_now.how_decided), (alone.klass, alone.how_decided))
                self.assertIn("paired JPEG", found[f"{jpg_name}@shoot-a"].how_decided)
                self.assertNotIn("paired JPEG", raw_now.how_decided)

    def test_rule12_a_jpeg_is_never_the_twin_of_a_raw(self):
        """GIVEN an unrecorded raw and a recorded JPEG sharing size and full hash
        WHEN verdicts run
        THEN the raw is not a safe_candidate and has twin_file_id=None (Rule 12)."""
        scene = Scene()
        scene.file(f"{LIB}/shoot-a/IMG_0001.ARW")
        scene.file(f"{LIB}/shoot-b/IMG_0001.JPG")
        scene.catalog(SHOOT, [f"{LIB}/shoot-b/IMG_0001.JPG"])
        found = scene.run()
        self.assertNotEqual(found["IMG_0001.ARW@shoot-a"].klass, "safe_candidate")
        self.assertIsNone(found["IMG_0001.ARW@shoot-a"].twin_file_id)

    def test_every_verdict_explains_itself_and_recorded_matches_the_catalogs(self):
        """GIVEN files covering same_file, placeholder, unhashed, and recorded cases
        WHEN verdicts run
        THEN every verdict has a non-empty how_decided and recorded matches recorded_norms (report promise)."""
        scene = Scene()
        scene.file(f"{LIB}/shoot-a/IMG_0001.ARW", index=1)
        scene.file(f"{LIB}/shoot-a/IMG_0002.ARW", index=1)
        scene.file(f"{LIB}/shoot-a/IMG_0003.ARW", placeholder=1)
        scene.file(f"{LIB}/shoot-a/IMG_0004.ARW", hashed=False)
        scene.file(f"{LIB}/shoot-a/IMG_0005.ARW", content="Z")
        scene.catalog(SHOOT, [f"{LIB}/shoot-a/IMG_0005.ARW"])
        norms = classify.recorded_norms(scene.conn, excluded_catalogs=[])
        cov = classify.coverage(scene.conn, catalog_roots=[CAT], excluded_catalogs=[])
        found = classify.verdicts(scene.conn, library_roots=[LIB], excluded_catalogs=[],
                                  coverage=cov, stat=scene.stat)
        self.assertEqual(len(found), 5)
        for v in found:
            self.assertTrue(v.how_decided)
            self.assertEqual(v.recorded, paths.norm(v.path_orig) in norms)


if __name__ == "__main__":
    unittest.main()

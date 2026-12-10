import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from lrclean import mover_files, paths
from mover_world import World


def stat_of(dev: int, ino: int):
    return SimpleNamespace(st_dev=dev, st_ino=ino)


class WorldCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.world = World(tmp.name)
        self.ctx = self.world.ctx()


class BatchTests(unittest.TestCase):
    def test_rule_39_a_batch_name_is_the_start_stamp_without_separators(self):
        """GIVEN an ISO timestamp
        WHEN batch_name formats it
        THEN separators are stripped for a Rule 39 batch ID."""
        self.assertEqual(mover_files.batch_name("2026-11-19T10:15:00Z"), "20261119T101500Z")

    def test_rule_39_valid_batch_accepts_only_a_whole_stamp(self):
        """GIVEN candidate batch strings
        WHEN valid_batch checks them
        THEN only an exact Rule 39 timestamp is accepted."""
        cases = {"20261119T101500Z": True, "..\\x": False, "20261119T1015Z": False,
                 "20261119T101500Zx": False, "20261119T101500Z\n": False, "x20261119T101500Z": False,
                 "２0261119T101500Z": False, "": False,
                 "20261119\\101500Z": False, "20261119/101500Z": False, "20261119.101500Z": False,
                 "20261119T101500": False, "20261119T101500Q": False,
                 "2026111T101500Z": False, "202611190T101500Z": False,
                 "20261119T10150Z": False, "20261119T1015000Z": False}
        for text, expected in cases.items():
            with self.subTest(text=text):
                self.assertEqual(mover_files.valid_batch(text), expected)


class StagedPathTests(unittest.TestCase):
    def test_rule_37_staged_path_mirrors_the_original_under_the_lowercase_drive(self):
        """GIVEN drive-letter and slash variants
        WHEN staged_path maps them
        THEN the Rule 37 staged path uses lowercase drive."""
        base, batch = os.path.join("D:\\", "tool"), "20261119T101500Z"
        for original in ("C:\\a\\b.arw", "c:\\a\\b.arw", "C:/a/b.arw", "C:\\a\\b.arw\\"):
            with self.subTest(original=original):
                self.assertEqual(mover_files.staged_path(base, batch, original),
                                 os.path.join(base, "work", "staging", batch, "c", "a", "b.arw"))

    def test_rule_37_staged_path_keeps_the_spelling_of_the_rest(self):
        """GIVEN mixed-case folders and filename
        WHEN staged_path maps them
        THEN Rule 37 preserves relative spelling."""
        self.assertEqual(mover_files.staged_path("D:\\t", "b", "E:\\Shoot-A\\IMG_0001.ARW"),
                         os.path.join("D:\\t", "work", "staging", "b", "e", "Shoot-A", "IMG_0001.ARW"))

    def test_rule_37_a_path_that_is_not_plain_and_absolute_with_a_drive_is_refused(self):
        """GIVEN relative, climbed, stream, or bare-drive paths
        WHEN staged_path runs
        THEN Rule 37 raises ValueError."""
        for original in ("\\a\\b.arw", "a\\b.arw", "b.arw", "", "\\a\\b.arw:stream", "1:\\a\\b.arw",
                         "C:\\a\\..\\..\\x", "C:\\a\\b.arw:stream", "C:\\a:\\b.arw", "C:\\a\\z:\\evil",
                         "C:", "C:\\", "C:a\\b"):
            with self.subTest(original=original), self.assertRaises(ValueError):
                mover_files.staged_path("D:\\t", "b", original)


class ResolveTests(WorldCase):
    def with_listing(self, names):
        seams = self.ctx.seams._replace(listdir=lambda folder: list(names))
        return self.ctx._replace(seams=seams)

    def test_rule_40_resolve_finds_the_entry_whatever_the_case_of_the_name(self):
        """GIVEN a file on disk
        WHEN resolve searches in uppercase
        THEN Rule 40 returns the on-disk casing."""
        path = self.world.add("shoot-a/IMG_0001.arw", b"x", 1)
        folder = os.path.dirname(path)
        self.assertEqual(mover_files.resolve(folder, "IMG_0001.ARW", self.ctx), ["IMG_0001.arw"])

    def test_rule_40_resolve_gives_both_entries_of_one_casefold_name(self):
        """GIVEN two entries differing only by case
        WHEN resolve matches that name
        THEN Rule 40 returns both entries."""
        ctx = self.with_listing(["IMG_0001.ARW", "img_0001.arw", "IMG_0002.ARW"])
        self.assertEqual(mover_files.resolve("f", "Img_0001.arw", ctx), ["IMG_0001.ARW", "img_0001.arw"])

    def test_rule_40_resolve_compares_composed_and_decomposed_forms_as_one_name(self):
        """GIVEN an NFD filename in the folder
        WHEN resolve searches with NFC
        THEN Rule 40 matches them."""
        ctx = self.with_listing(["e\u0301.arw"])
        self.assertEqual(mover_files.resolve("f", "\u00e9.ARW", ctx), ["e\u0301.arw"])

    def test_rule_40_resolve_gives_nothing_for_an_unknown_name_or_another_spelling_of_one(self):
        """GIVEN missing, trailing-dot, stream, or short names
        WHEN resolve searches
        THEN Rule 40 returns empty."""
        ctx = self.with_listing(["IMG_0001.ARW"])
        for name in ("IMG_0002.ARW", "IMG_0001.ARW.", "IMG_0001.ARW ", "IMG_0001.ARW:stream", "IMG_00~1.ARW"):
            with self.subTest(name=name):
                self.assertEqual(mover_files.resolve("f", name, ctx), [])


class IdentityTests(unittest.TestCase):
    def test_rule_35_distinct_refuses_an_equal_pair_in_any_position(self):
        """GIVEN stat pairs sharing device and inode
        WHEN distinct checks them
        THEN Rule 35 returns False."""
        a, b, c = stat_of(1, 10), stat_of(2, 20), stat_of(3, 30)
        equal_pair = {"first and second": [a, stat_of(1, 10), c], "second and last": [a, b, stat_of(2, 20)],
                      "first and last": [a, b, stat_of(1, 10)], "two stats": [a, stat_of(1, 10)]}
        for position, stats in equal_pair.items():
            with self.subTest(position):
                self.assertFalse(mover_files.distinct(stats))

    def test_rule_35_distinct_accepts_pairs_that_differ_in_either_field(self):
        """GIVEN stats differing in device or inode, or fewer than two
        WHEN distinct checks
        THEN Rule 35 returns True."""
        cases = {"all differ": [stat_of(1, 10), stat_of(2, 20), stat_of(3, 30)],
                 "same ino, other dev": [stat_of(1, 10), stat_of(2, 10), stat_of(3, 10)],
                 "same dev, other ino": [stat_of(1, 10), stat_of(1, 20), stat_of(1, 30)],
                 "one stat": [stat_of(1, 10)], "none": []}
        for case, stats in cases.items():
            with self.subTest(case):
                self.assertTrue(mover_files.distinct(stats))

    def test_rule_35_other_volume_compares_the_device_only(self):
        """GIVEN two stats
        WHEN other_volume compares them
        THEN Rule 35 checks st_dev only."""
        cases = [(stat_of(1, 10), stat_of(2, 10), True), (stat_of(1, 10), stat_of(2, 20), True),
                 (stat_of(1, 10), stat_of(1, 10), False), (stat_of(1, 10), stat_of(1, 20), False)]
        for a, b, expected in cases:
            with self.subTest(a=a, b=b):
                self.assertEqual(mover_files.other_volume(a, b), expected)


class LinkInPathTests(WorldCase):
    def setUp(self):
        super().setUp()
        self.root = self.world.photo_root
        self.between = os.path.join(self.root, "shoot-a")
        self.between2 = os.path.join(self.between, "day-1")
        self.parent = os.path.join(self.between2, "raw")
        self.target = os.path.join(self.parent, "IMG_0001.ARW")

    def found(self, *links):
        self.world.links.update(links)
        return mover_files.link_in_path(self.root, self.target, self.ctx)

    def test_rule_40_a_link_at_each_position_of_the_walk_is_named(self):
        """GIVEN a link at root, intermediate, or parent folder
        WHEN link_in_path walks
        THEN Rule 40 names that link."""
        for name, link in {"photo_root": self.root, "a folder between": self.between,
                           "another folder between": self.between2, "the parent": self.parent}.items():
            with self.subTest(name):
                self.world.links.clear()
                self.assertEqual(self.found(link), link)

    def test_rule_40_the_first_link_from_photo_root_down_is_named(self):
        """GIVEN multiple links along the path
        WHEN link_in_path walks
        THEN Rule 40 returns the highest link from root."""
        self.assertEqual(self.found(self.parent, self.between2, self.root), self.root)
        self.world.links.clear()
        self.assertEqual(self.found(self.parent, self.between2), self.between2)

    def test_rule_40_no_link_gives_an_empty_text_and_the_target_itself_is_not_tested(self):
        """GIVEN no folder links or a link on the target file
        WHEN link_in_path runs
        THEN Rule 40 returns empty string."""
        self.assertEqual(self.found(), "")
        self.assertEqual(self.found(self.target), "")

    def test_rule_40_a_folder_with_only_the_reparse_attribute_is_not_a_link(self):
        """GIVEN folders carrying only the reparse attribute
        WHEN link_in_path walks
        THEN Rule 40 returns empty string."""
        for folder in (self.root, self.between, self.parent):
            self.world.attrs[paths.norm(folder)] = 0x400
        self.assertEqual(self.found(), "")

    def test_rule_40_the_walk_compares_photo_root_through_paths_norm(self):
        """GIVEN an uppercase photo_root and a linked subfolder
        WHEN link_in_path walks
        THEN Rule 40 finds the link."""
        self.world.links.add(self.between)
        self.assertEqual(mover_files.link_in_path(self.root.upper(), self.target, self.ctx), self.between)

    def test_rule_40_a_target_not_strictly_below_photo_root_is_named_by_its_absolute_path_and_never_raises(self):
        """GIVEN a target outside or equal to photo_root
        WHEN link_in_path runs
        THEN Rule 40 returns its abspath safely."""
        outside = [os.path.join(self.world.base, "f.arw"), self.root, self.root + "-x\\f.arw", "f.arw", ""]
        for target in outside:
            with self.subTest(target=target):
                found = mover_files.link_in_path(self.root, target, self.ctx)
                self.assertEqual(found, os.path.abspath(target))
                self.assertNotEqual(found, "")

    def test_rule_40_a_target_directly_in_photo_root_tests_photo_root_only(self):
        """GIVEN a target directly under photo_root
        WHEN link_in_path runs
        THEN Rule 40 inspects photo_root only."""
        target = os.path.join(self.root, "IMG_0001.ARW")
        self.world.links.update({self.between, target})
        self.assertEqual(mover_files.link_in_path(self.root, target, self.ctx), "")
        self.world.links.add(self.root)
        self.assertEqual(mover_files.link_in_path(self.root, target, self.ctx), self.root)


class FilesystemOfTests(unittest.TestCase):
    def test_rule33_filesystem_of_resolves_through_ancestor_junction_and_fails_closed(self):
        """GIVEN an NTFS drive with an ancestor junction to a non-NTFS volume, plus extended, failure, and invalid paths
        WHEN filesystem_of queries the Windows lookup boundary
        THEN it resolves the effective volume root instead of the spelled drive letter and fails closed (Rule 33)."""
        def fake_lookup(vol_map, fs_map, *, path_ok=True, info_ok=True):
            info_calls = []
            path_calls = []

            def volume_path(query, buf, size):
                path_calls.append(query)
                if not path_ok:
                    return 0
                norm_q = paths.norm(query)
                for prefix, target_root in vol_map.items():
                    if norm_q == prefix or norm_q.startswith(prefix.rstrip("/") + "/"):
                        buf.value = target_root
                        return 1
                buf.value = ""
                return 1

            def volume_info(root, _vol_name, _vol_size, _serial, _max_comp, _flags, fs_buf, _fs_size):
                info_calls.append(root)
                if not info_ok:
                    return 0
                fs_name = fs_map.get(root.lower())
                if not fs_name:
                    return 0
                fs_buf.value = fs_name
                return 1

            return path_calls, info_calls, volume_path, volume_info

        for fs_name in ("exFAT", "FAT32"):
            with self.subTest(aliased=fs_name):
                path_calls, info_calls, vpath, vinfo = fake_lookup(
                    {"c:/alias": "P:\\", "c:": "C:\\"},
                    {"c:\\": "NTFS", "p:\\": fs_name},
                )
                with (mock.patch.object(mover_files.os, "name", "nt"),
                      mock.patch.object(mover_files, "_volume_path_fn", return_value=vpath),
                      mock.patch.object(mover_files, "_volume_info_fn", return_value=vinfo)):
                    self.assertEqual(mover_files.filesystem_of("C:\\alias\\photos"), fs_name)
                    self.assertEqual(mover_files.filesystem_of("C:\\alias\\tool"), fs_name)
                    self.assertEqual(mover_files.filesystem_of("\\\\?\\C:\\alias\\photos"), fs_name)
                    self.assertEqual(mover_files.filesystem_of("C:\\ordinary\\photos"), "NTFS")
                self.assertEqual(len(path_calls), 4)
                self.assertIn("p:\\", [c.lower() for c in info_calls])

        with self.subTest("extended_length_over_247"):
            long_path = "C:\\alias\\" + ("a" * 245)
            self.assertGreater(len(long_path), paths.LONG_LIMIT)
            path_calls, _info_calls, vpath, vinfo = fake_lookup(
                {"c:/alias": "\\\\?\\P:\\"},
                {"\\\\?\\p:\\": "exFAT"},
            )
            with (mock.patch.object(mover_files.os, "name", "nt"),
                  mock.patch.object(mover_files, "_volume_path_fn", return_value=vpath),
                  mock.patch.object(mover_files, "_volume_info_fn", return_value=vinfo)):
                self.assertEqual(mover_files.filesystem_of(long_path), "exFAT")
            self.assertTrue(path_calls[0].startswith("\\\\?\\"))

        with self.subTest("resolution_failure_never_falls_back_to_spelled_drive"):
            _p, info_calls, vpath, vinfo = fake_lookup(
                {"c:": "C:\\"}, {"c:\\": "NTFS"}, path_ok=False)
            with (mock.patch.object(mover_files.os, "name", "nt"),
                  mock.patch.object(mover_files, "_volume_path_fn", return_value=vpath),
                  mock.patch.object(mover_files, "_volume_info_fn", return_value=vinfo)):
                self.assertIsNone(mover_files.filesystem_of("C:\\alias\\photos"))
            self.assertEqual(info_calls, [])

        with self.subTest("empty_resolved_root_fails_closed"):
            _p, info_calls, vpath, vinfo = fake_lookup({}, {"c:\\": "NTFS"})
            with (mock.patch.object(mover_files.os, "name", "nt"),
                  mock.patch.object(mover_files, "_volume_path_fn", return_value=vpath),
                  mock.patch.object(mover_files, "_volume_info_fn", return_value=vinfo)):
                self.assertIsNone(mover_files.filesystem_of("C:\\alias\\photos"))
            self.assertEqual(info_calls, [])

        with self.subTest("volume_info_failure_returns_none"):
            _p, info_calls, vpath, vinfo = fake_lookup(
                {"c:": "C:\\"}, {"c:\\": "NTFS"}, info_ok=False)
            with (mock.patch.object(mover_files.os, "name", "nt"),
                  mock.patch.object(mover_files, "_volume_path_fn", return_value=vpath),
                  mock.patch.object(mover_files, "_volume_info_fn", return_value=vinfo)):
                self.assertIsNone(mover_files.filesystem_of("C:\\photos"))
            self.assertEqual(info_calls, ["C:\\"])

        with self.subTest("ineligible_paths_short_circuit_before_win32"):
            path_calls, info_calls, vpath, vinfo = fake_lookup({}, {})
            with (mock.patch.object(mover_files.os, "name", "nt"),
                  mock.patch.object(mover_files, "_volume_path_fn", return_value=vpath),
                  mock.patch.object(mover_files, "_volume_info_fn", return_value=vinfo)):
                for bad in ("", "\\\\server\\share", "relative\\dir"):
                    self.assertIsNone(mover_files.filesystem_of(bad))
            self.assertEqual(path_calls, [])
            self.assertEqual(info_calls, [])


if __name__ == "__main__":
    unittest.main()

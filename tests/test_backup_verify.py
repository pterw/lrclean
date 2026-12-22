import csv
import hashlib
import io
import os
import tempfile
import types
import unittest
from unittest import mock

import synth
from lrclean import outputs, paths
from lrclean.backup_plan import VERIFIED_COLUMNS, ManifestError, Row
from lrclean.backup_verify import (
    Verified,
    read_verified_list,
    verify_exit_code,
    verify_manifest,
    write_verified,
)

PLACEHOLDER_ATTR = 0x400000


def _write(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as handle:
        handle.write(data)
    return path


def _row(source, dest, size=0, action="copy"):
    return Row(source, dest, size, 0, action, "")


def _listing(root):
    out = {}
    for folder, _, names in os.walk(root):
        for name in names:
            full = os.path.join(folder, name)
            st = os.stat(full)
            with open(full, "rb") as handle:
                digest = hashlib.sha256(handle.read()).hexdigest()
            out[full] = (st.st_size, st.st_mtime_ns, digest)
    return out


def _boom(path):
    raise AssertionError(f"opened {path}")


class VerifyManifestTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.src = os.path.join(tmp.name, "lib")
        self.dst = os.path.join(tmp.name, "archive")
        self.tmp = tmp.name

    def pair(self, name, data, dest_data):
        return (_write(os.path.join(self.src, name), data),
                _write(os.path.join(self.dst, name), dest_data))

    def test_identical_has_source_sha256(self):
        """GIVEN a source and destination pair with identical bytes,
        WHEN verify_manifest hashes both files in full,
        THEN it returns a Verified record with state 'identical' and the source SHA-256 (Rule 8, Rule 21)."""
        data = b"raw bytes" * 100
        source, dest = self.pair("shoot-a/IMG_0001.ARW", data, data)
        out = verify_manifest([_row(source, dest, len(data))])
        self.assertEqual(out, [Verified(source, dest, len(data),
                                        hashlib.sha256(data).hexdigest(), "identical")])

    def test_middle_byte_in_large_file_and_length_are_different(self):
        """GIVEN a multi-MiB pair differing by one middle byte and a pair differing in length,
        WHEN verify_manifest hashes both pairs in full,
        THEN both report 'different' and the equal-length mismatch keeps the source SHA-256 (Rule 8, Phase B1 backup-verify)."""
        big = bytes(3 * 1024 * 1024)
        flipped = bytearray(big)
        flipped[len(big) // 2] = 1
        s1, d1 = self.pair("a/IMG_0001.ARW", big, bytes(flipped))
        s2, d2 = self.pair("a/IMG_0002.ARW", b"abc", b"abcd")
        out = verify_manifest([_row(s1, d1), _row(s2, d2)])
        self.assertEqual([item.state for item in out], ["different", "different"])
        self.assertEqual(out[0].sha256, hashlib.sha256(big).hexdigest())

    def test_missing_unreadable_and_order(self):
        """GIVEN rows with missing source, missing dest, and an unreadable existing pair,
        WHEN verify_manifest evaluates them,
        THEN states are returned in manifest order as missing_source, missing_dest, and unreadable (Rule 23, Phase B1 backup-verify)."""
        source, dest = self.pair("a/IMG_0003.ARW", b"x", b"x")
        no_src = _row(os.path.join(self.src, "gone.ARW"), dest)
        no_dst = _row(source, os.path.join(self.dst, "gone.ARW"))

        def opener(path):
            raise PermissionError(path)

        states = [item.state for item in verify_manifest(
            [no_src, no_dst, _row(source, dest)], opener=opener)]
        self.assertEqual(states, ["missing_source", "missing_dest", "unreadable"])

    def test_placeholders_are_never_opened(self):
        """GIVEN a skip_placeholder row and a copy row with placeholder attributes plus a failing opener,
        WHEN verify_manifest inspects the manifest,
        THEN it returns skipped_placeholder and source_placeholder without opening any file (Rule 7, Phase B1 backup-verify)."""
        source, dest = self.pair("a/IMG_0004.ARW", b"x", b"x")
        skipped = _row("elsewhere/IMG_0005.ARW", "nowhere/IMG_0005.ARW", action="skip_placeholder")
        out = verify_manifest(
            [skipped, _row(source, dest)], opener=_boom,
            attrs_of=lambda path, st: PLACEHOLDER_ATTR)
        self.assertEqual([item.state for item in out],
                         ["skipped_placeholder", "source_placeholder"])

    def test_placeholder_detected_from_stat_attributes_without_seam(self):
        """GIVEN a source stat result carrying placeholder st_file_attributes and no attrs_of seam,
        WHEN verify_manifest inspects the row with a failing opener,
        THEN source_placeholder is detected from stat without opening the file (Rule 7)."""
        st = types.SimpleNamespace(st_size=1, st_file_attributes=PLACEHOLDER_ATTR)
        out = verify_manifest([_row("s/IMG_0001.ARW", "d/IMG_0001.ARW")],
                              stat=lambda path: st, opener=_boom)
        self.assertEqual([item.state for item in out], ["source_placeholder"])

    def test_placeholder_destination_is_never_opened_and_is_unreadable(self):
        """GIVEN a copy row whose destination is an online-only placeholder and a failing opener,
        WHEN verify_manifest inspects the row,
        THEN the destination is never opened and the state is 'unreadable' (Rule 7, Rule 18)."""
        source, dest = self.pair("a/IMG_0008.ARW", b"x", b"x")
        out = verify_manifest(
            [_row(source, dest)], opener=_boom,
            attrs_of=lambda path, st: PLACEHOLDER_ATTR if path == dest else 0)
        self.assertEqual([item.state for item in out], ["unreadable"])

    def test_destination_read_error_is_unreadable_and_run_continues(self):
        """GIVEN two manifest rows where opening the first destination raises PermissionError,
        WHEN verify_manifest processes both rows,
        THEN the first reports 'unreadable' and verification continues to mark the second 'identical' (Phase B1 backup-verify, Rule 23)."""
        s1, d1 = self.pair("a/IMG_0009.ARW", b"x", b"x")
        s2, d2 = self.pair("a/IMG_0010.ARW", b"y", b"y")

        def opener(path):
            if path == d1:
                raise PermissionError(path)
            return open(path, "rb")

        out = verify_manifest([_row(s1, d1), _row(s2, d2)], opener=opener)
        self.assertEqual([item.state for item in out], ["unreadable", "identical"])

    def test_stat_error_other_than_not_found_is_unreadable_on_either_side(self):
        """GIVEN a pair where stat raises PermissionError on either source or destination,
        WHEN verify_manifest evaluates the row,
        THEN it reports 'unreadable' rather than missing or crashing (Phase B1 backup-verify)."""
        source, dest = self.pair("a/IMG_0011.ARW", b"x", b"x")
        for failing in (source, dest):
            def stat(path):
                if path == failing:
                    raise PermissionError(path)
                return os.stat(path)

            with self.subTest(failing=failing):
                out = verify_manifest([_row(source, dest)], stat=stat)
                self.assertEqual([item.state for item in out], ["unreadable"])

    def test_uses_fs_path_for_both_stats_and_both_opens(self):
        """GIVEN source and destination paths over 260 characters,
        WHEN verify_manifest stats and opens both sides,
        THEN paths.fs_path is passed to both stat and opener calls (Rule 4)."""
        source = "C:/" + "s" * 300 + "/IMG_0001.ARW"
        dest = "C:/" + "d" * 300 + "/IMG_0001.ARW"
        stats, opens = [], []

        def stat(path):
            stats.append(path)
            return types.SimpleNamespace(st_size=1, st_file_attributes=0)

        def opener(path):
            opens.append(path)
            return io.BytesIO(b"x")

        verify_manifest([_row(source, dest)], stat=stat, opener=opener)
        expected = [paths.fs_path(source), paths.fs_path(dest)]
        self.assertNotEqual(expected, [source, dest])
        self.assertEqual((stats, opens), (expected, expected))

    def test_writes_nothing_else(self):
        """GIVEN source and destination trees with identical and differing files,
        WHEN verify_manifest checks the manifest,
        THEN source and destination trees remain byte- and timestamp-identical before and after (Rule 17, Phase B1 backup-verify)."""
        source, dest = self.pair("a/IMG_0006.ARW", b"same", b"same")
        s2, d2 = self.pair("a/IMG_0007.ARW", b"one", b"two")
        before = (_listing(self.src), _listing(self.dst))
        verify_manifest([_row(source, dest), _row(s2, d2)])
        self.assertEqual((_listing(self.src), _listing(self.dst)), before)


class VerifyOutputTest(unittest.TestCase):
    def item(self, state):
        return Verified("s", "d", 1, "h", state)

    def test_exit_code_zero_only_when_every_copy_identical(self):
        """GIVEN verified lists that are empty, all identical/skipped, or contain any failure state,
        WHEN verify_exit_code computes the exit status,
        THEN it returns 0 only when every copy is identical (or skipped/empty) and 6 otherwise (Rule 23)."""
        ok = [self.item("identical"), self.item("skipped_placeholder")]
        self.assertEqual(verify_exit_code(ok), 0)
        self.assertEqual(verify_exit_code([]), 0)
        for bad in ("different", "missing_source", "missing_dest", "unreadable",
                    "source_placeholder"):
            with self.subTest(bad):
                self.assertEqual(verify_exit_code(ok + [self.item(bad)]), 6)

    def test_write_verified_round_trips_with_bom_and_creates_parent(self):
        """GIVEN Verified items including commas and an output path in a missing parent folder,
        WHEN write_verified writes the CSV,
        THEN the parent folder is created, a UTF-8 BOM and VERIFIED_COLUMNS are written, and fields round-trip (Phase B1 backup-verify)."""
        items = [Verified("a,b", "d", 3, "ff", "identical"), Verified("s", "d2", 0, "", "unreadable")]
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "out", "verified.csv")
            write_verified(path, items)
            with open(path, "rb") as handle:
                self.assertTrue(handle.read().startswith(b"\xef\xbb\xbf"))
            with open(path, encoding="utf-8-sig", newline="") as handle:
                reader = csv.DictReader(handle)
                rows = list(reader)
        self.assertEqual(tuple(reader.fieldnames), VERIFIED_COLUMNS)
        self.assertEqual(rows[0], {"source": "a,b", "dest": "d", "bytes": "3",
                                   "sha256": "ff", "state": "identical"})
        self.assertEqual(len(rows), 2)

    def test_read_verified_list_missing_in_a_dotted_folder_names_the_plain_path(self):
        """GIVEN a verified-list path in a folder whose name ends in a dot with no file there,
        WHEN read_verified_list reads it,
        THEN ManifestError names the plain path without the extended prefix (#21)."""
        root = synth.long_tree(self)
        folder = os.path.join(root, "w.")
        os.makedirs(paths.fs_path(folder))
        path = os.path.join(folder, "verified.csv")
        self.assertNotEqual(paths.fs_path(path), path)
        with self.assertRaises(ManifestError) as caught:
            read_verified_list(path)
        message = str(caught.exception)
        self.assertIn(path, message)
        self.assertNotIn("?\\", message)

    def test_a_stop_while_the_list_is_written_keeps_the_old_list(self):
        """GIVEN a written verified list and a second list with a different state
        WHEN write_verified stops at its replace
        THEN the old list reads back unchanged, so a stopped verify never leaves a cut list
        (Phase B1 backup-verify)."""
        first = [self.item("identical")]
        second = [self.item("different")]
        self.assertNotEqual(outputs.csv_bytes(VERIFIED_COLUMNS, first),
                            outputs.csv_bytes(VERIFIED_COLUMNS, second))
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "out", "verified.csv")
            write_verified(path, first)
            with mock.patch("lrclean.outputs.os.replace", side_effect=KeyboardInterrupt):
                with self.assertRaises(KeyboardInterrupt):
                    write_verified(path, second)
            self.assertEqual(read_verified_list(path), first)


if __name__ == "__main__":
    unittest.main()

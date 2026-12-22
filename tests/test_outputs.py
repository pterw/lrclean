"""Verify lrclean.outputs: CSV bytes and atomic replacement with fsync and failure cleanup."""

import os
import tempfile
import unittest
from unittest import mock

from lrclean import outputs

FIRST = "b.csv"
SECOND = "a.csv"
SUMMARY = "summary.md"

OLD = {
    FIRST: b"old first\r\n",
    SECOND: b"old second\r\n",
    SUMMARY: b"old summary\n",
}
NEW = {
    FIRST: b"new first\r\n",
    SECOND: b"new second\r\n",
    SUMMARY: b"new summary\n",
}


def write_files(folder, files):
    """Write `files` (name -> bytes) into existing `folder`."""
    for name, data in files.items():
        with open(os.path.join(folder, name), "wb") as handle:
            handle.write(data)


def assert_distinct_fixture(case):
    """Assert the fixture's names and old/new contents are all distinct and its order is not sorted."""
    case.assertEqual(len({FIRST, SECOND, SUMMARY}), 3)
    case.assertEqual(len(set(OLD.values()) | set(NEW.values())), 6)
    case.assertNotEqual(list(NEW), sorted(NEW))


class CsvBytesTest(unittest.TestCase):
    def test_bytes_have_a_bom_crlf_and_quoted_cells(self):
        """GIVEN a header with an accented cell and a row with a comma, a quote and a line feed
        WHEN csv_bytes runs
        THEN it returns a literal UTF-8 BOM byte string with CRLF after each record and LF inside the quoted cell
        (design part G: one CSV writer for the report and the lists)."""
        header = ["h1", "hä"]
        row = ["a,b", 'say "hi"', "line1\nline2"]
        self.assertEqual(len(set(header + row)), len(header) + len(row))
        expected = (
            b'\xef\xbb\xbfh1,h\xc3\xa4\r\n'
            b'"a,b","say ""hi""","line1\nline2"\r\n'
        )
        self.assertEqual(outputs.csv_bytes(header, [row]), expected)


class ReplaceAllTest(unittest.TestCase):
    def test_paths_come_back_in_order_and_hold_the_bytes(self):
        """GIVEN a missing output folder and files whose order differs from sorted order
        WHEN replace_all runs
        THEN it creates the folder, returns plain target paths in files order and writes each file's bytes
        (design part G: one writer for the report and the lists)."""
        assert_distinct_fixture(self)
        with tempfile.TemporaryDirectory() as tmp:
            out = os.path.join(tmp, "out")
            self.assertFalse(os.path.exists(out))
            got = outputs.replace_all(out, NEW, last=SUMMARY)
            self.assertTrue(os.path.isdir(out))
            self.assertEqual(got, [os.path.join(out, name) for name in NEW])
            self.assertEqual(sorted(os.listdir(out)), sorted(NEW))
            for name, data in NEW.items():
                with open(os.path.join(out, name), "rb") as handle:
                    self.assertEqual(handle.read(), data)

    def test_a_failure_leaves_whole_files_and_no_tmp(self):
        """GIVEN old outputs and a folder blocking the second .tmp, the summary, or the second target
        WHEN replace_all raises OSError
        THEN targets match the failure table (old, old, or first new and no summary) with no .tmp file left
        (design part G: a stopped run never leaves a cut file under its final name)."""
        assert_distinct_fixture(self)
        cases = (
            ("second .tmp blocked", SECOND + ".tmp",
             {FIRST: OLD[FIRST], SECOND: OLD[SECOND], SUMMARY: OLD[SUMMARY]},
             {FIRST: OLD[FIRST], SECOND: OLD[SECOND], SUMMARY: OLD[SUMMARY]},
             (SECOND + ".tmp",)),
            ("old summary blocked", SUMMARY,
             {FIRST: OLD[FIRST], SECOND: OLD[SECOND]},
             {FIRST: OLD[FIRST], SECOND: OLD[SECOND]},
             (SUMMARY,)),
            ("second target blocked", SECOND,
             {FIRST: OLD[FIRST], SUMMARY: OLD[SUMMARY]},
             {FIRST: NEW[FIRST]},
             (SECOND,)),
        )
        for label, blocker, old, expected_files, expected_dirs in cases:
            with self.subTest(label), tempfile.TemporaryDirectory() as tmp:
                out = os.path.join(tmp, "out")
                os.makedirs(out)
                write_files(out, old)
                os.mkdir(os.path.join(out, blocker))
                with self.assertRaises(OSError):
                    outputs.replace_all(out, NEW, last=SUMMARY)
                self.assertEqual(sorted(os.listdir(out)), sorted([*expected_files, *expected_dirs]))
                for name, data in expected_files.items():
                    with open(os.path.join(out, name), "rb") as handle:
                        self.assertEqual(handle.read(), data)
                for name in expected_dirs:
                    self.assertTrue(os.path.isdir(os.path.join(out, name)))

    def test_an_interrupt_before_the_first_replace_keeps_the_old_files(self):
        """GIVEN old outputs and an interrupt raised by the first os.replace
        WHEN replace_all runs and then runs again without the interrupt
        THEN the CSVs stay old, the summary is gone, all .tmp files remain, and the next call replaces all three
        with no .tmp left (design part G: an interrupted run never leaves a cut file under a final name)."""
        assert_distinct_fixture(self)
        with tempfile.TemporaryDirectory() as tmp:
            out = os.path.join(tmp, "out")
            os.makedirs(out)
            write_files(out, OLD)
            with mock.patch.object(outputs.os, "replace", side_effect=KeyboardInterrupt):
                with self.assertRaises(KeyboardInterrupt):
                    outputs.replace_all(out, NEW, last=SUMMARY)
            tmp_names = [FIRST + ".tmp", SECOND + ".tmp", SUMMARY + ".tmp"]
            self.assertEqual(sorted(os.listdir(out)), sorted([FIRST, SECOND, *tmp_names]))
            for name in (FIRST, SECOND):
                with open(os.path.join(out, name), "rb") as handle:
                    self.assertEqual(handle.read(), OLD[name])
            self.assertFalse(os.path.exists(os.path.join(out, SUMMARY)))
            for name in tmp_names:
                with open(os.path.join(out, name), "rb") as handle:
                    self.assertEqual(handle.read(), NEW[name.removesuffix(".tmp")])
            got = outputs.replace_all(out, NEW, last=SUMMARY)
            self.assertEqual(got, [os.path.join(out, name) for name in NEW])
            self.assertEqual(sorted(os.listdir(out)), sorted(NEW))
            for name, data in NEW.items():
                with open(os.path.join(out, name), "rb") as handle:
                    self.assertEqual(handle.read(), data)

    def test_every_tmp_is_on_the_disk_before_the_old_summary_goes(self):
        """GIVEN old outputs and recording wrappers around fsync, remove and replace
        WHEN replace_all runs
        THEN the calls are three fsync, one summary remove and three replaces in files order
        (design part G: fsync and summary removal precede the first replace)."""
        assert_distinct_fixture(self)
        with tempfile.TemporaryDirectory() as tmp:
            out = os.path.join(tmp, "out")
            os.makedirs(out)
            write_files(out, OLD)
            calls = []
            real_fsync, real_remove, real_replace = (
                outputs.os.fsync, outputs.os.remove, outputs.os.replace)

            def fsync(fd):
                calls.append(("fsync",))
                return real_fsync(fd)

            def remove(path):
                calls.append(("remove", os.path.basename(path)))
                return real_remove(path)

            def replace(src, dst):
                calls.append(("replace", os.path.basename(src), os.path.basename(dst)))
                return real_replace(src, dst)

            with (
                mock.patch.object(outputs.os, "fsync", fsync),
                mock.patch.object(outputs.os, "remove", remove),
                mock.patch.object(outputs.os, "replace", replace),
            ):
                got = outputs.replace_all(out, NEW, last=SUMMARY)
            expected_calls = ([("fsync",)] * 3 + [("remove", SUMMARY)] + [
                ("replace", FIRST + ".tmp", FIRST),
                ("replace", SECOND + ".tmp", SECOND),
                ("replace", SUMMARY + ".tmp", SUMMARY),
            ])
            self.assertEqual(calls, expected_calls)
            self.assertEqual(got, [os.path.join(out, name) for name in NEW])
            self.assertEqual(sorted(os.listdir(out)), sorted(NEW))


if __name__ == "__main__":
    unittest.main()

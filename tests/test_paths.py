import os
import tempfile
import unittest

import synth
from lrclean import paths, store


class NormTests(unittest.TestCase):
    def test_rule3_spellings_of_one_path_are_equal(self):
        """GIVEN mixed-case, slash, and extended-prefix spellings of one path,
        WHEN paths.norm normalizes them,
        THEN all collapse to one value (Rule 3)."""
        forms = ["C:\\Shoot-A\\IMG_0001.ARW", "c:/shoot-a/img_0001.arw",
                 "\\\\?\\C:\\Shoot-A\\IMG_0001.ARW"]
        self.assertEqual(len({paths.norm(f) for f in forms}), 1)

    def test_rule3_nfd_and_nfc_spellings_are_equal(self):
        """GIVEN NFD and NFC Unicode spellings of the same path,
        WHEN paths.norm normalizes both,
        THEN they compare equal (Rule 3)."""
        nfd = "C:\\Shoot-A\\cafe\u0301.ARW"
        nfc = "c:/shoot-a/caf\u00e9.arw"
        self.assertEqual(paths.norm(nfd), paths.norm(nfc))

    def test_rule3_different_files_stay_apart(self):
        """GIVEN distinct filenames including sharp-s vs ss,
        WHEN paths.norm normalizes them,
        THEN they remain unequal (Rule 3)."""
        self.assertNotEqual(paths.norm("c:/a/IMG_0001.ARW"), paths.norm("c:/a/IMG_0002.ARW"))
        self.assertNotEqual(paths.norm("c:/a/Stra\u00dfe.ARW"), paths.norm("c:/a/Strasse.ARW"))

    def test_norm_empty_stays_empty(self):
        """GIVEN an empty path string,
        WHEN paths.norm normalizes it,
        THEN it returns empty string (Rule 3)."""
        self.assertEqual(paths.norm(""), "")

    def test_norm_and_volume_see_through_extended_unc_prefix(self):
        """GIVEN an extended UNC path and its standard UNC spelling,
        WHEN paths.norm and paths.volume inspect them,
        THEN norms match and volume is empty (Rule 3)."""
        self.assertEqual(paths.norm("\\\\?\\UNC\\server\\share\\x"),
                         paths.norm("\\\\server\\share\\x"))
        self.assertEqual(paths.volume("\\\\?\\UNC\\server\\share\\x"), "")

    def test_trailing_slash_dropped_except_drive_root(self):
        """GIVEN a folder with a trailing slash and a drive root,
        WHEN paths.norm normalizes them,
        THEN only the drive root keeps its slash (Rule 3)."""
        self.assertEqual(paths.norm("C:\\Shoot-A\\"), "c:/shoot-a")
        self.assertEqual(paths.norm("C:\\"), "c:/")


class FsPathTests(unittest.TestCase):
    def test_rule4_prefix_only_above_247(self):
        """GIVEN Windows paths of 247 and 248 characters,
        WHEN paths.fs_path formats them,
        THEN only paths over 247 get the extended prefix (Rule 4)."""
        base = "C:\\" + "a" * 244
        self.assertEqual(len(base), 247)
        self.assertEqual(paths.fs_path(base), base)
        self.assertEqual(paths.fs_path(base + "b"), "\\\\?\\" + base + "b")

    def test_rule4_long_relative_path_is_unchanged(self):
        """GIVEN a long relative path,
        WHEN paths.fs_path formats it,
        THEN it stays unchanged without a drive prefix (Rule 4)."""
        rel = "a/" * 200
        self.assertEqual(paths.fs_path(rel), rel)

    def test_rule4_long_unc_path_gets_unc_prefix(self):
        """GIVEN a UNC path longer than 247 characters,
        WHEN paths.fs_path formats it,
        THEN it gains the extended UNC prefix (Rule 4)."""
        unc = "\\\\server\\share\\" + "a" * 260
        self.assertTrue(paths.fs_path(unc).startswith("\\\\?\\UNC\\server\\share"))

    def test_issue32_the_prefix_is_added_where_windows_would_refuse_the_path_or_open_another_name(self):
        """GIVEN ordinary, long, trailing-dot, trailing-space, dotted, UNC, astral, prefixed, device-name-folder,
        drive-relative and device Windows paths, and a path that starts with a digit and a colon,
        WHEN paths.fs_path formats each one,
        THEN it adds the extended prefix exactly where Windows would shorten or refuse the path, cleaning a path
        before adding the prefix and leaving an already prefixed one as it is; the drive-relative, already prefixed
        and device paths come back unchanged, and so does the digit path, because `1:` is no drive (Rule 4, #32)."""
        pre = "\\\\?\\"
        long_part = "d" * 250
        astral = "\U0001F4F7" * 123
        long_path = "C:\\" + long_part + "\\IMG_0001.ARW"
        astral_path = "C:\\" + astral
        self.assertLessEqual(len(astral_path), paths.LONG_LIMIT)
        self.assertGreater(paths.name_units(astral_path), paths.LONG_LIMIT)
        cases = [
            ("C:\\shoot-a\\IMG_0001.ARW", "C:\\shoot-a\\IMG_0001.ARW"),
            (long_path, pre + long_path),
            ("C:\\shoot-a\\IMG_0003.ARW.", pre + "C:\\shoot-a\\IMG_0003.ARW."),
            ("C:\\shoot-a \\IMG_0001.ARW", pre + "C:\\shoot-a \\IMG_0001.ARW"),
            ("C:\\shoot-a\\..\\IMG_0001.ARW", "C:\\shoot-a\\..\\IMG_0001.ARW"),
            ("C:/shoot-a/IMG_0001.ARW", "C:/shoot-a/IMG_0001.ARW"),
            ("C:/shoot-a./IMG_0001.ARW", pre + "C:\\shoot-a.\\IMG_0001.ARW"),
            ("C:/" + long_part + "/./IMG_0001.ARW", pre + long_path),
            ("C:\\" + long_part + "\\\\IMG_0001.ARW", pre + long_path),
            ("\\\\server\\share\\shoot-a ", pre + "UNC\\server\\share\\shoot-a "),
            ("//?/C:/shoot-a./IMG_0001.ARW", pre + "C:\\shoot-a.\\IMG_0001.ARW"),
            ("C:\\", "C:\\"),
            ("C:", "C:"),
            ("shoot-a \\IMG_0001.ARW", "shoot-a \\IMG_0001.ARW"),
            (pre + "C:\\shoot-a.\\IMG_0001.ARW", pre + "C:\\shoot-a.\\IMG_0001.ARW"),
            ("\\\\server\\share.\\shoot-a\\IMG_0001.ARW",
             pre + "UNC\\server\\share.\\shoot-a\\IMG_0001.ARW"),
            (astral_path, pre + astral_path),
            ("C:\\CON\\IMG_0001.ARW", pre + "C:\\CON\\IMG_0001.ARW"),
            ("C:IMG_0001.ARW.", "C:IMG_0001.ARW."),
            (pre + "C:\\shoot-a.\\..\\IMG_0001.ARW", pre + "C:\\shoot-a.\\..\\IMG_0001.ARW"),
            ("\\\\.\\C:\\shoot-a.\\IMG_0001.ARW", "\\\\.\\C:\\shoot-a.\\IMG_0001.ARW"),
            ("1:\\a.", "1:\\a."),
        ]
        for path, expected in cases:
            with self.subTest(path=path):
                self.assertEqual(paths.fs_path(path), expected)

    def test_dos_device_like_photo_name_is_opened_as_the_literal_file(self):
        """GIVEN files literally named NUL and NUL.ARW holding different bytes in a short temporary folder,
        WHEN paths.fs_path spells each and the files are opened through it,
        THEN each short path gets the extended prefix and reads back its own bytes (Rule 4, #32)."""
        folder = synth.long_tree(self)
        written = {}
        for name, data in (("NUL", b"literal-nul"), ("NUL.ARW", b"literal-arw")):
            target = os.path.join(folder, name)
            with open("\\\\?\\" + target, "wb") as handle:
                handle.write(data)
            written[target] = data
        for target, data in written.items():
            with self.subTest(target=target):
                self.assertLess(len(target), paths.LONG_LIMIT)
                self.assertEqual(paths.fs_path(target), "\\\\?\\" + target)
                with open(paths.fs_path(target), "rb") as handle:
                    self.assertEqual(handle.read(), data)

    def test_rule4_file_over_260_chars_is_readable_through_fs_path(self):
        """GIVEN a path exceeding 260 characters,
        WHEN directories and file I/O use paths.fs_path,
        THEN bytes write and read back (Rule 4)."""
        tmp = synth.long_tree(self)
        folder = os.path.join(os.path.abspath(tmp), *["d" * 60] * 4)
        target = os.path.join(folder, "IMG_0001.ARW")
        self.assertGreater(len(target), 260)
        os.makedirs(paths.fs_path(folder))
        with open(paths.fs_path(target), "wb") as handle:
            handle.write(b"raw")
        with open(paths.fs_path(target), "rb") as handle:
            self.assertEqual(handle.read(), b"raw")


class ErrorTextTests(unittest.TestCase):
    def test_error_text_removes_the_escaped_extended_prefix_from_any_exception_and_keeps_the_rest(self):
        """GIVEN a prefixed drive name, a prefixed UNC name, a two-name os.replace error with both names prefixed,
        a plain name, an unnamed error and a ValueError,
        WHEN paths.error_text formats each,
        THEN each result equals the whole expected text, with only the escaped prefix removed (#21)."""
        drive = "C:\\shoot-a\\IMG_0001.ARW"
        unc = "\\\\srv\\share\\a"
        second = "C:\\shoot-a\\IMG_0002.ARW"
        prefixed_drive = "\\\\?\\" + drive
        prefixed_unc = "\\\\?\\UNC\\" + unc[2:]
        prefixed_second = "\\\\?\\" + second
        two_names = OSError(13, "denied", prefixed_drive, None, prefixed_second)
        self.assertEqual((two_names.filename, two_names.filename2), (prefixed_drive, prefixed_second))
        cases = (
            ("prefixed drive name", OSError(2, "No such file or directory", prefixed_drive),
             str(OSError(2, "No such file or directory", drive))),
            ("prefixed UNC name", OSError(2, "No such file or directory", prefixed_unc),
             str(OSError(2, "No such file or directory", unc))),
            ("two names as os.replace raises them", two_names,
             str(OSError(13, "denied", drive, None, second))),
            ("plain name", OSError(2, "No such file or directory", drive),
             str(OSError(2, "No such file or directory", drive))),
            ("error without a name", OSError(2, "No such file or directory"),
             str(OSError(2, "No such file or directory"))),
            ("ValueError", ValueError("bad value"), "bad value"),
        )
        for label, error, expected in cases:
            with self.subTest(label):
                self.assertEqual(paths.error_text(error), expected)


class BadPartTests(unittest.TestCase):
    def test_a_name_ending_in_a_dot_or_a_space_is_named_and_others_pass(self):
        """GIVEN paths with names ending in a dot or a space, dot parts and ordinary names,
        WHEN paths.bad_part inspects each path,
        THEN it names each offending component in quotes and returns "" for the others (Rule 4, #32)."""
        bad = {
            "D:/a./b": "'a.'",
            "D:\\a \\b": "'a '",
            "D:/a/b.": "'b.'",
            "\\\\srv\\share.\\x": "'share.'",
        }
        for path, quoted in bad.items():
            with self.subTest(path=path):
                self.assertIn(quoted, paths.bad_part(path))
        for path in ["D:/a/b", ".", "..", "..\\a", "D:\\", "\\\\?\\D:\\a", "D:/my photo.v2.ARW"]:
            with self.subTest(path=path):
                self.assertEqual(paths.bad_part(path), "")


class FileKeyTests(unittest.TestCase):
    def test_rule38_two_spellings_share_a_key_only_when_windows_opens_one_file(self):
        """GIVEN pairs of absolute spellings, and texts that name no exact file,
        WHEN paths.file_key reads each one,
        THEN two spellings share a key only when Windows opens one file with both, and a relative path, a stream, a
        device, a wildcard, a control character or a dot part has no key (Rule 38)."""
        same = {
            "letter case, separator and prefix": ("C:/Lib/A.ARW", "\\\\?\\c:\\lib\\a.arw"),
            "a share and its extended form": ("\\\\Srv\\Share\\a.", "\\\\?\\UNC\\srv\\share\\A."),
            "a doubled separator": ("C:\\lib\\\\a.arw", "C:\\lib\\a.arw"),
        }
        apart = {
            "a folder that ends in a dot": ("C:\\a.\\x", "C:\\a\\x"),
            "a name that ends in a space": ("C:\\a ", "C:\\a"),
            "the Kelvin sign and the letter k": ("C:\\wor\u212a\\x", "C:\\work\\x"),
            "a Deseret capital and its small letter": ("C:\\\U00010400\\x", "C:\\\U00010428\\x"),
        }
        no_key = ("", "a\\b", "C:a", "C:", "\\a", "C:\\a\\..\\b", "C:\\a\\.\\b", "C:\\a:s", "C:\\a::$DATA",
                  "\\\\.\\C:\\a", "\\\\.\\PhysicalDrive0\\x", "//?/C:/a", "\\\\?\\C:/a", "\\\\?\\C:\\a\\\\b",
                  "C:\\a*b", "C:\\a\x1fb", "\\\\srv\\sh:s\\a")
        kelvin, plain = apart["the Kelvin sign and the letter k"]
        self.assertEqual(paths.norm(kelvin), paths.norm(plain))
        for name, (first, second) in same.items():
            with self.subTest(name):
                self.assertTrue(paths.file_key(first))
                self.assertEqual(paths.file_key(first), paths.file_key(second))
        for name, (first, second) in apart.items():
            with self.subTest(name):
                self.assertTrue(paths.file_key(first))
                self.assertTrue(paths.file_key(second))
                self.assertNotEqual(paths.file_key(first), paths.file_key(second))
        for path in no_key:
            with self.subTest(no_key=path):
                self.assertEqual(paths.file_key(path), "")


class FileTypeTests(unittest.TestCase):
    def test_issue32_the_type_is_read_after_dots_and_spaces_at_the_end_of_the_name(self):
        """GIVEN names whose type is read past dots and spaces at the end and names with none,
        WHEN paths.file_type reads each one,
        THEN the lower-case extension without the dot is returned, and a name of only dots or with a dotted
        last part has no type (#32)."""
        cases = {"IMG_0001.ARW": "arw", "IMG_0002.ARW ": "arw", "IMG_0003.ARW.": "arw", "IMG_0004.JPG . .": "jpg",
                 "IMG_0005.xmp ": "xmp", "x.tar.gz": "gz", ".arw": "", "IMG_0006": "", "IMG_0007.": "", "...": "",
                 "IMG_0008.ARW\u00a0": "arw\u00a0"}
        for name, ext in cases.items():
            with self.subTest(name=name):
                self.assertEqual(paths.file_type(name), ext)


class NameUnitsTests(unittest.TestCase):
    def test_counts_utf16_code_units_including_a_lone_surrogate(self):
        """GIVEN ASCII, BMP, astral, and lone-surrogate strings,
        WHEN paths.name_units measures them,
        THEN it returns UTF-16 code-unit counts for the 255-unit limit."""
        cases = {
            "abc": 3,
            "\u00e9": 1,
            "\u65e5\u672c": 2,
            "\U0001F4F7": 2,
            "a\U0001F4F7": 3,
            "\ud800": 1,
        }
        for name, units in cases.items():
            with self.subTest(name=name):
                self.assertEqual(paths.name_units(name), units)


class SplitTests(unittest.TestCase):
    def test_split_path_mixed_slashes(self):
        """GIVEN paths with mixed slashes and backslashes,
        WHEN paths.split_path splits them,
        THEN it separates parent folder and basename."""
        self.assertEqual(paths.split_path("c:/a\\b/IMG_0001.ARW"), ("c:/a\\b", "IMG_0001.ARW"))
        self.assertEqual(paths.split_path("c:\\a\\IMG_0001.ARW"), ("c:\\a", "IMG_0001.ARW"))

    def test_split_path_bare_name(self):
        """GIVEN a bare filename without separators,
        WHEN paths.split_path splits it,
        THEN parent is empty and basename is returned."""
        self.assertEqual(paths.split_path("IMG_0001.ARW"), ("", "IMG_0001.ARW"))

    def test_volume(self):
        """GIVEN a drive path and a UNC path,
        WHEN paths.volume extracts the volume,
        THEN it returns lowercased drive letter or empty string."""
        self.assertEqual(paths.volume("C:\\a"), "c:")
        self.assertEqual(paths.volume("\\\\server\\share"), "")

    def test_container_round_trip(self):
        """GIVEN a container kind and path,
        WHEN make_container and split_container round-trip it,
        THEN kind and path recover and empty returns None (Rule 11)."""
        value = paths.make_container("storage", "c:/shoot-a")
        self.assertEqual(value, "storage:c:/shoot-a")
        self.assertEqual(paths.split_container(value), ("storage", "c:/shoot-a"))
        self.assertIsNone(paths.split_container(""))


class IsInsideTest(unittest.TestCase):
    def test_boundary_case_and_below_only(self):
        """GIVEN paths with differing case, slashes, prefix similarity, dotdot escapes, and equality,
        WHEN is_inside checks containment with and without below_only=True,
        THEN case and slashes normalize, escapes and sibling prefixes fail, and below_only rejects equality (Rule 3, Rule 16)."""
        self.assertTrue(paths.is_inside("c:/a/b/c", "C:\\A\\B"))
        self.assertTrue(paths.is_inside("c:/a/b", "c:/a/b"))
        self.assertFalse(paths.is_inside("c:/a/b", "c:/a/b", below_only=True))
        self.assertFalse(paths.is_inside("c:/a/bc", "c:/a/b"))
        self.assertFalse(paths.is_inside("c:/a/b/../x", "c:/a/b"))

    def test_drive_root_as_outer_folder(self):
        """GIVEN a path under a drive and the drive root C:\\ as outer folder,
        WHEN is_inside checks containment,
        THEN it returns True (Rule 16)."""
        self.assertTrue(paths.is_inside("c:/arc", "C:\\"))


class PlaceholderTests(unittest.TestCase):
    def test_rule7_each_bit_alone_and_together(self):
        """GIVEN placeholder attributes 0x1000, 0x40000, 0x400000 alone or combined,
        WHEN paths.is_placeholder checks them,
        THEN all return True (Rule 7)."""
        for attrs in (0x1000, 0x40000, 0x400000, 0x1000 | 0x40000 | 0x400000):
            self.assertTrue(paths.is_placeholder(attrs), hex(attrs))

    def test_rule7_other_bits_are_not_placeholders(self):
        """GIVEN non-placeholder attributes and a mixed mask,
        WHEN paths.is_placeholder checks them,
        THEN only attributes with a placeholder bit return True (Rule 7)."""
        self.assertFalse(paths.is_placeholder(0x20))
        self.assertFalse(paths.is_placeholder(0))
        self.assertTrue(paths.is_placeholder(0x20 | 0x40000))


class Signed64Tests(unittest.TestCase):
    def test_values_wrap_to_signed_64_bit_and_can_be_stored(self):
        """GIVEN unsigned 64-bit file index values,
        WHEN paths.signed64 wraps and SQLite stores them,
        THEN values >= 2**63 wrap cleanly and round-trip (Rule 10)."""
        for same in (0, 5, 2**63 - 1):
            self.assertEqual(paths.signed64(same), same)
        self.assertEqual(paths.signed64(2**63), -2**63)
        self.assertEqual(paths.signed64(2**64 - 1), -1)
        with tempfile.TemporaryDirectory() as tmp:
            conn = store.connect(os.path.join(tmp, "work.db"))
            try:
                wrapped = paths.signed64(2**63 + 5)
                row_id = store.insert_row(conn, "file", file_index=wrapped)
                conn.commit()
                got = conn.execute('SELECT file_index FROM "file" WHERE id = ?',
                                   (row_id,)).fetchone()[0]
                self.assertEqual(got, wrapped)
            finally:
                conn.close()


if __name__ == "__main__":
    unittest.main()

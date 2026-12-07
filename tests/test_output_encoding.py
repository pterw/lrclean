"""Output never fails on a path outside the console's code page (#16), checked in a real process."""

import os
import subprocess
import sys
import unittest

from test_cli import CliCase

PATH_NAME = "shoot-ţ"  # a letter that cp1252 cannot encode
SURROGATE_NAME = "shoot-\udc80"  # legal on NTFS, and not text at all: UTF-8 cannot encode it
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class OutputEncodingTests(CliCase):
    def setUp(self):
        super().setUp()
        self.base = os.path.join(self.lib, PATH_NAME)
        self.arch = os.path.join(self.top, "arch1")
        self.write_config({**self.config, "archive_roots": [self.arch]})
        self.assertEqual(self.run_cli("catalogs")[0], 0)
        self.assertEqual(self.run_cli("inventory")[0], 0)

    def lrclean(self, *argv):
        """Run the tool in a process whose streams are redirected to files in a cp1252 environment."""
        env = {**os.environ, "PYTHONUTF8": "0", "PYTHONIOENCODING": "cp1252", "PYTHONPATH": ROOT}
        out, err = os.path.join(self.top, "stdout.txt"), os.path.join(self.top, "stderr.txt")
        with open(out, "wb") as out_file, open(err, "wb") as err_file:
            done = subprocess.run([sys.executable, "-m", "lrclean", "--base", self.base, *argv],
                                  stdout=out_file, stderr=err_file, env=env, timeout=120, cwd=self.top)
        with open(out, encoding="utf-8") as out_file, open(err, encoding="utf-8") as err_file:
            return done.returncode, out_file.read(), err_file.read()

    def test_a_path_outside_the_code_page_is_printed_to_stdout(self):
        """GIVEN a base path containing a character outside cp1252,
        WHEN backup-plan runs under PYTHONIOENCODING=cp1252,
        THEN it exits 0 and writes the UTF-8 path to stdout."""
        with self.assertRaises(UnicodeEncodeError):  # the premise: the code page cannot hold it
            PATH_NAME.encode("cp1252")
        code, out, _ = self.lrclean("backup-plan")
        self.assertEqual(code, 0)
        self.assertIn(os.path.join(self.base, "out"), out)

    def test_a_path_outside_the_code_page_is_printed_to_stderr(self):
        """GIVEN a non-cp1252 or surrogate path argument under PYTHONIOENCODING=cp1252,
        WHEN backup-run refuses the missing manifest,
        THEN it exits 2 and prints the path or escaped surrogate to stderr."""
        # The tool's own folder cannot hold the surrogate name (SQLite refuses it), so it sits in a path argument
        for name, printed in ((PATH_NAME, PATH_NAME), (SURROGATE_NAME, "shoot-\\udc80")):
            with self.subTest(name=name):
                with self.assertRaises(UnicodeEncodeError):
                    name.encode("cp1252")
                self.assertEqual(printed == name, name == PATH_NAME)  # the escape is not the name itself
                missing = os.path.join(self.top, name, "manifest.csv")
                code, _, err = self.lrclean("backup-run", missing)
                self.assertEqual(code, 2)
                self.assertIn(os.path.join(self.top, printed, "manifest.csv"), err)


if __name__ == "__main__":
    unittest.main()

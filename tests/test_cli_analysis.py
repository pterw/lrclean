import contextlib
import os
import pathlib
import re
import shutil
import unittest
from unittest import mock

import synth
from lrclean import cli_common, paths, store
from test_cli import NOW, CliCase

class MixedInventoryTests(CliCase):
    """`report` compares the latest files scans in walk order: library roots, then backup roots."""

    def setUp(self):
        super().setUp()
        self.lib2 = os.path.join(self.top, "lib2")
        synth.make_tree(self.lib2, {"shoot-b/IMG_0003.ARW": b"c" * 100})
        self.config = {**self.config, "library_roots": [self.lib, self.lib2]}
        self.write_config(self.config)

    def fresh_inventory(self, **injected):
        db = os.path.join(self.base, "work", "lrclean.sqlite")
        if os.path.exists(db):
            os.remove(db)
        for step in ("catalogs", "inventory"):
            self.assertEqual(self.run_cli(step, **injected)[0], 0)

    def rescan(self, *roots):
        """The files scans an interrupted second inventory run leaves: only these roots, in order."""
        conn = store.connect(os.path.join(self.base, "work", "lrclean.sqlite"))
        try:
            for root in roots:
                scan_id = store.begin_scan(conn, root, "files", now=lambda: NOW)
                store.finish_scan(conn, scan_id, "complete", now=lambda: NOW)
        finally:
            conn.close()

    def test_report_refuses_a_root_last_scanned_by_an_earlier_inventory_run(self):
        refused = {
            "the last root is old": ((self.lib, self.lib2), self.backup),
            "only the middle root is old": ((self.lib, self.backup), self.lib2),
            "a library root is old while another was scanned again": ((self.lib,), self.lib2),
            # the third root lies between the first (oldest) and the second (newest)
            "the third root is older than the second but newer than the first": ((self.lib2,), self.backup),
        }
        for name, (rescanned, old) in refused.items():
            with self.subTest(name):
                self.fresh_inventory()
                self.rescan(*rescanned)
                code, err = self.run_cli("report")
                self.assertEqual(code, 4)
                self.assertTrue(err.startswith("run inventory again:"), err)
                self.assertIn(old, err)
                self.assertFalse(os.path.exists(self.out_dir()))

    def test_report_refuses_an_old_root_after_a_root_never_scanned(self):
        never = os.path.join(self.top, "backup2")
        self.fresh_inventory()
        self.write_config({**self.config, "library_roots": [self.lib],
                           "backup_roots": [never, self.backup]})
        self.rescan(self.lib)
        code, err = self.run_cli("report")
        self.assertEqual(code, 4)
        self.assertTrue(err.startswith("run inventory again:"), err)
        self.assertIn(self.backup, err)
        self.assertFalse(os.path.exists(self.out_dir()))

    def test_report_lists_every_latest_catalogs_scan_and_only_the_files_scans_of_configured_roots(self):
        other = os.path.join(self.top, "other")
        self.assertNotIn(other, (self.cats, self.lib, self.lib2, self.backup))
        self.fresh_inventory()
        conn = store.connect(os.path.join(self.base, "work", "lrclean.sqlite"))
        try:
            files_id = store.begin_scan(conn, other, "files", now=lambda: NOW)
            store.finish_scan(conn, files_id, "complete", now=lambda: NOW)
            old_cat_id = store.begin_scan(conn, other, "catalogs", now=lambda: "2026-01-01T00:00:00Z")
            store.finish_scan(conn, old_cat_id, "partial", now=lambda: "2026-01-01T00:00:00Z")
            new_cat_id = store.begin_scan(conn, other, "catalogs", now=lambda: "2026-01-02T00:00:00Z")
            store.finish_scan(conn, new_cat_id, "complete", now=lambda: "2026-01-02T00:00:00Z")
        finally:
            conn.close()
        self.assertEqual(len({files_id, old_cat_id, new_cat_id}), 3)
        self.assertEqual(self.run_cli("report"), (0, ""))
        text = pathlib.Path(self.out_dir(), "summary.md").read_text(encoding="utf-8")
        listed = re.findall(r"^- (\w+) scan (\d+) of (.+?): (\w+), finished (\S+)$",
                            text.split("## Scans")[1], re.M)
        expected_roots = {("catalogs", self.cats), ("catalogs", other), ("files", self.lib),
                          ("files", self.lib2), ("files", self.backup)}
        latest = {(kind, root): (str(scan_id), status, finished)
                  for scan_id, kind, root, status, finished in
                  self.rows("SELECT id, kind, root, status, finished FROM scan ORDER BY id")}
        self.assertEqual(
            sorted(listed),
            sorted((k, *latest[(k, r)][:1], r, *latest[(k, r)][1:]) for k, r in expected_roots),
        )
        self.assertNotIn(f"catalogs scan {old_cat_id} of {other}", text)
        self.assertNotIn(f"files scan {files_id} of {other}", text)

    def test_report_refuses_unmatched_role_entry_with_exit_four(self):
        self.fresh_inventory()
        bad = os.path.join(self.cats, "shoot-x.lrcat")
        self.assertNotEqual(paths.norm(bad), paths.norm(self.catalog))
        self.write_config({**self.config, "old_states": [bad]})
        before_rows = self.rows("SELECT COUNT(*) FROM scan")[0][0]
        code, err = self.run_cli("report")
        self.assertEqual(code, 4)
        self.assertIn("old_states", err)
        self.assertIn(bad, err)
        self.assertFalse(os.path.exists(self.out_dir()))
        self.assertEqual(self.rows("SELECT COUNT(*) FROM scan")[0][0], before_rows)

    def test_report_does_not_refuse_a_root_never_scanned_or_not_connected(self):
        with self.subTest("a backup root never scanned"):
            self.fresh_inventory()
            self.write_config({**self.config, "backup_roots": [self.backup,
                                                               os.path.join(self.top, "backup2")]})
            self.assertEqual(self.run_cli("report"), (0, ""))
        with self.subTest("a backup root not connected during the last inventory"):
            self.write_config(self.config)
            shutil.rmtree(self.backup)
            self.fresh_inventory()
            self.assertEqual(self.run_cli("report"), (0, ""))

    def test_refused_report_gives_the_old_reports_time_and_changes_nothing(self):
        def snapshot():
            return {n: pathlib.Path(self.out_dir(), n).read_bytes() for n in os.listdir(self.out_dir())}

        then = "2026-02-02T03:04:05Z"
        self.fresh_inventory()
        self.assertEqual(self.run_cli("report", now=lambda: then), (0, ""))
        before = snapshot()
        with self.subTest("the catalogs were scanned after the files"):
            self.assertEqual(self.run_cli("catalogs")[0], 0)
            code, err = self.run_cli("report")
            self.assertEqual(code, 4)
            self.assertIn("must not be acted on", err)
            self.assertIn(f"Generated: {then}", err)
            self.assertEqual(snapshot(), before)
        with self.subTest("the inventory was interrupted: a root was last scanned by an earlier run"):
            self.fresh_inventory()
            self.rescan(self.lib)
            before = snapshot()
            code, err = self.run_cli("report")
            self.assertEqual(code, 4)
            self.assertIn("was last scanned by an earlier inventory run", err)
            self.assertIn("must not be acted on", err)
            self.assertIn(f"Generated: {then}", err)
            self.assertEqual(snapshot(), before)
        with self.subTest("a summary without a generation time"):
            path = os.path.join(self.out_dir(), "summary.md")
            text = pathlib.Path(path).read_text(encoding="utf-8")
            with open(path, "w", encoding="utf-8", newline="\n") as handle:
                handle.write("".join(line for line in text.splitlines(keepends=True)
                                     if not line.startswith("Generated:")))
            before = snapshot()
            code, err = self.run_cli("report")
            self.assertEqual(code, 4)
            self.assertIn("carries no generation time", err)
            self.assertEqual(snapshot(), before)
        with self.subTest("a summary that is not UTF-8 text"):
            pathlib.Path(self.out_dir(), "summary.md").write_bytes(b"\xff\xfe\xfd\n")
            before = snapshot()
            code, err = self.run_cli("report")
            self.assertEqual(code, 4)
            self.assertTrue(err.startswith("run inventory again:"), err)
            self.assertIn("carries no generation time", err)
            self.assertEqual(snapshot(), before)

class PartialRootTests(CliCase):
    def unlistable(self, *folders):
        real = os.scandir
        bad = {os.path.normcase(folder) for folder in folders}

        def scandir(path):
            if os.path.normcase(os.path.abspath(path)) in bad:
                raise PermissionError(path)
            return real(path)

        return scandir

    def unlistable_shoot_a(self):
        return self.unlistable(os.path.join(self.lib, "shoot-a"))

    def test_inventory_names_the_partial_root_and_folder_and_backup_plan_names_the_cause(self):
        self.assertEqual(self.run_cli("catalogs")[0], 0)
        folder = os.path.join(self.lib, "shoot-a")
        self.write_config({**self.config, "archive_roots": [os.path.join(self.top, "arch1")]})
        self.assertEqual(self.run_cli("inventory", scandir=self.unlistable(folder)), (0, ""))
        partial = f"partial root {self.lib}: could not read {folder}"
        self.assertEqual(self.stdout.splitlines(), ["files scans stored: 2", partial, cli_common._EXCLUDE_ADVICE])
        code, err = self.run_cli("backup-plan", volume_of=lambda p: p)
        self.assertEqual(code, 4)
        self.assertIn("\n".join(["no library root has a complete files scan.", partial, cli_common._EXCLUDE_ADVICE]), err)
        self.assertNotIn("run inventory first", err)

    def test_the_exclude_advice_appears_once_when_any_root_named_has_an_unreadable_path(self):
        lib2 = os.path.join(self.top, "lib2")
        synth.make_tree(lib2, {"shoot-c/IMG_0010.ARW": b"c" * 100})
        self.assertNotEqual(lib2, self.lib)
        self.write_config({**self.config, "library_roots": [self.lib, lib2],
                           "archive_roots": [os.path.join(self.top, "arch1")]})
        self.assertEqual(self.run_cli("catalogs")[0], 0)
        for roots in ([self.lib, lib2], [lib2, self.lib]):
            with self.subTest(roots=roots):
                self.write_config({**self.config, "library_roots": roots,
                                   "archive_roots": [os.path.join(self.top, "arch1")]})
                self.assertEqual(self.run_cli("inventory", scandir=self.unlistable(lib2))[0], 0)
                conn = store.connect(os.path.join(self.base, "work", "lrclean.sqlite"))
                try:  # a scan that stopped with no unreadable path, newer than the one that named lib2
                    store.finish_scan(conn, store.begin_scan(conn, self.lib, "files", now=lambda: NOW),
                                      "partial", now=lambda: NOW)
                finally:
                    conn.close()
                code, err = self.run_cli("backup-plan", volume_of=lambda p: p)
                self.assertEqual(code, 4)
                self.assertIn(f"partial root {self.lib}: the scan did not finish. Run inventory again.", err)
                self.assertIn(f"partial root {lib2}: could not read {lib2}", err)
                self.assertEqual(err.count(cli_common._EXCLUDE_ADVICE), 1)

    def test_every_partial_root_of_the_run_gets_its_own_line(self):
        self.assertEqual(self.run_cli("catalogs")[0], 0)
        a, b = (os.path.join(self.lib, name) for name in ("shoot-a", "shoot-b"))
        os.makedirs(b)
        backup_x = os.path.join(self.backup, "x")
        unlistable = self.unlistable(a, b, backup_x)

        @contextlib.contextmanager
        def scandir(path):
            with unlistable(path) as entries:
                yield sorted(entries, key=lambda entry: entry.name)

        self.assertNotEqual(self.lib, self.backup)
        self.assertEqual(self.run_cli("inventory", scandir=scandir), (0, ""))
        lines = self.stdout.splitlines()
        self.assertEqual(lines[1:3], [f"partial root {self.lib}: could not read {a}; {b}",
                                      f"partial root {self.backup}: could not read {backup_x}"])
        self.assertEqual(len(lines), 4)  # the count, the two roots, the advice once

    def test_a_file_that_cannot_be_read_is_cured_by_excluding_its_folder_not_the_file(self):
        folder = os.path.join(self.lib, "shoot-a")
        unreadable = os.path.join(folder, "IMG_0002.ARW")
        real = os.stat

        def stat(path, *args, **kwargs):
            if str(path).endswith("IMG_0002.ARW"):
                raise PermissionError(path)
            return real(path, *args, **kwargs)

        self.assertEqual(self.run_cli("catalogs")[0], 0)
        for excluded, partial in (([], True), ([unreadable], True), ([folder], False)):
            with self.subTest(exclude=excluded):
                self.write_config({**self.config, "exclude": excluded})
                with mock.patch.object(os, "stat", stat):
                    self.assertEqual(self.run_cli("inventory"), (0, ""))
                lines = self.stdout.splitlines()
                self.assertEqual(lines[0], "files scans stored: 2")
                if partial:
                    self.assertEqual(lines[1], f"partial root {self.lib}: could not read {unreadable}")
                    self.assertIn("for a file in a subfolder, the folder that holds it", lines[2])
                self.assertEqual(len(lines), 3 if partial else 1)  # a clean inventory has no advice line

    def test_verify_under_a_partial_root_names_it_and_advises_exclude_only_for_an_unreadable_path(self):
        self.assertEqual(self.run_cli("catalogs")[0], 0)
        shoot_a = os.path.join(self.lib, "shoot-a")
        for root, folder in ((self.lib, shoot_a), (self.lib, self.lib), (shoot_a, self.lib)):
            with self.subTest(root=root, folder=folder):
                self.write_config({**self.config, "library_roots": [root]})
                self.assertEqual(self.run_cli("inventory", scandir=self.unlistable(shoot_a))[0], 0)
                code, err = self.run_cli("verify", folder)
                self.assertEqual(code, 4)
                self.assertTrue(err.startswith(f"verify stopped: no raw file under {folder} is in the latest "
                                               "files scans.\n"), err)
                self.assertIn(f"partial root {root}: could not read {shoot_a}", err)
                self.assertIn(cli_common._EXCLUDE_ADVICE, err)
                self.assertNotIn("run inventory first", err)

        self.write_config(self.config)
        for status in ("partial", "running"):
            with self.subTest(status=status):
                conn = store.connect(os.path.join(self.base, "work", "lrclean.sqlite"))
                try:
                    scan_id = store.begin_scan(conn, self.lib, "files", now=lambda: NOW)
                    if status == "partial":
                        store.finish_scan(conn, scan_id, status, now=lambda: NOW)
                finally:
                    conn.close()
                code, err = self.run_cli("verify", shoot_a)
                self.assertEqual(code, 4)
                self.assertIn(f"partial root {self.lib}: the scan did not finish. Run inventory again.", err)
                self.assertNotIn("could not read", err)
                self.assertNotIn("exclude", err)

    def test_verify_of_a_folder_under_a_complete_root_names_no_partial_root(self):
        lib2 = os.path.join(self.top, "lib2")
        synth.make_tree(lib2, {"shoot-c/IMG_0010.ARW": b"c" * 100})
        empty = os.path.join(lib2, "empty")
        os.makedirs(empty)
        self.assertNotEqual(lib2, self.lib)
        self.write_config({**self.config, "library_roots": [self.lib, lib2]})
        self.assertEqual(self.run_cli("catalogs")[0], 0)
        self.assertEqual(self.run_cli("inventory", scandir=self.unlistable_shoot_a())[0], 0)
        self.assertIn(f"partial root {self.lib}", self.stdout)  # precondition: one root is partial
        code, err = self.run_cli("verify", empty)
        self.assertEqual(code, 4)
        self.assertIn("run inventory first", err)
        self.assertNotIn("partial root", err)

    def test_a_backup_root_that_is_not_connected_is_not_reported_as_a_partial_root(self):
        shutil.rmtree(self.backup)
        self.assertEqual(self.run_cli("catalogs")[0], 0)
        self.assertEqual(self.run_cli("inventory"), (0, ""))
        self.assertEqual(self.stdout.splitlines(), ["files scans stored: 2"])
        self.assertEqual(self.rows("SELECT status FROM scan WHERE kind = 'files' AND root = "
                                   f"'{self.backup}'"), [("not_connected",)])

    def test_a_file_directly_in_a_root_is_not_cured_by_excluding_the_root_and_the_advice_says_so(self):
        real = os.stat

        def stat(path, *args, **kwargs):
            if os.path.basename(path) == "IMG_0003.ARW":
                raise PermissionError(path)
            return real(path, *args, **kwargs)

        self.assertEqual(self.run_cli("catalogs")[0], 0)
        for root in (self.lib, self.backup):
            synth.make_tree(root, {"IMG_0003.ARW": b"c" * 100})
            self.write_config({**self.config, "exclude": [root]})
            for kind in ("file", "unlistable"):
                with self.subTest(root=os.path.basename(root), kind=kind):
                    if kind == "file":
                        with mock.patch.object(os, "stat", stat):
                            self.assertEqual(self.run_cli("inventory"), (0, ""))
                        unreadable = os.path.join(root, "IMG_0003.ARW")
                    else:
                        self.assertEqual(self.run_cli("inventory", scandir=self.unlistable(root)), (0, ""))
                        unreadable = root
                    self.assertEqual(self.stdout.splitlines(), [
                        "files scans stored: 2", f"partial root {root}: could not read {unreadable}",
                        cli_common._EXCLUDE_ADVICE,
                    ])
            os.remove(os.path.join(root, "IMG_0003.ARW"))

    def test_backup_plan_for_a_root_with_no_files_scan_still_says_run_inventory_first(self):
        self.write_config({**self.config, "archive_roots": [os.path.join(self.top, "arch1")]})
        code, err = self.run_cli("backup-plan", volume_of=lambda p: p)
        self.assertEqual(code, 4)
        self.assertIn("run inventory first", err)

class VerifyFolderTests(CliCase):
    def test_any_spelling_of_the_folder_finds_the_same_files_and_an_unknown_one_exits_four(self):
        synth.make_tree(self.lib, {"shoot-b/IMG_0003.ARW": b"n" * 100})  # a file with no copy
        chunk = 64 * 1024  # a sample reads the first and last chunk only: only the middle differs
        synth.make_tree(self.lib, {"shoot-a/IMG_0004.ARW": b"m" * chunk + b"p" * chunk + b"m" * chunk})
        synth.make_tree(self.backup, {"x/IMG_0004.ARW": b"m" * chunk + b"q" * chunk + b"m" * chunk})
        for step in ("catalogs", "inventory", "hash"):
            self.assertEqual(self.run_cli(step)[0], 0)
        shoot_a = os.path.join(self.lib, "shoot-a")
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.lib)
        spellings = ("shoot-a", os.path.join("shoot-b", "..", "shoot-a"), shoot_a)
        results = []
        for spelling in spellings:
            with self.subTest(spelling=spelling):
                self.assertEqual(self.run_cli("verify", spelling), (0, ""))
                results.append(self.stdout)
        self.assertEqual(self.run_cli("verify", self.lib), (0, ""))
        whole = self.stdout
        self.assertNotEqual(results[2], whole)  # a count that ignored the folder would differ
        self.assertIn("mismatch=1", results[2])
        self.assertEqual(results[0], results[2])
        self.assertEqual(results[1], results[2])
        code, err = self.run_cli("verify", "no-such-folder")
        self.assertEqual(code, 4)
        self.assertIn("run inventory first", err)
        self.assertIn(os.path.join(self.lib, "no-such-folder"), err)

    def test_a_folder_that_holds_no_raw_file_exits_four(self):
        synth.make_tree(self.lib, {"jpg-only/IMG_0005.JPG": b"j", "xmp-only/IMG_0006.xmp": b"x"})
        for step in ("catalogs", "inventory", "hash"):
            self.assertEqual(self.run_cli(step)[0], 0)
        self.assertEqual(self.run_cli("verify", os.path.join(self.lib, "shoot-a"))[0], 0)  # the control
        self.assertFalse(os.path.exists(os.path.join(self.lib, "shoot")))
        for name in ("shoot", "jpg-only", "xmp-only"):  # a name that only starts like shoot-a, a JPG, a sidecar
            with self.subTest(folder=name):
                code, err = self.run_cli("verify", os.path.join(self.lib, name))
                self.assertEqual(code, 4)
                self.assertIn(os.path.join(self.lib, name), err)


if __name__ == "__main__":
    unittest.main()

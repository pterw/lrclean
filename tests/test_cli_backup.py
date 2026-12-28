import contextlib
import csv
import io
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import types
import unittest
from unittest import mock

import synth
from lrclean import backup, backup_plan, cli
from test_cli import CliCase

class BackupPlanTests(CliCase):
    def setUp(self):
        super().setUp()
        self.arch1 = os.path.join(self.top, "arch1")
        self.arch2 = os.path.join(self.top, "arch2")
        self.volumes = {self.arch1: "x:", self.arch2: "y:"}
        self.write_config({**self.config, "archive_roots": [self.arch1, self.arch2]})

    def plan(self, **injected):
        injected = {"volume_of": lambda p: self.volumes.get(p, "z:"), **injected}
        return self.run_cli("backup-plan", **injected)

    def listing(self, root):
        return sorted((d, tuple(sorted(f))) for d, _, f in os.walk(root))

    def test_issue25_a_missing_archive_drive_is_refused_before_the_database_opens(self):
        """GIVEN an archive_roots entry on a disconnected drive,
        WHEN backup-plan runs,
        THEN it exits 2 naming the missing drive before opening the database or creating out/."""
        missing = "Q:\\arch2"
        self.assertNotEqual(os.path.splitdrive(os.path.abspath(self.arch1))[0] + "\\", "Q:\\")
        self.volumes = {self.arch1: "x:", missing: "y:"}
        self.write_config({**self.config, "archive_roots": [self.arch1, missing]})
        db = os.path.join(self.base, "work", "lrclean.sqlite")
        self.assertFalse(os.path.exists(db))
        code, err = self.plan(exists=lambda p: p != "Q:\\")
        self.assertEqual(code, 2)
        self.assertIn("not connected", err)
        self.assertIn("Q:", err)
        self.assertFalse(os.path.exists(db))
        self.assertFalse(os.path.exists(self.out_dir()))

    def test_rule16_a_photo_root_that_no_manifest_can_name_is_refused_before_the_database_opens(self):
        """GIVEN a photo_root that is a volume path or has its extended prefix in forward slashes, with no archive drive
        connected, or one that is a drive, a folder or a share, with or without the extended prefix,
        WHEN backup-plan runs, and then report and backup-verify with the volume path,
        THEN backup-plan refuses the first two with exit 2 before the database opens, because backup-run refuses each
        path below them (Rule 16). It names photo_root, because this check comes before the one of the archive drives.
        The others pass it and end with exit 4 at the missing scan: each file in them can be named. report and
        backup-verify do not apply the check: report gets as far as the missing scan (exit 4), and backup-verify
        does not name photo_root."""
        volume = "\\\\?\\Volume{12345678-0000-0000-0000-000000000001}\\photos"
        cases = (("a volume path", volume, 2), ("a drive with the prefix in forward slashes", "//?/C:/photos", 2),
                 ("a drive", "C:\\", 4), ("a share without a folder", "\\\\server\\share", 4),
                 ("a folder with the prefix", "\\\\?\\C:\\photos", 4),
                 ("a share with the prefix", "\\\\?\\UNC\\server\\share\\photos", 4))
        for name, root, want in cases:
            with self.subTest(name):
                self.write_config({**self.config, "photo_root": root, "archive_roots": [self.arch1, self.arch2]})
                code, err = self.plan(is_link=lambda p: False, exists=lambda p: want == 4)
                self.assertEqual((code, "photo_root" in err), (want, want == 2))
                self.assertFalse(os.path.exists(self.out_dir()))
        self.write_config({**self.config, "photo_root": volume, "archive_roots": [self.arch1, self.arch2]})
        self.assertEqual(self.run_cli("report", is_link=lambda p: False)[0], 4)
        err = self.run_cli("backup-verify", os.path.join(self.base, "missing.csv"), is_link=lambda p: False)[1]
        self.assertNotIn("photo_root", err)

    def test_config_without_archive_roots_still_runs_phase_a(self):
        """GIVEN a config omitting archive_roots,
        WHEN catalogs runs,
        THEN Phase A still succeeds with exit 0."""
        self.write_config(self.config)
        self.assertEqual(self.run_cli("catalogs")[0], 0)

    def test_wrong_archive_roots_type_is_refused_for_every_subcommand(self):
        """GIVEN archive_roots configured as a non-list or containing non-strings,
        WHEN any subcommand runs,
        THEN it exits 2 naming archive_roots."""
        for bad in (self.arch1, [5]):
            for argv in (("catalogs",), ("inventory",), ("backup-plan",), ("verify", self.lib)):
                with self.subTest(bad=bad, argv=argv):
                    self.write_config({**self.config, "archive_roots": bad})
                    code, err = self.run_cli(*argv)
                    self.assertEqual(code, 2)
                    self.assertIn("archive_roots", err)

    def test_bad_archive_roots_are_refused_and_create_nothing(self):
        """GIVEN missing archive_roots, a root inside a library root, or two roots on one volume,
        WHEN backup-plan runs,
        THEN it exits 2 naming archive_roots without creating output or archive folders."""
        cases = {
            "missing key": self.config,
            "inside a library root": {**self.config, "archive_roots": [os.path.join(self.lib, "a")]},
            "two roots on one volume": {**self.config, "archive_roots": [self.arch1, self.arch2]},
        }
        for name, config in cases.items():
            with self.subTest(name):
                self.write_config(config)
                code, err = self.plan(volume_of=lambda p: "x:")
                self.assertEqual(code, 2)
                self.assertIn("archive_roots", err)
                self.assertFalse(os.path.exists(self.out_dir()))
                self.assertFalse(os.path.exists(self.arch1))

    def test_archive_root_inside_the_tool_folder_is_refused_by_the_own_folder_check(self):
        """GIVEN an archive root inside an external tool base folder,
        WHEN backup-plan runs,
        THEN the own-folder check exits 2 naming archive_roots and writes nothing."""
        # a base folder outside every library root: only the own-folder check can refuse
        self.base = os.path.join(self.top, "tool-elsewhere")
        self.write_config({**self.config, "archive_roots": [os.path.join(self.base, "a")]})
        code, err = self.plan(volume_of=lambda p: "x:")
        self.assertEqual(code, 2)
        self.assertIn("archive_roots", err)
        self.assertFalse(os.path.exists(self.out_dir()))

    def test_injected_stat_attrs_of_and_free_bytes_reach_the_planner(self):
        """GIVEN injected stat, attrs_of, and free_bytes seams,
        WHEN backup-plan runs,
        THEN the manifest marks placeholders as skip_placeholder and backup-summary.md reports the free-space shortfall."""
        for step in ("catalogs", "inventory"):
            self.assertEqual(self.run_cli(step)[0], 0)

        def stat(path, **kwargs):
            return types.SimpleNamespace(st_size=7, st_mtime_ns=5)

        def attrs_of(path, st):
            return 0x1000 if str(path).endswith("IMG_0002.ARW") else 0

        code, err = self.plan(stat=stat, attrs_of=attrs_of, free_bytes=lambda root: 3)
        self.assertEqual((code, err), (0, ""))
        rows = backup_plan.read_manifest(os.path.join(self.out_dir(), "backup-manifest-1.csv"))
        self.assertEqual([(os.path.basename(r.source), r.bytes, r.mtime_ns, r.action)
                          for r in rows],
                         [("IMG_0001.ARW", 7, 5, "copy"), ("IMG_0002.ARW", 7, 5, "skip_placeholder")])
        with open(os.path.join(self.out_dir(), "backup-summary.md"), encoding="utf-8") as handle:
            summary = handle.read()
        self.assertIn("- files to copy: 1; placeholders skipped, apart from them: 1", summary)
        self.assertIn("- free space: 3", summary)
        self.assertIn("- NOT ENOUGH FREE SPACE: needs 4 more bytes", summary)

    def test_plan_writes_numbered_manifests_and_summary_only_in_out(self):
        """GIVEN an inventoried library and two archive roots,
        WHEN backup-plan runs,
        THEN numbered manifests and backup-summary.md are written only in out/ while library and archive roots remain untouched."""
        for step in ("catalogs", "inventory"):
            self.assertEqual(self.run_cli(step)[0], 0)
        before = self.listing(self.lib)
        code, err = self.plan()
        self.assertEqual((code, err), (0, ""))
        names = sorted(os.listdir(self.out_dir()))
        self.assertEqual(names, ["backup-manifest-1.csv", "backup-manifest-2.csv",
                                 "backup-summary.md"])
        with open(os.path.join(self.out_dir(), "backup-manifest-2.csv"), encoding="utf-8-sig",
                  newline="") as handle:
            dests = [row["dest"] for row in csv.DictReader(handle)]
        self.assertTrue(dests and all(d.startswith(self.arch2) for d in dests))
        first = os.path.join(self.out_dir(), "backup-manifest-1.csv")
        self.assertIn(f"{first}: folders=1 files=2 bytes=200", self.stdout.splitlines())
        self.assertFalse(os.path.exists(self.arch1))
        self.assertFalse(os.path.exists(self.arch2))
        after = [e for e in self.listing(self.lib) if not e[0].startswith(self.base)]
        self.assertEqual(after, [e for e in before if not e[0].startswith(self.base)])

    def summary(self):
        with open(os.path.join(self.out_dir(), "backup-summary.md"), encoding="utf-8") as handle:
            return handle.read()

    def test_summary_tallies_unselected_folders_by_count_then_extension(self):
        """GIVEN folders without photos or videos,
        WHEN backup-plan runs,
        THEN backup-summary.md tallies unselected folders and extensions sorted by count then name."""
        synth.make_tree(self.lib, {
            "notes/a.txt": b"a", "notes/b.txt": b"b", "notes/c.xmp": b"c",
            "more/d.zip": b"d", "more/noext": b"e"})
        for step in ("catalogs", "inventory"):
            self.assertEqual(self.run_cli(step)[0], 0)
        self.assertEqual(self.plan()[0], 0)
        text = self.summary()
        self.assertIn("- folders not selected: 2\n", text)
        tally = text.split("- folders not selected: 2\n")[1].split("\n\n")[0]
        self.assertEqual(tally.splitlines(),
                         ["  - txt: 2", "  - (none): 1", "  - xmp: 1", "  - zip: 1"])

    def test_exclude_from_the_configuration_keeps_a_folder_out_of_the_walk(self):
        """GIVEN a folder listed in config exclude,
        WHEN backup-plan runs,
        THEN files inside the excluded folder are omitted from the manifest."""
        synth.make_tree(self.lib, {"skipped/IMG_0003.JPG": b"j", "kept/IMG_0004.JPG": b"k"})
        self.write_config({**self.config, "archive_roots": [self.arch1, self.arch2],
                           "exclude": [os.path.join(self.lib, "skipped")]})
        for step in ("catalogs", "inventory"):
            self.assertEqual(self.run_cli(step)[0], 0)
        self.assertEqual(self.plan()[0], 0)
        rows = backup_plan.read_manifest(os.path.join(self.out_dir(), "backup-manifest-1.csv"))
        names = sorted(os.path.basename(r.source) for r in rows)
        self.assertEqual(names, ["IMG_0001.ARW", "IMG_0002.ARW", "IMG_0004.JPG"])

    def test_a_folder_that_cannot_be_listed_opens_the_summary_and_the_plan_still_exits_zero(self):
        """GIVEN a folder raising PermissionError during backup-plan,
        WHEN backup-plan runs,
        THEN it exits 0 and lists the unreadable folder at the top of backup-summary.md."""
        for step in ("catalogs", "inventory"):
            self.assertEqual(self.run_cli(step)[0], 0)
        bad = os.path.join(self.lib, "shoot-a")
        real = os.scandir

        def scandir(path):
            if os.path.normcase(os.path.abspath(path)) == os.path.normcase(bad):
                raise PermissionError(path)
            return real(path)

        original = backup_plan.plan_manifests
        with mock.patch.object(backup_plan, "plan_manifests",
                               lambda *a, **kw: original(*a, scandir=scandir, **kw)):
            code, err = self.plan()
        self.assertEqual((code, err), (0, ""))
        text = self.summary()
        self.assertEqual(text.splitlines()[2], "## NOT READ: folders that could not be listed")
        self.assertIn(f"- {bad}", text)
        self.assertEqual(len(self.stdout.splitlines()), 2)

    def test_a_second_plan_and_apply_changes_nothing_in_the_archive_root(self):
        """GIVEN an already-applied backup archive,
        WHEN backup-plan and backup-run --apply run a second time,
        THEN all files verify unchanged with no .lrclean-part leftovers."""
        for step in ("catalogs", "inventory"):
            self.assertEqual(self.run_cli(step)[0], 0)
        manifest = os.path.join(self.out_dir(), "backup-manifest-1.csv")
        volume_of = lambda p: self.volumes.get(p, "z:")
        states = []
        for _ in range(2):
            self.assertEqual(self.plan()[0], 0)
            code, err = self.run_cli("backup-run", manifest, "--apply", volume_of=volume_of,
                                     clock=lambda: 1.0, abort=lambda code: self.fail("stall abort"))
            self.assertEqual((code, err), (0, ""))
            states.append(dict(pair.split("=") for pair in self.stdout.splitlines()[-1].split(", ")))
            if len(states) == 1:
                before = self.archive_listing()
        self.assertEqual(self.archive_listing(), before)
        self.assertEqual(states[0]["verified"], "2")
        self.assertEqual({k: v for k, v in states[1].items() if v != "0"},
                         {"verified": "2"})
        self.assertFalse([n for _, _, files in os.walk(self.arch1) for n in files
                          if n.endswith(".lrclean-part")])

    def archive_listing(self):
        found = []
        for folder, _, files in os.walk(self.arch1):
            for name in files:
                st = os.stat(os.path.join(folder, name))
                found.append((os.path.join(folder, name), st.st_size, st.st_mtime_ns))
        return sorted(found)

    def test_plan_without_a_files_scan_exits_four(self):
        """GIVEN a catalog scan with no prior files scan,
        WHEN backup-plan runs,
        THEN it exits 4 naming files scan and writes no output."""
        self.assertEqual(self.run_cli("catalogs")[0], 0)
        code, err = self.plan()
        self.assertEqual(code, 4)
        self.assertIn("files scan", err)
        self.assertFalse(os.path.exists(self.out_dir()))

class BackupCase(CliCase):
    def setUp(self):
        super().setUp()
        self.arch1 = os.path.join(self.top, "arch1")
        self.arch2 = os.path.join(self.top, "arch2")
        self.write_config({**self.config, "archive_roots": [self.arch1, self.arch2]})
        self.manifest = os.path.join(self.top, "manifest.csv")
        self.write_manifest(["IMG_0001.ARW", "IMG_0002.ARW"])
        self.sqlite = os.path.join(self.base, "work", "lrclean.sqlite")
        self.journal_dir = os.path.join(self.base, "work", "journal")

    def write_manifest(self, names, dest_root=None):
        rows = []
        for name in names:
            source = os.path.join(self.lib, "shoot-a", name)
            st = os.stat(source)
            dest = os.path.join(dest_root or self.arch1, "shoot-a", name)
            rows.append(backup_plan.Row(source, dest, st.st_size, st.st_mtime_ns, "copy", ""))
        backup_plan.write_manifest(self.manifest, rows)

    def go(self, command, *extra, **injected):
        # a clock that never moves and an abort that records: no slow moment under load can reach os._exit
        self.aborted = []
        injected = {"volume_of": lambda p: p, "clock": lambda: 1.0, "abort": self.aborted.append, **injected}
        return self.run_cli(command, *extra, **injected)

    def tree(self):
        return sorted((d, tuple(sorted(f)), tuple(sorted(s))) for d, s, f in os.walk(self.top))

class BackupRunTests(BackupCase):
    def test_bad_archive_roots_are_refused_and_create_nothing(self):
        """GIVEN missing, overlapping, or same-volume archive_roots,
        WHEN backup-run or backup-verify runs,
        THEN each exits 2 naming archive_roots and leaves the tree unchanged."""
        cases = {
            "missing key": self.config,
            "inside a library root": {**self.config, "archive_roots": [os.path.join(self.lib, "a")]},
            "inside the base folder": {**self.config,
                                       "archive_roots": [os.path.join(self.base, "a")]},
        }
        for command in ("backup-run", "backup-verify"):
            for name, config in cases.items():
                with self.subTest(command=command, case=name):
                    self.write_config(config)
                    before = self.tree()
                    code, err = self.go(command, self.manifest)
                    self.assertEqual(code, 2)
                    self.assertIn("archive_roots", err)
                    self.assertEqual(self.tree(), before)
            with self.subTest(command=command, case="two roots on one volume"):
                self.write_config({**self.config, "archive_roots": [self.arch1, self.arch2]})
                before = self.tree()
                code, err = self.go(command, self.manifest, volume_of=lambda p: "x:")
                self.assertEqual(code, 2)
                self.assertIn("archive_roots", err)
                self.assertEqual(self.tree(), before)

    def test_dry_run_creates_nothing_and_opens_no_database(self):
        """GIVEN a valid copy manifest,
        WHEN backup-run runs without --apply,
        THEN it exits 0 printing planned copy actions without modifying files or opening the database."""
        before = self.tree()
        code, err = self.go("backup-run", self.manifest)
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(self.tree(), before)
        self.assertFalse(os.path.exists(self.sqlite))
        self.assertEqual(len(self.stdout.splitlines()), 2)
        self.assertIn(" copy ", self.stdout)

    def test_a_manifest_for_the_second_archive_root_reads_its_space_and_writes_its_journal(self):
        """GIVEN a manifest targeting the second archive root while the first has zero free space,
        WHEN dry-run and --apply run,
        THEN only the second root's free space is checked and its backup-2-* journal is written."""
        self.write_manifest(["IMG_0001.ARW", "IMG_0002.ARW"], dest_root=self.arch2)
        synth.make_tree(self.arch2, {"shoot-a/IMG_0001.ARW": b"a" * 100})
        dest_exists = os.path.join(self.arch2, "shoot-a", "IMG_0001.ARW")
        dest_to_copy = os.path.join(self.arch2, "shoot-a", "IMG_0002.ARW")
        self.assertNotEqual(self.arch1, self.arch2)
        self.assertNotEqual(dest_exists, dest_to_copy)
        space = {self.arch1: 0, self.arch2: 1000}
        self.assertLess(space[self.arch1], 100)
        self.assertGreater(space[self.arch2], 100)
        reads = []

        def free_bytes(root):
            reads.append(root)
            return space[root]

        code, err = self.go("backup-run", self.manifest, free_bytes=free_bytes)
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(self.stdout.splitlines(), [f"0 dest_exists {dest_exists}", f"1 copy {dest_to_copy}"])
        self.assertEqual(reads, [self.arch2])

        code, err = self.go("backup-run", self.manifest, "--apply", free_bytes=free_bytes)
        self.assertEqual((code, err), (0, ""))
        names = os.listdir(self.journal_dir)
        self.assertEqual(len(names), 1, names)
        self.assertTrue(names[0].startswith("backup-2-"), names[0])
        self.assertTrue(os.path.isfile(os.path.join(self.journal_dir, names[0])), names[0])
        self.assertEqual(set(reads), {self.arch2})

    def test_apply_copies_a_clean_tree_with_exit_zero_and_a_tally(self):
        """GIVEN a valid copy manifest,
        WHEN backup-run --apply executes,
        THEN files are copied identically, stdout reports verified=2, a journal is written, and no sqlite file is created."""
        code, err = self.go("backup-run", self.manifest, "--apply")
        self.assertEqual((code, err), (0, ""))
        with open(os.path.join(self.arch1, "shoot-a", "IMG_0002.ARW"), "rb") as handle:
            self.assertEqual(handle.read(), b"b" * 100)
        self.assertIn("verified=2", self.stdout.splitlines())
        self.assertTrue(os.listdir(self.journal_dir))
        self.assertFalse(os.path.exists(self.sqlite))

    def test_apply_with_a_conflicting_destination_exits_six(self):
        """GIVEN a destination file differing from the manifest source,
        WHEN backup-run --apply runs,
        THEN it exits 6 and reports conflict=1."""
        synth.make_tree(self.arch1, {"shoot-a/IMG_0001.ARW": b"other"})
        code, _ = self.go("backup-run", self.manifest, "--apply")
        self.assertEqual(code, 6)
        self.assertIn("conflict=1", self.stdout)

    def test_a_refused_manifest_exits_two_and_creates_no_journal_folder(self):
        """GIVEN a manifest with an outside destination, malformed CSV, short row, or missing path,
        WHEN backup-run --apply runs,
        THEN it exits 2 and creates no journal or outside folder."""
        outside = os.path.join(self.top, "elsewhere")
        with self.subTest("dest outside every archive root"):
            self.write_manifest(["IMG_0001.ARW"], dest_root=outside)
            code, err = self.go("backup-run", self.manifest, "--apply")
            self.assertEqual(code, 2)
            self.assertIn("manifest", err)
        for name, text in (("malformed file", "not,a,manifest\n"),
                           ("row that is too short",
                            ",".join(backup_plan.COLUMNS) + "\nsrc,dst,1\n")):
            with self.subTest(name):
                with open(self.manifest, "w", encoding="utf-8", newline="\n") as handle:
                    handle.write(text)
                code, err = self.go("backup-run", self.manifest, "--apply")
                self.assertEqual(code, 2)
                self.assertIn("manifest", err)
        with self.subTest("manifest path that does not exist"):
            code, err = self.go("backup-run", os.path.join(self.top, "none.csv"), "--apply")
            self.assertEqual(code, 2)
            self.assertIn("manifest", err)
        self.assertFalse(os.path.exists(self.journal_dir))
        self.assertFalse(os.path.exists(outside))

    def test_a_part_file_destination_is_refused_by_both_modes_before_any_write(self):
        """GIVEN a manifest row whose destination ends with .lrclean-part,
        WHEN backup-run runs in dry-run or --apply mode,
        THEN it exits 2 naming destination and source before any write."""
        dest = os.path.join(self.arch1, "shoot-a", "IMG_0001.ARW")
        rows = []
        for name, target in (("IMG_0002.ARW", dest + backup.PART_SUFFIX), ("IMG_0001.ARW", dest)):
            st = os.stat(os.path.join(self.lib, "shoot-a", name))
            rows.append(backup_plan.Row(os.path.join(self.lib, "shoot-a", name), target,
                                        st.st_size, st.st_mtime_ns, "copy", ""))
        backup_plan.write_manifest(self.manifest, rows)
        os.makedirs(self.arch1)
        for extra in ((), ("--apply",)):
            with self.subTest(extra=extra):
                before = self.tree()
                code, err = self.go("backup-run", self.manifest, *extra)
                self.assertEqual(code, 2)
                self.assertIn(dest + backup.PART_SUFFIX, err)
                self.assertIn(rows[0].source, err)  # the library file a person has to rename
                self.assertEqual(self.tree(), before)
                self.assertEqual(os.listdir(self.arch1), [])
                self.assertFalse(os.path.exists(self.journal_dir))

    def test_stall_seconds_must_be_a_finite_number_above_zero(self):
        """GIVEN invalid or valid --stall-seconds values,
        WHEN cli.main parses backup-run,
        THEN non-positive or non-finite values exit 2 before reading files while 0.05 runs cleanly."""
        for value in ("nan", "inf", "0", "-1"):
            with self.subTest(value=value):
                before = self.tree()
                with self.assertRaises(SystemExit) as caught, contextlib.redirect_stderr(io.StringIO()) as err:
                    cli.main(["--base", self.base, "backup-run", self.manifest, "--apply",
                              "--stall-seconds", value], volume_of=lambda p: p,
                             opener=lambda p: self.fail("a file was read"))
                self.assertEqual(caught.exception.code, 2)
                self.assertIn("--stall-seconds", err.getvalue())
                self.assertEqual(self.tree(), before)
        with self.subTest(value="0.05"):
            aborted = []
            code, _ = self.go("backup-run", self.manifest, "--apply", "--stall-seconds", "0.05",
                              clock=lambda: 1.0, abort=aborted.append)
            self.assertEqual(code, 0)
            self.assertEqual(aborted, [])

    def test_a_manifest_bigger_than_the_free_space_exits_two_and_creates_nothing(self):
        """GIVEN free space smaller than the manifest's required bytes,
        WHEN backup-run runs in dry-run or --apply mode,
        THEN it exits 2 and creates no journal or archive directory."""
        for extra in ((), ("--apply",)):
            with self.subTest(extra=extra):
                before = self.tree()
                code, err = self.go("backup-run", self.manifest, *extra, free_bytes=lambda p: 199)
                self.assertEqual(code, 2)
                self.assertIn("manifest", err)
                self.assertFalse(os.path.exists(self.journal_dir))
                self.assertFalse(os.path.exists(self.arch1))
                self.assertEqual(self.tree(), before)

    def test_a_source_that_became_a_placeholder_is_changed_and_never_opened(self):
        """GIVEN a source file that became an online-only placeholder after planning,
        WHEN backup-run runs in dry-run or --apply mode,
        THEN it reports changed and never opens the placeholder (Rule 7)."""
        opened = []

        def opener(path):
            opened.append(path)
            return open(path, "rb")

        def attrs_of(path, st):
            return 0x1000 if str(path).endswith("IMG_0002.ARW") else 0

        dest = os.path.join(self.arch1, "shoot-a", "IMG_0002.ARW")
        with self.subTest("dry run"):
            self.assertEqual(self.go("backup-run", self.manifest, attrs_of=attrs_of)[0], 0)
            self.assertIn(f"1 changed {dest}", self.stdout.splitlines())
        with self.subTest("apply"):
            code, _ = self.go("backup-run", self.manifest, "--apply", attrs_of=attrs_of,
                              opener=opener)
            self.assertEqual(code, 6)
            self.assertIn(f"1 changed {dest}", self.stdout.splitlines())
            self.assertFalse(os.path.exists(dest))
            self.assertTrue(opened)
            self.assertFalse([p for p in opened if p.endswith("IMG_0002.ARW")])

    def test_a_file_that_appears_before_the_rename_is_never_overwritten(self):
        """GIVEN a destination file appearing concurrently before the part rename on Windows,
        WHEN backup-run --apply runs,
        THEN it exits 6 with failed and preserves the existing file."""
        if os.name != "nt":
            self.skipTest("only the Windows rename refuses to replace a file")
        dest = os.path.join(self.arch1, "shoot-a", "IMG_0001.ARW")

        def writer(part):
            if part.startswith(dest):
                with open(dest, "wb") as handle:
                    handle.write(b"other")
            return backup.open_part(part)

        code, _ = self.go("backup-run", self.manifest, "--apply", writer=writer)
        self.assertEqual(code, 6)
        self.assertIn(f"0 failed {dest}", self.stdout.splitlines())
        with open(dest, "rb") as handle:
            self.assertEqual(handle.read(), b"other")

    def test_stall_seconds_reaches_the_watchdog(self):
        """GIVEN an opener blocking beyond --stall-seconds 0.05 with monotonic clock,
        WHEN backup-run --apply runs,
        THEN the watchdog triggers abort code 5 and exits 5."""
        release = threading.Event()
        known = set(threading.enumerate())

        def stop_worker():  # let the blocked worker finish before the temp tree goes
            release.set()
            for thread in set(threading.enumerate()) - known:
                thread.join(timeout=5)

        self.addCleanup(stop_worker)
        aborted = []

        def opener(path):
            release.wait(10)
            raise OSError("released")

        code, err = self.go("backup-run", self.manifest, "--apply", "--stall-seconds", "0.05",
                            opener=opener, clock=time.monotonic, abort=aborted.append)
        self.assertEqual(aborted, [5])
        self.assertEqual(code, 5)
        self.assertIn("stalled", err)

    def test_a_stall_in_a_backup_run_test_is_recorded_and_the_test_run_goes_on(self):
        """GIVEN a blocked opener and a clock seam jumping past the default stall limit,
        WHEN backup-run --apply runs,
        THEN the abort seam records code 5 and the process continues cleanly."""
        held, release = threading.Event(), threading.Event()
        known = set(threading.enumerate())

        def stop_worker():  # let the blocked worker finish before the temp tree goes
            release.set()
            for thread in set(threading.enumerate()) - known:
                thread.join(timeout=5)

        self.addCleanup(stop_worker)

        def opener(path):
            held.set()
            release.wait(10)
            raise OSError("released")

        # the clock jumps past the default limit once a read is held; `go` supplies the recording abort
        code, err = self.go("backup-run", self.manifest, "--apply", opener=opener,
                            clock=lambda: 10 ** 6 if held.is_set() else 1.0)
        self.assertEqual((code, self.aborted), (5, [5]))
        self.assertIn("stalled", err)

    def test_a_child_process_that_stalls_exits_five_and_journals_it(self):
        """GIVEN a child process whose opener stalls indefinitely with --stall-seconds 0.5,
        WHEN backup-run --apply runs,
        THEN the process exits 5 and records a stalled journal event."""
        script = os.path.join(self.top, "child.py")
        root = os.path.dirname(os.path.dirname(os.path.abspath(cli.__file__)))
        with open(script, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(
                "import os, sys, threading\n"
                f"sys.path.insert(0, {root!r})\n"
                "from lrclean import cli\n"
                "def opener(path):\n"
                "    threading.Event().wait()\n"
                "try:  # only a process ended from inside main gives 5; any return or raise gives 99\n"
                f"    cli.main(['--base', {self.base!r}, 'backup-run', {self.manifest!r},\n"
                "        '--apply', '--stall-seconds', '0.5'], volume_of=lambda p: p,\n"
                "        attrs_of=lambda path, st: 0, opener=opener)\n"
                "finally:\n"
                "    os._exit(99)\n")
        child = subprocess.Popen([sys.executable, script], stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL)
        try:
            code = child.wait(timeout=20)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait(timeout=10)
            self.fail("the stalled child did not exit")
        self.assertEqual(code, 5)
        (name,) = os.listdir(self.journal_dir)
        with open(os.path.join(self.journal_dir, name), encoding="utf-8") as handle:
            last = json.loads(handle.read().splitlines()[-1])
        self.assertEqual(last["event"], "stalled")

class BackupVerifyTests(BackupCase):
    def setUp(self):
        super().setUp()
        self.assertEqual(self.go("backup-run", self.manifest, "--apply")[0], 0)
        shutil.rmtree(self.journal_dir)
        self.verified = os.path.join(self.out_dir(), "backup-verified-1.csv")

    def test_identical_copies_exit_zero_and_write_the_verified_list(self):
        """GIVEN archive copies matching their sources,
        WHEN backup-verify runs,
        THEN it exits 0, writes backup-verified-1.csv with identical states, and opens no database or journal."""
        code, err = self.go("backup-verify", self.manifest)
        self.assertEqual((code, err), (0, ""))
        with open(self.verified, encoding="utf-8-sig", newline="") as handle:
            self.assertEqual([r["state"] for r in csv.DictReader(handle)], ["identical"] * 2)
        self.assertFalse(os.path.exists(self.sqlite))
        self.assertFalse(os.path.exists(self.journal_dir))

    def test_a_changed_destination_byte_exits_six(self):
        """GIVEN a destination file with one altered byte,
        WHEN backup-verify runs,
        THEN it exits 6 and writes backup-verified-1.csv."""
        with open(os.path.join(self.arch1, "shoot-a", "IMG_0001.ARW"), "r+b") as handle:
            handle.write(b"X")
        code, _ = self.go("backup-verify", self.manifest)
        self.assertEqual(code, 6)
        self.assertTrue(os.path.exists(self.verified))

    def test_a_destination_that_cannot_be_read_exits_six(self):
        """GIVEN an unreadable destination file raising OSError,
        WHEN backup-verify runs,
        THEN it exits 6."""
        dest = os.path.join(self.arch1, "shoot-a", "IMG_0001.ARW")

        def opener(path):
            if path == dest:
                raise OSError("unreadable")
            return open(path, "rb")

        code, _ = self.go("backup-verify", self.manifest, opener=opener)
        self.assertEqual(code, 6)

    def test_a_manifest_outside_every_archive_root_exits_two(self):
        """GIVEN a manifest whose destination lies outside every archive root,
        WHEN backup-verify runs,
        THEN it exits 2 and writes no verification CSV."""
        self.write_manifest(["IMG_0001.ARW"], dest_root=os.path.join(self.top, "elsewhere"))
        code, err = self.go("backup-verify", self.manifest)
        self.assertEqual(code, 2)
        self.assertIn("manifest", err)
        self.assertFalse(os.path.exists(self.verified))

    def test_a_manifest_with_a_stream_or_a_climb_exits_two_before_any_read(self):
        """GIVEN a manifest whose source or destination names a stream or climbs with '..',
        WHEN backup-verify runs,
        THEN it exits 2 naming the path, reads no file and writes no verification CSV (Rule 23)."""
        good = backup_plan.read_manifest(self.manifest)[0]
        climb = os.path.join(self.arch1, "shoot-a", "..", "shoot-a", "IMG_0001.ARW")
        for bad in (good._replace(source=good.source + ":x"), good._replace(dest=good.dest + ":x"),
                    good._replace(dest=climb)):
            with self.subTest(source=bad.source, dest=bad.dest):
                backup_plan.write_manifest(self.manifest, [bad])
                code, err = self.go("backup-verify", self.manifest, opener=lambda p: self.fail("read"))
                self.assertEqual(code, 2)
                self.assertIn(bad.source if bad.source != good.source else bad.dest, err)
                self.assertFalse(os.path.exists(self.verified))

    def test_a_report_path_that_is_a_manifest_source_or_dest_is_refused_and_nothing_is_written(self):
        """GIVEN a manifest whose source or destination collides with backup-verified-1.csv or its .tmp name,
        WHEN backup-verify runs,
        THEN it exits 2 naming the report path without reading files or overwriting either file."""
        # A second tool folder inside the selected folder `shoot-a`, as the outside read built it.
        second = os.path.join(self.lib, "shoot-a")
        report = os.path.join(second, "out", "backup-verified-1.csv")
        tmp_report = report + ".tmp"
        synth.make_tree(self.lib, {"shoot-a/out/backup-verified-1.csv": b"field,data",
                                   "shoot-a/out/backup-verified-1.csv.tmp": b"tmp,data"})
        stat = os.stat(report)
        tmp_stat = os.stat(tmp_report)
        copied = os.path.join(self.arch1, "shoot-a", "out", "backup-verified-1.csv")
        other = os.path.join(self.lib, "shoot-a", "IMG_0001.ARW")
        source_row = backup_plan.Row(report, copied, stat.st_size, stat.st_mtime_ns, "copy", "")
        tmp_row = backup_plan.Row(tmp_report, copied, tmp_stat.st_size, tmp_stat.st_mtime_ns, "copy", "")
        dest_row = backup_plan.Row(other, report, 100, 1, "copy", "")
        backup_plan.write_manifest(self.manifest, [source_row])
        self.assertEqual(self.go("backup-run", self.manifest, "--apply")[0], 0)
        self.base = second
        self.write_config({**self.config, "archive_roots": [self.arch1, self.arch2]})
        # No archive root can hold the tool folder, so the `dest` case needs the archive check out of the way.
        respelled = backup_plan.Row(report.upper().replace("\\", "/"), copied, stat.st_size,
                                    stat.st_mtime_ns, "copy", "")
        self.assertNotEqual(respelled.source, report)
        self.assertNotEqual(tmp_stat.st_size, stat.st_size)
        for name, row, check in (
                ("source", source_row, backup_plan.archive_index),
                ("source in another case and slash", respelled, backup_plan.archive_index),
                ("dest", dest_row, lambda rows, roots: 1),
                ("source is the .tmp name", tmp_row, backup_plan.archive_index)):
            with self.subTest(name), mock.patch.object(backup_plan, "archive_index", check):
                backup_plan.write_manifest(self.manifest, [row])
                before = self.tree()
                code, err = self.go("backup-verify", self.manifest, opener=lambda p: self.fail("read"))
                self.assertEqual(code, 2)
                self.assertIn(report, err)
                self.assertEqual(self.tree(), before)
                with open(report, "rb") as handle:
                    self.assertEqual(handle.read(), b"field,data")
                with open(tmp_report, "rb") as handle:
                    self.assertEqual(handle.read(), b"tmp,data")

    def test_linked_archive_root_refuses_backup_commands_before_writing(self):
        """GIVEN an archive_roots entry that is a directory junction,
        WHEN backup-plan, backup-run, or backup-verify runs,
        THEN each exits 2 naming archive_roots, the link, and its target without writing."""
        target = os.path.join(self.top, "arch1-real")
        link = os.path.join(self.top, "arch1-link")
        os.makedirs(target)
        synth.make_junction(self, link, target)
        self.write_config({**self.config, "archive_roots": [link, self.arch2]})
        for argv in (("backup-plan",), ("backup-run", self.manifest), ("backup-verify", self.manifest)):
            with self.subTest(command=argv[0]):
                before = self.tree()
                code, err = self.go(*argv)
                self.assertEqual((code, self.tree()), (2, before), err)
                for expected in ("archive_roots", link, target):
                    self.assertIn(expected, err)


if __name__ == "__main__":
    unittest.main()

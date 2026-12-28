import contextlib
import csv
import hashlib
import os
import re
import shutil
import sqlite3
import subprocess
import types
import unittest
from unittest import mock

import synth
from lrclean import backup_plan, backup_verify, catalogs, copies, paths, rejects
from test_cli import CliCase

class RejectsCase(CliCase):
    """A live and a shoot catalog that both reject IMG_0001, two archive roots holding a verified copy of it."""

    def setUp(self):
        super().setUp()
        self.live = os.path.join(self.cats, "live.lrcat")
        self.arch = [os.path.join(self.top, "arch1"), os.path.join(self.top, "arch2")]
        self.volumes = {self.arch[0]: "x:", self.arch[1]: "y:"}
        self.root = self.lib.replace("\\", "/") + "/"
        os.remove(self.catalog)
        self.catalog_of(self.live, [(1, -1), (2, 0)])
        self.catalog_of(self.catalog, [(1, -1)])
        self.config = {**self.config, "live_catalog": self.live, "archive_roots": self.arch}
        self.write_config(self.config)
        st = os.stat(os.path.join(self.lib, "shoot-a", "IMG_0001.ARW"))
        source = os.path.join(self.lib, "shoot-a", "IMG_0001.ARW")
        for n, arch in enumerate(self.arch, start=1):
            dest = os.path.join(arch, "shoot-a", "IMG_0001.ARW")
            synth.make_tree(arch, {"shoot-a/IMG_0001.ARW": b"a" * 100})
            out = os.path.join(self.out_dir(), f"backup-manifest-{n}.csv")
            backup_plan.write_manifest(out, [backup_plan.Row(source, dest, 100, st.st_mtime_ns, "copy", "")])
            backup_verify.write_verified(os.path.join(self.out_dir(), f"backup-verified-{n}.csv"),
                                         [backup_verify.Verified(source, dest, 100, "0" * 64, "identical")])

    def catalog_of(self, path, picks, **extra):
        """A catalog of IMG_000<n> with the given pick (developed 0), or no pick key when `pick` is None."""
        entries = [{"root": self.root, "root_relative": None, "folder": "shoot-a/",
                    "base": f"IMG_000{n}", "developed": 0,
                    **({"pick": pick} if pick is not None else {}), **extra} for n, pick in picks]
        if os.path.exists(path):
            os.remove(path)
        synth.make_catalog(path, entries)

    def vol(self):
        return {"volume_of": lambda p: self.volumes.get(p, "z:")}

    def approved_list(self):
        list_path = os.path.join(self.out_dir(), "reject-removal-list.csv")
        with open(list_path, "rb") as handle:
            return list_path, hashlib.sha256(handle.read()).hexdigest()

    def go(self, **injected):
        return self.run_cli("rejects", **{**self.vol(), **injected})

    def append(self, path, data):
        with open(path, "ab") as handle:
            handle.write(data)

    def steps(self, **injected):
        self.assertEqual(self.run_cli("catalogs", **injected)[0], 0)

    def lift_tree(self, settings="S", twin_under=None):
        """IMG_0001 rejected only in the live catalog with develop work `settings`; its byte-identical twin
        IMG_0002 (under the library, or `twin_under`) is recorded by the shoot catalog and the live one."""
        twin_under = twin_under or self.lib
        twin_path = os.path.join(twin_under, "shoot-a", "IMG_0002.ARW")
        synth.make_tree(twin_under, {"shoot-a/IMG_0002.ARW": b"a" * 100})
        with_settings = {"settings": settings} if settings else {}
        def entry(n, pick, root):
            return {"root": root, "root_relative": None, "folder": "shoot-a/", "base": f"IMG_000{n}",
                    "developed": 1, "pick": pick, **with_settings}
        twin_root = twin_under.replace("\\", "/") + "/"
        for path, entries in ((self.live, [entry(1, -1, self.root), entry(2, 0, twin_root)]),
                              (self.catalog, [entry(2, 0, twin_root)])):
            os.remove(path)
            synth.make_catalog(path, entries)
        return twin_path

    def edit_work_db(self, sql):
        con = sqlite3.connect(os.path.join(self.base, "work", "lrclean.sqlite"))
        try:
            con.executescript(sql)
            con.commit()
        finally:
            con.close()

    def snapshot(self, folder=None):
        folder = folder or self.out_dir()
        found = {}
        for where, _, names in os.walk(folder):
            for name in names:
                with open(os.path.join(where, name), "rb") as handle:
                    found[os.path.join(where, name)] = handle.read()
        return found

    def table(self, name):
        with open(os.path.join(self.out_dir(), name), encoding="utf-8-sig", newline="") as handle:
            return list(csv.DictReader(handle))

    def summary(self):
        with open(os.path.join(self.out_dir(), "rejects-summary.md"), encoding="utf-8") as handle:
            return handle.read()

    def verdicts(self):
        return [row["verdict"] for row in self.table("rejects.csv")]

class RejectsRefusalTests(RejectsCase):
    def refused(self, code, config=None, **injected):
        """Run once cleanly, then run `config` (the refusal) and check exit code, a silent out/ and no old-report note (exit 4 says it: see the stale-step test)."""
        self.write_config(self.config)
        self.steps()
        self.assertEqual(self.go()[0], 0)
        before = self.snapshot()
        if config is not None:
            self.write_config(config)
        got, err = self.go(**injected)
        self.assertEqual(got, code, err)
        self.assertEqual(self.snapshot(), before)
        self.assertNotIn("must not be acted on", err)  # a configuration refusal says nothing of the old reports
        return err

    def test_configuration_refusals_exit_two_and_change_nothing(self):
        """GIVEN missing or single archive roots or an excluded live catalog
        WHEN rejects runs
        THEN it exits 2 and writes nothing to out/ (Rules 33, 34)."""
        cases = {
            "no archive roots": {k: v for k, v in self.config.items() if k != "archive_roots"},
            "one archive root": {**self.config, "archive_roots": self.arch[:1]},
            "live catalog excluded as written": {**self.config, "excluded_catalogs": [self.live]},
            "live catalog excluded in another spelling": {
                **self.config, "excluded_catalogs": [self.live.replace("\\", "/").upper()]},
        }
        for name, config in cases.items():
            with self.subTest(name):
                self.refused(2, config)

    def test_two_archive_roots_on_one_volume_exit_two_and_change_nothing(self):
        """GIVEN two archive roots sharing one volume
        WHEN rejects runs
        THEN it exits 2 and writes nothing to out/ (Rule 33)."""
        self.refused(2, volume_of=lambda p: "x:")

    def test_a_malformed_manifest_or_verified_list_exits_two_and_changes_nothing(self):
        """GIVEN a malformed backup manifest or verified CSV
        WHEN rejects runs
        THEN it exits 2 naming the file and leaves out/ unchanged (Rule 33)."""
        for name in ("backup-manifest-2.csv", "backup-verified-1.csv"):
            with self.subTest(name):
                self.steps()
                with open(os.path.join(self.out_dir(), name), "w", encoding="utf-8") as handle:
                    handle.write("not,the,header\n")
                before = self.snapshot()
                code, err = self.go()
                self.assertEqual((code, self.snapshot()), (2, before))
                self.assertIn(name, err)

    def test_steps_that_are_missing_or_stale_exit_four_and_change_nothing(self):
        """GIVEN missing or stale catalog prerequisites, unmatched catalog role entries or a files scan without
        device numbers
        WHEN rejects or copies runs
        THEN it exits 4 warning not to act on old reports, and inventory alone cures the files scan without device
        numbers (Rules 10, 34, 46)."""
        def live_none(): self.write_config({**self.config, "live_catalog": None})
        def grown(): self.append(self.live, b"x")
        def locked(): self.append(self.live + ".lock", b"")
        def moved_role(): self.write_config({**self.config, "old_states": [self.catalog]})
        def no_images(): self.catalog_of(self.live, []); self.steps()
        def no_picks(): self.catalog_of(self.live, [(1, None), (2, None)]); self.steps()
        def missing_db():
            db = os.path.join(self.base, "work", "lrclean.sqlite")
            for suffix in ("", "-wal", "-shm"):
                if os.path.exists(db + suffix):
                    os.remove(db + suffix)

        for change in (live_none, grown, locked, moved_role, no_images, no_picks, missing_db):
            with self.subTest(change.__name__):
                self.steps()
                if change is missing_db:
                    self.assertEqual(self.run_cli("inventory")[0], 0)
                self.assertEqual(self.go()[0], 0)
                before = self.snapshot()
                change()
                code, err = self.go()
                self.assertEqual((code, self.snapshot()), (4, before), err)
                self.assertIn("must not be acted on", err)
                if change is missing_db:
                    self.assertFalse(os.path.exists(os.path.join(self.base, "work", "lrclean.sqlite")))
                    self.steps()
                self.write_config(self.config)
                self.catalog_of(self.live, [(1, -1), (2, 0)])
                if os.path.exists(self.live + ".lock"):
                    os.remove(self.live + ".lock")
        # G5 (#22): unmatched live_catalog / old_states entries across rejects and copies.
        typo = os.path.join(self.cats, "shoot-x.lrcat")
        typo2 = os.path.join(self.cats, "shoot-y.lrcat")
        trailing = self.catalog + " "
        live_dot = self.live + "."
        for entry in (typo, typo2, trailing, live_dot):
            self.assertNotIn(paths.norm(entry), {paths.norm(self.live), paths.norm(self.catalog)})
        unmatched_cases = {
            "old_typo": (False, {"old_states": [typo]}, "old_states", typo),
            "old_trailing_space": (False, {"old_states": [trailing]}, "old_states", trailing),
            "live_typo": (False, {"live_catalog": live_dot}, "live_catalog", live_dot),
            "old_second_unmatched": (True, {"old_states": [self.catalog, typo]}, "old_states", typo),
            "old_two_unmatched": (False, {"old_states": [typo, typo2]}, "old_states", typo),
            "both_unmatched": (False, {"live_catalog": live_dot, "old_states": [typo]}, "live_catalog", live_dot),
        }
        vol = {"volume_of": lambda p: self.volumes.get(p, "z:")}
        for cmd in ("rejects", "copies"):
            for name, (store_old, patch, want_key, want_entry) in unmatched_cases.items():
                with self.subTest(cmd=cmd, case=name):
                    base_cfg = {**self.config, "old_states": [self.catalog]} if store_old else self.config
                    self.write_config(base_cfg)
                    self.steps()
                    self.assertEqual(self.run_cli("inventory")[0], 0)
                    self.assertEqual(self.run_cli(cmd, **vol)[0], 0)
                    before = self.snapshot()
                    before_scans = self.rows("SELECT COUNT(*) FROM scan")[0][0]
                    self.write_config({**base_cfg, **patch})
                    code, err = self.run_cli(cmd, **vol)
                    self.assertEqual((code, self.snapshot()), (4, before), err)
                    self.assertEqual(self.rows("SELECT COUNT(*) FROM scan")[0][0], before_scans)
                    self.assertIn("must not be acted on", err)
                    self.assertIn(f"{want_key} names {want_entry}", err)
                    self.write_config(self.config)
        # A files scan of 0.1.6 holds no device numbers, and no sidecar whose name ends in a dot or a space.
        for cmd in ("rejects", "copies"):
            with self.subTest(cmd=cmd, case="files scan of 0.1.6"):
                self.steps()
                self.assertEqual(self.run_cli("inventory")[0], 0)
                self.assertEqual(self.run_cli(cmd, **vol)[0], 0)
                self.edit_work_db('UPDATE "file" SET device = NULL WHERE scan_id IN '
                                  "(SELECT id FROM scan WHERE root NOT LIKE '%lib')")
                self.assertGreater(self.rows('SELECT COUNT(*) FROM "file" WHERE device IS NULL')[0][0], 0)
                self.assertEqual(self.run_cli(cmd, **vol)[0], 0)  # neither command reads the scan of a backup root
                before = self.snapshot()
                self.edit_work_db('UPDATE "file" SET device = NULL')
                code, err = self.run_cli(cmd, **vol)
                self.assertEqual((code, self.snapshot()), (4, before), err)
                self.assertIn("run inventory again", err)
                self.assertIn(f"files scan of {self.lib} was stored", err)
                self.assertIn("must not be acted on", err)
                self.assertEqual(self.run_cli("inventory")[0], 0)
                self.assertEqual(self.run_cli(cmd, **vol)[0], 0)

    def test_a_stale_refusal_walks_no_catalog_root(self):
        """GIVEN a live catalog changed after the catalogs scan,
        WHEN rejects runs with a scandir spy,
        THEN it exits 4 and the spy records no path, because check_fresh refuses before the catalog-root walk;
        the unchanged case records at least one path, so the spy is wired (find_catalogs turns every OSError
        into an unlisted folder, so the exit code alone cannot show the order; Rule 34)."""
        def spy(seen):
            def record(path):
                seen.append(path)
                return os.scandir(path)
            return record

        for name, change, want_code, want_walk in (
            ("unchanged", lambda: None, 0, True),
            ("live catalog changed", lambda: self.append(self.live, b"x"), 4, False),
        ):
            with self.subTest(name):
                self.steps()
                self.assertEqual(self.go()[0], 0)
                seen = []
                change()
                code, err = self.go(scandir=spy(seen))
                self.assertEqual(code, want_code, err)
                if want_walk:
                    self.assertTrue(seen)
                else:
                    self.assertEqual(seen, [])

    def test_a_first_run_without_a_database_exits_four_and_leaves_no_row(self):
        """GIVEN a fresh work directory with no prior scans
        WHEN rejects runs
        THEN it exits 4 without warning of old reports and creates no work database (Rule 34)."""
        before = self.snapshot()
        code, err = self.go()
        self.assertEqual((code, self.snapshot()), (4, before), err)
        self.assertFalse(os.path.exists(os.path.join(self.base, "work", "lrclean.sqlite")))
        self.assertNotIn("must not be acted on", err)

    def test_rule34_removed_root_stale_catalog_stage_cure_and_exclusion_sequence(self):
        """GIVEN a catalog removed from catalog_roots and modified
        WHEN stage runs
        THEN it exits 4 with the exclusion cure and succeeds after excluding and rescanning (Rule 34)."""
        vol = self.vol()
        old_dir = os.path.join(self.top, "cats-old")
        os.makedirs(old_dir)
        old_cat = os.path.join(old_dir, "shoot-old.lrcat")
        shutil.move(self.catalog, old_cat)
        self.catalog_of(self.catalog, [(1, -1)])  # keep a second shoot catalog on self.cats
        self.write_config({**self.config, "catalog_roots": [self.cats, old_dir]})
        for step in ("catalogs", "inventory", "hash"):
            self.assertEqual(self.run_cli(step)[0], 0)
        self.assertEqual(self.go()[0], 0)
        list_path, approved = self.approved_list()
        # Remove old_dir from catalog_roots and modify old_cat.
        self.write_config(self.config)
        self.append(old_cat, b"x")
        code, err = self.run_cli("stage", list_path, "--approved-sha256", approved, **vol)
        self.assertEqual(code, 4, err)
        self.assertIn("re-add its root to catalog_roots and run catalogs again, or add it to excluded_catalogs", err)
        self.assertNotIn("run catalogs and rejects again", err)
        # Follow the excluded_catalogs cure: rescan catalogs, regenerate rejects, reapprove, and stage --apply.
        self.write_config({**self.config, "excluded_catalogs": [old_cat]})
        self.steps()
        self.assertEqual(self.go()[0], 0)
        self.assertEqual(self.verdicts(), ["on_list"])
        list_path, reapproved = self.approved_list()
        source = os.path.join(self.lib, "shoot-a", "IMG_0001.ARW")
        sha_photo = hashlib.sha256(b"a" * 100).hexdigest()
        for n, arch in enumerate(self.arch, start=1):
            backup_verify.write_verified(
                os.path.join(self.out_dir(), f"backup-verified-{n}.csv"),
                [backup_verify.Verified(source, os.path.join(arch, "shoot-a", "IMG_0001.ARW"),
                                        100, sha_photo, "identical")],
            )
        def stage_stat(path):
            st = os.stat(path)
            norm = paths.norm(path)
            dev = (10 if norm.startswith(paths.norm(self.arch[0]) + "/")
                   else 20 if norm.startswith(paths.norm(self.arch[1]) + "/") else 1)
            return types.SimpleNamespace(
                st_mode=st.st_mode, st_size=st.st_size, st_mtime_ns=st.st_mtime_ns,
                st_ino=st.st_ino, st_dev=dev, st_nlink=st.st_nlink,
                st_file_attributes=getattr(st, "st_file_attributes", 0),
            )

        code, err = self.run_cli(
            "stage", list_path, "--approved-sha256", reapproved, "--apply",
            stat=stage_stat, **vol,
        )
        self.assertEqual((code, err), (0, ""), self.stdout)
        self.assertFalse(os.path.exists(source))

    def test_rule5_25_catalog_root_absent_or_non_directory_gives_matching_cure(self):
        """GIVEN a disconnected catalog root or one replaced by a regular file
        WHEN rejects, copies, stage, or report runs
        THEN each gives the matching recovery cure (Rules 5, 25, 34)."""
        vol = self.vol()
        live_dir = os.path.join(self.top, "cats-live")
        file_dir = os.path.join(self.top, "cats-file")
        os.makedirs(live_dir)
        os.makedirs(file_dir)
        live = os.path.join(live_dir, "live.lrcat")
        shutil.move(self.live, live)
        self.write_config({**self.config, "catalog_roots": [self.cats, live_dir, file_dir], "live_catalog": live})
        for step in ("catalogs", "inventory", "hash"):
            self.assertEqual(self.run_cli(step)[0], 0)
        self.assertEqual(self.run_cli("rejects", **vol)[0], 0)
        list_path, approved = self.approved_list()

        with self.subTest("disconnected live root"):
            away = live_dir + "-away"
            os.rename(live_dir, away)
            try:
                for cmd_args in (["rejects"], ["copies"], ["stage", list_path, "--approved-sha256", approved]):
                    code, err = self.run_cli(*cmd_args, **vol)
                    self.assertEqual(code, 4, (cmd_args, err))
                    self.assertIn("connect the drive of the catalog root, then run catalogs again", err)
                    self.assertNotIn("changed since its scan", err)
                    self.assertNotIn("a catalog changed since its snapshot", err)
                with self.subTest("connected catalog changed alongside disconnected live root"):
                    self.append(self.catalog, b"x")
                    code, err = self.run_cli("stage", list_path, "--approved-sha256", approved, **vol)
                    self.assertEqual(code, 4, err)
                    self.assertIn("run catalogs and rejects again", err)
                    self.assertIn("must not be acted on", err)
                    self.assertIn(self.catalog, err)
            finally:
                os.rename(away, live_dir)
                for step in ("catalogs", "inventory", "hash"):
                    self.assertEqual(self.run_cli(step)[0], 0)
                self.assertEqual(self.run_cli("rejects", **vol)[0], 0)
                list_path, approved = self.approved_list()

        with self.subTest("regular file at catalog root"):
            os.rmdir(file_dir)
            with open(file_dir, "wb") as handle:
                handle.write(b"not a directory")
            try:
                self.assertEqual(self.run_cli("report")[0], 0)
                self.assertEqual(self.table("03_safe_candidates.csv"), [])
                self.assertEqual([r["item"] for r in self.table("11_not_read.csv")], [f"{file_dir} (not a folder)"])
                for cmd_args in (["copies"], ["stage", list_path, "--approved-sha256", approved]):
                    code, err = self.run_cli(*cmd_args, **vol)
                    self.assertEqual(code, 4, (cmd_args, err))
                    self.assertIn("restore the catalog root folder or update catalog_roots, then run catalogs again", err)
                    self.assertNotIn("connect the drive", err)
            finally:
                os.remove(file_dir)
                os.makedirs(file_dir)

class RejectsRunTests(RejectsCase):
    def test_a_reject_with_two_verified_copies_is_listed_and_three_files_are_written(self):
        """GIVEN a rejected photo verified on two archive roots
        WHEN rejects runs
        THEN it exits 0, marks it on_list, and writes the three rejects outputs (Rules 31, 33)."""
        self.steps()
        code, err = self.go()
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(sorted(os.listdir(self.out_dir())), [
            "backup-manifest-1.csv", "backup-manifest-2.csv", "backup-verified-1.csv",
            "backup-verified-2.csv", "reject-removal-list.csv", "rejects-summary.md", "rejects.csv"])
        self.assertEqual(self.verdicts(), ["on_list"])
        self.assertEqual([r["bytes"] for r in self.table("reject-removal-list.csv")], ["100"])
        self.assertIn("1 rejects", self.stdout)

    def test_a_sidecar_named_after_the_whole_photo_name_travels_from_the_files_scan(self):
        """GIVEN a rejected photo with .ARW.xmp and .ARW.acr sidecars
        WHEN rejects runs before and after archiving them
        THEN it holds outside_backup first and lists both on_list after (Rule 36)."""
        self.steps()
        self.assertEqual(self.run_cli("inventory")[0], 0)
        self.assertEqual(self.go()[0], 0)
        self.assertEqual(self.verdicts(), ["on_list"])
        side, data = os.path.join(self.lib, "shoot-a", "IMG_0001.ARW.xmp"), b"s" * 7
        acr, acr_data = os.path.join(self.lib, "shoot-a", "IMG_0001.ARW.acr"), b"a" * 3
        self.assertNotIn(len(acr_data), (len(data), 100))
        synth.make_tree(self.lib, {"shoot-a/IMG_0001.ARW.xmp": data, "shoot-a/IMG_0001.ARW.acr": acr_data})
        self.assertEqual(self.run_cli("inventory")[0], 0)
        con = sqlite3.connect(os.path.join(self.base, "work", "lrclean.sqlite"))
        try:
            spelled = {r[1]: r[0] for r in con.execute("SELECT path_orig, ext FROM file WHERE ext IN ('xmp', 'acr')")}
        finally:
            con.close()
        self.assertEqual(sorted(spelled), ["acr", "xmp"])
        spelled_acr, spelled = spelled["acr"], spelled["xmp"]
        self.assertEqual(self.go()[0], 0)
        row = self.table("rejects.csv")[0]
        self.assertEqual(row["verdict"], "outside_backup")
        self.assertEqual(row["how_decided"].partition("; held by: ")[2], spelled_acr)  # first in path order
        raw = os.path.join(self.lib, "shoot-a", "IMG_0001.ARW")
        st_raw, st_side, st_acr = os.stat(raw), os.stat(side), os.stat(acr)
        for n, arch in enumerate(self.arch, start=1):
            dests = [os.path.join(arch, "shoot-a", name)
                     for name in ("IMG_0001.ARW", "IMG_0001.ARW.xmp", "IMG_0001.ARW.acr")]
            synth.make_tree(arch, {"shoot-a/IMG_0001.ARW.xmp": data, "shoot-a/IMG_0001.ARW.acr": acr_data})
            backup_plan.write_manifest(os.path.join(self.out_dir(), f"backup-manifest-{n}.csv"), [
                backup_plan.Row(raw, dests[0], 100, st_raw.st_mtime_ns, "copy", ""),
                backup_plan.Row(side, dests[1], 7, st_side.st_mtime_ns, "copy", ""),
                backup_plan.Row(acr, dests[2], 3, st_acr.st_mtime_ns, "copy", "")])
            backup_verify.write_verified(os.path.join(self.out_dir(), f"backup-verified-{n}.csv"), [
                backup_verify.Verified(raw, dests[0], 100, "0" * 64, "identical"),
                backup_verify.Verified(side, dests[1], 7, "1" * 64, "identical"),
                backup_verify.Verified(acr, dests[2], 3, "2" * 64, "identical")])
        self.assertEqual(self.run_cli("inventory")[0], 0)
        self.assertEqual(self.go()[0], 0)
        self.assertEqual(self.verdicts(), ["on_list"])
        listed = self.table("reject-removal-list.csv")
        self.assertEqual([(r["sidecars"], r["sidecar_bytes"]) for r in listed], [(f"{spelled_acr};{spelled}", "10")])

    def test_no_reject_writes_headers_only(self):
        """GIVEN catalogs with no rejected photos
        WHEN rejects runs
        THEN it exits 0 and writes header-only CSV outputs (Rule 31)."""
        self.catalog_of(self.live, [(1, 0), (2, 0)])
        self.catalog_of(self.catalog, [(1, 0)])
        self.steps()
        self.assertEqual(self.go()[0], 0)
        self.assertEqual((self.table("rejects.csv"), self.table("reject-removal-list.csv")), ([], []))

    def test_an_unreadable_shoot_catalog_makes_every_verdict_coverage_incomplete(self):
        """GIVEN an unreadable shoot catalog under catalog_roots
        WHEN rejects runs
        THEN every verdict is coverage_incomplete and the removal list is empty (Rule 5)."""
        synth.make_unreadable(self.catalog)
        self.steps()
        self.assertEqual(self.go()[0], 0)
        self.assertEqual(self.verdicts(), ["coverage_incomplete"])
        self.assertEqual(self.table("reject-removal-list.csv"), [])

    def test_a_shoot_catalog_in_excluded_catalogs_keeps_nothing_and_is_named(self):
        """GIVEN a keeping shoot catalog later added to excluded_catalogs
        WHEN rejects runs
        THEN the photo becomes on_list and the excluded catalog is named in the summary (Rule 34)."""
        self.catalog_of(self.catalog, [(1, 0)])
        self.steps()
        self.assertEqual(self.go()[0], 0)
        self.assertEqual(self.verdicts(), ["kept"])
        self.write_config({**self.config, "excluded_catalogs": [self.catalog]})
        self.assertEqual(self.go()[0], 0)
        self.assertEqual(self.verdicts(), ["on_list"])
        self.assertIn(f"- {self.catalog}: ok", self.summary())

    def test_an_old_state_keeps_by_work_only(self):
        """GIVEN a catalog in old_states
        WHEN rejects runs for unflagged, picked, and developed entries
        THEN only picked or developed entries stay kept_for_work (Rule 31)."""
        self.write_config({**self.config, "old_states": [self.catalog]})
        for pick, expected in ((0, "on_list"), (1, "kept_for_work")):
            with self.subTest(pick=pick):
                self.catalog_of(self.catalog, [(1, pick)])
                self.steps()
                self.assertEqual(self.go()[0], 0)
                self.assertEqual(self.verdicts(), [expected])
        with self.subTest("develop work"):
            self.catalog_of(self.catalog, [(1, 0)], developed=1)
            self.steps()
            self.assertEqual(self.go()[0], 0)
            self.assertEqual(self.verdicts(), ["kept_for_work"])

    def test_a_catalog_root_not_connected_now_makes_coverage_incomplete(self):
        """GIVEN a catalog root disconnected after the catalogs scan
        WHEN rejects runs
        THEN verdicts become coverage_incomplete until the root is reconnected (Rule 5)."""
        held = os.path.join(self.top, "cats-held")
        empty = os.path.join(self.top, "cats-empty")
        for case, root in (("held a catalog at the scan", held), ("held none at the scan", empty)):
            with self.subTest(case):
                for folder in (held, empty):
                    os.makedirs(folder, exist_ok=True)
                self.catalog_of(self.catalog, [(1, 0)])
                shutil.move(self.catalog, os.path.join(held, "shoot-a.lrcat"))
                self.write_config({**self.config, "catalog_roots": [self.cats, held, empty]})
                self.steps()
                self.assertEqual(self.go()[0], 0)
                self.assertEqual(self.verdicts(), ["kept"])
                away = root + "-away"
                os.rename(root, away)
                self.assertEqual(self.go()[0], 0)
                self.assertEqual(self.verdicts(), ["coverage_incomplete"])
                self.assertEqual(self.table("reject-removal-list.csv"), [])
                self.assertIn(f"- limiting: {root} (not connected now)", self.summary())
                os.rename(away, root)
                self.assertEqual(self.go()[0], 0)
                self.assertEqual(self.verdicts(), ["kept"])
                shutil.rmtree(held)
                shutil.rmtree(empty)

    def test_rule5_excluded_catalogs_never_hides_unlistable_folder_across_report_rejects_and_stage(self):
        """GIVEN an unlistable folder under catalog_roots even if excluded
        WHEN report, stage, or rejects runs
        THEN report logs 11_not_read, stage exits 4, and rejects marks coverage_incomplete (Rule 5)."""
        with open(os.path.join(self.lib, "shoot-a", "IMG_0003.ARW"), "wb") as handle:
            handle.write(b"a" * 100)
        for step in ("catalogs", "inventory", "hash"):
            self.assertEqual(self.run_cli(step)[0], 0)
        self.assertEqual(self.go()[0], 0)
        list_path, approved = self.approved_list()
        self.assertEqual(self.run_cli("report")[0], 0)
        self.assertEqual(len(self.table("03_safe_candidates.csv")), 1)
        hidden = os.path.join(self.cats, "hidden")
        os.makedirs(hidden)
        self.catalog_of(os.path.join(hidden, "keep.lrcat"), [(1, 1)])
        self.write_config({**self.config, "excluded_catalogs": [hidden]})

        def unlistable(path):
            if paths.norm(path) == paths.norm(hidden):
                raise PermissionError(path)
            return os.scandir(path)

        self.assertEqual(self.run_cli("report", scandir=unlistable)[0], 0)
        self.assertEqual(self.table("03_safe_candidates.csv"), [])
        self.assertIn(f"{hidden} (could not be listed)",
                      [r["item"] for r in self.table("11_not_read.csv")])
        code, err = self.run_cli(
            "stage", list_path, "--approved-sha256", approved, "--apply",
            scandir=unlistable, **self.vol(),
        )
        self.assertEqual(code, 4, err)
        self.assertIn("make every folder of the catalog root readable", err)
        self.assertTrue(os.path.exists(os.path.join(self.lib, "shoot-a", "IMG_0001.ARW")))
        self.assertFalse(os.path.exists(os.path.join(self.base, "work", "journal")))
        self.assertEqual(self.go(scandir=unlistable)[0], 0)
        self.assertEqual(self.verdicts(), ["coverage_incomplete"])
        self.assertEqual(self.table("reject-removal-list.csv"), [])

    def test_a_catalog_put_in_a_root_after_the_scan_and_the_root_then_renamed_stays_incomplete(self):
        """GIVEN a root empty at scan time that later gets a catalog and disconnects
        WHEN rejects runs
        THEN coverage stays incomplete naming that root (Rule 5)."""
        late = os.path.join(self.top, "cats-late")
        os.makedirs(late)
        self.write_config({**self.config, "catalog_roots": [self.cats, late]})
        self.steps()
        self.catalog_of(os.path.join(late, "late.lrcat"), [(1, 0)])
        os.rename(late, late + "-away")
        self.assertEqual(self.go()[0], 0)
        self.assertEqual(self.verdicts(), ["coverage_incomplete"])
        self.assertIn(f"- limiting: {late} (not connected now)", self.summary())

    def test_a_shoot_catalog_changed_or_appearing_after_the_scan_makes_coverage_incomplete(self):
        """GIVEN a shoot catalog modified or added after the catalogs scan
        WHEN rejects runs
        THEN verdicts become coverage_incomplete naming the limiting catalog (Rule 34)."""
        new = os.path.join(self.cats, "new.lrcat")
        def grown(): self.append(self.catalog, b"x")
        def appeared(): self.catalog_of(new, [(1, 0)])
        for change, cause in ((grown, f"{self.catalog} (changed since its snapshot)"),
                              (appeared, f"{new} (appeared since the catalogs scan)")):
            with self.subTest(change.__name__):
                self.steps()
                self.assertEqual(self.go()[0], 0)
                self.assertEqual(self.verdicts(), ["on_list"])
                change()
                self.assertEqual(self.go()[0], 0)
                self.assertEqual(self.verdicts(), ["coverage_incomplete"])
                self.assertEqual(self.table("reject-removal-list.csv"), [])
                self.assertIn(f"- limiting: {cause}", self.summary())
                self.catalog_of(self.catalog, [(1, -1)])
                if os.path.exists(new):
                    os.remove(new)

    def test_the_injected_stat_and_attrs_of_reach_the_verdicts(self):
        """GIVEN injected stat failure or placeholder attribute on a rejected photo
        WHEN rejects runs
        THEN the verdict reflects changed_since_backup or placeholder (Rules 11, 33)."""
        source = os.path.normcase(os.path.join(self.lib, "shoot-a", "IMG_0001.ARW"))

        def failing_stat(path, *args, **kwargs):
            if os.path.normcase(path) == source:
                raise PermissionError(path)
            return os.stat(path, *args, **kwargs)

        def recall(path, st):
            return 0x400000 if os.path.normcase(path) == source else 0
        self.steps()
        for name, injected, verdict in (("stat error", {"stat": failing_stat}, "changed_since_backup"),
                                        ("placeholder", {"attrs_of": recall}, "placeholder")):
            with self.subTest(name):
                self.assertEqual(self.go(**injected)[0], 0)
                self.assertEqual(self.verdicts(), [verdict])

    def test_a_scan_under_a_root_removed_from_the_configuration_still_keeps_and_is_listed(self):
        """GIVEN a scan from a root later removed from catalog_roots
        WHEN rejects runs
        THEN that scan still keeps the photo and appears in rejects-summary.md (Rule 34)."""
        old = os.path.join(self.top, "cats-old")
        os.makedirs(old)
        self.catalog_of(self.catalog, [(1, 0)])
        shutil.move(self.catalog, os.path.join(old, "shoot-a.lrcat"))
        self.write_config({**self.config, "catalog_roots": [self.cats, old]})
        self.steps()
        self.write_config(self.config)
        self.assertEqual(self.go()[0], 0)
        self.assertEqual(self.verdicts(), ["kept"])
        self.assertRegex(self.summary(), rf"- catalogs scan \d+ of {re.escape(old)}: ")

    def test_old_states_under_a_removed_root_matches_through_paths_norm(self):
        """GIVEN an old_states path under a removed root in varied case or separator spellings
        WHEN rejects runs
        THEN paths.norm matches it and exits 0 (Rule 34)."""
        old = os.path.join(self.top, "cats-old")
        os.makedirs(old)
        moved = os.path.join(old, "shoot-a.lrcat")
        self.catalog_of(self.catalog, [(1, 0)])
        shutil.move(self.catalog, moved)
        alt_sep = moved.replace("\\", "/") if "\\" in moved else moved.replace("/", "\\")
        spellings = {
            "upper case": moved.upper(),
            "other separator": alt_sep,
            "trailing separator": moved + "/",
        }
        for label, entry in spellings.items():
            with self.subTest(label):
                self.assertNotEqual(entry, moved)
                self.assertEqual(paths.norm(entry), paths.norm(moved))
                self.write_config({**self.config, "catalog_roots": [self.cats, old], "old_states": [entry]})
                self.steps()
                self.write_config({**self.config, "old_states": [entry]})
                self.assertEqual(self.go()[0], 0)

class RejectsLiftWiringTests(RejectsCase):
    def hashed(self, *steps):
        for step in steps:
            self.assertEqual(self.run_cli(step)[0], 0)

    def test_the_library_hashes_lift_the_develop_hold_when_all_three_steps_ran(self):
        """GIVEN a developed reject with a byte-identical cataloged twin
        WHEN catalogs, inventory, hash, and rejects run
        THEN the develop hold lifts to on_list naming the twin (Rule 31)."""
        twin = self.lift_tree()
        self.hashed("catalogs", "inventory", "hash")
        self.assertEqual(self.go(), (0, ""))
        self.assertEqual(self.verdicts(), ["on_list"])
        self.assertEqual([r["twin"] for r in self.table("rejects.csv")], [twin])

    def test_without_a_counted_library_hash_the_reject_stays_kept_for_work_and_nothing_is_refused(self):
        """GIVEN a developed reject with a twin when hash is missing, deleted, or files scan is partial
        WHEN rejects runs
        THEN it exits 0 keeping the reject as kept_for_work (Rule 31)."""
        partial = "UPDATE scan SET status = 'partial' WHERE kind = 'files'"
        for name, steps, damage in (("hash step not run", ("catalogs", "inventory"), ""),
                                    ("hash rows deleted", ("catalogs", "inventory", "hash"), 'DELETE FROM "hash"'),
                                    ("files scan partial", ("catalogs", "inventory", "hash"), partial)):
            with self.subTest(name):
                self.lift_tree()
                self.hashed(*steps)
                self.edit_work_db(damage or "SELECT 1")
                self.assertEqual(self.go(), (0, ""))
                self.assertEqual(self.verdicts(), ["kept_for_work"])
                self.assertEqual(self.table("reject-removal-list.csv"), [])

    def test_a_twin_held_only_under_a_backup_root_is_never_a_candidate(self):
        """GIVEN a byte-identical twin located only under a backup root with a full hash
        WHEN rejects runs
        THEN it never lifts the develop hold and the reject stays kept_for_work (Rule 31)."""
        self.lift_tree(twin_under=self.backup)
        self.hashed("catalogs", "inventory", "hash")
        # the hash step takes only a sample of a backup file and no full hash of a lone library file: give both one
        self.edit_work_db(f'UPDATE hash SET "full" = \'{"f" * 64}\' WHERE file_id IN (SELECT id FROM file '
                          "WHERE path_orig LIKE '%lib%IMG_0001%' OR path_orig LIKE '%backup%IMG_0002%')")
        counted = self.rows("SELECT count(*) FROM hash h JOIN file f ON f.id = h.file_id "
                            "WHERE f.path_orig LIKE '%backup%IMG_0002%' AND h.\"full\" IS NOT NULL")
        self.assertEqual(counted, [(1,)])
        self.assertEqual(self.go(), (0, ""))
        self.assertEqual(self.verdicts(), ["kept_for_work"])

class RejectsReadOnlyTests(RejectsCase):
    def listings(self):
        keep = lambda where: not where.startswith(self.base)
        return [sorted((d, tuple(sorted(f))) for d, _, f in os.walk(root) if keep(d))
                for root in (self.lib, self.cats, *self.arch)]

    def test_only_out_changes_and_the_outputs_do_not_depend_on_files_scans_or_snapshots(self):
        """GIVEN a scanned tree needing no develop lift
        WHEN rejects runs repeatedly and after clearing file, hash, and snapshot state
        THEN disk trees stay untouched and outputs match (Phase A read-only)."""
        for step in ("catalogs", "inventory", "hash"):
            self.assertEqual(self.run_cli(step)[0], 0)
        before = self.listings()
        self.assertEqual(self.go()[0], 0)
        outputs = ("rejects.csv", "reject-removal-list.csv", "rejects-summary.md")
        first = {name: self.snapshot()[os.path.join(self.out_dir(), name)] for name in outputs}
        self.assertEqual(self.listings(), before)
        self.assertEqual(self.go()[0], 0)
        self.assertEqual({n: self.snapshot()[os.path.join(self.out_dir(), n)] for n in outputs}, first)
        con = sqlite3.connect(os.path.join(self.base, "work", "lrclean.sqlite"))
        try:
            for table in ("file", "hash"):
                con.execute(f'DELETE FROM "{table}"')
            con.commit()
        finally:
            con.close()
        for entry in os.scandir(os.path.join(self.base, "work")):
            if entry.is_dir():
                shutil.rmtree(entry.path)
        self.assertEqual(self.go()[0], 0)
        self.assertEqual({n: self.snapshot()[os.path.join(self.out_dir(), n)] for n in outputs}, first)

    def test_deleting_the_file_and_hash_rows_changes_the_verdict_only_when_a_lift_depended_on_them(self):
        """GIVEN a reject with a twin with or without develop settings
        WHEN file and hash rows are deleted
        THEN only the developed reject changes from on_list to kept_for_work (Rule 31)."""
        for settings, before, after in (("S", "on_list", "kept_for_work"), (None, "kept_for_work", "kept_for_work")):
            with self.subTest(settings=settings):
                self.lift_tree(settings=settings)
                for step in ("catalogs", "inventory", "hash"):
                    self.assertEqual(self.run_cli(step)[0], 0)
                listed = self.listings()
                self.assertEqual(self.go(), (0, ""))
                self.assertEqual(self.verdicts(), [before])
                self.assertEqual(self.listings(), listed)
                self.edit_work_db('DELETE FROM "file"; DELETE FROM "hash";')
                self.assertEqual(self.go(), (0, ""))
                self.assertEqual(self.verdicts(), [after])
                self.assertEqual(self.listings(), listed)

class CopiesTests(RejectsCase):
    """The rejects tree plus IMG_0005, unrecorded, 100 bytes (hash H), archived and verified on both roots."""

    PURGE = "purge-20260101T000000Z.csv"

    def setUp(self):
        super().setUp()
        self.copy = os.path.join(self.lib, "shoot-a", "IMG_0005.ARW")
        synth.make_tree(self.lib, {"shoot-a/IMG_0005.ARW": b"c" * 100})
        st = os.stat(self.copy)
        for n, arch in enumerate(self.arch, start=1):
            dest = os.path.join(arch, "shoot-a", "IMG_0005.ARW")
            synth.make_tree(arch, {"shoot-a/IMG_0005.ARW": b"c" * 100})
            os.utime(dest, ns=(st.st_mtime_ns, st.st_mtime_ns))
            manifest = os.path.join(self.out_dir(), f"backup-manifest-{n}.csv")
            backup_plan.write_manifest(manifest, backup_plan.read_manifest(manifest)
                                       + [backup_plan.Row(self.copy, dest, 100, st.st_mtime_ns, "copy", "")])
            verified = os.path.join(self.out_dir(), f"backup-verified-{n}.csv")
            backup_verify.write_verified(verified, backup_verify.read_verified_list(verified)
                                         + [backup_verify.Verified(self.copy, dest, 100, "0" * 64, "identical")])

    def go(self, **injected):
        return self.run_cli("copies", **{"volume_of": lambda p: self.volumes.get(p, "z:"), **injected})

    def purge_result(self, text=None):
        sha = hashlib.sha256(b"c" * 100).hexdigest()
        text = text or f"source,kind,staged,bytes,sha256,state,reason\nx,reject,y,100,{sha},purged,\n"
        with open(os.path.join(self.out_dir(), self.PURGE), "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)

    def summary_text(self):
        with open(os.path.join(self.out_dir(), "copies-summary.md"), encoding="utf-8") as handle:
            return handle.read()

    def test_exit_0_with_a_purged_reject_row_and_with_an_empty_list(self):
        """GIVEN unrecorded archived copies across hash coverage, purged-reject results, and non-candidate look-alikes
        WHEN copies runs
        THEN it exits 0, counts only unhashed library photos, and lists purged-reject copies (Rules 46-49)."""
        self.steps()
        self.assertEqual(self.run_cli("inventory")[0], 0)
        self.assertEqual(self.go(), (0, ""))
        self.assertIn("copies written to", self.stdout)
        self.assertIn(": 0 rows", self.stdout)
        self.assertEqual(self.table("copy-removal-list.csv"), [])
        photos = len(os.listdir(os.path.join(self.lib, "shoot-a")))  # the library's files; the tool's folder is not scanned
        line = f"- {photos} files not covered by hash: run hash"  # inventory ran, hash did not
        self.assertGreater(photos, 0)
        self.assertEqual(self.stdout.splitlines().count(line), 1)
        self.assertIn(f"{line}\n", self.summary_text())
        self.assertEqual(self.run_cli("hash")[0], 0)
        self.assertEqual(self.go(), (0, ""))
        self.assertNotIn("not covered by hash", self.stdout)  # unique files have no full hash and need none
        self.assertIn("## Not checked\n\n- none\n", self.summary_text())
        twin = os.path.join(self.lib, "shoot-a", "IMG_0006.ARW")  # a twin of IMG_0005: a group of two
        synth.make_tree(self.lib, {"shoot-a/IMG_0006.ARW": b"c" * 100})
        for step in ("inventory", "hash"):
            self.assertEqual(self.run_cli(step)[0], 0)
        self.assertEqual(self.go(), (0, ""))
        self.assertNotIn("not covered by hash", self.stdout)
        self.edit_work_db("UPDATE hash SET \"full\" = NULL WHERE file_id IN "
                          "(SELECT id FROM file WHERE path_orig LIKE '%IMG_0006%')")
        self.assertEqual(self.go(), (0, ""))
        self.assertEqual(self.stdout.splitlines().count("- 1 files not covered by hash: run hash"), 1)
        os.remove(twin)
        self.assertEqual(self.run_cli("inventory")[0], 0)
        self.assertEqual(self.run_cli("hash")[0], 0)
        self.assertEqual(self.go(), (0, ""))
        with open(os.path.join(self.out_dir(), "copy-removal-list.csv"), "rb") as handle:
            digest = hashlib.sha256(handle.read()).hexdigest()
        self.assertEqual(self.stdout.splitlines()[-1], f"SHA-256 of the list: {digest}")
        self.assertTrue(self.summary_text().endswith(f"- SHA-256: {digest}\n"))
        self.purge_result()
        self.assertEqual(self.go(), (0, ""))
        self.assertIn(": 1 rows", self.stdout)  # the copy of the purged reject, so `build` got the result
        self.assertEqual([(r["source"], r["twin"]) for r in self.table("copy-removal-list.csv")],
                         [(self.copy, "")])
        with open(os.path.join(self.out_dir(), "copies-summary.md"), encoding="utf-8") as handle:
            text = handle.read()
        self.assertIn("- result files read: 1\n- purged rejects in them: 1\n", text)
        # RC-151: only a photo under photo_root with no valid hash row counts; four look-alikes do not (non-photos are .xmp sidecars: inventory keeps no other)
        outside = os.path.join(self.top, "lib2")
        synth.make_tree(self.lib, {"shoot-a/PLACE_1.ARW": b"p1", "shoot-a/PLACE_2.ARW": b"p22",
                                   "shoot-a/notes_1.xmp": b"n1", "shoot-a/notes_2.xmp": b"n22",
                                   "shoot-a/notes_3.xmp": b"n333"})
        synth.make_tree(outside, {"far_1.ARW": b"f1", "far_2.ARW": b"f22", "far_3.ARW": b"f333",
                                  "far_4.ARW": b"f4444"})
        self.write_config({**self.config, "library_roots": [self.lib, outside]})
        placeholder = lambda path, st: 0x1000 if "PLACE_" in path else 0
        self.assertEqual(self.run_cli("inventory", attrs_of=placeholder)[0], 0)
        self.assertEqual(self.run_cli("hash")[0], 0)
        self.edit_work_db('DELETE FROM "hash" WHERE file_id IN (SELECT id FROM file WHERE path_orig LIKE '
                          "'%PLACE\\_%' ESCAPE '\\' OR path_orig LIKE '%notes\\_%' ESCAPE '\\' "
                          "OR path_orig LIKE '%far\\_%' ESCAPE '\\');"
                          'UPDATE "hash" SET mtime_ns = mtime_ns + 1 WHERE file_id IN '
                          "(SELECT id FROM file WHERE path_orig LIKE '%IMG_0002%')")
        stale, placeholders, non_photos, outsiders = 1, 2, 3, 4  # all different: no two filters can be swapped
        self.assertEqual(len({stale, placeholders, non_photos, outsiders}), 4)
        self.assertEqual(self.go(), (0, ""))
        self.assertEqual(self.stdout.splitlines().count(f"- {stale} files not covered by hash: run hash"), 1)

    def test_exit_2_for_the_shared_refusals_and_an_unreadable_purge_result_and_build_is_not_called(self):
        """GIVEN shared config refusals or a malformed purge result CSV
        WHEN rejects or copies runs
        THEN both exit 2 without calling copies.build or calling prior summaries old (Rules 33, 46)."""
        self.steps()
        self.assertEqual(self.run_cli("inventory")[0], 0)
        self.assertEqual(self.go()[0], 0)
        self.assertEqual(self.run_cli("rejects", volume_of=lambda p: self.volumes.get(p, "z:"))[0], 0)
        before = self.snapshot()  # both summaries exist: a configuration refusal must not call them old
        messages = set()
        with mock.patch.object(copies, "build", side_effect=AssertionError("build was called")):
            for command in ("rejects", "copies"):
                with self.subTest(command=command):
                    self.write_config({**self.config, "archive_roots": self.arch[:1]})
                    code, err = self.run_cli(command, volume_of=lambda p: "x:")
                    self.assertEqual(code, 2, err)
                    self.assertNotIn("older than", err)
                    messages.add(err.split("\n")[0])
            self.assertEqual(len(messages), 1, messages)  # one message, which names neither command
            self.assertIn("archive_roots must name at least two roots", messages.pop())
            self.write_config({**self.config, "excluded_catalogs": [self.live]})
            for command in ("rejects", "copies"):
                with self.subTest(command=command, refusal="excluded live catalog"):
                    code, err = self.run_cli(command, volume_of=lambda p: "x:")
                    self.assertEqual(code, 2, err)
                    self.assertNotIn("older than", err)
        self.write_config(self.config)
        self.purge_result("not,the,header\n")
        before[os.path.join(self.out_dir(), self.PURGE)] = b"not,the,header\n"
        code, err = self.go()
        self.assertEqual(code, 2, err)
        self.assertIn(self.PURGE, err)
        self.assertNotIn("older than", err)
        self.assertEqual(self.snapshot(), before)

    def test_exit_4_for_incomplete_coverage_names_the_summary_and_changes_nothing(self):
        """GIVEN an unreadable catalog scanned after a prior copies run
        WHEN copies runs
        THEN it exits 4 naming out/copies-summary.md and leaves out/ unchanged (Rules 5, 46)."""
        self.steps()
        self.assertEqual(self.run_cli("inventory")[0], 0)
        self.assertEqual(self.go()[0], 0)
        synth.make_unreadable(self.catalog)
        self.steps()
        before = self.snapshot()
        code, err = self.go()
        self.assertEqual((code, self.snapshot()), (4, before), err)
        self.assertIn("out/copies-summary.md", err)
        self.assertIn("run catalogs again", err)
        self.assertIn("excluded_catalogs", err)
        self.assertIn("older than the latest scans", err)  # an exit-4 refusal still says the reports are old

    def test_both_summaries_name_the_scans_read_before_the_views(self):
        """GIVEN a newer catalogs scan finishing after latest_views starts
        WHEN copies or rejects runs
        THEN each summary names the scan ID read before the views (Rule 34)."""
        for command, name in (("copies", "copies-summary.md"), ("rejects", "rejects-summary.md")):
            with self.subTest(command=command):
                self.steps()
                self.assertEqual(self.run_cli("inventory")[0], 0)
                first = self.rows("SELECT MAX(id) FROM scan WHERE kind = 'catalogs'")[0][0]
                real = rejects.latest_views

                def late(conn, **kwargs):
                    self.steps()  # a catalogs scan that completes after the helper read the scans
                    return real(conn, **kwargs)

                with mock.patch.object(rejects, "latest_views", late):
                    self.assertEqual(self.run_cli(command, volume_of=lambda p: self.volumes.get(p, "z:"))[0], 0)
                self.assertGreater(self.rows("SELECT MAX(id) FROM scan WHERE kind = 'catalogs'")[0][0], first)
                with open(os.path.join(self.out_dir(), name), encoding="utf-8") as handle:
                    self.assertEqual(re.findall(r"^- catalogs scan (\d+) of ", handle.read(), re.M), [str(first)])

    def walked(self):
        """Every walked root, the tool's own folder left out."""
        return [sorted((d, tuple(sorted(f))) for d, _, f in os.walk(root) if not d.startswith(self.base))
                for root in (self.lib, self.cats, *self.arch)]

    def test_a_run_of_one_list_leaves_the_other_list_and_its_summary_as_they_were(self):
        """GIVEN both copies and rejects configured on one work directory
        WHEN either runs after the other
        THEN the other list, its summary, and all disk trees remain unchanged (Rules 31, 46)."""
        self.steps()
        self.assertEqual(self.run_cli("inventory")[0], 0)
        self.purge_result()
        lists = (("copy-removal-list.csv", "copies-summary.md"), ("reject-removal-list.csv", "rejects-summary.md"))
        for first, second in ((0, 1), (1, 0)):
            with self.subTest(first=lists[first]):
                self.assertEqual(self.run_cli(("copies", "rejects")[first],
                                              volume_of=lambda p: self.volumes.get(p, "z:"))[0], 0)
                mine = {name: self.snapshot()[os.path.join(self.out_dir(), name)] for name in lists[first]}
                walked = self.walked()
                self.assertEqual(self.run_cli(("copies", "rejects")[second],
                                              volume_of=lambda p: self.volumes.get(p, "z:"))[0], 0)
                snapshot = self.snapshot()
                self.assertEqual({name: snapshot[os.path.join(self.out_dir(), name)] for name in lists[first]}, mine)
                self.assertEqual(self.walked(), walked)

class ExitCodeTests(RejectsCase):
    """A command never ends in a traceback where the guide promises an exit code."""

    def missing_drive(self):
        for letter in "ZYXWVUTSRQPONMLKJIHGFED":
            if not os.path.exists(f"{letter}:\\"):
                return f"{letter}:\\arch"
        self.skipTest("every drive letter exists")

    def listings(self):
        return [sorted((d, tuple(sorted(f))) for d, _, f in os.walk(root) if not d.startswith(self.base))
                for root in (self.lib, self.cats, *self.arch)]

    def occupy(self, relative, as_dir):
        """Put a folder, or a file, where the tool folder's `relative` path must be written; undone at the end."""
        path = os.path.join(self.base, relative)
        saved = None
        if os.path.exists(path):
            with open(path, "rb") as handle:
                saved = handle.read()
            os.remove(path)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        if as_dir:
            os.makedirs(path)
        else:
            synth.make_tree(os.path.dirname(path), {os.path.basename(path): b"x"})

        def undo():
            shutil.rmtree(path) if os.path.isdir(path) else os.remove(path)
            if saved is not None:
                synth.make_tree(os.path.dirname(path), {os.path.basename(path): saved})
        return undo

    def tasklist_fails(self, error):
        def fail(*args, **kwargs):
            raise error
        return mock.patch("lrclean.catalogs.subprocess.run", fail)

    def test_each_situation_ends_with_its_documented_code_naming_its_root_or_file(self):
        """GIVEN missing drives, occupied tool paths, failing tasklist, or corrupt work database
        WHEN backup, rejects, or catalogs runs
        THEN each exits with its documented code naming the root or file and no traceback (Rules 5, 25, 33)."""
        manifest = os.path.join(self.out_dir(), "backup-manifest-1.csv")
        gone = self.missing_drive()
        stranded = os.path.join(self.top, "stranded-manifest.csv")
        source = os.path.join(self.lib, "shoot-a", "IMG_0001.ARW")
        dest = os.path.join(self.arch[0], "shoot-a", "IMG_0001.ARW")
        database = os.path.join(self.base, "work", "lrclean.sqlite")

        def no_free_space_read(root):
            self.fail(f"free space requested for {root}")

        backup_plan.write_manifest(stranded, [backup_plan.Row(
            source, os.path.join(gone, "shoot-a", "IMG_0001.ARW"), 100, os.stat(source).st_mtime_ns, "copy", "")])
        cases = (
            ("backup-plan on a missing drive", ("backup-plan",), 2, gone, None, {"archive_roots": [gone]}, None, {}),
            ("backup-plan, only the second root on a missing drive", ("backup-plan",), 2, gone, None,
             {"archive_roots": [self.arch[0], gone]}, None, {}),
            ("backup-run on a missing drive", ("backup-run", stranded), 2, gone, None,
             {"archive_roots": [gone]}, None, {"free_bytes": no_free_space_read}),
            ("backup-run, the manifest's own second drive is missing", ("backup-run", stranded), 2, gone, None,
             {"archive_roots": [self.arch[0], gone]}, None, {"free_bytes": no_free_space_read}),
            ("backup-run --apply on a missing drive", ("backup-run", stranded, "--apply"), 2, gone, None,
             {"archive_roots": [gone]}, None, {"free_bytes": no_free_space_read}),
            ("backup-run while the other drive is missing", ("backup-run", manifest), 0, None,
             f"0 dest_exists {dest}", {"archive_roots": [self.arch[0], gone]}, None,
             {"free_bytes": {self.arch[0]: 1000}.__getitem__}),
            ("backup-run --apply, journal folder is a file", ("backup-run", manifest, "--apply"), 6,
             "journal", None, {}, ("work/journal", False), {}),
            ("backup-verify, list is a folder", ("backup-verify", manifest), 6,
             "backup-verified-1.csv", None, {}, ("out/backup-verified-1.csv", True), {}),
            ("rejects, output is a folder", ("rejects",), 6, "rejects.csv.tmp", None, {},
             ("out/rejects.csv.tmp", True), {}),
            ("catalogs, tasklist fails", ("catalogs",), 3, "cannot list processes", None, {}, None,
             {"processes": catalogs.running_processes, "error": subprocess.CalledProcessError(1, "tasklist")}),
            ("catalogs, tasklist times out", ("catalogs",), 3, "cannot list processes", None, {}, None,
             {"processes": catalogs.running_processes, "error": subprocess.TimeoutExpired("tasklist", 30)}),
            ("catalogs, tasklist fails before snapshot", ("catalogs",), 3, "cannot list processes", None, {}, None,
             {"processes": mock.Mock(side_effect=[
                 ["explorer.exe"], catalogs.ProcessListUnreadable("cannot list processes")])}),
            ("catalogs, work database is not a database", ("catalogs",), 6, database, None, {},
             ("work/lrclean.sqlite", False), {}),
            ("catalogs, work database is a folder", ("catalogs",), 6, database, None, {},
             ("work/lrclean.sqlite", True), {}),
            ("report, work database is not a database", ("report",), 6, database, None, {},
             ("work/lrclean.sqlite", False), {}),
            ("report, work database is a folder", ("report",), 6, database, None, {},
             ("work/lrclean.sqlite", True), {}),
        )
        for name, argv, code, in_err, out_line, config, occupied, extra in cases:
            with self.subTest(name):
                self.write_config({**self.config, **config})
                self.steps()
                self.assertEqual(self.run_cli("inventory")[0], 0)
                undo = self.occupy(*occupied) if occupied else lambda: None
                before = self.listings()
                injected = {"volume_of": lambda p: self.volumes.get(p, "z:")}
                error = extra.get("error")
                injected.update((key, value) for key, value in extra.items() if key != "error")
                try:
                    with self.tasklist_fails(error) if error else contextlib.nullcontext():
                        got, err = self.run_cli(*argv, **injected)
                finally:
                    undo()
                self.assertEqual(got, code, err)
                if code == 0:
                    self.assertEqual(err, "")
                if out_line is not None:
                    self.assertEqual(self.stdout.splitlines(), [out_line])
                if in_err is not None:
                    self.assertIn(in_err, err)
                self.assertNotIn("Traceback", err)
                self.assertEqual(self.listings(), before)

    def test_linked_archive_root_refuses_rejects_and_copies_before_opening_database(self):
        """GIVEN a directory junction in archive_roots with no work database,
        WHEN rejects or copies runs,
        THEN both exit 2 naming archive_roots, link, and target without opening the database."""
        target = os.path.join(self.top, "arch0-real")
        link = os.path.join(self.top, "arch0-link")
        os.makedirs(target)
        synth.make_junction(self, link, target)
        self.write_config({**self.config, "archive_roots": [link, self.arch[1]]})
        db = os.path.join(self.base, "work", "lrclean.sqlite")
        for cmd in ("rejects", "copies"):
            with self.subTest(command=cmd):
                before = self.snapshot()
                code, err = self.run_cli(cmd, volume_of=lambda p: self.volumes.get(p, "z:"))
                self.assertEqual((code, self.snapshot()), (2, before), err)
                for expected in ("archive_roots", link, target):
                    self.assertIn(expected, err)
                self.assertFalse(os.path.exists(db))


if __name__ == "__main__":
    unittest.main()

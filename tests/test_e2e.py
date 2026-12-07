"""End to end: the real modules joined on one synthetic tree, through `cli.main`."""

import contextlib
import csv
import hashlib
import io
import json
import os
import re
import sqlite3
import tempfile
import unittest

import synth
from lrclean import cli, file_views, report

NOW = "2026-01-01T00:00:00Z"
PLACEHOLDER = 0x400000
SIZE_A, SIZE_B = 200, 150
CACHE_BYTES = 75

def read_csv(path):
    with open(path, encoding="utf-8-sig", newline="") as handle:
        return list(csv.DictReader(handle))

def _raise(error):
    raise error

def listing(roots, skip):
    """(path, size, mtime, sha256) of every file and folder below the roots, leaving out `skip`."""
    seen = []
    for root in roots:
        for here, folders, names in os.walk(root, onerror=_raise):
            folders[:] = [d for d in folders if os.path.join(here, d) != skip]
            for name in folders + names:
                full = os.path.join(here, name)
                st = os.stat(full)
                if os.path.isdir(full):
                    digest = ""
                else:
                    with open(full, "rb") as handle:
                        digest = hashlib.sha256(handle.read()).hexdigest()
                seen.append((full, st.st_size, st.st_mtime_ns, digest))
    return sorted(seen)

class E2eCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        top = self.top = tmp.name
        self.lib = os.path.join(top, "lib")
        self.backup = os.path.join(top, "backup")
        self.cats = os.path.join(top, "cats")
        self.base = os.path.join(self.lib, "tool")  # inside a scanned root (rule 14)
        self.photos = os.path.join(self.lib, "photos")
        self.live = os.path.join(self.cats, "live.lrcat")
        self.shoot = os.path.join(self.cats, "shoot-a.lrcat")
        self.broken = os.path.join(self.cats, "broken.lrcat")
        self.keeper = os.path.join(self.photos, "shoot-a", "IMG_0001.ARW")
        self.twin = os.path.join(self.photos, "other", "IMG_0001.ARW")
        self.placeholder = os.path.join(self.photos, "misc", "IMG_0300.ARW")
        self.build_tree()
        self.config = {
            "library_roots": [self.lib], "backup_roots": [self.backup],
            "catalog_roots": [self.cats], "photo_root": self.photos, "group_depth": 1,
            "exclude": [], "live_catalog": self.live, "old_states": [],
            "excluded_catalogs": [self.broken],
        }
        self.write_config(self.config)

    def build_tree(self):
        pair = os.path.join(self.photos, "pairs")
        synth.make_tree(self.photos, {
            "shoot-a/IMG_0001.ARW": b"a" * SIZE_A,           # recorded keeper
            "other/IMG_0001.ARW": b"a" * SIZE_A,             # unrecorded identical twin
            "shoot-a/IMG_0002.ARW": b"b" * SIZE_B,           # recorded, with a hard link
            "pairs/IMG_0100.ARW": b"p" * 120,                # raw+JPEG pair
            "pairs/IMG_0100.JPG": b"q" * 40,
            "misc/IMG_0300.ARW": b"c" * 80,                  # placeholder (through attrs_of)
            "mobile/Mobile Downloads.lrdata/IMG_0400.JPG": b"m" * 30,
            "shoot-a/Lightroom Previews.lrdata/p1.lrprev": b"x" * 50,
            "shoot-a/Lightroom Previews.lrdata/p2.lrprev": b"y" * (CACHE_BYTES - 50),
        })
        synth.make_tree(self.lib, {"loose/IMG_0200.JPG": b"l" * 60})
        synth.make_tree(self.backup, {"2024/IMG_0001.ARW": b"a" * SIZE_A})
        os.makedirs(os.path.join(self.photos, "links"))
        os.link(os.path.join(self.photos, "shoot-a", "IMG_0002.ARW"),
                os.path.join(self.photos, "links", "IMG_0002-link.ARW"))
        stamp = 1_700_000_000_000_000_000
        for name in ("IMG_0100.ARW", "IMG_0100.JPG"):
            os.utime(os.path.join(pair, name), ns=(stamp, stamp))
        os.makedirs(self.cats)
        root = self.lib.replace("\\", "/") + "/"

        def entry(folder, base):
            return {"root": root, "root_relative": None, "folder": folder, "base": base}

        synth.make_catalog(self.shoot, [entry("photos/shoot-a/", "IMG_0001"),
                                        entry("photos/shoot-a/", "IMG_0002")])
        synth.make_catalog(self.live, [entry("photos/gone/", "IMG_0900")])
        synth.make_unreadable(self.broken)
        self.unclean = os.path.join(self.cats, "unclean.lrcat")
        synth.make_unclean(self.unclean, [entry("photos/shoot-a/", "IMG_0001")])

    def write_config(self, config):
        os.makedirs(os.path.join(self.base, "work"), exist_ok=True)
        with open(os.path.join(self.base, "work", "config.json"), "w", encoding="utf-8",
                  newline="\n") as handle:
            json.dump(config, handle)

    def attrs_of(self, path, st):
        return PLACEHOLDER if path == self.placeholder else 0

    def run_cli(self, *argv, **seams):
        injected = {"processes": lambda: ["explorer.exe"], "now": lambda: NOW,
                    "attrs_of": self.attrs_of, **seams}
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["--base", self.base, *argv], **injected)
        self.stdout = out.getvalue()
        return code, err.getvalue()

    def run_steps(self, *steps):
        for step in steps:
            self.assertEqual(self.run_cli(*step.split()), (0, ""), step)

    def run_to_hash(self):
        self.run_steps("catalogs", "inventory", "hash")

    def run_everything(self):
        self.run_to_hash()
        self.run_steps("report")
        self.assertEqual(self.run_cli("verify", os.path.join(self.photos, "shoot-a")), (0, ""))
        self.run_steps("report")

    def out(self, *parts):
        return os.path.join(self.base, "out", *parts)

    def section(self, number):
        return read_csv(self.out(report.SECTIONS[number].filename))

    def only(self, number, **match):
        rows = [r for r in self.section(number) if all(r[k] == v for k, v in match.items())]
        self.assertEqual(len(rows), 1, (number, match, self.section(number)))
        return rows[0]

    def out_bytes(self):
        found = {}
        for name in sorted(os.listdir(self.out())):
            with open(self.out(name), "rb") as handle:
                found[name] = handle.read()
        return found

    def summary(self):
        with open(self.out("summary.md"), encoding="utf-8") as handle:
            return handle.read()

    def query(self, sql, *args):
        con = sqlite3.connect(os.path.join(self.base, "work", "lrclean.sqlite"))
        try:
            return con.execute(sql, args).fetchall()
        finally:
            con.close()

class FullRunTests(E2eCase):
    def test_every_subcommand_then_one_expected_row_in_each_csv(self):
        """GIVEN a synthetic library covering recorded keepers, twins, hard links, pairs, placeholders, containers, loose files, and missing records,
        WHEN the full Phase A workflow runs,
        THEN all 11 CSVs and summary.md match expected verdicts."""
        self.run_to_hash()
        self.run_steps("report")
        self.assertEqual(len(os.listdir(self.out())), 12)
        self.assertEqual(self.only(5, kind="year", folder="shoot-a")["copied_sampled"], "1")
        self.assertEqual(self.run_cli("verify", os.path.join(self.photos, "shoot-a")), (0, ""))
        self.run_steps("report")

        self.assertEqual(self.only(1, catalog=self.broken)["status"], "unreadable")
        self.assertEqual(self.only(1, catalog=self.broken)["excluded_by_owner"], "yes")
        shoot_row = self.only(1, catalog=self.shoot)
        self.assertEqual((shoot_row["role"], shoot_row["status"], shoot_row["records"],
                          shoot_row["excluded_by_owner"]), ("shoot", "ok", "2", "no"))
        self.assertEqual(self.only(1, catalog=self.live)["records"], "1")
        self.assertEqual(self.only(2, catalog=self.shoot)["records_present"], "2")
        safe = self.only(3)
        self.assertEqual((safe["path"], safe["twin_path"], safe["bytes"]),
                         (self.twin, self.keeper, str(SIZE_A)))
        linked = [r for r in self.section(4) if r["kind"] == "same_file"]
        self.assertEqual(sorted(os.path.basename(r["path"]) for r in linked),
                         ["IMG_0002-link.ARW", "IMG_0002.ARW"])
        self.assertEqual(len({r["group"] for r in linked}), 1)
        year = self.only(5, kind="year", folder="shoot-a")
        self.assertEqual((year["copied_verified"], year["copied_sampled"], year["no_copy"]),
                         ("1", "0", "1"))
        pair = self.only(6, folder=os.path.join(self.photos, "pairs"))
        self.assertEqual((pair["pairs"], pair["jpeg_bytes"], pair["own_photo_pairs"],
                          pair["sidecar_pairs"], pair["uncatalogued_pairs"], pair["same_time_pairs"]),
                         ("1", "40", "0", "0", "1", "1"))
        self.assertEqual(self.only(7, folder=os.path.join(self.photos, "pairs"))["bytes"], "160")
        missing = self.only(8)
        self.assertEqual((missing["kind"], missing["state"]), ("photo", "missing"))
        self.assertTrue(missing["path"].endswith("/photos/gone/IMG_0900.arw"))
        cache = self.only(9, type="cache")
        self.assertEqual((cache["bytes"], cache["reclaimable"]), (str(CACHE_BYTES), "yes"))
        self.assertEqual(self.only(9, type="storage")["reclaimable"], "no")
        # a temp folder under an application folder (AppData, Windows, ...) is counted, never listed
        parts = re.split(r"[\\/]", self.lib)
        app_at = next((i for i, p in enumerate(parts) if p.casefold() in file_views.APP_FOLDER_NAMES), None)
        expected_folder = os.path.join(self.lib, "loose") if app_at is None else os.sep.join(parts[:app_at + 1])
        loose = self.only(10, bytes="60")
        self.assertEqual((loose["jpegs"], loose["raws"], loose["listed"], loose["folder"]),
                         ("1", "0", "no" if app_at is not None else "yes", expected_folder))
        self.assertEqual(self.only(11, kind="placeholder")["item"], self.placeholder)

    def test_catalog_not_owner_excluded_limits_coverage_rule_5(self):
        """GIVEN an unreadable catalog not listed in excluded_catalogs,
        WHEN report runs,
        THEN safe candidates are empty and section 4 and summary.md report incomplete coverage (Rule 5)."""
        self.run_to_hash()
        self.write_config({**self.config, "excluded_catalogs": []})
        self.run_steps("report")
        self.assertEqual(self.section(3), [])
        row = self.only(4, kind="coverage_incomplete", path=self.twin)
        self.assertIn(self.broken, row["how_decided"])
        self.assertIn(f"- {self.broken}: unreadable (limits coverage)", self.summary())

    def test_changed_live_catalog_leaves_no_safe_candidate_rule_5(self):
        """GIVEN a live catalog modified after the catalogs scan,
        WHEN report runs,
        THEN safe candidates are empty and sections 4 and 11 record the changed catalog (Rule 5)."""
        self.run_to_hash()
        st = os.stat(self.live)
        os.utime(self.live, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))
        self.run_steps("report")
        self.assertEqual(self.section(3), [])
        self.assertEqual(self.only(4, path=self.twin)["kind"], "coverage_incomplete")
        self.assertEqual(self.only(11, kind="limiting_catalog")["item"],
                         f"{self.live} (changed since its snapshot)")

    def test_catalog_saved_after_the_catalogs_step_leaves_no_safe_candidate(self):
        """GIVEN a new catalog saved after the catalogs scan,
        WHEN report runs,
        THEN safe candidates are empty and sections 4, 11, and summary.md name the new catalog (Rule 5)."""
        self.run_to_hash()
        late = os.path.join(self.cats, "late.lrcat")
        root = self.lib.replace("\\", "/") + "/"
        synth.make_catalog(late, [{"root": root, "root_relative": None,
                                   "folder": "photos/other/", "base": "IMG_0001"}])
        self.run_steps("report")
        cause = f"{late} (appeared since the catalogs scan)"
        self.assertEqual(self.section(3), [])
        self.assertEqual(self.only(4, path=self.twin)["kind"], "coverage_incomplete")
        self.assertIn(f"- {cause}", self.summary())
        self.assertEqual(self.only(11, kind="limiting_catalog", item=cause)["detail"], "")

    def test_keeper_deleted_after_hash_is_changed_since_scan_rule_13(self):
        """GIVEN a keeper file deleted after hashing,
        WHEN report runs,
        THEN safe candidates are empty and section 4 classifies its twin as changed_since_scan (Rule 13)."""
        self.run_to_hash()
        os.remove(self.keeper)
        self.run_steps("report")
        self.assertEqual(self.section(3), [])
        self.assertEqual(self.only(4, path=self.twin)["kind"], "changed_since_scan")

class ReadOnlyTests(E2eCase):
    def test_nothing_outside_the_base_changes_and_a_second_run_repeats_rules_14_15(self):
        """GIVEN a synthetic tree including -wal, -shm, and .lock files,
        WHEN the full Phase A workflow runs twice,
        THEN nothing outside base changes, base is not inventoried, and outputs repeat identically (Rules 14, 15)."""
        roots = [self.top]
        before = listing(roots, self.base)
        listed = [row[0] for row in before]
        for suffix in ("-wal", "-shm", ".lock"):  # left behind, so a change to them is seen
            self.assertIn(self.unclean + suffix, listed)
        self.run_everything()
        first = self.out_bytes()
        self.run_everything()
        second = self.out_bytes()
        self.assertEqual(listing(roots, self.base), before)
        for found in (first, second):  # the summary names its scans by id, and a second run takes new ids
            found["summary.md"] = re.sub(rb"scan \d+ of", b"scan N of", found["summary.md"])
        self.assertEqual(second, first)
        self.assertEqual(self.query("SELECT COUNT(*) FROM file WHERE path_norm LIKE '%/tool/%'"),
                         [(0,)])
        ids = [r[0] for r in self.query("SELECT id FROM scan WHERE kind = 'catalogs' ORDER BY id")]
        self.assertEqual(len(ids), 2)
        sql = ("SELECT source_path, role, status, size, mtime_ns, db_version, "
               "(SELECT COUNT(*) FROM record r WHERE r.catalog_id = c.id) "
               "FROM catalog c WHERE scan_id = ? ORDER BY source_path")
        self.assertEqual(self.query(sql, ids[0]), self.query(sql, ids[1]))


if __name__ == "__main__":
    unittest.main()

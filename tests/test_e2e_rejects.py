import hashlib
import os
import sqlite3
import unittest

import synth
from lrclean import paths
from test_e2e import PLACEHOLDER, E2eCase, listing, read_csv

SHOOT = "shoot-a"
SIDE_BYTES = 10
RAW_SIZES = {  # raws of `photos/shoot-a/`, one behaviour each, by base name
    "IMG_0001": 101, "IMG_0002": 102, "IMG_0003": 103, "IMG_0004": 104, "IMG_0005": 105,
    "IMG_0006": 106, "IMG_0007": 107, "IMG_0008": 108, "IMG_0010": 110,
    "IMG_0011": 111,
}

class RejectCheckEndToEndTests(E2eCase):
    """`catalogs` to `rejects` on one tree whose catalogs store their records as Lightroom does:
    one image row per file, `root_relative` None (the default "" adds a second path under the
    catalogs folder), a REAL pick, and the develop state of RC-18 (`hasDevelopAdjustments` NULL,
    `hasDevelopAdjustmentsEx` -1.0 for not edited, 1.0 for edited)."""

    def setUp(self):
        self.placeholders = set()  # normalised paths `attrs_of` reports as online-only
        super().setUp()
        self.archives = [os.path.join(self.top, "archive-one"), os.path.join(self.top, "archive-two")]
        for root in self.archives:
            os.makedirs(root)
        self.write_config({**self.config, "archive_roots": self.archives, "old_states": [self.old],
                           "excluded_catalogs": []})

    def build_tree(self):
        sizes = {f"{SHOOT}/{base}.ARW": b"r" * size for base, size in RAW_SIZES.items()}
        sizes[f"{SHOOT}/IMG_0001.xmp"] = b"x" * SIDE_BYTES
        for base, fill in (("IMG_0100", b"p"), ("IMG_0101", b"q")):
            sizes[f"pairs/{base}.ARW"] = fill * 120
            sizes[f"pairs/{base}.JPG"] = fill * 40
        synth.make_tree(self.photos, sizes)
        synth.make_tree(self.lib, {"elsewhere/IMG_0009.ARW": b"e" * 109})  # a raw outside the photo root
        os.makedirs(self.cats)
        self.live = os.path.join(self.cats, "live.lrcat")
        self.shoot_b = os.path.join(self.cats, "shoot-b.lrcat")
        self.old = os.path.join(self.cats, "live-copy.lrcat")
        root = self.lib.replace("\\", "/") + "/"

        def entry(folder, base, *, ext="ARW", pick=0.0, work=False, sidecars=""):
            return {"root": root, "root_relative": None, "folder": f"{folder}/", "base": base,
                    "ext": ext, "sidecars": sidecars, "pick": pick, "developed": None,
                    "developed_ex": 1.0 if work else -1.0}

        shoot = f"photos/{SHOOT}"
        synth.make_catalog(self.shoot, [
            entry(shoot, "IMG_0001", pick=-1.0, sidecars="xmp"),  # the `.xmp` is recorded here only
            entry(shoot, "IMG_0002", pick=-1.0), entry(shoot, "IMG_0003", pick=-1.0),
            entry(shoot, "IMG_0004", pick=-1.0, work=True),  # develop work in the catalog that rejects it
            *(entry(shoot, base, pick=-1.0) for base in ("IMG_0005", "IMG_0006", "IMG_0007",
                                                         "IMG_0008", "IMG_0010", "IMG_0011")),
            entry("elsewhere", "IMG_0009", pick=-1.0),
            *(entry("photos/pairs", base, ext=ext, pick=-1.0)
              for base in ("IMG_0100", "IMG_0101") for ext in ("ARW", "JPG")),
        ])
        synth.make_catalog(self.live, [  # the live catalog records the raws, and the JPEGs only as sidecars
            entry(shoot, "IMG_0001", pick=-1.0),
            entry(shoot, "IMG_0003", pick=0.0),  # kept in live
            *(entry("photos/pairs", base, pick=-1.0, sidecars="JPG") for base in ("IMG_0100", "IMG_0101")),
        ])
        synth.make_catalog(self.shoot_b, [entry(shoot, "IMG_0002", pick=0.0)])  # kept elsewhere
        synth.make_catalog(self.old, [entry("photos/pairs", "IMG_0100", work=True),  # an `old_states` copy
                                      entry(shoot, "IMG_0011", pick=1.0)])  # a pick of 1 only, no develop work

    def attrs_of(self, path, st):
        return PLACEHOLDER if paths.norm(path) in self.placeholders else 0

    def volume_of(self, path):
        return "vol-1" if os.path.normcase(path).startswith(os.path.normcase(self.archives[0])) else "vol-2"

    def backup_cli(self, *argv, **seams):
        self.aborted = []  # a clock that never moves and a recording abort: no stall can reach os._exit
        seams = {"volume_of": self.volume_of, "free_bytes": lambda path: 10 ** 12,
                 "clock": lambda: 1.0, "abort": self.aborted.append, **seams}
        return self.run_cli(*argv, **seams)

    def source(self, name):
        return os.path.join(self.photos, *name.split("/"))

    def dest(self, n, name):
        return os.path.join(self.archives[n - 1], *name.split("/"))

    def back_up(self):
        """catalogs, inventory, plan, then apply and verify on both roots, with the edits the cases need."""
        self.run_steps("catalogs", "inventory")
        self.assertEqual(self.backup_cli("backup-plan"), (0, ""))
        with open(self.source(f"{SHOOT}/IMG_0005.ARW"), "ab") as handle:  # edited after the plan
            handle.write(b"more")
        for n in (1, 2):
            manifest = self.out(f"backup-manifest-{n}.csv")
            self.assertEqual(self.backup_cli("backup-run", manifest, "--apply")[0], 6)  # the edited source
            if n == 2:
                with open(self.dest(2, f"{SHOOT}/IMG_0006.ARW"), "r+b") as handle:  # changed before the verify
                    handle.write(b"Z")
            self.assertEqual(self.backup_cli("backup-verify", manifest)[0], 6)  # no copy of the edited source

    def back_up_then_spoil(self):
        """Back up, then delete one source and make one source and one destination online-only."""
        self.back_up()
        os.remove(self.source(f"{SHOOT}/IMG_0007.ARW"))
        self.placeholders = {paths.norm(self.source(f"{SHOOT}/IMG_0008.ARW")),
                             paths.norm(self.dest(1, f"{SHOOT}/IMG_0010.ARW"))}

    def check_rejects(self):
        code, err = self.backup_cli("rejects")
        self.assertEqual((code, err), (0, ""))
        return {os.path.basename(r["path"]).upper(): r for r in read_csv(self.out("rejects.csv"))}

    def removal(self):
        return {os.path.basename(r["source"]).upper(): r for r in read_csv(self.out("reject-removal-list.csv"))}

    def test_each_verdict_arises_from_its_own_reject_rules_29_30(self):
        """GIVEN rejected files spanning kept, work, changed, missing, placeholder, outside_backup, old-state pick, and clean states,
        WHEN rejects runs,
        THEN each row receives its expected verdict and archive states (Rules 29, 30)."""
        self.back_up_then_spoil()
        found = self.check_rejects()
        verdicts = {name: row["verdict"] for name, row in found.items()}
        self.assertEqual(verdicts, {
            "IMG_0001.ARW": "on_list", "IMG_0002.ARW": "kept", "IMG_0003.ARW": "kept_in_live",
            "IMG_0004.ARW": "kept_for_work", "IMG_0005.ARW": "changed_since_backup",
            "IMG_0006.ARW": "no_archive_copy", "IMG_0007.ARW": "missing", "IMG_0008.ARW": "placeholder",
            "IMG_0009.ARW": "outside_backup", "IMG_0010.ARW": "no_archive_copy",
            "IMG_0011.ARW": "kept_for_work", "IMG_0100.ARW": "kept_for_work", "IMG_0100.JPG": "kept_for_work",
            "IMG_0101.ARW": "on_list", "IMG_0101.JPG": "on_list",
        })
        states = {name: (row["archive_1"], row["archive_2"]) for name, row in found.items()}
        self.assertEqual(states["IMG_0006.ARW"], ("ok", "no_archive_copy"))  # the changed destination
        self.assertEqual(states["IMG_0010.ARW"], ("no_archive_copy", "ok"))  # the placeholder destination
        self.assertEqual(found["IMG_0011.ARW"]["developed_in"], f"{self.old} (old_state: pick)")  # a pick of 1.0 alone
        self.assertEqual(states["IMG_0001.ARW"], ("ok", "ok"))
        self.assertEqual(states["IMG_0005.ARW"], ("changed_since_backup",) * 2)
        self.assertEqual(states["IMG_0009.ARW"], ("outside_backup",) * 2)

    def test_on_list_reject_carries_its_sidecar_and_both_destinations_rules_29_30(self):
        """GIVEN an on_list reject with a recorded .xmp sidecar and two verified archive copies,
        WHEN rejects runs,
        THEN reject-removal-list.csv includes the sidecar, byte counts, mtime_ns, and both archive destinations (Rules 29, 30)."""
        self.back_up_then_spoil()
        self.check_rejects()
        removal = self.removal()
        self.assertEqual(sorted(removal), ["IMG_0001.ARW", "IMG_0101.ARW"])
        row = removal["IMG_0001.ARW"]
        self.assertEqual(paths.norm(row["source"]), paths.norm(self.source(f"{SHOOT}/IMG_0001.ARW")))
        self.assertEqual([paths.norm(p) for p in row["sidecars"].split(";")],
                         [paths.norm(self.source(f"{SHOOT}/IMG_0001.xmp"))])
        self.assertEqual((row["bytes"], row["sidecar_bytes"]), (str(RAW_SIZES["IMG_0001"]), str(SIDE_BYTES)))
        self.assertEqual(row["mtime_ns"], str(os.stat(self.source(f"{SHOOT}/IMG_0001.ARW")).st_mtime_ns))
        for n in (1, 2):
            self.assertEqual(paths.norm(row[f"dest_{n}"]), paths.norm(self.dest(n, f"{SHOOT}/IMG_0001.ARW")))

    def test_pair_held_by_old_state_work_travels_together_and_a_clean_pair_has_one_row_rules_29_30_rc19_rc23(self):
        """GIVEN a RAW+JPEG pair with develop work in old_states and a clean rejected pair,
        WHEN rejects runs,
        THEN the held pair stays off the removal list together and the clean pair emits one raw row carrying the JPEG sidecar (Rules 29, 30, RC-19, RC-23)."""
        self.back_up()
        found = self.check_rejects()
        raw, jpeg = found["IMG_0100.ARW"], found["IMG_0100.JPG"]
        self.assertEqual(raw["developed_in"], f"{self.old} (old_state: develop)")
        self.assertEqual(jpeg["developed_in"], "")  # the JPEG has no work of its own, only the family hold
        self.assertIn(f"held by: {paths.norm(self.source('pairs/IMG_0100.ARW'))}",
                      paths.norm(jpeg["how_decided"]))
        clean, side = found["IMG_0101.ARW"], found["IMG_0101.JPG"]
        self.assertEqual((clean["verdict"], side["verdict"]), ("on_list", "on_list"))
        removal = self.removal()
        self.assertNotIn("IMG_0101.JPG", removal)  # travels in the raw's sidecars, never a row of its own
        self.assertNotIn("IMG_0100.ARW", removal)
        self.assertEqual([paths.norm(p) for p in removal["IMG_0101.ARW"]["sidecars"].split(";")],
                         [paths.norm(self.source("pairs/IMG_0101.JPG"))])

    def test_unreadable_shoot_catalog_in_a_second_run_lists_nothing_rule_5(self):
        """GIVEN a shoot catalog made unreadable before a second catalogs and rejects run,
        WHEN rejects runs,
        THEN every row becomes coverage_incomplete, the removal list is empty, and rejects-summary.md names the limiting catalog (Rule 5)."""
        self.back_up()
        self.assertEqual(self.check_rejects()["IMG_0001.ARW"]["verdict"], "on_list")
        synth.make_unreadable(self.shoot_b)
        self.run_steps("catalogs")
        found = self.check_rejects()
        self.assertEqual({row["verdict"] for row in found.values()}, {"coverage_incomplete"})
        self.assertEqual(self.removal(), {})
        with open(self.out("rejects-summary.md"), encoding="utf-8") as handle:
            lines = handle.read().splitlines()
        self.assertTrue([line for line in lines if line.startswith("- limiting:") and self.shoot_b in line], lines)

    def test_flag_set_after_the_catalogs_step_exits_4_until_catalogs_runs_again_rule_25(self):
        """GIVEN a live catalog modified after the catalogs scan,
        WHEN rejects runs,
        THEN it exits 4 leaving out/ unchanged until catalogs rescans and updates the verdict to kept_in_live (Rule 25)."""
        self.run_steps("catalogs")
        self.assertEqual(self.check_rejects()["IMG_0001.ARW"]["verdict"], "outside_backup")  # `out/` is not empty
        before = self.out_bytes()
        con = sqlite3.connect(self.live)
        try:
            with con:
                con.execute("UPDATE Adobe_images SET pick = 0.0 WHERE id_local = 1")  # IMG_0001: kept in live
        finally:
            con.close()
        st = os.stat(self.live)
        os.utime(self.live, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))
        code, err = self.backup_cli("rejects")
        self.assertEqual(code, 4)
        self.assertIn("run catalogs again: the live catalog changed since its scan", err)
        self.assertEqual(self.out_bytes(), before)
        self.run_steps("catalogs")
        self.assertEqual(self.check_rejects()["IMG_0001.ARW"]["verdict"], "kept_in_live")

    def test_library_catalogs_and_archives_are_unchanged_and_nothing_is_removed_rule_31_r17(self):
        """GIVEN a tree with rejects ready for removal,
        WHEN rejects runs,
        THEN library, catalog, and archive trees remain untouched and every removal source and destination still exists (Rule 31, R17)."""
        self.back_up_then_spoil()
        roots = [self.lib, self.cats, *self.archives]
        before = listing(roots, self.base)
        self.check_rejects()
        self.assertEqual(listing(roots, self.base), before)
        for row in self.removal().values():
            for column in ("source", "dest_1", "dest_2"):
                self.assertTrue(os.path.exists(row[column]), row[column])

SETTINGS_TEXT = "synthetic develop settings"
SETTINGS_DIGEST = hashlib.sha256(SETTINGS_TEXT.encode("utf-8")).hexdigest()
TWIN_BYTES = b"t" * 120

class RejectTwinLiftEndToEndTests(E2eCase):
    """Rule 26a on its own tree: a reject only the live catalog rejects, with develop work, and a
    byte-identical twin the shoot catalog and the live catalog record with the same `settings`. A second
    identical file nobody records sorts before the twin, so the lift must pass over it."""

    REJECT, TWIN, SPARE = "other/IMG_0002.ARW", "shoot-a/IMG_0001.ARW", "a-spare/IMG_0003.ARW"

    def setUp(self):
        super().setUp()
        self.archives = [os.path.join(self.top, "archive-one"), os.path.join(self.top, "archive-two")]
        for root in self.archives:
            os.makedirs(root)
        self.write_config({**self.config, "archive_roots": self.archives, "excluded_catalogs": []})

    def build_tree(self):
        synth.make_tree(self.photos, {
            self.REJECT: TWIN_BYTES, self.TWIN: TWIN_BYTES, self.SPARE: TWIN_BYTES,
            "shoot-a/IMG_0000.ARW": b"d" * 90,  # a recorded file of its own, ahead of the twin
        })
        os.makedirs(self.cats)
        root = self.lib.replace("\\", "/") + "/"

        def entry(path, pick=0.0, work=True):
            folder, name = path.rsplit("/", 1)
            return {"root": root, "root_relative": None, "folder": f"photos/{folder}/", "base": name[:-4],
                    "ext": "ARW", "sidecars": "", "pick": pick, "developed": None,
                    "developed_ex": 1.0 if work else -1.0, "settings": SETTINGS_TEXT if work else None}

        self.reject_entry = entry(self.REJECT, pick=-1.0)
        self.shoot_entries = [entry("shoot-a/IMG_0000.ARW", work=False), entry(self.TWIN)]
        synth.make_catalog(self.shoot, self.shoot_entries)
        synth.make_catalog(self.live, [entry(self.TWIN), self.reject_entry])

    def volume_of(self, path):
        return "vol-1" if os.path.normcase(path).startswith(os.path.normcase(self.archives[0])) else "vol-2"

    def backup_cli(self, *argv, **seams):
        self.aborted = []  # a clock that never moves and a recording abort: no stall can reach os._exit
        seams = {"volume_of": self.volume_of, "free_bytes": lambda path: 10 ** 12,
                 "clock": lambda: 1.0, "abort": self.aborted.append, **seams}
        return self.run_cli(*argv, **seams)

    def source(self, name):
        return os.path.join(self.photos, *name.split("/"))

    def run_chain(self):
        """catalogs, inventory, hash, backup-plan, then backup-run --apply and backup-verify on both roots."""
        self.run_to_hash()
        self.assertEqual(self.backup_cli("backup-plan"), (0, ""))
        for n in (1, 2):
            manifest = self.out(f"backup-manifest-{n}.csv")
            self.assertEqual(self.backup_cli("backup-run", manifest, "--apply")[0], 0)
            self.assertEqual(self.backup_cli("backup-verify", manifest)[0], 0)

    def reject_row(self):
        self.assertEqual(self.backup_cli("rejects"), (0, ""))
        rows = {paths.norm(r["path"]): r for r in read_csv(self.out("rejects.csv"))}
        self.assertEqual(list(rows), [paths.norm(self.source(self.REJECT))])
        return rows[paths.norm(self.source(self.REJECT))]

    def test_rule_26a_lifts_the_hold_on_a_reject_whose_twin_shares_its_settings(self):
        """GIVEN a live-rejected file with develop work and a byte-identical kept twin sharing identical settings,
        WHEN the full chain through rejects runs,
        THEN Rule 26a lifts the hold onto reject-removal-list.csv while leaving files untouched (Rule 26a, Rule 31)."""
        before = listing([self.lib, self.cats], self.base)
        self.run_chain()
        archives = listing(self.archives, "")
        row = self.reject_row()
        self.assertEqual((row["verdict"], row["twin_settings"]), ("on_list", SETTINGS_DIGEST))
        self.assertEqual(paths.norm(row["twin"]), paths.norm(self.source(self.TWIN)))
        removal = read_csv(self.out("reject-removal-list.csv"))
        self.assertEqual([(paths.norm(r["source"]), paths.norm(r["twin"])) for r in removal],
                         [(paths.norm(self.source(self.REJECT)), paths.norm(self.source(self.TWIN)))])
        with open(self.out("rejects-summary.md"), encoding="utf-8") as handle:
            self.assertIn("Rejects on the list whose develop hold rule 26a lifted: 1 files, "
                          f"{len(TWIN_BYTES)} bytes", handle.read())
        self.assertEqual(listing([self.lib, self.cats], self.base), before)  # rule 31, R17
        self.assertEqual(listing(self.archives, ""), archives)
        self.assertTrue(os.path.exists(self.source(self.REJECT)))

    def test_twin_changed_after_the_hash_keeps_the_reject_for_work_rule_26a_1(self):
        """GIVEN a kept twin modified after hashing,
        WHEN rejects runs,
        THEN the reject falls back to kept_for_work and the removal list is empty (Rule 26a.1)."""
        self.run_chain()
        with open(self.source(self.TWIN), "r+b") as handle:
            handle.write(b"Z")
        st = os.stat(self.source(self.TWIN))
        os.utime(self.source(self.TWIN), ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))
        row = self.reject_row()
        self.assertEqual((row["verdict"], row["twin"], row["twin_settings"]), ("kept_for_work", "", ""))
        self.assertEqual(read_csv(self.out("reject-removal-list.csv")), [])

    def test_a_shoot_catalog_that_rejects_it_too_keeps_the_reject_for_work_rule_26a_3(self):
        """GIVEN a shoot catalog that also rejects the file with develop work,
        WHEN the chain through rejects runs,
        THEN the reject stays kept_for_work with an empty removal list (Rule 26a.3)."""
        os.remove(self.shoot)
        synth.make_catalog(self.shoot, [*self.shoot_entries, self.reject_entry])
        self.run_chain()
        row = self.reject_row()
        self.assertEqual((row["verdict"], row["twin"], row["twin_settings"]), ("kept_for_work", "", ""))
        self.assertEqual(read_csv(self.out("reject-removal-list.csv")), [])


if __name__ == "__main__":
    unittest.main()

import hashlib
import json
import os
import re
import shutil
import tempfile
import unittest

import synth
from lrclean import paths
from mover_world import BATCH, World
from test_e2e import E2eCase, listing, read_csv

SECOND_BATCH_NOW = "2026-01-01T00:01:00Z"
SECOND_BATCH = "20260101T000100Z"
DIGEST = re.compile(r"\b[0-9a-f]{64}\b")

class MoverTreeCase(E2eCase):
    """What the two mover trees share: the real commands up to the verified backups, then `stage`, `undo` and
    `purge` through the World's seams, and listings. A subclass lays out its own tree in `setUp` and sets
    `list_path`."""

    def attrs_of(self, path, st):
        return self.world.attrs_of(path, st)

    def backup_cli(self, *argv, **seams):
        self.aborted = []  # a clock that never moves and a recording abort: no stall can reach os._exit
        seams = {"volume_of": self.world.volume_of, "free_bytes": self.world.free_bytes,
                 "clock": lambda: 1.0, "abort": self.aborted.append, **seams}
        return self.run_cli(*argv, **seams)

    def archived(self):
        """The real commands, `catalogs` to `backup-verify`: every file backed up and verified on both roots."""
        self.run_steps("catalogs", "inventory", "hash")
        self.assertEqual(self.backup_cli("backup-plan"), (0, ""))
        for n in (1, 2):
            manifest = self.out(f"backup-manifest-{n}.csv")
            self.assertEqual(self.backup_cli("backup-run", manifest, "--apply"), (0, ""))
            self.assertEqual(self.backup_cli("backup-verify", manifest), (0, ""))

    def approval(self):
        with open(self.list_path, "rb") as handle:
            return hashlib.sha256(handle.read()).hexdigest()

    def stage(self, approval=None, *flags):
        return self.world.main("stage", self.list_path, "--approved-sha256", approval or self.approval(), *flags)

    def files(self, *roots):
        found = listing(["\\\\?\\" + root for root in roots if os.path.isdir(root)], None)  # exact names
        return {paths.norm(path): rest for path, *rest in found if rest[-1]}  # files only: a folder has no digest

    def tree(self):
        return self.files(self.photos, self.cats, self.backup, self.staging, *self.archives)

    def outside(self):
        return self.files(self.cats, self.backup, *self.archives)

    def purge_with_approval(self, batch):
        """The dry run names the purge set's digest (the one 64-digit token it prints); `--apply` approves it."""
        code, out, err = self.world.main("purge", batch)
        self.assertEqual((code, err), (0, ""))
        digests = DIGEST.findall(out)
        self.assertEqual(len(digests), 1, out)
        return self.world.main("purge", batch, "--apply", "--approved-sha256", digests[0])[0]

    def journal(self, batch):
        path = os.path.join(self.base, "work", "journal", f"mover-{batch}.jsonl")
        with open(path, encoding="utf-8") as handle:
            lines = [json.loads(line) for line in handle]
        for line in lines:  # the journal's spelling of a path is not the one `os.walk` gives
            line.update({key: paths.norm(line[key]) for key in ("original", "staged") if key in line})
        return lines

    def kinds(self, lines, op):
        """The `kind` of each file's `begin` of `op`; every line that carries a `kind` agrees with it."""
        found = {line["original"]: line["kind"] for line in lines if line["event"] == "begin" and line["op"] == op}
        for line in lines:
            if "kind" in line and line["event"] in ("begin", "end") and line["op"] == op:
                self.assertEqual(line["kind"], found[line["original"]], line)
        return found

class MoverEndToEndTests(MoverTreeCase):
    """B2 on its own tree: the real commands from `catalogs` to `rejects`, then `stage`, `undo`, `stage` and
    `purge` through the World's seams. Three raws are rejected (one with an `.xmp`); a JPEG sits next to
    one of them and no catalog records it, one raw is kept, and a backup root holds one other file."""

    def setUp(self):  # no `super().setUp()`: the World lays out this tree
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.top = tmp.name
        self.world = World(self.top)
        self.base, self.photos, self.archives = self.world.base, self.world.photo_root, self.world.archive_roots
        self.cats = os.path.join(self.top, "cats")
        self.backup = os.path.join(self.top, "backup")
        synth.make_tree(self.backup, {"2024/IMG_0900.ARW": b"o" * 90})
        self.live, self.shoot = os.path.join(self.cats, "live.lrcat"), os.path.join(self.cats, "shoot-a.lrcat")
        self.staging = os.path.join(self.base, "work", "staging")
        self.raws = [self.world.path(rel) for rel in ("shoot-a/IMG_0001.ARW", "shoot-a/IMG_0002.ARW",
                                                     "other/IMG_0004.ARW")]
        self.sidecar = self.world.path("shoot-a/IMG_0001.xmp")
        self.jpeg = self.world.path("shoot-a/IMG_0002.JPG")
        self.kept = self.world.path("shoot-a/IMG_0003.ARW")
        for number, (rel, data) in enumerate({
                "shoot-a/IMG_0001.ARW": b"1" * 101, "shoot-a/IMG_0001.xmp": b"x" * 10,
                "shoot-a/IMG_0002.ARW": b"2" * 102, "shoot-a/IMG_0002.JPG": b"j" * 40,
                "shoot-a/IMG_0003.ARW": b"3" * 103, "other/IMG_0004.ARW": b"4" * 104}.items(), start=1):
            self.world.add(rel, data, 1_700_000_000_000_000_000 + number * 1_000_000_000)
        os.makedirs(self.cats)
        root = self.photos.replace("\\", "/") + "/"

        def entry(folder, base, *, ext="ARW", pick=-1.0, sidecars=""):
            return {"root": root, "root_relative": None, "folder": f"{folder}/", "base": base, "ext": ext,
                    "sidecars": sidecars, "pick": pick, "developed": None, "developed_ex": -1.0}

        self.entry = entry
        self.recorded = recorded = [entry("shoot-a", "IMG_0001", sidecars="xmp"), entry("shoot-a", "IMG_0002"),
                    entry("shoot-a", "IMG_0003", pick=0.0), entry("other", "IMG_0004")]
        synth.make_catalog(self.shoot, recorded)
        synth.make_catalog(self.live, recorded)
        self.write_config({
            "library_roots": [self.photos], "backup_roots": [self.backup], "catalog_roots": [self.cats],
            "photo_root": self.photos, "group_depth": 1, "exclude": [], "live_catalog": self.live,
            "old_states": [], "excluded_catalogs": [], "archive_roots": self.archives})
        self.list_path = self.out("reject-removal-list.csv")

    def check_rejects(self):
        """The real commands, `catalogs` to `rejects`, with every file backed up and verified on both roots."""
        self.archived()
        self.assertEqual(self.backup_cli("rejects"), (0, ""))

    def add_exact(self, files, rejected):
        """Write photos under exact names, which only the extended prefix can make, and record `rejected` in both
        catalogs as rejects; `rejected` holds (folder, base, ext)."""
        self.addCleanup(shutil.rmtree, "\\\\?\\" + self.top)  # the plain removal cannot open such a name
        synth.make_tree("\\\\?\\" + self.photos, files)
        for catalog in (self.shoot, self.live):
            os.remove(catalog)
            synth.make_catalog(catalog, [*self.recorded, *(self.entry(folder, base, ext=ext)
                                                           for folder, base, ext in rejected)])

    def test_literal_photo_endings_survive_the_whole_backup_and_mover_chain(self):
        """GIVEN rejects whose folder and file names end in a dot or a space, beside photos under the plain names
        WHEN backup, stage, undo, stage and purge run end-to-end
        THEN each reject is copied, moved, restored and deleted under its exact name, no neighbour and no archive copy
        changes, and no staged folder is left (Rules 4, 16, 38 and 41, #32)."""
        rejects = ("other./IMG_0171.ARW.", "other./IMG_0172.ARW ")
        neighbours = ("other./IMG_0171.ARW", "other./IMG_0172.ARW", "other/IMG_0171.ARW")
        self.add_exact({rel: b"%d" % n * (170 + n) for n, rel in enumerate((*rejects, *neighbours), start=1)},
                       [("other.", "IMG_0171", "ARW."), ("other.", "IMG_0172", "ARW ")])
        self.check_rejects()
        listed = {paths.norm(self.world.path(rel)) for rel in rejects}
        rows = read_csv(self.list_path)
        self.assertEqual({paths.norm(row["source"]) for row in rows}, listed | {paths.norm(p) for p in self.raws})
        before = self.tree()
        for rel in (*rejects, *neighbours):
            here = before[paths.norm(self.world.path(rel))]
            for root in self.archives:
                self.assertEqual(before[paths.norm(os.path.join(root, *rel.split("/")))], here, rel)
        self.assertEqual(self.stage(None, "--apply")[0], 0)
        staged = {line["original"]: line["staged"] for line in self.journal(BATCH) if line["event"] == "begin"}
        self.assertLess(listed, set(staged))
        self.assertEqual(self.tree(), {**{p: v for p, v in before.items() if p not in staged},
                                       **{staged[p]: before[p] for p in staged}})
        self.assertEqual(self.world.main("undo", BATCH, "--apply")[0], 0)
        self.assertEqual(self.tree(), before)
        self.world.now = lambda: SECOND_BATCH_NOW
        self.assertEqual(self.stage(None, "--apply")[0], 0)
        self.assertEqual(self.purge_with_approval(SECOND_BATCH), 0)
        self.assertEqual(self.tree(), {p: v for p, v in before.items() if p not in staged})
        self.assertEqual(os.listdir(os.path.join(self.staging, SECOND_BATCH)), [])

    def test_rule29_a_sidecar_with_an_odd_name_holds_its_photo_until_it_is_renamed(self):
        """GIVEN a reject whose recorded sidecar gets a name that ends in a space or a dot on the disk
        WHEN the real commands run up to `rejects`, and again after the sidecar has its plain name back
        THEN the photo is held as sidecar_name and named with that file, then is listed with its sidecar: it must
        not leave the disk without the file that holds its edits (Rule 29)."""
        plain = "\\\\?\\" + self.sidecar
        self.addCleanup(shutil.rmtree, "\\\\?\\" + self.top)  # the plain removal cannot open such a name

        def row():
            self.check_rejects()
            verdict = {paths.norm(r["path"]): r for r in read_csv(self.out("rejects.csv"))}[paths.norm(self.raws[0])]
            listed = {paths.norm(r["source"]): r["sidecars"] for r in read_csv(self.list_path)}
            return verdict, listed.get(paths.norm(self.raws[0]))

        for end in (" ", "."):
            with self.subTest(end=end):
                os.rename(plain, plain + end)
                verdict, listed = row()
                self.assertEqual((verdict["verdict"], listed), ("sidecar_name", None))
                self.assertIn(f"held by: {self.sidecar}{end}", verdict["how_decided"])
                os.rename(plain + end, plain)
                verdict, listed = row()
                self.assertEqual((verdict["verdict"], paths.norm(listed)), ("on_list", paths.norm(self.sidecar)))

    def test_a_failed_literal_archive_name_yields_no_archive_evidence_for_that_photo(self):
        """GIVEN an archive drive that refuses the name of a folder ending in a space
        WHEN backup-run, backup-verify and rejects run
        THEN backup-run names the file and the cause and copies the rest, and the photo stays off the removal list
        while the others are on it, because it has no copy on that drive (Rules 23 and 29, #32)."""
        self.add_exact({"other /IMG_0173.ARW": b"7" * 173}, [("other ", "IMG_0173", "ARW")])
        photo = self.world.path("other /IMG_0173.ARW")
        dest = os.path.join(self.archives[0], "other ", "IMG_0173.ARW")

        def rename(source, target):
            if paths.norm(target) == paths.norm(dest):
                raise OSError(22, "the drive refuses this name")
            os.rename(source, target)
        self.run_steps("catalogs", "inventory", "hash")
        self.assertEqual(self.backup_cli("backup-plan"), (0, ""))
        first, second = (self.out(f"backup-manifest-{n}.csv") for n in (1, 2))
        code, err = self.backup_cli("backup-run", first, "--apply", rename=rename)
        self.assertEqual(code, 6)
        self.assertIn(repr(photo), err)
        self.assertIn("the drive refuses this name", err)
        self.assertEqual(self.backup_cli("backup-verify", first)[0], 6)
        self.assertEqual(self.backup_cli("backup-run", second, "--apply"), (0, ""))
        self.assertEqual(self.backup_cli("backup-verify", second), (0, ""))
        copied = [{path.removeprefix(paths.norm(root)) for path in self.files(root)} for root in self.archives]
        self.assertEqual(copied[1] - copied[0], {"/other /img_0173.arw"})
        self.assertEqual(copied[0] - copied[1], set())  # no part file either
        self.assertEqual(self.backup_cli("rejects"), (0, ""))
        self.assertEqual({paths.norm(row["source"]) for row in read_csv(self.list_path)},
                         {paths.norm(p) for p in self.raws})

    def test_a_list_edited_by_one_byte_is_exit_2_with_the_old_approval_rule_32(self):
        """GIVEN a verified reject-removal-list.csv edited by one byte after approval
        WHEN stage --apply runs with the old SHA-256
        THEN it exits 2 and leaves the tree unchanged (Rule 32)."""
        self.check_rejects()
        approved, before = self.approval(), self.tree()
        with open(self.list_path, "rb") as handle:
            original = handle.read()
        edited = original.replace(b",101,", b",102,", 1)  # still a list that reads: the size of one raw, one digit off
        self.assertEqual(sum(a != b for a, b in zip(original, edited)), 1)
        with open(self.list_path, "wb") as handle:
            handle.write(edited)
        self.assertEqual(self.stage(approved, "--apply")[0], 2)
        self.assertEqual(self.tree(), before)

    def test_rc104_an_older_list_over_the_one_rejects_wrote_is_exit_4_and_the_real_one_stages(self):
        """GIVEN an older list copied over reject-removal-list.csv whose SHA-256 differs from rejects-summary.md
        WHEN stage --apply runs
        THEN it exits 4 and restoring the real list succeeds (RC-104)."""
        self.check_rejects()
        real = self.approval()
        with open(self.out("rejects-summary.md"), encoding="utf-8") as handle:
            self.assertIn(f"- SHA-256: {real}\n", handle.read())  # the line the real reject check writes
        with open(self.list_path, "rb") as handle:
            data = handle.read()
        older = data.replace(b",101,", b",102,", 1)  # an edited copy stands for an older list
        with open(self.list_path, "wb") as handle:
            handle.write(older)
        before = self.tree()
        self.assertEqual(self.stage(hashlib.sha256(older).hexdigest(), "--apply")[0], 4)
        self.assertEqual(self.tree(), before)
        with open(self.list_path, "wb") as handle:
            handle.write(data)
        self.assertEqual(self.stage()[0], 0)

    def test_a_catalogs_scan_after_rejects_is_exit_4_rule_34(self):
        """GIVEN a fresh catalogs scan run after rejects
        WHEN stage --apply runs against the older rejects summary
        THEN it exits 4 and leaves the tree unchanged (Rule 34)."""
        self.check_rejects()
        before = self.tree()
        self.assertEqual(self.stage()[0], 0)  # the real list and summary pass
        self.run_steps("catalogs")
        code, _out, err = self.stage(None, "--apply")
        self.assertEqual(code, 4, err)
        self.assertEqual(self.tree(), before)

    def test_stage_undo_stage_purge_move_exactly_the_listed_files_rules_37_to_41(self):
        """GIVEN verified rejected raws and sidecar
        WHEN stage, undo, stage, and purge run end-to-end
        THEN only listed files move, undo restores byte-for-byte, and journals bracket each file (Rules 37-41)."""
        self.check_rejects()
        listed = [paths.norm(p) for p in (*self.raws, self.sidecar)]
        before = self.tree()
        self.assertEqual(self.stage()[0], 0)  # a dry run
        self.assertEqual(self.tree(), before)
        self.assertEqual(self.stage(None, "--apply")[0], 0)
        first = self.journal(BATCH)
        self.assertEqual(self.kinds(first, "stage"), {**dict.fromkeys(listed[:3], "reject"), listed[3]: "sidecar"})
        staged = {line["original"]: line["staged"] for line in first if line["event"] == "begin"}
        self.assertEqual(sorted(staged), sorted(listed))
        self.assertEqual(self.tree(), {**{p: v for p, v in before.items() if p not in listed},
                                       **{staged[p]: before[p] for p in listed}})
        self.assertEqual(self.world.main("undo", BATCH, "--apply")[0], 0)
        self.assertEqual(self.tree(), before)  # listing and contents equal
        undone = self.journal(BATCH)
        self.assertEqual(self.kinds(undone, "restore"), self.kinds(first, "stage"))
        self.world.now = lambda: SECOND_BATCH_NOW
        self.assertEqual(self.stage(None, "--apply")[0], 0)
        again = self.journal(SECOND_BATCH)
        staged_again = {line["original"]: line["staged"] for line in again if line["event"] == "begin"}
        self.assertNotEqual(staged_again, staged)  # a new batch folder
        self.assertEqual(set(staged_again), set(listed))
        staged_files = self.tree()
        self.assertEqual(self.purge_with_approval(SECOND_BATCH), 0)
        self.assertEqual(self.tree(), {p: v for p, v in staged_files.items() if p not in staged_again.values()})
        purged = self.journal(SECOND_BATCH)
        self.assertEqual(self.kinds(purged, "purge"), self.kinds(first, "stage"))
        self.assert_each_file_begins_before_it_ends(first, "stage", "staged", listed)
        self.assert_each_file_begins_before_it_ends(undone, "restore", "restored", listed)
        self.assert_each_file_begins_before_it_ends(purged, "purge", "purged", listed)
        self.assert_family_on_each_rows_first_begin(first)
        self.assert_family_on_each_rows_first_begin(again)

    def assert_each_file_begins_before_it_ends(self, lines, op, state, listed):
        for path in listed:
            marks = [(i, line["event"]) for i, line in enumerate(lines)
                     if line.get("original") == path and line["event"] in ("begin", "end")
                     and (line["op"] == op if line["event"] == "begin" else line["state"] == state)]
            self.assertEqual([event for _i, event in marks], ["begin", "end"], (op, path))

    def assert_family_on_each_rows_first_begin(self, lines):
        begins = [line for line in lines if line["event"] == "begin" and line["op"] == "stage"]
        for row in {line["row"] for line in begins}:
            mine = [line for line in begins if line["row"] == row]
            self.assertEqual(mine[0].get("family"), len(mine))  # the number of files the row renames
            self.assertTrue(all("family" not in line for line in mine[1:]), row)

    def test_a_jpeg_beside_a_listed_raw_and_not_on_the_list_is_untouched_rule_45(self):
        """GIVEN an unrecorded JPEG beside a rejected raw and a kept raw
        WHEN stage --apply and purge --apply run
        THEN both unlisted files remain untouched (Rule 45)."""
        self.check_rejects()
        rows = read_csv(self.list_path)
        self.assertEqual(sorted(paths.norm(row["source"]) for row in rows), sorted(paths.norm(p) for p in self.raws))
        self.assertNotIn(paths.norm(self.jpeg), [paths.norm(p) for row in rows for p in row["sidecars"].split(";")])
        unlisted = [paths.norm(p) for p in (self.jpeg, self.kept)]
        before = {p: self.tree().get(p) for p in unlisted}
        self.assertNotIn(None, before.values())
        self.assertEqual(self.stage(None, "--apply")[0], 0)
        self.assertEqual({p: self.tree().get(p) for p in unlisted}, before)
        self.assertEqual(self.purge_with_approval(BATCH), 0)
        self.assertEqual({p: self.tree().get(p) for p in unlisted}, before)

    def test_catalogs_archives_and_backup_roots_are_unchanged_by_stage_undo_and_purge_h2_r11(self):
        """GIVEN populated catalog, backup, and archive roots
        WHEN stage, undo, stage, and purge run
        THEN every file outside photo_root and staging stays unchanged (Rule 11)."""
        self.check_rejects()
        before = self.outside()
        for root in (self.cats, self.backup, *self.archives):  # each root holds something to keep unchanged
            self.assertTrue([p for p in before if p.startswith(paths.norm(root) + "/")], root)
        self.assertEqual(self.stage(None, "--apply")[0], 0)
        self.assertEqual(self.outside(), before)
        self.assertEqual(self.world.main("undo", BATCH, "--apply")[0], 0)
        self.assertEqual(self.outside(), before)
        self.world.now = lambda: SECOND_BATCH_NOW
        self.assertEqual(self.stage(None, "--apply")[0], 0)
        self.assertEqual(self.purge_with_approval(SECOND_BATCH), 0)
        self.assertEqual(self.outside(), before)

class CopiesEndToEndTests(MoverTreeCase):
    """D1 on its own tree: a live and a shoot catalog; two identical raws of which the live catalog records one
    (the other is a class (a) copy); a raw that only the shoot catalog records, and rejects, with an unrecorded
    identical copy (class (b)(ii)); a backup root; two archive roots."""

    def setUp(self):  # no `super().setUp()`: the World lays out this tree
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.top = tmp.name
        self.world = World(self.top)
        self.base, self.photos, self.archives = self.world.base, self.world.photo_root, self.world.archive_roots
        self.cats = os.path.join(self.top, "cats")
        self.backup = os.path.join(self.top, "backup")
        self.staging = os.path.join(self.base, "work", "staging")
        synth.make_tree(self.backup, {"2024/IMG_0900.ARW": b"o" * 90})
        self.live, self.shoot = os.path.join(self.cats, "live.lrcat"), os.path.join(self.cats, "shoot-a.lrcat")
        self.keeper, self.copy_a, self.rejected, self.copy_b = (
            self.world.add(rel, data, 1_700_000_000_000_000_000 + number * 1_000_000_000)
            for number, (rel, data) in enumerate((("shoot-a/IMG_0001.ARW", b"1" * 101),
                                                  ("other/IMG_0001.ARW", b"1" * 101),
                                                  ("shoot-a/IMG_0002.ARW", b"2" * 102),
                                                  ("other/IMG_0002.ARW", b"2" * 102)), start=1))
        os.makedirs(self.cats)
        root = self.photos.replace("\\", "/") + "/"

        def entry(base, pick):
            return {"root": root, "root_relative": None, "folder": "shoot-a/", "base": base, "ext": "ARW",
                    "sidecars": "", "pick": pick, "developed": None, "developed_ex": -1.0}

        synth.make_catalog(self.live, [entry("IMG_0001", 0.0)])
        synth.make_catalog(self.shoot, [entry("IMG_0001", 0.0), entry("IMG_0002", -1.0)])
        self.write_config({
            "library_roots": [self.photos], "backup_roots": [self.backup], "catalog_roots": [self.cats],
            "photo_root": self.photos, "group_depth": 1, "exclude": [], "live_catalog": self.live,
            "old_states": [], "excluded_catalogs": [], "archive_roots": self.archives})
        self.list_path = self.out("copy-removal-list.csv")

    def check_copies(self):
        self.archived()
        self.assertEqual(self.backup_cli("copies"), (0, ""))

    def test_the_list_holds_one_class_a_and_one_class_b_row_rules_46_to_49(self):
        """GIVEN one class (a) unrecorded twin of a live keeper and one class (b) unrecorded twin of a shoot reject
        WHEN copies runs
        THEN copy-removal-list.csv holds both rows and matches summary SHA-256 (Rules 46-49)."""
        self.check_copies()
        self.assertIn("2 rows", self.stdout)
        self.assertEqual({paths.norm(row["source"]): paths.norm(row["twin"]) if row["twin"] else ""
                          for row in read_csv(self.list_path)},
                         {paths.norm(self.copy_a): paths.norm(self.keeper), paths.norm(self.copy_b): ""})
        with open(self.out("copies-summary.md"), encoding="utf-8") as handle:
            self.assertIn(f"- SHA-256: {self.approval()}\n", handle.read())

    def test_stage_undo_stage_purge_remove_the_two_copies_and_leave_the_twin_and_the_catalogs_rules_50_to_53(self):
        """GIVEN class (a) and (b) copies on copy-removal-list.csv
        WHEN stage, undo, stage, and purge run
        THEN only the two copies leave, keeper and rejected twin stay, and catalogs stay untouched (Rules 50-53)."""
        self.check_copies()
        listed = [paths.norm(self.copy_a), paths.norm(self.copy_b)]
        before, catalogs = self.tree(), self.files(self.cats)
        self.assertEqual(self.stage()[0], 0)  # a dry run
        self.assertEqual(self.tree(), before)
        self.assertEqual(self.stage(None, "--apply")[0], 0)
        first = self.journal(BATCH)
        self.assertEqual(self.kinds(first, "stage"), dict.fromkeys(listed, "copy"))
        staged = {line["original"]: line["staged"] for line in first if line["event"] == "begin"}
        self.assertEqual(self.tree(), {**{p: v for p, v in before.items() if p not in listed},
                                       **{staged[p]: before[p] for p in listed}})
        self.assertEqual(self.world.main("undo", BATCH, "--apply")[0], 0)
        self.assertEqual(self.tree(), before)  # listing and contents equal
        self.world.now = lambda: SECOND_BATCH_NOW
        self.assertEqual(self.stage(None, "--apply")[0], 0)
        staged_again = {line["staged"] for line in self.journal(SECOND_BATCH)
                        if line["event"] == "begin" and line["op"] == "stage"}
        staged_files = self.tree()
        self.assertEqual(self.purge_with_approval(SECOND_BATCH), 0)
        after = self.tree()
        self.assertEqual(after, {p: v for p, v in staged_files.items() if p not in staged_again})
        for path in (self.keeper, self.rejected):
            self.assertIn(paths.norm(path), after)
        for path in listed:
            self.assertNotIn(path, after)
        for name in (f"stage-{SECOND_BATCH}.csv", f"purge-{SECOND_BATCH}.csv"):
            self.assertEqual({row["kind"] for row in read_csv(self.out(name))}, {"copy"}, name)
        self.assertEqual(self.files(self.cats), catalogs)  # no catalog's size, time or bytes changed


if __name__ == "__main__":
    unittest.main()

import os
import unittest

import synth
from lrclean import backup
from test_e2e import E2eCase, listing, read_csv

SELECTED_FILES = (
    "shoot-a/IMG_0001.ARW", "shoot-a/IMG_0002.ARW", "shoot-a/IMG_0001.xmp", "shoot-a/notes.txt",
    "other/IMG_0001.ARW", "pairs/IMG_0100.ARW", "pairs/IMG_0100.JPG", "links/IMG_0002-link.ARW",
    "nonraw/IMG_0500.JPG", "mobile/Mobile Downloads.lrdata/IMG_0400.JPG",
)  # every file of every folder that holds a photo or video, the storage container included
STAMP = 1_650_000_000_000_000_000

class BackupEndToEndTests(E2eCase):
    def setUp(self):
        super().setUp()
        synth.make_tree(self.photos, {
            "shoot-a/IMG_0001.xmp": b"x" * 10, "shoot-a/notes.txt": b"n" * 12,
            "nonraw/IMG_0500.JPG": b"j" * 20,  # a folder with only a photo: selected
        })
        for here, _, names in os.walk(self.photos):
            for name in names:
                os.utime(os.path.join(here, name), ns=(STAMP, STAMP))
        self.archives = [os.path.join(self.top, "archive-one"), os.path.join(self.top, "archive-two")]
        for root in self.archives:
            os.makedirs(root)
        self.write_config({**self.config, "archive_roots": self.archives})
        self.writes = []  # every part file the engine opens for writing
        self.roots = [self.lib, self.cats, self.backup]  # what must never change, the base apart

    def volume_of(self, path):
        return "vol-1" if os.path.normcase(path).startswith(os.path.normcase(self.archives[0])) else "vol-2"

    def part_writer(self, path):
        self.writes.append(path)
        return backup.open_part(path)

    def backup_cli(self, *argv, **seams):
        self.aborted = []  # a clock that never moves and a recording abort: no stall can reach os._exit
        seams = {"volume_of": self.volume_of, "free_bytes": lambda path: 10 ** 12,
                 "writer": self.part_writer, "clock": lambda: 1.0, "abort": self.aborted.append, **seams}
        return self.run_cli(*argv, **seams)

    def manifest(self, n):
        return self.out(f"backup-manifest-{n}.csv")

    def plan(self):
        self.run_steps("catalogs", "inventory")
        self.assertEqual(self.backup_cli("backup-plan"), (0, ""))

    def apply(self, n, *extra):
        code = self.backup_cli("backup-run", self.manifest(n), "--apply", *extra)[0]
        rows = [line.split(" ", 2) for line in self.stdout.splitlines() if line[:1].isdigit()]
        return code, {dest: state for _, state, dest in rows}

    def archive_files(self, root):
        return sorted(os.path.relpath(os.path.join(here, name), root).replace(os.sep, "/")
                      for here, _, names in os.walk(root) for name in names)

    def test_whole_run_leaves_the_library_unchanged_and_copies_every_selected_file_rule_17(self):
        """GIVEN a synthetic library with raw, sidecar, JPEG, hard-link, container, and placeholder files,
        WHEN backup-plan, backup-run --apply, and backup-verify run on both archives,
        THEN selected files copy byte-for-byte with mtime preserved and library/catalogs stay unchanged (Rule 17)."""
        before = listing(self.roots, self.base)
        self.plan()
        for n in (1, 2):
            self.assertEqual(self.backup_cli("backup-run", self.manifest(n))[0], 0)
            self.assertEqual(self.apply(n)[0], 0)
            self.assertEqual(self.backup_cli("backup-verify", self.manifest(n))[0], 0)
            states = {r["state"] for r in read_csv(self.out(f"backup-verified-{n}.csv"))}
            self.assertEqual(states, {"identical", "skipped_placeholder"})
        self.assertEqual(listing(self.roots, self.base), before)
        for root in self.archives:
            self.assertEqual(self.archive_files(root), sorted(SELECTED_FILES))
            for name in SELECTED_FILES:
                source, copy = os.path.join(self.photos, name), os.path.join(root, name)
                with open(source, "rb") as a, open(copy, "rb") as b:
                    self.assertEqual(a.read(), b.read(), name)
                self.assertEqual(os.stat(copy).st_mtime_ns, os.stat(source).st_mtime_ns, name)
        self.assertFalse(os.path.exists(os.path.join(self.archives[0], "misc")))  # the placeholder

    def test_second_apply_copies_nothing_and_a_changed_destination_is_a_conflict_rules_18_21_23(self):
        """GIVEN completed archive backups,
        WHEN backup-run --apply repeats and then one destination byte is altered,
        THEN the repeat copies nothing and subsequent verify and apply report conflict without overwriting (Rules 18, 21, 23)."""
        self.plan()
        self.assertEqual(self.apply(1)[0], 0)
        copied = len(self.writes)
        self.assertEqual(copied, len(SELECTED_FILES))
        code, states = self.apply(1)
        self.assertEqual(code, 0)
        self.assertEqual(len(self.writes), copied)  # nothing copied again
        self.assertLessEqual(set(states.values()),
                             {"verified", "already_there", "skipped_placeholder"})
        target = os.path.join(self.archives[0], "pairs", "IMG_0100.ARW")
        with open(target, "r+b") as handle:
            handle.write(b"Z")
        with open(target, "rb") as handle:
            damaged = handle.read()
        self.assertEqual(self.backup_cli("backup-verify", self.manifest(1))[0], 6)
        different = [r["dest"] for r in read_csv(self.out("backup-verified-1.csv"))
                     if r["state"] == "different"]
        self.assertEqual(different, [target])
        code, states = self.apply(1)
        self.assertEqual(code, 6)
        self.assertEqual(states[target], "conflict")
        self.assertEqual(len(self.writes), copied)
        with open(target, "rb") as handle:
            self.assertEqual(handle.read(), damaged)

    def test_dry_run_and_plan_copy_nothing_rule_8(self):
        """GIVEN an inventoried library,
        WHEN backup-plan and dry-run backup-run execute,
        THEN no archive files, journals, or library modifications occur (Rule 8)."""
        before = listing(self.roots, self.base)
        self.run_steps("catalogs", "inventory")
        self.assertEqual(listing(self.archives, ""), [])
        self.assertEqual(self.backup_cli("backup-plan"), (0, ""))
        self.assertEqual(listing(self.archives, ""), [])
        base_before = listing([self.base], "")
        self.assertEqual(self.backup_cli("backup-run", self.manifest(1))[0], 0)
        verdicts = {line.split(" ", 2)[1] for line in self.stdout.splitlines()}
        self.assertEqual(verdicts, {"copy", "skip_placeholder"})
        self.assertEqual(listing(self.archives, ""), [])
        self.assertEqual(listing([self.base], ""), base_before)  # no journal folder either
        self.assertFalse(os.path.exists(os.path.join(self.base, "work", "journal")))
        self.assertEqual(self.writes, [])
        self.assertEqual(listing(self.roots, self.base), before)

    def test_source_edited_after_the_plan_is_changed_and_has_no_destination_rule_21(self):
        """GIVEN a source file modified after backup-plan,
        WHEN backup-run --apply executes,
        THEN it exits 6, marks that file changed without copying it, and verifies remaining files (Rule 21)."""
        self.plan()
        edited = os.path.join(self.photos, "other", "IMG_0001.ARW")
        with open(edited, "ab") as handle:
            handle.write(b"more")
        code, states = self.apply(1)
        self.assertEqual(code, 6)
        dest = os.path.join(self.archives[0], "other", "IMG_0001.ARW")
        self.assertEqual(states[dest], "changed")
        self.assertFalse(os.path.exists(dest))
        self.assertEqual({s for d, s in states.items() if d != dest} - {"verified", "skipped_placeholder"},
                         set())

    def test_source_edited_and_planned_again_is_a_conflict_not_verified_rule_21(self):
        """GIVEN a source file edited and replanned over an existing archive copy,
        WHEN dry-run, --apply, and backup-verify run,
        THEN dry-run shows dest_exists, --apply exits 6 with conflict preserving the archive file, and verify exits 6 (Rule 21)."""
        self.plan()
        self.assertEqual(self.apply(1)[0], 0)
        edited = os.path.join(self.photos, "shoot-a", "notes.txt")
        with open(edited, "wb") as handle:
            handle.write(b"edited, and longer")
        os.utime(edited, ns=(STAMP + 5_000_000_000, STAMP + 5_000_000_000))
        self.assertEqual(self.backup_cli("backup-plan"), (0, ""))  # as a person must after a `changed` row
        dest = os.path.join(self.archives[0], "shoot-a", "notes.txt")
        with open(dest, "rb") as handle:
            old = handle.read()
        self.assertEqual(self.backup_cli("backup-run", self.manifest(1))[0], 0)
        dry = {d: s for _, s, d in (line.split(" ", 2) for line in self.stdout.splitlines() if line[:1].isdigit())}
        self.assertEqual(dry[dest], "dest_exists")
        code, states = self.apply(1)
        self.assertEqual(code, 6)
        self.assertEqual(states[dest], "conflict")
        with open(dest, "rb") as handle:
            self.assertEqual(handle.read(), old)
        self.assertEqual(self.backup_cli("backup-verify", self.manifest(1))[0], 6)


if __name__ == "__main__":
    unittest.main()

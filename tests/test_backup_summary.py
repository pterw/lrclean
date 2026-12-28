import os
import tempfile
import unittest
from unittest import mock

from lrclean import backup_plan, outputs
from lrclean.backup_plan import BackupPlan, RootPlan, Row


def _read(path: str) -> bytes:
    with open(path, "rb") as handle:
        return handle.read()


def _plan(base: str) -> BackupPlan:
    arc1, arc2 = os.path.join(base, "arc1"), os.path.join(base, "arc2")
    rows1 = [
        Row("C:/lib/shoot-a/IMG_0001.ARW", os.path.join(arc1, "shoot-a", "IMG_0001.ARW"),
            1234, 5, "copy", ""),
        Row("C:/lib/shoot-a/IMG_0002.ARW", os.path.join(arc1, "shoot-a", "IMG_0002.ARW"),
            0, -3, "skip_placeholder", "placeholder"),
    ]
    rows2 = [Row(r.source, r.dest.replace("arc1", "arc2"), r.bytes, r.mtime_ns, r.action, r.reason)
             for r in rows1]
    return BackupPlan(
        # folders, files (placeholders included), bytes, placeholders, left out, free:
        # distinct multi-digit values, so a line is found only where it belongs.
        # then the catalog files left out.
        [RootPlan(arc1, rows1, 41, 85, 1234567, 31, 47, 987654321, 5151),
         RootPlan(arc2, rows2, 52, 97, 7654321, 63, 78, 123456, 6262)],
        outside_raws=4242, unread_roots=["C:/lib/unread-one", "C:/lib/unread-two"], unlisted=3131,
        links=7373, not_selected=8484,
        not_selected_exts=(("txt", 9), ("", 5), ("xmp", 5), ("zip", 2)))


class WritePlanTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = os.path.abspath(self._tmp.name)
        self.out = os.path.join(self.base, "tool", "out")
        self.plan = _plan(self.base)

    def _summary(self) -> str:
        with open(os.path.join(self.out, "backup-summary.md"), "rb") as handle:
            return handle.read().decode("utf-8")

    def test_manifests_follow_root_order_read_back_equal_and_repeat_byte_identical(self):
        """GIVEN a backup plan with two archive roots
        WHEN write_plan runs twice
        THEN manifests follow root order, round-trip via read_manifest, and repeat byte-identical (Phase B1 backup-plan)."""
        written = backup_plan.write_plan(self.out, self.plan)
        for n, root in enumerate(self.plan.roots, start=1):
            path = os.path.join(self.out, f"backup-manifest-{n}.csv")
            self.assertIn(path, written)
            self.assertEqual(backup_plan.read_manifest(path), root.rows)
        first = {p: _read(p) for p in written}
        backup_plan.write_plan(self.out, self.plan)
        self.assertEqual({p: _read(p) for p in written}, first)

    def test_each_root_section_holds_its_own_labelled_figures_and_uses_lf_only(self):
        """GIVEN a backup plan with distinct per-root counts and outside/unread totals
        WHEN write_plan writes backup-summary.md
        THEN output uses LF only and each archive root section holds its own labelled figures (Phase B1 backup-plan)."""
        backup_plan.write_plan(self.out, self.plan)
        text = self._summary()
        self.assertNotIn("\r", text)
        sections = [part.splitlines() for part in text.split("## Archive root ")[1:]]
        wanted = [
            ["- folders: 41", "- files to copy: 54; placeholders skipped, apart from them: 31",
             "- bytes: 1234567", "- subfolders left out: 47", "- catalog files left out: 5151",
             "- free space: 987654321"],
            ["- folders: 52", "- files to copy: 34; placeholders skipped, apart from them: 63",
             "- bytes: 7654321", "- subfolders left out: 78", "- catalog files left out: 6262",
             "- free space: 123456"],
        ]
        self.assertEqual(len(sections), 2)
        for n, (lines, root, expected) in enumerate(zip(sections, self.plan.roots, wanted), 1):
            self.assertEqual(lines[0], f"{n}: {root.archive_root}")
            self.assertEqual([line for line in lines[1:] if line.startswith("- ")][:6], expected)
        for needle in ("4242", "C:/lib/unread-one", "C:/lib/unread-two", "3131"):
            self.assertIn(needle, text)

    def test_root_whose_bytes_exceed_free_space_says_so_and_a_fitting_root_does_not(self):
        """GIVEN one archive root with enough free space and one short on free space
        WHEN write_plan writes backup-summary.md
        THEN only the short root reports the deficit in bytes (Phase B1 backup-plan)."""
        backup_plan.write_plan(self.out, self.plan)
        fitting, short = [part.splitlines() for part in
                          self._summary().split("## Archive root ")[1:]]
        self.assertIn("- NOT ENOUGH FREE SPACE: needs 7530865 more bytes", short)
        self.assertFalse([line for line in fitting if "NOT ENOUGH" in line])

    def test_selection_section_lists_extensions_counts_and_the_tally_once_before_outside(self):
        """GIVEN a backup plan with link counts and unselected-extension tallies
        WHEN write_plan writes backup-summary.md
        THEN the Selection section appears once before Outside the photo folder with sorted design extensions and counts (Phase B1 backup-plan)."""
        backup_plan.write_plan(self.out, self.plan)
        text = self._summary()
        self.assertEqual(text.count("## Selection"), 1)
        self.assertLess(text.index("## Archive root 2"), text.index("## Selection"))
        self.assertLess(text.index("## Selection"), text.index("## Outside the photo folder"))
        section = text.split("## Selection\n")[1].split("\n## ")[0].splitlines()
        # The design's list, written out on purpose (as in test_backup_select), not BACKUP_EXTS.
        exts = ("arw cr2 cr3 dng nef nrw orf pef raf rw2 srw jpg jpeg heic heif png tif tiff psd "
                "psb gif webp bmp mp4 mov m4v avi mts m2ts 3gp mkv").split()
        self.assertEqual(section, [
            "", "- extensions that select a folder: " + ", ".join(sorted(exts)),
            "- links and junctions not followed: 7373", "- folders not selected: 8484",
            "  - txt: 9", "  - (none): 5", "  - xmp: 5", "  - zip: 2"])

    def test_names_that_end_in_a_dot_or_a_space_are_one_line_of_the_selection_and_no_line_without_them(self):
        """GIVEN a plan with seven files under a name that ends in a dot or a space, and then one with none
        WHEN write_plan writes backup-summary.md
        THEN one line ends the Selection section with their number, and nothing is added without them: a user who
        looks for the copy in Windows Explorer must know why it does not open (Phase B1 backup-plan)."""
        backup_plan.write_plan(self.out, self.plan._replace(odd_names=7))
        section = self._summary().split("## Selection\n")[1].split("\n\n## ")[0].splitlines()
        self.assertEqual(section[-1], "- files under a name that ends in a dot or a space: 7. Each copy keeps that "
                                      "exact name. Windows Explorer does not support such names.")
        backup_plan.write_plan(self.out, self.plan)
        self.assertNotIn("dot or a space", self._summary())

    def test_a_plan_with_unread_folders_opens_with_them_and_one_without_has_no_such_section(self):
        """GIVEN a backup plan with unread_folders followed by one without
        WHEN write_plan writes backup-summary.md
        THEN the unread-folders warning opens the summary when present and disappears when absent (Phase B1 backup-plan)."""
        folders = ("C:/lib/shoot-a", "C:/lib/shoot-b")
        backup_plan.write_plan(self.out, self.plan._replace(unread_folders=folders))
        opened = self._summary().splitlines()
        self.assertEqual(opened[:2], ["# Backup plan", ""])
        self.assertEqual(opened[2], "## NOT READ: folders that could not be listed")
        self.assertLess(self._summary().index("NOT READ"), self._summary().index("## Archive root 1"))
        for folder in folders:
            self.assertIn(f"- {folder}", opened[:10])
        self.assertIn("not one to approve", self._summary())
        backup_plan.write_plan(self.out, self.plan)
        self.assertNotIn("NOT READ", self._summary())

    def test_unread_files_are_named_under_the_unlisted_count_and_a_plan_without_them_adds_no_line(self):
        """GIVEN a plan with two unread files and then one without
        WHEN write_plan writes backup-summary.md
        THEN each file is named under the unchanged count line, and nothing is added without them: a user can only
        exclude or repair a file that the summary names (Phase B1 backup-plan)."""
        files = ("C:/lib/shoot-a/IMG_0003.ARW", "C:/lib/shoot-b/IMG_0004.ARW")
        self.assertEqual(len({*files, *self.plan.unread_roots}), 4)
        count = "- unlisted folders or files: 3131"
        for unread, named in ((files, [f"  - {path}" for path in files]), ((), [])):
            with self.subTest(files=len(unread)):
                backup_plan.write_plan(self.out, self.plan._replace(unread_files=unread))
                lines = self._summary().split("\n")
                self.assertEqual(lines[lines.index(count):], [count, *named, ""])
                self.assertNotIn("NOT READ", self._summary())

    def test_manifest_of_a_root_missing_from_the_new_plan_is_removed_and_nothing_else(self):
        """GIVEN stale higher-numbered manifests and an unrelated file in out
        WHEN write_plan runs with fewer archive roots
        THEN stale manifests are removed while unrelated files stay untouched (Phase B1 known limits)."""
        backup_plan.write_plan(self.out, self.plan)
        for name in ("backup-manifest-3.csv", "backup-manifest-12.csv", "notes.txt"):
            with open(os.path.join(self.out, name), "w", encoding="utf-8") as handle:
                handle.write("x")
        backup_plan.write_plan(self.out, self.plan._replace(roots=self.plan.roots[:1]))
        self.assertEqual(sorted(os.listdir(self.out)),
                         ["backup-manifest-1.csv", "backup-summary.md", "notes.txt"])

    def test_a_stop_before_the_first_replace_keeps_the_old_manifests_whole(self):
        """GIVEN a written two-root plan and a second plan with one row per root
        WHEN write_plan stops at its first replace
        THEN both old manifests keep their bytes, the summary is gone, and a rerun leaves only the three
        names, so a stopped run never leaves a cut manifest (Phase B1 backup-plan)."""
        backup_plan.write_plan(self.out, self.plan)
        old = {n: _read(os.path.join(self.out, f"backup-manifest-{n}.csv")) for n in (1, 2)}
        second = self.plan._replace(
            roots=[root._replace(rows=root.rows[:1]) for root in self.plan.roots])
        for n, root in enumerate(second.roots, start=1):
            self.assertNotEqual(old[n], outputs.csv_bytes(backup_plan.COLUMNS, root.rows))
        with mock.patch("lrclean.outputs.os.replace", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                backup_plan.write_plan(self.out, second)
        for n in (1, 2):
            self.assertEqual(_read(os.path.join(self.out, f"backup-manifest-{n}.csv")), old[n])
        self.assertFalse(os.path.exists(os.path.join(self.out, "backup-summary.md")))
        backup_plan.write_plan(self.out, second)
        self.assertEqual(sorted(os.listdir(self.out)),
                         ["backup-manifest-1.csv", "backup-manifest-2.csv", "backup-summary.md"])

    def test_only_listed_files_are_created_and_nothing_under_an_archive_root(self):
        """GIVEN a backup plan for two archive roots
        WHEN write_plan runs
        THEN only the returned manifest and summary files exist in out and no archive root directory is created (Phase B1 backup-plan)."""
        written = backup_plan.write_plan(self.out, self.plan)
        found = [os.path.join(self.out, name) for name in os.listdir(self.out)]
        self.assertEqual(sorted(written), sorted(found))
        self.assertEqual(len(written), 3)
        for root in self.plan.roots:
            self.assertFalse(os.path.exists(root.archive_root))
        self.assertEqual(sorted(os.listdir(os.path.join(self.base, "tool"))), ["out"])


if __name__ == "__main__":
    unittest.main()

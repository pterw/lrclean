import contextlib
import csv
import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat as stat_module
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import synth
from lrclean import cli, cli_mover, mover_files, mover_journal, mover_purge, mover_seams, paths, store
from mover_world import BATCH, World

MTIME = 1_700_000_000_000_000_000
LINKABLE = ((), ("work",), ("work", "staging"), ("work", "journal"), ("out",))  # the tool's folders (RC-103)

class MoverCase(unittest.TestCase):
    """A World with a catalog scan, a summary naming it, and a list of two archived rows (the second has no sidecar)."""

    def setUp(self):
        self._build_tree()

    def _build_tree(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.w = World(tmp.name)
        self.out = os.path.join(self.w.base, "out")
        self.catalog = self.w.add("cats/shoot-a.lrcat", b"catalog", MTIME)
        st = os.stat(self.catalog)
        conn = store.connect(os.path.join(self.w.base, "work", "lrclean.sqlite"))
        scan = store.begin_scan(conn, os.path.dirname(self.catalog), "catalogs", now=lambda: "t")
        store.finish_scan(conn, scan, "complete", now=lambda: "t")
        store.insert_row(conn, "catalog", scan_id=scan, source_path=self.catalog, role="shoot", status="ok",
                         size=st.st_size, mtime_ns=st.st_mtime_ns, wal_bytes=0, has_lock=0)
        conn.commit()
        conn.close()
        self.summary = os.path.join(self.out, "rejects-summary.md")
        self.scan_text = f"# Summary\n\n## Scans\n\n- catalogs scan {scan} of {self.w.photo_root}: complete, finished t\n"
        self.first, self.second = self.add_row(1, ("xmp",)), self.add_row(2, ())
        self.list_path, self.sha = self.removal_list([self.first, self.second])

    def name_list(self, sha):
        """The summary ends with the list's SHA-256, as the reject check writes it."""
        with open(self.summary, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(f"{self.scan_text}\n## Removal list\n\n- SHA-256: {sha}\n")

    def removal_list(self, rows):
        """Write the official list and have the summary name it; returns (path, sha256)."""
        path, sha = self.w.removal_list(rows)
        self.name_list(sha)
        return path, sha

    def add_row(self, number, extras):
        stamp = MTIME + number * 10**7
        reject = self.w.add(f"shoot-a/IMG_{number:04d}.ARW", b"raw-%d" % number, stamp)
        sides = [self.w.add(f"shoot-a/IMG_{number:04d}.{ext}", b"%s-%d" % (ext.encode(), number), stamp + 10**5)
                 for ext in extras]
        for path in (reject, *sides):
            self.w.archive(path)
        rel = os.path.relpath(reject, self.w.photo_root)
        dests = tuple(os.path.join(root, rel) for root in self.w.archive_roots)
        return (reject, os.stat(reject).st_size, stamp, tuple(sides), sum(os.stat(s).st_size for s in sides),
                dests, "")

    def stage(self, *extra, sha=None, apply=True, list_path=None):
        return self.w.main("stage", list_path or self.list_path, "--approved-sha256", self.sha if sha is None else sha,
                           *(["--apply"] if apply else []), *extra)

    def journal(self, batch=BATCH):
        return os.path.join(self.w.base, "work", "journal", f"mover-{batch}.jsonl")

    def tree(self):
        found = {}
        for folder, dirs, names in os.walk(self.w.tmp):
            found.update({os.path.join(folder, name): None for name in dirs})
            for name in names:
                with open(os.path.join(folder, name), "rb") as handle:
                    found[os.path.join(folder, name)] = handle.read()
        return found

    def staged(self, original):
        return mover_files.staged_path(self.w.base, BATCH, original)

    def csv_rows(self, name):
        with open(os.path.join(self.out, name), encoding="utf-8-sig", newline="") as handle:
            return list(csv.DictReader(handle))

    def keywords(self, **replaced):
        return mock.patch.object(self.w, "cli_keywords", return_value={**self.w.cli_keywords(), **replaced})

    def rows_in(self, out, state):
        """How many result lines of `out` carry `state` (the tally and the closing sentence do not)."""
        return sum(f" {state} " in line for line in out.splitlines())

    def purge_sha(self, batch=BATCH):
        code, out, _err = self.w.main("purge", batch)
        self.assertIn(code, (0, 6))
        return re.search(r"purge set: ([0-9a-f]{64})", out).group(1)

    def unplace_second(self):
        """The second row's reject: its `end` line gone and its original back beside the staged file."""
        with open(self.journal(), encoding="utf-8") as handle:
            lines = handle.readlines()
        keep = [line for line in lines if not (json.loads(line)["event"] == "end"
                                               and json.loads(line)["original"] == self.second[0])]
        self.assertEqual(len(keep), len(lines) - 1)
        with open(self.journal(), "w", encoding="utf-8", newline="\n") as handle:
            handle.writelines(keep)
        shutil.copy2(self.staged(self.second[0]), self.second[0])

    def stall_on(self, path):
        """Make the first `stat` of `path` from a worker thread last 100 s of the fake clock."""
        now, workers, release = [0.0], [], threading.Event()
        real = self.w.stat

        def stat(target):
            if target == path and threading.current_thread() is not threading.main_thread() and not workers:
                workers.append(threading.current_thread())
                now[0] += 100.0
                release.wait(20)
            return real(target)

        def finish():
            release.set()
            for worker in workers:
                worker.join(20)
        return mock.patch.multiple(self.w, stat=stat, clock=lambda: now[0]), finish

    def ended_by_a_stall(self, argv, target):
        patch, finish = self.stall_on(target)
        journal = self.journal()
        ended = []

        class Ended(BaseException):
            pass

        def end(code):
            ended.append((code, sys.stderr.getvalue(), sys.stdout.getvalue(), os.path.exists(journal)))
            raise Ended

        def exists(path):
            if os.path.exists(journal):
                with open(journal, encoding="utf-8") as handle:
                    self.assertFalse(any(json.loads(line)["event"] == "stalled" for line in handle),
                                     "the CLI looked up a path after the stall")
            return self.w.exists(path)

        try:
            with patch:
                with self.keywords(abort=end, exists=exists), self.assertRaises(Ended):
                    self.w.main(*argv)
        finally:
            finish()
        return ended[0]

class StageCommandTests(MoverCase):
    def test_rule44_a_clean_apply_is_exit_0_and_writes_the_journal_and_the_results_from_it(self):
        """GIVEN a valid approved removal list
        WHEN stage --apply runs cleanly
        THEN it exits 0, stages files, and writes journal and stage CSV (Rule 44)."""
        code, out, err = self.stage()
        self.assertEqual((code, err), (0, ""))
        self.assertIn(self.sha, out)
        self.assertFalse(any(os.path.exists(path) for path in (self.first[0], *self.first[3], self.second[0])))
        self.assertTrue(all(os.path.exists(self.staged(path)) for path in (self.first[0], self.second[0])))
        with open(self.journal(), encoding="utf-8") as handle:
            start = json.loads(handle.readline())
        self.assertEqual((start["event"], start["op"], start["batch"], start["list_sha256"], start["approved_sha256"]),
                         ("start", "stage", BATCH, self.sha, self.sha))
        self.assertEqual(start["scans"], [["catalogs", 1]])
        self.assertEqual([row["state"] for row in self.csv_rows(f"stage-{BATCH}.csv")], ["staged"] * 3)

    def test_rule44_a_held_row_is_exit_6_and_named_and_the_other_row_is_staged(self):
        """GIVEN one row with a changed sidecar or unreadable copy and one clean row
        WHEN stage --apply runs
        THEN it exits 6, holds the bad row naming the cause, and stages the other (Rule 44)."""
        def sidecar_changed():  # its sidecar changed since the list
            os.utime(self.first[3][0], ns=(MTIME, MTIME))
            return contextlib.nullcontext(), "changed", self.first[3][0]

        def copy_unreadable():  # its first archive copy cannot be opened
            copy, real = self.first[5][0], self.w.opener

            def opener(path):
                if os.path.normcase(path) == os.path.normcase(copy):
                    raise PermissionError(path)
                return real(path)
            return mock.patch.object(self.w, "opener", opener), "read_error", copy

        for cause in (sidecar_changed, copy_unreadable):
            with self.subTest(cause.__name__):
                self.setUp()  # a fresh synthetic tree for each cause
                patch, reason, named = cause()
                self.assertNotEqual(os.path.normcase(named), os.path.normcase(self.first[0]))
                with patch:
                    code, out, _err = self.stage()
                self.assertEqual(code, 6)
                self.assertIn(f"held {self.first[0]} {reason}", out)
                self.assertIn(f"    {named}", out)  # the held row names the file it is held on
                self.assertIn(f"{reason}: {cli_mover._REASONS[reason]}", out)
                self.assertTrue(os.path.exists(self.first[0]) and os.path.exists(self.staged(self.second[0])))
                self.assertEqual([row["state"] for row in self.csv_rows(f"stage-{BATCH}.csv")], ["staged", "held"])

    def test_rule44_a_list_of_no_row_is_exit_0(self):
        """GIVEN an empty approved removal list
        WHEN stage runs with or without --apply
        THEN it exits 0 (Rule 44)."""
        _path, sha = self.removal_list([])
        for apply in (False, True):
            with self.subTest(apply=apply):
                self.assertEqual(self.stage(sha=sha, apply=apply)[0], 0)

    def test_rule44_a_stall_is_exit_5_and_nothing_is_renamed_or_written_as_results(self):
        """GIVEN a stat call that exceeds --stall-seconds during stage --apply
        WHEN stage stalls
        THEN it aborts with exit 5 without renaming files or writing results CSV (Rules 43, 44)."""
        patch, finish = self.stall_on(self.first[0])
        before = self.w.listing()
        with patch:
            code, _out, _err = self.stage("--stall-seconds", "10")
        finish()
        self.assertEqual((code, self.w.aborted, self.w.listing()), (5, [5], before))
        self.assertFalse(os.path.exists(os.path.join(self.out, f"stage-{BATCH}.csv")))

    def test_rule43_stage_names_the_batch_and_any_journal_on_stderr_before_abort(self):
        """GIVEN a stall during stage dry-run or --apply
        WHEN stage aborts
        THEN batch and any journal path appear on stderr before abort, never on stdout (Rule 43)."""
        stderr = []
        for apply in (True, False):
            with self.subTest(apply=apply):
                self.setUp()
                argv = ["stage", self.list_path, "--approved-sha256", self.sha, "--stall-seconds", "10"]
                if apply:
                    argv.append("--apply")
                code, err, out, journal_exists = self.ended_by_a_stall(argv, self.first[0])
                stderr.append(err)
                batch, journal = f"batch {BATCH}", f"journal {self.journal()}"
                self.assertEqual(code, 5)
                self.assertEqual(journal_exists, apply)
                self.assertEqual(err, f"{batch}\n{journal}\n" if apply else f"{batch}\n")
                self.assertNotIn(batch, out)
                self.assertNotIn(journal, out)
        self.assertEqual(len(set(stderr)), 2)

    def test_rule42_a_dry_run_changes_nothing_and_prints_the_sha_and_what_apply_would_do(self):
        """GIVEN an approved removal list without --apply
        WHEN stage runs
        THEN it exits 0, changes nothing on disk, and prints would_stage rows and the SHA-256 (Rule 42)."""
        before = self.tree()
        code, out, err = self.stage(apply=False)
        self.assertEqual((code, err, self.tree()), (0, "", before))
        self.assertEqual(self.rows_in(out, "would_stage"), 2)
        self.assertIn(self.sha, out)

    def test_rule34_stage_refuses_unmatched_role_entry_before_writing_journal_or_moving(self):
        """GIVEN an unmatched catalog path in old_states
        WHEN stage runs
        THEN it exits 4 warning not to act before creating any journal, staging folder, or output (Rule 34)."""
        bad = os.path.join(self.w.tmp, "cats", "shoot-x.lrcat")
        cfg_path = os.path.join(self.w.base, "work", "config.json")
        with open(cfg_path, encoding="utf-8") as handle:
            cfg = json.load(handle)
        with open(cfg_path, "w", encoding="utf-8", newline="\n") as handle:
            json.dump({**cfg, "old_states": [bad]}, handle)
        out_before = sorted(os.listdir(self.out))
        code, _out, err = self.stage()
        self.assertEqual(code, 4)
        self.assertTrue(err.startswith(f"old_states names {bad}"), err)
        self.assertIn("must not be acted on", err)
        self.assertFalse(os.path.exists(self.journal()))
        self.assertFalse(os.path.exists(os.path.join(self.w.base, "work", "staging")))
        self.assertEqual(sorted(os.listdir(self.out)), out_before)
        self.assertTrue(os.path.exists(self.first[0]))

    def test_the_stage_dry_run_says_contents_are_hashed_only_with_apply(self):
        """GIVEN a stage dry-run
        WHEN it completes
        THEN output notes that contents are hashed only with --apply (Rule 42)."""
        _code, out, _err = self.stage(apply=False)
        self.assertRegex(out, r"(?i)hashed only with --apply.*hold a row marked would_stage")

    def test_rule32_a_copy_of_the_list_with_its_own_sha_is_exit_2_and_the_opener_is_never_called(self):
        """GIVEN a copy of the removal list at a non-official path with its SHA-256
        WHEN stage runs
        THEN it exits 2 naming reject-removal-list.csv without calling opener (Rule 32)."""
        copy = os.path.join(self.out, "copy.csv")
        shutil.copy(self.list_path, copy)
        calls = []
        with mock.patch.object(self.w, "opener", lambda path: calls.append(path)):
            code, _out, err = self.stage(sha=self.sha, list_path=copy)
        self.assertEqual((code, calls), (2, []))
        self.assertIn("reject-removal-list.csv", err)
        self.assertEqual(self.stage(apply=False)[0], 0)  # the real file is accepted

    def test_rule32_an_upper_case_approval_is_accepted(self):
        """GIVEN an uppercase --approved-sha256 digest
        WHEN stage dry-run and --apply run
        THEN both exit 0 and record lowercase approved_sha256 in the journal (Rule 32)."""
        self.assertEqual(self.stage(sha=self.sha.upper(), apply=False)[0], 0)
        self.assertEqual(self.stage(sha=self.sha.upper())[0], 0)
        with open(self.journal(), encoding="utf-8") as handle:
            self.assertEqual(json.loads(handle.readline())["approved_sha256"], self.sha)  # kept in lower case

    def test_rule32_a_wrong_sha_is_exit_2_with_the_computed_one_before_any_other_read(self):
        """GIVEN a wrong, truncated, or empty --approved-sha256
        WHEN stage runs
        THEN it exits 2 printing the computed SHA-256 before reading processes or other files (Rule 32)."""
        calls, opened = [], []
        real_opener, real_stat = self.w.opener, self.w.stat
        spies = {"processes": lambda: calls.append("processes") or [], "volume_of": lambda path: "one",
                 "stat": lambda path: calls.append(path) or real_stat(path)}
        with mock.patch.object(self.w, "opener", lambda path: opened.append(path) or real_opener(path)), \
                self.keywords(**spies):
            for wrong in ("cd" * 32, self.sha[:63], ""):
                with self.subTest(wrong=wrong):
                    code, _out, err = self.stage(sha=wrong, apply=False)
                    self.assertEqual(code, 2)
                    self.assertIn(self.sha, err)
            self.assertEqual((calls, set(opened)), ([], {self.list_path}))
            code, _out, err = self.stage(apply=False)  # the right approval meets the archive roots' refusal
            self.assertEqual((code, "archive_roots" in err, self.sha in err), (2, True, False))

    def test_rule32_a_list_that_is_missing_is_exit_2_and_changes_nothing(self):
        """GIVEN a missing removal list file
        WHEN stage runs
        THEN it exits 2 and leaves the tree unchanged (Rule 32)."""
        os.remove(self.list_path)
        before = self.tree()
        self.assertEqual((self.stage(apply=False)[0], self.tree()), (2, before))

    def test_rule32_only_is_repeatable_and_picks_rows_and_an_unknown_name_is_exit_2(self):
        """GIVEN repeatable --only source paths or an unknown path
        WHEN stage runs
        THEN known paths filter rows and an unknown path exits 2 (Rule 32)."""
        code, out, _err = self.stage("--only", self.second[0], "--only", self.first[0], apply=False)
        self.assertEqual((code, self.rows_in(out, "would_stage")), (0, 2))
        code, out, _err = self.stage("--only", self.second[0], apply=False)
        self.assertEqual((code, self.rows_in(out, "would_stage")), (0, 1))
        self.assertEqual(self.stage("--only", os.path.join(self.w.photo_root, "none.ARW"), apply=False)[0], 2)

    def test_rule36_a_sidecar_shared_with_a_row_only_leaves_out_holds_the_selected_row(self):
        """GIVEN a sidecar shared between a selected row and a row omitted by --only
        WHEN stage --apply runs
        THEN it exits 6 holding the row as shared_sidecar (Rule 36)."""
        twin = (self.second[0], *self.second[1:3], self.first[3], *self.second[4:])
        _path, sha = self.removal_list([self.first, twin])
        code, out, _err = self.stage("--only", self.first[0], sha=sha)
        self.assertEqual(code, 6)
        self.assertIn("shared_sidecar", out)
        self.assertTrue(os.path.exists(self.first[0]))

    def test_rule33_a_source_outside_photo_root_is_exit_2_only_when_its_row_is_selected(self):
        """GIVEN a list row whose source lies outside photo_root
        WHEN stage runs
        THEN selecting that row exits 2 while --only on a valid row passes (Rule 33)."""
        outside = os.path.join(self.w.archive_roots[0], "elsewhere.ARW")
        with open(outside, "wb") as handle:
            handle.write(b"x")
        stray = (outside, 1, MTIME, (), 0, self.second[5], "")
        _path, sha = self.removal_list([self.first, stray])
        before = self.tree()
        code, _out, err = self.stage(sha=sha)
        self.assertEqual((code, self.tree()), (2, before))
        self.assertIn("outside photo_root", err)
        self.assertEqual(self.stage("--only", self.first[0], sha=sha, apply=False)[0], 0)

    def test_rule44_an_oserror_of_a_journal_append_is_exit_6_naming_the_journal(self):
        """GIVEN an OSError on a subsequent journal append during stage --apply
        WHEN stage runs
        THEN it exits 6 naming the journal path (Rule 44)."""
        appended = []

        def append(path, data):
            appended.append(path)
            if len(appended) == 2:
                raise OSError("disk full")
            self.w.append(path, data)
        with self.keywords(append=append):
            code, _out, err = self.stage()
        self.assertEqual(code, 6)
        self.assertIn("disk full", err)
        self.assertIn(self.journal(), err)
        self.assertNotIn("no journal", err)

    def test_rule44_an_oserror_of_the_first_append_says_no_journal_was_written_and_nothing_moved(self):
        """GIVEN an OSError on the very first journal append during stage --apply
        WHEN stage runs
        THEN it exits 6 saying no journal was written and moves nothing (Rule 44)."""
        def append(path, data):
            raise OSError("disk full")
        before = self.w.listing()
        with self.keywords(append=append):
            code, _out, err = self.stage()
        self.assertEqual((code, self.w.listing()), (6, before))
        self.assertFalse(os.path.exists(self.journal()))
        self.assertIn("no journal was written and nothing moved", err)
        self.assertNotIn(self.journal(), err)

    def test_rule44_an_oserror_of_the_results_file_is_exit_6_naming_the_journal(self):
        """GIVEN an OSError when writing the stage results CSV after moving files
        WHEN stage --apply runs
        THEN it exits 6 naming the journal (Rule 44)."""
        def write(path, data):
            raise OSError("results refused")
        with self.keywords(write=write):
            code, _out, err = self.stage()
        self.assertEqual(code, 6)
        self.assertIn(self.journal(), err)
        self.assertTrue(os.path.exists(self.staged(self.first[0])))  # the files had moved: the journal holds that

    def test_rule43_stall_seconds_of_zero_or_not_a_number_is_refused_by_stage(self):
        """GIVEN zero, negative, NaN, or infinite --stall-seconds
        WHEN stage runs
        THEN it exits 2 (Rule 43)."""
        for value in ("0", "-1", "nan", "inf"):
            with self.subTest(value=value):
                self.assertEqual(self.stage("--stall-seconds", value, apply=False)[0], 2)

    def test_rule33_the_gate_refuses_a_running_lightroom_with_exit_3_before_anything_moves(self):
        """GIVEN Lightroom running in the process list
        WHEN stage --apply runs
        THEN it exits 3 before anything moves (Rule 33)."""
        before = self.tree()
        with self.keywords(processes=lambda: ["Lightroom.exe"]):
            self.assertEqual((self.stage()[0], self.tree()), (3, before))


    def test_rc104_an_older_list_copied_over_the_official_path_is_exit_4_and_nothing_moves(self):
        """GIVEN a list whose SHA-256 differs from the summary's Removal list line
        WHEN stage runs
        THEN it exits 4 advising to rerun catalogs and rejects and moves nothing (RC-104)."""
        _path, older = self.w.removal_list([self.first])  # the summary still names the list rejects wrote
        before = self.tree()
        for apply in (False, True):
            with self.subTest(apply=apply):
                code, _out, err = self.stage(sha=older, apply=apply)
                self.assertEqual((code, self.tree()), (4, before))
                self.assertIn("run catalogs and rejects again", err)
        self.name_list(older)  # the same list, named by its summary, is staged
        self.assertEqual(self.stage(sha=older, apply=False)[0], 0)

    def test_rc104_a_summary_without_the_removal_list_line_is_exit_4(self):
        """GIVEN a rejects-summary.md lacking its Removal list SHA-256 line
        WHEN stage runs
        THEN it exits 4 and changes nothing (RC-104)."""
        with open(self.summary, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(self.scan_text)
        before = self.tree()
        self.assertEqual((self.stage()[0], self.tree()), (4, before))

    def test_rc103_a_linked_tool_folder_is_exit_2_for_stage_and_nothing_is_written(self):
        """GIVEN a symlink or junction on any tool folder including work/catalogs
        WHEN stage runs
        THEN it exits 2 naming the link and writes nothing (RC-103)."""
        os.makedirs(os.path.join(self.w.base, "work", "catalogs", "shoot-a-x"))
        for parts in (*LINKABLE, ("work", "catalogs"), ("work", "catalogs", "shoot-a-x")):
            with self.subTest(folder=parts):
                link = os.path.join(self.w.base, *parts)
                self.w.links = {link}
                before = self.tree()
                code, _out, err = self.stage()
                self.assertEqual((code, self.tree()), (2, before))
                self.assertIn(link, err)
        self.w.links = set()  # work/staging does not exist yet, and that is no refusal
        self.assertEqual(self.stage()[0], 0)

    def test_rule33_stage_refuses_non_ntfs_or_unknown_source_or_staging_before_db_or_reads(self):
        """GIVEN a non-NTFS or unidentified source or staging volume (and non-NTFS archive volumes)
        WHEN stage dry-run or --apply runs
        THEN non-NTFS/unknown source or staging exits 2 before DB open, photo reads, staging, or journal writes (Rule 33)."""
        for target_label, target_path_fn in (("photo_root", lambda: self.w.photo_root), ("staging", lambda: self.w.base)):
            for fs_value in ("exFAT", "FAT32", None):
                for apply in (False, True):
                    with self.subTest(target=target_label, fs=fs_value, apply=apply):
                        self.setUp()
                        real_opener = self.w.opener
                        target_path = target_path_fn()
                        self.w.filesystems = {target_path: fs_value}
                        os.remove(os.path.join(self.w.base, "work", "lrclean.sqlite"))  # proves refusal precedes DB open
                        opened = []

                        def guarded_opener(path):
                            opened.append(path)
                            if paths.norm(path) != paths.norm(self.list_path):
                                raise AssertionError(f"unexpected file read before refusal: {path}")
                            return real_opener(path)

                        before = self.tree()
                        with mock.patch.object(self.w, "opener", guarded_opener):
                            code, _out, err = self.stage(apply=apply)
                        self.assertEqual((code, self.tree()), (2, before))
                        self.assertEqual(opened, [self.list_path])
                        self.assertIn(target_path, err)
                        self.assertIn(fs_value or "could not be identified", err)
                        self.assertFalse(os.path.exists(self.journal()))
                        self.assertFalse(os.path.exists(os.path.join(self.w.base, "work", "staging")))
        with self.subTest("non-NTFS archive roots stay allowed on NTFS source/staging"):
            self.setUp()
            self.w.filesystems = {root: "exFAT" for root in self.w.archive_roots}
            self.assertEqual(self.stage(apply=False)[0], 0)
            self.assertEqual(self.stage(apply=True)[0], 0)
        for mode, aliased_fs, path_ok, expect_code in (
            ("aliased_exFAT", "exFAT", True, 2),
            ("aliased_FAT32", "FAT32", True, 2),
            ("lookup_error", "NTFS", False, 2),
            ("ordinary_NTFS", "NTFS", True, 0),
        ):
            for apply in (False, True):
                with self.subTest(native=mode, apply=apply):
                    self.setUp()
                    real_opener = self.w.opener
                    opened = []

                    def guarded_opener(path):
                        opened.append(path)
                        if expect_code == 2 and paths.norm(path) != paths.norm(self.list_path):
                            raise AssertionError(f"unexpected file read before refusal: {path}")
                        return real_opener(path)

                    def vpath(query, buf, _size):
                        if not path_ok:
                            return 0
                        if paths.norm(query) in (paths.norm(self.w.photo_root), paths.norm(self.w.base)):
                            buf.value = "P:\\" if aliased_fs != "NTFS" else "C:\\"
                        else:
                            buf.value = "C:\\"
                        return 1

                    def vinfo(root, _vn, _vs, _ser, _mc, _fl, buf, _sz):
                        buf.value = aliased_fs if root.lower() == "p:\\" else "NTFS"
                        return 1

                    if expect_code == 2:
                        os.remove(os.path.join(self.w.base, "work", "lrclean.sqlite"))
                    before = self.tree()
                    with (self.keywords(filesystem_of=mover_files.filesystem_of, opener=guarded_opener),
                          mock.patch.object(mover_files.os, "name", "nt"),
                          mock.patch.object(mover_files, "_volume_path_fn", return_value=vpath),
                          mock.patch.object(mover_files, "_volume_info_fn", return_value=vinfo)):
                        code, _out, err = self.stage(apply=apply)
                    self.assertEqual(code, expect_code)
                    if expect_code == 2:
                        self.assertEqual(self.tree(), before)
                        self.assertEqual(opened, [self.list_path])
                        self.assertIn(aliased_fs if path_ok else "could not be identified", err)
                        self.assertFalse(os.path.exists(self.journal()))
                        self.assertFalse(os.path.exists(os.path.join(self.w.base, "work", "staging")))

    def test_rule44_failed_rollback_reports_staged_path_or_uncertain_placement(self):
        """GIVEN a failed forward rename followed by a clean rollback, a failed rollback in staging, or uncertain placement
        WHEN stage --apply runs
        THEN clean rollback keeps put-back text while failed rollback exits 6 naming the journal and staged path or uncertainty (B2-2, Rule 44)."""
        for mode in ("verified_staged", "uncertain", "clean_rollback"):
            with self.subTest(mode=mode):
                self.setUp()
                staged = self.staged(self.first[0])
                sidecar = self.first[3][0]
                self.assertNotEqual(os.path.normcase(staged), os.path.normcase(self.first[0]))
                rollback_failed = [False]
                real_rename, real_stat = self.w.rename, self.w.stat

                def rename(src, dst):
                    if os.path.normcase(src) == os.path.normcase(sidecar):
                        raise PermissionError("injected forward failure")
                    if mode != "clean_rollback" and os.path.normcase(src) == os.path.normcase(staged):
                        rollback_failed[0] = True
                        raise PermissionError("injected rollback failure")
                    return real_rename(src, dst)

                def stat(path):
                    if mode == "uncertain" and rollback_failed[0] and os.path.normcase(path) == os.path.normcase(staged):
                        raise PermissionError("cannot verify staged placement")
                    return real_stat(path)

                with self.keywords(rename=rename, stat=stat):
                    code, out, err = self.stage()
                self.assertEqual(code, 6)
                self.assertEqual(self.rows_in(out, "held"), 1)
                self.assertIn(self.journal(), out)
                if mode == "clean_rollback":
                    self.assertEqual(self.rows_in(out, "staged"), 1)
                    self.assertIn("a rename failed and the row's files were put back", out)
                    self.assertIn("their files stayed where they are", err)
                else:
                    self.assertEqual(self.rows_in(out, "staged"), 0)
                    self.assertTrue(os.path.exists(self.second[0]))
                    self.assertNotIn("were put back", out)
                    self.assertNotIn("stayed where they are", err)
                    self.assertNotIn("held rows stay where they are", err)
                    self.assertIn(self.journal(), err)
                    self.assertIn(f"out/stage-{BATCH}.csv", err)
                    if mode == "verified_staged":
                        self.assertIn(staged, out)
                        self.assertIn(staged, err)
                        self.assertIn("remain in staging", out)
                    else:
                        self.assertIn("uncertain", out)
                        self.assertIn("uncertain", err)

        with self.subTest(mode="clean_then_halted"):
            self.setUp()
            row2 = self.add_row(3, ("xmp",))
            row3 = self.add_row(4, ())
            self.list_path, self.sha = self.removal_list([self.first, row2, row3])
            row0_bytes = Path(self.first[0]).read_bytes()
            row2_bytes = Path(row2[0]).read_bytes()
            row3_bytes = Path(row3[0]).read_bytes()
            row2_staged = self.staged(row2[0])
            self.assertNotEqual(os.path.normcase(self.first[0]), os.path.normcase(row2[0]))
            self.assertNotEqual(os.path.normcase(row2[0]), os.path.normcase(row3[0]))
            real_rename = self.w.rename

            def rename_clean_then_halt(src, dst):
                if os.path.normcase(src) in (os.path.normcase(self.first[3][0]), os.path.normcase(row2[3][0])):
                    raise PermissionError("injected forward failure")
                if os.path.normcase(src) == os.path.normcase(row2_staged):
                    raise PermissionError("injected rollback failure")
                return real_rename(src, dst)

            with self.keywords(rename=rename_clean_then_halt):
                code, out, err = self.stage()
            self.assertEqual(code, 6)
            self.assertEqual(self.rows_in(out, "held"), 2)
            self.assertIn("0 held " + self.first[0] + " rename_failed", out)
            self.assertIn("1 held " + row2[0] + " rollback_failed", out)
            self.assertNotIn(row3[0], out)
            self.assertIn("rename_failed: a rename failed and the row's files were put back", out)
            self.assertIn("rollback_failed:", out)
            self.assertIn(row2_staged, out)
            self.assertIn(row2_staged, err)
            self.assertIn(self.journal(), err)
            self.assertNotIn("put back", err)
            self.assertTrue(os.path.exists(self.first[0]))
            self.assertEqual(Path(self.first[0]).read_bytes(), row0_bytes)
            self.assertFalse(os.path.exists(self.staged(self.first[0])))
            self.assertFalse(os.path.exists(row2[0]))
            self.assertTrue(os.path.exists(row2_staged))
            self.assertEqual(Path(row2_staged).read_bytes(), row2_bytes)
            self.assertTrue(os.path.exists(row2[3][0]))
            self.assertTrue(os.path.exists(row3[0]))
            self.assertEqual(Path(row3[0]).read_bytes(), row3_bytes)
            self.assertFalse(os.path.exists(self.staged(row3[0])))
            self.assertTrue(os.path.exists(self.journal()))

        for blind in (False, True):
            with self.subTest(mode="two_files_staged", one_unreadable=blind):
                self._build_tree()
                row = self.add_row(3, ("xmp", "dop"))
                self.list_path, self.sha = self.removal_list([row])
                in_staging = [self.staged(path) for path in (row[0], row[3][0])]
                self.assertEqual(len({os.path.normcase(path) for path in in_staging}), 2)
                halted = [False]
                real_rename, real_stat = self.w.rename, self.w.stat

                def rename_back_fails(src, dst):
                    if os.path.normcase(src) == os.path.normcase(row[3][1]):
                        raise PermissionError("injected forward failure")
                    if src in in_staging:
                        halted[0] = True
                        raise PermissionError("injected rollback failure")
                    return real_rename(src, dst)

                def stat_one_blind(path):
                    if blind and halted[0] and os.path.normcase(path) == os.path.normcase(in_staging[1]):
                        raise PermissionError("cannot verify staged placement")
                    return real_stat(path)

                with self.keywords(rename=rename_back_fails, stat=stat_one_blind):
                    code, out, err = self.stage()
                self.assertTrue(halted[0] and all(os.path.exists(path) for path in in_staging))
                self.assertEqual(code, 6)
                for text in (out, err):
                    self.assertEqual("uncertain" in text, blind)
                    for path in in_staging:
                        self.assertEqual(path in text, not blind)

        with self.subTest(mode="csv_write_fail"):
            self.setUp()
            staged = self.staged(self.first[0])
            sidecar = self.first[3][0]
            real_rename, real_write = self.w.rename, self.w.write
            csv_path = os.path.join(self.out, f"stage-{BATCH}.csv")
            write_failed = [False]

            def rename_halt(src, dst):
                if os.path.normcase(src) == os.path.normcase(sidecar):
                    raise PermissionError("injected forward failure")
                if os.path.normcase(src) == os.path.normcase(staged):
                    raise PermissionError("injected rollback failure")
                return real_rename(src, dst)

            def fail_csv_write(path, data):
                if os.path.normcase(path) == os.path.normcase(csv_path):
                    write_failed[0] = True
                    raise PermissionError("injected csv write error")
                return real_write(path, data)

            with self.keywords(rename=rename_halt, write=fail_csv_write):
                code, out, err = self.stage()
            self.assertTrue(write_failed[0])
            self.assertEqual(code, 6)
            self.assertIn(staged, err)
            self.assertIn(self.journal(), err)
            self.assertNotIn(f"results {csv_path}", out)
            self.assertNotIn(f"results written to out/stage-{BATCH}.csv", err)
            self.assertFalse(os.path.exists(csv_path))
            self.assertTrue(os.path.exists(self.journal()))

        with self.subTest(mode="unreadable_journal"):
            self.setUp()
            staged = self.staged(self.first[0])
            sidecar = self.first[3][0]
            real_rename, real_opener = self.w.rename, self.w.opener
            rollback_failed = [False]
            journal_read_failed = [False]

            def rename_halt(src, dst):
                if os.path.normcase(src) == os.path.normcase(sidecar):
                    raise PermissionError("injected forward failure")
                if os.path.normcase(src) == os.path.normcase(staged):
                    rollback_failed[0] = True
                    raise PermissionError("injected rollback failure")
                return real_rename(src, dst)

            def fail_journal_read(path):
                if rollback_failed[0] and os.path.normcase(path) == os.path.normcase(self.journal()):
                    journal_read_failed[0] = True
                    raise PermissionError("injected journal read error")
                return real_opener(path)

            with self.keywords(rename=rename_halt, opener=fail_journal_read):
                code, out, err = self.stage()
            self.assertTrue(journal_read_failed[0])
            self.assertEqual(code, 6)
            self.assertIn("uncertain", out)
            self.assertIn("uncertain", err)
            self.assertIn(self.journal(), out)
            self.assertIn(self.journal(), err)
            self.assertNotIn("results ", out)
            self.assertNotIn("results written to", err)

class UndoPurgeCommandTests(MoverCase):
    def setUp(self):
        super().setUp()
        self.assertEqual(self.stage()[0], 0)
        self.listed = self.w.listing()

    def test_rc103_a_linked_tool_folder_is_exit_2_for_undo_and_purge_and_nothing_is_written(self):
        """GIVEN a symlink or junction on a tool folder
        WHEN undo or purge runs
        THEN it exits 2 naming the link and writes nothing (RC-103)."""
        argv = {"undo": ["undo", BATCH, "--apply"],
                "purge": ["purge", BATCH, "--apply", "--approved-sha256", self.purge_sha()]}
        for parts in LINKABLE:
            for command, args in argv.items():
                with self.subTest(folder=parts, command=command):
                    link = os.path.join(self.w.base, *parts)
                    self.w.links = {link}
                    before = self.tree()
                    code, _out, err = self.w.main(*args)
                    self.assertEqual((code, self.tree()), (2, before))
                    self.assertIn(link, err)
        self.w.links = set()
        self.assertEqual(self.w.main(*argv["undo"])[0], 0)

    def test_rule44_undo_restores_every_row_names_its_files_and_a_second_undo_is_exit_0(self):
        """GIVEN a staged batch
        WHEN undo --apply runs once and then again
        THEN all files and sidecars restore, files are named, and the second undo exits 0 (Rule 44)."""
        code, out, err = self.w.main("undo", BATCH, "--apply")
        self.assertEqual((code, err, self.rows_in(out, "restored")), (0, "", 2))
        self.assertIn(f"    {self.first[3][0]}", out)
        self.assertEqual(self.w.listing().keys(), {*self.listed, self.first[0], *self.first[3], self.second[0]})
        self.assertEqual(self.w.main("undo", BATCH, "--apply")[0], 0)

    def test_rule42_a_dry_run_of_undo_and_of_purge_changes_nothing_and_names_what_apply_would_do(self):
        """GIVEN a staged batch without --apply
        WHEN undo and purge dry-runs run
        THEN both exit 0, change nothing, and report would_restore and would_purge lines (Rule 42)."""
        before = self.tree()
        code, out, _err = self.w.main("undo", BATCH)
        self.assertEqual((code, self.rows_in(out, "would_restore"), self.tree()), (0, 2, before))
        self.assertIn(f"{self.staged(self.first[0])} -> {self.first[0]}", out)
        code, out, _err = self.w.main("purge", BATCH)
        self.assertEqual((code, self.rows_in(out, "would_purge"), self.tree()), (0, 2, before))
        self.assertNotIn(f"    {self.first[0]}", out)

    def test_rule43_stall_seconds_of_zero_or_not_a_number_is_refused_by_purge(self):
        """GIVEN zero, negative, NaN, or infinite --stall-seconds
        WHEN purge runs
        THEN it exits 2, while 0.5 succeeds (Rule 43)."""
        for value in ("0", "-1", "nan", "inf"):
            with self.subTest(value=value):
                self.assertEqual(self.w.main("purge", BATCH, "--stall-seconds", value)[0], 2)
        self.assertEqual(self.w.main("purge", BATCH, "--stall-seconds", "0.5")[0], 0)

    def test_rule33_undo_runs_with_lightroom_open_and_opens_no_database(self):
        """GIVEN Lightroom running in the process list
        WHEN undo --apply runs
        THEN it succeeds with exit 0 without checking processes or opening the database (Rule 33)."""
        calls = []
        with self.keywords(processes=lambda: calls.append(1) or ["Lightroom.exe"]), \
                mock.patch.object(cli.store, "connect", side_effect=AssertionError("opened the database")), \
                mock.patch.object(cli.store, "open_existing", side_effect=AssertionError("opened the database")):
            code, _out, err = self.w.main("undo", BATCH, "--apply")
        self.assertEqual((code, err, calls), (0, "", []))

    def test_rule33_purge_with_another_purge_set_sha_is_exit_2_and_deletes_nothing(self):
        """GIVEN a missing, truncated, or wrong --approved-sha256
        WHEN purge --apply runs
        THEN it exits 2 showing the real digest and deletes nothing (Rule 33)."""
        sha = self.purge_sha()
        before = self.tree()
        for approval in ("cd" * 32, sha[:63], None):
            with self.subTest(approval=approval):
                args = ["--approved-sha256", approval] if approval else []
                code, _out, err = self.w.main("purge", BATCH, "--apply", *args)
                self.assertEqual((code, sha in err, self.tree()), (2, True, before))

    def test_rule41_purge_deletes_the_approved_set_without_the_freshness_evidence_and_writes_the_results(self):
        """GIVEN a staged batch with rejects-summary.md removed
        WHEN purge --apply runs with valid uppercase approval
        THEN it deletes staged files, writes purge CSV, and is idempotent (Rules 33, 41)."""
        os.remove(self.summary)  # rule 33: purge skips the freshness test
        code, _out, err = self.w.main("purge", BATCH, "--apply", "--approved-sha256", self.purge_sha().upper())
        self.assertEqual((code, err), (0, ""))
        self.assertFalse(any(os.path.exists(self.staged(p)) for p in (self.first[0], *self.first[3], self.second[0])))
        self.assertEqual([row["state"] for row in self.csv_rows(f"purge-{BATCH}.csv")], ["purged"] * 3)
        self.assertEqual(self.w.main("purge", BATCH, "--apply", "--approved-sha256", self.purge_sha())[0], 0)

    def test_rule33_purge_refuses_in_the_order_roots_approval_lightroom_coverage(self):
        """GIVEN simultaneous archive-root, approval, Lightroom, and coverage failures
        WHEN purge --apply runs
        THEN refusals trigger in the order roots, approval, Lightroom, coverage (Rule 33)."""
        sha = self.purge_sha()
        config = os.path.join(self.w.base, "work", "config.json")
        with open(config, encoding="utf-8") as handle:
            cfg = json.load(handle)
        cfg["catalog_roots"] = [os.path.join(self.w.tmp, "gone")]  # not connected now: coverage incomplete
        with open(config, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(cfg, handle)
        root, hidden = self.w.archive_roots[1], self.w.archive_roots[1] + "-hidden"
        os.rename(root, hidden)
        got = []
        for active in (("roots", "approval", "lightroom"), ("approval", "lightroom"), ("lightroom",), ()):
            if "roots" not in active and not os.path.isdir(root):
                os.rename(hidden, root)
            procs = ["Lightroom.exe"] if "lightroom" in active else []
            with self.keywords(processes=lambda procs=procs: procs):
                code, _out, err = self.w.main("purge", BATCH, "--apply", "--approved-sha256",
                                              "cd" * 32 if "approval" in active else sha)
            got.append((code, sha in err))
        self.assertEqual(got, [(2, False), (2, True), (3, False), (4, False)])

    def _db_path(self):
        return os.path.join(self.w.base, "work", "lrclean.sqlite")

    def _assert_phase1_precedes_open(self, invoke):
        db = self._db_path()
        hidden = self.w.archive_roots[1] + "-hidden"
        os.rename(self.w.archive_roots[1], hidden)
        try:
            self.assertEqual((invoke()[0], os.path.exists(db)), (2, False))
        finally:
            os.rename(hidden, self.w.archive_roots[1])
        with self.keywords(processes=lambda: ["Lightroom.exe"]):
            self.assertEqual((invoke()[0], os.path.exists(db)), (3, False))

    def _assert_no_drive_refuses_apply_before_effects(self, cmd, purge_sha=None):
        """Use an approved list or journal and a simulated share to observe the Rule 33 refusal."""
        share = r"\\fixture\share\photos"
        journal = Path(self.journal())

        def on_share(path):
            return os.path.join(share, os.path.relpath(path, self.w.photo_root))

        if cmd == "stage":
            _, size, stamp, _, _, dests, _ = self.second
            source = on_share(self.second[0])
            self.list_path, self.sha = self.removal_list([(source, size, stamp, (), 0, dests, "")])
            command = [cmd, self.list_path, "--apply", "--approved-sha256", self.sha]
            evidence = self.list_path
            self.assertFalse(journal.exists())
        else:
            lines = [json.loads(line) for line in journal.read_text(encoding="utf-8").splitlines()]
            self.assertTrue(any(line.get("state") == "staged" for line in lines))
            for line in lines:
                if "original" in line:
                    line["original"] = on_share(line["original"])
            journal.write_text("".join(json.dumps(line) + "\n" for line in lines),
                               encoding="utf-8", newline="\n")
            command = [cmd, BATCH, "--apply", "--approved-sha256", purge_sha]
            evidence = str(journal)

        def stat(path):
            if path == share:
                return SimpleNamespace(st_mode=stat_module.S_IFDIR)
            return self.w.stat(path)

        config = Path(self.w.base, "work", "config.json")
        parsed = json.loads(config.read_text(encoding="utf-8"))
        parsed["photo_root"] = share
        config.write_text(json.dumps(parsed), encoding="utf-8", newline="\n")
        before = self.tree()
        observed_stat = mock.Mock(side_effect=stat)
        opener = mock.Mock(wraps=self.w.opener)
        writes = {name: mock.Mock(side_effect=AssertionError(name))
                  for name in ("append", "write", "rename", "remove", "rmdir", "makedirs")}
        with self.keywords(stat=observed_stat, opener=opener, **writes), \
                mock.patch.object(store, "connect", wraps=store.connect) as create, \
                mock.patch.object(store, "open_existing", wraps=store.open_existing) as existing:
            code, _out, err = self.w.main(*command)
        self.assertEqual(code, 2, err)
        self.assertIn(f"photo_root {share} needs a drive letter", err)
        self.assertNotIn(mock.call(share), observed_stat.call_args_list)
        create.assert_not_called()
        existing.assert_not_called()
        self.assertEqual(opener.call_args_list, [mock.call(evidence)])
        for write in writes.values():
            write.assert_not_called()
        self.assertEqual(self.tree(), before)

    def _assert_older_db_before_lock(self, cmd):
        MoverCase.setUp(self) if cmd == "stage" else self.setUp()
        path = self._db_path()
        purge_sha = self.purge_sha() if cmd == "purge" else None
        synth.downgrade_image_table(path)
        with open(self.catalog + ".lock", "wb"):
            pass
        with open(path, "rb") as handle:
            before_db = handle.read()
        code, _out, err = (self.stage(apply=False) if cmd == "stage"
                           else self.w.main("purge", BATCH, "--apply", "--approved-sha256", purge_sha))
        self.assertEqual((code, "made by an older lrclean" in err), (4, True))
        with open(path, "rb") as handle:
            self.assertEqual(handle.read(), before_db)

    def test_rule33_refusals_without_database_precede_open_and_older_db_precedes_lock(self):
        """GIVEN a missing or older database alongside approval, config (including no-drive), Lightroom, and lock faults,
        WHEN stage or purge runs,
        THEN phase-1 refusals precede exit 4 with no database created, and exit 4 precedes lock exit 3 (Rule 33)."""
        with self.subTest("stage missing db phase 1"):
            MoverCase.setUp(self)
            db = self._db_path()
            os.remove(db)
            self._assert_phase1_precedes_open(lambda: self.stage(apply=False))
            code, _out, err = self.stage(sha="ab" * 32, apply=False)
            self.assertEqual((code, self.sha in err, os.path.exists(db)), (2, True, False))

        with self.subTest("stage apply no drive letter"):
            self._assert_no_drive_refuses_apply_before_effects("stage")

        with self.subTest("purge missing db phase 1 and dry run"):
            self.setUp()
            db = self._db_path()
            purge_sha = self.purge_sha()
            os.remove(db)
            self._assert_phase1_precedes_open(
                lambda: self.w.main("purge", BATCH, "--apply", "--approved-sha256", purge_sha)
            )
            for bad_sha in ("cd" * 32, None):
                args = ["--approved-sha256", bad_sha] if bad_sha else []
                code, _out, err = self.w.main("purge", BATCH, "--apply", *args)
                self.assertEqual((code, purge_sha in err, os.path.exists(db)), (2, True, False))
            code, _out, err = self.w.main("purge", BATCH)
            self.assertEqual((code, "run catalogs first" in err, os.path.exists(db)), (4, True, False))

        with self.subTest("purge apply no drive letter"):
            self._assert_no_drive_refuses_apply_before_effects("purge", purge_sha)

        for cmd in ("stage", "purge"):
            with self.subTest(older_db_before_lock=cmd):
                self._assert_older_db_before_lock(cmd)

    def test_rule42_stage_and_purge_dry_run_and_apply_leave_database_and_wal_byte_identical(self):
        """GIVEN a work database with a crash-left -wal sidecar,
        WHEN stage dry-run, stage --apply, purge dry-run, and purge --apply run,
        THEN all four leave the database and -wal byte-identical while --apply updates journals and files (Rules 31, 42)."""
        MoverCase.setUp(self)
        db_path = os.path.join(self.w.base, "work", "lrclean.sqlite")
        wal_path = db_path + "-wal"
        writer = sqlite3.connect(db_path)
        writer.setconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, True)
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute('INSERT INTO "record" (catalog_id, path_norm, path_orig, via, ext, capture_time, is_sidecar) '
                       "VALUES (1, 'x', 'x', 'absolute', 'ARW', '', 0)")
        writer.commit()
        writer.close()
        self.assertTrue(os.path.exists(wal_path) and os.path.getsize(wal_path) > 0)

        def snap_db():
            with open(db_path, "rb") as h1, open(wal_path, "rb") as h2:
                return h1.read(), h2.read()

        before = snap_db()
        self.assertEqual(self.stage(apply=False)[0], 0)
        self.assertEqual(snap_db(), before)
        self.assertEqual(self.stage(apply=True)[0], 0)
        self.assertEqual(snap_db(), before)
        self.assertTrue(os.path.exists(self.journal()))
        self.assertTrue(os.path.exists(self.staged(self.first[0])))
        sha = self.purge_sha()
        self.assertEqual(snap_db(), before)
        self.assertEqual(self.w.main("purge", BATCH, "--apply", "--approved-sha256", sha)[0], 0)
        self.assertEqual(snap_db(), before)
        self.assertFalse(os.path.exists(self.staged(self.first[0])))

    def test_rule44_an_unplaced_row_is_exit_6_and_the_other_row_is_done(self):
        """GIVEN a staged batch with one row's original restored beside its staged file
        WHEN undo --apply runs
        THEN it exits 6 refusing that row as unplaced and restores the other (Rule 44)."""
        self.unplace_second()
        code, out, _err = self.w.main("undo", BATCH, "--apply")
        self.assertEqual((code, os.path.exists(self.first[0])), (6, True))
        self.assertIn(f"refused {self.second[0]} unplaced", out)
        self.assertTrue(os.path.exists(self.staged(self.second[0])))

    def test_rule44_an_unplaced_row_is_held_by_purge_and_the_other_row_is_purged(self):
        """GIVEN an unplaced row beside a clean staged row
        WHEN purge --apply runs
        THEN it exits 6 holding the unplaced row and purging the clean row (Rule 44)."""
        self.unplace_second()
        self.assertNotEqual(self.second[0], self.staged(self.second[0]))
        code, out, _err = self.w.main("purge", BATCH, "--apply", "--approved-sha256", self.purge_sha())
        self.assertEqual(code, 6)
        self.assertIn(f"held {self.second[0]} unplaced\n    {self.second[0]}\n", out)
        self.assertFalse(os.path.exists(self.staged(self.first[0])))
        self.assertEqual([(row["state"], row["reason"]) for row in self.csv_rows(f"purge-{BATCH}.csv")],
                         [("purged", ""), ("purged", ""), ("held", "unplaced")])

    def test_rule44_an_invalid_journal_line_is_exit_2_for_undo_and_purge_and_changes_nothing(self):
        """GIVEN a journal ending with non-JSON text
        WHEN undo --apply or purge --apply runs
        THEN both exit 2 naming the bad line and change nothing (Rule 44)."""
        sha = self.purge_sha()  # the right approval, taken before the bad line: only the line can refuse purge
        with open(self.journal(), "ab") as handle:
            handle.write(b"not json\n")
        before = self.tree()
        for argv in (["undo", BATCH, "--apply"], ["purge", BATCH, "--apply", "--approved-sha256", sha]):
            with self.subTest(command=argv[0]):
                code, _out, err = self.w.main(*argv)
                self.assertEqual((code, self.tree()), (2, before))
                self.assertRegex(err, r"invalid journal line \d+")

    def journal_lines(self):
        with open(self.journal(), encoding="utf-8") as handle:
            return [json.loads(line) for line in handle]

    def write_journal(self, lines):
        with open(self.journal(), "w", encoding="utf-8", newline="\n") as handle:
            handle.writelines(json.dumps(line) + "\n" for line in lines)

    def append_begin_of_second(self, op):
        """A `begin` of `op` for the second row's reject, with no `end`: a step cut short."""
        lines = self.journal_lines()
        begin = next(line for line in lines if line["event"] == "begin" and line["original"] == self.second[0])
        self.write_journal(lines + [{**{k: v for k, v in begin.items() if k != "family"}, "op": op}])

    @contextlib.contextmanager
    def looks(self, path, fail_first=False):
        """The `stat` calls on `path`; with `fail_first` the first one raises, as a lock or a flaky drive does."""
        calls, real = [], self.w.stat

        def stat(target):
            if os.path.normcase(target) == os.path.normcase(path):
                calls.append(target)
                if fail_first and len(calls) == 1:
                    raise PermissionError(target)
            return real(target)
        with self.keywords(stat=stat):
            yield calls

    def test_rule41_an_entry_the_first_look_could_not_place_is_out_of_the_digest_and_the_deletion(self):
        """GIVEN a row with an open purge step whose original stat raises PermissionError on first look
        WHEN purge dry-run and --apply run
        THEN it stays unplaced out of the digest and deletion (Rule 41)."""
        self.append_begin_of_second("purge")
        with self.looks(self.second[0], fail_first=True):
            sha = self.purge_sha()
        with self.looks(self.second[0], fail_first=True):  # the error comes at the first look only
            code, out, _err = self.w.main("purge", BATCH, "--apply", "--approved-sha256", sha)
        self.assertEqual(code, 6)
        self.assertIn(f"held {self.second[0]} unplaced", out)
        self.assertTrue(os.path.exists(self.staged(self.second[0])))
        self.assertFalse(os.path.exists(self.staged(self.first[0])))
        self.assertEqual(self.starts()[-1]["purge_sha256"], sha)

    def test_rule41_each_purge_command_places_each_entry_once(self):
        """GIVEN a row with an open purge step
        WHEN purge dry-run or --apply runs
        THEN stat is called once per entry rather than re-placed (Rule 41)."""
        self.append_begin_of_second("purge")
        sha = self.purge_sha()
        for argv in (["purge", BATCH], ["purge", BATCH, "--apply", "--approved-sha256", sha]):
            with self.subTest(apply="--apply" in argv), self.looks(self.second[0]) as calls:
                self.w.main(*argv)
                self.assertEqual(len(calls), 1)

    def test_rule39_a_row_with_no_usable_family_is_exit_2_for_purge_and_undo_restores_as_before(self):
        """GIVEN any row begin line with missing, zero, string, or undersized family
        WHEN purge --apply runs
        THEN it exits 2 deleting nothing and advising undo, while undo still restores (Rule 39)."""
        sha = self.purge_sha()
        original = self.journal_lines()
        rows_at = [i for i, line in enumerate(original) if line["event"] == "begin" and "family" in line]
        at = rows_at[0]
        self.assertGreater(len(rows_at), 1)
        for name, family in (("missing", None), ("zero", 0), ("string", "2"), ("below the row's files", 1)):
            for bad in rows_at:  # each row in turn, the others valid: no check of the first row only
                files = sum(line["event"] == "begin" and line["row"] == original[bad]["row"] for line in original)
                if family == 1 and files == 1:
                    continue  # a family of 1 is not below a row of one file
                with self.subTest(name, bad_line=bad):
                    lines = [dict(line) for line in original]
                    lines[bad].pop("family")
                    if family is not None:
                        lines[bad]["family"] = family
                    self.write_journal(lines)
                    before = self.tree()
                    code, _out, err = self.w.main("purge", BATCH, "--apply", "--approved-sha256", sha)
                    self.assertEqual((code, self.tree()), (2, before))
                    self.assertIn("family", err)
                    self.assertRegex(err, r"(?is)no valid file count.*nothing was deleted.*\bundo\b")
        lines = [dict(line) for line in original]
        lines[at].pop("family")
        self.write_journal(lines)  # undo never reads `family`: it is the way back from such a journal
        code, out, _err = self.w.main("undo", BATCH, "--apply")
        self.assertEqual((code, self.rows_in(out, "restored")), (0, 2))

    def test_rule41_purge_holds_an_open_stage_or_restore_step_with_its_file_in_staging(self):
        """GIVEN an open stage or restore step on disk or in staging
        WHEN purge runs
        THEN files at original show nothing to purge, files in staging hold as family_incomplete, and undo clears them (Rule 41)."""
        self.assertEqual(self.w.main("undo", BATCH, "--apply")[0], 0)
        restored = self.journal_lines()
        self.append_begin_of_second("stage")  # a stage step with no `end`; its file is at the original
        code, out, _err = self.w.main("purge", BATCH)
        self.assertEqual(code, 0)  # never carried out: nothing to purge and nothing to undo
        self.assertRegex(out, r"(?is)nothing to purge.*never carried out.*original path")
        self.assertNotRegex(out, r"(?i)\bundo\b.*places")

        source = self.second[0]
        staged = self.staged(source)
        self.assertNotEqual(staged, source)
        advice = "an open stage or restore step remains in staging; run undo to check or restore it, or inspect the journal"
        for op in ("stage", "restore"):
            with self.subTest(op=op):
                os.replace(source, staged)
                code, out, err = self.w.main("purge", BATCH)
                self.assertEqual(code, 6)
                self.assertIn(f"held {source} family_incomplete\n    {staged}\n", out)
                self.assertEqual(out.splitlines().count(advice), 1)
                self.assertLess(out.index(f"held {source}"), out.index(advice))
                self.assertIn("1 row(s) held", err)
                self.assertIn("files that --apply would delete:\ntotal 0 bytes would be freed", out)
                self.assertIn(hashlib.sha256(b"").hexdigest(), out)
            if op == "stage":
                self.write_journal(restored)
                os.replace(staged, source)
                self.append_begin_of_second("restore")

        results_name = f"purge-{BATCH}.csv"
        code, out, err = self.w.main("purge", BATCH, "--apply", "--approved-sha256", self.purge_sha())
        self.assertEqual(code, 6)
        self.assertIn(f"held {source} family_incomplete\n    {staged}\n", out)
        self.assertIn("1 row(s) held", err)
        self.assertTrue(os.path.exists(staged))
        self.assertFalse(os.path.exists(source))
        row, = self.csv_rows(results_name)
        self.assertEqual((row["source"], row["state"], row["reason"]), (source, "held", "family_incomplete"))
        self.assertIn(f"batch {BATCH}", out)
        self.assertIn(f"journal {self.journal()}", out)
        self.assertIn(f"results {os.path.join(self.out, results_name)}", out)

        self.assertEqual(self.w.main("undo", BATCH, "--apply")[0], 0)
        self.assertTrue(os.path.exists(source))
        self.assertFalse(os.path.exists(staged))
        code, out, _err = self.w.main("purge", BATCH)
        self.assertEqual(code, 0)
        self.assertIn(f"no file of batch {BATCH} is staged any more", out)

        with self.subTest("family_incomplete with only sibling in staging keeps original"):
            main, sidecar = self.first[0], self.first[3][0]
            self.assertNotEqual(main, self.staged(main))
            lines = self.journal_lines()
            begin = next(line for line in lines if line["event"] == "begin" and line["original"] == sidecar)
            self.write_journal(lines + [{**{k: v for k, v in begin.items() if k != "family"}, "op": "stage"}])
            os.replace(sidecar, self.staged(sidecar))
            for argv in (["purge", BATCH], ["purge", BATCH, "--apply", "--approved-sha256", self.purge_sha()]):
                code, out, _err = self.w.main(*argv)
                self.assertEqual(code, 6)
                self.assertIn(f"held {main} family_incomplete\n    {main}\n", out)

        with self.subTest("open step with changed staged file_index refuses undo and purge preserves bytes (A3-3)"):
            for op in ("stage", "restore"):
                with self.subTest(op=op):
                    self.setUp()
                    self.assertEqual(self.w.main("undo", BATCH, "--apply")[0], 0)
                    src = self.second[0]
                    dst = self.staged(src)
                    real_ino = os.stat(src).st_ino
                    new_ino = real_ino + 1
                    self.assertNotEqual(new_ino, real_ino)
                    self.append_begin_of_second(op)
                    os.replace(src, dst)
                    self.w.ids[dst] = (None, new_ino)
                    for argv in (["undo", BATCH], ["undo", BATCH, "--apply"]):
                        code, out, _err = self.w.main(*argv)
                        self.assertEqual(code, 6)
                        self.assertIn("staged_changed", out)
                        self.assertTrue(os.path.exists(dst) and not os.path.exists(src))
                    for argv in (["purge", BATCH], ["purge", BATCH, "--apply", "--approved-sha256", self.purge_sha()]):
                        code, out, _err = self.w.main(*argv)
                        self.assertEqual(code, 6)
                        self.assertIn("family_incomplete", out)
                        self.assertIn(advice, out)
                        self.assertNotIn("undo places", out)
                        self.assertTrue(os.path.exists(dst))
                        self.assertTrue(all(os.path.exists(d) for d in self.second[5]))

    def test_rule40_undo_of_a_stage_step_that_never_ran_skips_the_row_and_says_why(self):
        """GIVEN an open stage begin line whose file never left original
        WHEN undo dry-run or --apply runs
        THEN it exits 0, skips the row explaining it never moved, and keeps the original (Rule 40)."""
        self.assertEqual(self.w.main("undo", BATCH, "--apply")[0], 0)
        self.append_begin_of_second("stage")  # the stalled stage: begun, its rename never ran
        for argv in (["undo", BATCH], ["undo", BATCH, "--apply"]):
            with self.subTest(command=argv):
                code, out, _err = self.w.main(*argv)
                self.assertEqual(code, 0)
                self.assertRegex(out, rf"(?m)^\d+ skipped {re.escape(self.second[0])} \S+")
                self.assertRegex(out, r"(?im)^\S+: .*never moved.*nothing to restore")
                self.assertTrue(os.path.exists(self.second[0]))

    def test_rule44_a_failed_rename_back_stops_undo_with_exit_6_naming_the_journal(self):
        """GIVEN rename raising OSError during undo --apply
        WHEN undo runs
        THEN it stops with exit 6 naming the journal and error (Rule 44)."""
        def refuse(src, dst):
            raise OSError("rename refused")
        with mock.patch.object(self.w, "rename", refuse):
            code, _out, err = self.w.main("undo", BATCH, "--apply")
        self.assertEqual(code, 6)
        self.assertIn(self.journal(), err)
        self.assertIn("rename refused", err)

    def test_rule44_an_oserror_of_a_remove_stops_purge_with_exit_6_naming_the_journal(self):
        """GIVEN remove raising OSError during purge --apply
        WHEN purge runs
        THEN it stops with exit 6 naming the journal and keeps staged files (Rule 44)."""
        sha = self.purge_sha()

        def refuse(path):
            raise OSError("remove refused")
        with self.keywords(remove=refuse):
            code, _out, err = self.w.main("purge", BATCH, "--apply", "--approved-sha256", sha)
        self.assertEqual(code, 6)
        self.assertIn(self.journal(), err)
        self.assertTrue(os.path.exists(self.staged(self.first[0])))

    def starts(self):
        with open(self.journal(), encoding="utf-8") as handle:
            return [json.loads(line) for line in handle if json.loads(line)["event"] == "start"]

    def test_rule41_the_start_line_of_purge_holds_the_purge_set_the_owner_approved(self):
        """GIVEN an approved purge --apply run
        WHEN it finishes
        THEN the journal purge start line records the batch and lowercase purge_sha256 (Rule 41)."""
        sha = self.purge_sha()
        self.assertEqual(self.w.main("purge", BATCH, "--apply", "--approved-sha256", sha.upper())[0], 0)
        starts = self.starts()
        self.assertEqual([start["op"] for start in starts], ["stage", "purge"])
        self.assertEqual((starts[1]["batch"], starts[1]["purge_sha256"]), (BATCH, sha))

    def test_rule41_the_start_line_of_undo_names_its_op_and_batch(self):
        """GIVEN an undo --apply run
        WHEN it finishes
        THEN the journal start line records op undo and its batch (Rule 41)."""
        self.assertEqual(self.w.main("undo", BATCH, "--apply")[0], 0)
        starts = self.starts()
        self.assertEqual([(start["op"], start["batch"]) for start in starts], [("stage", BATCH), ("undo", BATCH)])

    def test_rule33_a_journal_original_outside_photo_root_is_exit_2_for_purge_and_deletes_nothing(self):
        """GIVEN a journal entry whose original path lies outside photo_root
        WHEN purge --apply runs
        THEN it exits 2 naming the violation and deletes nothing (Rule 33)."""
        outside = os.path.join(self.w.archive_roots[0], "elsewhere.ARW")
        with open(self.journal(), encoding="utf-8") as handle:
            lines = [json.loads(line) for line in handle]
        for line in lines:
            if line.get("original") == self.second[0]:
                line["original"] = outside
        with open(self.journal(), "w", encoding="utf-8", newline="\n") as handle:
            handle.writelines(json.dumps(line) + "\n" for line in lines)
        ctx = self.w.ctx()
        sha = mover_purge.purge_sha256(
            mover_purge.look_all(mover_journal.entries(mover_journal.read_journal(self.journal(), ctx)), ctx))
        before = self.tree()
        code, _out, err = self.w.main("purge", BATCH, "--apply", "--approved-sha256", sha)
        self.assertEqual((code, self.tree()), (2, before))
        self.assertIn("outside photo_root", err)

    def test_rule33_purge_with_two_archive_roots_on_one_volume_is_exit_2_and_deletes_nothing(self):
        """GIVEN two archive roots on one volume
        WHEN purge --apply runs
        THEN it exits 2 naming archive_roots and deletes nothing (Rule 33)."""
        sha = self.purge_sha()
        before = self.tree()
        with self.keywords(volume_of=lambda path: "one"):
            code, _out, err = self.w.main("purge", BATCH, "--apply", "--approved-sha256", sha)
        self.assertEqual((code, self.tree()), (2, before))
        self.assertIn("archive_roots", err)

    def test_linked_archive_root_refuses_stage_and_purge_while_undo_still_restores(self):
        """GIVEN a staged batch and a directory junction configured in archive_roots (plus linked non-undo roots),
        WHEN stage, purge, and undo --apply run,
        THEN stage and purge exit 2 naming archive_roots without touching files, while undo restores all rows."""
        sha = self.purge_sha()
        target = os.path.join(self.w.tmp, "arch-real")
        link = os.path.join(self.w.tmp, "arch-link")
        os.makedirs(target)
        synth.make_junction(self, link, target)
        cfg_path = os.path.join(self.w.base, "work", "config.json")
        with open(cfg_path, encoding="utf-8") as handle:
            cfg = json.load(handle)
        with open(cfg_path, "w", encoding="utf-8", newline="\n") as handle:
            json.dump({**cfg, "archive_roots": [link, self.w.archive_roots[1]]}, handle)
        for argv in (["stage", self.list_path, "--approved-sha256", self.sha],
                     ["purge", BATCH, "--apply", "--approved-sha256", sha]):
            with self.subTest(refused=argv[0]), self.keywords(is_link=mover_seams.REAL.is_link):
                before = self.tree()
                code, _out, err = self.w.main(*argv)
                self.assertEqual((code, self.tree()), (2, before), err)
                for expected in ("archive_roots", link, target):
                    self.assertIn(expected, err)
        # undo checks no configured root (neither archive_roots nor required roots) so recovery succeeds
        cat_target = os.path.join(self.w.tmp, "cat-real")
        cat_link = os.path.join(self.w.tmp, "cat-link")
        os.makedirs(cat_target)
        synth.make_junction(self, cat_link, cat_target)
        with open(cfg_path, "w", encoding="utf-8", newline="\n") as handle:
            json.dump({**cfg, "archive_roots": [link, self.w.archive_roots[1]], "catalog_roots": [cat_link]}, handle)
        with self.keywords(is_link=mover_seams.REAL.is_link):
            code, out, err = self.w.main("undo", BATCH, "--apply")
        self.assertEqual((code, err, self.rows_in(out, "restored")), (0, "", 2))
        self.assertTrue(os.path.exists(self.first[0]) and os.path.exists(self.second[0]))

    def test_rule44_a_stall_of_purge_is_exit_5_and_deletes_nothing(self):
        """GIVEN a stat call stalling past --stall-seconds during purge --apply
        WHEN purge stalls
        THEN it exits 5 naming batch and journal on stderr and deletes nothing (Rules 43, 44)."""
        sha = self.purge_sha()
        target = self.staged(self.first[0])
        patch, finish = self.stall_on(target)
        with patch:
            code, out, err = self.w.main("purge", BATCH, "--apply", "--approved-sha256", sha,
                                         "--stall-seconds", "10")
        finish()
        self.assertEqual((code, self.w.aborted, os.path.exists(target)), (5, [5], True))
        for line in (f"batch {BATCH}", f"journal {self.journal()}"):
            self.assertIn(line, err)
            self.assertNotIn(line, out)
        self.assertFalse(os.path.exists(os.path.join(self.out, f"purge-{BATCH}.csv")))

    def test_rule43_purge_names_the_batch_and_journal_on_stderr_before_abort(self):
        """GIVEN a stall during purge --apply
        WHEN purge aborts
        THEN batch and journal appear on stderr before abort and not on stdout (Rule 43)."""
        argv = ["purge", BATCH, "--apply", "--approved-sha256", self.purge_sha(), "--stall-seconds", "10"]
        code, err, out, journal_exists = self.ended_by_a_stall(argv, self.staged(self.first[0]))
        batch, journal = f"batch {BATCH}", f"journal {self.journal()}"
        self.assertEqual(code, 5)
        self.assertTrue(journal_exists)
        self.assertEqual(err, f"{batch}\n{journal}\n")
        self.assertNotIn(batch, out)
        self.assertNotIn(journal, out)

    def test_rule44_a_bad_batch_a_missing_journal_and_a_journal_without_a_start_line_are_exit_2(self):
        """GIVEN an invalid batch name, missing journal, or journal lacking a start line
        WHEN undo or purge runs
        THEN it exits 2 and changes nothing (Rule 44)."""
        other = "20260102T000000Z"
        with open(self.journal(other), "w", encoding="utf-8", newline="\n") as handle:
            handle.write(json.dumps({"event": "stalled", "at": "t"}) + "\n")
        shutil.copy(self.journal(), self.journal("nonsense"))  # a real journal under a name that is no batch
        before = self.tree()
        for batch in ("nonsense", "../x", "20260103T000000Z", other):
            for argv in (["undo", batch, "--apply"], ["purge", batch, "--apply", "--approved-sha256", self.sha]):
                with self.subTest(batch=batch, command=argv[0]):
                    self.assertEqual((self.w.main(*argv)[0], self.tree()), (2, before))

class MoverOutputTests(MoverCase):
    """RC-95: what a person reads to carry on: the batch, the files, the total, the reasons."""

    def files(self):
        return (self.first[0], *self.first[3], self.second[0])

    def test_stage_apply_ends_with_the_batch_the_journal_and_the_results_file(self):
        """GIVEN a clean stage --apply run
        WHEN it finishes
        THEN stdout names the batch, journal path, and stage results CSV (RC-95)."""
        code, out, _err = self.stage()
        self.assertEqual(code, 0)
        self.assertIn(f"batch {BATCH}", out)
        self.assertIn(self.journal(), out)
        self.assertIn(os.path.join(self.out, f"stage-{BATCH}.csv"), out)

    def test_stage_dry_run_and_apply_list_every_file_of_every_row_sidecars_included(self):
        """GIVEN a stage dry-run or --apply
        WHEN it runs
        THEN stdout lists every file of every row including sidecars (RC-95)."""
        for apply in (False, True):  # the dry run changes nothing, so the apply that follows is the first batch
            code, out, _err = self.stage(apply=apply)
            self.assertEqual(code, 0)
            for path in self.files():
                with self.subTest(apply=apply, path=path):
                    self.assertIn(f"    {path}", out)

    def test_a_held_row_ends_with_a_stderr_line_and_one_sentence_for_its_reason_code(self):
        """GIVEN two rows held for the same reason during stage --apply
        WHEN it finishes
        THEN stderr reports 2 held rows and stdout explains the reason code once (RC-95)."""
        os.utime(self.first[3][0], ns=(MTIME, MTIME))
        os.utime(self.second[0], ns=(MTIME, MTIME))  # two rows held for the one reason
        code, out, err = self.stage()
        self.assertEqual(code, 6)
        self.assertRegex(err, r"^2 row")
        self.assertEqual(err.splitlines()[-1],
                         f"read out/stage-{BATCH}.csv for each row; held rows stay where they are")
        self.assertEqual(self.rows_in(out, "held"), 2)
        self.assertEqual(sum(line.startswith("changed:") for line in out.splitlines()), 1)

    def test_a_clean_run_writes_nothing_to_stderr_and_no_reason_sentence(self):
        """GIVEN a clean stage --apply run
        WHEN it finishes
        THEN stderr is empty and stdout omits hold reason sentences (RC-95)."""
        code, out, err = self.stage()
        self.assertEqual((code, err), (0, ""))
        self.assertNotIn("changed:", out)

    def test_an_unknown_only_says_the_row_is_named_by_its_source_as_written(self):
        """GIVEN a relative path passed to --only
        WHEN stage runs
        THEN it exits 2 explaining that rows are matched by full source path (RC-95)."""
        code, _out, err = self.stage("--only", "shoot-a/IMG_0002.ARW", apply=False)
        self.assertEqual(code, 2)
        self.assertIn("shoot-a/img_0002.arw", err)
        self.assertIn("source", err)
        self.assertIn("full path", err)

    def staged_files(self):
        return [self.staged(path) for path in self.files()]

    def test_undo_apply_ends_with_the_batch_and_the_journal(self):
        """GIVEN a staged batch
        WHEN undo --apply runs
        THEN stdout names the batch and journal path (RC-95)."""
        self.stage()
        code, out, _err = self.w.main("undo", BATCH, "--apply")
        self.assertEqual(code, 0)
        self.assertIn(f"batch {BATCH}", out)
        self.assertIn(self.journal(), out)

    def test_undo_dry_run_prints_each_rename_and_each_refusal(self):
        """GIVEN a staged batch with and without an unplaced row
        WHEN undo dry-run runs
        THEN it prints each rename arrow and each unplaced refusal (RC-95)."""
        self.stage()
        code, out, _err = self.w.main("undo", BATCH)
        self.assertEqual(code, 0)
        for path in self.files():
            with self.subTest(path=path):
                self.assertIn(f"{self.staged(path)} -> {path}", out)
        self.unplace_second()
        code, out, err = self.w.main("undo", BATCH)
        self.assertEqual(code, 6)
        self.assertIn(f"refused {self.second[0]} unplaced", out)
        self.assertRegex(err, r"^1 row")
        self.assertEqual(sum(line.startswith("unplaced:") for line in out.splitlines()), 1)

    def test_undo_where_every_row_is_refused_and_still_staged_prints_no_nothing_to_undo(self):
        """GIVEN all staged rows modified in staging so every row is refused
        WHEN undo dry-run runs
        THEN it exits 6 reporting 2 refused rows without printing nothing to undo (RC-95)."""
        self.stage()
        for path in (self.first[0], self.second[0]):
            os.utime(self.staged(path), ns=(MTIME, MTIME))  # the staged file is no longer the one that was staged
        code, out, err = self.w.main("undo", BATCH)
        self.assertEqual(code, 6)
        self.assertEqual(self.rows_in(out, "refused"), 2)
        self.assertRegex(err, r"^2 row")
        self.assertNotIn("nothing to undo", out)

    def test_undo_of_a_finished_batch_says_there_is_nothing_to_do_and_gives_no_apply_hint(self):
        """GIVEN an already undone batch
        WHEN undo dry-run runs
        THEN it exits 0 saying nothing to undo without suggesting --apply (RC-95)."""
        self.stage()
        self.w.main("undo", BATCH, "--apply")
        code, out, _err = self.w.main("undo", BATCH)
        self.assertEqual(code, 0)
        self.assertIn("nothing to undo", out)
        self.assertNotIn("--apply", out)

    def test_purge_dry_run_lists_every_staged_file_with_its_bytes_the_total_and_the_sha(self):
        """GIVEN a staged batch
        WHEN purge dry-run runs
        THEN stdout lists every staged file with byte size, total bytes, and the single purge-set SHA-256 (RC-95)."""
        self.stage()
        code, out, _err = self.w.main("purge", BATCH)
        self.assertEqual(code, 0)
        sizes = {path: os.path.getsize(path) for path in self.staged_files()}
        self.assertEqual(len(sizes), 3)  # the sidecar is a file of the set too
        for path, size in sizes.items():
            with self.subTest(path=path):
                self.assertIn(f"    {path} {size} bytes", out)
        self.assertEqual(int(re.search(r"total (\d+) bytes", out).group(1)), sum(sizes.values()))
        self.assertEqual(re.findall(r"[0-9a-f]{64}", out), [self.purge_sha()])  # the set's SHA-256, printed once

    def test_the_purge_dry_run_heads_the_delete_list_and_says_contents_are_hashed_only_with_apply(self):
        """GIVEN a staged batch
        WHEN purge dry-run runs
        THEN it heads the deletion list and notes contents are hashed only with --apply (RC-95)."""
        self.stage()
        code, out, _err = self.w.main("purge", BATCH)
        self.assertEqual(code, 0)
        first_file = min(out.index(f"    {path} ") for path in self.staged_files())
        self.assertRegex(out[:first_file], r"(?m)^files that --apply would delete:$")
        self.assertRegex(out, r"(?i)hashed only with --apply.*hold a row marked would_purge")

    def test_purge_dry_run_totals_only_the_would_purge_files_and_lists_held_files_apart(self):
        """GIVEN one staged row modified so it is held and one clean row
        WHEN purge dry-run runs
        THEN total counts only would_purge bytes, held files appear after, and SHA-256 still covers the full set (RC-95)."""
        self.stage()
        os.utime(self.staged(self.first[0]), ns=(MTIME, MTIME))  # row 1 is held: its staged file changed
        code, out, _err = self.w.main("purge", BATCH)
        self.assertEqual(code, 6)
        self.assertIn(f"held {self.first[0]} staged_changed\n    {self.staged(self.first[0])}\n", out)
        kept = os.path.getsize(self.staged(self.second[0]))
        self.assertEqual(int(re.search(r"total (\d+) bytes", out).group(1)), kept)
        total_at = out.index("total ")
        self.assertLess(out.index(f"    {self.staged(self.second[0])} "), total_at)
        for path in (self.first[0], *self.first[3]):
            with self.subTest(path=path):
                held_at = out.index(f"    {self.staged(path)} ")
                self.assertGreater(held_at, total_at)
        self.assertRegex(out, r"held, not deleted: row 0 staged_changed")
        self.assertRegex(out, r"covers the whole purge set.*held rows' files included")
        self.assertEqual(re.findall(r"[0-9a-f]{64}", out), [self.purge_sha()])

    def test_purge_apply_ends_with_the_batch_the_journal_and_the_results_file(self):
        """GIVEN a clean purge --apply run
        WHEN it finishes
        THEN stdout names the batch, journal path, and purge results CSV (RC-95)."""
        self.stage()
        sha = self.purge_sha()
        code, out, _err = self.w.main("purge", BATCH, "--apply", "--approved-sha256", sha)
        self.assertEqual(code, 0)
        self.assertIn(f"batch {BATCH}", out)
        self.assertIn(self.journal(), out)
        self.assertIn(os.path.join(self.out, f"purge-{BATCH}.csv"), out)

    def test_purge_of_a_finished_batch_says_there_is_nothing_to_do_and_gives_no_approval_hint(self):
        """GIVEN an already purged batch
        WHEN purge dry-run runs
        THEN it exits 0 saying nothing to purge without open-step or --apply hints (RC-95)."""
        self.stage()
        self.w.main("purge", BATCH, "--apply", "--approved-sha256", self.purge_sha())
        code, out, _err = self.w.main("purge", BATCH)
        self.assertEqual(code, 0)
        self.assertIn("nothing to purge", out)
        self.assertNotIn("open stage step", out)
        self.assertNotIn("--apply", out)

    def test_a_held_purge_ends_with_a_stderr_line_and_the_reason_sentence(self):
        """GIVEN an unplaced row during purge --apply
        WHEN it finishes
        THEN stderr reports 1 held row and stdout prints the reason sentence (RC-95)."""
        self.stage()
        self.unplace_second()
        code, out, err = self.w.main("purge", BATCH, "--apply", "--approved-sha256", self.purge_sha())
        self.assertEqual(code, 6)
        self.assertRegex(err, r"^1 row")
        self.assertEqual(sum(line.startswith("unplaced:") for line in out.splitlines()), 1)

class MoverSeamsTests(MoverCase):
    def test_world_main_hands_cli_main_every_seam_of_the_world(self):
        """GIVEN World.main
        WHEN invoked on a mover command
        THEN it forwards all filesystem and I/O seams to cli.main."""
        with mock.patch.object(cli, "main", return_value=0) as patched:
            self.w.main("undo", BATCH)
        keywords = patched.call_args.kwargs
        for name in ("is_link", "remove", "rmdir", "makedirs", "listdir", "append", "write", "rename", "opener"):
            with self.subTest(seam=name):
                self.assertEqual(keywords[name], getattr(self.w, name))

    def test_main_builds_the_seams_the_commands_use_from_its_keywords(self):
        """GIVEN stage, undo, and purge invoked via World.main
        WHEN they execute
        THEN cli.main constructs mover_seams.Seams from keywords and commands use every seam."""
        used = set()
        names = ("is_link", "remove", "rmdir", "makedirs", "listdir", "append", "write", "rename")
        for name in names:
            real = getattr(self.w, name)
            setattr(self.w, name, lambda *a, _n=name, _r=real, **k: used.add(_n) or _r(*a, **k))
        built, real_new_ctx = [], mover_seams.new_ctx
        with mock.patch.object(mover_seams, "new_ctx",
                               lambda seams, *rest: built.append(seams) or real_new_ctx(seams, *rest)):
            self.assertEqual(self.stage()[0], 0)
            self.assertEqual(self.w.main("undo", BATCH)[0], 0)
            os.remove(self.summary)
            sha = self.purge_sha()
            self.assertEqual(self.w.main("purge", BATCH, "--apply", "--approved-sha256", sha)[0], 0)
        self.assertEqual(used, set(names))
        self.assertTrue(built)
        for seams in built:  # all 14 fields are the World's (the wrapped ones included)
            for field in mover_seams.Seams._fields:
                with self.subTest(seam=field):
                    self.assertEqual(getattr(seams, field), getattr(self.w.seams(), field))

EXTENDED = "\\\\?\\"
FILE_LIMIT, FOLDER_LIMIT = 260, 248  # an unprefixed path this long fails on a machine without long-path support

class LongPathTests(MoverCase):
    def refusing(self, links=(), **replaced):
        """The World's path seams, each refusing an unprefixed path at the MAX_PATH limits and taking the prefix off.

        `links` holds plain folder paths that are junctions; is_link sees them only through a path it can open."""
        def wrap(name, limit):
            real = getattr(self.w, name)

            def call(*args, **kwargs):
                for path in args:
                    if not path.startswith(EXTENDED) and len(path) >= limit:
                        raise FileNotFoundError(path)
                return real(*(path.removeprefix(EXTENDED) for path in args), **kwargs)
            return call
        limits = {"stat": FILE_LIMIT, "rename": FILE_LIMIT, "remove": FILE_LIMIT, "rmdir": FOLDER_LIMIT,
                  "makedirs": FOLDER_LIMIT, "listdir": FOLDER_LIMIT}
        link = self.w.is_link  # the real one reads a path it cannot open as no link
        reads = lambda path: path.startswith(EXTENDED) or len(path) < FOLDER_LIMIT  # noqa: E731
        seen = lambda path: reads(path) and (path.removeprefix(EXTENDED) in links or link(path.removeprefix(EXTENDED)))  # noqa: E731
        return self.keywords(**replaced, **{name: wrap(name, limit) for name, limit in limits.items()}, is_link=seen)

    def deep_reject(self):
        """A reject under six folders of 40 characters: the original passes 260, the staged folders pass 248 and 260."""
        folders = [chr(ord("a") + n) * 40 for n in range(6)]
        reject = self.w.add("/".join(["shoot-a", *folders, "IMG_0001.ARW"]), b"long", MTIME)
        self.w.archive(reject)
        dests = tuple(os.path.join(root, os.path.relpath(reject, self.w.photo_root)) for root in self.w.archive_roots)
        row = (reject, os.stat(reject).st_size, MTIME, (), 0, dests, "")
        self.list_path, self.sha = self.removal_list([row])
        staged = self.staged(reject)
        self.assertGreater(len(os.path.dirname(reject)), FILE_LIMIT - 20)
        self.assertGreater(len(reject), FILE_LIMIT)
        self.assertGreater(len(os.path.dirname(staged)), FILE_LIMIT)
        return reject, staged

    def test_rc108_a_deep_path_goes_through_stage_undo_stage_and_purge(self):
        """GIVEN paths exceeding Windows MAX_PATH limits
        WHEN stage, undo, stage, and purge run through refusing seams
        THEN all succeed using extended-length prefixes (RC-108)."""
        reject, staged = self.deep_reject()
        with self.refusing():
            self.assertEqual(self.stage()[0], 0)
            self.assertEqual((os.path.exists(reject), os.path.exists(staged)), (False, True))
            self.assertEqual(self.w.main("undo", BATCH, "--apply")[0], 0)
            self.assertEqual((os.path.exists(reject), os.path.exists(staged)), (True, False))
        later = "20260101T000001Z"
        staged = self.staged(reject).replace(BATCH, later)
        with self.refusing(now=lambda: "2026-01-01T00:00:01Z"):  # a batch is staged once: the second stage is a new one
            self.assertEqual(self.stage()[0], 0)
            self.assertEqual((os.path.exists(reject), os.path.exists(staged)), (False, True))
            self.assertEqual(self.w.main("purge", later, "--apply", "--approved-sha256", self.purge_sha(later))[0], 0)
        self.assertFalse(os.path.exists(reject) or os.path.exists(staged))
        left = [name for _folder, _dirs, names in os.walk(os.path.join(self.w.base, "work", "staging")) for name in names]
        self.assertEqual(left, [])
        # _prune runs under suppress(OSError): a folder it could not reach is the only sign of a call without the prefix
        self.assertEqual(os.listdir(os.path.join(self.w.base, "work", "staging", later)), [])

    def test_rc108_a_link_in_a_long_folder_of_the_original_holds_the_undo_and_is_not_nothing_to_undo(self):
        """GIVEN a deep staged file whose original parent folder above 248 chars becomes a link
        WHEN undo --apply runs
        THEN it exits 6 holding parent_link rather than nothing to undo (RC-108)."""
        reject, staged = self.deep_reject()
        links = set()
        with self.refusing(links):
            self.assertEqual(self.stage()[0], 0)
            links.add(os.path.dirname(reject))  # a junction below 248 characters would be read plainly; this one is not
            self.assertGreater(len(os.path.dirname(reject)), FOLDER_LIMIT)
            code, out, _err = self.w.main("undo", BATCH, "--apply")
        self.assertEqual(code, 6)
        self.assertIn("parent_link", out)
        self.assertNotIn("nothing to undo", out)  # the staged file is still there: _is_staged reads the long path
        self.assertEqual((os.path.exists(reject), os.path.exists(staged)), (False, True))

    def test_rc108_a_link_in_a_long_staging_folder_is_not_entered_or_removed_by_the_purge(self):
        """GIVEN a deep staged file whose staging parent folder above 248 chars becomes a link
        WHEN purge --apply runs
        THEN it deletes the file without entering or removing the linked folder (RC-108)."""
        reject, staged = self.deep_reject()
        links = set()
        with self.refusing(links):
            self.assertEqual(self.stage()[0], 0)
            links.add(os.path.dirname(staged))
            self.assertGreater(len(os.path.dirname(staged)), FOLDER_LIMIT)
            self.assertEqual(self.w.main("purge", BATCH, "--apply", "--approved-sha256", self.purge_sha())[0], 0)
        self.assertFalse(os.path.exists(staged))
        self.assertTrue(os.path.isdir(os.path.dirname(staged)))


if __name__ == "__main__":
    unittest.main()

import contextlib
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
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import synth
from lrclean import cli, cli_mover, mover_files, mover_journal, mover_purge, mover_seams, paths, store
from mover_world import BATCH, LINKABLE, MTIME, ListRow, MoverFixture, World, fresh_batch, staged_batch
from test_mover_seams import (CHILD_WAIT, _close_child, _end_child_after, _expect_child_line,
                              _read_child_line, _start_child)


class MoverCase(MoverFixture, unittest.TestCase):
    def setUp(self):
        self.build(self.enterContext(tempfile.TemporaryDirectory()))


class StageCommandTests(MoverCase):
    def test_rule44_a_clean_apply_is_exit_0_and_writes_the_journal_and_the_results_from_it(self):
        """GIVEN a valid approved removal list
        WHEN stage --apply runs cleanly
        THEN it exits 0, stages files, and writes journal and stage CSV (Rule 44)."""
        code, out, err = self.stage()
        self.assertEqual((code, err), (0, ""))
        self.assertIn(self.sha, out)
        files = (self.first.source, *self.first.sidecars, self.second.source)
        self.assertFalse(any(os.path.exists(path) for path in files))
        self.assertTrue(all(os.path.exists(self.staged(path)) for path in (self.first.source, self.second.source)))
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
        def sidecar_changed(fx):  # its sidecar changed since the list
            os.utime(fx.first.sidecars[0], ns=(MTIME, MTIME))
            return contextlib.nullcontext(), "changed", fx.first.sidecars[0]

        def copy_unreadable(fx):  # its first archive copy cannot be opened
            copy, real = fx.first.dests[0], fx.w.opener

            def opener(path):
                if os.path.normcase(path) == os.path.normcase(copy):
                    raise PermissionError(path)
                return real(path)
            return mock.patch.object(fx.w, "opener", opener), "read_error", copy

        for cause in (sidecar_changed, copy_unreadable):
            with self.subTest(cause.__name__), fresh_batch() as fx:
                patch, reason, named = cause(fx)
                self.assertNotEqual(os.path.normcase(named), os.path.normcase(fx.first.source))
                with patch:
                    code, out, _err = fx.stage()
                self.assertEqual(code, 6)
                self.assertIn(f"held {fx.first.source} {reason}", out)
                self.assertIn(f"    {named}", out)  # the held row names the file it is held on
                self.assertIn(f"{reason}: {cli_mover._REASONS[reason]}", out)
                self.assertTrue(os.path.exists(fx.first.source) and os.path.exists(fx.staged(fx.second.source)))
                self.assertEqual([row["state"] for row in fx.csv_rows(f"stage-{BATCH}.csv")], ["staged", "held"])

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
        patch, finish = self.stall_on(self.first.source)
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
            with self.subTest(apply=apply), fresh_batch() as fx:
                argv = ["stage", fx.list_path, "--approved-sha256", fx.sha, "--stall-seconds", "10"]
                if apply:
                    argv.append("--apply")
                code, err, out, journal_exists = fx.ended_by_a_stall(argv, fx.first.source)
                stderr.append(err)
                batch, journal = f"batch {BATCH}", f"journal {fx.journal()}"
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
        self.assertTrue(os.path.exists(self.first.source))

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

    def test_rule32_stage_reads_the_list_itself_for_each_accepted_spelling(self):
        """GIVEN the official removal list, a second file with the literal dotted name beside it holding other
        bytes, and the list spelled plainly, with a trailing dot and with a trailing space,
        WHEN stage dry-runs with each spelling and then with an opener that raises for a trailing-dot spelling,
        THEN each accepted spelling exits 0 with the same output and no run reads the dotted file, while the
        unreadable one exits 2 naming the plain list path without the extended prefix (Rule 32, #21)."""
        literal = self.list_path + "."
        with open(paths.fs_path(literal), "wb") as handle:
            handle.write(b"other bytes\n")
        self.addCleanup(os.remove, paths.fs_path(literal))
        self.assertNotEqual(os.path.abspath(literal), literal)
        spellings = [self.list_path, literal, self.list_path + " "]
        opened = []
        real_opener = self.w.opener

        def opener(path):
            opened.append(path)
            return real_opener(path)

        outputs = []
        for spelling in spellings:
            opened.clear()
            with self.subTest(spelling=spelling), self.keywords(opener=opener):
                code, out, err = self.stage(list_path=spelling, apply=False)
            self.assertEqual((code, err), (0, ""))
            self.assertIn(self.list_path, opened)
            self.assertNotIn(literal, opened)
            self.assertNotIn(self.list_path + " ", opened)
            outputs.append(out)
        self.assertEqual(len(set(outputs)), 1)

        def denied(path):
            raise PermissionError(13, "denied", "\\\\?\\" + path)

        with self.keywords(opener=denied):
            code, _out, err = self.stage(list_path=literal, apply=False)
        self.assertEqual(code, 2)
        self.assertIn(self.list_path, err)
        self.assertNotIn("?\\", err)

    def test_rule32_only_is_repeatable_and_picks_rows_and_an_unknown_name_is_exit_2(self):
        """GIVEN repeatable --only source paths or an unknown path
        WHEN stage runs
        THEN known paths filter rows and an unknown path exits 2 (Rule 32)."""
        code, out, _err = self.stage("--only", self.second.source, "--only", self.first.source, apply=False)
        self.assertEqual((code, self.rows_in(out, "would_stage")), (0, 2))
        code, out, _err = self.stage("--only", self.second.source, apply=False)
        self.assertEqual((code, self.rows_in(out, "would_stage")), (0, 1))
        self.assertEqual(self.stage("--only", os.path.join(self.w.photo_root, "none.ARW"), apply=False)[0], 2)

    def test_rule36_a_sidecar_shared_with_a_row_only_leaves_out_holds_the_selected_row(self):
        """GIVEN a sidecar shared between a selected row and a row omitted by --only
        WHEN stage --apply runs
        THEN it exits 6 holding the row as shared_sidecar (Rule 36)."""
        twin = self.second._replace(sidecars=self.first.sidecars)
        _path, sha = self.removal_list([self.first, twin])
        code, out, _err = self.stage("--only", self.first.source, sha=sha)
        self.assertEqual(code, 6)
        self.assertIn("shared_sidecar", out)
        self.assertTrue(os.path.exists(self.first.source))

    def test_rule33_a_source_outside_photo_root_is_exit_2_only_when_its_row_is_selected(self):
        """GIVEN a list row whose source lies outside photo_root
        WHEN stage runs
        THEN selecting that row exits 2 while --only on a valid row passes (Rule 33)."""
        outside = os.path.join(self.w.archive_roots[0], "elsewhere.ARW")
        with open(outside, "wb") as handle:
            handle.write(b"x")
        stray = ListRow(outside, 1, MTIME, (), 0, self.second.dests, "")
        _path, sha = self.removal_list([self.first, stray])
        before = self.tree()
        code, _out, err = self.stage(sha=sha)
        self.assertEqual((code, self.tree()), (2, before))
        self.assertIn("outside photo_root", err)
        self.assertEqual(self.stage("--only", self.first.source, sha=sha, apply=False)[0], 0)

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
        self.assertTrue(os.path.exists(self.staged(self.first.source)))  # the files had moved: the journal holds that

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
        """GIVEN a non-NTFS or unidentified source or staging volume
        WHEN stage dry-run or --apply runs
        THEN non-NTFS/unknown source or staging exits 2 before DB open, photo reads, staging, or journal writes (Rule 33)."""
        for target_label, target_path_fn in (("photo_root", lambda fx: fx.w.photo_root),
                                             ("staging", lambda fx: fx.w.base)):
            for fs_value in ("exFAT", "FAT32", None):
                for apply in (False, True):
                    with self.subTest(target=target_label, fs=fs_value, apply=apply), fresh_batch() as fx:
                        real_opener = fx.w.opener
                        target_path = target_path_fn(fx)
                        fx.w.filesystems = {target_path: fs_value}
                        os.remove(os.path.join(fx.w.base, "work", "lrclean.sqlite"))  # proves refusal precedes DB open
                        opened = []

                        def guarded_opener(path):
                            opened.append(path)
                            if paths.norm(path) != paths.norm(fx.list_path):
                                raise AssertionError(f"unexpected file read before refusal: {path}")
                            return real_opener(path)

                        before = fx.tree()
                        with mock.patch.object(fx.w, "opener", guarded_opener):
                            code, _out, err = fx.stage(apply=apply)
                        self.assertEqual((code, fx.tree()), (2, before))
                        self.assertEqual(opened, [fx.list_path])
                        self.assertIn(target_path, err)
                        self.assertIn(fs_value or "could not be identified", err)
                        self.assertFalse(os.path.exists(fx.journal()))
                        self.assertFalse(os.path.exists(os.path.join(fx.w.base, "work", "staging")))

    def test_rule33_stage_allows_non_ntfs_archive_roots_on_ntfs_source_and_staging(self):
        """GIVEN non-NTFS archive roots on an NTFS source and staging volume
        WHEN stage dry-run and --apply run
        THEN both exit 0 (Rule 33: only source and staging must be NTFS)."""
        with fresh_batch() as fx:
            fx.w.filesystems = {root: "exFAT" for root in fx.w.archive_roots}
            self.assertEqual(fx.stage(apply=False)[0], 0)
            self.assertEqual(fx.stage(apply=True)[0], 0)

    def test_rule33_stage_reads_the_filesystem_of_an_aliased_volume_through_its_volume_path(self):
        """GIVEN an aliased volume whose filesystem lookup succeeds or fails, or an ordinary NTFS volume
        WHEN stage dry-run or --apply runs
        THEN the filesystem is read through the volume path: a foreign or unknown one exits 2 before effects (Rule 33)."""
        for mode, aliased_fs, path_ok, expect_code in (
            ("aliased_exFAT", "exFAT", True, 2),
            ("aliased_FAT32", "FAT32", True, 2),
            ("lookup_error", "NTFS", False, 2),
            ("ordinary_NTFS", "NTFS", True, 0),
        ):
            for apply in (False, True):
                with self.subTest(native=mode, apply=apply), fresh_batch() as fx:
                    real_opener = fx.w.opener
                    opened = []

                    def guarded_opener(path):
                        opened.append(path)
                        if expect_code == 2 and paths.norm(path) != paths.norm(fx.list_path):
                            raise AssertionError(f"unexpected file read before refusal: {path}")
                        return real_opener(path)

                    def vpath(query, buf, _size):
                        if not path_ok:
                            return 0
                        if paths.norm(query) in (paths.norm(fx.w.photo_root), paths.norm(fx.w.base)):
                            buf.value = "P:\\" if aliased_fs != "NTFS" else "C:\\"
                        else:
                            buf.value = "C:\\"
                        return 1

                    def vinfo(root, _vn, _vs, _ser, _mc, _fl, buf, _sz):
                        buf.value = aliased_fs if root.lower() == "p:\\" else "NTFS"
                        return 1

                    if expect_code == 2:
                        os.remove(os.path.join(fx.w.base, "work", "lrclean.sqlite"))
                    before = fx.tree()
                    with (fx.keywords(filesystem_of=mover_files.filesystem_of, opener=guarded_opener),
                          mock.patch.object(mover_files.os, "name", "nt"),
                          mock.patch.object(mover_files, "_volume_path_fn", return_value=vpath),
                          mock.patch.object(mover_files, "_volume_info_fn", return_value=vinfo)):
                        code, _out, err = fx.stage(apply=apply)
                    self.assertEqual(code, expect_code)
                    if expect_code == 2:
                        self.assertEqual(fx.tree(), before)
                        self.assertEqual(opened, [fx.list_path])
                        self.assertIn(aliased_fs if path_ok else "could not be identified", err)
                        self.assertFalse(os.path.exists(fx.journal()))
                        self.assertFalse(os.path.exists(os.path.join(fx.w.base, "work", "staging")))

    def test_rule44_failed_rollback_reports_staged_path_or_uncertain_placement(self):
        """GIVEN a failed forward rename followed by a clean rollback, a failed rollback in staging, or uncertain placement
        WHEN stage --apply runs
        THEN clean rollback keeps put-back text while failed rollback exits 6 naming the journal and staged path or uncertainty (B2-2, Rule 44)."""
        for mode in ("verified_staged", "uncertain", "clean_rollback"):
            with self.subTest(mode=mode), fresh_batch() as fx:
                staged = fx.staged(fx.first.source)
                sidecar = fx.first.sidecars[0]
                self.assertNotEqual(os.path.normcase(staged), os.path.normcase(fx.first.source))
                rollback_failed = [False]
                real_rename, real_stat = fx.w.rename, fx.w.stat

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

                with fx.keywords(rename=rename, stat=stat):
                    code, out, err = fx.stage()
                self.assertEqual(code, 6)
                self.assertEqual(fx.rows_in(out, "held"), 1)
                self.assertIn(fx.journal(), out)
                if mode == "clean_rollback":
                    self.assertEqual(fx.rows_in(out, "staged"), 1)
                    self.assertIn("a rename failed and the row's files were put back", out)
                    self.assertIn("their files stayed where they are", err)
                else:
                    self.assertEqual(fx.rows_in(out, "staged"), 0)
                    self.assertTrue(os.path.exists(fx.second.source))
                    self.assertNotIn("were put back", out)
                    self.assertNotIn("stayed where they are", err)
                    self.assertNotIn("held rows stay where they are", err)
                    self.assertIn(fx.journal(), err)
                    self.assertIn(f"out/stage-{BATCH}.csv", err)
                    if mode == "verified_staged":
                        self.assertIn(staged, out)
                        self.assertIn(staged, err)
                        self.assertIn("remain in staging", out)
                    else:
                        self.assertIn("uncertain", out)
                        self.assertIn("uncertain", err)

        with self.subTest(mode="clean_then_halted"), fresh_batch() as fx:
            row2 = fx.add_row(3, ("xmp",))
            row3 = fx.add_row(4, ())
            fx.list_path, fx.sha = fx.removal_list([fx.first, row2, row3])
            row0_bytes = Path(fx.first.source).read_bytes()
            row2_bytes = Path(row2.source).read_bytes()
            row3_bytes = Path(row3.source).read_bytes()
            row2_staged = fx.staged(row2.source)
            self.assertNotEqual(os.path.normcase(fx.first.source), os.path.normcase(row2.source))
            self.assertNotEqual(os.path.normcase(row2.source), os.path.normcase(row3.source))
            real_rename = fx.w.rename

            def rename_clean_then_halt(src, dst):
                if os.path.normcase(src) in (os.path.normcase(fx.first.sidecars[0]),
                                             os.path.normcase(row2.sidecars[0])):
                    raise PermissionError("injected forward failure")
                if os.path.normcase(src) == os.path.normcase(row2_staged):
                    raise PermissionError("injected rollback failure")
                return real_rename(src, dst)

            with fx.keywords(rename=rename_clean_then_halt):
                code, out, err = fx.stage()
            self.assertEqual(code, 6)
            self.assertEqual(fx.rows_in(out, "held"), 2)
            self.assertIn("0 held " + fx.first.source + " rename_failed", out)
            self.assertIn("1 held " + row2.source + " rollback_failed", out)
            self.assertNotIn(row3.source, out)
            self.assertIn("rename_failed: a rename failed and the row's files were put back", out)
            self.assertIn("rollback_failed:", out)
            self.assertIn(row2_staged, out)
            self.assertIn(row2_staged, err)
            self.assertIn(fx.journal(), err)
            self.assertNotIn("put back", err)
            self.assertTrue(os.path.exists(fx.first.source))
            self.assertEqual(Path(fx.first.source).read_bytes(), row0_bytes)
            self.assertFalse(os.path.exists(fx.staged(fx.first.source)))
            self.assertFalse(os.path.exists(row2.source))
            self.assertTrue(os.path.exists(row2_staged))
            self.assertEqual(Path(row2_staged).read_bytes(), row2_bytes)
            self.assertTrue(os.path.exists(row2.sidecars[0]))
            self.assertTrue(os.path.exists(row3.source))
            self.assertEqual(Path(row3.source).read_bytes(), row3_bytes)
            self.assertFalse(os.path.exists(fx.staged(row3.source)))
            self.assertTrue(os.path.exists(fx.journal()))

        for blind in (False, True):
            with self.subTest(mode="two_files_staged", one_unreadable=blind), fresh_batch() as fx:
                row = fx.add_row(3, ("xmp", "dop"))
                fx.list_path, fx.sha = fx.removal_list([row])
                in_staging = [fx.staged(path) for path in (row.source, row.sidecars[0])]
                dop_staged = fx.staged(row.sidecars[1])
                self.assertEqual(len({os.path.normcase(path) for path in (*in_staging, dop_staged)}), 3)
                halted = [False]
                real_rename, real_stat = fx.w.rename, fx.w.stat

                def rename_back_fails(src, dst):
                    if os.path.normcase(src) == os.path.normcase(row.sidecars[1]):
                        raise PermissionError("injected forward failure")
                    if src in in_staging:
                        halted[0] = True
                        raise PermissionError("injected rollback failure")
                    return real_rename(src, dst)

                def stat_one_blind(path):
                    if blind and halted[0] and os.path.normcase(path) == os.path.normcase(in_staging[1]):
                        raise PermissionError("cannot verify staged placement")
                    return real_stat(path)

                with fx.keywords(rename=rename_back_fails, stat=stat_one_blind):
                    code, out, err = fx.stage()
                self.assertTrue(halted[0] and all(os.path.exists(path) for path in in_staging))
                self.assertTrue(os.path.exists(row.sidecars[1]))
                self.assertFalse(os.path.exists(dop_staged))
                self.assertEqual(code, 6)
                for text in (out, err):
                    self.assertEqual("uncertain" in text, blind)
                    self.assertNotIn(dop_staged, text)
                    for path in in_staging:
                        self.assertEqual(path in text, not blind)

        with self.subTest(mode="csv_write_fail"), fresh_batch() as fx:
            staged = fx.staged(fx.first.source)
            sidecar = fx.first.sidecars[0]
            real_rename, real_write = fx.w.rename, fx.w.write
            csv_path = os.path.join(fx.out, f"stage-{BATCH}.csv")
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

            with fx.keywords(rename=rename_halt, write=fail_csv_write):
                code, out, err = fx.stage()
            self.assertTrue(write_failed[0])
            self.assertEqual(code, 6)
            self.assertIn(staged, err)
            self.assertIn(fx.journal(), err)
            self.assertNotIn(f"results {csv_path}", out)
            self.assertNotIn(f"results written to out/stage-{BATCH}.csv", err)
            self.assertFalse(os.path.exists(csv_path))
            self.assertTrue(os.path.exists(fx.journal()))

        with self.subTest(mode="unreadable_journal"), fresh_batch() as fx:
            staged = fx.staged(fx.first.source)
            sidecar = fx.first.sidecars[0]
            real_rename, real_opener = fx.w.rename, fx.w.opener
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
                if rollback_failed[0] and os.path.normcase(path) == os.path.normcase(fx.journal()):
                    journal_read_failed[0] = True
                    raise PermissionError("injected journal read error")
                return real_opener(path)

            with fx.keywords(rename=rename_halt, opener=fail_journal_read):
                code, out, err = fx.stage()
            self.assertTrue(journal_read_failed[0])
            self.assertEqual(code, 6)
            self.assertIn("uncertain", out)
            self.assertIn("uncertain", err)
            self.assertIn(fx.journal(), out)
            self.assertIn(fx.journal(), err)
            self.assertNotIn("results ", out)
            self.assertNotIn("results written to", err)

def _db_path(fx):
    return os.path.join(fx.w.base, "work", "lrclean.sqlite")


def journal_lines(fx):
    with open(fx.journal(), encoding="utf-8") as handle:
        return [json.loads(line) for line in handle]


def write_journal(fx, lines):
    with open(fx.journal(), "w", encoding="utf-8", newline="\n") as handle:
        handle.writelines(json.dumps(line) + "\n" for line in lines)


def append_begin_of_second(fx, op):
    """A `begin` of `op` for the second row's reject, with no `end`: a step cut short."""
    lines = journal_lines(fx)
    begin = next(line for line in lines if line["event"] == "begin" and line["original"] == fx.second.source)
    write_journal(fx, lines + [{**{k: v for k, v in begin.items() if k != "family"}, "op": op}])


OPEN_STEP_ADVICE = ("an open stage or restore step remains in staging; run undo to check or restore it, "
                    "or inspect the journal")


class UndoPurgeCommandTests(MoverCase):
    def setUp(self):
        super().setUp()
        self.stage_batch()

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
        self.assertIn(f"    {self.first.sidecars[0]}", out)
        self.assertEqual(self.w.listing().keys(),
                         {*self.listed, self.first.source, *self.first.sidecars, self.second.source})
        self.assertEqual(self.w.main("undo", BATCH, "--apply")[0], 0)

    def test_rule42_a_dry_run_of_undo_and_of_purge_changes_nothing_and_names_what_apply_would_do(self):
        """GIVEN a staged batch without --apply
        WHEN undo and purge dry-runs run
        THEN both exit 0, change nothing, and report would_restore and would_purge lines (Rule 42)."""
        before = self.tree()
        code, out, _err = self.w.main("undo", BATCH)
        self.assertEqual((code, self.rows_in(out, "would_restore"), self.tree()), (0, 2, before))
        self.assertIn(f"{self.staged(self.first.source)} -> {self.first.source}", out)
        code, out, _err = self.w.main("purge", BATCH)
        self.assertEqual((code, self.rows_in(out, "would_purge"), self.tree()), (0, 2, before))
        self.assertNotIn(f"    {self.first.source}", out)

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
        self.assertFalse(any(os.path.exists(self.staged(p))
                             for p in (self.first.source, *self.first.sidecars, self.second.source)))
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

    def _assert_phase1_precedes_open(self, fx, invoke):
        db = _db_path(fx)
        hidden = fx.w.archive_roots[1] + "-hidden"
        os.rename(fx.w.archive_roots[1], hidden)
        try:
            self.assertEqual((invoke()[0], os.path.exists(db)), (2, False))
        finally:
            os.rename(hidden, fx.w.archive_roots[1])
        with fx.keywords(processes=lambda: ["Lightroom.exe"]):
            self.assertEqual((invoke()[0], os.path.exists(db)), (3, False))

    def _assert_no_drive_refuses_apply_before_effects(self, fx, cmd, purge_sha=None):
        """Use an approved list or journal and a simulated share to observe the Rule 33 refusal."""
        share = r"\\fixture\share\photos"
        journal = Path(fx.journal())

        def on_share(path):
            return os.path.join(share, os.path.relpath(path, fx.w.photo_root))

        if cmd == "stage":
            source = on_share(fx.second.source)
            fx.list_path, fx.sha = fx.removal_list(
                [fx.second._replace(source=source, sidecars=(), sidecar_bytes=0)])
            command = [cmd, fx.list_path, "--apply", "--approved-sha256", fx.sha]
            evidence = fx.list_path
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
            return fx.w.stat(path)

        config = Path(fx.w.base, "work", "config.json")
        parsed = json.loads(config.read_text(encoding="utf-8"))
        parsed["photo_root"] = share
        config.write_text(json.dumps(parsed), encoding="utf-8", newline="\n")
        before = fx.tree()
        observed_stat = mock.Mock(side_effect=stat)
        opener = mock.Mock(wraps=fx.w.opener)
        writes = {name: mock.Mock(side_effect=AssertionError(name))
                  for name in ("append", "write", "rename", "remove", "rmdir", "makedirs")}
        with fx.keywords(stat=observed_stat, opener=opener, **writes), \
                mock.patch.object(store, "connect", wraps=store.connect) as create, \
                mock.patch.object(store, "open_existing", wraps=store.open_existing) as existing:
            code, _out, err = fx.w.main(*command)
        self.assertEqual(code, 2, err)
        self.assertIn(f"photo_root {share} needs a drive letter", err)
        self.assertNotIn(mock.call(share), observed_stat.call_args_list)
        create.assert_not_called()
        existing.assert_not_called()
        self.assertEqual(opener.call_args_list, [mock.call(evidence)])
        for write in writes.values():
            write.assert_not_called()
        self.assertEqual(fx.tree(), before)

    def _assert_older_db_before_lock(self, fx, cmd):
        path = _db_path(fx)
        purge_sha = fx.purge_sha() if cmd == "purge" else None
        synth.downgrade_image_table(path)
        with open(fx.catalog + ".lock", "wb"):
            pass
        with open(path, "rb") as handle:
            before_db = handle.read()
        code, _out, err = (fx.stage(apply=False) if cmd == "stage"
                           else fx.w.main("purge", BATCH, "--apply", "--approved-sha256", purge_sha))
        self.assertEqual((code, "made by an older lrclean" in err), (4, True))
        with open(path, "rb") as handle:
            self.assertEqual(handle.read(), before_db)

    def test_rule33_stage_refusals_without_database_precede_open(self):
        """GIVEN a fresh batch with its work database removed
        WHEN stage dry-run meets a config fault, Lightroom running or a wrong approval, and an approved
        --apply meets a no-drive photo root
        THEN all refuse before the missing database is opened and create no database (Rule 33)."""
        with fresh_batch() as fx:
            db = _db_path(fx)
            os.remove(db)
            with self.subTest("phase 1"):
                self._assert_phase1_precedes_open(fx, lambda: fx.stage(apply=False))
                code, _out, err = fx.stage(sha="ab" * 32, apply=False)
                self.assertEqual((code, fx.sha in err, os.path.exists(db)), (2, True, False))
            with self.subTest("apply no drive letter"):
                self._assert_no_drive_refuses_apply_before_effects(fx, "stage")

    def test_rule33_purge_refusals_without_database_precede_open(self):
        """GIVEN the class's staged tree with purge_sha taken and its work database removed
        WHEN purge --apply meets a config fault, Lightroom running, a bad approval or a no-drive photo root,
        and purge dry-run passes those checks
        THEN the apply preconditions refuse first (2 or 3), the dry run reaches the missing database and exits 4,
        and none creates a database (Rule 33)."""
        purge_sha = self.purge_sha()
        db = _db_path(self)
        os.remove(db)
        with self.subTest("phase 1 and dry run"):
            self._assert_phase1_precedes_open(
                self, lambda: self.w.main("purge", BATCH, "--apply", "--approved-sha256", purge_sha)
            )
            for bad_sha in ("cd" * 32, None):
                args = ["--approved-sha256", bad_sha] if bad_sha else []
                code, _out, err = self.w.main("purge", BATCH, "--apply", *args)
                self.assertEqual((code, purge_sha in err, os.path.exists(db)), (2, True, False))
            code, _out, err = self.w.main("purge", BATCH)
            self.assertEqual((code, "run catalogs first" in err, os.path.exists(db)), (4, True, False))
        with self.subTest("apply no drive letter"):
            self._assert_no_drive_refuses_apply_before_effects(self, "purge", purge_sha)

    def test_rule33_an_older_database_precedes_the_catalog_lock(self):
        """GIVEN a fresh stage batch or a staged purge batch with its work database downgraded and a catalog lock
        WHEN stage or purge runs
        THEN it exits 4 for the older database before the lock refusal and leaves the database bytes unchanged (Rule 33)."""
        for cmd, batch in (("stage", fresh_batch), ("purge", staged_batch)):
            with self.subTest(cmd=cmd), batch() as fx:
                self._assert_older_db_before_lock(fx, cmd)

    def test_rule42_stage_and_purge_dry_run_and_apply_leave_database_and_wal_byte_identical(self):
        """GIVEN a work database with a crash-left -wal sidecar,
        WHEN stage dry-run, stage --apply, purge dry-run, and purge --apply run,
        THEN all four leave the database and -wal byte-identical while --apply updates journals and files (Rules 31, 42)."""
        with fresh_batch() as fx:
            db_path = _db_path(fx)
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
            self.assertEqual(fx.stage(apply=False)[0], 0)
            self.assertEqual(snap_db(), before)
            self.assertEqual(fx.stage(apply=True)[0], 0)
            self.assertEqual(snap_db(), before)
            self.assertTrue(os.path.exists(fx.journal()))
            self.assertTrue(os.path.exists(fx.staged(fx.first.source)))
            sha = fx.purge_sha()
            self.assertEqual(snap_db(), before)
            self.assertEqual(fx.w.main("purge", BATCH, "--apply", "--approved-sha256", sha)[0], 0)
            self.assertEqual(snap_db(), before)
            self.assertFalse(os.path.exists(fx.staged(fx.first.source)))

    def test_rule44_an_unplaced_row_is_exit_6_and_the_other_row_is_done(self):
        """GIVEN a staged batch with one row's original restored beside its staged file
        WHEN undo --apply runs
        THEN it exits 6 refusing that row as unplaced and restores the other (Rule 44)."""
        self.unplace_second()
        code, out, _err = self.w.main("undo", BATCH, "--apply")
        self.assertEqual((code, os.path.exists(self.first.source)), (6, True))
        self.assertIn(f"refused {self.second.source} unplaced", out)
        self.assertTrue(os.path.exists(self.staged(self.second.source)))

    def test_rule44_an_unplaced_row_is_held_by_purge_and_the_other_row_is_purged(self):
        """GIVEN an unplaced row beside a clean staged row
        WHEN purge --apply runs
        THEN it exits 6 holding the unplaced row and purging the clean row (Rule 44)."""
        self.unplace_second()
        self.assertNotEqual(self.second.source, self.staged(self.second.source))
        code, out, _err = self.w.main("purge", BATCH, "--apply", "--approved-sha256", self.purge_sha())
        self.assertEqual(code, 6)
        self.assertIn(f"held {self.second.source} unplaced\n    {self.second.source}\n", out)
        self.assertFalse(os.path.exists(self.staged(self.first.source)))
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
        append_begin_of_second(self, "purge")
        with self.looks(self.second.source, fail_first=True):
            sha = self.purge_sha()
        with self.looks(self.second.source, fail_first=True):  # the error comes at the first look only
            code, out, _err = self.w.main("purge", BATCH, "--apply", "--approved-sha256", sha)
        self.assertEqual(code, 6)
        self.assertIn(f"held {self.second.source} unplaced", out)
        self.assertTrue(os.path.exists(self.staged(self.second.source)))
        self.assertFalse(os.path.exists(self.staged(self.first.source)))
        self.assertEqual(self.starts()[-1]["purge_sha256"], sha)

    def test_rule41_each_purge_command_places_each_entry_once(self):
        """GIVEN a row with an open purge step
        WHEN purge dry-run or --apply runs
        THEN stat is called once per entry rather than re-placed (Rule 41)."""
        append_begin_of_second(self, "purge")
        sha = self.purge_sha()
        for argv in (["purge", BATCH], ["purge", BATCH, "--apply", "--approved-sha256", sha]):
            with self.subTest(apply="--apply" in argv), self.looks(self.second.source) as calls:
                self.w.main(*argv)
                self.assertEqual(len(calls), 1)

    def test_rule39_a_row_with_no_usable_family_is_exit_2_for_purge_and_undo_restores_as_before(self):
        """GIVEN any row begin line with missing, zero, string, or undersized family
        WHEN purge --apply runs
        THEN it exits 2 deleting nothing and advising undo, while undo still restores (Rule 39)."""
        sha = self.purge_sha()
        original = journal_lines(self)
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
                    write_journal(self, lines)
                    before = self.tree()
                    code, _out, err = self.w.main("purge", BATCH, "--apply", "--approved-sha256", sha)
                    self.assertEqual((code, self.tree()), (2, before))
                    self.assertIn("family", err)
                    self.assertRegex(err, r"(?is)no valid file count.*nothing was deleted.*\bundo\b")
        lines = [dict(line) for line in original]
        lines[at].pop("family")
        write_journal(self, lines)  # undo never reads `family`: it is the way back from such a journal
        code, out, _err = self.w.main("undo", BATCH, "--apply")
        self.assertEqual((code, self.rows_in(out, "restored")), (0, 2))

    def test_rule41_purge_holds_an_open_stage_or_restore_step_with_its_file_in_staging(self):
        """GIVEN an open stage or restore step on disk or in staging
        WHEN purge runs
        THEN files at original show nothing to purge, files in staging hold as family_incomplete, and undo clears them (Rule 41)."""
        self.assertEqual(self.w.main("undo", BATCH, "--apply")[0], 0)
        restored = journal_lines(self)
        append_begin_of_second(self, "stage")  # a stage step with no `end`; its file is at the original
        code, out, _err = self.w.main("purge", BATCH)
        self.assertEqual(code, 0)  # never carried out: nothing to purge and nothing to undo
        self.assertRegex(out, r"(?is)nothing to purge.*never carried out.*original path")
        self.assertNotRegex(out, r"(?i)\bundo\b.*places")

        source = self.second.source
        staged = self.staged(source)
        self.assertNotEqual(staged, source)
        for op in ("stage", "restore"):
            with self.subTest(op=op):
                os.replace(source, staged)
                code, out, err = self.w.main("purge", BATCH)
                self.assertEqual(code, 6)
                self.assertIn(f"held {source} family_incomplete\n    {staged}\n", out)
                self.assertEqual(out.splitlines().count(OPEN_STEP_ADVICE), 1)
                self.assertLess(out.index(f"held {source}"), out.index(OPEN_STEP_ADVICE))
                self.assertIn("1 row(s) held", err)
                self.assertIn("files that --apply would delete:\ntotal 0 bytes would be freed", out)
                self.assertIn(hashlib.sha256(b"").hexdigest(), out)
            if op == "stage":
                write_journal(self, restored)
                os.replace(staged, source)
                append_begin_of_second(self, "restore")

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

    def test_rule41_a_sidecar_alone_in_staging_holds_its_family_and_keeps_the_original(self):
        """GIVEN the class's staged tree with every row undone back to its original and one row's sidecar alone in staging
        WHEN purge dry-run and --apply run
        THEN the sidecar's family is held as family_incomplete and its original is kept (Rule 41)."""
        self.assertEqual(self.w.main("undo", BATCH, "--apply")[0], 0)
        main, sidecar = self.first.source, self.first.sidecars[0]
        self.assertNotEqual(main, self.staged(main))
        lines = journal_lines(self)
        begin = next(line for line in lines if line["event"] == "begin" and line["original"] == sidecar)
        write_journal(self, lines + [{**{k: v for k, v in begin.items() if k != "family"}, "op": "stage"}])
        os.replace(sidecar, self.staged(sidecar))
        self.assertNotEqual(main, self.staged(sidecar))
        self.assertTrue(os.path.isfile(main))
        self.assertTrue(os.path.isfile(self.staged(sidecar)))
        for argv in (["purge", BATCH], ["purge", BATCH, "--apply", "--approved-sha256", self.purge_sha()]):
            with self.subTest(apply="--apply" in argv):
                code, out, _err = self.w.main(*argv)
                self.assertEqual(code, 6)
                self.assertIn(f"held {main} family_incomplete\n    {main}\n", out)
                self.assertTrue(os.path.isfile(main))
                self.assertTrue(os.path.isfile(self.staged(sidecar)))

    def test_rule41_an_open_step_with_a_changed_staged_file_refuses_undo_and_purge_keeps_its_bytes(self):
        """GIVEN a staged batch with an open stage or restore step and a changed inode on the second row's staged file
        WHEN undo dry-run or --apply and purge dry-run or --apply run
        THEN undo refuses staged_changed, purge holds family_incomplete, and the staged file and its archive copies remain (Rule 41)."""
        for op in ("stage", "restore"):
            with self.subTest(op=op), staged_batch() as fx:
                self.assertEqual(fx.w.main("undo", BATCH, "--apply")[0], 0)
                src = fx.second.source
                dst = fx.staged(src)
                real_ino = os.stat(src).st_ino
                new_ino = real_ino + 1
                self.assertNotEqual(new_ino, real_ino)
                append_begin_of_second(fx, op)
                os.replace(src, dst)
                fx.w.ids[dst] = (None, new_ino)
                for argv in (["undo", BATCH], ["undo", BATCH, "--apply"]):
                    code, out, _err = fx.w.main(*argv)
                    self.assertEqual(code, 6)
                    self.assertIn("staged_changed", out)
                    self.assertTrue(os.path.exists(dst) and not os.path.exists(src))
                for argv in (["purge", BATCH], ["purge", BATCH, "--apply", "--approved-sha256", fx.purge_sha()]):
                    code, out, _err = fx.w.main(*argv)
                    self.assertEqual(code, 6)
                    self.assertIn("family_incomplete", out)
                    self.assertIn(OPEN_STEP_ADVICE, out)
                    self.assertNotIn("undo places", out)
                    self.assertTrue(os.path.exists(dst))
                    self.assertTrue(all(os.path.exists(d) for d in fx.second.dests))

    def test_rule40_undo_of_a_stage_step_that_never_ran_skips_the_row_and_says_why(self):
        """GIVEN an open stage begin line whose file never left original
        WHEN undo dry-run or --apply runs
        THEN it exits 0, skips the row explaining it never moved, and keeps the original (Rule 40)."""
        self.assertEqual(self.w.main("undo", BATCH, "--apply")[0], 0)
        append_begin_of_second(self, "stage")  # the stalled stage: begun, its rename never ran
        for argv in (["undo", BATCH], ["undo", BATCH, "--apply"]):
            with self.subTest(command=argv):
                code, out, _err = self.w.main(*argv)
                self.assertEqual(code, 0)
                self.assertRegex(out, rf"(?m)^\d+ skipped {re.escape(self.second.source)} \S+")
                self.assertRegex(out, r"(?im)^\S+: .*never moved.*nothing to restore")
                self.assertTrue(os.path.exists(self.second.source))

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
        self.assertTrue(os.path.exists(self.staged(self.first.source)))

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
            if line.get("original") == self.second.source:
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
        self.assertTrue(os.path.exists(self.first.source) and os.path.exists(self.second.source))

    def test_rule44_a_stall_of_purge_is_exit_5_and_deletes_nothing(self):
        """GIVEN a stat call stalling past --stall-seconds during purge --apply
        WHEN purge stalls
        THEN it exits 5 naming batch and journal on stderr and deletes nothing (Rules 43, 44)."""
        sha = self.purge_sha()
        target = self.staged(self.first.source)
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
        code, err, out, journal_exists = self.ended_by_a_stall(argv, self.staged(self.first.source))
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
        for seams in built:  # the 14 keyword fields are the World's; reservation is set by the guard
            for field in mover_seams.Seams._fields[:14]:
                with self.subTest(seam=field):
                    self.assertEqual(getattr(seams, field), getattr(self.w.seams(), field))


class LongJournalMessageTests(unittest.TestCase):
    def test_io_stop_names_the_existing_long_journal_under_legacy_path_handling(self):
        """GIVEN an existing journal at a path over 260 characters where an unprefixed existence check fails,
        WHEN cli_mover._io_stop formats an OSError carrying the prefixed name,
        THEN it names the plain journal and does not claim nothing moved, with no prefix in the text (#21)."""
        root = synth.long_tree(self)
        folder = os.path.join(root, *["j" * 40] * 6)
        journal = os.path.join(folder, f"mover-{BATCH}.jsonl")
        self.assertGreater(len(journal), 260)
        os.makedirs(paths.fs_path(folder))
        with open(paths.fs_path(journal), "wb") as handle:
            handle.write(b"")
        real_exists = os.path.exists

        def exists(target):
            if isinstance(target, str) and not target.startswith("\\\\?\\") and len(target) >= 260:
                return False
            return real_exists(target)
        run = SimpleNamespace(args=SimpleNamespace(command="stage"), journals=[journal], exists=exists)
        exc = OSError(2, "synthetic failure", "\\\\?\\" + journal)
        message = cli_mover._io_stop(run, exc)
        self.assertIn(journal, message)
        self.assertIn("holds the state", message)
        self.assertNotIn("nothing moved", message)
        self.assertNotIn("?\\", message)


EXTENDED = "\\\\?\\"
FILE_LIMIT, FOLDER_LIMIT = 260, 248  # an unprefixed path this long fails on a machine without long-path support

class LongPathTests(MoverCase):
    def setUp(self):
        self.build(synth.long_tree(self))

    def refusing(self, links=(), **replaced):
        """The World's path seams, each refusing an unprefixed path at the MAX_PATH limits.

        `links` holds plain folder paths that are junctions; is_link sees them only through a path it can open."""
        def wrap(name, limit):
            real = getattr(self.w, name)

            def call(*args, **kwargs):
                for path in args:
                    if not path.startswith(EXTENDED) and len(path) >= limit:
                        raise FileNotFoundError(path)
                return real(*args, **kwargs)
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
        row = ListRow(reject, len(b"long"), MTIME, (), 0, dests, "")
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
            self.assertEqual((os.path.exists(paths.fs_path(reject)), os.path.exists(paths.fs_path(staged))), (False, True))
            self.assertEqual(self.w.main("undo", BATCH, "--apply")[0], 0)
            self.assertEqual((os.path.exists(paths.fs_path(reject)), os.path.exists(paths.fs_path(staged))), (True, False))
        later = "20260101T000001Z"
        staged = self.staged(reject).replace(BATCH, later)
        with self.refusing(now=lambda: "2026-01-01T00:00:01Z"):  # a batch is staged once: the second stage is a new one
            self.assertEqual(self.stage()[0], 0)
            self.assertEqual((os.path.exists(paths.fs_path(reject)), os.path.exists(paths.fs_path(staged))), (False, True))
            self.assertEqual(self.w.main("purge", later, "--apply", "--approved-sha256", self.purge_sha(later))[0], 0)
        self.assertFalse(os.path.exists(paths.fs_path(reject)) or os.path.exists(paths.fs_path(staged)))
        left = [name for _folder, _dirs, names in os.walk(EXTENDED + os.path.join(self.w.base, "work", "staging"))
                for name in names]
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
        self.assertEqual((os.path.exists(paths.fs_path(reject)), os.path.exists(paths.fs_path(staged))), (False, True))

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
        self.assertFalse(os.path.exists(paths.fs_path(staged)))
        self.assertTrue(os.path.isdir(paths.fs_path(os.path.dirname(staged))))


NEXT_NOW = "2026-01-01T00:00:01Z"
NEXT_BATCH = "20260101T000001Z"


def _world_from_spec(spec):
    """Rebuild the parent's World from the JSON spec without creating files."""
    world = World.__new__(World)
    world.tmp = spec["tmp"]
    world.base = spec["base"]
    world.photo_root = spec["photo_root"]
    world.archive_roots = list(spec["archive_roots"])
    world.links = set()
    world.ids = {}
    world.filesystems = {}
    world.attrs = {}
    world.aborted = []
    world.ticks = 0
    world._archived = []
    world.append = mover_seams.append
    world.write = mover_seams.write
    return world


def _child_spec(fx, argv, **extra):
    """The JSON spec a child process rebuilds the parent's World from, with `argv` and `extra` fields."""
    return {"tmp": fx.w.tmp, "base": fx.w.base, "photo_root": fx.w.photo_root,
            "archive_roots": list(fx.w.archive_roots), "argv": list(argv), **extra}


def _child_mover():
    """Child process entry: rebuild the parent's World from the JSON spec in argv[1] without creating files,
    wrap the named seam to pause at its first call for a ready/release handshake, and run World.main."""
    spec = json.loads(sys.argv[1])
    world = _world_from_spec(spec)
    seam = spec["pause"]
    real = getattr(world, seam)
    paused = []

    def pause(path, data):
        if not paused:
            paused.append(True)
            sys.__stdout__.write("ready\n")
            sys.__stdout__.flush()
            if sys.stdin.readline().strip() != "release":
                raise RuntimeError("child: release was not signalled")
        return real(path, data)
    setattr(world, seam, pause)
    code, _out, err = world.main(*spec["argv"])
    if err:
        sys.__stderr__.write(err)
        sys.__stderr__.flush()
    sys.exit(code)


def _stalled_child():
    """Child entry: block the watch worker in a read, run World.main with a small stall limit, print `returned
    <code>` or `raised <error>` after cli.main ends, and print `closed` when the reservation handle closes."""
    spec = json.loads(sys.argv[1])
    world = _world_from_spec(spec)
    blocked, release = threading.Event(), threading.Event()
    real_opener = world.opener

    def opener(path):
        if threading.current_thread() is not threading.main_thread() and not blocked.is_set():
            blocked.set()
            if not release.wait(CHILD_WAIT):
                raise RuntimeError("the test did not release the worker")
        return real_opener(path)
    world.opener = opener
    real_clock = world.clock

    def clock():
        value = real_clock()
        return value if blocked.is_set() else 0.0
    world.clock = clock
    real_abort = world.abort

    def abort(code):
        real_abort(code)
        if spec["abort_raises"]:
            raise RuntimeError("abort raised")
    world.abort = abort
    real_close = mover_seams._close_handle

    def close(handle):
        real_close(handle)
        sys.__stdout__.write("closed\n")
        sys.__stdout__.flush()
    mover_seams._close_handle = close
    try:
        code, _out, _err = world.main(*spec["argv"])
    except BaseException as exc:
        sys.__stdout__.write(f"raised {exc}\n")
        sys.__stdout__.flush()
    else:
        sys.__stdout__.write(f"returned {code}\n")
        sys.__stdout__.flush()
    sys.stdin.readline()  # the parent lets the blocked worker go on
    release.set()
    sys.stdin.readline()  # stay alive until the parent is done


class _PausedChild:
    """A mover child process paused at the first call of its append or write seam, signalled by ready/release lines."""

    def __init__(self, fx, argv, pause="append"):
        self.spec = _child_spec(fx, argv, pause=pause)
        self.proc = None
        self.ending = None

    def __enter__(self):
        code = "import test_cli_mover as m; m._child_mover()"
        self.proc = _start_child(code, json.dumps(self.spec))
        line = _read_child_line(self.proc.stdout)
        if line != "ready\n":
            self._fail_before_ready(line)
        self.ending = contextlib.ExitStack()
        self.ending.enter_context(_end_child_after(self.proc))
        return self

    def _fail_before_ready(self, line):
        if self.proc.poll() is None:
            self.proc.kill()
        self.proc.wait(CHILD_WAIT)
        stderr = self.proc.stderr.read()
        _close_child(self.proc)
        raise AssertionError(f"child did not reach the barrier (line {line!r}); stderr:\n{stderr}")

    def release(self):
        self.proc.stdin.write("release\n")
        self.proc.stdin.flush()

    def finish(self):
        """Wait for the child to exit and return `(exit_code, stderr)`."""
        code = self.proc.wait(CHILD_WAIT)
        return code, self.proc.stderr.read()

    def __exit__(self, *exc):
        if self.ending is not None:
            self.ending.close()
        if self.proc is not None:
            _close_child(self.proc)


@contextmanager
def _body_spy(command):
    """Replace `cli._COMMANDS[command]` with a production `_mover` wrapper around a spy that records entry and then
    calls the command's body, without a second guard."""
    entered = []
    body = {"stage": cli_mover._stage, "undo": cli_mover._undo, "purge": cli_mover._purge}[command]

    def spy(run):
        entered.append(run.args.command)
        return body(run)
    with mock.patch.dict(cli._COMMANDS, {command: cli_mover._mover(spy)}):
        yield entered


def _apply_argv(fx, command, sha):
    """The CLI apply argv of `command` on the fixture, with its valid approval."""
    if command == "stage":
        return ["stage", fx.list_path, "--approved-sha256", fx.sha, "--apply"]
    if command == "undo":
        return ["undo", BATCH, "--apply"]
    return ["purge", BATCH, "--apply", "--approved-sha256", sha]


def _assert_busy(test, err, command):
    """Assert `err` is the busy diagnosis naming `command` and the advice to let the other mover finish and check
    the batch."""
    test.assertIn(command, err)
    lowered = err.lower()
    test.assertIn("finish", lowered)
    test.assertIn("batch", lowered)


def _assert_journal_complete(test, fx, state, batch=BATCH):
    """Assert every journal line is a complete JSON record, the journal reads back whole, and each entry has `state`."""
    path = fx.journal(batch)
    with open(path, "rb") as handle:
        raw = handle.read()
    test.assertTrue(raw.endswith(b"\n"))
    lines = [json.loads(line) for line in raw.decode("utf-8").splitlines()]
    test.assertTrue(all(isinstance(line, dict) and "event" in line and "at" in line for line in lines))
    test.assertEqual(mover_journal.read_journal(path, fx.w.ctx()), lines)
    test.assertEqual({entry.state for entry in mover_journal.entries(lines)}, {state})
    return lines


class OneMoverWriterTests(unittest.TestCase):
    def _assert_holder_effects(self, fx, holder_cmd, before):
        """Assert the holder's journal records, endpoints, results and hashes after its release."""
        lines = _assert_journal_complete(self, fx, {"stage": "staged", "purge": "purged",
                                                     "undo": "restored"}[holder_cmd])
        starts = [line for line in lines if line["event"] == "start"]
        self.assertEqual((lines[0]["event"], starts[-1]["op"]), ("start", holder_cmd))
        files = (fx.first.source, *fx.first.sidecars, fx.second.source)
        staged = [fx.staged(path) for path in files]
        for path in before:
            if any(paths.is_inside(path, root) for root in fx.w.archive_roots):
                self.assertTrue(os.path.exists(path))
                if before[path] is not None:
                    self.assertEqual(Path(path).read_bytes(), before[path])
        if holder_cmd == "stage":
            for original, moved in zip(files, staged):
                self.assertFalse(os.path.exists(original))
                self.assertTrue(os.path.exists(moved))
                self.assertEqual(Path(moved).read_bytes(), before[original])
            self.assertEqual([row["state"] for row in fx.csv_rows(f"stage-{BATCH}.csv")], ["staged"] * 3)
        elif holder_cmd == "purge":
            for original, moved in zip(files, staged):
                self.assertFalse(os.path.exists(original))
                self.assertFalse(os.path.exists(moved))
            self.assertEqual([row["state"] for row in fx.csv_rows(f"purge-{BATCH}.csv")], ["purged"] * 3)
        else:
            for original, moved in zip(files, staged):
                self.assertTrue(os.path.exists(original))
                self.assertFalse(os.path.exists(moved))
                self.assertEqual(Path(original).read_bytes(), before[moved])
        if holder_cmd == "stage":
            code, out, err = fx.w.main("purge", BATCH)
            self.assertEqual((code, err), (0, ""))
            self.assertEqual(fx.rows_in(out, "would_purge"), 2)
        elif holder_cmd == "purge":
            code, out, err = fx.w.main("undo", BATCH)
            self.assertEqual(code, 6)
            self.assertIn("purged", out)
        else:
            code, out, err = fx.w.main("purge", BATCH)
            self.assertEqual((code, err), (0, ""))
            self.assertIn("nothing to purge", out)

    def _retry_and_recover(self, fx, holder_cmd, contender_cmd):
        """Retry the contender with fresh evidence after release and exercise the recovery path."""
        files = (fx.first.source, *fx.first.sidecars, fx.second.source)
        if holder_cmd == "stage":
            code, out, err = fx.w.main("undo", BATCH, "--apply")
            self.assertEqual((code, err), (0, ""))
            self.assertTrue(all(os.path.exists(path) for path in files))
            self.assertTrue(all(not os.path.exists(fx.staged(path)) for path in files))
            with fx.keywords(now=lambda: NEXT_NOW):
                code, out, err = fx.w.main("stage", fx.list_path, "--approved-sha256", fx.sha, "--apply")
            self.assertEqual((code, err), (0, ""))
            for path in files:
                self.assertFalse(os.path.exists(path))
                self.assertTrue(os.path.exists(mover_files.staged_path(fx.w.base, NEXT_BATCH, path)))
            _assert_journal_complete(self, fx, "staged", NEXT_BATCH)
            return
        if contender_cmd == "undo":
            code, out, err = fx.w.main("undo", BATCH, "--apply")
            self.assertEqual(code, 6)
            self.assertIn("purged", out)
            self.assertNotIn("finish", err.lower())
            return
        fresh_sha = fx.purge_sha()
        code, out, err = fx.w.main("purge", BATCH, "--apply", "--approved-sha256", fresh_sha)
        self.assertEqual((code, err), (0, ""))

    def test_one_mover_writer_ordered_pairs_refuse_the_contender_until_the_holder_releases(self):
        """GIVEN a holder mover apply paused just before its first journal append, for purge/purge, purge/undo,
        undo/purge and stage/stage with another batch time
        WHEN the second mover apply runs in the same work folder
        THEN it finishes before release with exit 6 and the busy diagnosis without entering its body or changing any
        file, and after release the holder succeeds with complete journal records and expected endpoints and hashes,
        so two movers cannot interleave journal lines or change files under each other (One mover writer)."""
        for holder_cmd, contender_cmd in (("purge", "purge"), ("purge", "undo"), ("undo", "purge"), ("stage", "stage")):
            with self.subTest(holder=holder_cmd, contender=contender_cmd):
                fixture = fresh_batch() if holder_cmd == "stage" else staged_batch()
                with fixture as fx:
                    sha = fx.purge_sha() if "purge" in (holder_cmd, contender_cmd) else None
                    with _PausedChild(fx, _apply_argv(fx, holder_cmd, sha)) as holder:
                        self.assertIsNone(holder.proc.poll())
                        before = fx.tree()
                        with _body_spy(contender_cmd) as entered:
                            if contender_cmd == "stage":
                                with fx.keywords(now=lambda: NEXT_NOW):
                                    code, out, err = fx.w.main(*_apply_argv(fx, contender_cmd, sha))
                            else:
                                code, out, err = fx.w.main(*_apply_argv(fx, contender_cmd, sha))
                        self.assertEqual(code, 6, err)
                        self.assertEqual(entered, [])
                        _assert_busy(self, err, contender_cmd)
                        self.assertEqual(out, "")
                        self.assertEqual(fx.tree(), before)
                        self.assertIsNone(holder.proc.poll())
                        holder.release()
                        self.assertEqual(holder.finish(), (0, ""))
                    self._assert_holder_effects(fx, holder_cmd, before)
                    self._retry_and_recover(fx, holder_cmd, contender_cmd)

    def test_one_mover_writer_busy_refusal_precedes_an_invalid_approval_or_a_missing_journal(self):
        """GIVEN a holder mover apply paused at its first journal append
        WHEN a stage --apply with a wrong approval or an undo --apply for a missing batch runs while busy, then again
        after release
        THEN busy exits 6 before the normal exit 2 without entering the body or changing a file, and the retry after
        release exits 2 normally, so contention takes precedence and a refused contender has no effects
        (One mover writer)."""
        with fresh_batch() as fx:
            wrong = "cd" * 32
            self.assertNotEqual(wrong, fx.sha)
            with _PausedChild(fx, _apply_argv(fx, "stage", None)) as holder:
                before = fx.tree()
                with _body_spy("stage") as entered:
                    code, out, err = fx.w.main("stage", fx.list_path, "--approved-sha256", wrong, "--apply")
                self.assertEqual((code, entered), (6, []), err)
                _assert_busy(self, err, "stage")
                self.assertEqual(fx.tree(), before)
                self.assertIsNone(holder.proc.poll())
                holder.release()
                self.assertEqual(holder.finish(), (0, ""))
            code, out, err = fx.w.main("stage", fx.list_path, "--approved-sha256", wrong, "--apply")
            self.assertEqual(code, 2)
            self.assertIn(fx.sha, err)
            self.assertNotIn("finish", err.lower())
        with staged_batch() as fx:
            sha = fx.purge_sha()
            missing = "20260102T000000Z"
            self.assertNotEqual(missing, BATCH)
            self.assertFalse(os.path.exists(fx.journal(missing)))
            with _PausedChild(fx, _apply_argv(fx, "purge", sha)) as holder:
                before = fx.tree()
                with _body_spy("undo") as entered:
                    code, out, err = fx.w.main("undo", missing, "--apply")
                self.assertEqual((code, entered), (6, []), err)
                _assert_busy(self, err, "undo")
                self.assertEqual(fx.tree(), before)
                self.assertIsNone(holder.proc.poll())
                holder.release()
                self.assertEqual(holder.finish(), (0, ""))
            code, out, err = fx.w.main("undo", missing, "--apply")
            self.assertEqual(code, 2)
            self.assertIn("journal", err)
            self.assertNotIn("finish", err.lower())

    def test_one_mover_writer_a_junction_spelling_of_one_base_stays_busy_and_another_work_directory_proceeds(self):
        """GIVEN a holder purge --apply paused at its first journal append in one work folder
        WHEN a contender purge --apply reaches the same base through a junction on its parent folder, and another
        work folder runs purge --apply
        THEN the junction spelling is refused busy with no changes, while the other work folder proceeds, because
        the reservation is keyed by the work folder's volume and file index and not by its path spelling
        (One mover writer)."""
        with staged_batch() as fx:
            sha = fx.purge_sha()
            with _PausedChild(fx, _apply_argv(fx, "purge", sha)) as holder:
                self.assertIsNone(holder.proc.poll())
                before = fx.tree()
                parent_link = os.path.join(fx.w.tmp, "parent-link")
                synth.make_junction(self, parent_link, fx.w.tmp)
                through_junction = os.path.join(parent_link, "base")
                self.assertNotEqual(os.path.normcase(os.path.abspath(through_junction)),
                                    os.path.normcase(os.path.abspath(fx.w.base)))
                try:
                    with _body_spy("purge") as entered:
                        code, out, err = fx.w.main("--base", through_junction, "purge", BATCH, "--apply",
                                                   "--approved-sha256", sha)
                    self.assertEqual((code, entered), (6, []), err)
                    _assert_busy(self, err, "purge")
                    self.assertIsNone(holder.proc.poll())
                    with staged_batch() as other:
                        other_sha = other.purge_sha()
                        code, out, err = other.w.main("purge", BATCH, "--apply", "--approved-sha256", other_sha)
                        self.assertEqual((code, err), (0, ""))
                        self.assertFalse(os.path.exists(other.staged(other.first.source)))
                    self.assertIsNone(holder.proc.poll())
                finally:
                    os.rmdir(parent_link)
                self.assertEqual(fx.tree(), before)
                holder.release()
                self.assertEqual(holder.finish(), (0, ""))
            _assert_journal_complete(self, fx, "purged")

    def test_one_mover_writer_results_write_holds_the_guard_for_stage_and_purge(self):
        """GIVEN a holder stage --apply or purge --apply paused at its results write
        WHEN a contender mover apply runs in the same work folder
        THEN it is refused busy without entering its body or changing any file, and after release the holder writes
        its results and the retry with fresh evidence succeeds, because the guard spans the results publication
        (One mover writer)."""
        cases = (
            ("stage", fresh_batch, "staged", "purge"),
            ("purge", staged_batch, "purged", "undo"),
        )
        for holder_cmd, fixture, state, contender_cmd in cases:
            with self.subTest(holder=holder_cmd), fixture() as fx:
                sha = fx.purge_sha() if holder_cmd == "purge" else None
                with _PausedChild(fx, _apply_argv(fx, holder_cmd, sha), pause="write") as holder:
                    self.assertIsNone(holder.proc.poll())
                    self.assertEqual({entry.state for entry in mover_journal.entries(journal_lines(fx))}, {state})
                    self.assertFalse(os.path.exists(os.path.join(fx.out, f"{holder_cmd}-{BATCH}.csv")))
                    if holder_cmd == "purge":
                        self.assertFalse(os.path.exists(fx.staged(fx.first.source)))
                    contender_sha = fx.purge_sha() if contender_cmd == "purge" else None
                    before = fx.tree()
                    with _body_spy(contender_cmd) as entered:
                        code, out, err = fx.w.main(*_apply_argv(fx, contender_cmd, contender_sha))
                    self.assertEqual((code, entered), (6, []), err)
                    _assert_busy(self, err, contender_cmd)
                    self.assertEqual(fx.tree(), before)
                    self.assertIsNone(holder.proc.poll())
                    holder.release()
                    self.assertEqual(holder.finish(), (0, ""))
                self.assertTrue(os.path.exists(os.path.join(fx.out, f"{holder_cmd}-{BATCH}.csv")))
                self.assertEqual([row["state"] for row in fx.csv_rows(f"{holder_cmd}-{BATCH}.csv")],
                                 [state] * 3)
                _assert_journal_complete(self, fx, state)
                if holder_cmd == "stage":
                    fresh_sha = fx.purge_sha()
                    code, out, err = fx.w.main("purge", BATCH, "--apply", "--approved-sha256", fresh_sha)
                    self.assertEqual((code, err), (0, ""))
                    self.assertFalse(os.path.exists(fx.staged(fx.first.source)))
                    self.assertEqual([row["state"] for row in fx.csv_rows(f"purge-{BATCH}.csv")],
                                     ["purged"] * 3)
                else:
                    code, out, err = fx.w.main("undo", BATCH, "--apply")
                    self.assertEqual(code, 6)
                    self.assertIn("purged", out)
                    self.assertNotIn("finish", err.lower())
                    fresh_sha = fx.purge_sha()
                    code, out, err = fx.w.main("purge", BATCH, "--apply", "--approved-sha256", fresh_sha)
                    self.assertEqual((code, err), (0, ""))

    def test_one_mover_writer_body_spy_fires_on_a_dry_run_without_a_guard(self):
        """GIVEN no holder and a mover command without --apply, which takes no guard
        WHEN the command runs with the body spy in cli._COMMANDS
        THEN the spy records the command entry, proving the spy detects body entry when the guard does not refuse
        (One mover writer)."""
        with fresh_batch() as fx:
            with _body_spy("stage") as entered:
                code, out, err = fx.w.main("stage", fx.list_path, "--approved-sha256", fx.sha)
            self.assertEqual((code, entered), (0, ["stage"]), err)
        with staged_batch() as fx:
            for argv in (["undo", BATCH], ["purge", BATCH]):
                with self.subTest(command=argv[0]), _body_spy(argv[0]) as entered:
                    code, out, err = fx.w.main(*argv)
                    self.assertEqual((code, entered), (0, [argv[0]]), err)

    def test_one_mover_writer_each_apply_succeeds_alone_without_contention(self):
        """GIVEN no holder and a fresh or staged tree
        WHEN stage, undo or purge --apply runs alone
        THEN it exits 0 and writes its journal start line and expected endpoints, the control for the contention tests
        (One mover writer)."""
        with fresh_batch() as fx:
            code, out, err = fx.stage()
            self.assertEqual((code, err), (0, ""))
            self.assertEqual(journal_lines(fx)[0]["op"], "stage")
            self.assertTrue(os.path.exists(fx.staged(fx.first.source)))
        with staged_batch() as fx:
            code, out, err = fx.w.main("undo", BATCH, "--apply")
            self.assertEqual((code, err), (0, ""))
            self.assertEqual([line["op"] for line in journal_lines(fx) if line["event"] == "start"],
                             ["stage", "undo"])
            self.assertTrue(os.path.exists(fx.first.source))
        with staged_batch() as fx:
            sha = fx.purge_sha()
            code, out, err = fx.w.main("purge", BATCH, "--apply", "--approved-sha256", sha)
            self.assertEqual((code, err), (0, ""))
            self.assertEqual([line["op"] for line in journal_lines(fx) if line["event"] == "start"],
                             ["stage", "purge"])
            self.assertFalse(os.path.exists(fx.staged(fx.first.source)))

    def test_one_mover_writer_a_stalled_cli_worker_keeps_the_reservation_until_it_finishes(self):
        """GIVEN a stage or purge --apply child process whose worker blocks in a read past --stall-seconds while the
        watcher unwinds by an abort that returns or raises
        WHEN a contender tries to reserve the work folder before and after the worker finishes
        THEN the contender is refused until the worker releases and the handle closes, and then acquires, because
        the command line must keep the reservation on its seams so a stalled watcher never admits a contender
        while the worker could still write (One mover writer)."""
        for command in ("stage", "purge"):
            for abort_raises in (False, True):
                with self.subTest(command=command, abort_raises=abort_raises):
                    fixture = fresh_batch() if command == "stage" else staged_batch()
                    with fixture as fx:
                        sha = fx.purge_sha() if command == "purge" else None
                        spec = _child_spec(fx, [*_apply_argv(fx, command, sha), "--stall-seconds", "0.5"],
                                           abort_raises=abort_raises)
                        proc = _start_child("import test_cli_mover as m; m._stalled_child()", json.dumps(spec))
                        try:
                            expected = "raised abort raised\n" if abort_raises else "returned 5\n"
                            _expect_child_line(self, proc, expected)
                            self.assertIsNone(proc.poll())
                            with _end_child_after(proc), self.assertRaises(mover_seams.Busy):
                                mover_seams.reserve(fx.w.base)
                            proc.stdin.write("release\n")
                            proc.stdin.flush()
                            _expect_child_line(self, proc, "closed\n")
                            self.assertIsNone(proc.poll())
                            with _end_child_after(proc):
                                reservation = mover_seams.reserve(fx.w.base)
                                reservation.release()
                            proc.stdin.write("quit\n")
                            proc.stdin.flush()
                            self.assertEqual(proc.wait(CHILD_WAIT), 0)
                            self.assertEqual(proc.stderr.read(), "")
                        finally:
                            _close_child(proc)


if __name__ == "__main__":
    unittest.main()

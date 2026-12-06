import contextlib
import csv
import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
import threading
import unittest
from unittest import mock

from lrclean import cli, cli_mover, mover_files, mover_journal, mover_purge, mover_seams, store
from mover_world import BATCH, World

MTIME = 1_700_000_000_000_000_000
LINKABLE = ((), ("work",), ("work", "staging"), ("work", "journal"), ("out",))  # the tool's folders (RC-103)

class MoverCase(unittest.TestCase):
    """A World with a catalog scan, a summary naming it, and a list of two archived rows (the second has no sidecar)."""

    def setUp(self):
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
        _path, sha = self.removal_list([])
        for apply in (False, True):
            with self.subTest(apply=apply):
                self.assertEqual(self.stage(sha=sha, apply=apply)[0], 0)

    def test_rule44_a_stall_is_exit_5_and_nothing_is_renamed_or_written_as_results(self):
        patch, finish = self.stall_on(self.first[0])
        before = self.w.listing()
        with patch:
            code, _out, _err = self.stage("--stall-seconds", "10")
        finish()
        self.assertEqual((code, self.w.aborted, self.w.listing()), (5, [5], before))
        self.assertFalse(os.path.exists(os.path.join(self.out, f"stage-{BATCH}.csv")))

    def test_rule43_stage_names_the_batch_and_any_journal_on_stderr_before_abort(self):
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
        before = self.tree()
        code, out, err = self.stage(apply=False)
        self.assertEqual((code, err, self.tree()), (0, "", before))
        self.assertEqual(self.rows_in(out, "would_stage"), 2)
        self.assertIn(self.sha, out)

    def test_rule34_stage_refuses_unmatched_role_entry_before_writing_journal_or_moving(self):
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
        _code, out, _err = self.stage(apply=False)
        self.assertRegex(out, r"(?i)hashed only with --apply.*hold a row marked would_stage")

    def test_rule32_a_copy_of_the_list_with_its_own_sha_is_exit_2_and_the_opener_is_never_called(self):
        copy = os.path.join(self.out, "copy.csv")
        shutil.copy(self.list_path, copy)
        calls = []
        with mock.patch.object(self.w, "opener", lambda path: calls.append(path)):
            code, _out, err = self.stage(sha=self.sha, list_path=copy)
        self.assertEqual((code, calls), (2, []))
        self.assertIn("reject-removal-list.csv", err)
        self.assertEqual(self.stage(apply=False)[0], 0)  # the real file is accepted

    def test_rule32_an_upper_case_approval_is_accepted(self):
        self.assertEqual(self.stage(sha=self.sha.upper(), apply=False)[0], 0)
        self.assertEqual(self.stage(sha=self.sha.upper())[0], 0)
        with open(self.journal(), encoding="utf-8") as handle:
            self.assertEqual(json.loads(handle.readline())["approved_sha256"], self.sha)  # kept in lower case

    def test_rule32_a_wrong_sha_is_exit_2_with_the_computed_one_before_any_other_read(self):
        calls, opened = [], []
        real_opener, real_stat = self.w.opener, self.w.stat
        spies = {"processes": lambda: calls.append("processes") or [],
                 "stat": lambda path: calls.append(path) or real_stat(path)}
        with mock.patch.object(self.w, "opener", lambda path: opened.append(path) or real_opener(path)), \
                self.keywords(**spies):
            for wrong in ("cd" * 32, self.sha[:63], ""):
                with self.subTest(wrong=wrong):
                    code, _out, err = self.stage(sha=wrong, apply=False)
                    self.assertEqual(code, 2)
                    self.assertIn(self.sha, err)
        self.assertEqual((calls, set(opened)), ([], {self.list_path}))

    def test_rule32_a_list_that_is_missing_is_exit_2_and_changes_nothing(self):
        os.remove(self.list_path)
        before = self.tree()
        self.assertEqual((self.stage(apply=False)[0], self.tree()), (2, before))

    def test_rule32_only_is_repeatable_and_picks_rows_and_an_unknown_name_is_exit_2(self):
        code, out, _err = self.stage("--only", self.second[0], "--only", self.first[0], apply=False)
        self.assertEqual((code, self.rows_in(out, "would_stage")), (0, 2))
        code, out, _err = self.stage("--only", self.second[0], apply=False)
        self.assertEqual((code, self.rows_in(out, "would_stage")), (0, 1))
        self.assertEqual(self.stage("--only", os.path.join(self.w.photo_root, "none.ARW"), apply=False)[0], 2)

    def test_rule36_a_sidecar_shared_with_a_row_only_leaves_out_holds_the_selected_row(self):
        twin = (self.second[0], *self.second[1:3], self.first[3], *self.second[4:])
        _path, sha = self.removal_list([self.first, twin])
        code, out, _err = self.stage("--only", self.first[0], sha=sha)
        self.assertEqual(code, 6)
        self.assertIn("shared_sidecar", out)
        self.assertTrue(os.path.exists(self.first[0]))

    def test_rule33_a_source_outside_photo_root_is_exit_2_only_when_its_row_is_selected(self):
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
        def write(path, data):
            raise OSError("results refused")
        with self.keywords(write=write):
            code, _out, err = self.stage()
        self.assertEqual(code, 6)
        self.assertIn(self.journal(), err)
        self.assertTrue(os.path.exists(self.staged(self.first[0])))  # the files had moved: the journal holds that

    def test_rule43_stall_seconds_of_zero_or_not_a_number_is_refused_by_stage(self):
        for value in ("0", "-1", "nan", "inf"):
            with self.subTest(value=value):
                self.assertEqual(self.stage("--stall-seconds", value, apply=False)[0], 2)

    def test_rule33_the_gate_refuses_a_running_lightroom_with_exit_3_before_anything_moves(self):
        before = self.tree()
        with self.keywords(processes=lambda: ["Lightroom.exe"]):
            self.assertEqual((self.stage()[0], self.tree()), (3, before))


    def test_rc104_an_older_list_copied_over_the_official_path_is_exit_4_and_nothing_moves(self):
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
        with open(self.summary, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(self.scan_text)
        before = self.tree()
        self.assertEqual((self.stage()[0], self.tree()), (4, before))

    def test_rc103_a_linked_tool_folder_is_exit_2_for_stage_and_nothing_is_written(self):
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

class UndoPurgeCommandTests(MoverCase):
    def setUp(self):
        super().setUp()
        self.assertEqual(self.stage()[0], 0)
        self.listed = self.w.listing()

    def test_rc103_a_linked_tool_folder_is_exit_2_for_undo_and_purge_and_nothing_is_written(self):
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
        code, out, err = self.w.main("undo", BATCH, "--apply")
        self.assertEqual((code, err, self.rows_in(out, "restored")), (0, "", 2))
        self.assertIn(f"    {self.first[3][0]}", out)
        self.assertEqual(self.w.listing().keys(), {*self.listed, self.first[0], *self.first[3], self.second[0]})
        self.assertEqual(self.w.main("undo", BATCH, "--apply")[0], 0)

    def test_rule42_a_dry_run_of_undo_and_of_purge_changes_nothing_and_names_what_apply_would_do(self):
        before = self.tree()
        code, out, _err = self.w.main("undo", BATCH)
        self.assertEqual((code, self.rows_in(out, "would_restore"), self.tree()), (0, 2, before))
        self.assertIn(f"{self.staged(self.first[0])} -> {self.first[0]}", out)
        code, out, _err = self.w.main("purge", BATCH)
        self.assertEqual((code, self.rows_in(out, "would_purge"), self.tree()), (0, 2, before))
        self.assertNotIn(f"    {self.first[0]}", out)

    def test_rule43_stall_seconds_of_zero_or_not_a_number_is_refused_by_purge(self):
        for value in ("0", "-1", "nan", "inf"):
            with self.subTest(value=value):
                self.assertEqual(self.w.main("purge", BATCH, "--stall-seconds", value)[0], 2)
        self.assertEqual(self.w.main("purge", BATCH, "--stall-seconds", "0.5")[0], 0)

    def test_rule33_undo_runs_with_lightroom_open_and_opens_no_database(self):
        calls = []
        with self.keywords(processes=lambda: calls.append(1) or ["Lightroom.exe"]), \
                mock.patch.object(cli.store, "connect", side_effect=AssertionError("opened the database")):
            code, _out, err = self.w.main("undo", BATCH, "--apply")
        self.assertEqual((code, err, calls), (0, "", []))

    def test_rule33_purge_with_another_purge_set_sha_is_exit_2_and_deletes_nothing(self):
        sha = self.purge_sha()
        before = self.tree()
        for approval in ("cd" * 32, sha[:63], None):
            with self.subTest(approval=approval):
                args = ["--approved-sha256", approval] if approval else []
                code, _out, err = self.w.main("purge", BATCH, "--apply", *args)
                self.assertEqual((code, sha in err, self.tree()), (2, True, before))

    def test_rule41_purge_deletes_the_approved_set_without_the_freshness_evidence_and_writes_the_results(self):
        os.remove(self.summary)  # rule 33: purge skips the freshness test
        code, _out, err = self.w.main("purge", BATCH, "--apply", "--approved-sha256", self.purge_sha().upper())
        self.assertEqual((code, err), (0, ""))
        self.assertFalse(any(os.path.exists(self.staged(p)) for p in (self.first[0], *self.first[3], self.second[0])))
        self.assertEqual([row["state"] for row in self.csv_rows(f"purge-{BATCH}.csv")], ["purged"] * 3)
        self.assertEqual(self.w.main("purge", BATCH, "--apply", "--approved-sha256", self.purge_sha())[0], 0)

    def test_rule33_purge_refuses_in_the_order_roots_approval_lightroom_coverage(self):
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

    def test_rule44_an_unplaced_row_is_exit_6_and_the_other_row_is_done(self):
        self.unplace_second()
        code, out, _err = self.w.main("undo", BATCH, "--apply")
        self.assertEqual((code, os.path.exists(self.first[0])), (6, True))
        self.assertIn(f"refused {self.second[0]} unplaced", out)
        self.assertTrue(os.path.exists(self.staged(self.second[0])))

    def test_rule44_an_unplaced_row_is_held_by_purge_and_the_other_row_is_purged(self):
        self.unplace_second()
        self.assertNotEqual(self.second[0], self.staged(self.second[0]))
        code, out, _err = self.w.main("purge", BATCH, "--apply", "--approved-sha256", self.purge_sha())
        self.assertEqual(code, 6)
        self.assertIn(f"held {self.second[0]} unplaced\n    {self.second[0]}\n", out)
        self.assertFalse(os.path.exists(self.staged(self.first[0])))
        self.assertEqual([(row["state"], row["reason"]) for row in self.csv_rows(f"purge-{BATCH}.csv")],
                         [("purged", ""), ("purged", ""), ("held", "unplaced")])

    def test_rule44_an_invalid_journal_line_is_exit_2_for_undo_and_purge_and_changes_nothing(self):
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
        self.append_begin_of_second("purge")
        sha = self.purge_sha()
        for argv in (["purge", BATCH], ["purge", BATCH, "--apply", "--approved-sha256", sha]):
            with self.subTest(apply="--apply" in argv), self.looks(self.second[0]) as calls:
                self.w.main(*argv)
                self.assertEqual(len(calls), 1)

    def test_rule39_a_row_with_no_usable_family_is_exit_2_for_purge_and_undo_restores_as_before(self):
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
        advice = "an open stage or restore step remains in staging; undo places it"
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

    def test_rule40_undo_of_a_stage_step_that_never_ran_skips_the_row_and_says_why(self):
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
        def refuse(src, dst):
            raise OSError("rename refused")
        with mock.patch.object(self.w, "rename", refuse):
            code, _out, err = self.w.main("undo", BATCH, "--apply")
        self.assertEqual(code, 6)
        self.assertIn(self.journal(), err)
        self.assertIn("rename refused", err)

    def test_rule44_an_oserror_of_a_remove_stops_purge_with_exit_6_naming_the_journal(self):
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
        sha = self.purge_sha()
        self.assertEqual(self.w.main("purge", BATCH, "--apply", "--approved-sha256", sha.upper())[0], 0)
        starts = self.starts()
        self.assertEqual([start["op"] for start in starts], ["stage", "purge"])
        self.assertEqual((starts[1]["batch"], starts[1]["purge_sha256"]), (BATCH, sha))

    def test_rule41_the_start_line_of_undo_names_its_op_and_batch(self):
        self.assertEqual(self.w.main("undo", BATCH, "--apply")[0], 0)
        starts = self.starts()
        self.assertEqual([(start["op"], start["batch"]) for start in starts], [("stage", BATCH), ("undo", BATCH)])

    def test_rule33_a_journal_original_outside_photo_root_is_exit_2_for_purge_and_deletes_nothing(self):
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
        sha = self.purge_sha()
        before = self.tree()
        with self.keywords(volume_of=lambda path: "one"):
            code, _out, err = self.w.main("purge", BATCH, "--apply", "--approved-sha256", sha)
        self.assertEqual((code, self.tree()), (2, before))
        self.assertIn("archive_roots", err)

    def test_rule44_a_stall_of_purge_is_exit_5_and_deletes_nothing(self):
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
        argv = ["purge", BATCH, "--apply", "--approved-sha256", self.purge_sha(), "--stall-seconds", "10"]
        code, err, out, journal_exists = self.ended_by_a_stall(argv, self.staged(self.first[0]))
        batch, journal = f"batch {BATCH}", f"journal {self.journal()}"
        self.assertEqual(code, 5)
        self.assertTrue(journal_exists)
        self.assertEqual(err, f"{batch}\n{journal}\n")
        self.assertNotIn(batch, out)
        self.assertNotIn(journal, out)

    def test_rule44_a_bad_batch_a_missing_journal_and_a_journal_without_a_start_line_are_exit_2(self):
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
        code, out, _err = self.stage()
        self.assertEqual(code, 0)
        self.assertIn(f"batch {BATCH}", out)
        self.assertIn(self.journal(), out)
        self.assertIn(os.path.join(self.out, f"stage-{BATCH}.csv"), out)

    def test_stage_dry_run_and_apply_list_every_file_of_every_row_sidecars_included(self):
        for apply in (False, True):  # the dry run changes nothing, so the apply that follows is the first batch
            code, out, _err = self.stage(apply=apply)
            self.assertEqual(code, 0)
            for path in self.files():
                with self.subTest(apply=apply, path=path):
                    self.assertIn(f"    {path}", out)

    def test_a_held_row_ends_with_a_stderr_line_and_one_sentence_for_its_reason_code(self):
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
        code, out, err = self.stage()
        self.assertEqual((code, err), (0, ""))
        self.assertNotIn("changed:", out)

    def test_an_unknown_only_says_the_row_is_named_by_its_source_as_written(self):
        code, _out, err = self.stage("--only", "shoot-a/IMG_0002.ARW", apply=False)
        self.assertEqual(code, 2)
        self.assertIn("shoot-a/img_0002.arw", err)
        self.assertIn("source", err)
        self.assertIn("full path", err)

    def staged_files(self):
        return [self.staged(path) for path in self.files()]

    def test_undo_apply_ends_with_the_batch_and_the_journal(self):
        self.stage()
        code, out, _err = self.w.main("undo", BATCH, "--apply")
        self.assertEqual(code, 0)
        self.assertIn(f"batch {BATCH}", out)
        self.assertIn(self.journal(), out)

    def test_undo_dry_run_prints_each_rename_and_each_refusal(self):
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
        self.stage()
        for path in (self.first[0], self.second[0]):
            os.utime(self.staged(path), ns=(MTIME, MTIME))  # the staged file is no longer the one that was staged
        code, out, err = self.w.main("undo", BATCH)
        self.assertEqual(code, 6)
        self.assertEqual(self.rows_in(out, "refused"), 2)
        self.assertRegex(err, r"^2 row")
        self.assertNotIn("nothing to undo", out)

    def test_undo_of_a_finished_batch_says_there_is_nothing_to_do_and_gives_no_apply_hint(self):
        self.stage()
        self.w.main("undo", BATCH, "--apply")
        code, out, _err = self.w.main("undo", BATCH)
        self.assertEqual(code, 0)
        self.assertIn("nothing to undo", out)
        self.assertNotIn("--apply", out)

    def test_purge_dry_run_lists_every_staged_file_with_its_bytes_the_total_and_the_sha(self):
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
        self.stage()
        code, out, _err = self.w.main("purge", BATCH)
        self.assertEqual(code, 0)
        first_file = min(out.index(f"    {path} ") for path in self.staged_files())
        self.assertRegex(out[:first_file], r"(?m)^files that --apply would delete:$")
        self.assertRegex(out, r"(?i)hashed only with --apply.*hold a row marked would_purge")

    def test_purge_dry_run_totals_only_the_would_purge_files_and_lists_held_files_apart(self):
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
        self.stage()
        sha = self.purge_sha()
        code, out, _err = self.w.main("purge", BATCH, "--apply", "--approved-sha256", sha)
        self.assertEqual(code, 0)
        self.assertIn(f"batch {BATCH}", out)
        self.assertIn(self.journal(), out)
        self.assertIn(os.path.join(self.out, f"purge-{BATCH}.csv"), out)

    def test_purge_of_a_finished_batch_says_there_is_nothing_to_do_and_gives_no_approval_hint(self):
        self.stage()
        self.w.main("purge", BATCH, "--apply", "--approved-sha256", self.purge_sha())
        code, out, _err = self.w.main("purge", BATCH)
        self.assertEqual(code, 0)
        self.assertIn("nothing to purge", out)
        self.assertNotIn("open stage step", out)
        self.assertNotIn("--apply", out)

    def test_a_held_purge_ends_with_a_stderr_line_and_the_reason_sentence(self):
        self.stage()
        self.unplace_second()
        code, out, err = self.w.main("purge", BATCH, "--apply", "--approved-sha256", self.purge_sha())
        self.assertEqual(code, 6)
        self.assertRegex(err, r"^1 row")
        self.assertEqual(sum(line.startswith("unplaced:") for line in out.splitlines()), 1)

class MoverSeamsTests(MoverCase):
    def test_world_main_hands_cli_main_every_seam_of_the_world(self):
        with mock.patch.object(cli, "main", return_value=0) as patched:
            self.w.main("undo", BATCH)
        keywords = patched.call_args.kwargs
        for name in ("is_link", "remove", "rmdir", "makedirs", "listdir", "append", "write", "rename", "opener"):
            with self.subTest(seam=name):
                self.assertEqual(keywords[name], getattr(self.w, name))

    def test_main_builds_the_seams_the_commands_use_from_its_keywords(self):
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

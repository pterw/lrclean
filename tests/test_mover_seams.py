import contextlib
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import contextmanager
from types import SimpleNamespace
from unittest import mock

import synth
from lrclean import hashing, mover_journal, mover_seams, paths, store
from lrclean.mover_seams import Stopped, WriteRefused
from mover_world import BATCH, Outside, World, fresh_batch, staged_batch

WAIT = 10  # seconds a test waits for a thread before it fails


class WorldCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.world = World(tmp.name)
        self.ctx = self.world.ctx()
        self.folders = self.ctx.folders
        base = self.world.base
        self.dirs = {"journal": os.path.join(base, "work", "journal"), "out": os.path.join(base, "out"),
                     "staging": os.path.join(base, "work", "staging"), "source": self.world.photo_root}


class AllowedTests(WorldCase):
    def test_rule_38_each_kind_allows_a_file_in_its_own_folder(self):
        """GIVEN paths inside each kind's folder
        WHEN allowed checks them
        THEN Rule 38 returns True."""
        for kind, folder in self.dirs.items():
            with self.subTest(kind):
                self.assertTrue(mover_seams.allowed(self.folders, os.path.join(folder, "a", "f.txt"), kind))

    def test_rule_38_each_kind_refuses_a_path_of_another_kind(self):
        """GIVEN a path belonging to a different kind
        WHEN allowed checks it
        THEN Rule 38 returns False."""
        for kind in self.dirs:
            for other, folder in self.dirs.items():
                if other != kind:
                    with self.subTest(kind=kind, other=other):
                        self.assertFalse(mover_seams.allowed(self.folders, os.path.join(folder, "f"), kind))

    def test_rule_38_a_sibling_folder_with_a_common_prefix_is_not_under_the_folder(self):
        """GIVEN a sibling folder sharing a name prefix
        WHEN allowed checks it
        THEN Rule 38 returns False."""
        for kind, folder in self.dirs.items():
            with self.subTest(kind):
                self.assertFalse(mover_seams.allowed(self.folders, folder + "-x/f", kind))

    def test_rule_38_the_write_folder_itself_is_allowed_but_the_photo_root_itself_is_not_and_a_climb_is_refused(self):
        """GIVEN each folder root or a parent climb
        WHEN allowed checks
        THEN only write roots pass and climbs fail Rule 38."""
        for kind, folder in self.dirs.items():
            with self.subTest(kind=kind, case="folder"):
                self.assertEqual(mover_seams.allowed(self.folders, folder, kind), kind != "source")
            with self.subTest(kind=kind, case="climb"):
                self.assertFalse(mover_seams.allowed(self.folders, os.path.join(folder, "..", "..", "f"), kind))

    def test_rule_38_a_path_that_is_not_absolute_is_refused_even_if_it_resolves_inside_the_folder(self):
        """GIVEN bare or relative paths resolving inside a folder
        WHEN allowed checks them
        THEN Rule 38 returns False."""
        for kind, folder in self.dirs.items():
            with self.subTest(kind=kind, case="bare"):
                self.assertFalse(mover_seams.allowed(self.folders, "f", kind))
        inside = os.path.join(self.dirs["journal"], "f")
        # Taken from the temporary folder, so the relative spelling exists even when the checkout is on another
        # drive (issue #13); the working folder is restored before the temporary folder is removed.
        self.enterContext(contextlib.chdir(os.path.dirname(self.dirs["journal"])))
        relative = os.path.relpath(inside)
        self.assertFalse(os.path.isabs(relative))
        self.assertFalse(mover_seams.allowed(self.folders, relative, "journal"))

    def test_rule_38_a_name_in_another_case_or_with_forward_slashes_is_the_same_folder(self):
        """GIVEN uppercase or forward-slash spellings
        WHEN allowed checks them
        THEN Rule 38 treats them as the same folder."""
        for kind, folder in self.dirs.items():
            with self.subTest(kind=kind, case="upper"):
                self.assertTrue(mover_seams.allowed(self.folders, os.path.join(folder.upper(), "f"), kind))
            with self.subTest(kind=kind, case="slashes"):
                self.assertTrue(mover_seams.allowed(self.folders, folder.replace("\\", "/") + "/f", kind))

    def test_rule_38_containment_uses_literal_names_and_refuses_streams(self):
        """GIVEN paths whose folder or name ends in a dot or a space, and a stream
        WHEN allowed checks them
        THEN `staging.` is another folder than `staging`, an odd name below the folder is allowed, and a stream is
        refused, because the file calls open each name as it is spelled (Rule 38)."""
        staging, photos = self.dirs["staging"], self.dirs["source"]
        beside = os.path.join(staging + ".", "x")
        self.assertEqual(os.path.abspath(beside), os.path.join(staging, "x"))  # what a check by `abspath` would see
        cases = [
            ("beside staging", beside, "staging", False),
            ("beside staging, with the prefix", "\\\\?\\" + beside, "staging", False),
            ("a folder ending in a dot", os.path.join(staging, "b.", "x"), "staging", True),
            ("a folder ending in a space and a name in a dot", os.path.join(staging, "b ", "x."), "staging", True),
            ("a stream", os.path.join(staging, "x:stream"), "staging", False),
            ("beside the photo root", os.path.join(photos + ".", "x"), "source", False),
            ("a photo ending in a space", os.path.join(photos, "x "), "source", True),
        ]
        for name, path, kind, expected in cases:
            with self.subTest(name):
                self.assertIs(mover_seams.allowed(self.folders, path, kind), expected)
        with self.subTest("a write folder that names no exact folder"):
            nameless = self.folders._replace(photo_root="photos")
            self.assertIs(mover_seams.allowed(nameless, "\\\\srv\\share\\x", "source"), False)

    def test_rule_38_an_archive_root_and_a_backup_root_are_refused_for_every_kind(self):
        """GIVEN paths under archive or backup roots
        WHEN allowed checks any kind
        THEN Rule 38 returns False."""
        backup_root = os.path.join(self.world.tmp, "backup-1")
        for root in (*self.world.archive_roots, backup_root):
            for kind in self.dirs:
                with self.subTest(root=os.path.basename(root), kind=kind):
                    self.assertFalse(mover_seams.allowed(self.folders, os.path.join(root, "f"), kind))

    def test_rule_38_source_refuses_a_path_outside_photo_root(self):
        """GIVEN a path outside photo_root
        WHEN allowed checks source
        THEN Rule 38 returns False."""
        outside = os.path.join(self.world.tmp, "elsewhere", "f")
        self.assertFalse(mover_seams.allowed(self.folders, outside, "source"))

    def test_rule_38_an_unknown_kind_is_refused(self):
        """GIVEN an unknown kind name
        WHEN allowed checks a path
        THEN Rule 38 returns False."""
        self.assertFalse(mover_seams.allowed(self.folders, os.path.join(self.dirs["out"], "f"), "other"))

    def test_rule_38_check_write_raises_write_refused_for_a_refused_path_only(self):
        """GIVEN allowed and disallowed paths
        WHEN check_write runs
        THEN Rule 38 raises WriteRefused only on the bad path."""
        mover_seams.check_write(self.folders, os.path.join(self.dirs["out"], "f"), "out")
        with self.assertRaises(WriteRefused):
            mover_seams.check_write(self.folders, os.path.join(self.dirs["out"], "f"), "staging")


class GuardTests(WorldCase):
    def test_rule_43_guard_passes_while_running_and_refuses_a_bad_path(self):
        """GIVEN an unset stop flag
        WHEN guard checks good and bad paths
        THEN Rule 43 passes good and refuses bad."""
        mover_seams.guard(self.ctx, os.path.join(self.dirs["staging"], "f"), "staging")
        with self.assertRaises(WriteRefused):
            mover_seams.guard(self.ctx, os.path.join(self.dirs["out"], "f"), "staging")

    def test_rule_43_guard_raises_stopped_once_stop_is_set(self):
        """GIVEN stop is set and valid paths
        WHEN guard runs
        THEN Rule 43 raises Stopped."""
        self.ctx.stop.set()
        for kind, folder in self.dirs.items():
            with self.subTest(kind), self.assertRaises(Stopped):
                mover_seams.guard(self.ctx, os.path.join(folder, "f"), kind)

    def test_rule_43_a_stopped_guard_still_refuses_a_bad_path_as_write_refused(self):
        """GIVEN stop is set and a disallowed path
        WHEN guard runs
        THEN Rule 43 raises WriteRefused first."""
        self.ctx.stop.set()
        with self.assertRaises(WriteRefused):
            mover_seams.guard(self.ctx, os.path.join(self.dirs["out"], "f"), "staging")

    def test_rule_43_check_write_alone_passes_once_stop_is_set(self):
        """GIVEN stop is set and a valid journal path
        WHEN check_write runs
        THEN Rule 43 allows it without checking stop."""
        self.ctx.stop.set()
        mover_seams.check_write(self.folders, os.path.join(self.dirs["journal"], "f"), "journal")

    def test_rule_43_new_ctx_gives_each_ctx_its_own_unset_event(self):
        """GIVEN two mover contexts
        WHEN stop is set on one
        THEN Rule 43 leaves the other unset."""
        other = self.world.ctx()
        self.ctx.stop.set()
        self.assertFalse(other.stop.is_set())


class WatchTests(WorldCase):
    """`watch` runs `work` on a thread; a fake clock and a fake abort stand in for time and `os._exit`."""

    def setUp(self):
        super().setUp()
        self.events = []
        self.release = threading.Event()  # lets a stalled work go on once abort was called
        self.after = threading.Event()  # set when work has run to its end
        self.late = []
        self.fields = []

        def abort(code):
            self.events.append(("abort", code))
            self.release.set()

        self.world.abort = abort
        self.ctx = self.world.ctx()

    def journal_write(self, event, **fields):
        self.events.append((event, self.ctx.stop.is_set(), sorted(fields)))
        self.fields.append(fields)

    def scripted_clock(self):
        """A clock the work moves by hand; `reads` counts its calls, so work can wait for the watcher to poll."""
        self.now = [0.0]
        self.reads = []

        def clock():
            self.reads.append(self.now[0])
            return self.now[0]

        self.world.clock = clock
        self.ctx = self.world.ctx()

    def wait_for_polls(self, count):
        """Blocks the work thread until the clock was read `count` more times (or the watcher aborted)."""
        target = len(self.reads) + count
        for _ in range(WAIT * 1000):
            if len(self.reads) >= target or self.release.wait(0.001):
                return

    def watch(self, work, stall_seconds=3):
        return mover_seams.watch(work, ctx=self.ctx, stall_seconds=stall_seconds,
                                 journal_write=self.journal_write, poll=0.001)

    def late_work(self, ticks=0):
        """Work that ticks `ticks` times, waits for the abort, then tries every late step."""
        def work(tick):
            for _ in range(ticks):
                tick()
            self.assertTrue(self.release.wait(WAIT))
            try:
                for name, step in (
                    ("tick", tick),
                    ("journal", lambda: mover_seams.guard(self.ctx, os.path.join(self.dirs["journal"], "f"), "journal")),
                    ("rename", lambda: mover_seams.guard(self.ctx, os.path.join(self.dirs["staging"], "f"), "staging")),
                    ("remove", lambda: mover_seams.guard(self.ctx, os.path.join(self.dirs["source"], "f"), "source")),
                ):
                    try:
                        step()
                        self.late.append((name, "passed"))
                    except Stopped:
                        self.late.append((name, "Stopped"))
            finally:
                self.after.set()
        return work

    def test_rule_43_a_work_that_never_ticks_is_cut_at_the_limit(self):
        """GIVEN work that never ticks
        WHEN watch runs
        THEN Rule 43 cuts it at stall_seconds and aborts with code 5."""
        self.world.ticks = 0  # the clock advances one second per call
        result = self.watch(self.late_work(), stall_seconds=3)
        self.assertEqual(result, (None, True))
        self.assertTrue(self.after.wait(WAIT))
        self.assertEqual(self.events[-1], ("abort", 5))

    def test_rule_43_the_stop_flag_is_set_before_the_stalled_line_and_the_line_before_abort(self):
        """GIVEN stalled work
        WHEN watch intervenes
        THEN Rule 43 sets stop before logging stalled and logs before abort."""
        self.watch(self.late_work())
        self.assertEqual(self.events, [("stalled", True, ["seconds"]), ("abort", 5)])
        self.assertTrue(self.after.wait(WAIT))

    def test_rule_43_a_work_that_ticks_then_stops_is_cut(self):
        """GIVEN work that ticks several times then stalls
        WHEN watch runs
        THEN Rule 43 aborts it as stalled."""
        result = self.watch(self.late_work(ticks=4))
        self.assertEqual(result, (None, True))
        self.assertEqual([event[0] for event in self.events], ["stalled", "abort"])
        self.assertTrue(self.after.wait(WAIT))

    def test_rule_43_a_work_that_ticks_to_the_end_finishes(self):
        """GIVEN work ticking within stall_seconds between ticks
        WHEN watch runs
        THEN Rule 43 lets it finish."""
        self.scripted_clock()

        def work(tick):
            for _ in range(4):  # 8 s in all against a 3 s limit, but 2 s between two ticks
                self.now[0] += 2
                tick()
                self.wait_for_polls(3)  # the watcher polls (tick reads the clock once too) before the next tick
            return "done"

        self.assertEqual(self.watch(work), ("done", False))
        self.assertEqual(self.events, [])
        self.assertGreaterEqual(len(self.reads), 12)

    def test_rule_43_the_stalled_line_carries_the_seconds_since_the_last_tick(self):
        """GIVEN work stalled for 7 seconds
        WHEN watch logs stalled
        THEN Rule 43 records seconds=7.0."""
        self.scripted_clock()

        def work(tick):
            self.now[0] = 7.0
            self.assertTrue(self.release.wait(WAIT))
            self.after.set()

        self.assertEqual(self.watch(work, stall_seconds=3), (None, True))
        self.assertTrue(self.after.wait(WAIT))
        self.assertEqual(self.fields, [{"seconds": 7.0}])

    def test_rule_43_a_gap_of_exactly_the_limit_is_not_a_stall_as_in_the_backup(self):
        """GIVEN a tick gap equal to stall_seconds
        WHEN watch polls
        THEN Rule 43 does not treat it as stalled."""
        self.scripted_clock()

        def work(tick):
            self.now[0] = 3.0  # exactly stall_seconds since the start
            self.wait_for_polls(3)
            return "done"

        self.assertEqual(self.watch(work, stall_seconds=3), ("done", False))
        self.assertEqual(self.events, [])

    def test_rule_43_a_tick_landing_after_the_first_look_at_the_clock_cancels_the_stall(self):
        """GIVEN a tick landing before the watcher's second clock read
        WHEN watch polls
        THEN Rule 43 cancels the stall."""
        reads, looked, ticked = [], threading.Event(), threading.Event()
        now = [0.0]

        def clock():
            reads.append(1)
            if len(reads) == 2:  # the watcher's first look sees 10 s of silence
                now[0] = 10.0
            if len(reads) == 3:  # a tick lands before the watcher's second look at the clock
                looked.set()
                self.assertTrue(ticked.wait(WAIT))
            return now[0]

        self.world.clock = clock
        self.ctx = self.world.ctx()

        def work(tick):
            self.assertTrue(looked.wait(WAIT))
            tick()
            ticked.set()
            return "done"

        self.assertEqual(self.watch(work, stall_seconds=3), ("done", False))
        self.assertEqual(self.events, [])
        self.assertFalse(self.ctx.stop.is_set())

    def test_rule_43_after_the_stall_tick_and_every_guard_raise_stopped_and_nothing_is_written(self):
        """GIVEN a stalled run after abort
        WHEN late work calls tick or guard
        THEN Rule 43 raises Stopped."""
        self.watch(self.late_work())
        self.assertTrue(self.after.wait(WAIT))
        self.assertEqual(self.late, [("tick", "Stopped"), ("journal", "Stopped"),
                                     ("rename", "Stopped"), ("remove", "Stopped")])

    def test_rule_43_an_exception_of_work_is_re_raised_and_nothing_is_aborted(self):
        """GIVEN work raising KeyError
        WHEN watch runs
        THEN Rule 43 re-raises it without setting stop or aborting."""
        def work(tick):
            tick()
            raise KeyError("boom")

        with self.assertRaises(KeyError):
            self.watch(work)
        self.assertEqual(self.events, [])
        self.assertFalse(self.ctx.stop.is_set())


class WriterTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name

    def test_rule_43_append_appends_and_fsyncs(self):
        """GIVEN sequential append calls
        WHEN append writes bytes
        THEN Rule 43 appends in order and fsyncs each write."""
        path = os.path.join(self.dir, "journal.jsonl")
        with mock.patch.object(mover_seams.os, "fsync") as fsync:
            mover_seams.append(path, b"one\n")
            mover_seams.append(path, b"two\n")
        self.assertEqual(fsync.call_count, 2)
        with open(path, "rb") as handle:
            self.assertEqual(handle.read(), b"one\ntwo\n")

    def test_rule_43_write_replaces_the_file_whole_and_leaves_no_temporary_file(self):
        """GIVEN an existing file
        WHEN write updates it
        THEN Rule 43 replaces via a same-dir temp file and cleans up."""
        path = os.path.join(self.dir, "out.csv")
        mover_seams.write(path, b"old")
        mover_seams.write(path, b"new")
        with open(path, "rb") as handle:
            self.assertEqual(handle.read(), b"new")
        self.assertEqual(os.listdir(self.dir), ["out.csv"])
        sources = []
        real_replace = os.replace

        def replace(source, target):
            sources.append(source)
            real_replace(source, target)

        with mock.patch.object(mover_seams.os, "replace", side_effect=replace):
            mover_seams.write(path, b"third")
        self.assertEqual([os.path.normcase(os.path.dirname(s)) for s in sources],
                         [os.path.normcase(self.dir)])

    def test_rule_43_write_leaves_no_temporary_file_and_keeps_the_old_one_when_it_fails(self):
        """GIVEN os.replace failing during write
        WHEN write runs
        THEN Rule 43 preserves the old file and removes the temp."""
        path = os.path.join(self.dir, "out.csv")
        mover_seams.write(path, b"old")
        with mock.patch.object(mover_seams.os, "replace", side_effect=OSError("denied")):
            with self.assertRaises(OSError):
                mover_seams.write(path, b"new")
        self.assertEqual(os.listdir(self.dir), ["out.csv"])
        with open(path, "rb") as handle:
            self.assertEqual(handle.read(), b"old")

    def test_rule_43_write_never_touches_a_file_that_is_already_named_like_its_temporary_file(self):
        """GIVEN an existing .tmp file beside the target
        WHEN write fails
        THEN Rule 43 leaves the pre-existing .tmp intact."""
        path = os.path.join(self.dir, "out.csv")
        other = path + ".tmp"
        with open(other, "wb") as handle:
            handle.write(b"not ours")
        mover_seams.write(path, b"new")
        with mock.patch.object(mover_seams.os, "replace", side_effect=OSError("denied")):
            with self.assertRaises(OSError):
                mover_seams.write(path, b"newer")
        self.assertEqual(sorted(os.listdir(self.dir)), ["out.csv", "out.csv.tmp"])
        with open(other, "rb") as handle:
            self.assertEqual(handle.read(), b"not ours")

    def test_rule_43_write_fsyncs_the_temporary_file_before_it_replaces_the_target(self):
        """GIVEN a write call
        WHEN os.fsync and os.replace run
        THEN Rule 43 fsyncs before replacing."""
        calls = []
        real_replace = os.replace

        def replace(source, target):
            calls.append("replace")
            real_replace(source, target)

        with mock.patch.object(mover_seams.os, "fsync", side_effect=lambda fd: calls.append("fsync")), \
                mock.patch.object(mover_seams.os, "replace", side_effect=replace):
            mover_seams.write(os.path.join(self.dir, "out.csv"), b"x")
        self.assertEqual(calls, ["fsync", "replace"])


class PathRuleWriterTests(unittest.TestCase):
    def test_append_reaches_a_folder_whose_name_ends_in_a_dot(self):
        """GIVEN a journal path in a folder whose name ends in a dot and a plain neighbour of the stripped name,
        WHEN mover_seams.append writes bytes,
        THEN they land in the literal dotted folder and not in the stripped neighbour (#21)."""
        root = synth.long_tree(self)
        folder = os.path.join(root, "w.")
        path = os.path.join(folder, "journal.jsonl")
        os.makedirs(paths.fs_path(folder))
        os.makedirs(os.path.join(root, "w"))
        self.assertNotEqual(os.path.abspath(path), path)
        mover_seams.append(path, b"one\n")
        with open(paths.fs_path(path), "rb") as handle:
            self.assertEqual(handle.read(), b"one\n")
        self.assertEqual(os.listdir(os.path.join(root, "w")), [])

    def test_write_reaches_a_long_folder(self):
        """GIVEN a results path in a folder longer than 247 characters,
        WHEN mover_seams.write replaces its file,
        THEN the bytes reach the target through the path rule (#21)."""
        root = synth.long_tree(self)
        folder = os.path.join(root, *["d" * 40] * 6)
        path = os.path.join(folder, "results.csv")
        self.assertGreater(len(path), 260)
        os.makedirs(paths.fs_path(folder))
        mover_seams.write(path, b"old")
        mover_seams.write(path, b"new")
        with open(paths.fs_path(path), "rb") as handle:
            self.assertEqual(handle.read(), b"new")
        self.assertEqual(os.listdir(paths.fs_path(folder)), ["results.csv"])


class JournalPrepareTests(unittest.TestCase):
    def test_prepare_makedirs_the_prefixed_journal_folder_and_events_keep_the_plain_folder(self):
        """GIVEN a synthetic journal path under a base whose name ends in a dot and recording seams,
        WHEN Journal.write prepares and writes its first event,
        THEN makedirs gets the prefixed folder while the journal is read and written under its plain path
        (the opener and append seams receive the plain journal path, #21)."""
        root = "C:\\shoot-a"
        base = os.path.join(root, "w.")
        folder = os.path.join(base, "work", "journal")
        path = os.path.join(folder, f"mover-{BATCH}.jsonl")
        self.assertNotEqual(paths.fs_path(folder), folder)
        calls = {"makedirs": [], "append": [], "opener": []}

        def makedirs(target, exist_ok=False):
            calls["makedirs"].append((target, exist_ok))

        def opener(target):
            calls["opener"].append(target)
            raise FileNotFoundError(target)

        def append(target, data):
            calls["append"].append((target, data))

        seams = mover_seams.REAL._replace(makedirs=makedirs, opener=opener, append=append)
        ctx = mover_seams.new_ctx(seams, mover_seams.Folders(base, root), base, BATCH)
        journal = mover_journal.Journal(path, ctx)
        journal.write("start", op="stage", batch=BATCH)
        self.assertEqual(calls["makedirs"], [(paths.fs_path(folder), True)])
        self.assertEqual(calls["opener"], [path])
        self.assertEqual([target for target, _ in calls["append"]], [path])
        self.assertEqual(json.loads(calls["append"][0][1].decode())["event"], "start")


class RealSeamsTests(unittest.TestCase):
    def test_rule_38_real_members_are_the_frozen_objects(self):
        """GIVEN mover_seams.REAL
        WHEN its fields are inspected
        THEN Rule 38 freezes the real system functions."""
        real = mover_seams.REAL
        self.assertEqual(
            (real.stat, real.attrs_of, real.opener, real.rename, real.remove, real.rmdir, real.makedirs,
             real.listdir, real.append, real.write, real.clock, real.abort, real.now),
            (os.stat, None, hashing.open_binary, os.rename, os.remove, os.rmdir, os.makedirs, os.listdir,
             mover_seams.append, mover_seams.write, time.monotonic, os._exit, store.utc_now))

    def make_dirs(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        target = os.path.join(tmp.name, "target")
        os.mkdir(target)
        return tmp.name, target

    def test_rule_70_is_link_is_false_for_a_plain_folder(self):
        """GIVEN an ordinary directory
        WHEN REAL.is_link checks it
        THEN Rule 70 returns False."""
        _, target = self.make_dirs()
        self.assertFalse(mover_seams.REAL.is_link(target))

    @unittest.skipUnless(os.name == "nt", "junctions exist on Windows only")
    def test_rule_70_is_link_is_true_for_a_junction(self):
        """GIVEN a Windows directory junction
        WHEN REAL.is_link checks it
        THEN Rule 70 returns True."""
        tmp, target = self.make_dirs()
        link = os.path.join(tmp, "junction")
        subprocess.run(["cmd", "/c", "mklink", "/J", link, target], check=True, capture_output=True, timeout=30)
        self.addCleanup(os.rmdir, link)  # runs before the temporary folder is removed
        self.assertTrue(mover_seams.REAL.is_link(link))

    def test_rule_70_is_link_is_true_for_a_symbolic_link(self):
        """GIVEN a directory symlink
        WHEN REAL.is_link checks it
        THEN Rule 70 returns True."""
        tmp, target = self.make_dirs()
        link = os.path.join(tmp, "symlink")
        try:
            os.symlink(target, link, target_is_directory=True)
        except OSError as exc:
            self.skipTest(f"creating a symbolic link is not permitted here: {exc}")
        self.addCleanup(os.rmdir, link)
        self.assertTrue(mover_seams.REAL.is_link(link))


class WorldSwapTests(WorldCase):
    def test_rule_38_world_ctx_still_raises_outside_for_each_seam_after_the_swap(self):
        """GIVEN a World context
        WHEN any seam receives an outside path
        THEN Rule 38 containment raises Outside."""
        outside = os.path.join(os.path.dirname(self.world.tmp), "not-the-tree", "IMG_0001.ARW")
        seams, tree = self.ctx.seams, self.world.photo_root
        self.assertIsInstance(self.ctx.seams, mover_seams.Seams)
        self.assertFalse(self.ctx.stop.is_set())
        calls = {
            "stat": seams.stat, "opener": seams.opener, "remove": seams.remove, "rmdir": seams.rmdir,
            "makedirs": seams.makedirs, "listdir": seams.listdir,
            "rename source": lambda p: seams.rename(p, tree), "rename target": lambda p: seams.rename(tree, p),
            "append": lambda p: seams.append(p, b"x"), "write": lambda p: seams.write(p, b"x"),
        }
        for name, call in calls.items():
            with self.subTest(name), self.assertRaises(Outside):
                call(outside)


CHILD_WAIT = 60  # seconds a test waits for a child process line or exit
REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TESTS_DIR = os.path.dirname(os.path.abspath(__file__))


def _child_env():
    """The environment of a child test process: PYTHONPATH holds the repository root and the tests folder."""
    return {**os.environ, "PYTHONPATH": os.pathsep.join([REPO_ROOT, TESTS_DIR])}


def _read_child_line(stream, timeout=CHILD_WAIT):
    """Read one line from `stream` on a reader thread, returning None if it does not arrive in `timeout` seconds."""
    box = []
    reader = threading.Thread(target=lambda: box.append(stream.readline()), daemon=True)
    reader.start()
    reader.join(timeout)
    return box[0] if box else None


def _expect_child_line(test, proc, expected):
    """Assert the child's next stdout line is `expected`, or fail with its stderr."""
    line = _read_child_line(proc.stdout)
    if line != expected:
        if proc.poll() is None:
            proc.kill()
        proc.wait(CHILD_WAIT)
        test.fail(f"expected child line {expected!r}, got {line!r}; stderr:\n{proc.stderr.read()}")


def _start_child(code, *args):
    """Start a Python child process with stdin, stdout and stderr pipes."""
    return subprocess.Popen([sys.executable, "-B", "-c", code, *args], cwd=REPO_ROOT, env=_child_env(),
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, encoding="utf-8")


def _close_child(proc):
    """Kill `proc` if it still runs, wait for it, and close its pipes."""
    if proc.poll() is None:
        proc.kill()
    proc.wait(CHILD_WAIT)
    for stream in (proc.stdin, proc.stdout, proc.stderr):
        with contextlib.suppress(Exception):
            stream.close()


@contextmanager
def _end_child_after(proc, seconds=CHILD_WAIT):
    """Kill `proc` after `seconds` unless the block ends first, so a waiting contender fails instead of hanging."""
    timer = threading.Timer(seconds, lambda: proc.poll() is None and proc.kill())
    timer.daemon = True
    timer.start()
    try:
        yield
    finally:
        timer.cancel()


def _hold_child(base):
    """Child entry: reserve `base`, signal ready, and wait until killed without releasing."""
    reservation = mover_seams.reserve(base)
    sys.__stdout__.write("ready\n")
    sys.__stdout__.flush()
    sys.stdin.readline()
    reservation.release()


def _exit_child(base):
    """Child entry: reserve `base`, signal ready, and exit abruptly without releasing."""
    mover_seams.reserve(base)
    sys.__stdout__.write("ready\n")
    sys.__stdout__.flush()
    os._exit(0)


def _unwound_worker_child(base):
    """Child entry: hold a reservation while a watch worker blocks in a write, let the stall watcher unwind and
    the command release its own reference, then signal when the worker's last release closes the handle."""
    reservation = mover_seams.reserve(base)
    real_close = mover_seams._close_handle

    def close(handle):
        real_close(handle)
        print("closed", flush=True)
    mover_seams._close_handle = close
    blocked, release = threading.Event(), threading.Event()
    real_write = mover_seams.REAL.write

    def write(path, data):
        print("blocked", flush=True)
        blocked.set()
        if not release.wait(CHILD_WAIT):
            raise RuntimeError("the test did not release the worker")
        return real_write(path, data)
    first = [True]

    def clock():
        if first[0]:
            first[0] = False
            return 0.0
        if not blocked.wait(CHILD_WAIT):
            raise RuntimeError("the worker never reached the write")
        return 1000.0
    seams = mover_seams.REAL._replace(write=write, clock=clock, abort=lambda code: None,
                                      reservation=reservation)
    ctx = mover_seams.new_ctx(seams, mover_seams.Folders(base, base), base, BATCH)

    def work(tick):
        ctx.seams.write(os.path.join(base, "out", "worker.txt"), b"x")
    result = mover_seams.watch(work, ctx=ctx, stall_seconds=5, journal_write=lambda *a, **k: None, poll=0.001)
    if result != (None, True):
        raise RuntimeError(f"watch did not unwind on a stall: {result!r}")
    reservation.release()  # the command's own reference; the worker still holds one
    print("unwound", flush=True)
    sys.stdin.readline()  # release the worker
    release.set()
    sys.stdin.readline()  # stay alive until the parent is done


class _FakeReservation:
    """A stand-in for Reservation that records retain and release calls."""

    def __init__(self, fail_release=False):
        self.calls = []
        self.fail_release = fail_release
        self.released = threading.Event()

    def retain(self):
        self.calls.append("retain")

    def release(self):
        self.calls.append("release")
        if self.fail_release:
            raise OSError("release failed")
        self.released.set()


class ReservationTests(unittest.TestCase):
    def make_base(self):
        """A temporary tool folder with its work/ folder created."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = tmp.name
        os.makedirs(os.path.join(base, "work"))
        return base

    def test_one_mover_writer_reserve_refuses_repeated_contenders_until_release(self):
        """GIVEN a base with a work folder
        WHEN one reservation is held and reserve is tried repeatedly, then released, then taken again
        THEN every contender raises Busy and after release a new reserve succeeds, so the guard is exclusive
        while held and reusable once released (One mover writer)."""
        base = self.make_base()
        first = mover_seams.reserve(base)
        try:
            for attempt in range(3):
                with self.subTest(attempt=attempt), self.assertRaises(mover_seams.Busy):
                    mover_seams.reserve(base)
        finally:
            first.release()
        second = mover_seams.reserve(base)
        second.release()

    def test_one_mover_writer_reservation_context_manager_releases_on_normal_exit_and_on_exception(self):
        """GIVEN a base with a work folder
        WHEN a reservation is used as a context manager with a normal body and with a raising body
        THEN the context returns the reservation itself, releases on both exits, and allows a new reserve after each,
        so neither a return nor an error leaves the guard held (One mover writer)."""
        base = self.make_base()
        with mover_seams.reserve(base) as reservation:
            self.assertIsInstance(reservation, mover_seams.Reservation)
            with self.assertRaises(mover_seams.Busy):
                mover_seams.reserve(base)
        after_normal = mover_seams.reserve(base)
        after_normal.release()
        with self.assertRaises(KeyError):
            with mover_seams.reserve(base) as reservation:
                self.assertIsInstance(reservation, mover_seams.Reservation)
                raise KeyError("body failed")
        after_error = mover_seams.reserve(base)
        after_error.release()

    def test_one_mover_writer_retain_keeps_the_handle_open_until_the_last_release(self):
        """GIVEN a reservation with two extra retained users and a recorded handle close
        WHEN one user releases, then the remaining two users release one after the other, and then retain and release
        are each called once more
        THEN the handle stays open after the first of those releases and closes exactly once on the last, so a
        worker's release never closes the mutex under another user, and a later retain or release raises
        RuntimeError and closes nothing more (One mover writer)."""
        base = self.make_base()
        closed = []
        with mock.patch.object(mover_seams, "_folder_stat", return_value=SimpleNamespace(st_dev=11, st_ino=22)), \
                mock.patch.object(mover_seams, "_create_mutex", return_value=(41, 0)) as create, \
                mock.patch.object(mover_seams, "_close_handle", side_effect=closed.append):
            reservation = mover_seams.reserve(base)
            create.assert_called_once_with("Global\\lrclean-mover-11-22")
            reservation.retain()
            reservation.retain()
            reservation.release()
            self.assertEqual(closed, [])
            reservation.release()
            self.assertEqual(closed, [])
            reservation.release()
            self.assertEqual(closed, [41])
            with self.assertRaises(RuntimeError):
                reservation.retain()
            with self.assertRaises(RuntimeError):
                reservation.release()
            self.assertEqual(closed, [41])

    def test_one_mover_writer_mutex_name_uses_both_integers_as_plain_decimals(self):
        """GIVEN stat values larger than a signed 64-bit integer, and a volume of 0 with a file index
        WHEN reserve names the mutex from the work folder's stat
        THEN each name is Global\\lrclean-mover-<st_dev>-<st_ino> in plain decimal, a zero volume is reserved with
        the 0 in its name, and _folder_stat gets the plain work path so it applies fs_path once, so the name stays
        stable across path spellings and keeps large integers whole (One mover writer)."""
        base = self.make_base()
        for dev, ino in ((2**63 + 11, 2**64 - 5), (0, 7)):
            with self.subTest(dev=dev, ino=ino):
                self.assertNotEqual(dev, ino)
                names, paths_seen = [], []

                def folder_stat(path):
                    paths_seen.append(path)
                    return SimpleNamespace(st_dev=dev, st_ino=ino)

                def create(name):
                    names.append(name)
                    return (52, 0)
                with mock.patch.object(mover_seams, "_folder_stat", side_effect=folder_stat), \
                        mock.patch.object(mover_seams, "_create_mutex", side_effect=create), \
                        mock.patch.object(mover_seams, "_close_handle") as close:
                    reservation = mover_seams.reserve(base)
                    reservation.release()
                self.assertEqual(paths_seen, [os.path.join(base, "work")])
                self.assertEqual(names, [f"Global\\lrclean-mover-{dev}-{ino}"])
                close.assert_called_once_with(52)

    def test_one_mover_writer_two_volume_index_pairs_that_differ_in_one_field_do_not_collide(self):
        """GIVEN three work folders whose volume and file index differ in only one field at a time
        WHEN all three reservations are held at once
        THEN each reserves without Busy because the mutex name carries both integers, so two work folders never
        collide on a one-field difference (One mover writer)."""
        bases = [self.make_base() for _ in range(3)]
        pid = os.getpid()
        pairs = [(pid, 1201), (pid + 1, 1201), (pid, 1202)]
        self.assertEqual(len(set(pairs)), 3)
        stats = {paths.norm(os.path.join(base, "work")): SimpleNamespace(st_dev=dev, st_ino=ino)
                 for base, (dev, ino) in zip(bases, pairs)}
        names = []
        real_create = mover_seams._create_mutex

        def create(name):
            names.append(name)
            return real_create(name)
        with mock.patch.object(mover_seams, "_folder_stat", side_effect=lambda path: stats[paths.norm(path)]), \
                mock.patch.object(mover_seams, "_create_mutex", side_effect=create), \
                contextlib.ExitStack() as stack:
            for base in bases:
                stack.enter_context(mover_seams.reserve(base))
        self.assertEqual(sorted(names), sorted(f"Global\\lrclean-mover-{dev}-{ino}" for dev, ino in pairs))

    def test_one_mover_writer_identity_failure_is_an_oserror_before_a_mutex_is_created(self):
        """GIVEN a work folder whose stat fails or whose file index is zero, or a base without work/
        WHEN reserve runs
        THEN it raises OSError (not Busy) and creates no mutex, so an unidentifiable folder is refused and never
        run unlocked (One mover writer)."""
        base = self.make_base()
        missing = tempfile.TemporaryDirectory()
        self.addCleanup(missing.cleanup)
        cases = (
            ("stat fails", base, mock.Mock(side_effect=PermissionError("denied"))),
            ("zero file index", base, mock.Mock(return_value=SimpleNamespace(st_dev=7, st_ino=0))),
            ("missing work folder", missing.name, None),
        )
        for name, target, folder_stat in cases:
            with self.subTest(name):
                with contextlib.ExitStack() as stack:
                    if folder_stat is not None:
                        stack.enter_context(mock.patch.object(mover_seams, "_folder_stat", folder_stat))
                    create = stack.enter_context(mock.patch.object(mover_seams, "_create_mutex"))
                    with self.assertRaises(OSError):
                        mover_seams.reserve(target)
                    create.assert_not_called()

    def test_one_mover_writer_failed_mutex_creation_is_oserror_and_an_existing_name_is_busy(self):
        """GIVEN CreateMutexW returning a null handle with an error, or a valid handle with ERROR_ALREADY_EXISTS
        WHEN reserve runs
        THEN a null handle raises OSError with its cause and no close, while an existing name raises Busy and closes
        its handle, so contention and failure stay distinct and no handle leaks (One mover writer)."""
        base = self.make_base()
        stat = SimpleNamespace(st_dev=7, st_ino=9)
        with mock.patch.object(mover_seams, "_folder_stat", return_value=stat), \
                mock.patch.object(mover_seams, "_create_mutex", return_value=(0, 5)), \
                mock.patch.object(mover_seams, "_close_handle") as close:
            with self.assertRaises(OSError) as raised:
                mover_seams.reserve(base)
            close.assert_not_called()
            text = str(raised.exception).lower()
            self.assertTrue("5" in text or "denied" in text, text)
        with mock.patch.object(mover_seams, "_folder_stat", return_value=stat), \
                mock.patch.object(mover_seams, "_create_mutex", return_value=(77, 183)), \
                mock.patch.object(mover_seams, "_close_handle") as close:
            with self.assertRaises(mover_seams.Busy):
                mover_seams.reserve(base)
            close.assert_called_once_with(77)

    def test_one_mover_writer_close_error_is_raised_when_the_body_ended_well_and_noted_when_it_raised(self):
        """GIVEN _close_handle raising OSError
        WHEN a reservation's context manager exits after a normal body or after a body exception, or release is called
        THEN the normal exit and direct release raise OSError, while the body exception propagates with the close error
        as a note, so a close failure is never silent or hides the body's error (One mover writer)."""
        base = self.make_base()
        stat = SimpleNamespace(st_dev=7, st_ino=9)
        with mock.patch.object(mover_seams, "_folder_stat", return_value=stat), \
                mock.patch.object(mover_seams, "_create_mutex", return_value=(88, 0)), \
                mock.patch.object(mover_seams, "_close_handle", side_effect=OSError("close refused")) as close:
            with self.assertRaises(OSError) as raised:
                with mover_seams.reserve(base):
                    pass
            self.assertIn("close refused", str(raised.exception))
            exc = KeyError("body failed")
            with self.assertRaises(KeyError) as raised:
                with mover_seams.reserve(base):
                    raise exc
            self.assertIs(raised.exception, exc)
            self.assertTrue(any("close refused" in note for note in getattr(exc, "__notes__", [])),
                            getattr(exc, "__notes__", []))
            reservation = mover_seams.reserve(base)
            with self.assertRaises(OSError) as raised:
                reservation.release()
            self.assertIn("close refused", str(raised.exception))
            self.assertEqual(close.call_count, 3)

    def test_one_mover_writer_close_handle_of_zero_raises_oserror(self):
        """GIVEN the number 0, which is no Windows handle
        WHEN _close_handle closes it
        THEN it raises OSError naming the system's cause, so a failed close is never silent (One mover writer)."""
        with self.assertRaises(OSError) as raised:
            mover_seams._close_handle(0)
        self.assertIn("CloseHandle failed", str(raised.exception))

    def test_one_mover_writer_a_long_tool_folder_reserves_through_the_extended_prefix(self):
        """GIVEN a tool folder whose work path is longer than 260 characters and a stat that refuses a long path
        without the prefix
        WHEN reserve runs
        THEN it stats the work folder through paths.fs_path and holds the reservation, so a long tool path still
        guards the folder instead of failing open (One mover writer)."""
        root = synth.long_tree(self)
        base = os.path.join(root, *(["a" * 40] * 6))
        work = os.path.join(base, "work")
        self.assertGreater(len(work), 260)
        os.makedirs("\\\\?\\" + work)
        real_stat = os.stat

        def refusing_stat(path, *args, **kwargs):
            if isinstance(path, str) and not path.startswith("\\\\?\\") and len(path) >= 260:
                raise FileNotFoundError(path)
            return real_stat(path, *args, **kwargs)
        with mock.patch.object(mover_seams.os, "stat", side_effect=refusing_stat):
            reservation = mover_seams.reserve(base)
        reservation.release()

    def test_one_mover_writer_a_child_that_dies_while_holding_the_guard_frees_it_immediately(self):
        """GIVEN a child process that holds the work folder reservation and exits abruptly or is killed
        WHEN the child dies and a new process reserves the same folder
        THEN the new reservation succeeds at once because the system closes the handle at process exit
        (One mover writer)."""
        for mode in ("abrupt_exit", "killed"):
            with self.subTest(mode=mode):
                tmp = tempfile.TemporaryDirectory()
                self.addCleanup(tmp.cleanup)
                base = tmp.name
                os.makedirs(os.path.join(base, "work"))
                function = "_exit_child" if mode == "abrupt_exit" else "_hold_child"
                proc = _start_child(f"import sys; import test_mover_seams as m; m.{function}(sys.argv[1])", base)
                try:
                    _expect_child_line(self, proc, "ready\n")
                    if mode == "killed":
                        with _end_child_after(proc), self.assertRaises(mover_seams.Busy):
                            mover_seams.reserve(base)
                        self.assertIsNone(proc.poll())
                        proc.kill()
                        proc.wait(CHILD_WAIT)
                    else:
                        self.assertEqual(proc.wait(CHILD_WAIT), 0)
                    self.assertEqual(proc.stderr.read(), "")
                    with _end_child_after(proc):
                        reservation = mover_seams.reserve(base)
                        reservation.release()
                    acquire = ("import sys; from lrclean import mover_seams; "
                               "mover_seams.reserve(sys.argv[1]).release()")
                    done = subprocess.run([sys.executable, "-B", "-c", acquire, base], cwd=REPO_ROOT,
                                          env=_child_env(), capture_output=True, text=True, timeout=CHILD_WAIT)
                    self.assertEqual((done.returncode, done.stderr), (0, ""))
                finally:
                    _close_child(proc)


class WatchReservationTests(WorldCase):
    def ctx_with(self, reservation, clock=None):
        """The World's context with `reservation` on its seams and a clock still for WAIT seconds, then past every
        stall limit, unless `clock` is given."""
        if clock is None:
            start = time.monotonic()

            def clock():
                return 0.0 if time.monotonic() - start < WAIT else 1e9
        seams = self.ctx.seams._replace(reservation=reservation, clock=clock)
        return self.ctx._replace(seams=seams)

    def watch(self, work, reservation, stall_seconds=3, clock=None):
        """Run watch on the World context carrying `reservation` and a clock still for WAIT seconds by default."""
        return mover_seams.watch(work, ctx=self.ctx_with(reservation, clock), stall_seconds=stall_seconds,
                                 journal_write=lambda *a, **k: None, poll=0.001)

    def test_one_mover_writer_watch_retains_before_work_and_releases_after_it(self):
        """GIVEN a watch with a reservation and work that finishes or raises
        WHEN watch runs the work
        THEN the worker reference is retained before work starts and released after it ends in both outcomes, so
        work never runs without a held reference (One mover writer)."""
        for raises in (False, True):
            with self.subTest(raises=raises):
                reservation = _FakeReservation()
                events = reservation.calls

                def work(tick):
                    events.append("work")
                    if raises:
                        raise KeyError("boom")
                    return "done"
                if raises:
                    with self.assertRaises(KeyError):
                        self.watch(work, reservation)
                else:
                    self.assertEqual(self.watch(work, reservation), ("done", False))
                self.assertEqual(events, ["retain", "work", "release"])

    def test_one_mover_writer_watch_keeps_the_worker_reference_until_a_stalled_worker_finishes(self):
        """GIVEN work that moves the clock past the stall limit by hand and then blocks while the stall watch aborts
        WHEN the worker is still running and then finishes
        THEN the worker reference is released only after the worker finishes, so a stalled watcher cannot admit a
        contender while the worker could still write (One mover writer)."""
        reservation = _FakeReservation()
        release, after = threading.Event(), threading.Event()
        now = [0.0]

        def work(tick):
            now[0] = 10.0
            try:
                self.assertTrue(release.wait(WAIT))
            finally:
                after.set()
        result = self.watch(work, reservation, stall_seconds=0.5, clock=lambda: now[0])
        self.assertEqual(result, (None, True))
        self.assertEqual(self.world.aborted, [5])
        self.assertEqual(reservation.calls, ["retain"])
        release.set()
        self.assertTrue(after.wait(WAIT))
        self.assertTrue(reservation.released.wait(WAIT))
        self.assertEqual(reservation.calls, ["retain", "release"])

    def test_one_mover_writer_watch_sets_finished_when_the_worker_release_fails(self):
        """GIVEN a reservation whose worker release raises OSError
        WHEN the work finishes normally
        THEN watch still returns the work's result and threading.excepthook receives the OSError, so the failure is
        reported while finished.set still ends the watcher (One mover writer)."""
        reservation = _FakeReservation(fail_release=True)
        seen, hooked = [], threading.Event()

        def excepthook(args):
            seen.append(args.exc_value)
            hooked.set()

        def work(tick):
            return "done"
        with mock.patch.object(threading, "excepthook", excepthook):
            result = self.watch(work, reservation, stall_seconds=0.5)
            self.assertTrue(hooked.wait(WAIT))
        self.assertEqual(result, ("done", False))
        self.assertEqual(len(seen), 1)
        self.assertIsInstance(seen[0], OSError)
        self.assertIn("release failed", str(seen[0]))
        self.assertEqual(self.world.aborted, [])
        self.assertEqual(reservation.calls, ["retain", "release"])

    def test_one_mover_writer_watch_releases_the_reference_when_thread_start_raises_runtime_error(self):
        """GIVEN threading.Thread.start raising RuntimeError, so no thread runs
        WHEN watch starts its worker
        THEN the worker's reference is released and RuntimeError is re-raised, so a failed launch does not leak
        the reservation (One mover writer)."""
        reservation = _FakeReservation()
        ran = []

        def work(tick):
            ran.append(True)
        with mock.patch.object(threading.Thread, "start", side_effect=RuntimeError("can't start new thread")):
            with self.assertRaises(RuntimeError):
                self.watch(work, reservation)
        self.assertEqual((reservation.calls, ran), (["retain", "release"], []))

    def test_one_mover_writer_watch_keeps_the_reference_when_thread_start_raises_another_error(self):
        """GIVEN threading.Thread.start raising an exception other than RuntimeError, so the launch is uncertain
        WHEN watch starts its worker
        THEN the reference is kept (not released early) and the exception is re-raised, so an uncertain launch
        prefers refusal through process exit to releasing early (One mover writer)."""
        reservation = _FakeReservation()

        def work(tick):
            return "done"
        with mock.patch.object(threading.Thread, "start", side_effect=OSError("start failed")):
            with self.assertRaises(OSError):
                self.watch(work, reservation)
        self.assertEqual(reservation.calls, ["retain"])


class ReservationFieldTests(WorldCase):
    def test_one_mover_writer_seams_has_a_trailing_reservation_field_defaulting_to_none(self):
        """GIVEN mover_seams.Seams and a World context
        WHEN their fields are inspected
        THEN reservation is the last field with default None, so an existing caller's Seams carries no reservation
        and only the guard sets one (One mover writer)."""
        self.assertEqual(mover_seams.Seams._fields[-1], "reservation")
        self.assertIn("reservation", mover_seams.Seams._field_defaults)
        self.assertIsNone(mover_seams.Seams._field_defaults["reservation"])
        self.assertIsNone(self.ctx.seams.reservation)


class ReservationCliTests(unittest.TestCase):
    def test_one_mover_writer_dry_runs_bypass_the_reservation_and_leave_it_held(self):
        """GIVEN a held reservation on a work folder
        WHEN stage, undo and purge dry runs run against it
        THEN each runs normally and the reservation stays held until released, so a dry run neither blocks on nor
        releases another mover's guard (One mover writer)."""
        with fresh_batch() as fx:
            reservation = mover_seams.reserve(fx.w.base)
            try:
                before = fx.tree()
                code, out, err = fx.stage(apply=False)
                self.assertEqual((code, err), (0, ""))
                self.assertEqual(fx.rows_in(out, "would_stage"), 2)
                self.assertEqual(fx.tree(), before)
                with self.assertRaises(mover_seams.Busy):
                    mover_seams.reserve(fx.w.base)
            finally:
                reservation.release()
        with staged_batch() as fx:
            reservation = mover_seams.reserve(fx.w.base)
            try:
                before = fx.tree()
                for argv, state in ((["undo", BATCH], "would_restore"), (["purge", BATCH], "would_purge")):
                    with self.subTest(command=argv[0]):
                        code, out, err = fx.w.main(*argv)
                        self.assertEqual((code, err), (0, ""))
                        self.assertEqual(fx.rows_in(out, state), 2)
                self.assertEqual(fx.tree(), before)
                with self.assertRaises(mover_seams.Busy):
                    mover_seams.reserve(fx.w.base)
            finally:
                reservation.release()

    def test_one_mover_writer_busy_at_the_cli_is_exit_6_with_advice_before_reading_the_journal(self):
        """GIVEN a held reservation on a staged batch's work folder
        WHEN purge --apply runs with a valid approval
        THEN it exits 6 naming the command and the busy advice without reading the journal or changing a file, so
        contention refuses before any work (One mover writer)."""
        with staged_batch() as fx:
            sha = fx.purge_sha()
            before = fx.tree()
            reservation = mover_seams.reserve(fx.w.base)
            try:
                with mock.patch.object(fx.w, "opener", side_effect=AssertionError("read before the reservation")):
                    code, out, err = fx.w.main("purge", BATCH, "--apply", "--approved-sha256", sha)
                self.assertEqual(code, 6, err)
                self.assertEqual(out, "")
                self.assertIn("purge", err)
                self.assertIn("finish", err.lower())
                self.assertIn("batch", err.lower())
                self.assertEqual(fx.tree(), before)
            finally:
                reservation.release()

    def test_one_mover_writer_acquisition_failure_at_the_cli_is_exit_6_with_cause_and_no_effects(self):
        """GIVEN a work folder whose identity cannot be read or whose mutex cannot be created
        WHEN stage or purge --apply runs
        THEN it exits 6 naming the cause without reading the list or journal and changes nothing, so a failed
        reservation refuses before any command work (One mover writer)."""
        cases = (
            ("identity", lambda: mock.patch.object(mover_seams, "_folder_stat",
                                                   side_effect=PermissionError("identity denied")), "identity denied"),
            ("mutex", lambda: mock.patch.object(mover_seams, "_create_mutex", return_value=(0, 5)), None),
        )
        commands = (
            ("stage", fresh_batch, lambda fx: ["stage", fx.list_path, "--approved-sha256", fx.sha, "--apply"]),
            ("purge", staged_batch, lambda fx: ["purge", BATCH, "--apply", "--approved-sha256", fx.purge_sha()]),
        )
        for label, make_patch, cause in cases:
            for command, make_fixture, make_argv in commands:
                with self.subTest(case=label, command=command), make_fixture() as fx:
                    argv = make_argv(fx)
                    before = fx.tree()
                    with make_patch(), \
                            mock.patch.object(fx.w, "opener",
                                              side_effect=AssertionError("read before the reservation")):
                        code, out, err = fx.w.main(*argv)
                    self.assertEqual(code, 6, err)
                    self.assertEqual(out, "")
                    if cause is None:
                        self.assertTrue("5" in err or "denied" in err.lower(), err)
                    else:
                        self.assertIn(cause, err)
                    self.assertNotIn("finish", err.lower())
                    self.assertEqual(fx.tree(), before)

    def test_one_mover_writer_close_error_at_the_cli_is_exit_6_and_does_not_claim_nothing_moved(self):
        """GIVEN _close_handle raising OSError after a successful purge --apply
        WHEN the reservation's final release fails
        THEN the command exits 6 naming the close error while the purge, journal and results remain complete, so a
        close error never claims that nothing was done (One mover writer)."""
        with staged_batch() as fx:
            sha = fx.purge_sha()
            staged = [fx.staged(p) for p in (fx.first.source, *fx.first.sidecars, fx.second.source)]
            self.assertTrue(all(os.path.exists(p) for p in staged))
            with mock.patch.object(mover_seams, "_close_handle", side_effect=OSError("close refused")):
                code, out, err = fx.w.main("purge", BATCH, "--apply", "--approved-sha256", sha)
            self.assertEqual(code, 6, err)
            self.assertIn("close refused", err)
            self.assertNotIn("no journal was written and nothing moved", err)
            self.assertNotIn("nothing moved", err)
            self.assertNotIn("stopped on an error", err)
            self.assertFalse(any(os.path.exists(p) for p in staged))
            self.assertTrue(os.path.exists(os.path.join(fx.out, f"purge-{BATCH}.csv")))
            lines = mover_journal.read_journal(fx.journal(), fx.w.ctx())
            self.assertEqual({entry.state for entry in mover_journal.entries(lines)}, {"purged"})

    def test_one_mover_writer_a_stalled_worker_keeps_the_reservation_until_it_finishes(self):
        """GIVEN a child mover whose worker is blocked in a write and whose watcher has unwound, the child still alive
        WHEN a contender tries to reserve the work folder before and after the worker finishes
        THEN the contender is refused until the worker releases and the handle closes, and then acquires, so a
        stalled watcher never admits a contender while the worker could still write (One mover writer)."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = tmp.name
        os.makedirs(os.path.join(base, "work"))
        os.makedirs(os.path.join(base, "out"))
        code = "import sys; import test_mover_seams as m; m._unwound_worker_child(sys.argv[1])"
        proc = _start_child(code, base)
        try:
            _expect_child_line(self, proc, "blocked\n")
            _expect_child_line(self, proc, "unwound\n")
            self.assertIsNone(proc.poll())
            with _end_child_after(proc), self.assertRaises(mover_seams.Busy):
                mover_seams.reserve(base)
            proc.stdin.write("release\n")
            proc.stdin.flush()
            _expect_child_line(self, proc, "closed\n")
            self.assertIsNone(proc.poll())  # the child stays alive after the worker finished
            with _end_child_after(proc):
                reservation = mover_seams.reserve(base)
                reservation.release()
            proc.stdin.write("quit\n")
            proc.stdin.flush()
            self.assertEqual(proc.wait(CHILD_WAIT), 0)
            self.assertEqual(proc.stderr.read(), "")
        finally:
            _close_child(proc)


if __name__ == "__main__":
    unittest.main()

import hashlib
import io
import json
import os
import shutil
import tempfile
import threading
import time
import unittest
from unittest import mock

from lrclean import hashing, paths
from lrclean.backup import PART_SUFFIX, Journal, Result, journal_name, open_part, run_manifest
from lrclean.backup_plan import Row
from test_backup import _end, _parts

class _Aborted(Exception):
    pass

class _RecordingJournal(Journal):
    made = []

    def __init__(self, path):
        super().__init__(path)
        self.made.append(self)

_ABORT_LIMIT = 30  # seconds of real time the stall path may take to reach its abort

class _Blocking:
    """A source handle whose read jumps the fake clock, then blocks until the gate opens."""

    WAIT = 2 * _ABORT_LIMIT  # longer than the limit: an abort that waits for this worker cannot meet it

    def __init__(self, handle, jump, gate):
        self._handle, self._jump, self._gate = handle, jump, gate

    def __enter__(self):
        self._handle.__enter__()
        return self

    def __exit__(self, *exc):
        return self._handle.__exit__(*exc)

    def read(self, size=-1):
        self._jump()
        self._gate.wait(self.WAIT)
        raise OSError("released")

    def __getattr__(self, name):
        return getattr(self._handle, name)

class _SlowBlock:
    """A read handle whose every block takes 40 fake seconds, and waits until the watchdog has looked."""

    def __init__(self, handle, clock_now, watched):
        self._handle, self._clock_now, self._watched = handle, clock_now, watched

    def __enter__(self):
        self._handle.__enter__()
        return self

    def __exit__(self, *exc):
        return self._handle.__exit__(*exc)

    def read(self, size=-1):
        self._watched.clear()
        data = self._handle.read(size)
        self._clock_now[0] += 40
        self._watched.wait(2)
        return data

    def __getattr__(self, name):
        return getattr(self._handle, name)

class _Stuck:
    """A source handle whose first read jumps the fake clock, says so, and waits for the gate before it reads."""

    def __init__(self, handle, jump, blocked, gate):
        self._handle, self._jump, self._blocked, self._gate = handle, jump, blocked, gate

    def __enter__(self):
        self._handle.__enter__()
        return self

    def __exit__(self, *exc):
        return self._handle.__exit__(*exc)

    def read(self, size=-1):
        if not self._blocked.is_set():
            self._jump()
            self._blocked.set()
            self._gate.wait(5)
        return self._handle.read(size)

    def __getattr__(self, name):
        return getattr(self._handle, name)

class RunManifestTest(unittest.TestCase):
    STARTED = "2026-01-01T00:00:00Z"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.top = tmp.name
        self.src = os.path.join(self.top, "lib", "shoot-a")
        self.arc = os.path.join(self.top, "arc-1")
        os.makedirs(self.src)
        os.makedirs(self.arc)
        self.journal_dir = os.path.join(self.top, "work", "journal")
        self.gate = threading.Event()
        self.clock_now = [0.0]
        threads = set(threading.enumerate())
        # cleanups run last-in first-out: open the gate, then wait for the workers, then drop the folder
        self.addCleanup(lambda: [t.join(5) for t in set(threading.enumerate()) - threads])
        self.addCleanup(self.gate.set)

    def _row(self, name, content=b"12345", action="copy", mtime_ns=None):
        source = os.path.join(self.src, name)
        with open(source, "wb") as handle:
            handle.write(content)
        if mtime_ns is not None:
            os.utime(source, ns=(mtime_ns, mtime_ns))
        st = os.stat(source)
        return Row(source, os.path.join(self.arc, name), st.st_size, st.st_mtime_ns, action, "")

    def _run(self, rows, **kw):
        kw.setdefault("now", lambda: "T")
        kw.setdefault("poll_seconds", 0.01)
        return run_manifest(rows, journal_dir=self.journal_dir, n=1, started=self.STARTED, **kw)

    def _journal(self):
        path = os.path.join(self.journal_dir, journal_name(1, self.STARTED))
        if not os.path.exists(path):
            return []
        with open(path, encoding="utf-8") as handle:
            return [json.loads(line) for line in handle.read().splitlines()]

    def _blocked_run(self, rows, blocked, jump, abort, **kw):
        """Run rows; the source of `blocked` jumps the fake clock by `jump` seconds and blocks."""

        def opener(path):
            handle = hashing.open_binary(path)
            if path != blocked.source:
                return handle
            return _Blocking(handle, lambda: self.clock_now.__setitem__(0, self.clock_now[0] + jump), self.gate)

        with mock.patch("sys.stderr", io.StringIO()):  # the watchdog's one line
            return self._run(rows, opener=opener, clock=lambda: self.clock_now[0], abort=abort, **kw)

    def test_rule21_a_run_journals_start_and_end_and_a_rerun_is_skipped(self):
        """GIVEN a copy row and a skip_placeholder row executed twice by run_manifest,
        WHEN the second run checks the journal,
        THEN the first run writes start/end with source facts and the rerun skips without reopening or appending (Rule 21)."""
        rows = [self._row("IMG_0001.ARW"), self._row("IMG_0002.ARW", action="skip_placeholder")]
        got = self._run(rows)
        sha = hashlib.sha256(b"12345").hexdigest()
        self.assertEqual(got.results[0], Result(0, rows[0].source, rows[0].dest, "verified", sha))
        start, end = self._journal()
        fields = {"row": 0, "source": rows[0].source, "dest": rows[0].dest}
        dest = os.stat(rows[0].dest)
        self.assertEqual(start, {"event": "start", "at": "T", **fields})
        self.assertEqual(
            end,
            {"event": "end", "at": "T", **fields, "state": "verified", "sha256": sha,
             "dest_bytes": 5, "dest_mtime_ns": dest.st_mtime_ns,
             "source_bytes": rows[0].bytes, "source_mtime_ns": rows[0].mtime_ns},
        )  # fmt: skip
        before = self._journal()
        calls, stats = [], []

        def stat(path):
            stats.append(path)
            return os.stat(path)

        again = self._run(rows, opener=lambda p: calls.append(p) or hashing.open_binary(p), stat=stat)
        self.assertEqual(calls, [])
        dest_path = paths.fs_path(rows[0].dest)
        self.assertNotEqual(dest_path, paths.fs_path(rows[0].source))
        self.assertEqual(stats.count(dest_path), 1)  # a healthy verified skip stats its destination once
        self.assertEqual(self._journal(), before)  # one file, nothing appended
        self.assertEqual(again.results[0], got.results[0])
        self.assertEqual(os.listdir(self.journal_dir), [journal_name(1, self.STARTED)])

    def test_rule21_a_row_the_journal_cannot_vouch_for_is_not_skipped(self):
        """GIVEN journal-verified rows whose dest or source changes, disappears, or becomes a placeholder/unstatable,
        WHEN run_manifest reruns the manifest,
        THEN the journal skip is declined and each row re-evaluates to its true state (Rule 18, Rule 20, Rule 21)."""
        def size_alone(row):
            recorded = os.stat(row.dest).st_mtime_ns
            with open(row.dest, "wb") as handle:
                handle.write(b"longer than before")
            os.utime(row.dest, ns=(recorded, recorded))
            return "conflict"

        def time_alone(row):
            later = os.stat(row.dest).st_mtime_ns + 5_000_000_000
            os.utime(row.dest, ns=(later, later))
            return "already_there"

        def source_changes(row):
            with open(row.source, "wb") as handle:
                handle.write(b"the source grew")
            return "changed"

        def dest_gone(row):  # a zero-byte file at time 0 is the pair (0, 0), which a missing dest must not match
            os.remove(row.dest)
            return "verified"

        offline, unreadable = set(), set()

        def attrs_of(path, _st):
            return 0x400000 * (path in offline)

        def stat(path):
            if path in unreadable:
                raise OSError("synthetic stat failure")
            return os.stat(path)

        def dest_becomes_placeholder(row):  # same size and time, now online-only
            offline.add(row.dest)
            self.assertNotEqual(attrs_of(row.dest, None), attrs_of(row.source, None))
            return "dest_placeholder"

        def dest_stat_fails(row):  # the one destination stat fails: the skip is declined
            unreadable.add(paths.fs_path(row.dest))
            self.assertNotIn(paths.fs_path(row.source), unreadable)
            return "failed"

        cases = [
            (size_alone, {}),
            (time_alone, {}),
            (source_changes, {}),
            (dest_gone, {"content": b"", "mtime_ns": 0}),
            (dest_becomes_placeholder, {}),
            (dest_stat_fails, {}),
        ]
        for k, (change, row_args) in enumerate(cases):
            with self.subTest(change.__name__):
                row = self._row(f"IMG_{k}.ARW", **row_args)
                self._run([row], stat=stat, attrs_of=attrs_of)
                lines = len(self._journal())
                expected = change(row)
                self.assertEqual(self._run([row], stat=stat, attrs_of=attrs_of).results[0].state, expected)
                self.assertEqual(len(self._journal()), lines + 2)
                self.assertTrue(os.path.exists(row.dest))

    def test_r20_a_source_edited_and_planned_again_is_compared_by_content_and_conflicts(self):
        """GIVEN a journal-verified row whose source is edited in size, mtime, or both and replanned,
        WHEN run_manifest runs the replanned manifest,
        THEN differing source facts decline the skip and content comparison reports 'conflict' (Rule 18, Rule 21)."""
        row = self._row("IMG_0001.ARW")
        self._run([row])
        lines = len(self._journal())
        self.assertEqual(self._run([row._replace()]).results[0].state, "verified")  # planned again, unchanged
        self.assertEqual(len(self._journal()), lines)
        later = row.mtime_ns + 5_000_000_000
        cases = {  # each field of the recorded source facts alone, then both
            "size alone": (b"edited later", row.mtime_ns),
            "time alone": (b"54321", later),
            "size and time": (b"edited later", later),
        }
        for name, (content, mtime_ns) in cases.items():
            with self.subTest(name):
                lines = len(self._journal())
                with open(row.source, "wb") as handle:
                    handle.write(content)
                os.utime(row.source, ns=(mtime_ns, mtime_ns))
                stat = os.stat(row.source)
                replanned = row._replace(bytes=stat.st_size, mtime_ns=stat.st_mtime_ns)
                self.assertEqual(self._run([replanned]).results[0].state, "conflict")
                self.assertEqual([e["event"] for e in self._journal()[-2:]], ["start", "end"])
                self.assertEqual(len(self._journal()), lines + 2)
                with open(row.dest, "rb") as handle:
                    self.assertEqual(handle.read(), b"12345")

    def test_r20_a_verified_line_without_the_source_facts_gives_no_skip(self):
        """GIVEN a verified journal entry missing source_bytes and source_mtime_ns,
        WHEN run_manifest processes the matching row,
        THEN the journal skip is declined and the row is verified as 'already_there' (Rule 21)."""
        row = self._row("IMG_0001.ARW")
        shutil.copyfile(row.source, row.dest)
        dest = os.stat(row.dest)
        os.makedirs(self.journal_dir)
        with open(os.path.join(self.journal_dir, journal_name(1, self.STARTED)), "w", encoding="utf-8") as handle:
            handle.write(_end(row.source, row.dest, size=dest.st_size, mtime=dest.st_mtime_ns,
                              drop=("source_bytes", "source_mtime_ns")) + "\n")  # fmt: skip
        self.assertEqual(self._run([row]).results[0].state, "already_there")
        self.assertEqual([e["event"] for e in self._journal()[-2:]], ["start", "end"])

    def test_rule21_a_conflict_is_not_skipped_on_a_rerun(self):
        """GIVEN a row whose existing destination conflicts with the source,
        WHEN run_manifest runs twice,
        THEN both runs evaluate the row as 'conflict' and journal start/end without skipping (Rule 18, Rule 21)."""
        row = self._row("IMG_0001.ARW")
        os.makedirs(self.arc, exist_ok=True)
        with open(row.dest, "wb") as handle:
            handle.write(b"other")
        for _ in range(2):
            self.assertEqual(self._run([row]).results[0].state, "conflict")
        self.assertEqual([line["event"] for line in self._journal()], ["start", "end"] * 2)

    def test_rule22_a_stall_ends_the_run_with_the_lock_held_and_the_next_run_recovers(self):
        """GIVEN a read stalled past stall_seconds leaving a .lrclean-part file behind,
        WHEN the watchdog aborts with code 5 and a subsequent run_manifest runs,
        THEN the stall is journaled with the lock held and the next run cleans the part and verifies (Rule 22, Rule 23)."""
        rows = [self._row("IMG_0001.ARW"), self._row("IMG_0002.ARW")]
        seen = {}

        def abort(code):
            journal = _RecordingJournal.made[-1]
            with open(journal.path, encoding="utf-8") as handle:
                seen["lines"] = [json.loads(line) for line in handle.read().splitlines()]
            held = []
            probe = threading.Thread(target=lambda: held.append(journal.lock.acquire(blocking=False)))
            probe.start()
            probe.join(2)
            seen.update(code=code, held=held, part=os.path.exists(rows[1].dest + PART_SUFFIX))
            raise _Aborted

        def writer(path):  # leaves the part file behind, closed (as a dead process would), and never gets a write
            open_part(path).close()
            return io.BytesIO()

        self.assertGreater(_Blocking.WAIT, _ABORT_LIMIT)
        began = time.monotonic()
        with mock.patch("lrclean.backup.Journal", _RecordingJournal):
            with self.assertRaises(_Aborted):
                self._blocked_run(rows, rows[1], 130, abort, writer=writer)
        self.assertLess(time.monotonic() - began, _ABORT_LIMIT)
        self.assertEqual(seen["code"], 5)
        self.assertEqual(seen["held"], [False])
        last = seen["lines"][-1]
        self.assertEqual((last["event"], last["row"], last["source"]), ("stalled", 1, rows[1].source))
        self.assertEqual([e["event"] for e in seen["lines"] if e.get("row") == 1], ["start", "stalled"])
        self.assertTrue(seen["part"])
        got = self._run(rows)  # the blocked worker of the first run is still waiting on the gate
        self.assertEqual([r.state for r in got.results], ["verified", "verified"])
        self.assertEqual(_parts(self.arc), [])
        with open(rows[1].dest, "rb") as handle:
            self.assertEqual(handle.read(), b"12345")

    def test_rule22_an_abort_that_returns_gives_stalled_with_the_results_so_far(self):
        """GIVEN a second row that stalls and an abort callback that returns normally,
        WHEN run_manifest detects the stall,
        THEN abort receives code 5 and RunOutcome has stalled=True with completed results so far (Rule 22, Rule 23)."""
        rows = [self._row("IMG_0001.ARW"), self._row("IMG_0002.ARW")]
        codes = []
        got = self._blocked_run(rows, rows[1], 130, codes.append)
        self.assertEqual(codes, [5])
        self.assertTrue(got.stalled)
        self.assertEqual([r.state for r in got.results], ["verified"])

    def test_b15_blocks_that_each_make_progress_are_not_a_stall(self):
        """GIVEN a read whose individual blocks take 40s each, exceeding stall_seconds in total,
        WHEN run_manifest monitors block ticks,
        THEN steady progress avoids a stall abort and verifies the file (Rule 22)."""
        row = self._row("IMG_0001.ARW")
        watched = threading.Event()

        def clock():
            if threading.current_thread() is threading.main_thread():
                watched.set()
            return self.clock_now[0]

        def opener(path):
            return _SlowBlock(hashing.open_binary(path), self.clock_now, watched)

        codes = []
        got = self._run([row], opener=opener, clock=clock, abort=codes.append)
        self.assertEqual(codes, [])
        self.assertFalse(got.stalled)
        self.assertGreater(self.clock_now[0], 120)  # more than the limit in all
        self.assertEqual(got.results[0].state, "verified")

    def test_rule22_progress_made_before_the_lock_is_taken_is_not_a_stall(self):
        """GIVEN a worker that stalls briefly and ticks right before the watchdog re-checks under the lock,
        WHEN run_manifest re-evaluates elapsed time under the lock,
        THEN the stall abort is cancelled, no stalled line is journaled, and the file verifies (Rule 22)."""
        row = self._row("IMG_0001.ARW")
        blocked, moved_on = threading.Event(), threading.Event()
        looks, ticks = [0], [0]

        def clock():
            if threading.current_thread() is threading.main_thread():
                if blocked.is_set():
                    looks[0] += 1
                    if looks[0] == 2:  # the re-check under the lock: the worker makes progress just before it
                        self.gate.set()
                        moved_on.wait(2)
            elif self.gate.is_set():
                ticks[0] += 1
                if ticks[0] == 2:  # the first tick has stored its reading by now
                    moved_on.set()
            return self.clock_now[0]

        def opener(path):
            jump = lambda: self.clock_now.__setitem__(0, self.clock_now[0] + 130)  # noqa: E731
            return _Stuck(hashing.open_binary(path), jump, blocked, self.gate)

        codes = []
        got = self._run([row], opener=opener, clock=clock, abort=codes.append)
        self.assertGreaterEqual(looks[0], 2)  # the first look saw a stall, the second did not
        self.assertEqual((codes, got.stalled), ([], False))
        self.assertEqual(got.results[0].state, "verified")
        self.assertNotIn("stalled", [e["event"] for e in self._journal()])

    def test_rule22_a_long_run_of_skipped_rows_is_not_a_stall(self):
        """GIVEN verified rows whose skip checks advance fake time past stall_seconds in aggregate,
        WHEN run_manifest skips across all rows,
        THEN no stall is triggered and all rows return verified without opening files (Rule 21, Rule 22)."""
        rows = [self._row(f"IMG_{k:04d}.ARW") for k in range(6)]
        self._run(rows)  # the journal now vouches for every row
        watched = threading.Event()

        def clock():
            if threading.current_thread() is threading.main_thread():
                watched.set()
            return self.clock_now[0]

        def stat(path, *args, **kw):  # one source stat per skipped row: 40 s each, 240 s in all
            watched.clear()
            self.clock_now[0] += 40
            watched.wait(2)
            return os.stat(path, *args, **kw)

        codes = []
        calls = []
        got = self._run(
            rows, stat=stat, clock=clock, abort=codes.append, opener=lambda p: calls.append(p) or hashing.open_binary(p)
        )
        self.assertEqual(calls, [])  # every row was skipped
        self.assertEqual((codes, got.stalled), ([], False))
        self.assertEqual([r.state for r in got.results], ["verified"] * 6)
        self.assertGreater(self.clock_now[0], 120)

    def test_b13_an_error_in_one_row_is_failed_and_later_rows_still_copy(self):
        """GIVEN a manifest whose second row raises RuntimeError on open,
        WHEN run_manifest processes the manifest,
        THEN row 1 is journaled as 'failed' and stderr names it with the error, remaining rows still copy, and no part
        files remain (Rule 23)."""
        rows = [self._row("IMG_0001.ARW"), self._row("IMG_0002.ARW"), self._row("IMG_0003.ARW")]

        def opener(path):
            if path == rows[1].source:
                raise RuntimeError("boom")
            return hashing.open_binary(path)

        codes = []
        with mock.patch("sys.stderr", io.StringIO()) as err:
            got = self._run(rows, opener=opener, abort=codes.append)
        self.assertEqual([r.state for r in got.results], ["verified", "failed", "verified"])
        line, = err.getvalue().splitlines()
        for text in (repr(rows[1].source), repr(rows[1].dest), "RuntimeError", "boom"):
            self.assertIn(text, line)
        self.assertEqual((codes, got.stalled), ([], False))
        ends = [(e["row"], e["state"], e["sha256"]) for e in self._journal() if e["event"] == "end"]
        self.assertEqual(ends[1], (1, "failed", ""))
        self.assertEqual(_parts(self.arc), [])

    def test_b13_a_part_file_that_cannot_be_removed_fails_the_row_and_the_run_goes_on(self):
        """GIVEN a leftover .lrclean-part file on row 0 whose os.remove raises PermissionError,
        WHEN run_manifest processes row 0 and row 1,
        THEN row 0 is recorded as 'failed', stderr names it with the error, and row 1 still copies and verifies
        (Rule 22, Rule 23)."""
        rows = [self._row("IMG_0001.ARW"), self._row("IMG_0002.ARW")]
        real = os.remove

        def remove(path):
            if path.endswith(PART_SUFFIX) and "IMG_0001" in path:
                raise PermissionError("held")
            return real(path)

        for row in rows:
            os.makedirs(os.path.dirname(row.dest), exist_ok=True)
        with open(rows[0].dest + PART_SUFFIX, "wb") as handle:
            handle.write(b"left over")
        with mock.patch("lrclean.backup.os.remove", remove), mock.patch("sys.stderr", io.StringIO()) as err:
            got = self._run(rows)
        self.assertEqual([r.state for r in got.results], ["failed", "verified"])
        line, = err.getvalue().splitlines()
        for text in (repr(rows[0].source), repr(rows[0].dest), "held"):
            self.assertIn(text, line)
        self.assertEqual([e["event"] for e in self._journal() if e["row"] == 0], ["start", "end"])

    def test_rule21_an_error_of_the_journal_reaches_the_caller(self):
        """GIVEN a Journal.write call that raises OSError,
        WHEN run_manifest runs a copy row,
        THEN the journal error propagates to the caller rather than being swallowed (Rule 21)."""
        row = self._row("IMG_0001.ARW")
        with mock.patch.object(Journal, "write", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self._run([row])

    def test_rule21_placeholder_rows_give_a_result_and_no_journal_line(self):
        """GIVEN a skip_placeholder row alone and alongside a copy row,
        WHEN run_manifest processes the manifest,
        THEN placeholder rows return 'skipped_placeholder' in results with no journal lines written (Rule 7, Rule 21)."""
        rows = [self._row("IMG_0001.ARW", action="skip_placeholder"), self._row("IMG_0002.ARW")]
        got = self._run(rows[:1])
        self.assertEqual(got.results, [Result(0, rows[0].source, rows[0].dest, "skipped_placeholder", "")])
        self.assertEqual(self._journal(), [])
        both = self._run(rows)
        self.assertEqual([r.row for r in both.results], [0, 1])
        self.assertEqual({e["row"] for e in self._journal()}, {1})


if __name__ == "__main__":
    unittest.main()

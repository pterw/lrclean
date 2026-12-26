import hashlib
import io
import os
import shutil
import tempfile
import unittest
from unittest import mock

import synth
from lrclean import hashing, paths
from lrclean.backup import PART_SUFFIX, copy_row, open_part
from lrclean.backup_plan import Row
from lrclean.paths import norm
from test_backup import _parts

MIB = 1024 * 1024

def _digest(path):
    with open(path, "rb") as handle:
        return hashlib.sha256(handle.read()).hexdigest()

def _tree(top):
    """name, size, mtime_ns and SHA-256 of every file under top."""
    found = []
    for folder, _dirs, files in os.walk(top):
        for name in files:
            path = os.path.join(folder, name)
            st = os.stat(path)
            found.append((path, st.st_size, st.st_mtime_ns, _digest(path)))
    return sorted(found)

class _Recorder:
    """Wraps a real read-only handle and records every call made on it."""

    def __init__(self, handle, calls, fail_read=False):
        self._handle, self._calls, self._fail_read = handle, calls, fail_read

    def __enter__(self):
        self._calls.append("__enter__")
        self._handle.__enter__()
        return self

    def __exit__(self, *exc):
        self._calls.append("__exit__")
        return self._handle.__exit__(*exc)

    def read(self, size=-1):
        self._calls.append("read")
        if self._fail_read:
            raise OSError("read refused")
        return self._handle.read(size)

    def __getattr__(self, name):
        self._calls.append(name)
        return getattr(self._handle, name)

class _Writer:
    """Wraps a part-file handle; flips the first byte, raises on write or flush, logs flush and fileno."""

    def __init__(self, handle, flip=False, fail="", exc=OSError, events=None):
        self._handle, self._flip, self._fail, self._exc = handle, flip, fail, exc
        self._events = [] if events is None else events

    def __enter__(self):
        self._handle.__enter__()
        return self

    def __exit__(self, *exc):
        return self._handle.__exit__(*exc)

    def write(self, data):
        if self._fail == "write":
            raise self._exc("write refused")
        if self._flip:
            data = bytes([data[0] ^ 1]) + data[1:]
            self._flip = False
        return self._handle.write(data)

    def flush(self):
        self._events.append("flush")
        if self._fail == "flush":
            raise OSError("flush refused")
        return self._handle.flush()

    def fileno(self):
        self._events.append("fileno")
        return self._handle.fileno()

class CopyRowTest(unittest.TestCase):
    def setUp(self):
        self.err = self.enterContext(mock.patch("sys.stderr", io.StringIO()))
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.lib = os.path.join(tmp.name, "lib")
        self.arc = os.path.join(tmp.name, "arc-1")
        os.makedirs(self.lib)
        os.makedirs(self.arc)

    def _row(self, data=b"abcde" * 50, name="shoot-a", dest_data=None):
        source = os.path.join(self.lib, name, "IMG_0001.ARW")
        os.makedirs(os.path.dirname(source), exist_ok=True)
        with open(source, "wb") as handle:
            handle.write(data)
        st = os.stat(source)
        dest = os.path.join(self.arc, name, "IMG_0001.ARW")
        if dest_data is not None:
            os.makedirs(os.path.dirname(dest))
            with open(dest, "wb") as handle:
                handle.write(dest_data)
        return Row(source, dest, st.st_size, st.st_mtime_ns, "copy", "")

    def assert_said(self, row, cause):
        """stderr holds one line on this row: its source, its destination and the cause. Empty it for the next call."""
        line, = self.err.getvalue().splitlines()
        for text in (repr(row.source), repr(row.dest), cause):
            self.assertIn(text, line)
        self.err.seek(0)
        self.err.truncate()

    def _recording_opener(self, calls, fail_read_of=None):
        def opener(path):
            return _Recorder(hashing.open_binary(path), calls, fail_read=path == fail_read_of)

        return opener

    def test_rule17_20_every_state_leaves_the_source_untouched_and_only_reads_it(self):
        """GIVEN rows producing verified, already_there, conflict, changed, failed, and dest_placeholder,
        WHEN copy_row processes each row with a recording opener,
        THEN the source tree stays unchanged and only read operations touch the source (Rule 17, Rule 20)."""
        retimed = self._row(name="c-changed")
        retimed = retimed._replace(mtime_ns=retimed.mtime_ns + 1)
        placeholder = self._row(name="c-placeholder", dest_data=b"other")  # different bytes: not a conflict
        cases = {
            "verified": (self._row(name="c-verified"), {}),
            "already_there": (self._row(name="c-there", dest_data=b"abcde" * 50), {}),
            "conflict": (self._row(name="c-conflict", dest_data=b"other"), {}),
            "changed": (retimed, {}),
            "failed": (self._row(name="c-failed"), {"rename": mock.Mock(side_effect=OSError)}),
            "dest_placeholder": (placeholder, {"attrs_of": lambda path, _st: 0x400000 * (path == placeholder.dest)}),
        }
        self.assertNotEqual(cases["dest_placeholder"][1]["attrs_of"](placeholder.dest, None), 0)
        self.assertEqual(cases["dest_placeholder"][1]["attrs_of"](placeholder.source, None), 0)
        for state, (row, seams) in cases.items():
            with self.subTest(state):
                calls = []
                before = _tree(self.lib)
                result, _sha = copy_row(row, opener=self._recording_opener(calls), **seams)
                self.assertEqual(result, state)
                if state == "dest_placeholder":
                    self.assertEqual(calls, [])
                self.assertEqual(_tree(self.lib), before)
                self.assertLessEqual(set(calls), {"read", "__enter__", "__exit__"})

    def test_rule20_gone_placeholder_longer_or_retimed_source_is_changed_and_creates_nothing(self):
        """GIVEN rows whose source is missing, a placeholder, resized, or retimed,
        WHEN copy_row processes each row,
        THEN it returns ('changed', '') and creates nothing in the archive (Rule 7, Rule 20)."""
        row = self._row()
        cases = {
            "gone": (row._replace(source=row.source + ".gone"), None),
            "placeholder": (row, lambda _path, _st: 0x400000),
            "longer": (row._replace(bytes=row.bytes - 1), None),
            "retimed": (row._replace(mtime_ns=row.mtime_ns + 1), None),
        }
        for name, (case, attrs_of) in cases.items():
            with self.subTest(name):
                self.assertEqual(copy_row(case, attrs_of=attrs_of), ("changed", ""))
                self.assertEqual(os.listdir(self.arc), [])

    def test_rule20_skip_placeholder_row_is_skipped_without_stat_or_open(self):
        """GIVEN a row with action='skip_placeholder',
        WHEN copy_row processes the row,
        THEN it returns ('skipped_placeholder', '') without calling stat or opener (Rule 7, Rule 20)."""
        row = self._row()._replace(action="skip_placeholder")
        stat, opener = mock.Mock(), mock.Mock()
        self.assertEqual(copy_row(row, stat=stat, opener=opener), ("skipped_placeholder", ""))
        stat.assert_not_called()
        opener.assert_not_called()
        self.assertEqual(os.listdir(self.arc), [])

    def test_rule18_existing_identical_dest_is_already_there(self):
        """GIVEN an existing destination with identical bytes to the source but a different mtime,
        WHEN copy_row checks the destination,
        THEN it returns ('already_there', sha), sets the source mtime, and leaves no part files (Rule 18)."""
        row = self._row(dest_data=b"abcde" * 50)
        wrong = row.mtime_ns + 5_000_000_000
        os.utime(row.dest, ns=(wrong, wrong))
        self.assertNotEqual(os.stat(row.dest).st_mtime_ns, row.mtime_ns)
        [(_path, size, _mtime, digest)] = _tree(self.arc)
        state, sha = copy_row(row)
        self.assertEqual((state, sha), ("already_there", _digest(row.source)))
        [(_path, size_after, mtime_after, digest_after)] = _tree(self.arc)
        self.assertEqual((size_after, digest_after), (size, digest))
        self.assertEqual(mtime_after, row.mtime_ns)
        self.assertEqual(_parts(self.arc), [])

    def test_rule18_existing_different_dest_is_conflict_and_untouched(self):
        """GIVEN an existing destination with different bytes (small or mid-file in multi-MiB data),
        WHEN copy_row compares both files in full,
        THEN it returns 'conflict', leaves the destination untouched, and leaves no part files (Rule 18)."""
        big = bytes(range(256)) * (2 * MIB // 256)
        middle = bytearray(big)
        middle[MIB + MIB // 2] ^= 1
        cases = {
            "same-size": (b"abcde" * 50, b"vwxyz" * 50),
            "middle-of-large": (big, bytes(middle)),
        }
        for name, (data, dest_data) in cases.items():
            with self.subTest(name):
                row = self._row(data, name=name, dest_data=dest_data)
                wrong = row.mtime_ns + 5_000_000_000
                os.utime(row.dest, ns=(wrong, wrong))
                self.assertNotEqual(os.stat(row.dest).st_mtime_ns, row.mtime_ns)
                before = _tree(self.arc)
                self.assertEqual(copy_row(row)[0], "conflict")
                self.assertEqual(_tree(self.arc), before)
                self.assertEqual(_parts(self.arc), [])

    def test_rule19_copy_equals_source_in_bytes_and_mtime_with_no_part_left(self):
        """GIVEN a valid copy row with no existing destination,
        WHEN copy_row copies via part file, verifies SHA-256, and renames,
        THEN it returns ('verified', sha), matches source bytes and mtime, and removes part files (Rule 19)."""
        row = self._row()
        self.assertEqual(copy_row(row), ("verified", _digest(row.source)))
        self.assertEqual(_digest(row.dest), _digest(row.source))
        self.assertEqual(os.stat(row.dest).st_mtime_ns, row.mtime_ns)
        self.assertEqual(_parts(self.arc), [])

    def test_rule19_a_flipped_byte_in_the_part_is_failed_and_leaves_no_dest_or_part(self):
        """GIVEN a writer that corrupts one byte in the part file,
        WHEN copy_row reads back and hashes the part file,
        THEN the mismatch returns ('failed', '') with neither destination nor part file left, and stderr says that the
        copy differs (Rules 19 and 23)."""
        row = self._row()

        def writer(path):
            return _Writer(open_part(path), flip=True)

        self.assertEqual(copy_row(row, writer=writer), ("failed", ""))
        self.assert_said(row, "the copy differs from its source")
        self.assertFalse(os.path.exists(row.dest))
        self.assertEqual(_parts(self.arc), [])

    def test_rule19_source_edited_before_the_rename_is_changed_and_leaves_no_dest(self):
        """GIVEN a source edited after fsync and before the part file is renamed,
        WHEN copy_row re-checks the source before rename,
        THEN it returns ('changed', ''), removes the part file, and writes no dest (Rule 19, Rule 20)."""
        row = self._row()
        events = []

        def tick():
            if events and events[-1] == "fsync":
                st = os.stat(row.source)
                with open(row.source, "ab") as handle:
                    handle.write(b"x")
                os.utime(row.source, ns=(st.st_mtime_ns, st.st_mtime_ns))
            events.append("tick")

        with mock.patch("lrclean.backup.os.fsync", lambda _fd: events.append("fsync")):
            self.assertEqual(copy_row(row, tick=tick), ("changed", ""))
        self.assertFalse(os.path.exists(row.dest))
        self.assertEqual(_parts(self.arc), [])

    @unittest.skipUnless(os.name == "nt", "os.rename only refuses to replace on Windows")
    def test_rule19_dest_created_by_someone_else_before_the_rename_is_not_replaced(self):
        """GIVEN a destination created concurrently before the part rename on Windows,
        WHEN copy_row attempts the non-replacing rename,
        THEN it refuses to overwrite the file, returns ('failed', ''), and removes the part (Rule 18, Rule 19)."""
        row = self._row()
        folder_when_they_wrote = []

        def tick():  # the default rename is used: the other party writes once the part exists
            if not folder_when_they_wrote and os.path.exists(row.dest + PART_SUFFIX):
                folder_when_they_wrote.append(sorted(os.listdir(os.path.dirname(row.dest))))
                with open(row.dest, "wb") as handle:
                    handle.write(b"theirs")

        self.assertEqual(copy_row(row, tick=tick), ("failed", ""))
        self.assertEqual(folder_when_they_wrote, [["IMG_0001.ARW.lrclean-part"]])  # the part's name and place
        with open(row.dest, "rb") as handle:
            self.assertEqual(handle.read(), b"theirs")
        self.assertEqual(_parts(self.arc), [])

    def test_b13_every_oserror_site_is_failed_and_leaves_no_part(self):
        """GIVEN OSError injected at open, read, folder creation, write, flush, rename, and dest open,
        WHEN copy_row hits each I/O failure,
        THEN it returns 'failed', says on stderr which copy failed and why, and leaves no .lrclean-part files behind:
        without the cause you cannot tell a full drive from a locked photo (Rule 19, Rule 23)."""
        def refuse_open(path):
            raise OSError("open refused")

        def failing_writer(site):
            return lambda path: _Writer(open_part(path), fail=site)

        row = self._row(name="open")
        self.assertEqual(copy_row(row, opener=refuse_open)[0], "failed")
        self.assert_said(row, "open refused")
        row = self._row(name="read")
        self.assertEqual(copy_row(row, opener=self._recording_opener([], fail_read_of=row.source))[0], "failed")
        self.assert_said(row, "read refused")
        row = self._row(name="folder")
        with open(os.path.join(self.arc, "folder"), "wb") as handle:
            handle.write(b"a file where the folder must be")
        self.assertEqual(copy_row(row)[0], "failed")
        self.assert_said(row, "FileExistsError")
        for site in ("write", "flush"):
            row = self._row(name=site)
            self.assertEqual(copy_row(row, writer=failing_writer(site))[0], "failed", site)
            self.assert_said(row, f"{site} refused")
        row = self._row(name="rename")
        self.assertEqual(copy_row(row, rename=mock.Mock(side_effect=OSError))[0], "failed")
        self.assert_said(row, "OSError")  # an error without a text still has its type
        row = self._row(name="existing", dest_data=b"abcde" * 50)

        def refuse_dest(path):
            if path == row.dest:
                raise OSError("dest unreadable")
            return hashing.open_binary(path)

        self.assertEqual(copy_row(row, opener=refuse_dest)[0], "failed")
        self.assert_said(row, "dest unreadable")
        self.assertEqual(_parts(self.arc), [])

    def test_b13_a_part_that_cannot_be_removed_still_gives_failed(self):
        """GIVEN a write failure whose leftover part file raises OSError on removal,
        WHEN copy_row cleans up after the failed copy,
        THEN cleanup errors do not escape and ('failed', '') is returned (Rule 19, Rule 23)."""
        row = self._row()
        writer = lambda path: _Writer(open_part(path), fail="write")  # noqa: E731
        with mock.patch("lrclean.backup.os.remove", side_effect=OSError("remove refused")):
            self.assertEqual(copy_row(row, writer=writer), ("failed", ""))

    def test_b13_a_non_oserror_removes_the_part_closes_every_handle_and_is_reraised(self):
        """GIVEN a non-OSError (ValueError) raised in opener, writer, or tick,
        WHEN copy_row unwinds,
        THEN all open handles are closed, any part file is removed, and ValueError propagates (Rule 19)."""
        row = self._row()
        part = row.dest + PART_SUFFIX
        handles = []

        def opener(path):
            if path == part:
                raise ValueError("opener refused")
            handles.append(hashing.open_binary(path))
            return handles[-1]

        def writer(path):
            handles.append(open_part(path))
            return _Writer(handles[-1], fail="write", exc=ValueError)

        def tick_after(open_count):
            ticks = []

            def tick():
                ticks.append(1)
                if len(ticks) == open_count:
                    raise ValueError("tick refused")

            return tick

        cases = {
            "opener": {"opener": opener},
            "writer": {"writer": writer},
            "tick-after-the-open": {"tick": tick_after(1)},
            "tick-after-a-read": {"tick": tick_after(2)},
        }
        for name, seams in cases.items():
            with self.subTest(name):
                handles.clear()
                seams = {"opener": opener, **seams} if name != "opener" else seams
                with self.assertRaises(ValueError):
                    copy_row(row, **seams)
                self.assertEqual(_parts(self.arc), [])
                self.assertTrue(handles and all(handle.closed for handle in handles))

    def test_b13_utime_failure_keeps_the_verified_dest_and_a_rerun_finds_it_already_there(self):
        """GIVEN a verified copy whose utime raises OSError after rename,
        WHEN copy_row runs and then runs again normally,
        THEN the first run returns 'failed' keeping the verified dest, and the rerun returns 'already_there' and sets mtime (Rule 18, Rule 19)."""
        row = self._row()
        self.assertEqual(copy_row(row, utime=mock.Mock(side_effect=OSError))[0], "failed")
        self.assertEqual(_digest(row.dest), _digest(row.source))
        self.assertEqual(_parts(self.arc), [])
        wrong = row.mtime_ns + 5_000_000_000
        os.utime(row.dest, ns=(wrong, wrong))
        self.assertNotEqual(os.stat(row.dest).st_mtime_ns, row.mtime_ns)
        self.assertEqual(copy_row(row)[0], "already_there")
        self.assertEqual(os.stat(row.dest).st_mtime_ns, row.mtime_ns)

    def test_rule18_a_utime_that_fails_once_keeps_already_there_and_the_next_run_sets_the_time(self):
        """GIVEN an identical dest whose utime raises OSError, ValueError, has hard links (st_nlink > 1), or is over
        260 characters,
        WHEN copy_row handles the mtime update,
        THEN non-OSError raises, OSError or hard-linked dest warns and stays 'already_there', the long path names
        its plain path without the extended prefix, and reruns update unlinked mtimes (Rule 17, Rule 18, #21)."""
        row = self._row(dest_data=b"abcde" * 50)
        later, earlier = row.mtime_ns + 5_000_000_000, row.mtime_ns - 5_000_000_000
        self.assertTrue(earlier < row.mtime_ns < later)
        # Only OSError is caught: any other error from the time set propagates.
        os.utime(row.dest, ns=(later, later))
        with self.assertRaises(ValueError):
            copy_row(row, utime=mock.Mock(side_effect=ValueError))
        for wrong in (later, earlier):
            with self.subTest(wrong=wrong - row.mtime_ns):
                os.utime(row.dest, ns=(wrong, wrong))
                with mock.patch("sys.stderr", io.StringIO()) as err:
                    failing = mock.Mock(side_effect=OSError("denied"))
                    self.assertEqual(copy_row(row, utime=failing)[0], "already_there")
                self.assertIn(row.dest, err.getvalue())
                self.assertIn("denied", err.getvalue())
                self.assertEqual(os.stat(row.dest).st_mtime_ns, wrong)
                self.assertEqual(copy_row(row)[0], "already_there")
                self.assertEqual(os.stat(row.dest).st_mtime_ns, row.mtime_ns)
        unused = mock.Mock()
        self.assertEqual(copy_row(row, utime=unused)[0], "already_there")
        unused.assert_not_called()
        with self.subTest("a dest hard-linked to a file outside the archive root keeps its time"):
            other = os.path.join(self.lib, "other", "IMG_0002.ARW")
            os.makedirs(os.path.dirname(other))
            shutil.copyfile(row.source, other)
            os.utime(other, ns=(later, later))
            os.remove(row.dest)
            os.link(other, row.dest)
            self.addCleanup(os.remove, row.dest)  # the link only, never other's folder
            self.assertEqual(os.stat(row.dest).st_nlink, 2)
            self.assertNotEqual(os.stat(other).st_mtime_ns, row.mtime_ns)
            with mock.patch("sys.stderr", io.StringIO()) as err:
                self.assertEqual(copy_row(row)[0], "already_there")
            self.assertEqual(os.stat(other).st_mtime_ns, later)
            self.assertIn(row.dest, err.getvalue())
            self.assertIn("other hard links", err.getvalue())
        with self.subTest("a hard-linked dest whose time already equals the source's stays silent"):
            os.utime(other, ns=(row.mtime_ns, row.mtime_ns))
            self.assertEqual(os.stat(row.dest).st_nlink, 2)
            self.assertEqual(os.stat(row.dest).st_mtime_ns, row.mtime_ns)
            self.assertNotEqual(norm(other), norm(row.dest))
            unused = mock.Mock()
            with mock.patch("sys.stderr", io.StringIO()) as err:
                self.assertEqual(copy_row(row, utime=unused)[0], "already_there")
            self.assertEqual(err.getvalue(), "")
            unused.assert_not_called()
        with self.subTest("a dest over 260 characters names the plain path without the extended prefix"):
            root = synth.long_tree(self)
            folder = os.path.join(root, *["d" * 40] * 6)
            source = os.path.join(folder, "src", "IMG_0001.ARW")
            dest = os.path.join(folder, "dst", "IMG_0001.ARW")
            self.assertGreater(len(dest), 260)
            for path in (source, dest):
                os.makedirs(paths.fs_path(os.path.dirname(path)), exist_ok=True)
                with open(paths.fs_path(path), "wb") as handle:
                    handle.write(b"same")
            st = os.stat(paths.fs_path(source))
            wrong = st.st_mtime_ns + 5_000_000_000
            os.utime(paths.fs_path(dest), ns=(wrong, wrong))
            long_row = Row(source, dest, st.st_size, st.st_mtime_ns, "copy", "")
            seen = []

            def denied(path, ns=None):
                seen.append(path)
                raise PermissionError(13, "denied", path)

            with mock.patch("sys.stderr", io.StringIO()) as err:
                state, _sha = copy_row(long_row, utime=denied)
            self.assertEqual(state, "already_there")
            self.assertEqual(seen, [paths.fs_path(dest)])
            text = err.getvalue()
            self.assertIn(dest, text)
            self.assertIn("denied", text)
            self.assertNotIn("?\\", text)

    def test_b15_a_tick_follows_every_block_read_and_brackets_the_fsync(self):
        """GIVEN a multi-MiB source checked against a conflicting dest and then copied fresh,
        WHEN copy_row executes with instrumented opener, writer, and os.fsync,
        THEN tick runs after every open and block read and brackets os.fsync for stall detection (Rule 22)."""
        row = self._row(bytes(range(256)) * (3 * MIB // 256), dest_data=bytes(3 * MIB))
        events = []

        recording = self._recording_opener(events)

        def opener(path):
            events.append("open")
            return recording(path)

        def writer(path):
            return _Writer(open_part(path), events=events)

        with mock.patch("lrclean.backup.os.fsync", lambda _fd: events.append("fsync")):
            # An existing, different dest: both hashes of rule 18 go through the wrapper.
            self.assertEqual(copy_row(row, tick=lambda: events.append("tick"), opener=opener)[0], "conflict")
            reads = [i for i, e in enumerate(events) if e == "read"]
            self.assertEqual(len(reads), 8)  # three blocks and the empty end read, per file
            self.assertTrue(all(events[i + 1] == "tick" for i in reads))
            os.remove(row.dest)
            events.clear()
            tick = lambda: events.append("tick")  # noqa: E731
            self.assertEqual(copy_row(row, tick=tick, opener=opener, writer=writer)[0], "verified")
        reads = [i for i, e in enumerate(events) if e == "read"]
        self.assertEqual(len(reads), 8)  # the source read and the read-back of the part
        self.assertTrue(all(events[i + 1] == "tick" for i in reads))
        opens = [i for i, e in enumerate(events) if e == "open"]
        self.assertEqual(len(opens), 2)  # the source and the read-back of the part
        self.assertTrue(all(events[i + 1] == "tick" for i in opens))
        last_flush = len(events) - 1 - events[::-1].index("flush")
        at = events.index("fsync")
        self.assertEqual(events[last_flush : at + 2], ["flush", "tick", "fileno", "fsync", "tick"])


if __name__ == "__main__":
    unittest.main()

import json
import os
import shutil
import subprocess
import tempfile
import threading
import unittest
from types import SimpleNamespace
from unittest import mock

from lrclean import paths
from lrclean.backup import (
    PART_SUFFIX,
    Journal,
    Result,
    RunOutcome,
    check_manifest,
    dry_run,
    exit_code,
    journal_name,
    read_verified,
    source_changed,
)
from lrclean.backup_plan import ManifestError, Row, archive_index
from lrclean.paths import norm

def _listing(top):
    return sorted(os.path.join(d, n) for d, ds, fs in os.walk(top) for n in ds + fs)

class CheckManifestTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.top = tmp.name
        self.arc = os.path.join(self.top, "arc-1")
        self.arc2 = os.path.join(self.top, "arc-2")
        self.lib = os.path.join(self.top, "lib")
        for folder in (self.arc, self.arc2, self.lib):
            os.makedirs(folder)

    def _row(self, dest, size=5, action="copy", source=None):
        return Row(source or os.path.join(self.lib, "shoot-a", "IMG_0001.ARW"), dest, size, 7, action, "")

    def _check(self, rows, *, archive_roots=None, library_roots=None, free=10**9, exists=os.path.exists):
        roots = archive_roots or [self.arc]
        check_manifest(
            rows,
            n=archive_index(rows, roots),
            archive_roots=roots,
            library_roots=library_roots or [self.lib],
            free_bytes=lambda _path: free,
            exists=exists,
        )

    def test_rule16_bad_dest_or_duplicate_raises_and_creates_nothing(self):
        """GIVEN rows with invalid, split, duplicate, or negative-size dests,
        WHEN check_manifest validates them,
        THEN ManifestError is raised and nothing is created (Rule 16)."""
        good = os.path.join(self.arc, "shoot-a", "IMG_0001.ARW")
        slashed = good.replace("\\", "/")  # the other separator: a genuinely different spelling
        cases = {
            "outside every archive root": [self._row(os.path.join(self.top, "elsewhere", "a.ARW"))],
            "dotdot escape": [self._row(self.arc + "/../elsewhere/a.ARW")],
            "relative": [self._row("shoot-a/a.ARW")],
            "equal to the root": [self._row(self.arc)],
            "other archive root": [self._row(good), self._row(os.path.join(self.arc2, "a.ARW"))],
            "same dest twice": [self._row(good), self._row(good)],
            "dest differing in case": [self._row(good), self._row(good.upper())],
            "dest differing in slashes": [self._row(good), self._row(slashed)],
        }
        cases["negative size"] = [self._row(good, size=-1)]
        self.assertNotEqual(slashed, good)
        before = _listing(self.top)
        for name, rows in cases.items():
            with self.subTest(name), self.assertRaises(ManifestError):
                self._check(rows, archive_roots=[self.arc, self.arc2] if name == "other archive root" else None)
        self.assertEqual(_listing(self.top), before)

    def test_rule16_valid_literal_destinations_are_distinct_from_part_names_and_streams(self):
        """GIVEN dests with .lrclean-part, a dot or a space at the end of a name, a colon, or >=243 UTF-16 units,
        WHEN check_manifest validates them,
        THEN a name that ends in a dot or a space passes as it is spelled, and only part names, streams and names over
        the limit raise ManifestError, because each could open or need another file (Rule 16, docs/guide.md)."""
        shoot = os.path.join(self.arc, "shoot-a")
        astral_fits = "\U0001F4F7" * 121
        astral_too_long = "\U0001F4F7" * 122
        cases = {
            "exact suffix": (os.path.join(shoot, "IMG_0001.ARW.lrclean-part"), True),
            "suffix in another case": (os.path.join(shoot, "IMG_0001.ARW.LRCLEAN-PART"), True),
            "text in the middle": (os.path.join(shoot, "IMG_0001.lrclean-part.bak"), False),
            "folder component with the suffix": (os.path.join(shoot, "x.lrclean-part", "IMG_0001.ARW"), False),
            "name ending in a dot": (os.path.join(shoot, "IMG_0001.ARW."), False),
            "name ending in a space": (os.path.join(shoot, "IMG_0001.ARW "), False),
            "suffix then a dot": (os.path.join(shoot, "IMG_0001.ARW.lrclean-part."), True),
            "suffix then a space": (os.path.join(shoot, "IMG_0001.ARW.lrclean-part "), True),
            "colon, a stream": (os.path.join(shoot, "a.ARW:x"), True),
            "colon, the data stream": (os.path.join(shoot, "a.ARW::$DATA"), True),
            "dot and space in the middle": (os.path.join(shoot, "my photo.v2.ARW"), False),
            "folder component ending in a dot": (os.path.join(shoot, "x.", "IMG_0001.ARW"), False),
            "folder component ending in a space": (os.path.join(shoot, "x ", "IMG_0001.ARW"), False),
            "243 ASCII characters": (os.path.join(shoot, "a" * 243), True),
            "242 ASCII characters": (os.path.join(shoot, "a" * 242), False),
            "121 astral characters": (os.path.join(shoot, astral_fits), False),
            "122 astral characters": (os.path.join(shoot, astral_too_long), True),
        }
        for name, (dest, refused) in cases.items():
            with self.subTest(name):
                rows = [self._row(dest)]
                if refused:
                    with self.assertRaises(ManifestError) as caught:
                        self._check(rows)
                    self.assertIn(dest, str(caught.exception))
                    self.assertIn(rows[0].source, str(caught.exception))
                else:
                    self._check(rows)
        self.assertNotEqual(paths.name_units(astral_fits), len(astral_fits))
        self.assertNotEqual(paths.name_units(astral_too_long), len(astral_too_long))

    def test_rule16_sources_accept_literal_endings_and_refuse_streams_and_traversal(self):
        """GIVEN sources whose names end in a dot or a space, and sources that are relative, a stream or climb,
        WHEN check_manifest validates them,
        THEN the exact names pass and each other one raises ManifestError that names it, because a manifest edited by
        hand must not make the backup read another file (Rule 16)."""
        dest = os.path.join(self.arc, "shoot-a", "IMG_0001.ARW")
        cases = {
            "folder ending in a dot": (os.path.join(self.lib, "shoot-a.", "IMG_0001.ARW"), False),
            "name ending in a space": (os.path.join(self.lib, "shoot-a", "IMG_0001.ARW "), False),
            "relative": (os.path.join("shoot-a", "IMG_0001.ARW"), True),
            "a stream": (os.path.join(self.lib, "shoot-a", "IMG_0001.ARW:x"), True),
            "a climb": (os.path.join(self.lib, "..", "lib", "IMG_0001.ARW"), True),
        }
        for name, (source, refused) in cases.items():
            with self.subTest(name):
                rows = [self._row(dest, source=source)]
                if refused:
                    with self.assertRaises(ManifestError) as caught:
                        self._check(rows)
                    self.assertIn(source, str(caught.exception))
                else:
                    self._check(rows)

    def test_rule16_dest_in_library_root_raises_even_inside_an_archive_root(self):
        """GIVEN a dest inside a library root (directly or via a junction) under an archive root,
        WHEN check_manifest validates the manifest,
        THEN ManifestError is raised to protect library roots (Rule 16, Rule 17)."""
        # The archive root contains the library root, so only the library check refuses.
        rows = [self._row(os.path.join(self.lib, "shoot-a", "copy.ARW"))]
        with self.assertRaises(ManifestError):
            self._check(rows, archive_roots=[self.top])
        # A link in the library leading out of it: only the path text puts this dest in the library.
        self._junction(os.path.join(self.lib, "jarc"), self.arc)
        dest = os.path.join(self.lib, "jarc", "IMG_0002.ARW")
        self.assertTrue(paths.is_inside(dest, self.lib))
        self.assertFalse(paths.is_inside(os.path.realpath(os.path.dirname(dest)), self.lib))
        with self.assertRaises(ManifestError):
            self._check([self._row(dest)], archive_roots=[self.top])

    def _junction(self, link, target):
        made = subprocess.run(["cmd", "/c", "mklink", "/J", link, target], capture_output=True, text=True)
        self.assertEqual(made.returncode, 0, made.stdout + made.stderr)
        self.addCleanup(os.rmdir, link)  # the link only, never the target

    def _file_link(self, link, target):
        os.symlink(target, link)
        self.assertTrue(os.path.islink(link))
        self.addCleanup(os.remove, link)  # the link only, never the target

    def test_rule17_dest_through_a_link_into_the_library_is_refused_and_nothing_is_written(self):
        """GIVEN a dest reached through a junction or symlink into a library root,
        WHEN check_manifest validates the manifest,
        THEN ManifestError is raised and library and archive remain untouched (Rule 16, Rule 17)."""
        photo = os.path.join(self.lib, "shoot-a", "IMG_0001.ARW")
        os.makedirs(os.path.dirname(photo))
        with open(photo, "wb") as f:
            f.write(b"raw")
        os.makedirs(os.path.join(self.arc, "shoot-a"))
        self._junction(os.path.join(self.arc, "jlib"), self.lib)
        below_junction = os.path.join(self.arc, "jlib", "shoot-a", "IMG_0001.ARW")
        file_link = os.path.join(self.arc, "shoot-a", "IMG_0001.ARW")
        self._file_link(file_link, photo)
        long_dest = os.path.join(self.arc, "jlib", *["d" * 50] * 5, "IMG_0001.ARW")
        for name, dest in {"dest below a junction into the library": below_junction, "dest is a file link to a library photo": file_link,
                           "dest over 260 characters below that junction": long_dest}.items():
            with self.subTest(name):
                self.assertFalse(paths.is_inside(dest, self.lib))  # the path text alone passes
                lib_before, arc_before = _listing(self.lib), _listing(self.arc)
                mtime_before = os.stat(photo).st_mtime_ns
                with self.assertRaises(ManifestError) as caught:
                    self._check([self._row(dest)])
                self.assertIn(dest, str(caught.exception))
                self.assertNotIn("?\\", str(caught.exception))
                self.assertEqual((_listing(self.lib), _listing(self.arc)), (lib_before, arc_before))
                self.assertEqual(os.stat(photo).st_mtime_ns, mtime_before)

    def test_rule17_dest_below_a_link_is_refused_only_when_it_leads_out_of_the_archive_root(self):
        """GIVEN dests via junctions, symlinks, or long existing folders inside or outside roots,
        WHEN check_manifest resolves links and validates each dest,
        THEN only links leading outside the archive, into a library, or to the root itself raise (Rule 16, Rule 17)."""
        long_folder = os.path.join(self.arc, "shoot-long", *["d" * 50] * 5)
        os.makedirs(paths.fs_path(long_folder))
        long_dest = os.path.join(long_folder, "IMG_0004.ARW")
        jlib, jout = os.path.join(self.top, "arc-jlib"), os.path.join(self.top, "arc-jout")
        lib_link = os.path.join(self.top, "lib-link")
        self._junction(lib_link, self.lib)
        self.assertNotEqual(norm(lib_link), norm(self.lib))
        # Each row: (junction target or None, folder holding the dest, archive root or None for arc-1, refused).
        cases = {
            "library root is a link to the library": (self.lib, os.path.join(self.arc, "jlib2"), self.top, True),
            "link to a folder in the archive root": (os.path.join(self.arc, "real"), os.path.join(self.arc, "jreal"), None, False),
            "link to a folder outside both roots": (os.path.join(self.top, "elsewhere"), os.path.join(self.arc, "jout"), None, True),
            "ordinary folder": (None, os.path.join(self.arc, "shoot-a"), None, False),
            "archive root is a link into the library": (self.lib, jlib, jlib, True),
            "archive root is a link to a folder outside both roots": (os.path.join(self.top, "outside"), jout, jout, False),
        }
        for name, (target, folder, root, refused) in cases.items():
            with self.subTest(name):
                if target is not None:
                    os.makedirs(target, exist_ok=True)
                    self._junction(folder, target)
                dest = os.path.join(folder, "IMG_0001.ARW")
                roots = [root] if root else None
                libraries = [lib_link] if name == "library root is a link to the library" else None
                # Only the resolved dest can decide: the path text of the dest is outside the library.
                self.assertFalse(paths.is_inside(dest, self.lib))
                self.assertFalse(paths.is_inside(dest, lib_link))
                if refused:
                    with self.assertRaises(ManifestError) as caught:
                        self._check([self._row(dest)], archive_roots=roots, library_roots=libraries)
                    self.assertIn(dest, str(caught.exception))
                else:
                    self._check([self._row(dest)], archive_roots=roots, library_roots=libraries)
        with self.subTest("existing folder over 260 characters"):
            self.assertGreater(len(long_dest), 260)
            self._check([self._row(long_dest)])
        with self.subTest("dest is a file link to another file in the archive root"):
            target = os.path.join(self.arc, "shoot-b", "IMG_0002.ARW")
            os.makedirs(os.path.dirname(target))
            with open(target, "wb") as f:
                f.write(b"raw")
            file_link = os.path.join(self.arc, "shoot-c", "IMG_0001.ARW")
            os.makedirs(os.path.dirname(file_link))
            self._file_link(file_link, target)
            self.assertNotEqual(norm(file_link), norm(target))
            self._check([self._row(file_link)])
        with self.subTest("dest is a junction to its own archive root"):
            jroot = os.path.join(self.arc, "jroot")
            self._junction(jroot, self.arc)
            self.assertTrue(paths.is_inside(jroot, self.arc, below_only=True))
            self.assertNotEqual(norm(jroot), norm(self.arc))
            self.assertEqual(norm(os.path.realpath(jroot)), norm(os.path.realpath(self.arc)))
            before = sorted(os.listdir(self.arc))
            with self.assertRaises(ManifestError) as caught:
                self._check([self._row(jroot)])
            self.assertIn(jroot, str(caught.exception))
            self.assertEqual(sorted(os.listdir(self.arc)), before)

    def test_rule16_free_space_boundary_equal_passes_one_above_raises(self):
        """GIVEN copy rows totaling 10 bytes and a 99-byte skip_placeholder row,
        WHEN check_manifest checks free space of 10 bytes versus 9 bytes,
        THEN equal free space passes and one byte short raises ManifestError (Rule 16)."""
        rows = [
            self._row(os.path.join(self.arc, "a.ARW"), size=6),
            self._row(os.path.join(self.arc, "b.ARW"), size=4),
            self._row(os.path.join(self.arc, "c.ARW"), size=99, action="skip_placeholder"),
        ]
        self._check(rows, free=10)
        with self.assertRaises(ManifestError):
            self._check(rows, free=9)

    def test_rule16_free_space_is_read_from_the_archive_root_the_manifest_targets(self):
        """GIVEN two archive roots with different free space and a manifest for index n,
        WHEN check_manifest checks free space,
        THEN only the targeted archive root's free space decides whether ManifestError is raised (Rule 16)."""
        roots = [self.arc, self.arc2]

        def check(rows, n, free):
            check_manifest(
                rows,
                n=n,
                archive_roots=roots,
                library_roots=[self.lib],
                free_bytes=lambda path: free[path],
            )

        cases = (
            (1, self.arc, {self.arc: 4, self.arc2: 10**9}, {self.arc: 5, self.arc2: 0}),
            (2, self.arc2, {self.arc: 10**9, self.arc2: 4}, {self.arc: 0, self.arc2: 5}),
        )
        self.assertNotEqual(self.arc, self.arc2)
        for n, dest_root, short, enough in cases:
            with self.subTest(n=n):
                self.assertNotEqual(short[self.arc], short[self.arc2])
                self.assertNotEqual(enough[self.arc], enough[self.arc2])
                rows = [self._row(os.path.join(dest_root, "a.ARW"), size=5)]
                with self.assertRaises(ManifestError):
                    check(rows, n, short)
                check(rows, n, enough)

    def test_rule16_existing_dest_does_not_count_toward_free_space(self):
        """GIVEN a manifest with an existing 1000-byte dest and a new 3-byte dest on a 3-byte volume,
        WHEN check_manifest checks free space,
        THEN existing destinations are excluded from required space and the check passes (Rule 16)."""
        done = os.path.join(self.arc, "done.ARW")
        new = os.path.join(self.arc, "new.ARW")
        with open(done, "wb") as handle:
            handle.write(b"x")
        rows = [self._row(done, size=1000), self._row(new, size=3)]
        self._check(rows, free=3)

class SourceChangedTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = os.path.join(tmp.name, "IMG_0001.ARW")
        with open(self.path, "wb") as handle:
            handle.write(b"12345")
        st = os.stat(self.path)
        self.row = Row(self.path, "D:/arc/IMG_0001.ARW", st.st_size, st.st_mtime_ns, "copy", "")

    def test_rule20_unchanged_source_is_not_changed_and_nothing_is_created(self):
        """GIVEN a row matching the current source file's size, mtime, and attributes,
        WHEN source_changed inspects the row,
        THEN it returns False and creates nothing in the source folder (Rule 17, Rule 20)."""
        before = _listing(os.path.dirname(self.path))
        self.assertFalse(source_changed(self.row))
        self.assertEqual(_listing(os.path.dirname(self.path)), before)

    def test_rule20_gone_longer_retimed_or_placeholder_source_is_changed(self):
        """GIVEN rows whose source is missing, resized, retimed, or an online-only placeholder,
        WHEN source_changed inspects each row,
        THEN it returns True so changed or placeholder sources are not copied (Rule 7, Rule 20)."""
        longer = self.row._replace(bytes=self.row.bytes - 1)
        retimed = self.row._replace(mtime_ns=self.row.mtime_ns + 1)
        gone = self.row._replace(source=self.path + ".gone")
        self.assertTrue(source_changed(gone))
        self.assertTrue(source_changed(longer))
        self.assertTrue(source_changed(retimed))
        self.assertTrue(source_changed(self.row, attrs_of=lambda _path, _st: 0x400000))

    def test_rule20_attributes_come_from_the_stat_result_and_attrs_of_gets_source_then_stat(self):
        """GIVEN a stat result with placeholder st_file_attributes and an attrs_of seam,
        WHEN source_changed checks the source,
        THEN placeholder flags are read from stat and attrs_of receives (source, stat) (Rule 7, Rule 20)."""
        real = os.stat(self.path)
        placeholder = SimpleNamespace(
            st_size=real.st_size, st_mtime_ns=real.st_mtime_ns, st_file_attributes=0x400000
        )
        self.assertTrue(source_changed(self.row, stat=lambda _path: placeholder))
        calls = []

        def attrs_of(path, st):
            calls.append((path, st))
            return 0

        self.assertFalse(source_changed(self.row, attrs_of=attrs_of))
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0], self.path)
        self.assertEqual(calls[0][1].st_size, real.st_size)

def _parts(top):
    return [n for _d, _ds, fs in os.walk(top) for n in fs if n.endswith(PART_SUFFIX)]

def _end(source, dest, state="verified", sha="aa", size=5, mtime=7, source_bytes=3, source_mtime_ns=4, drop=()):
    entry = {"event": "end", "at": "t", "row": 0, "source": source, "dest": dest, "state": state,
             "sha256": sha, "dest_bytes": size, "dest_mtime_ns": mtime,
             "source_bytes": source_bytes, "source_mtime_ns": source_mtime_ns}  # fmt: skip
    return json.dumps({key: value for key, value in entry.items() if key not in drop})

class JournalTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.top = tmp.name
        self.path = os.path.join(self.top, "j.jsonl")

    def _lines(self):
        with open(self.path, encoding="utf-8", newline="\n") as handle:
            return handle.read().split("\n")

    def test_rule21_journal_name_has_no_dash_or_colon_in_the_time(self):
        """GIVEN an archive index and an ISO timestamp with dashes and colons,
        WHEN journal_name formats the filename,
        THEN it returns backup-<n>-<time>.jsonl with colons and time dashes stripped (Rule 21)."""
        name = journal_name(2, "2026-01-01T00:00:00Z")
        self.assertEqual(name, "backup-2-20260101T000000Z.jsonl")
        self.assertNotIn(":", name)
        self.assertNotIn("-", name.removeprefix("backup-2-"))

    def test_rule21_lines_carry_event_and_at_and_two_journals_append_to_one_file(self):
        """GIVEN two Journal instances targeting the same file path,
        WHEN each writes a start and end event,
        THEN both JSON lines with event and at fields append cleanly to one file (Rule 21)."""
        Journal(self.path).write("start", row=0)
        Journal(self.path).write("end", row=0)
        lines = [json.loads(line) for line in self._lines() if line]
        self.assertEqual([line["event"] for line in lines], ["start", "end"])
        self.assertTrue(all(line["at"] for line in lines))
        self.assertEqual(lines[0]["row"], 0)

    def test_rule21_next_line_after_a_torn_last_line_starts_on_its_own_line(self):
        """GIVEN a journal file ending with a torn partial line without a trailing newline,
        WHEN Journal.write appends new events,
        THEN new entries start on their own lines with no blank lines between whole lines (Rule 21)."""
        with open(self.path, "wb") as handle:
            handle.write(b'{"event": "st')
        journal = Journal(self.path)
        journal.write("start", row=1)
        journal.write("end", row=1)
        lines = self._lines()
        self.assertEqual(lines[0], '{"event": "st')
        self.assertEqual([json.loads(line)["event"] for line in lines[1:] if line], ["start", "end"])
        self.assertEqual(lines.count(""), 1)  # no blank line between whole lines

    def test_rule21_no_leading_newline_on_a_file_that_ends_in_one(self):
        """GIVEN a journal file ending with a complete line and trailing newline,
        WHEN Journal.write appends an event,
        THEN the new line begins immediately without an extra blank line (Rule 21)."""
        with open(self.path, "wb") as handle:
            handle.write(b'{"event": "end"}\n')
        Journal(self.path).write("start", row=1)
        self.assertEqual(self._lines()[1].startswith("{"), True)

    def test_b14_a_thread_holding_the_lock_can_still_write(self):
        """GIVEN a thread already holding journal.lock,
        WHEN that thread calls journal.write,
        THEN it re-enters without deadlocking and writes the event (Rule 21)."""
        journal = Journal(self.path)

        def locked_write():
            with journal.lock:
                journal.write("start", row=0)

        thread = threading.Thread(target=locked_write, daemon=True)
        thread.start()
        thread.join(2)
        self.assertFalse(thread.is_alive())
        self.assertEqual(json.loads(self._lines()[0])["event"], "start")

    def test_rule21_every_line_is_on_disk_when_write_returns(self):
        """GIVEN a Journal with os.fsync intercepted,
        WHEN journal.write records start and end events,
        THEN each complete newline-terminated line is flushed before fsync runs (Rule 21)."""
        journal = Journal(self.path)
        seen = []

        def fake_fsync(_fd):
            with open(self.path, "rb") as other:
                seen.append(other.read())

        with mock.patch("lrclean.backup.os.fsync", fake_fsync):
            journal.write("start", row=0)
            journal.write("end", row=0)
        self.assertEqual(len(seen), 2)
        for data, event in zip(seen, ("start", "end")):
            self.assertTrue(data.endswith(b"\n"))
            self.assertEqual(json.loads(data.splitlines()[-1])["event"], event)

    def test_rule21_two_threads_leave_only_whole_valid_lines(self):
        """GIVEN two threads concurrently writing 200 events each to one Journal,
        WHEN both threads finish,
        THEN all 400 lines are intact valid JSON with no torn interleaving (Rule 21)."""
        journal = Journal(self.path)
        self.assertTrue(journal.lock.acquire(blocking=False))
        journal.lock.release()

        def work(tag):
            for i in range(200):
                journal.write("start", row=i, tag=tag)

        threads = [threading.Thread(target=work, args=(tag,)) for tag in "ab"]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)
        lines = self._lines()
        self.assertEqual(lines[-1], "")
        parsed = [json.loads(line) for line in lines[:-1]]
        self.assertEqual(len(parsed), 400)
        self.assertEqual(sorted(p["tag"] for p in parsed), ["a"] * 200 + ["b"] * 200)

class ReadVerifiedTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name

    def _file(self, name, *lines):
        with open(os.path.join(self.dir, name), "w", encoding="utf-8", newline="\n") as handle:
            handle.write("\n".join(lines))

    def test_rule21_a_verified_end_gives_the_pair_and_sha_under_normed_keys(self):
        """GIVEN a journal file with a verified end line using mixed-case paths,
        WHEN read_verified reads the journal directory,
        THEN it returns dest and source facts keyed by normalized (source, dest) (Rule 21)."""
        self._file("backup-1-a.jsonl", _end("C:/Lib/a.ARW", "D:/Arc/a.ARW", sha="s1", size=5, mtime=9))
        key = (norm("C:/lib/a.ARW"), norm("d:/arc/a.ARW"))
        self.assertEqual(read_verified(self.dir, 1), {key: (5, 9, "s1", 3, 4)})

    def test_rule21_failed_end_start_torn_and_non_json_lines_are_ignored(self):
        """GIVEN failed, start, torn, non-JSON, ill-typed, and legacy journal lines lacking source facts,
        WHEN read_verified parses the journal,
        THEN all unverified or incomplete lines are ignored and {} is returned (Rule 21)."""
        self._file(
            "backup-1-a.jsonl",
            _end("s", "d1", state="failed"),
            json.dumps({"event": "start", "source": "s", "dest": "d2"}),
            "not json at all",
            "[1, 2]",
            json.dumps({"event": "end", "state": "verified"}),
            _end("s", "d3")[:40],
            _end("s", "d4", sha=None),
            _end("s", "d5", sha=12),
            _end("s", "d6", drop=("source_bytes", "source_mtime_ns")),  # a journal from before the source facts
            _end("s", "d6a", drop=("source_bytes",)),
            _end("s", "d6b", drop=("source_mtime_ns",)),
            _end("s", "d7", source_bytes="three"),
            _end("s", "d8", source_mtime_ns=None),
        )
        self.assertEqual(read_verified(self.dir, 1), {})

    def test_rule21_the_last_verified_line_wins_across_files_of_that_n_only(self):
        """GIVEN journal files for archive indices 1, 2, 12 and a .txt file,
        WHEN read_verified loads journals for n=1,
        THEN only backup-1-*.jsonl files are read and the last verified line wins (Rule 21)."""
        self._file("backup-1-a.jsonl", _end("s", "d", sha="old"), _end("s", "d", sha="mid"))
        self._file("backup-1-b.jsonl", _end("s", "d", sha="new"))
        self._file("backup-12-a.jsonl", _end("s", "other"))
        self._file("backup-2-a.jsonl", _end("s", "other2"))
        self._file("backup-1-c.txt", _end("s", "other3"))
        self.assertEqual(read_verified(self.dir, 1), {(norm("s"), norm("d")): (5, 7, "new", 3, 4)})

    def test_rule21_a_missing_folder_gives_nothing_and_is_not_created(self):
        """GIVEN a missing journal directory path,
        WHEN read_verified is called,
        THEN it returns {} without creating the directory (Rule 21)."""
        gone = os.path.join(self.dir, "journal")
        self.assertEqual(read_verified(gone, 1), {})
        self.assertFalse(os.path.exists(gone))

class ExitCodeTest(unittest.TestCase):
    def _code(self, states, stalled=False):
        return exit_code(RunOutcome([Result(i, "s", "d", state, "") for i, state in enumerate(states)], stalled))

    def test_rule23_clean_states_exit_0(self):
        """GIVEN a RunOutcome with only verified, already_there, skipped_placeholder, or empty rows,
        WHEN exit_code evaluates it,
        THEN it returns 0 (Rule 23)."""
        self.assertEqual(self._code(["verified", "already_there", "skipped_placeholder"]), 0)
        self.assertEqual(self._code([]), 0)

    def test_rule23_each_bad_state_alone_exits_6(self):
        """GIVEN a RunOutcome containing any of conflict, changed, failed, or dest_placeholder,
        WHEN exit_code evaluates it,
        THEN it returns 6 for every non-clean outcome (Rule 23)."""
        for state in ("conflict", "changed", "failed", "dest_placeholder"):
            with self.subTest(state):
                self.assertEqual(self._code(["verified", state]), 6)

    def test_rule23_a_stall_exits_5_even_with_a_failed_row(self):
        """GIVEN a RunOutcome with stalled=True, with or without a failed row,
        WHEN exit_code evaluates it,
        THEN it returns 5 so stalls take precedence over row failures (Rule 23)."""
        self.assertEqual(self._code(["failed"], stalled=True), 5)
        self.assertEqual(self._code([], stalled=True), 5)

class DryRunTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.top = tmp.name
        self.src = os.path.join(self.top, "lib", "shoot-a")
        self.arc = os.path.join(self.top, "arc-1")
        os.makedirs(self.src)
        os.makedirs(self.arc)
        self.journal_dir = os.path.join(self.top, "work", "journal")

    def _row(self, name, content=b"12345", action="copy"):
        source = os.path.join(self.src, name)
        with open(source, "wb") as handle:
            handle.write(content)
        st = os.stat(source)
        return Row(source, os.path.join(self.arc, name), st.st_size, st.st_mtime_ns, action, "")

    def _journal_verified(self, row):
        dest = os.stat(row.dest)
        os.makedirs(self.journal_dir, exist_ok=True)
        with open(os.path.join(self.journal_dir, "backup-1-a.jsonl"), "a", encoding="utf-8") as handle:
            handle.write(
                _end(row.source, row.dest, size=dest.st_size, mtime=dest.st_mtime_ns,
                     source_bytes=row.bytes, source_mtime_ns=row.mtime_ns) + "\n"
            )  # fmt: skip

    def test_b8_each_verdict_arises_and_nothing_is_created(self):
        """GIVEN rows covering placeholder, changed, verified, existing, new, offline, and unstatable dests,
        WHEN dry_run evaluates the manifest,
        THEN each row receives its expected verdict and nothing on disk changes (Rules 17, 18, 20, 21)."""
        placeholder = self._row("IMG_0001.ARW", action="skip_placeholder")
        changed = self._row("IMG_0002.ARW")._replace(bytes=99)
        verified = self._row("IMG_0003.ARW")
        shutil.copyfile(verified.source, verified.dest)
        self._journal_verified(verified)
        exists = self._row("IMG_0004.ARW")
        shutil.copyfile(exists.source, exists.dest)
        new = self._row("IMG_0005.ARW")
        offline = self._row("IMG_0006.ARW")
        shutil.copyfile(offline.source, offline.dest)
        offline_verified = self._row("IMG_0007.ARW")  # verified, then turned online-only
        shutil.copyfile(offline_verified.source, offline_verified.dest)
        self._journal_verified(offline_verified)
        unstatable = self._row("IMG_0008.ARW")  # verified, but its destination's stat now fails
        shutil.copyfile(unstatable.source, unstatable.dest)
        self._journal_verified(unstatable)

        def attrs_of(path, _st):
            return 0x400000 if path in (offline.dest, offline_verified.dest) else 0

        def stat(path):
            if path == paths.fs_path(unstatable.dest):
                raise OSError("synthetic stat failure")
            return os.stat(path)

        for row in (offline, offline_verified):
            self.assertNotEqual(attrs_of(row.dest, None), attrs_of(row.source, None))
        self.assertNotEqual(paths.fs_path(unstatable.dest), paths.fs_path(unstatable.source))
        rows = [placeholder, changed, verified, exists, new, offline, offline_verified, unstatable]
        before = _listing(self.top)
        got = dry_run(rows, journal_dir=self.journal_dir, n=1, stat=stat, attrs_of=attrs_of)
        self.assertEqual(
            got,
            [
                (0, "skip_placeholder"),
                (1, "changed"),
                (2, "already_verified"),
                (3, "dest_exists"),
                (4, "copy"),
                (5, "dest_placeholder"),
                (6, "dest_placeholder"),
                (7, "dest_exists"),
            ],
        )
        self.assertEqual(_listing(self.top), before)

    def test_b8_missing_journal_folder_is_not_created_and_gives_copy(self):
        """GIVEN a copy row and a missing journal directory,
        WHEN dry_run inspects the row,
        THEN it returns 'copy' without creating the journal directory (Rule 21)."""
        row = self._row("IMG_0001.ARW")
        self.assertEqual(dry_run([row], journal_dir=self.journal_dir, n=1), [(0, "copy")])
        self.assertFalse(os.path.exists(self.journal_dir))

    def test_rule20_dry_run_uses_source_changed_before_the_journal(self):
        """GIVEN a journal-verified row whose source is now an online-only placeholder,
        WHEN dry_run evaluates the row,
        THEN source_changed takes precedence over the journal and returns 'changed' (Rule 20)."""
        row = self._row("IMG_0001.ARW")
        shutil.copyfile(row.source, row.dest)
        self._journal_verified(row)
        got = dry_run([row], journal_dir=self.journal_dir, n=1, attrs_of=lambda _p, _s: 0x400000)
        self.assertEqual(got, [(0, "changed")])

    def test_rule21_a_destination_changed_since_the_journal_is_dest_exists(self):
        """GIVEN a journal-verified row whose dest changed in size, mtime, or both,
        WHEN dry_run evaluates the row,
        THEN the journal skip is declined and 'dest_exists' is returned (Rule 21)."""
        row = self._row("IMG_0001.ARW")
        shutil.copyfile(row.source, row.dest)
        self._journal_verified(row)
        recorded = os.stat(row.dest)
        cases = {
            "size and time": (b"longer than before", None),
            "time only": (b"54321", recorded.st_mtime_ns + 5_000_000_000),
            "size only": (b"longer than before", recorded.st_mtime_ns),
        }
        for name, (content, mtime_ns) in cases.items():
            with self.subTest(name):
                with open(row.dest, "wb") as handle:
                    handle.write(content)
                if mtime_ns is not None:
                    os.utime(row.dest, ns=(mtime_ns, mtime_ns))
                self.assertEqual(dry_run([row], journal_dir=self.journal_dir, n=1), [(0, "dest_exists")])

    def test_r20_a_source_edited_and_planned_again_is_dest_exists_not_already_verified(self):
        """GIVEN a journal-verified row whose source was edited and replanned,
        WHEN dry_run checks the replanned row against the journal,
        THEN differing source facts decline the skip and return 'dest_exists' (Rule 21)."""
        row = self._row("IMG_0001.ARW")
        shutil.copyfile(row.source, row.dest)
        self._journal_verified(row)
        self.assertEqual(dry_run([row._replace()], journal_dir=self.journal_dir, n=1), [(0, "already_verified")])
        later = row.mtime_ns + 5_000_000_000
        cases = {  # each field of the recorded source facts alone, then both
            "size alone": (b"edited later", row.mtime_ns),
            "time alone": (b"54321", later),
            "size and time": (b"edited later", later),
        }
        for name, (content, mtime_ns) in cases.items():
            with self.subTest(name):
                with open(row.source, "wb") as handle:
                    handle.write(content)
                os.utime(row.source, ns=(mtime_ns, mtime_ns))
                stat = os.stat(row.source)
                replanned = row._replace(bytes=stat.st_size, mtime_ns=stat.st_mtime_ns)
                self.assertEqual(dry_run([replanned], journal_dir=self.journal_dir, n=1), [(0, "dest_exists")])

    def test_rule21_a_journaled_row_whose_dest_is_gone_is_copy(self):
        """GIVEN a journal-verified row whose destination file has been removed,
        WHEN dry_run evaluates the row,
        THEN the missing destination is not skipped and returns 'copy' (Rule 21)."""
        row = self._row("IMG_0001.ARW")
        shutil.copyfile(row.source, row.dest)
        self._journal_verified(row)
        os.remove(row.dest)
        self.assertEqual(dry_run([row], journal_dir=self.journal_dir, n=1), [(0, "copy")])


if __name__ == "__main__":
    unittest.main()

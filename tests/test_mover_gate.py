"""Exercise mover approvals, preflight refusals and list freshness."""

import json
import os
import stat as stat_module
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from lrclean import mover_files, paths, store
from lrclean.classify import Coverage
from lrclean.config import Config
from lrclean.mover_gate import Refusal, RunFacts, first_refusal, gather, link_refusal, list_approved, purge_approved
from lrclean.mover_list import LISTS, REJECTS
from mover_world import World

SHA = "ab" * 32
OTHER = "cd" * 32
COMPLETE = Coverage(True, [])
STAGE_ORDER = ["approval", "config", "lightroom", "lock", "freshness", "coverage"]
PURGE_ORDER = ["config", "approval", "lightroom", "lock", "coverage"]
CODES = {"approval": 2, "config": 2, "lightroom": 3, "lock": 3, "freshness": 4, "coverage": 4}


class Fixture:
    """A World, a work database with two catalogs (scans 1 and 2), a summary naming both."""

    def __init__(self, test):
        tmp = tempfile.TemporaryDirectory()
        test.addCleanup(tmp.cleanup)
        self.w = World(tmp.name)
        self.conn = store.connect(os.path.join(self.w.base, "work", "gate.db"))
        test.addCleanup(self.conn.close)
        with open(os.path.join(self.w.base, "work", "config.json"), encoding="utf-8") as handle:
            self.cfg = json.load(handle)
        self.cats = [self.w.add("shoot-a/a.lrcat", b"a", 1), self.w.add("shoot-b/b.lrcat", b"b", 1)]
        self.photos = [self.w.path("shoot-a/1.arw"), self.w.path("shoot-a/2.arw")]
        for cat in self.cats:
            self.scan(cat)
        self.write_summary([1, 2])
        self.processes = lambda: ["explorer.exe"]

    def scan(self, cat, role="shoot") -> int:
        scan_id = store.begin_scan(self.conn, os.path.dirname(cat), "catalogs", now=lambda: "t")
        store.finish_scan(self.conn, scan_id, "complete", now=lambda: "t")
        store.insert_row(self.conn, "catalog", scan_id=scan_id, source_path=cat, role=role, status="ok",
                         size=1, mtime_ns=1, wal_bytes=0, has_lock=0)
        self.conn.commit()
        return scan_id

    def write_summary(self, ids, listed=SHA, name="rejects-summary.md", *, newline="\n", tail=()) -> None:
        """Write the scan evidence and optional digest, followed by any supplied lines."""
        lines = ["# Summary", "", "## Scans", ""]
        lines += [f"- catalogs scan {n} of {self.w.photo_root}: complete, finished t" for n in ids] or ["- none"]
        if listed:
            lines += ["", "## Removal list", "", f"- SHA-256: {listed}"]
        with open(os.path.join(self.w.base, "out", name), "w", encoding="utf-8", newline=newline) as handle:
            handle.write("\n".join([*lines, *tail]) + "\n")

    def facts(self, op, *, sources=None, stale=(), coverage=COMPLETE, stat=None, list_sha=SHA,
              listing=REJECTS, filesystem_of=None) -> RunFacts:
        ctx = self.w.ctx()
        if stat:
            ctx = ctx._replace(seams=ctx.seams._replace(stat=stat))
        return gather(op, cfg=Config(**self.cfg), archive_roots=self.cfg["archive_roots"], ctx=ctx,
                      conn=self.conn, processes=self.processes,
                      stale=list(stale), coverage=coverage, sources=self.photos if sources is None else sources,
                      list_sha256=None if op == "purge" else list_sha, listing=listing,
                      filesystem_of=self.w.filesystem_of if filesystem_of is None else filesystem_of)

    def refusal(self, op, *, approval=None, **kwargs) -> Refusal | None:
        return first_refusal(op, self.facts(op, **kwargs), approval)

    def out_state(self) -> dict:
        out = os.path.join(self.w.base, "out")
        state = {}
        for name in sorted(os.listdir(out)):
            with open(os.path.join(out, name), "rb") as handle:
                state[name] = handle.read()
        return state


class ApprovalTest(unittest.TestCase):
    def test_rule32_equal_approval_gives_none_in_either_case(self):
        """GIVEN matching SHA-256 in lower or upper case
        WHEN list_approved or purge_approved checks
        THEN Rule 32 returns None."""
        for check in (list_approved, purge_approved):
            for approved in (SHA, SHA.upper()):
                with self.subTest(check=check.__name__, approved=approved):
                    self.assertIsNone(check(SHA, approved))

    def test_rule32_a_different_approval_is_exit_2_and_prints_the_computed_one(self):
        """GIVEN a mismatched, empty, missing, or malformed approval SHA
        WHEN checking approval
        THEN Rule 32 returns exit 2 naming computed SHA."""
        for check in (list_approved, purge_approved):
            for approved in (OTHER, "", None, SHA[:63], SHA[:8], SHA + "0", " " + SHA, SHA + " "):
                with self.subTest(check=check.__name__, approved=approved):
                    refusal = check(SHA, approved)
                    self.assertEqual(refusal.code, 2)
                    self.assertIn(SHA, refusal.message)


class OrderTest(unittest.TestCase):
    def pair_first(self, op, order):
        for first, second in zip(order, order[1:]):
            facts = RunFacts(**{f: f"msg-{f}" if f in (first, second) else ""
                                for f in RunFacts._fields})
            approval = Refusal(2, "msg-approval") if "approval" in (first, second) else None
            with self.subTest(op=op, first=first, second=second):
                got = first_refusal(op, facts, approval)
                self.assertEqual((got.code, got.message), (CODES[first], f"msg-{first}"))

    def test_rule33_stage_refuses_in_the_order_of_the_rule_for_every_neighbouring_pair(self):
        """GIVEN adjacent pairs of stage refusal reasons
        WHEN first_refusal selects
        THEN Rule 33 returns the earlier check."""
        self.pair_first("stage", STAGE_ORDER)

    def test_rule33_purge_refuses_in_the_order_of_the_rule_for_every_neighbouring_pair(self):
        """GIVEN adjacent pairs of purge refusal reasons
        WHEN first_refusal selects
        THEN Rule 33 returns the earlier check."""
        self.pair_first("purge", PURGE_ORDER)

    def test_rule33_purge_skips_the_freshness_test_and_nothing_else(self):
        """GIVEN only a freshness fault
        WHEN first_refusal runs for purge vs stage
        THEN Rule 33 skips freshness for purge only."""
        facts = RunFacts("", "", "", "msg-freshness", "")
        self.assertIsNone(first_refusal("purge", facts, None))
        self.assertEqual(first_refusal("stage", facts, None).code, 4)

    def test_rule33_nothing_wrong_gives_no_refusal(self):
        """GIVEN clean RunFacts and no approval refusal
        WHEN first_refusal runs for stage and purge
        THEN Rule 33 returns None."""
        for op in ("stage", "purge"):
            self.assertIsNone(first_refusal(op, RunFacts("", "", "", "", ""), None))


class LinkRefusalTest(unittest.TestCase):
    def test_rc103_each_linked_tool_folder_is_exit_2_and_a_missing_folder_is_none(self):
        """GIVEN tool or snapshot folders missing, unlistable, or linked
        WHEN link_refusal checks
        THEN Rule 38/70 returns None or exit 2."""
        base = os.path.join(os.path.abspath(os.sep), "tool")
        work = os.path.join(base, "work")
        folders = [base, work, os.path.join(work, "staging"), os.path.join(work, "journal"),
                   os.path.join(base, "out"), os.path.join(work, "catalogs"),
                   os.path.join(work, "catalogs", "shoot-a-x")]

        def listdir(path):
            if path != os.path.join(work, "catalogs"):
                raise FileNotFoundError(path)
            return ["shoot-a-x"]

        self.assertIsNone(link_refusal(base, lambda path: False, listdir))
        for error in (FileNotFoundError, NotADirectoryError):
            def no_catalogs(path, error=error):
                raise error(path)

            with self.subTest(error.__name__):
                self.assertIsNone(link_refusal(base, lambda path: False, no_catalogs))

        def unlistable(path):
            raise PermissionError(path)

        catalogs = os.path.join(work, "catalogs")
        self.assertRaises(PermissionError, unlistable, catalogs)
        listed = []

        def spy(path):
            listed.append(path)
            return unlistable(path)

        with self.subTest("an unlinked, unlistable work/catalogs"):
            refusal = link_refusal(base, lambda path: False, spy)
            self.assertEqual(listed, [catalogs])
            self.assertEqual(refusal.code, 2)
            self.assertIn(catalogs, refusal.message)
            self.assertIn("cannot be listed", refusal.message)
        for folder in folders[:6]:
            with self.subTest("linked before listing", folder=folder):
                listed.clear()
                refusal = link_refusal(base, lambda path, linked=folder: path == linked, spy)
                self.assertEqual(listed, [])
                self.assertEqual(refusal.code, 2)
                self.assertIn(folder, refusal.message)
                self.assertIn("is a link", refusal.message)
                self.assertNotIn("cannot be listed", refusal.message)
        for folder in folders:
            with self.subTest(folder):
                refusal = link_refusal(base, lambda path, linked=folder: path == linked, listdir)
                self.assertEqual(refusal.code, 2)
                self.assertIn(folder, refusal.message)

    def test_link_refusal_tests_the_prefixed_path_of_each_folder(self):
        """GIVEN a tool folder whose base ends in a dot and recording is_link and listdir seams,
        WHEN link_refusal checks the tool folders and snapshot folders,
        THEN every seam receives paths.fs_path of its folder while the refusal names the plain folder (#21)."""
        base = os.path.join(os.path.abspath(os.sep), "tool.")
        work = os.path.join(base, "work")
        snapshots = os.path.join(work, "catalogs")
        folders = [base, work, snapshots, os.path.join(work, "staging"), os.path.join(work, "journal"),
                   os.path.join(base, "out")]
        snapshot = os.path.join(snapshots, "shoot-a-x")
        self.assertNotEqual(os.path.abspath(base), base)
        for linked in (folders[-1], snapshot):
            with self.subTest(linked=linked):
                is_link_calls, listdir_calls = [], []

                def is_link(path, linked=linked):
                    is_link_calls.append(path)
                    return path == paths.fs_path(linked)

                def listdir(path):
                    listdir_calls.append(path)
                    return ["shoot-a-x"]

                refusal = link_refusal(base, is_link, listdir)
                self.assertEqual(refusal.code, 2)
                if linked == snapshot:
                    self.assertEqual(listdir_calls, [paths.fs_path(snapshots)])
                    self.assertEqual(is_link_calls, [paths.fs_path(f) for f in (*folders, snapshot)])
                else:
                    self.assertEqual(listdir_calls, [])
                    self.assertEqual(is_link_calls, [paths.fs_path(f) for f in folders])
                self.assertIn(linked, refusal.message)
                self.assertNotIn("?\\", refusal.message)
        with self.subTest("unlistable snapshots"):
            is_link_calls, listdir_calls = [], []

            def is_link(path):
                is_link_calls.append(path)
                return False

            def unlistable(path):
                listdir_calls.append(path)
                raise PermissionError(13, "denied", path)

            refusal = link_refusal(base, is_link, unlistable)
            self.assertEqual(refusal.code, 2)
            self.assertEqual(listdir_calls, [paths.fs_path(snapshots)])
            self.assertEqual(is_link_calls, [paths.fs_path(folder) for folder in folders])
            self.assertTrue(refusal.message.startswith(snapshots), refusal.message)
            self.assertNotIn("?\\", refusal.message)


class LinkMessageTest(unittest.TestCase):
    """Exit 2 names where a link points, and a catalog's snapshot folder gets its own sentence."""

    def setUp(self):
        self.base = os.path.join(os.path.abspath(os.sep), "tool")
        self.snapshots = os.path.join(self.base, "work", "catalogs")
        self.snapshot = os.path.join(self.snapshots, "shoot-a-x")

    def refuse(self, linked, readlink):
        with mock.patch("lrclean.mover_gate.os.readlink", readlink):
            return link_refusal(self.base, lambda path: path == linked, lambda path: ["shoot-a-x"])

    def test_rc103_a_link_names_where_it_points_for_a_tool_folder_and_a_snapshot_folder(self):
        """GIVEN a linked tool or snapshot folder with readable target
        WHEN link_refusal refuses
        THEN exit 2 names link and target."""
        target = os.path.join(os.path.abspath(os.sep), "elsewhere", "shoot-b")
        for linked in (os.path.join(self.base, "out"), self.snapshot):
            with self.subTest(linked):
                self.assertNotIn(target, linked)
                refusal = self.refuse(linked, lambda path: target)
                self.assertEqual(refusal.code, 2)
                self.assertIn(linked, refusal.message)
                self.assertIn(f"points to {target}", refusal.message)

    def test_rc103_a_link_whose_target_cannot_be_read_gets_a_fallback_sentence_and_no_exception(self):
        """GIVEN a link whose readlink raises OSError
        WHEN link_refusal refuses
        THEN exit 2 uses fallback text without raising."""
        def unreadable(path):
            raise OSError("not a link here")

        for linked in (os.path.join(self.base, "out"), self.snapshot):
            with self.subTest(linked):
                refusal = self.refuse(linked, unreadable)
                self.assertEqual(refusal.code, 2)
                self.assertIn(linked, refusal.message)
                self.assertIn("points somewhere that cannot be read", refusal.message)

    def test_rc155_a_snapshot_folder_that_is_a_link_has_its_own_sentence(self):
        """GIVEN a linked journal folder vs a linked snapshot folder
        WHEN link_refusal builds messages
        THEN each uses its distinct sentence."""
        tool = self.refuse(os.path.join(self.base, "work", "journal"), lambda path: "x").message
        snapshot = self.refuse(self.snapshot, lambda path: "x").message
        self.assertIn("a catalog's snapshot folder", snapshot)
        self.assertNotIn("snapshot folder", tool)
        self.assertIn("the tool's folders must be real folders", tool)
        self.assertNotIn("the tool's folders must be real folders", snapshot)


class WholeRunRefusalTest(unittest.TestCase):
    def setUp(self):
        self.fx = Fixture(self)

    def test_rule33_a_clean_run_is_not_refused(self):
        """GIVEN valid config using an ordinary or extended drive path
        WHEN gathering refusals
        THEN Rule 33 checks the directory and returns None."""
        fx = self.fx
        drive = fx.w.photo_root
        extended = "\\\\?\\" + drive

        def stat(path):
            return fx.w.stat(drive if path == extended else path)

        for root in (drive, extended):
            for op in ("stage", "purge"):
                with self.subTest(root=root, op=op), mock.patch.dict(fx.cfg, photo_root=root):
                    observed = mock.Mock(side_effect=stat)
                    self.assertIsNone(fx.refusal(op, stat=observed))
                    self.assertIn(mock.call(root), observed.call_args_list)

    def test_rule33_configuration_faults_are_exit_2(self):
        """GIVEN an archive, photo-root or live-catalog configuration fault
        WHEN gathering refusals
        THEN Rule 33 returns exit 2 in order and skips the directory stat for a no-drive root."""
        fx = self.fx
        missing = os.path.join(fx.w.tmp, "nowhere")
        share = r"\\fixture\share\photos"
        disconnected = [missing, fx.w.archive_roots[1]]

        def stat(path):
            if path == share:
                return SimpleNamespace(st_mode=stat_module.S_IFDIR)
            return fx.w.stat(path)

        cases = {
            "one archive root": ({"archive_roots": fx.w.archive_roots[:1]}, "fewer than two"),
            "last root not connected": ({"archive_roots": [fx.w.archive_roots[0], missing]}, missing),
            "first root not connected": ({"archive_roots": disconnected}, missing),
            "a file in place of a root": (
                {"archive_roots": [fx.cats[0], fx.w.archive_roots[1]]}, "not a connected"),
            "photo_root missing": ({"photo_root": missing}, f"photo_root {missing} is missing"),
            "a file in place of photo_root": (
                {"photo_root": fx.cats[0]}, f"photo_root {fx.cats[0]} is missing"),
            "photo_root without a drive letter": ({"photo_root": share}, f"photo_root {share} needs a drive letter"),
            "disconnected archive before no-drive photo_root": (
                {"archive_roots": disconnected, "photo_root": share}, f"the archive root {missing}"),
            "live catalog excluded": (
                {"live_catalog": fx.cats[0], "excluded_catalogs": [fx.cats[0]]}, "excluded"),
            "live catalog excluded in another spelling": (
                {"live_catalog": fx.cats[0],
                 "excluded_catalogs": [fx.cats[0].upper().replace("\\", "/")]}, "excluded"),
        }
        for name, (updates, text) in cases.items():
            for op in ("stage", "purge"):
                with self.subTest(name, op=op), mock.patch.dict(fx.cfg, updates):
                    observed = mock.Mock(side_effect=stat)
                    refusal = fx.refusal(op, sources=[], stat=observed)
                    self.assertIsNotNone(refusal, text)
                    self.assertEqual(refusal.code, 2)
                    self.assertIn(text, refusal.message)
                    if fx.cfg["photo_root"] == share:
                        self.assertNotIn(mock.call(share), observed.call_args_list)

    def test_rule33_stage_refuses_non_ntfs_or_unknown_source_or_staging_volume(self):
        """GIVEN non-NTFS or unidentified source or staging volumes vs non-NTFS archive volumes
        WHEN gathering refusals for stage vs purge
        THEN Rule 33 checks source/staging filesystems before later config faults, while purge skips that check."""
        fx = self.fx
        self.assertNotEqual(paths.norm(fx.w.photo_root), paths.norm(fx.w.base))
        for target_name, target_path in (("photo_root", fx.w.photo_root), ("staging", fx.w.base)):
            for fs_value, want_text in (("exFAT", "exFAT"), ("FAT32", "FAT32"), ("FAT", "FAT"),
                                        ("", "could not be identified"), (None, "could not be identified")):
                with self.subTest(target=target_name, fs=fs_value):
                    fx.w.filesystems = {target_path: fs_value}
                    refusal = fx.refusal("stage", sources=[])
                    self.assertIsNotNone(refusal)
                    self.assertEqual(refusal.code, 2)
                    self.assertIn(target_path, refusal.message)
                    self.assertIn(want_text, refusal.message)
                    self.assertIsNone(fx.refusal("purge", sources=[]))
            with self.subTest(target=target_name, fs="OSError"):
                def fail_fs(path, bad=target_path):
                    if paths.norm(os.path.abspath(path)) == paths.norm(bad):
                        raise OSError("volume query failed")
                    return "NTFS"
                refusal = fx.refusal("stage", sources=[], filesystem_of=fail_fs)
                self.assertIsNotNone(refusal)
                self.assertEqual(refusal.code, 2)
                self.assertIn("could not be identified", refusal.message)
                self.assertIsNone(fx.refusal("purge", sources=[], filesystem_of=fail_fs))
        for archive_fs in ("exFAT", "FAT32"):
            with self.subTest(archive_fs=archive_fs):
                fx.w.filesystems = {root: archive_fs for root in fx.w.archive_roots}
                self.assertIsNone(fx.refusal("stage"))
        fx.w.filesystems = {fx.w.photo_root: "ntfs", fx.w.base: "NTFS"}
        self.assertIsNone(fx.refusal("stage"))

        for label, updates, sources, later_text in (
            ("excluded live catalog", {"live_catalog": fx.cats[0], "excluded_catalogs": [fx.cats[0]]},
             [], "the live catalog is named in excluded_catalogs"),
            ("outside source", {}, [os.path.join(fx.w.tmp, "outside.ARW")], "lies outside photo_root"),
        ):
            with self.subTest(later_config_fault=label), mock.patch.dict(fx.cfg, updates):
                filesystem_of = mock.Mock(return_value="exFAT")
                refusal = fx.refusal("stage", sources=sources, filesystem_of=filesystem_of)
                self.assertIsNotNone(refusal)
                self.assertEqual(refusal.code, 2)
                self.assertIn("stage requires an NTFS volume", refusal.message)
                filesystem_of.assert_called_once_with(fx.w.photo_root)

                filesystem_of.reset_mock()
                purge_refusal = fx.refusal("purge", sources=sources, filesystem_of=filesystem_of)
                self.assertIsNotNone(purge_refusal)
                self.assertEqual(purge_refusal.code, 2)
                self.assertIn(later_text, purge_refusal.message)
                filesystem_of.assert_not_called()

        with self.subTest("missing photo root precedes filesystem identification"):
            with mock.patch.dict(fx.cfg, photo_root=os.path.join(fx.w.tmp, "missing")):
                filesystem_of = mock.Mock(return_value="exFAT")
                refusal = fx.refusal("stage", sources=[], filesystem_of=filesystem_of)
            self.assertIsNotNone(refusal)
            self.assertEqual(refusal.code, 2)
            self.assertIn("is missing", refusal.message)
            filesystem_of.assert_not_called()
        def native_win32(resolved_map, fs_map, *, path_ok=True):
            def vpath(query, buf, _size):
                if not path_ok:
                    return 0
                buf.value = resolved_map.get(paths.norm(query), "C:\\")
                return 1

            def vinfo(root, _vn, _vs, _ser, _mc, _fl, buf, _sz):
                fs_name = fs_map.get(root.lower(), "")
                if not fs_name:
                    return 0
                buf.value = fs_name
                return 1

            return vpath, vinfo

        for mode, resolved, fs_map, path_ok, want_code, want_text in (
            ("aliased_exfat", {paths.norm(fx.w.photo_root): "P:\\", paths.norm(fx.w.base): "P:\\"},
             {"c:\\": "NTFS", "p:\\": "exFAT"}, True, 2, "exFAT"),
            ("aliased_fat32", {paths.norm(fx.w.photo_root): "T:\\", paths.norm(fx.w.base): "T:\\"},
             {"c:\\": "NTFS", "t:\\": "FAT32"}, True, 2, "FAT32"),
            ("lookup_error", {}, {"c:\\": "NTFS"}, False, 2, "could not be identified"),
            ("ordinary_ntfs", {paths.norm(fx.w.photo_root): "C:\\", paths.norm(fx.w.base): "C:\\"},
             {"c:\\": "NTFS"}, True, None, ""),
        ):
            with self.subTest(native_adapter=mode):
                vpath, vinfo = native_win32(resolved, fs_map, path_ok=path_ok)
                with (mock.patch.object(mover_files.os, "name", "nt"),
                      mock.patch.object(mover_files, "_volume_path_fn", return_value=vpath),
                      mock.patch.object(mover_files, "_volume_info_fn", return_value=vinfo)):
                    refusal = fx.refusal("stage", sources=[], filesystem_of=mover_files.filesystem_of)
                    purge_refusal = fx.refusal("purge", sources=[], filesystem_of=mover_files.filesystem_of)
                if want_code is None:
                    self.assertIsNone(refusal)
                else:
                    self.assertIsNotNone(refusal)
                    self.assertEqual(refusal.code, want_code)
                    self.assertIn(want_text, refusal.message)
                self.assertIsNone(purge_refusal)

    def test_rule33_a_source_that_may_not_be_touched_is_exit_2_wherever_it_stands(self):
        """GIVEN an off-limits source at any position in sources
        WHEN gathering refusals
        THEN Rule 33 returns exit 2 naming it."""
        fx = self.fx
        fx.cfg["photo_root"] = fx.w.tmp
        fx.cfg["backup_roots"] = [os.path.join(fx.w.tmp, "backups")]
        fine = [os.path.join(fx.w.tmp, "photos", "a.arw"), os.path.join(fx.w.tmp, "photos", "b.arw")]
        bad = {
            "outside photo_root": (os.path.join(os.path.dirname(fx.w.tmp), "else", "x.arw"), "outside"),
            "inside an archive root": (os.path.join(fx.w.archive_roots[1], "x.arw"), "inside"),
            "inside a backup root": (os.path.join(fx.w.tmp, "backups", "x.arw"), "inside"),
            "inside the tool's folder": (os.path.join(fx.w.base, "work", "x.arw"), "inside"),
            "photo_root itself": (fx.w.tmp, "outside"),
        }
        for name, (offender, text) in bad.items():
            for place in range(3):  # first, between the good ones, last
                for op in ("stage", "purge"):
                    sources = [*fine[:place], offender, *fine[place:]]
                    with self.subTest(name, place=place, op=op):
                        refusal = fx.refusal(op, sources=sources)
                        self.assertEqual(refusal.code, 2)
                        self.assertIn(offender, refusal.message)
                        self.assertIn(text, refusal.message)

    def test_rule33_lightroom_running_or_an_unreadable_process_list_is_exit_3(self):
        """GIVEN Lightroom in processes or process enumeration failing
        WHEN gathering refusals
        THEN Rule 33 returns exit 3."""
        def unreadable():
            raise RuntimeError("tasklist returned nothing")
        for name, processes in {"running, not first": lambda: ["explorer.exe", "Lightroom.exe"],
                                "unreadable": unreadable}.items():
            for op in ("stage", "purge"):
                with self.subTest(name, op=op):
                    self.fx.processes = processes
                    self.assertEqual(self.fx.refusal(op).code, 3)

    def test_rule33_a_lock_beside_any_catalog_is_exit_3_and_names_it(self):
        """GIVEN a .lock file beside any scanned catalog
        WHEN gathering refusals
        THEN Rule 33 returns exit 3 naming that catalog."""
        for index in (0, 1):  # the first catalog, and one that is not
            lock = self.fx.w.add(f"{os.path.relpath(self.fx.cats[index], self.fx.w.photo_root)}.lock", b"", 1)
            for op in ("stage", "purge"):
                with self.subTest(index=index, op=op):
                    refusal = self.fx.refusal(op)
                    self.assertEqual(refusal.code, 3)
                    self.assertIn(self.fx.cats[index], refusal.message)
            os.remove(lock)

    def test_rule33_a_catalog_only_an_earlier_scan_held_refuses_nothing(self):
        """GIVEN a .lock beside a catalog stored only by an earlier scan of a folder rescanned later,
        WHEN stage and purge gather refusals,
        THEN neither refuses: Rule 33 checks only the latest catalogs scans."""
        fx = self.fx
        old = fx.w.add("shoot-a/old.lrcat", b"old", 1)
        earlier = fx.scan(old)
        later = fx.scan(fx.cats[0])
        self.assertGreater(later, earlier)
        self.assertEqual((earlier, later), (3, 4))
        fx.write_summary([2, later])
        fx.w.add("shoot-a/old.lrcat.lock", b"", 1)
        for op in ("stage", "purge"):
            with self.subTest(op=op):
                self.assertIsNone(fx.refusal(op))

    def test_rule33_a_lock_whose_stat_fails_for_another_reason_is_a_lock_exit_3(self):
        """GIVEN stat raising PermissionError on a catalog's .lock path
        WHEN gathering refusals
        THEN Rule 33 returns exit 3."""
        fx = self.fx
        for index in (0, 1):
            def stat(path, blocked=fx.cats[index] + ".lock"):
                if paths.norm(path) == paths.norm(blocked):
                    raise PermissionError("denied")
                return fx.w.stat(path)
            for op in ("stage", "purge"):
                with self.subTest(index=index, op=op):
                    refusal = first_refusal(op, fx.facts(op, stat=stat), None)
                    self.assertEqual(refusal.code, 3)
                    self.assertIn(fx.cats[index], refusal.message)

    def test_rule33_a_lock_name_too_long_to_exist_is_no_lock_and_one_that_fits_still_is_issue_18(self):
        """GIVEN stat raising EINVAL on .lock paths near 255 UTF-16 units
        WHEN gathering facts
        THEN Rule 33 ignores >255-unit locks only."""
        fx = self.fx
        astral = "\U0001F4F7" * 123 + ".lrcat"

        def stat(path):
            if path.endswith(".lock"):
                raise OSError(22, "invalid name")
            return fx.w.stat(path)

        cases = {"250 units": ("c" * 244 + ".lrcat", True), "251 units": ("c" * 245 + ".lrcat", False),
                 "252 units, astral": (astral, False)}
        self.assertEqual([paths.name_units(n + ".lock") for n, _ in cases.values()], [255, 256, 257])
        self.assertEqual(len(astral + ".lock"), 134)
        for name, (catalog, locked) in cases.items():
            cat = os.path.join(os.path.dirname(fx.cats[0]), catalog)
            fx.conn.execute('DELETE FROM "catalog"')
            store.insert_row(fx.conn, "catalog", scan_id=1, source_path=cat, role="shoot", status="ok",
                             size=1, mtime_ns=1, wal_bytes=0, has_lock=0)
            fx.conn.commit()
            for op in ("stage", "purge"):
                with self.subTest(name, op=op):
                    facts = fx.facts(op, stat=stat)
                    if locked:
                        refusal = first_refusal(op, facts, None)
                        self.assertEqual(refusal.code, 3)
                        self.assertIn(cat, refusal.message)
                    else:
                        self.assertEqual(facts.lock, "")

    def test_rc124_a_lock_beside_an_excluded_catalog_refuses_nothing_in_any_spelling(self):
        """GIVEN a .lock beside an excluded catalog in any path spelling
        WHEN gathering refusals
        THEN Rule 33 ignores that lock."""
        fx = self.fx
        fx.w.add("shoot-b/b.lrcat.lock", b"", 1)
        for spelling in (fx.cats[1], fx.cats[1].upper(), fx.cats[1].replace("/", "\\")):
            fx.cfg["excluded_catalogs"] = [spelling]
            for op in ("stage", "purge"):
                with self.subTest(spelling=spelling, op=op):
                    self.assertEqual(fx.facts(op).lock, "")
        fx.cfg["excluded_catalogs"] = [fx.cats[0]]  # another catalog excluded: the lock still counts
        self.assertEqual(fx.refusal("stage").code, 3)

    def test_rc125_a_locked_catalog_near_an_excluded_one_is_still_refused_and_named(self):
        """GIVEN a locked catalog sharing a prefix, folder, or substring with an excluded one
        WHEN gathering refusals
        THEN exit 3 names it."""
        fx = self.fx
        a = fx.cats[0]
        longer, same_folder = a + "-2.lrcat", fx.w.path("shoot-a/other.lrcat")
        inside = fx.w.path("old/shoot-a/a.lrcat")  # holds the excluded path as a substring, not as a prefix
        for cat in (longer, same_folder):  # rows of the scan of the folder a.lrcat lies in
            fx.w.add(os.path.relpath(cat, fx.w.photo_root), b"x", 1)
            store.insert_row(fx.conn, "catalog", scan_id=1, source_path=cat, role="shoot", status="ok",
                             size=1, mtime_ns=1, wal_bytes=0, has_lock=0)
        fx.w.add("old/shoot-a/a.lrcat", b"x", 1)
        fx.scan(inside)
        cases = [("prefix", a, longer), ("same folder", a, same_folder), ("substring", a, inside),
                 ("contained in the excluded path", longer, a)]
        for name, excluded, locked in cases:
            lock = fx.w.add(f"{os.path.relpath(locked, fx.w.photo_root)}.lock", b"", 1)
            fx.cfg["excluded_catalogs"] = [excluded]
            for op in ("stage", "purge"):
                with self.subTest(case=name, op=op):
                    refusal = fx.refusal(op)
                    self.assertEqual(refusal.code, 3)
                    self.assertEqual(refusal.message.count(locked), 1)
            os.remove(lock)

    def test_rc124_every_lock_is_named_in_one_refusal(self):
        """GIVEN multiple locked catalogs
        WHEN gathering refusals
        THEN Rule 33 names every locked catalog in one exit 3 refusal."""
        fx = self.fx
        for cat in fx.cats:
            fx.w.add(f"{os.path.relpath(cat, fx.w.photo_root)}.lock", b"", 1)
        for op in ("stage", "purge"):
            with self.subTest(op=op):
                refusal = fx.refusal(op)
                self.assertEqual(refusal.code, 3)
                for cat in fx.cats:
                    self.assertEqual(refusal.message.count(cat), 1)

    def test_rule34_a_new_lock_is_exit_3_though_the_catalog_also_counts_as_changed(self):
        """GIVEN a locked catalog that is also stale
        WHEN stage checks refusals
        THEN Rule 33/34 reports lock exit 3 before freshness."""
        fx = self.fx
        fx.w.add("shoot-b/b.lrcat.lock", b"", 1)
        self.assertEqual(fx.refusal("stage", stale=[fx.cats[1]]).code, 3)

    def test_rule33_a_refusal_changes_nothing_under_out(self):
        """GIVEN runs refused at exit 3 and exit 4
        WHEN checking out/ before and after
        THEN Rule 33 leaves out/ untouched."""
        fx = self.fx
        fx.processes = lambda: ["lightroom.exe"]
        before = fx.out_state()
        self.assertEqual(fx.refusal("stage").code, 3)
        fx.processes = lambda: []
        self.assertEqual(fx.refusal("stage", coverage=Coverage(False, ["x"])).code, 4)
        self.assertEqual(fx.out_state(), before)


class FreshnessTest(unittest.TestCase):
    def setUp(self):
        self.fx = Fixture(self)

    def assert_stale(self, refusal, text):
        self.assertEqual(refusal.code, 4)
        self.assertIn("run catalogs and rejects again", refusal.message)
        self.assertIn("must not be acted on", refusal.message)
        self.assertIn(text, refusal.message)

    def purge_passes(self, **kwargs):
        self.assertIsNone(self.fx.refusal("purge", **kwargs))

    def test_rule34_no_summary_is_exit_4(self):
        """GIVEN no rejects-summary.md in out/
        WHEN checking stage vs purge
        THEN Rule 34 returns exit 4 for stage and passes purge."""
        os.remove(os.path.join(self.fx.w.base, "out", "rejects-summary.md"))
        self.assert_stale(self.fx.refusal("stage"), "out/rejects-summary.md is missing or unreadable")
        self.purge_passes()
        self.assertEqual(self.fx.facts("purge").freshness, "")

    def test_rule34_stage_checks_the_final_list_digest_and_purge_skips_it(self):
        """GIVEN a current summary for either list kind with independently chosen digest evidence
        WHEN the mover checks an approved list
        THEN stage requires the matching proof in the final section and purge skips freshness (rule 34)."""
        self.assertEqual((len(SHA), len(OTHER)), (64, 64))
        self.assertNotEqual(SHA, OTHER)
        proof = ("## Removal list", "", f"- SHA-256: {SHA}")
        wrong = ("## Removal list", "", f"- SHA-256: {OTHER}")
        cases = [
            ("matching LF", proof, SHA, "\n", True),
            ("matching CRLF", proof, SHA, "\r\n", True),
            ("another list's digest", wrong, SHA, "\n", False),
            ("no section", (), SHA, "\n", False),
            ("no digest asked for", proof, "", "\n", False),
            ("uppercase digest", (*proof[:2], f"- SHA-256: {SHA.upper()}"), SHA, "\n", False),
            ("truncated digest", (*proof[:2], f"- SHA-256: {SHA[:63]}"), SHA, "\n", False),
            ("correct earlier, wrong final", (*proof, "", *wrong), SHA, "\n", False),
            ("wrong earlier, correct final", (*wrong, "", *proof), SHA, "\r\n", True),
            ("different final heading", (*proof, "", "## Other notes"), SHA, "\n", False),
            ("final section without a digest", (*proof, "", "## Removal list"), SHA, "\n", False),
            ("duplicate final proof", (*proof, proof[-1]), SHA, "\n", False),
            ("prose after final proof", (*proof, "Extra notes"), SHA, "\n", False),
            ("extra blank lines", (proof[0], "", "", proof[-1], ""), SHA, "\r\n", True),
        ]
        for listing in LISTS:
            for name, lines, asked, newline, accepted in cases:
                with self.subTest(listing=listing.kind, case=name):
                    fx = Fixture(self)
                    fx.write_summary([1, 2], listed=None, name=listing.summary, newline=newline, tail=lines)
                    approval = list_approved(asked, asked)
                    refusal = fx.refusal("stage", approval=approval, list_sha=asked, listing=listing)
                    if accepted:
                        self.assertIsNone(refusal)
                    else:
                        self.assertIsNotNone(refusal)
                        self.assertEqual(refusal.code, 4)
                        self.assertIn(f"run catalogs and {listing.command} again", refusal.message)
                        self.assertIn(
                            f"the summary does not name the SHA-256 of this list, so the list is not the one "
                            f"{listing.command} wrote", refusal.message,
                        )
                    self.assertIsNone(fx.refusal("purge", listing=listing))

    def test_rule53_each_list_is_paired_with_its_own_summary_and_names_its_own_command(self):
        """GIVEN rejects vs copies listings and summaries
        WHEN stage checks freshness
        THEN Rule 53 enforces each list's own summary."""
        fx = self.fx
        for listing in LISTS:
            other = next(item for item in LISTS if item != listing)
            with self.subTest(listing.kind):
                for item in LISTS:
                    path = os.path.join(fx.w.base, "out", item.summary)
                    if os.path.exists(path):
                        os.remove(path)
                fx.write_summary([1, 2], name=other.summary)  # the other list's summary alone
                refusal = fx.refusal("stage", listing=listing)
                self.assertEqual(refusal.code, 4)
                self.assertIn(f"run catalogs and {listing.command} again", refusal.message)
                self.assertIn(f"out/{listing.summary} is missing", refusal.message)
                fx.write_summary([1, 2], name=listing.summary)
                self.assertIsNone(fx.refusal("stage", listing=listing))

    def test_rule34_a_summary_naming_another_scan_kind_is_exit_4(self):
        """GIVEN a summary listing a files scan instead of catalogs scan
        WHEN stage checks freshness
        THEN Rule 34 returns exit 4."""
        fx = self.fx
        path = os.path.join(fx.w.base, "out", "rejects-summary.md")
        with open(path, encoding="utf-8") as handle:
            text = handle.read()
        with open(path, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text.replace("- catalogs scan 1 of", "- files scan 1 of"))
        self.assert_stale(fx.refusal("stage"), "scans")

    def test_rule34_no_catalogs_scan_at_all_is_exit_4_whatever_the_summary_says(self):
        """GIVEN an empty scan table and empty summary
        WHEN stage checks freshness
        THEN Rule 34 returns exit 4."""
        fx = self.fx
        fx.conn.execute('DELETE FROM "catalog"')
        fx.conn.execute('DELETE FROM "scan"')
        fx.conn.commit()
        fx.write_summary([])
        self.assert_stale(fx.refusal("stage"), "no catalogs scan")

    def test_rule34_scans_the_summary_does_not_name_exactly_are_exit_4(self):
        """GIVEN a summary missing, outdated, or naming an extra scan
        WHEN checking stage vs purge
        THEN Rule 34 refuses stage only."""
        fx = self.fx
        cases = {
            "a readable summary names no scans": ([], None),
            "a latest scan the summary lacks": ([1], None),
            "a root rescanned after the summary": ([1, 2], fx.cats[0]),
            "a scan that is not the latest named": ([1, 2, 9], None),
        }
        for name, (named, rescanned) in cases.items():
            with self.subTest(name):
                fx.write_summary(named)
                if rescanned:
                    fx.scan(rescanned)
                self.assert_stale(fx.refusal("stage"), "scans")
                self.purge_passes()

    def test_rule34_a_catalog_source_changed_is_exit_4_for_any_catalog(self):
        """GIVEN any catalog flagged stale
        WHEN checking stage vs purge
        THEN Rule 34 returns exit 4 for stage and passes purge."""
        for cat in self.fx.cats:
            with self.subTest(cat=cat):
                self.assert_stale(self.fx.refusal("stage", stale=[cat]), cat)
                self.purge_passes(stale=[cat])

    def test_rule34_excluded_and_delegated_stale_catalogs_follow_their_own_cure(self):
        """GIVEN stale catalogs that are excluded, removed, disconnected, or non-directory
        WHEN stage checks
        THEN Rule 34 uses exact cure."""
        fx = self.fx
        stale_cat = fx.cats[1]
        other_cat = fx.cats[0]
        stale_dir = os.path.dirname(stale_cat)
        other_dir = os.path.dirname(other_cat)
        with self.subTest("excluded stale catalog is ignored at stage"):
            fx.cfg["catalog_roots"] = [other_dir, stale_dir]
            fx.cfg["excluded_catalogs"] = [stale_cat.upper()]
            self.assertIsNone(fx.refusal("stage", stale=[stale_cat]))
            fx.cfg["excluded_catalogs"] = []
        with self.subTest("removed_root_catalog_changed"):
            fx.cfg["catalog_roots"] = [other_dir]
            cov = Coverage(False, [f"{stale_cat} (changed since its snapshot)"], ("removed_root_catalog_changed",))
            refusal = fx.refusal("stage", stale=[stale_cat], coverage=cov)
            self.assertEqual(refusal.code, 4)
            self.assertEqual(
                refusal.message,
                f"catalog coverage is incomplete ({stale_cat} (changed since its snapshot)): "
                "restore the catalog, re-add its root to catalog_roots and run catalogs again, or add it to excluded_catalogs",
            )
        with self.subTest("root_not_connected_now"):
            fx.cfg["catalog_roots"] = [other_dir, stale_dir]
            away = stale_dir + "-away"
            os.rename(stale_dir, away)
            try:
                cov = Coverage(False, [f"{stale_dir} (not connected now)"], ("root_not_connected_now",))
                refusal = fx.refusal("stage", stale=[stale_cat], coverage=cov)
                self.assertEqual(refusal.code, 4)
                self.assertEqual(
                    refusal.message,
                    f"catalog coverage is incomplete ({stale_dir} (not connected now)): "
                    "connect the drive of the catalog root, then run catalogs again",
                )
                # Rule 34: a connected changed catalog keeps its freshness refusal when another root is gone.
                both = Coverage(
                    False,
                    [f"{other_cat} (changed since its snapshot)", f"{stale_dir} (not connected now)"],
                    ("catalog_changed", "root_not_connected_now"),
                )
                self.assert_stale(fx.refusal("stage", stale=[other_cat, stale_cat], coverage=both), other_cat)
            finally:
                os.rename(away, stale_dir)
        with self.subTest("root_not_a_directory"):
            fx.cfg["catalog_roots"] = [other_dir, stale_dir]
            backup_dir = stale_dir + "-bak"
            os.rename(stale_dir, backup_dir)
            with open(stale_dir, "wb") as handle:
                handle.write(b"not a dir")
            try:
                cov = Coverage(False, [f"{stale_dir} (not a folder)"], ("root_not_a_directory",))
                refusal = fx.refusal("stage", stale=[stale_cat], coverage=cov)
                self.assertEqual(refusal.code, 4)
                self.assertEqual(
                    refusal.message,
                    f"catalog coverage is incomplete ({stale_dir} (not a folder)): "
                    "restore the catalog root folder or update catalog_roots, then run catalogs again",
                )
            finally:
                os.remove(stale_dir)
                os.rename(backup_dir, stale_dir)
        with self.subTest("injected stat seam drives delegated root causes without touching disk"):
            fx.cfg["catalog_roots"] = [other_dir, stale_dir]
            for kind, limit, mode in (
                ("root_not_connected_now", f"{stale_dir} (not connected now)", None),
                ("root_not_a_directory", f"{stale_dir} (not a folder)", stat_module.S_IFREG | 0o644),
            ):
                def seam_stat(path, *, _dir=stale_dir, _mode=mode):
                    if paths.norm(path) == paths.norm(_dir):
                        if _mode is None:
                            raise FileNotFoundError(path)
                        return SimpleNamespace(st_mode=_mode)
                    return os.stat(path)

                cov = Coverage(False, [limit], (kind,))
                refusal = fx.refusal("stage", stale=[stale_cat], coverage=cov, stat=seam_stat)
                self.assertEqual(refusal.code, 4)
                self.assertTrue(refusal.message.startswith(f"catalog coverage is incomplete ({limit}): "), refusal.message)
        with self.subTest("connected changed catalog still uses rerun freshness"):
            fx.cfg["catalog_roots"] = [other_dir, stale_dir]
            cov = Coverage(False, [f"{stale_cat} (changed since its snapshot)"], ("catalog_changed",))
            self.assert_stale(fx.refusal("stage", stale=[stale_cat], coverage=cov), stale_cat)

    def test_rule34_a_role_that_differs_from_the_stored_one_is_exit_4(self):
        """GIVEN config live_catalog or old_states differing from stored role
        WHEN checking stage vs purge
        THEN Rule 34 refuses stage only."""
        fx = self.fx
        for cat in fx.cats:  # the first catalog, and one that is not
            cases = {"live": ("live_catalog", cat), "old state": ("old_states", [cat])}
            for name, (key, value) in cases.items():
                with self.subTest(name, cat=cat):
                    fx.cfg[key] = value
                    self.assert_stale(fx.refusal("stage"), cat)
                    self.purge_passes()
                    fx.cfg[key] = None if key == "live_catalog" else []

    def test_rule34_incomplete_coverage_is_exit_4_at_stage_and_at_purge(self):
        """GIVEN incomplete catalog coverage of each kind
        WHEN checking stage and purge
        THEN Rule 34 returns exit 4 with exact guidance."""
        cases = {
            "root_not_connected_now": (
                ["root R (not connected now)"],
                ("root_not_connected_now",),
                "catalog coverage is incomplete (root R (not connected now)): connect the drive of the catalog root, then run catalogs again",
            ),
            "root_not_a_directory": (
                ["C:/cats-file (not a folder)"],
                ("root_not_a_directory",),
                "catalog coverage is incomplete (C:/cats-file (not a folder)): restore the catalog root folder or update catalog_roots, then run catalogs again",
            ),
            "catalog_unreadable": (
                ["C:/cats/bad.lrcat"],
                ("catalog_unreadable",),
                "catalog coverage is incomplete (C:/cats/bad.lrcat): run catalogs again once the catalog can be read, or add it to excluded_catalogs",
            ),
            "folder_unlisted": (
                ["C:/cats/sub (could not be listed)"],
                ("folder_unlisted",),
                "catalog coverage is incomplete (C:/cats/sub (could not be listed)): make every folder of the catalog root readable, then run catalogs again",
            ),
            "removed_root_catalog_changed": (
                ["C:/old/a.lrcat (changed since its snapshot)"],
                ("removed_root_catalog_changed",),
                "catalog coverage is incomplete (C:/old/a.lrcat (changed since its snapshot)): restore the catalog, re-add its root to catalog_roots and run catalogs again, or add it to excluded_catalogs",
            ),
            "mixed": (
                ["C:/cats/bad.lrcat", "root R (not connected now)"],
                ("catalog_unreadable", "root_not_connected_now"),
                "catalog coverage is incomplete (C:/cats/bad.lrcat; root R (not connected now)): "
                "run catalogs again once the catalog can be read, or add it to excluded_catalogs; "
                "connect the drive of the catalog root, then run catalogs again",
            ),
        }
        for name, (limits, kinds, want_full) in cases.items():
            cov = Coverage(False, limits, kinds)
            for op in ("stage", "purge"):
                with self.subTest(op=op, kind=name):
                    refusal = self.fx.refusal(op, coverage=cov)
                    self.assertEqual(refusal.code, 4)
                    self.assertEqual(refusal.message, want_full)

    def test_rule34_stored_roles_that_match_now_are_fresh(self):
        """GIVEN stored catalog roles matching config live_catalog and old_states
        WHEN stage checks freshness
        THEN Rule 34 returns None."""
        fx = self.fx
        fx.cfg["live_catalog"] = fx.cats[0]
        fx.cfg["old_states"] = [fx.cats[1]]
        fx.conn.execute('UPDATE "catalog" SET role = ? WHERE source_path = ?', ("live", fx.cats[0]))
        fx.conn.execute('UPDATE "catalog" SET role = ? WHERE source_path = ?', ("old_state", fx.cats[1]))
        self.assertIsNone(fx.refusal("stage"))

    def test_rule34_an_entry_that_matches_no_stored_catalog_is_exit_4(self):
        """GIVEN live_catalog or old_states naming an unscanned path or normalized spelling
        WHEN checking
        THEN Rule 34 refuses stage only on mismatch."""
        fx = self.fx
        bad1 = fx.cats[0] + ".missing"
        bad2 = fx.cats[1] + ".missing"
        self.assertNotEqual(paths.norm(bad1), paths.norm(bad2))
        unmatched_cases = {
            "live_catalog": ({"live_catalog": bad1}, "live_catalog", bad1),
            "old_states single": ({"old_states": [bad1]}, "old_states", bad1),
            "old_states second": ({"old_states": [fx.cats[1], bad1]}, "old_states", bad1),
            "old_states first match": ({"old_states": [bad1, bad2]}, "old_states", bad1),
            "live before old": ({"live_catalog": bad1, "old_states": [bad2]}, "live_catalog", bad1),
        }
        for name, (patch, key, entry) in unmatched_cases.items():
            with self.subTest(name):
                role1 = "old_state" if name == "old_states second" else "shoot"
                fx.conn.execute('UPDATE "catalog" SET role = ? WHERE source_path = ?', (role1, fx.cats[1]))
                fx.cfg["live_catalog"], fx.cfg["old_states"] = None, []
                fx.cfg.update(patch)
                refusal = fx.refusal("stage")
                self.assertIsNotNone(refusal)
                self.assertEqual(refusal.code, 4)
                self.assertTrue(refusal.message.startswith(f"{key} names {entry}"), refusal.message)
                self.assertNotIn("run catalogs and rejects again:", refusal.message)
                self.assertIn("must not be acted on", refusal.message)
                self.assertIn("run rejects again", refusal.message)
                self.assertLess(refusal.message.index("correct it"), refusal.message.index("run rejects again"))
                self.purge_passes()
        with self.subTest("unmatched live_catalog reported before role mismatch"):
            fx.conn.execute('UPDATE "catalog" SET role = ? WHERE source_path = ?', ("shoot", fx.cats[1]))
            fx.conn.execute('UPDATE "catalog" SET role = ? WHERE source_path = ?', ("live", fx.cats[0]))
            fx.cfg["live_catalog"], fx.cfg["old_states"] = bad1, []
            refusal = fx.refusal("stage")
            self.assertEqual(refusal.code, 4)
            self.assertIn(bad1, refusal.message)
            self.assertNotIn("the role of", refusal.message)
        fx.conn.execute('UPDATE "catalog" SET role = ? WHERE source_path = ?', ("shoot", fx.cats[0]))
        fx.conn.execute('UPDATE "catalog" SET role = ? WHERE source_path = ?', ("old_state", fx.cats[1]))
        alt_sep = fx.cats[1].replace("\\", "/") if "\\" in fx.cats[1] else fx.cats[1].replace("/", "\\")
        for label, spelling in (("upper", fx.cats[1].upper()), ("sep", alt_sep), ("trailing", fx.cats[1] + "/")):
            with self.subTest(normalized=label):
                self.assertNotEqual(spelling, fx.cats[1])
                self.assertEqual(paths.norm(spelling), paths.norm(fx.cats[1]))
                fx.cfg["live_catalog"], fx.cfg["old_states"] = None, [spelling]
                self.assertIsNone(fx.refusal("stage"))


if __name__ == "__main__":
    unittest.main()
